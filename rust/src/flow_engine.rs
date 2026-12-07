//! High-performance native Rust occurrence-based flow/taint evaluator.
#![cfg_attr(not(feature = "python"), allow(dead_code))]
//!
//! Decodes compressed `flow_blob`s directly into compact flat arrays indexed by
//! dense `u32` node IDs, links cross-file calls and container mutations, builds
//! call-graph components, resolves pattern spans to flow occurrences, and runs
//! both value-graph BFS and path-sensitive value/control correlation in Rust.

use std::cell::Cell;
use std::collections::{BTreeMap, VecDeque};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Mutex;

#[cfg(feature = "python")]
use pyo3::exceptions::PyValueError;
#[cfg(feature = "python")]
use pyo3::prelude::*;
#[cfg(feature = "python")]
use pyo3::types::{PyBytes, PyList, PyTuple};
use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};

use crate::flow_blob::{decode_compact, CompactFlowEdge, CompactFlowFile, NONE_STR};

/// Maximum additional states beyond one visit per occurrence in exact
/// control/value correlation before falling back to conservative warning.
const VALUE_STATE_LIMIT: usize = 10_000;
/// Maximum attribute/subscript depth tracked for field-sensitive taint.
const FIELD_DEPTH: usize = 3;

// ---------------------------------------------------------------------------
// Core compact data types
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
enum Role {
    Control,
    FunctionEntry,
    FunctionExit,
    Use,
    Def,
    Mutation,
    ParamIn,
    ParamOut,
    ArgOut,
    Call,
    CallArg,
    CallResult,
    ReturnOut,
    Evaluate,
    Throw,
    Other,
}

impl Role {
    fn from_str(s: &str) -> Self {
        match s {
            "control" => Self::Control,
            "function_entry" => Self::FunctionEntry,
            "function_exit" => Self::FunctionExit,
            "use" => Self::Use,
            "def" => Self::Def,
            "mutation" => Self::Mutation,
            "param_in" => Self::ParamIn,
            "param_out" => Self::ParamOut,
            "arg_out" => Self::ArgOut,
            "call" => Self::Call,
            "call_arg" => Self::CallArg,
            "call_result" => Self::CallResult,
            "return_out" => Self::ReturnOut,
            "evaluate" => Self::Evaluate,
            "throw" => Self::Throw,
            _ => Self::Other,
        }
    }

    fn is_object_role(self) -> bool {
        matches!(self, Self::ArgOut | Self::ParamOut)
    }

    fn is_binding_role(self) -> bool {
        matches!(self, Self::Def | Self::ParamIn | Self::Mutation | Self::ArgOut)
    }

    fn is_kill_role(self) -> bool {
        matches!(self, Self::Def | Self::ParamIn | Self::Mutation)
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
struct FinallyOp {
    entering: bool,
    scope: i32,
    reason: i32,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
enum EdgeKind {
    Reaching,
    Transfer,
    Store,
    StoreAttr(String),
    StoreRead(String),
    CallArg,
    CallReturn,
    ArgReturn,
    CallInput,
    Control,
    ControlFinally(Vec<FinallyOp>),
    Other,
}

impl EdgeKind {
    fn parse(s: &str) -> Self {
        match s {
            "reaching" => Self::Reaching,
            "transfer" => Self::Transfer,
            "store" => Self::Store,
            "call_arg" => Self::CallArg,
            "call_return" => Self::CallReturn,
            "arg_return" => Self::ArgReturn,
            "call_input" => Self::CallInput,
            "control" => Self::Control,
            _ => {
                if let Some(rest) = s.strip_prefix("control;") {
                    let mut ops = Vec::new();
                    for part in rest.split(';') {
                        let mut fields = part.split(',');
                        if let (Some(op), Some(sc), Some(rs)) =
                            (fields.next(), fields.next(), fields.next())
                        {
                            if let (Ok(scope), Ok(reason)) = (sc.parse::<i32>(), rs.parse::<i32>())
                            {
                                ops.push(FinallyOp {
                                    entering: op == "enter",
                                    scope,
                                    reason,
                                });
                            }
                        }
                    }
                    Self::ControlFinally(ops)
                } else if let Some(rest) = s.strip_prefix("store:") {
                    Self::StoreAttr(rest.to_owned())
                } else if let Some(rest) = s.strip_prefix("store_read:") {
                    Self::StoreRead(rest.to_owned())
                } else {
                    Self::Other
                }
            }
        }
    }

    fn is_control(&self) -> bool {
        matches!(self, Self::Control | Self::ControlFinally(_))
    }

    fn is_call_edge(&self) -> bool {
        matches!(self, Self::CallArg | Self::CallReturn | Self::ArgReturn)
    }

    fn is_store(&self) -> bool {
        matches!(self, Self::Store | Self::StoreAttr(_) | Self::StoreRead(_))
    }

    fn is_value_allowed(&self, interprocedural: bool) -> bool {
        match self {
            Self::Reaching
            | Self::Transfer
            | Self::Store
            | Self::StoreAttr(_)
            | Self::StoreRead(_)
            | Self::CallInput => true,
            Self::CallArg | Self::CallReturn | Self::ArgReturn => interprocedural,
            _ => false,
        }
    }

    fn is_control_allowed(&self, interprocedural: bool) -> bool {
        match self {
            Self::Control | Self::ControlFinally(_) => true,
            Self::CallArg | Self::CallReturn | Self::ArgReturn => interprocedural,
            _ => false,
        }
    }
}

#[derive(Debug, Clone, Copy)]
struct EventNode {
    file_idx: u32,
    event_id: u32,
    func_idx: u32,
    role: Role,
    role_str: u32,
    var_str: u32,
    access_path_str: u32,
    start_byte: usize,
    end_byte: usize,
    start_line: u32,
    start_col: u32,
    end_line: u32,
    end_col: u32,
    ordinal: u32,
    call_id: u32,
    arg_index: u32,
    arg_name_str: u32,
}

impl EventNode {
    #[inline]
    fn call_id(&self) -> Option<u32> {
        (self.call_id != NONE_STR).then_some(self.call_id)
    }

    #[inline]
    fn arg_index(&self) -> Option<u32> {
        (self.arg_index != NONE_STR).then_some(self.arg_index)
    }

    #[inline]
    fn str_at<'a>(&self, idx: u32, strings: &'a [Vec<String>]) -> Option<&'a str> {
        (idx != NONE_STR).then(|| strings[self.file_idx as usize][idx as usize].as_str())
    }

    #[inline]
    fn var<'a>(&self, strings: &'a [Vec<String>]) -> Option<&'a str> {
        self.str_at(self.var_str, strings)
    }

    #[inline]
    fn access_path<'a>(&self, strings: &'a [Vec<String>]) -> Option<&'a str> {
        self.str_at(self.access_path_str, strings)
    }

    #[inline]
    fn arg_name<'a>(&self, strings: &'a [Vec<String>]) -> Option<&'a str> {
        self.str_at(self.arg_name_str, strings)
    }

    #[inline]
    fn role_str<'a>(&self, strings: &'a [Vec<String>]) -> &'a str {
        strings[self.file_idx as usize][self.role_str as usize].as_str()
    }

    #[inline]
    fn binding<'a>(&self, strings: &'a [Vec<String>]) -> Option<&'a str> {
        self.access_path(strings).or_else(|| self.var(strings))
    }

    fn object_path<'a>(&self, strings: &'a [Vec<String>]) -> Option<&'a str> {
        let path = self.binding(strings)?;
        if self.role == Role::Use && self.call_id != NONE_STR {
            if let Some((prefix, _)) = path.rsplit_once('.') {
                if !prefix.is_empty() {
                    return Some(prefix);
                }
            }
        }
        Some(path)
    }
}

/// The event table as the linking passes read it.  Every walk of the whole
/// table and every row read is counted, so a test can tell a pass that scans
/// the table a fixed number of times from one that scans it once per call
/// site: whole-project traces hold millions of rows.
struct EventTable<'a> {
    rows: &'a [EventNode],
    scans: Cell<u64>,
    reads: Cell<u64>,
}

impl<'a> EventTable<'a> {
    fn new(rows: &'a [EventNode]) -> Self {
        Self {
            rows,
            scans: Cell::new(0),
            reads: Cell::new(0),
        }
    }

    /// Every row in order.  One scan.
    fn iter(&self) -> std::slice::Iter<'a, EventNode> {
        self.scans.set(self.scans.get() + 1);
        self.rows.iter()
    }
}

impl std::ops::Index<usize> for EventTable<'_> {
    type Output = EventNode;

    #[inline]
    fn index(&self, index: usize) -> &EventNode {
        self.reads.set(self.reads.get() + 1);
        &self.rows[index]
    }
}

/// Work counters, read by the scaling tests through `PyFlowEngine::stats`.
#[derive(Default)]
struct EngineStats {
    /// Whole-table scans and row reads made while linking calls to callees.
    link_event_scans: u64,
    link_event_reads: u64,
    /// The same, while linking container mutations.
    container_event_scans: u64,
    container_event_reads: u64,
    /// How many functions each control-path walker was built over.
    walker_function_counts: Mutex<Vec<u32>>,
    /// Calls of `returns_normally_rec`, answered from its cache or not.
    returns_normally_calls: AtomicU64,
}

enum FileEventLookup {
    Dense(Vec<u32>),
    Sparse(FxHashMap<u32, u32>),
}

impl FileEventLookup {
    fn build(events: &[EventNode], node_ids: &[u32]) -> Self {
        let max_id = node_ids
            .iter()
            .map(|&n| events[n as usize].event_id as usize)
            .max()
            .unwrap_or(0);
        if max_id < node_ids.len().saturating_mul(4).max(64) {
            let mut table = vec![NONE_STR; max_id + 1];
            for &n in node_ids {
                table[events[n as usize].event_id as usize] = n;
            }
            Self::Dense(table)
        } else {
            let mut map = FxHashMap::with_capacity_and_hasher(node_ids.len(), Default::default());
            for &n in node_ids {
                map.insert(events[n as usize].event_id, n);
            }
            Self::Sparse(map)
        }
    }

    #[inline]
    fn get(&self, event_id: u32) -> Option<u32> {
        match self {
            Self::Dense(v) => v.get(event_id as usize).copied().filter(|&n| n != NONE_STR),
            Self::Sparse(m) => m.get(&event_id).copied(),
        }
    }
}

// ---------------------------------------------------------------------------
// Field-sensitive path operations (exact parity with checks/flow.py)
// ---------------------------------------------------------------------------

fn segment_ends(part: &str) -> Vec<usize> {
    let mut ends = Vec::new();
    let mut depth: usize = 0;
    let mut quote: Option<u8> = None;
    let bytes = part.as_bytes();
    for (index, &b) in bytes.iter().enumerate() {
        if let Some(q) = quote {
            if b == q {
                quote = None;
            }
        } else if depth > 0 && (b == b'"' || b == b'\'') {
            quote = Some(b);
        } else if b == b'[' {
            if depth == 0 && index > 0 {
                ends.push(index);
            }
            depth += 1;
        } else if b == b']' {
            depth = depth.saturating_sub(1);
        } else if b == b'.' && depth == 0 && index > 0 {
            ends.push(index);
        }
    }
    ends.push(part.len());
    ends
}

fn below(text: &str, prefix: &str) -> bool {
    if !text.starts_with(prefix) {
        return false;
    }
    if text.len() == prefix.len() {
        return true;
    }
    matches!(text.as_bytes().get(prefix.len()), Some(b'.' | b'['))
}

fn segments(part: &str) -> Vec<&str> {
    if part.is_empty() {
        return Vec::new();
    }
    let ends = segment_ends(part);
    let mut result = Vec::with_capacity(ends.len());
    let mut start = 0;
    for end in ends {
        result.push(&part[start..end]);
        start = end;
    }
    result
}

fn segment_matches(a: &str, b: &str) -> bool {
    a == b || (a == "[]" && b.starts_with('[')) || (b == "[]" && a.starts_with('['))
}

fn tainted_part(part: &str) -> String {
    if part.is_empty() {
        return String::new();
    }
    if !part.starts_with('[') {
        let count = part.bytes().filter(|&b| b == b'.' || b == b'[').count();
        if count <= FIELD_DEPTH {
            return part.to_owned();
        }
    }
    let ends = segment_ends(part);
    if part.starts_with('[') && ends.len() == 1 {
        return String::new();
    }
    if ends.len() > FIELD_DEPTH {
        part[..ends[FIELD_DEPTH - 1]].to_owned()
    } else {
        part.to_owned()
    }
}

fn step_part(part: &str, step: &str) -> Option<String> {
    if part.is_empty() {
        return Some(String::new());
    }
    if !part.contains("[]") {
        if below(part, step) {
            return Some(tainted_part(&part[step.len()..]));
        }
        return if below(step, part) {
            Some(String::new())
        } else {
            None
        };
    }
    let part_segs = segments(part);
    let step_segs = segments(step);
    let shared = part_segs.len().min(step_segs.len());
    for i in 0..shared {
        if !segment_matches(part_segs[i], step_segs[i]) {
            return None;
        }
    }
    if part_segs.len() >= step_segs.len() {
        let joined: String = part_segs[shared..].concat();
        Some(tainted_part(&joined))
    } else {
        Some(String::new())
    }
}

fn safe_slice_after(s: &str, prefix_len: usize) -> &str {
    if prefix_len <= s.len() && s.is_char_boundary(prefix_len) {
        &s[prefix_len..]
    } else {
        ""
    }
}

fn field_step(
    kind: &EdgeKind,
    source: &EventNode,
    target: &EventNode,
    part: &str,
    strings: &[Vec<String>],
) -> Option<String> {
    match kind {
        EdgeKind::Store => {
            let stored = source.access_path(strings).unwrap_or("");
            let target_len = target.object_path(strings).map_or(0, str::len);
            let mut combined = String::with_capacity(stored.len() + part.len());
            combined.push_str(safe_slice_after(stored, target_len));
            combined.push_str(part);
            Some(tainted_part(&combined))
        }
        EdgeKind::StoreAttr(attr) => {
            let mut combined = String::with_capacity(attr.len() + part.len());
            combined.push_str(attr);
            combined.push_str(part);
            Some(tainted_part(&combined))
        }
        EdgeKind::StoreRead(step) => {
            let mut combined = String::with_capacity(2 + part.len());
            combined.push_str("[]");
            combined.push_str(part);
            step_part(&combined, step)
        }
        _ => {
            if part.is_empty() {
                return Some(String::new());
            }
            if matches!(kind, EdgeKind::Reaching) {
                let (Some(defined), Some(read)) =
                    (source.object_path(strings), target.object_path(strings))
                else {
                    return Some(part.to_owned());
                };
                if defined == read {
                    return Some(part.to_owned());
                }
                return step_part(part, safe_slice_after(read, defined.len()));
            }
            if matches!(kind, EdgeKind::CallInput) || target.role == Role::Evaluate {
                return Some(String::new());
            }
            Some(part.to_owned())
        }
    }
}

fn call_transition(
    kind: &EdgeKind,
    source: &EventNode,
    target: &EventNode,
    stack: &[(u32, u32)],
    max_call_depth: Option<usize>,
) -> Option<Vec<(u32, u32)>> {
    match kind {
        EdgeKind::CallArg => {
            let call_id = source.call_id()?;
            let marker = (source.file_idx, call_id);
            if stack.contains(&marker) {
                return Some(stack.to_vec());
            }
            if max_call_depth.is_some_and(|d| stack.len() >= d) {
                return None;
            }
            let mut next = Vec::with_capacity(stack.len() + 1);
            next.extend_from_slice(stack);
            next.push(marker);
            Some(next)
        }
        EdgeKind::CallReturn | EdgeKind::ArgReturn => {
            let call_id = target.call_id()?;
            let marker = (target.file_idx, call_id);
            if let Some(&last) = stack.last() {
                if last == marker {
                    Some(stack[..stack.len() - 1].to_vec())
                } else {
                    None
                }
            } else {
                Some(Vec::new())
            }
        }
        _ => Some(stack.to_vec()),
    }
}

fn finally_transition(
    kind: &EdgeKind,
    func_idx: u32,
    pending: &[(u32, i32, i32)],
) -> Option<Vec<(u32, i32, i32)>> {
    let EdgeKind::ControlFinally(ops) = kind else {
        return Some(pending.to_vec());
    };
    let mut map: BTreeMap<(u32, i32), i32> = pending
        .iter()
        .map(|&(f, sc, rs)| ((f, sc), rs))
        .collect();
    for op in ops {
        let marker = (func_idx, op.scope);
        if op.entering {
            map.insert(marker, op.reason);
        } else {
            if let Some(&existing) = map.get(&marker) {
                if existing != op.reason {
                    return None;
                }
            }
            map.remove(&marker);
        }
    }
    Some(map.into_iter().map(|((f, sc), rs)| (f, sc, rs)).collect())
}

// ---------------------------------------------------------------------------
// Dense bitset for component backward liveness & kills
// ---------------------------------------------------------------------------

#[derive(Clone, PartialEq, Eq)]
struct BitSet {
    words: Vec<u64>,
}

impl BitSet {
    fn new(bits: usize) -> Self {
        Self {
            words: vec![0u64; (bits + 63) / 64],
        }
    }

    #[inline]
    fn set(&mut self, bit: usize) {
        self.words[bit >> 6] |= 1u64 << (bit & 63);
    }

    #[inline]
    fn contains(&self, bit: usize) -> bool {
        (self.words[bit >> 6] & (1u64 << (bit & 63))) != 0
    }

    #[inline]
    fn or_assign(&mut self, other: &BitSet) {
        for (a, &b) in self.words.iter_mut().zip(&other.words) {
            *a |= b;
        }
    }

    #[inline]
    fn clear(&mut self) {
        self.words.fill(0);
    }
}

// ---------------------------------------------------------------------------
// Compact event index per file for pattern span resolution
// ---------------------------------------------------------------------------

struct FileEventIndex {
    /// Node indices excluding Control, FunctionEntry, ArgOut, ParamOut, sorted by start_byte.
    sorted_by_start: Vec<(usize, u32)>,
    /// Map from `call_id` to `call_result` node index.
    completions: FxHashMap<u32, u32>,
    /// Order index within the file for tie-breaking.
    order: FxHashMap<u32, u32>,
}

impl FileEventIndex {
    fn build(nodes: &[u32], events: &[EventNode]) -> Self {
        let mut sorted_by_start = Vec::new();
        let mut completions = FxHashMap::default();
        let mut order = FxHashMap::default();
        for (pos, &node_idx) in nodes.iter().enumerate() {
            let ev = &events[node_idx as usize];
            order.insert(node_idx, pos as u32);
            if ev.role == Role::CallResult {
                if let Some(cid) = ev.call_id() {
                    completions.insert(cid, node_idx);
                }
            }
            if !matches!(ev.role, Role::Control | Role::FunctionEntry) && !ev.role.is_object_role() {
                sorted_by_start.push((ev.start_byte, node_idx));
            }
        }
        sorted_by_start.sort_by_key(|&(sb, _)| sb);
        Self {
            sorted_by_start,
            completions,
            order,
        }
    }

    fn within(&self, start_byte: usize, end_byte: usize) -> Vec<u32> {
        let begin = self.sorted_by_start.partition_point(|&(sb, _)| sb < start_byte);
        let end = self.sorted_by_start.partition_point(|&(sb, _)| sb <= end_byte);
        let mut slice: Vec<u32> = self.sorted_by_start[begin..end]
            .iter()
            .map(|&(_, idx)| idx)
            .collect();
        slice.sort_by_key(|idx| self.order[idx]);
        slice
    }
}

// ---------------------------------------------------------------------------
// Walk state & BFS over value / control graphs
// ---------------------------------------------------------------------------

#[derive(Clone, PartialEq, Eq, Hash)]
struct WalkState {
    node: u32,
    stack: Vec<(u32, u32)>,
    pending: Vec<(u32, i32, i32)>,
    part: String,
}

#[allow(clippy::too_many_arguments)]
fn walk_graph(
    start: u32,
    adjacency: &[Vec<(u32, EdgeKind)>],
    events: &[EventNode],
    strings: &[Vec<String>],
    is_control: bool,
    interprocedural: bool,
    max_call_depth: Option<usize>,
    initial_states: Option<Vec<WalkState>>,
) -> (Vec<WalkState>, Vec<Option<usize>>) {
    let initial = initial_states.unwrap_or_else(|| {
        vec![WalkState {
            node: start,
            stack: Vec::new(),
            pending: Vec::new(),
            part: String::new(),
        }]
    });
    let mut states: Vec<WalkState> = Vec::with_capacity(initial.len().max(16));
    let mut predecessors: Vec<Option<usize>> = Vec::with_capacity(initial.len().max(16));
    let mut seen: FxHashMap<WalkState, usize> = FxHashMap::default();
    let mut queue: VecDeque<usize> = VecDeque::new();

    for st in initial {
        if !seen.contains_key(&st) {
            let idx = states.len();
            seen.insert(st.clone(), idx);
            states.push(st);
            predecessors.push(None);
            queue.push_back(idx);
        }
    }

    while let Some(cur_idx) = queue.pop_front() {
        let node = states[cur_idx].node;
        let outgoing = &adjacency[node as usize];
        if outgoing.is_empty() {
            continue;
        }
        // Snapshot fields so we don't hold immutable borrow across `states.push`.
        let cur_stack = states[cur_idx].stack.clone();
        let cur_pending = states[cur_idx].pending.clone();
        let cur_part = states[cur_idx].part.clone();
        let src_event = &events[node as usize];

        for (target, kind) in outgoing {
            let allowed = if is_control {
                kind.is_control_allowed(interprocedural)
            } else {
                kind.is_value_allowed(interprocedural)
            };
            if !allowed {
                continue;
            }
            let tgt_event = &events[*target as usize];
            let next_part = if !cur_part.is_empty() || kind.is_store() {
                match field_step(kind, src_event, tgt_event, &cur_part, strings) {
                    Some(p) => p,
                    None => continue,
                }
            } else {
                cur_part.clone()
            };
            let Some(next_stack) = call_transition(kind, src_event, tgt_event, &cur_stack, max_call_depth) else {
                continue;
            };
            let Some(next_pending) = finally_transition(kind, src_event.func_idx, &cur_pending) else {
                continue;
            };
            let next_state = WalkState {
                node: *target,
                stack: next_stack,
                pending: next_pending,
                part: next_part,
            };
            if seen.contains_key(&next_state) {
                continue;
            }
            let next_idx = states.len();
            seen.insert(next_state.clone(), next_idx);
            states.push(next_state);
            predecessors.push(Some(cur_idx));
            queue.push_back(next_idx);
        }
    }

    (states, predecessors)
}

fn path_to_state(mut state_idx: usize, states: &[WalkState], predecessors: &[Option<usize>]) -> Vec<u32> {
    let mut path = vec![states[state_idx].node];
    while let Some(prev) = predecessors[state_idx] {
        state_idx = prev;
        path.push(states[state_idx].node);
    }
    path.reverse();
    path
}

fn can_reach(
    start: u32,
    target: u32,
    adjacency: &[Vec<(u32, EdgeKind)>],
    events: &[EventNode],
    strings: &[Vec<String>],
    interprocedural: bool,
    max_call_depth: Option<usize>,
) -> bool {
    let (states, _) = walk_graph(start, adjacency, events, strings, false, interprocedural, max_call_depth, None);
    states.iter().any(|st| st.node == target && st.part.is_empty())
}

// ---------------------------------------------------------------------------
// Component-level exact control + value correlation walker
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, PartialEq, Eq)]
enum TransitionKind {
    Enter(u32),
    Return(u32),
}

type FrozenValues = Vec<(u32, String, u32)>;
type CorrelatedState = (u32, FrozenValues, Vec<u32>, Vec<(u32, i32, i32)>);

struct ComponentWalker {
    nodes: Vec<u32>,
    global_to_local: FxHashMap<u32, u32>,
    function: Vec<u32>,
    incoming: Vec<Vec<u32>>,
    successors: Vec<Vec<u32>>,
    call_targets: FxHashMap<u32, FxHashSet<u32>>,
    call_results: FxHashMap<u32, u32>,
    parameter_inputs: FxHashMap<u32, FxHashMap<u32, Vec<u32>>>,
    transitions: FxHashMap<(u32, u32), TransitionKind>,
    final_actions: FxHashMap<(u32, u32), Vec<EdgeKind>>,
    resolved_results: FxHashSet<u32>,
    edge_kinds: FxHashMap<(u32, u32), Vec<EdgeKind>>,
    validators: Vec<Vec<u32>>,
    scopes: FxHashSet<u32>,
    outputs: FxHashSet<u32>,
    kills: Vec<BitSet>,
    live: Vec<BitSet>,
}

impl ComponentWalker {
    #[allow(clippy::too_many_arguments)]
    fn build(
        scope_funcs: &FxHashSet<u32>,
        engine: &FlowEngineInner,
        sanitizers: &[(u32, u32)], // (node, control_node)
        scope_sanitizers: &[u32],  // control_node
        return_sanitizers: &[u32], // node
        returns_normally_cache: &mut FxHashMap<u32, bool>,
    ) -> Self {
        let mut nodes = Vec::new();
        for &func_idx in scope_funcs {
            if let Some(members) = engine.func_members.get(func_idx as usize) {
                nodes.extend_from_slice(members);
            }
        }
        nodes.sort_unstable();
        let count = nodes.len();
        let mut global_to_local: FxHashMap<u32, u32> = FxHashMap::with_capacity_and_hasher(count, Default::default());
        for (idx, &gnode) in nodes.iter().enumerate() {
            global_to_local.insert(gnode, idx as u32);
        }

        let function: Vec<u32> = nodes.iter().map(|&gn| engine.events[gn as usize].func_idx).collect();
        let mut incoming_sets: Vec<FxHashSet<u32>> = vec![FxHashSet::default(); count];
        let mut succ_sets: Vec<FxHashSet<u32>> = vec![FxHashSet::default(); count];
        let mut pred_sets: Vec<FxHashSet<u32>> = vec![FxHashSet::default(); count];
        let mut bindings: FxHashMap<(u32, String), BitSet> = FxHashMap::default();
        let mut functions: FxHashMap<u32, Vec<u32>> = FxHashMap::default();
        let mut call_targets: FxHashMap<u32, FxHashSet<u32>> = FxHashMap::default();
        let mut parameter_inputs_set: FxHashMap<u32, FxHashMap<u32, FxHashSet<u32>>> = FxHashMap::default();
        let mut transitions: FxHashMap<(u32, u32), TransitionKind> = FxHashMap::default();
        let mut final_actions: FxHashMap<(u32, u32), Vec<EdgeKind>> = FxHashMap::default();
        let mut resolved_results: FxHashSet<u32> = FxHashSet::default();
        let mut opaque_results: FxHashSet<u32> = FxHashSet::default();
        let mut call_results: FxHashMap<u32, u32> = FxHashMap::default();
        let mut edge_kinds: FxHashMap<(u32, u32), Vec<EdgeKind>> = FxHashMap::default();

        for (idx, &gnode) in nodes.iter().enumerate() {
            let local_idx = idx as u32;
            let ev = &engine.events[gnode as usize];
            functions.entry(function[idx]).or_default().push(local_idx);
            if ev.role == Role::CallResult {
                if let Some(cid) = ev.call_id() {
                    if let Some(call_gnode) = engine.node_of(ev.file_idx, cid) {
                        if let Some(&call_local) = global_to_local.get(&call_gnode) {
                            call_results.insert(call_local, local_idx);
                        }
                    }
                }
            }
            if ev.role.is_binding_role() {
                if let Some(path) = ev.binding(&engine.file_strings) {
                    bindings
                        .entry((function[idx], path.to_owned()))
                        .or_insert_with(|| BitSet::new(count))
                        .set(idx);
                }
            }
            for (target_gnode, kind) in &engine.value_adj[gnode as usize] {
                if kind.is_call_edge() && !engine.interprocedural {
                    continue;
                }
                let Some(&target_local) = global_to_local.get(target_gnode) else {
                    continue;
                };
                incoming_sets[target_local as usize].insert(local_idx);
                let ek = edge_kinds.entry((local_idx, target_local)).or_default();
                if !ek.contains(kind) {
                    ek.push(kind.clone());
                }
                match kind {
                    EdgeKind::CallInput => {
                        opaque_results.insert(target_local);
                    }
                    EdgeKind::CallArg => {
                        if let Some(cid) = ev.call_id() {
                            if let Some(call_gnode) = engine.node_of(ev.file_idx, cid) {
                                if let Some(&marker) = global_to_local.get(&call_gnode) {
                                    call_targets
                                        .entry(marker)
                                        .or_default()
                                        .insert(function[target_local as usize]);
                                    parameter_inputs_set
                                        .entry(target_local)
                                        .or_default()
                                        .entry(marker)
                                        .or_default()
                                        .insert(local_idx);
                                }
                            }
                        }
                    }
                    EdgeKind::CallReturn => {
                        let target_ev = &engine.events[*target_gnode as usize];
                        if let Some(cid) = target_ev.call_id() {
                            if let Some(call_gnode) = engine.node_of(target_ev.file_idx, cid) {
                                if let Some(&marker) = global_to_local.get(&call_gnode) {
                                    call_targets.entry(marker).or_default().insert(function[idx]);
                                    succ_sets[idx].insert(target_local);
                                    transitions.insert((local_idx, target_local), TransitionKind::Return(marker));
                                    resolved_results.insert(target_local);
                                }
                            }
                        }
                    }
                    _ => {}
                }
            }
            for (target_gnode, kind) in &engine.control_adj[gnode as usize] {
                if kind.is_control() {
                    if let Some(&target_local) = global_to_local.get(target_gnode) {
                        succ_sets[idx].insert(target_local);
                        let fa = final_actions.entry((local_idx, target_local)).or_default();
                        if !fa.contains(kind) {
                            fa.push(kind.clone());
                        }
                    }
                }
            }
        }

        let mut completes = |call_gnode: u32| -> bool {
            let ev = &engine.events[call_gnode as usize];
            let Some(callees) = engine.callees.get(&(ev.file_idx, ev.event_id)) else {
                return false;
            };
            for &callee_func in callees {
                if !scope_funcs.contains(&callee_func) {
                    if engine.returns_normally(callee_func, returns_normally_cache) {
                        return true;
                    }
                }
            }
            false
        };

        for (&marker, &result) in &call_results {
            let call_gnode = nodes[marker as usize];
            let ev = &engine.events[call_gnode as usize];
            if !call_targets.contains_key(&marker)
                && engine.callees.get(&(ev.file_idx, ev.event_id)).is_some_and(|s| !s.is_empty())
                && !completes(call_gnode)
            {
                succ_sets[marker as usize].remove(&result);
            }
        }
        for (&marker, targets) in &call_targets {
            if let Some(&result) = call_results.get(&marker) {
                resolved_results.insert(result);
                if !completes(nodes[marker as usize]) {
                    succ_sets[marker as usize].remove(&result);
                }
            }
            for &target_func in targets {
                if let Some(members) = functions.get(&target_func) {
                    if let Some(&entry) = members.iter().min_by_key(|&&i| engine.events[nodes[i as usize] as usize].ordinal) {
                        succ_sets[marker as usize].insert(entry);
                        transitions.insert((marker, entry), TransitionKind::Enter(marker));
                    }
                }
            }
        }
        for opq in &opaque_results {
            resolved_results.remove(opq);
        }

        for (idx, targets) in succ_sets.iter().enumerate() {
            for &target in targets {
                pred_sets[target as usize].insert(idx as u32);
            }
        }

        let mut validators: Vec<Vec<u32>> = vec![Vec::new(); count];
        for &(snode, cnode) in sanitizers {
            if let (Some(&sl), Some(&cl)) = (global_to_local.get(&snode), global_to_local.get(&cnode)) {
                if !validators[cl as usize].contains(&sl) {
                    validators[cl as usize].push(sl);
                }
            }
        }
        let scopes: FxHashSet<u32> = scope_sanitizers
            .iter()
            .filter_map(|cn| global_to_local.get(cn).copied())
            .collect();
        let outputs: FxHashSet<u32> = return_sanitizers
            .iter()
            .filter_map(|sn| global_to_local.get(sn).copied())
            .collect();

        let mut bindings_by_func: FxHashMap<u32, Vec<(String, BitSet)>> = FxHashMap::default();
        for ((func_idx, path), mask) in bindings {
            if !path.is_empty() {
                bindings_by_func.entry(func_idx).or_default().push((path, mask));
            }
        }

        let mut kills: Vec<BitSet> = Vec::with_capacity(count);
        for (idx, &gnode) in nodes.iter().enumerate() {
            let mut mask = BitSet::new(count);
            let ev = &engine.events[gnode as usize];
            if ev.role.is_kill_role() {
                if let Some(name) = ev.binding(&engine.file_strings) {
                    if let Some(func_bindings) = bindings_by_func.get(&function[idx]) {
                        for (other_path, other_mask) in func_bindings {
                            if below(other_path, name) {
                                mask.or_assign(other_mask);
                            }
                        }
                    }
                }
            }
            kills.push(mask);
        }

        let incoming: Vec<Vec<u32>> = incoming_sets
            .into_iter()
            .map(|s| {
                let mut v: Vec<u32> = s.into_iter().collect();
                v.sort_unstable();
                v
            })
            .collect();
        let successors: Vec<Vec<u32>> = succ_sets
            .into_iter()
            .map(|s| {
                let mut v: Vec<u32> = s.into_iter().collect();
                v.sort_unstable();
                v
            })
            .collect();
        let predecessors: Vec<Vec<u32>> = pred_sets
            .into_iter()
            .map(|s| s.into_iter().collect())
            .collect();

        let mut required: Vec<BitSet> = Vec::with_capacity(count);
        for idx in 0..count {
            let mut bs = BitSet::new(count);
            for &i in &incoming[idx] {
                bs.set(i as usize);
            }
            for &i in &validators[idx] {
                bs.set(i as usize);
            }
            required.push(bs);
        }

        // Backward liveness fixpoint over BitSets
        let mut live = required.clone();
        let mut pending: VecDeque<usize> = (0..count).rev().collect();
        let mut queued: Vec<bool> = vec![true; count];
        let mut after = BitSet::new(count);
        let mut before = BitSet::new(count);
        while let Some(idx) = pending.pop_front() {
            queued[idx] = false;
            after.clear();
            for &target in &successors[idx] {
                after.or_assign(&live[target as usize]);
            }
            let kill_words = &kills[idx].words;
            let req_words = &required[idx].words;
            let self_word = idx >> 6;
            let self_bit = 1u64 << (idx & 63);
            let mut changed = false;
            for w in 0..after.words.len() {
                let mut km = kill_words[w];
                if w == self_word {
                    km |= self_bit;
                }
                let val = req_words[w] | (after.words[w] & !km);
                if val != live[idx].words[w] {
                    changed = true;
                }
                before.words[w] = val;
            }
            if changed {
                live[idx].words.copy_from_slice(&before.words);
                for &prev in &predecessors[idx] {
                    let pu = prev as usize;
                    if !queued[pu] {
                        queued[pu] = true;
                        pending.push_back(pu);
                    }
                }
            }
        }

        let parameter_inputs: FxHashMap<u32, FxHashMap<u32, Vec<u32>>> = parameter_inputs_set
            .into_iter()
            .map(|(k, m)| {
                let inner = m
                    .into_iter()
                    .map(|(mk, s)| (mk, s.into_iter().collect()))
                    .collect();
                (k, inner)
            })
            .collect();

        Self {
            nodes,
            global_to_local,
            function,
            incoming,
            successors,
            call_targets,
            call_results,
            parameter_inputs,
            transitions,
            final_actions,
            resolved_results,
            edge_kinds,
            validators,
            scopes,
            outputs,
            kills,
            live,
        }
    }

    fn thaw(frozen: &[(u32, String, u32)]) -> BTreeMap<u32, BTreeMap<String, u32>> {
        let mut values: BTreeMap<u32, BTreeMap<String, u32>> = BTreeMap::new();
        for (idx, part, id) in frozen {
            values.entry(*idx).or_default().insert(part.clone(), *id);
        }
        values
    }

    fn advance(
        &self,
        index: u32,
        mut values: BTreeMap<u32, BTreeMap<String, u32>>,
        stack: &[u32],
        source_local: u32,
        events: &[EventNode],
        strings: &[Vec<String>],
    ) -> (BTreeMap<u32, BTreeMap<String, u32>>, Vec<u32>) {
        let inputs: &[u32] = if let Some(by_marker) = self.parameter_inputs.get(&index) {
            if let Some(&top) = stack.last() {
                by_marker.get(&top).map(Vec::as_slice).unwrap_or(&[])
            } else {
                &[]
            }
        } else {
            &self.incoming[index as usize]
        };

        let parents: Vec<u32> = inputs
            .iter()
            .copied()
            .filter(|i| values.contains_key(i))
            .collect();
        let event = &events[self.nodes[index as usize] as usize];
        let mut arrived: BTreeMap<String, FxHashSet<u32>> = BTreeMap::new();
        for &parent in &parents {
            let origin = &events[self.nodes[parent as usize] as usize];
            if let Some(parts) = values.get(&parent) {
                if let Some(kinds) = self.edge_kinds.get(&(parent, index)) {
                    for (part, &identity) in parts {
                        for kind in kinds {
                            let reached = if !part.is_empty() || kind.is_store() {
                                match field_step(kind, origin, event, part, strings) {
                                    Some(r) => r,
                                    None => continue,
                                }
                            } else {
                                part.clone()
                            };
                            arrived.entry(reached).or_default().insert(identity);
                        }
                    }
                }
            }
        }

        let fresh = values
            .values()
            .flat_map(|parts| parts.values())
            .copied()
            .max()
            .map_or(0, |m| m + 1);

        let derived = matches!(event.role, Role::Evaluate | Role::Mutation)
            || (event.role == Role::CallResult && !self.resolved_results.contains(&index));

        let mut cleaned: FxHashSet<u32> = FxHashSet::default();
        for &v in &self.validators[index as usize] {
            if let Some(parts) = values.get(&v) {
                if let Some(&id) = parts.get("") {
                    cleaned.insert(id);
                }
            }
        }

        let kill_mask = &self.kills[index as usize];
        let mut kept: BTreeMap<u32, BTreeMap<String, u32>> = BTreeMap::new();
        for (i, parts) in values.into_iter() {
            if kill_mask.contains(i as usize) {
                continue;
            }
            if cleaned.is_empty() {
                if !parts.is_empty() {
                    kept.insert(i, parts);
                }
            } else {
                let filtered: BTreeMap<String, u32> = parts
                    .into_iter()
                    .filter(|(_, id)| !cleaned.contains(id))
                    .collect();
                if !filtered.is_empty() {
                    kept.insert(i, filtered);
                }
            }
        }
        values = kept;

        if index == source_local {
            let mut m = BTreeMap::new();
            m.insert(String::new(), fresh);
            values.insert(index, m);
        } else if !arrived.is_empty() && !self.outputs.contains(&index) && cleaned.is_empty() {
            let mut m = BTreeMap::new();
            for (offset, (part, identities)) in arrived.into_iter().enumerate() {
                let id = if derived || identities.len() != 1 {
                    fresh + offset as u32
                } else {
                    *identities.iter().next().unwrap()
                };
                m.insert(part, id);
            }
            values.insert(index, m);
        }

        if self.scopes.contains(&index) {
            values.clear();
        }
        (values, parents)
    }

    /// Returns `None` if correlation hit recursion or state-space budget limit,
    /// or `Some(map of sink_gnode -> witness path of global node ids)`.
    fn walk(
        &self,
        source_gnode: u32,
        source_file_idx: u32,
        source_start_byte: usize,
        source_end_byte: usize,
        sinks: &FxHashSet<u32>,
        sanitizers_with_spans: &[(u32, u32, usize, usize)], // (node, file_idx, sb, eb)
        engine: &FlowEngineInner,
        max_call_depth: Option<usize>,
        value_state_limit: usize,
    ) -> Option<FxHashMap<u32, Vec<u32>>> {
        let &source_local = self.global_to_local.get(&source_gnode)?;
        if self.outputs.contains(&source_local)
            || engine.source_starts_clean(
                source_gnode,
                source_file_idx,
                source_start_byte,
                source_end_byte,
                sanitizers_with_spans,
                max_call_depth,
            )
        {
            return Some(FxHashMap::default());
        }

        let wanted: FxHashSet<u32> = sinks
            .iter()
            .filter_map(|gn| self.global_to_local.get(gn).copied())
            .collect();
        let initial: CorrelatedState = (source_local, Vec::new(), Vec::new(), Vec::new());
        let mut states: Vec<CorrelatedState> = vec![initial.clone()];
        let mut previous: Vec<Option<usize>> = vec![None];
        let mut state_ids: FxHashMap<CorrelatedState, usize> = FxHashMap::default();
        state_ids.insert(initial, 0);
        let mut queue: VecDeque<usize> = VecDeque::new();
        queue.push_back(0);
        let mut visited_nodes: FxHashSet<u32> = FxHashSet::default();
        visited_nodes.insert(source_local);
        let mut paths: FxHashMap<u32, Vec<u32>> = FxHashMap::default();

        while let Some(state_idx) = queue.pop_front() {
            let (index, frozen, stack, pending_finally) = {
                let s = &states[state_idx];
                (s.0, s.1.clone(), s.2.clone(), s.3.clone())
            };
            let (values, _) = self.advance(index, Self::thaw(&frozen), &stack, source_local, &engine.events, &engine.file_strings);
            let gnode = self.nodes[index as usize];
            if wanted.contains(&index)
                && values.get(&index).is_some_and(|parts| parts.contains_key(""))
                && !paths.contains_key(&gnode)
            {
                let mut route = Vec::new();
                let mut cur = Some(state_idx);
                while let Some(ci) = cur {
                    route.push(ci);
                    cur = previous[ci];
                }
                route.reverse();
                // Provenance: local_idx -> (len, gnode, prev_local_or_none)
                let mut prov_nodes: Vec<(usize, u32, Option<usize>)> = Vec::new();
                let mut prov_by_step: FxHashMap<u32, usize> = FxHashMap::default();
                for &ci in &route {
                    let (step, ref snap, ref frame, _) = states[ci];
                    let (active, parents) = self.advance(step, Self::thaw(snap), frame, source_local, &engine.events, &engine.file_strings);
                    if step == source_local {
                        let pid = prov_nodes.len();
                        prov_nodes.push((1, source_gnode, None));
                        prov_by_step.insert(step, pid);
                    } else if active.contains_key(&step) {
                        let best_parent = parents
                            .iter()
                            .filter_map(|p| prov_by_step.get(p).copied())
                            .min_by_key(|&pid| prov_nodes[pid].0);
                        if let Some(best_pid) = best_parent {
                            let new_len = prov_nodes[best_pid].0 + 1;
                            let pid = prov_nodes.len();
                            prov_nodes.push((new_len, self.nodes[step as usize], Some(best_pid)));
                            prov_by_step.insert(step, pid);
                        }
                    }
                }
                if let Some(&end_pid) = prov_by_step.get(&index) {
                    let mut path = Vec::new();
                    let mut cur_p = Some(end_pid);
                    while let Some(pid) = cur_p {
                        path.push(prov_nodes[pid].1);
                        cur_p = prov_nodes[pid].2;
                    }
                    path.reverse();
                    paths.insert(gnode, path);
                    if paths.len() == wanted.len() {
                        return Some(paths);
                    }
                }
            }
            if values.is_empty() {
                continue;
            }
            let src_func = self.function[index as usize];
            for &target in &self.successors[index as usize] {
                let transition = self.transitions.get(&(index, target)).copied();
                let mut next_stack = stack.clone();
                let mut filtered_carried: Option<BTreeMap<u32, BTreeMap<String, u32>>> = None;

                match transition {
                    Some(TransitionKind::Enter(marker)) => {
                        let target_func = self.function[target as usize];
                        if target_func == src_func
                            || stack.iter().any(|&m| self.function[m as usize] == target_func)
                        {
                            return None;
                        }
                        if max_call_depth.is_some_and(|d| stack.len() >= d) {
                            continue;
                        }
                        next_stack.push(marker);
                        let c: BTreeMap<u32, BTreeMap<String, u32>> = values
                            .iter()
                            .filter(|(&i, _)| self.function[i as usize] != target_func)
                            .map(|(&i, v)| (i, v.clone()))
                            .collect();
                        filtered_carried = Some(c);
                    }
                    Some(TransitionKind::Return(marker)) => {
                        if let Some(&top) = stack.last() {
                            if top != marker {
                                continue;
                            }
                            next_stack.pop();
                        }
                    }
                    None => {
                        if let Some(bypassed) = self.call_targets.get(&index) {
                            if self.call_results.get(&index) == Some(&target) {
                                let c: BTreeMap<u32, BTreeMap<String, u32>> = values
                                    .iter()
                                    .filter(|(&i, _)| !bypassed.contains(&self.function[i as usize]))
                                    .map(|(&i, v)| (i, v.clone()))
                                    .collect();
                                filtered_carried = Some(c);
                            }
                        }
                    }
                }
                let carried_ref = filtered_carried.as_ref().unwrap_or(&values);
                let live_target = &self.live[target as usize];
                let actions_slice: &[EdgeKind] = self
                    .final_actions
                    .get(&(index, target))
                    .map(Vec::as_slice)
                    .unwrap_or(&[EdgeKind::Control]);

                // Renumber carried values once per target (shared across actions)
                let mut names: FxHashMap<u32, u32> = FxHashMap::default();
                let mut next_frozen: FrozenValues = Vec::new();
                for (&i, parts) in carried_ref {
                    if live_target.contains(i as usize) {
                        for (part, &identity) in parts {
                            let next_id = names.len() as u32;
                            let id = *names.entry(identity).or_insert(next_id);
                            next_frozen.push((i, part.clone(), id));
                        }
                    }
                }

                let is_enter = matches!(transition, Some(TransitionKind::Enter(_)));
                let target_func = self.function[target as usize];

                for action in actions_slice {
                    let Some(mut next_pending) = finally_transition(action, src_func, &pending_finally) else {
                        continue;
                    };
                    if is_enter {
                        next_pending.retain(|&(f, _, _)| f != target_func);
                    }
                    let next_state = (target, next_frozen.clone(), next_stack.clone(), next_pending);
                    if !state_ids.contains_key(&next_state) {
                        if state_ids.len() - visited_nodes.len() >= value_state_limit {
                            return None;
                        }
                        let new_idx = states.len();
                        visited_nodes.insert(target);
                        state_ids.insert(next_state.clone(), new_idx);
                        states.push(next_state);
                        previous.push(Some(state_idx));
                        queue.push_back(new_idx);
                    }
                }
            }
        }

        Some(paths)
    }
}

// ---------------------------------------------------------------------------
// Core FlowEngine graph container
// ---------------------------------------------------------------------------

/// One reported flow: indices into the rule's `sources` and `sinks`, whether
/// the witness crosses a call, and the witness as event nodes.
struct FlowHit {
    source_idx: usize,
    sink_idx: usize,
    via_call: bool,
    path: Vec<u32>,
}

struct CallInput {
    callee_qn: String,
    file_path: String,
    line: i64,
    col: i64,
}

struct SymbolInput {
    qualified_name: String,
    file_path: String,
    name: String,
    kind: String,
    line: i64,
    end_line: i64,
}

struct LangMeta {
    ext_to_lang: FxHashMap<String, String>,
    constructors: FxHashMap<String, Vec<String>>,
    parent_receivers: FxHashMap<String, String>,
    container_mutations: FxHashMap<String, FxHashSet<String>>,
    forced_language: Option<String>,
}

impl LangMeta {
    fn language_for_path(&self, path: &str) -> &str {
        if let Some(ref lang) = self.forced_language {
            return lang.as_str();
        }
        let ext = std::path::Path::new(path)
            .extension()
            .and_then(|e| e.to_str())
            .unwrap_or("");
        self.ext_to_lang
            .get(ext)
            .map(String::as_str)
            .unwrap_or("python")
    }
}

struct FlowEngineInner {
    interprocedural: bool,
    file_paths: Vec<String>,
    file_strings: Vec<Vec<String>>,
    file_to_idx: FxHashMap<String, u32>,
    func_ids: Vec<String>,
    func_names: Vec<String>,
    events: Vec<EventNode>,
    file_event_lookup: Vec<FileEventLookup>,
    value_adj: Vec<Vec<(u32, EdgeKind)>>,
    control_adj: Vec<Vec<(u32, EdgeKind)>>,
    reverse_value_adj: Vec<Vec<(u32, EdgeKind)>>,
    file_indices: Vec<FileEventIndex>,
    func_members: Vec<Vec<u32>>,
    func_component_id: Vec<u32>,
    components: Vec<Vec<u32>>,
    callees: FxHashMap<(u32, u32), FxHashSet<u32>>,
    finally_functions: FxHashSet<u32>,
    stats: EngineStats,
}

struct DecodedFileWork {
    path: String,
    file: CompactFlowFile,
    role_table: Vec<Role>,
    edge_kind_table: Vec<Option<EdgeKind>>,
    local_func_ids: Vec<u32>,
    local_func_names: Vec<u32>,
    event_local_funcs: Vec<u32>,
}

impl FlowEngineInner {
    #[inline]
    fn node_of(&self, file_idx: u32, event_id: u32) -> Option<u32> {
        self.file_event_lookup.get(file_idx as usize)?.get(event_id)
    }

    fn build(
        flow_blobs: Vec<(String, Vec<u8>)>,
        calls: Vec<CallInput>,
        symbols: Vec<SymbolInput>,
        lang_meta: LangMeta,
        interprocedural: bool,
    ) -> Result<Self, String> {
        // Decode all flow blobs and pre-parse per-file role/edge-kind tables & local functions in parallel!
        let decoded: Vec<DecodedFileWork> = flow_blobs
            .into_par_iter()
            .map(|(path, payload)| {
                let file = decode_compact(&payload)?;
                let nstrings = file.strings.len();
                let mut role_table = vec![Role::Other; nstrings];
                let mut edge_kind_table: Vec<Option<EdgeKind>> = vec![None; nstrings];
                let mut func_map: FxHashMap<u32, u32> = FxHashMap::default();
                let mut local_func_ids: Vec<u32> = Vec::new();
                let mut local_func_names: Vec<u32> = Vec::new();
                let mut event_local_funcs: Vec<u32> = Vec::with_capacity(file.events.len());
                let mut seen_role = vec![false; nstrings];
                for ev in &file.events {
                    let rs = ev.role_str as usize;
                    if !seen_role[rs] {
                        seen_role[rs] = true;
                        role_table[rs] = Role::from_str(&file.strings[rs]);
                    }
                    let lfid = match func_map.get(&ev.func_id_str) {
                        Some(&id) => id,
                        None => {
                            let id = local_func_ids.len() as u32;
                            func_map.insert(ev.func_id_str, id);
                            local_func_ids.push(ev.func_id_str);
                            local_func_names.push(ev.func_name_str);
                            id
                        }
                    };
                    event_local_funcs.push(lfid);
                }
                for e in &file.edges {
                    let ks = e.kind_str as usize;
                    if edge_kind_table[ks].is_none() {
                        edge_kind_table[ks] = Some(EdgeKind::parse(&file.strings[ks]));
                    }
                }
                Ok(DecodedFileWork {
                    path,
                    file,
                    role_table,
                    edge_kind_table,
                    local_func_ids,
                    local_func_names,
                    event_local_funcs,
                })
            })
            .collect::<Result<Vec<_>, String>>()?;

        let num_files = decoded.len();
        let total_events: usize = decoded.iter().map(|d| d.file.events.len()).sum();
        let total_funcs: usize = decoded.iter().map(|d| d.local_func_ids.len()).sum();

        let mut file_paths: Vec<String> = Vec::with_capacity(num_files);
        let mut file_strings: Vec<Vec<String>> = Vec::with_capacity(num_files);
        let mut file_to_idx: FxHashMap<String, u32> =
            FxHashMap::with_capacity_and_hasher(num_files, Default::default());
        let mut func_ids: Vec<String> = Vec::with_capacity(total_funcs);
        let mut func_names: Vec<String> = Vec::with_capacity(total_funcs);
        let mut events: Vec<EventNode> = Vec::with_capacity(total_events);
        let mut file_event_lookup: Vec<FileEventLookup> = Vec::with_capacity(num_files);
        let mut nodes_per_file: Vec<Vec<u32>> = Vec::with_capacity(num_files);
        let mut raw_edges_by_file: Vec<(u32, Vec<CompactFlowEdge>, Vec<Option<EdgeKind>>)> =
            Vec::with_capacity(num_files);

        // First pass: assign dense node IDs & function IDs with ZERO per-event heap allocations!
        for work in decoded {
            let file_idx = file_paths.len() as u32;
            let func_base = func_ids.len() as u32;
            file_paths.push(work.path.clone());
            file_to_idx.insert(work.path, file_idx);

            for &fid_str in &work.local_func_ids {
                func_ids.push(work.file.strings[fid_str as usize].clone());
            }
            for &fname_str in &work.local_func_names {
                func_names.push(work.file.strings[fname_str as usize].clone());
            }

            let mut file_nodes = Vec::with_capacity(work.file.events.len());
            for (ev, lfid) in work.file.events.into_iter().zip(work.event_local_funcs) {
                let node_idx = events.len() as u32;
                let role = work.role_table[ev.role_str as usize];
                events.push(EventNode {
                    file_idx,
                    event_id: ev.event_id,
                    func_idx: func_base + lfid,
                    role,
                    role_str: ev.role_str,
                    var_str: ev.var_str,
                    access_path_str: ev.access_path_str,
                    start_byte: ev.start_byte,
                    end_byte: ev.end_byte,
                    start_line: ev.start_line,
                    start_col: ev.start_col,
                    end_line: ev.end_line,
                    end_col: ev.end_col,
                    ordinal: ev.ordinal,
                    call_id: ev.call_id,
                    arg_index: ev.arg_index,
                    arg_name_str: ev.arg_name_str,
                });
                file_nodes.push(node_idx);
            }
            file_event_lookup.push(FileEventLookup::build(&events, &file_nodes));
            nodes_per_file.push(file_nodes);
            file_strings.push(work.file.strings);
            raw_edges_by_file.push((file_idx, work.file.edges, work.edge_kind_table));
        }

        let num_nodes = events.len();
        let num_funcs = func_ids.len();
        let mut value_adj: Vec<Vec<(u32, EdgeKind)>> = vec![Vec::new(); num_nodes];
        let mut control_adj: Vec<Vec<(u32, EdgeKind)>> = vec![Vec::new(); num_nodes];

        for (file_idx, edges, edge_kind_table) in raw_edges_by_file {
            let lookup = &file_event_lookup[file_idx as usize];
            for e in edges {
                let (Some(src), Some(tgt)) = (lookup.get(e.from_event), lookup.get(e.to_event)) else {
                    continue;
                };
                let Some(kind) = edge_kind_table[e.kind_str as usize].clone() else {
                    continue;
                };
                if kind.is_control() {
                    control_adj[src as usize].push((tgt, kind));
                } else {
                    if kind.is_call_edge() {
                        control_adj[src as usize].push((tgt, kind.clone()));
                    }
                    value_adj[src as usize].push((tgt, kind));
                }
            }
        }

        let mut func_members: Vec<Vec<u32>> = vec![Vec::new(); num_funcs];
        for (idx, ev) in events.iter().enumerate() {
            func_members[ev.func_idx as usize].push(idx as u32);
        }

        // Cross-file call linking
        let mut stats = EngineStats::default();
        let table = EventTable::new(&events);
        let resolved_calls = Self::add_cross_file_calls(
            &table,
            &file_paths,
            &file_strings,
            &file_to_idx,
            &func_names,
            &file_event_lookup,
            &func_members,
            &mut value_adj,
            &mut control_adj,
            &calls,
            &symbols,
            &lang_meta,
        );
        stats.link_event_scans = table.scans.get();
        stats.link_event_reads = table.reads.get();

        // Container mutations
        let table = EventTable::new(&events);
        Self::add_container_mutations(&table, &file_paths, &file_strings, &mut value_adj, &lang_meta);
        stats.container_event_scans = table.scans.get();
        stats.container_event_reads = table.reads.get();

        // Build call components + callees + finally_functions
        let mut func_neighbors_set: FxHashMap<u32, FxHashSet<u32>> = FxHashMap::default();
        let mut callees: FxHashMap<(u32, u32), FxHashSet<u32>> = FxHashMap::default();
        if interprocedural {
            for (src_idx, outgoing) in value_adj.iter().enumerate() {
                let src_func = events[src_idx].func_idx;
                for (tgt_idx, kind) in outgoing {
                    if kind.is_call_edge() {
                        let tgt_ev = &events[*tgt_idx as usize];
                        let tgt_func = tgt_ev.func_idx;
                        func_neighbors_set.entry(src_func).or_default().insert(tgt_func);
                        func_neighbors_set.entry(tgt_func).or_default().insert(src_func);
                        if matches!(kind, EdgeKind::CallReturn) {
                            if let Some(cid) = tgt_ev.call_id() {
                                callees.entry((tgt_ev.file_idx, cid)).or_default().insert(src_func);
                            }
                        }
                    }
                }
            }
        }
        let func_neighbors: FxHashMap<u32, Vec<u32>> = func_neighbors_set
            .into_iter()
            .map(|(k, v)| (k, v.into_iter().collect()))
            .collect();

        // Connected components over functions
        let mut func_component_id = vec![u32::MAX; num_funcs];
        let mut components: Vec<Vec<u32>> = Vec::new();
        for f in 0..num_funcs as u32 {
            if func_component_id[f as usize] != u32::MAX {
                continue;
            }
            let cid = components.len() as u32;
            let mut comp = vec![f];
            func_component_id[f as usize] = cid;
            let mut stack = vec![f];
            while let Some(cur) = stack.pop() {
                if let Some(nbrs) = func_neighbors.get(&cur) {
                    for &other in nbrs {
                        if func_component_id[other as usize] == u32::MAX {
                            func_component_id[other as usize] = cid;
                            comp.push(other);
                            stack.push(other);
                        }
                    }
                }
            }
            components.push(comp);
        }

        // Finally functions (whole connected components containing any ControlFinally edge)
        let mut finally_functions: FxHashSet<u32> = FxHashSet::default();
        for (idx, outgoing) in control_adj.iter().enumerate() {
            if outgoing.iter().any(|(_, k)| matches!(k, EdgeKind::ControlFinally(_))) {
                let cid = func_component_id[events[idx].func_idx as usize] as usize;
                for &f in &components[cid] {
                    finally_functions.insert(f);
                }
            }
        }

        // Prune opaque call edges into resolved calls when interprocedural
        if interprocedural && !resolved_calls.is_empty() {
            for outgoing in &mut value_adj {
                outgoing.retain(|(target, kind)| {
                    if matches!(kind, EdgeKind::CallInput) {
                        let ev = &events[*target as usize];
                        if let Some(cid) = ev.call_id() {
                            return !resolved_calls.contains(&(ev.file_idx, cid));
                        }
                    }
                    true
                });
            }
        }

        // Reverse value adjacency (built lazily or cheaply here — linear pass!)
        let mut reverse_value_adj: Vec<Vec<(u32, EdgeKind)>> = vec![Vec::new(); num_nodes];
        for (src, outgoing) in value_adj.iter().enumerate() {
            for (tgt, kind) in outgoing {
                if matches!(kind, EdgeKind::Reaching | EdgeKind::Transfer) {
                    reverse_value_adj[*tgt as usize].push((src as u32, kind.clone()));
                }
            }
        }

        let file_indices: Vec<FileEventIndex> = nodes_per_file
            .par_iter()
            .map(|nodes| FileEventIndex::build(nodes, &events))
            .collect();

        Ok(Self {
            interprocedural,
            file_paths,
            file_strings,
            file_to_idx,
            func_ids,
            func_names,
            events,
            file_event_lookup,
            value_adj,
            control_adj,
            reverse_value_adj,
            file_indices,
            func_members,
            func_component_id,
            components,
            callees,
            finally_functions,
            stats,
        })
    }

    #[allow(clippy::too_many_arguments)]
    fn add_cross_file_calls(
        events: &EventTable<'_>,
        file_paths: &[String],
        file_strings: &[Vec<String>],
        file_to_idx: &FxHashMap<String, u32>,
        func_names: &[String],
        file_event_lookup: &[FileEventLookup],
        func_members: &[Vec<u32>],
        value_adj: &mut [Vec<(u32, EdgeKind)>],
        control_adj: &mut [Vec<(u32, EdgeKind)>],
        calls: &[CallInput],
        symbols: &[SymbolInput],
        lang_meta: &LangMeta,
    ) -> FxHashSet<(u32, u32)> {
        let mut by_call: FxHashMap<(u32, u32), Vec<u32>> = FxHashMap::default();
        let mut functions_by_name: FxHashMap<(u32, &str), FxHashMap<u32, u32>> = FxHashMap::default();
        let mut calls_by_line: FxHashMap<(u32, u32), Vec<u32>> = FxHashMap::default();

        for (idx, ev) in events.iter().enumerate() {
            let node = idx as u32;
            if ev.role == Role::FunctionEntry {
                functions_by_name
                    .entry((ev.file_idx, func_names[ev.func_idx as usize].as_str()))
                    .or_default()
                    .insert(ev.func_idx, ev.start_line + 1);
            }
            if let Some(cid) = ev.call_id() {
                by_call.entry((ev.file_idx, cid)).or_default().push(node);
            }
            if ev.role == Role::Call {
                calls_by_line
                    .entry((ev.file_idx, ev.start_line))
                    .or_default()
                    .push(node);
            }
        }

        if !calls.is_empty() && !symbols.is_empty() {
        let mut symbols_by_qn: FxHashMap<&str, Vec<&SymbolInput>> = FxHashMap::default();
        for sym in symbols {
            symbols_by_qn.entry(sym.qualified_name.as_str()).or_default().push(sym);
        }

        let function_of = |sym: &SymbolInput| -> Option<u32> {
            let &fidx = file_to_idx.get(&sym.file_path)?;
            let named = functions_by_name.get(&(fidx, sym.name.as_str()))?;
            if named.len() > 1 {
                let filtered: Vec<(u32, u32)> = named
                    .iter()
                    .filter(|&(_, &line)| sym.line <= line as i64 && (line as i64) <= sym.end_line)
                    .map(|(&f, &l)| (f, l))
                    .collect();
                filtered.into_iter().min_by_key(|&(_, l)| l).map(|(f, _)| f)
            } else {
                named.iter().min_by_key(|&(_, &l)| l).map(|(&f, _)| f)
            }
        };

        // Track existing call edges to avoid duplicates.
        let mut existing: FxHashSet<(u32, u32, u8)> = FxHashSet::default();
        let kind_tag = |k: &EdgeKind| -> u8 {
            match k {
                EdgeKind::CallArg => 1,
                EdgeKind::CallReturn => 2,
                EdgeKind::ArgReturn => 3,
                _ => 0,
            }
        };
        for (src, outgoing) in value_adj.iter().enumerate() {
            for (tgt, k) in outgoing {
                let tag = kind_tag(k);
                if tag != 0 {
                    existing.insert((src as u32, *tgt, tag));
                }
            }
        }

        let mut link = |src: u32, tgt: u32, kind: EdgeKind| {
            let tag = kind_tag(&kind);
            if existing.insert((src, tgt, tag)) {
                value_adj[src as usize].push((tgt, kind.clone()));
                control_adj[src as usize].push((tgt, kind));
            }
        };

        for call in calls {
            let Some(targets) = symbols_by_qn.get(call.callee_qn.as_str()) else {
                continue;
            };
            if targets.len() != 1 {
                continue;
            }
            let mut target = targets[0];
            let mut constructed = false;
            if target.kind == "class" {
                let lang = lang_meta.language_for_path(&target.file_path);
                let Some(ctors) = lang_meta.constructors.get(lang) else {
                    continue;
                };
                let mut found: Vec<&SymbolInput> = Vec::new();
                for cname in ctors {
                    let qn = format!("{}.{cname}", target.qualified_name);
                    if let Some(syms) = symbols_by_qn.get(qn.as_str()) {
                        found.extend(syms.iter().copied());
                    }
                }
                if found.len() != 1 {
                    continue;
                }
                target = found[0];
                constructed = true;
            }
            let Some(callee_func) = function_of(target) else {
                continue;
            };
            let Some(callee_nodes) = func_members.get(callee_func as usize) else {
                continue;
            };
            let Some(&call_file_idx) = file_to_idx.get(&call.file_path) else {
                continue;
            };
            let line0 = (call.line - 1).max(0) as u32;
            let Some(same_line) = calls_by_line.get(&(call_file_idx, line0)) else {
                continue;
            };
            let mut candidates: Vec<u32> = same_line
                .iter()
                .copied()
                .filter(|&n| {
                    let ev = &events[n as usize];
                    (ev.start_col as i64) <= call.col && call.col < (ev.end_col as i64)
                })
                .collect();
            if candidates.len() != 1 {
                candidates = same_line.clone();
            }
            if candidates.len() != 1 {
                continue;
            }
            let call_ev = &events[candidates[0] as usize];
            let Some(caller_nodes) = by_call.get(&(call_file_idx, call_ev.event_id)) else {
                continue;
            };
            let results: Vec<u32> = caller_nodes
                .iter()
                .copied()
                .filter(|&n| events[n as usize].role == Role::CallResult)
                .collect();

            let bound_to = |arg: &EventNode, param: &EventNode| -> bool {
                if arg.arg_index().is_none() != param.arg_index().is_none() {
                    return false;
                }
                if arg.arg_index().is_none() {
                    return !constructed;
                }
                if let Some(arg_name) = arg.arg_name(file_strings) {
                    return param.arg_name(file_strings) == Some(arg_name);
                }
                param.arg_index() == arg.arg_index()
            };

            for &arg_node in caller_nodes {
                let arg = &events[arg_node as usize];
                let wanted = if arg.role == Role::CallArg && arg.arg_index().is_some() {
                    Role::ParamIn
                } else if arg.role == Role::Use {
                    Role::ParamIn
                } else if arg.role == Role::ArgOut {
                    Role::ParamOut
                } else {
                    continue;
                };
                for &param_node in callee_nodes {
                    let param = &events[param_node as usize];
                    if param.role != wanted || !bound_to(arg, param) {
                        continue;
                    }
                    if wanted == Role::ParamIn {
                        link(arg_node, param_node, EdgeKind::CallArg);
                    } else {
                        link(param_node, arg_node, EdgeKind::ArgReturn);
                    }
                }
            }
            for &ret_node in callee_nodes {
                let ret = &events[ret_node as usize];
                if ret.role == Role::FunctionExit {
                    for &res_node in &results {
                        link(ret_node, res_node, EdgeKind::CallReturn);
                    }
                } else if constructed && ret.role == Role::ParamOut && ret.arg_index().is_none() {
                    for &res_node in &results {
                        link(ret_node, res_node, EdgeKind::ArgReturn);
                    }
                }
            }
        }
        }

        let mut resolved_calls = Self::collect_resolved_calls(events, value_adj);

        // Object escape check for constructors
        let mut arg_callees: FxHashMap<u32, Vec<(u32, Option<&str>)>> = FxHashMap::default();
        for (src, outgoing) in value_adj.iter().enumerate() {
            if events[src].call_id().is_none() {
                continue;
            }
            for (tgt, kind) in outgoing {
                if matches!(kind, EdgeKind::CallArg) {
                    let tev = &events[*tgt as usize];
                    arg_callees
                        .entry(src as u32)
                        .or_default()
                        .push((tev.func_idx, tev.access_path(file_strings)));
                }
            }
        }

        let is_parent_proxy_call = |ev: &EventNode| -> bool {
            let lang = lang_meta.language_for_path(&file_paths[ev.file_idx as usize]);
            let Some(parent_name) = lang_meta.parent_receivers.get(lang).filter(|s| !s.is_empty()) else {
                return false;
            };
            let Some(cid) = ev.call_id() else {
                return false;
            };
            let Some(call_node) = file_event_lookup[ev.file_idx as usize].get(cid) else {
                return false;
            };
            events[call_node as usize].access_path(file_strings) == Some(parent_name.as_str())
        };

        let mut escapes: FxHashMap<(u32, String), bool> = FxHashMap::default();

        #[allow(clippy::too_many_arguments)]
        fn object_escapes<'a>(
            func_idx: u32,
            param_name: Option<&str>,
            active: &mut FxHashSet<(u32, String)>,
            escapes: &mut FxHashMap<(u32, String), bool>,
            func_members: &[Vec<u32>],
            events: &EventTable<'_>,
            file_strings: &'a [Vec<String>],
            resolved_calls: &FxHashSet<(u32, u32)>,
            arg_callees: &FxHashMap<u32, Vec<(u32, Option<&'a str>)>>,
            is_parent_proxy_call: &dyn Fn(&EventNode) -> bool,
        ) -> bool {
            let Some(rows) = func_members.get(func_idx as usize) else {
                return false;
            };
            let resolved_param: Option<&str> = match param_name {
                Some(p) => Some(p),
                None => rows.iter().find_map(|&n| {
                    let ev = &events[n as usize];
                    if ev.role == Role::ParamIn && ev.arg_index().is_none() {
                        ev.access_path(file_strings)
                    } else {
                        None
                    }
                }),
            };
            let Some(pname) = resolved_param else {
                return false;
            };
            let key = (func_idx, pname.to_owned());
            if let Some(&cached) = escapes.get(&key) {
                return cached;
            }
            if active.contains(&key) {
                return false;
            }
            let was_empty = active.is_empty();
            active.insert(key.clone());
            let mut found = false;
            for &node in rows {
                let ev = &events[node as usize];
                let Some(cid) = ev.call_id() else {
                    continue;
                };
                let passes_object = (ev.role == Role::Use && ev.object_path(file_strings) == Some(pname))
                    || (ev.role == Role::CallArg
                        && ev.access_path(file_strings) == Some(pname)
                        && !is_parent_proxy_call(ev));
                if !passes_object {
                    continue;
                }
                if !resolved_calls.contains(&(ev.file_idx, cid)) {
                    found = true;
                    break;
                }
                if let Some(targets) = arg_callees.get(&node) {
                    if targets.iter().any(|&(cfunc, cparam)| {
                        object_escapes(
                            cfunc,
                            cparam,
                            active,
                            escapes,
                            func_members,
                            events,
                            file_strings,
                            resolved_calls,
                            arg_callees,
                            is_parent_proxy_call,
                        )
                    }) {
                        found = true;
                        break;
                    }
                }
            }
            active.remove(&key);
            if was_empty {
                escapes.insert(key, found);
            }
            found
        }

        // Every call of a constructor, with the constructor it runs: the
        // receiver's `param_out` returns into the call's result.
        let mut constructions: Vec<(u32, (u32, u32))> = Vec::new();
        for (idx, ev) in events.iter().enumerate() {
            if ev.role != Role::ParamOut || ev.arg_index().is_some() {
                continue;
            }
            for (tgt, kind) in &value_adj[idx] {
                let tev = &events[*tgt as usize];
                if matches!(kind, EdgeKind::ArgReturn) && tev.role == Role::CallResult {
                    if let Some(cid) = tev.call_id() {
                        constructions.push((ev.func_idx, (tev.file_idx, cid)));
                    }
                }
            }
        }
        // A call of an escaping constructor is itself a call nothing resolves,
        // so a constructor that hands its object to one escapes too.  Repeat
        // until no more calls are discarded.  Each pass reads `resolved_calls`
        // as the previous pass left it, so the outcome does not depend on the
        // order the constructors (or their classes) appear in.  The set only
        // shrinks, so this ends.
        loop {
            // A verdict holds only for the `resolved_calls` it was reached with.
            escapes.clear();
            let mut active = FxHashSet::default();
            let mut to_discard = Vec::new();
            for &(func_idx, call) in &constructions {
                if resolved_calls.contains(&call)
                    && object_escapes(
                        func_idx,
                        None,
                        &mut active,
                        &mut escapes,
                        func_members,
                        events,
                        file_strings,
                        &resolved_calls,
                        &arg_callees,
                        &is_parent_proxy_call,
                    )
                {
                    to_discard.push(call);
                }
            }
            if to_discard.is_empty() {
                break;
            }
            for call in to_discard {
                resolved_calls.remove(&call);
            }
        }

        resolved_calls
    }

    fn collect_resolved_calls(
        events: &EventTable<'_>,
        value_adj: &[Vec<(u32, EdgeKind)>],
    ) -> FxHashSet<(u32, u32)> {
        let mut resolved = FxHashSet::default();
        for outgoing in value_adj {
            for (target, kind) in outgoing {
                if matches!(kind, EdgeKind::CallReturn) {
                    let ev = &events[*target as usize];
                    if let Some(cid) = ev.call_id() {
                        resolved.insert((ev.file_idx, cid));
                    }
                }
            }
        }
        resolved
    }

    fn add_container_mutations(
        events: &EventTable<'_>,
        file_paths: &[String],
        file_strings: &[Vec<String>],
        value_adj: &mut [Vec<(u32, EdgeKind)>],
        lang_meta: &LangMeta,
    ) {
        if !lang_meta.container_mutations.values().any(|s| !s.is_empty()) {
            return;
        }
        let mut incoming_reaching: FxHashMap<u32, Vec<u32>> = FxHashMap::default();
        let mut outgoing_reaching: FxHashMap<u32, Vec<u32>> = FxHashMap::default();
        for (src, outgoing) in value_adj.iter().enumerate() {
            for (tgt, kind) in outgoing {
                if matches!(kind, EdgeKind::Reaching) {
                    incoming_reaching.entry(*tgt).or_default().push(src as u32);
                    outgoing_reaching.entry(src as u32).or_default().push(*tgt);
                }
            }
        }
        let mut calls: FxHashMap<(u32, u32), Vec<u32>> = FxHashMap::default();
        let mut exits: FxHashMap<u32, Vec<u32>> = FxHashMap::default();
        for (idx, ev) in events.iter().enumerate() {
            if let Some(cid) = ev.call_id() {
                calls.entry((ev.file_idx, cid)).or_default().push(idx as u32);
            }
            if ev.role == Role::ParamOut {
                exits.entry(ev.func_idx).or_default().push(idx as u32);
            }
        }
        let mut reached_uses: FxHashMap<(u32, &str), Vec<(u32, u32)>> = FxHashMap::default();
        for &node in incoming_reaching.keys() {
            let ev = &events[node as usize];
            let binding = ev.binding(file_strings).unwrap_or("");
            let root = binding.split(['.', '[']).next().unwrap_or("");
            reached_uses
                .entry((ev.func_idx, root))
                .or_default()
                .push((ev.ordinal, node));
        }

        let mut new_edges: Vec<(u32, u32, EdgeKind)> = Vec::new();
        for call_rows in calls.values() {
            let Some(&call_node) = call_rows.iter().find(|&&n| events[n as usize].role == Role::Call) else {
                continue;
            };
            let call_ev = &events[call_node as usize];
            let Some(ap) = call_ev.access_path(file_strings) else {
                continue;
            };
            let Some((receiver, method)) = ap.rsplit_once('.') else {
                continue;
            };
            let lang = lang_meta.language_for_path(&file_paths[call_ev.file_idx as usize]);
            if !lang_meta
                .container_mutations
                .get(lang)
                .is_some_and(|m| m.contains(method))
            {
                continue;
            }
            let receiver_root = receiver.split(['.', '[']).next().unwrap_or("");
            let mut receiver_uses: Vec<u32> = call_rows
                .iter()
                .copied()
                .filter(|&n| events[n as usize].role == Role::Use && incoming_reaching.contains_key(&n))
                .collect();
            if receiver_uses.is_empty() {
                if let Some(cands) = reached_uses.get(&(call_ev.func_idx, receiver_root)) {
                    for &(ord, n) in cands {
                        if ord <= call_ev.ordinal {
                            receiver_uses.push(n);
                        }
                    }
                }
            }
            let mut defining: FxHashSet<u32> = FxHashSet::default();
            for u in receiver_uses {
                if let Some(defs) = incoming_reaching.get(&u) {
                    defining.extend(defs.iter().copied());
                }
            }
            let mut later_uses: FxHashSet<u32> = FxHashSet::default();
            let mut any_param_in = false;
            for &def in &defining {
                if events[def as usize].role == Role::ParamIn {
                    any_param_in = true;
                }
                if let Some(outs) = outgoing_reaching.get(&def) {
                    for &tgt in outs {
                        if events[tgt as usize].ordinal > call_ev.ordinal {
                            later_uses.insert(tgt);
                        }
                    }
                }
            }
            if any_param_in {
                if let Some(ex) = exits.get(&call_ev.func_idx) {
                    later_uses.extend(ex.iter().copied());
                }
            }
            let mut stores: Vec<(u32, EdgeKind)> = Vec::new();
            for target in later_uses {
                let held = events[target as usize].object_path(file_strings).unwrap_or("");
                if held == receiver {
                    stores.push((target, EdgeKind::StoreAttr("[]".to_owned())));
                } else if below(held, receiver) {
                    stores.push((
                        target,
                        EdgeKind::StoreRead(safe_slice_after(held, receiver.len()).to_owned()),
                    ));
                } else if below(receiver, held) {
                    stores.push((
                        target,
                        EdgeKind::StoreAttr(format!("{}[]", safe_slice_after(receiver, held.len()))),
                    ));
                }
            }
            if stores.is_empty() {
                continue;
            }
            for &arg_node in call_rows {
                if events[arg_node as usize].role == Role::CallArg {
                    for (tgt, kind) in &stores {
                        new_edges.push((arg_node, *tgt, kind.clone()));
                    }
                }
            }
        }
        for (src, tgt, kind) in new_edges {
            value_adj[src as usize].push((tgt, kind));
        }
    }

    fn returns_normally(&self, func_idx: u32, cache: &mut FxHashMap<u32, bool>) -> bool {
        let mut active = FxHashSet::default();
        self.returns_normally_rec(func_idx, &mut active, cache).0
    }

    fn returns_normally_rec(
        &self,
        func_idx: u32,
        active: &mut FxHashSet<u32>,
        cache: &mut FxHashMap<u32, bool>,
    ) -> (bool, bool) {
        self.stats.returns_normally_calls.fetch_add(1, Ordering::Relaxed);
        if let Some(&cached) = cache.get(&func_idx) {
            return (cached, false);
        }
        if active.contains(&func_idx) {
            return (true, true);
        }
        let Some(members) = self.func_members.get(func_idx as usize) else {
            return (false, false);
        };
        let member_set: FxHashSet<u32> = members.iter().copied().collect();
        let mut pending: Vec<u32> = members
            .iter()
            .copied()
            .filter(|&n| self.events[n as usize].role == Role::FunctionEntry)
            .collect();
        let mut seen: FxHashSet<u32> = pending.iter().copied().collect();
        let mut found = false;
        let mut cycle = false;
        active.insert(func_idx);

        while let Some(node) = pending.pop() {
            let ev = &self.events[node as usize];
            if ev.role == Role::FunctionExit {
                found = true;
                break;
            }
            let mut stuck = false;
            if ev.role == Role::Call {
                if let Some(callees) = self.callees.get(&(ev.file_idx, ev.event_id)) {
                    if !callees.is_empty() {
                        let mut any_returns = false;
                        for &callee in callees {
                            let (cr, hc) = self.returns_normally_rec(callee, active, cache);
                            cycle |= hc;
                            if cr {
                                any_returns = true;
                                break;
                            }
                        }
                        stuck = !any_returns;
                    }
                }
            }
            for (target, kind) in &self.control_adj[node as usize] {
                if !kind.is_control() || seen.contains(target) || !member_set.contains(target) {
                    continue;
                }
                let tev = &self.events[*target as usize];
                if stuck && tev.role == Role::CallResult && tev.call_id() == Some(ev.event_id) {
                    continue;
                }
                seen.insert(*target);
                pending.push(*target);
            }
        }
        active.remove(&func_idx);
        if !cycle {
            cache.insert(func_idx, found);
        }
        (found, cycle)
    }

    fn source_starts_clean(
        &self,
        source_node: u32,
        source_file_idx: u32,
        source_start_byte: usize,
        source_end_byte: usize,
        sanitizers: &[(u32, u32, usize, usize)],
        max_call_depth: Option<usize>,
    ) -> bool {
        sanitizers.iter().any(|&(san_node, san_file_idx, san_sb, san_eb)| {
            san_file_idx == source_file_idx
                && source_start_byte <= san_sb
                && san_eb <= source_end_byte
                && can_reach(
                    san_node,
                    source_node,
                    &self.value_adj,
                    &self.events,
                    &self.file_strings,
                    self.interprocedural,
                    max_call_depth,
                )
        })
    }

    /// Resolve pattern spans to `(span_idx, node_id, variable, completion_node_id_or_none)`.
    ///
    /// Each span input is `(stored_path, start_byte, end_byte, text, captures)`
    /// where `captures` is `[(name, start_byte, end_byte, text), ...]`.
    #[allow(clippy::type_complexity)]
    fn resolve_endpoints(
        &self,
        purpose: &str,
        spans: &[(String, usize, usize, String, Vec<(String, usize, usize, String)>)],
    ) -> Vec<(usize, u32, String, Option<u32>)> {
        let mut results = Vec::new();
        for (span_idx, (stored_path, sb, eb, text, captures)) in spans.iter().enumerate() {
            let Some(&file_idx) = self.file_to_idx.get(stored_path) else {
                continue;
            };
            let index = &self.file_indices[file_idx as usize];
            let candidates = index.within(*sb, *eb);
            let named_captures: Vec<&(String, usize, usize, String)> =
                captures.iter().filter(|c| c.0 != "_").collect();
            let targets: Vec<Option<&(String, usize, usize, String)>> =
                if matches!(purpose, "sink" | "sanitizer") && !named_captures.is_empty() {
                    named_captures.iter().copied().map(Some).collect()
                } else {
                    vec![None]
                };
            let mut seen_nodes: FxHashSet<u32> = FxHashSet::default();
            for capture in targets {
                let cap_range = capture.map(|c| (c.1, c.2));
                let Some(node) = self.choose_event(&candidates, *sb, *eb, captures, purpose, cap_range) else {
                    continue;
                };
                if !seen_nodes.insert(node) {
                    continue;
                }
                let ev = &self.events[node as usize];
                let captured_value: &str = match capture {
                    Some(c) => c.3.as_str(),
                    None => named_captures.first().map(|c| c.3.as_str()).unwrap_or(""),
                };
                let mut variable = ev.binding(&self.file_strings).unwrap_or("");
                if let Some(c) = capture {
                    if ev.role == Role::Use && ev.end_byte > c.2 {
                        variable = captured_value;
                    }
                }
                let final_var = if !variable.is_empty() {
                    variable
                } else if !captured_value.is_empty() {
                    captured_value
                } else {
                    text.as_str()
                };
                let completion = if matches!(purpose, "sanitizer" | "scope") {
                    ev.call_id().and_then(|cid| index.completions.get(&cid).copied())
                } else {
                    None
                };
                results.push((span_idx, node, final_var.to_owned(), completion));
            }
        }
        results
    }

    /// Expand resolved source matches for downstream def/mutation transfer or
    /// `source_capture` reverse reaching-definition lookup.
    ///
    /// Input `sources`: `(source_idx, node_id, variable, stored_path, sb, eb, captures)`
    /// Returns: `(source_idx, node_id, variable)`
    #[allow(clippy::type_complexity)]
    fn expand_sources(
        &self,
        sources: Vec<(usize, u32, String, String, usize, usize, Vec<(String, usize, usize, String)>)>,
        has_source_capture: bool,
    ) -> Vec<(usize, u32, String)> {
        let mut out = Vec::with_capacity(sources.len());
        for (source_idx, node, variable, stored_path, sb, eb, captures) in sources {
            let downstream_def = self.value_adj[node as usize]
                .iter()
                .find_map(|(tgt, kind)| {
                    if matches!(kind, EdgeKind::Transfer) {
                        let tev = &self.events[*tgt as usize];
                        if matches!(tev.role, Role::Def | Role::Mutation) {
                            return Some(tev);
                        }
                    }
                    None
                });
            if let Some(d) = downstream_def {
                let var = d
                    .binding(&self.file_strings)
                    .unwrap_or(variable.as_str())
                    .to_owned();
                out.push((source_idx, node, var));
            } else if has_source_capture {
                let capture_node = self
                    .file_to_idx
                    .get(&stored_path)
                    .and_then(|&fidx| {
                        let cands = self.file_indices[fidx as usize].within(sb, eb);
                        self.choose_event(&cands, sb, eb, &captures, "source_capture", None)
                    })
                    .unwrap_or(node);
                let mut pending = vec![capture_node];
                let mut visited: FxHashSet<u32> = FxHashSet::default();
                visited.insert(capture_node);
                let mut origins = Vec::new();
                while let Some(target) = pending.pop() {
                    for (origin, kind) in &self.reverse_value_adj[target as usize] {
                        match kind {
                            EdgeKind::Reaching => origins.push(*origin),
                            EdgeKind::Transfer => {
                                if visited.insert(*origin) {
                                    pending.push(*origin);
                                }
                            }
                            _ => {}
                        }
                    }
                }
                if origins.is_empty() {
                    out.push((source_idx, capture_node, variable));
                } else {
                    for orig in origins {
                        out.push((source_idx, orig, variable.clone()));
                    }
                }
            } else {
                out.push((source_idx, node, variable));
            }
        }
        out
    }

    /// Resolve effect sinks (`writes` or `reads`) for allowed stored file paths.
    ///
    /// Returns `(node_id, stored_path, loc_sb, loc_eb, loc_sl, loc_sc, loc_el, loc_ec, variable)`.
    #[allow(clippy::type_complexity)]
    fn resolve_effect_sinks(
        &self,
        effect: &str,
        allowed_stored_paths: &[String],
    ) -> Vec<(u32, String, usize, usize, u32, u32, u32, u32, String)> {
        let allowed_files: FxHashSet<u32> = allowed_stored_paths
            .iter()
            .filter_map(|p| self.file_to_idx.get(p).copied())
            .collect();
        let mut calls_by_path: FxHashMap<(u32, u32, &str), Vec<u32>> = FxHashMap::default();
        if effect == "writes" {
            for (idx, ev) in self.events.iter().enumerate() {
                if ev.role == Role::Call && allowed_files.contains(&ev.file_idx) {
                    if let Some(ap) = ev.access_path(&self.file_strings) {
                        calls_by_path
                            .entry((ev.file_idx, ev.func_idx, ap))
                            .or_default()
                            .push(idx as u32);
                    }
                }
            }
        }
        let mut out = Vec::new();
        for (idx, ev) in self.events.iter().enumerate() {
            if !allowed_files.contains(&ev.file_idx) {
                continue;
            }
            let mut method_call: Option<u32> = None;
            if effect == "writes" {
                if ev.role == Role::Use {
                    if let Some(ap) = ev.access_path(&self.file_strings) {
                        if ap.contains('.') {
                            if let Some(cands) = calls_by_path.get(&(ev.file_idx, ev.func_idx, ap)) {
                                method_call = cands.iter().copied().find(|&c| {
                                    let cev = &self.events[c as usize];
                                    cev.start_byte <= ev.start_byte && ev.end_byte <= cev.end_byte
                                });
                            }
                        }
                    }
                }
                if ev.role != Role::Mutation && method_call.is_none() {
                    continue;
                }
            } else if ev.role != Role::Use {
                continue;
            }
            let loc = method_call.map(|c| &self.events[c as usize]).unwrap_or(ev);
            out.push((
                idx as u32,
                self.file_paths[ev.file_idx as usize].clone(),
                loc.start_byte,
                loc.end_byte,
                loc.start_line,
                loc.start_col,
                loc.end_line,
                loc.end_col,
                ev.binding(&self.file_strings).unwrap_or("").to_owned(),
            ));
        }
        out
    }

    /// Evaluate one rule over resolved sources, sinks and sanitizers: the
    /// evaluator behind `PyFlowEngine::evaluate_rule` and
    /// `NativeFlowEngine::evaluate_rule`.
    ///
    /// - `sources`: `(node, stored_path, span_start_byte, span_end_byte)`
    /// - `sinks`: sink nodes
    /// - `sanitizers`: `(node, control_node, stored_path, span_start_byte, span_end_byte)`
    /// - `return_sanitizers`: nodes whose value is clean (`effect: returns`)
    /// - `scope_sanitizers`: control nodes that clear every value
    /// - `quantifier`: `"all_paths"` (a sanitizer must be met on every path
    ///   to the sink) or `"some_path"` (on any one)
    ///
    /// A hit with an empty `path` was kept conservatively after the
    /// control/value correlation met recursion or its state budget.
    #[allow(clippy::too_many_arguments)]
    fn evaluate_rule(
        &self,
        sources: &[(u32, String, usize, usize)],
        sinks: &[u32],
        sanitizers: &[(u32, u32, String, usize, usize)],
        return_sanitizers: &[u32],
        scope_sanitizers: &[u32],
        quantifier: &str,
        max_call_depth: Option<usize>,
        value_state_limit: Option<usize>,
    ) -> Result<Vec<FlowHit>, String> {
        let engine = self;
        let is_all_paths = match quantifier {
            "all_paths" => true,
            "some_path" => false,
            other => {
                return Err(format!(
                    "unknown flow sanitizer quantifier {other:?}; expected \"all_paths\" or \"some_path\""
                ));
            }
        };
        let state_limit = value_state_limit.unwrap_or(VALUE_STATE_LIMIT);

        let san_pairs: Vec<(u32, u32)> = sanitizers.iter().map(|&(n, cn, _, _, _)| (n, cn)).collect();
        let san_spans: Vec<(u32, u32, usize, usize)> = sanitizers
            .iter()
            .filter_map(|&(n, _, ref fp, sb, eb)| {
                engine.file_to_idx.get(fp).map(|&fidx| (n, fidx, sb, eb))
            })
            .collect();
        let sink_set: FxHashSet<u32> = sinks.iter().copied().collect();
        let mut sinks_by_node: FxHashMap<u32, Vec<usize>> = FxHashMap::default();
        for (idx, &sn) in sinks.iter().enumerate() {
            sinks_by_node.entry(sn).or_default().push(idx);
        }

        let has_any_sanitizer = !sanitizers.is_empty() || !scope_sanitizers.is_empty() || !return_sanitizers.is_empty();
        let ret_san_set: FxHashSet<u32> = return_sanitizers.iter().copied().collect();

        // Evaluate sources in parallel (read-only access to `engine`).
        let per_source: Vec<Vec<FlowHit>> = {
            sources
                .par_iter()
                .enumerate()
                .map(|(source_idx, (src_node, src_fp, src_sb, src_eb))| {
                    let mut hits = Vec::new();
                    let (states, predecessors) = walk_graph(
                        *src_node,
                        &engine.value_adj,
                        &engine.events,
                        &engine.file_strings,
                        false,
                        engine.interprocedural,
                        max_call_depth,
                        None,
                    );
                    let mut states_by_node: FxHashMap<u32, Vec<usize>> = FxHashMap::default();
                    let mut reached_sinks: FxHashSet<u32> = FxHashSet::default();
                    for (sidx, st) in states.iter().enumerate() {
                        if st.part.is_empty() {
                            states_by_node.entry(st.node).or_default().push(sidx);
                            if sink_set.contains(&st.node) {
                                reached_sinks.insert(st.node);
                            }
                        }
                    }
                    if reached_sinks.is_empty() {
                        return hits;
                    }

                    let src_ev = &engine.events[*src_node as usize];
                    let src_file_idx = engine
                        .file_to_idx
                        .get(src_fp)
                        .copied()
                        .unwrap_or(src_ev.file_idx);

                    let correlate = engine.finally_functions.contains(&src_ev.func_idx)
                        || (is_all_paths && has_any_sanitizer);

                    let surviving: Option<FxHashMap<u32, Vec<u32>>> = if correlate {
                        let comp_id = engine.func_component_id[src_ev.func_idx as usize] as usize;
                        let comp_funcs: FxHashSet<u32> = engine.components[comp_id].iter().copied().collect();
                        let scope_funcs = if scope_sanitizers.is_empty() || !is_all_paths {
                            let mut reached_funcs: FxHashSet<u32> = FxHashSet::default();
                            reached_funcs.insert(src_ev.func_idx);
                            for st in &states {
                                let f = engine.events[st.node as usize].func_idx;
                                if comp_funcs.contains(&f) {
                                    reached_funcs.insert(f);
                                }
                            }
                            reached_funcs
                        } else {
                            comp_funcs
                        };

                        if let Ok(mut counts) = engine.stats.walker_function_counts.lock() {
                            counts.push(scope_funcs.len() as u32);
                        }
                        let mut rn_cache = FxHashMap::default();
                        let walker = ComponentWalker::build(
                            &scope_funcs,
                            engine,
                            if is_all_paths { &san_pairs } else { &[] },
                            if is_all_paths { scope_sanitizers } else { &[] },
                            if is_all_paths { return_sanitizers } else { &[] },
                            &mut rn_cache,
                        );
                        walker.walk(
                            *src_node,
                            src_file_idx,
                            *src_sb,
                            *src_eb,
                            &reached_sinks,
                            if is_all_paths { &san_spans } else { &[] },
                            engine,
                            max_call_depth,
                            state_limit,
                        )
                    } else {
                        Some(FxHashMap::default())
                    };

                    // Compute clean_nodes when not correlating or quantifier == some_path
                    let mut all_clean = false;
                    let mut clean_nodes: FxHashSet<u32> = FxHashSet::default();
                    if !correlate || quantifier == "some_path" {
                        if ret_san_set.contains(src_node)
                            || engine.source_starts_clean(
                                *src_node,
                                src_file_idx,
                                *src_sb,
                                *src_eb,
                                &san_spans,
                                max_call_depth,
                            )
                        {
                            all_clean = true;
                        } else {
                            let hit_ret: Vec<WalkState> = ret_san_set
                                .iter()
                                .copied()
                                .filter(|n| states_by_node.contains_key(n))
                                .map(|node| WalkState {
                                    node,
                                    stack: Vec::new(),
                                    pending: Vec::new(),
                                    part: String::new(),
                                })
                                .collect();
                            if !hit_ret.is_empty() {
                                let (onward, _) = walk_graph(
                                    *src_node,
                                    &engine.value_adj,
                                    &engine.events,
                                    &engine.file_strings,
                                    false,
                                    engine.interprocedural,
                                    max_call_depth,
                                    Some(hit_ret),
                                );
                                for st in onward {
                                    if st.part.is_empty() {
                                        clean_nodes.insert(st.node);
                                    }
                                }
                            }
                            let mut controls: FxHashSet<u32> = FxHashSet::default();
                            for &(sn, cn) in &san_pairs {
                                if states_by_node.contains_key(&sn) {
                                    controls.insert(cn);
                                }
                            }
                            for &cn in scope_sanitizers {
                                controls.insert(cn);
                            }
                            if !controls.is_empty() {
                                let (reachable, _) = walk_graph(
                                    *src_node,
                                    &engine.control_adj,
                                    &engine.events,
                                    &engine.file_strings,
                                    true,
                                    engine.interprocedural,
                                    max_call_depth,
                                    None,
                                );
                                let seeds: Vec<WalkState> = reachable
                                    .into_iter()
                                    .filter(|st| controls.contains(&st.node))
                                    .collect();
                                if !seeds.is_empty() {
                                    let (onward, _) = walk_graph(
                                        *src_node,
                                        &engine.control_adj,
                                        &engine.events,
                                        &engine.file_strings,
                                        true,
                                        engine.interprocedural,
                                        max_call_depth,
                                        Some(seeds),
                                    );
                                    for st in onward {
                                        clean_nodes.insert(st.node);
                                    }
                                }
                            }
                        }
                    }

                    if all_clean {
                        return hits;
                    }

                    for &sink_node in &reached_sinks {
                        if clean_nodes.contains(&sink_node) {
                            continue;
                        }
                        let event_path: Vec<u32> = if correlate {
                            match &surviving {
                                Some(map) => match map.get(&sink_node) {
                                    Some(p) => p.clone(),
                                    None => continue,
                                },
                                None => Vec::new(),
                            }
                        } else {
                            let sink_states = &states_by_node[&sink_node];
                            sink_states
                                .iter()
                                .map(|&sidx| path_to_state(sidx, &states, &predecessors))
                                .min_by_key(Vec::len)
                                .unwrap_or_default()
                        };
                        let via_call = {
                            let mut funcs = FxHashSet::default();
                            for &n in &event_path {
                                funcs.insert(engine.func_ids[engine.events[n as usize].func_idx as usize].as_str());
                            }
                            funcs.len() > 1
                        };
                        if let Some(sink_indices) = sinks_by_node.get(&sink_node) {
                            for &sink_idx in sink_indices {
                                hits.push(FlowHit {
                                    source_idx,
                                    sink_idx,
                                    via_call,
                                    path: event_path.clone(),
                                });
                            }
                        }
                    }
                    hits
                })
                .collect()
        };
        Ok(per_source.into_iter().flatten().collect())
    }

    /// The `param_in` occurrence of every parameter, in event order.
    fn param_nodes(&self) -> Vec<u32> {
        self.events
            .iter()
            .enumerate()
            .filter_map(|(i, ev)| (ev.role == Role::ParamIn).then_some(i as u32))
            .collect()
    }

    /// What a parameter's value reaches, walked as the evaluator walks a
    /// source: whether it reaches a function's exit, and which of the sink
    /// occurrences (by index into the caller's list) it reaches.
    fn summarize_parameter(
        &self,
        node: u32,
        sinks_by_node: &FxHashMap<u32, Vec<usize>>,
    ) -> (bool, Vec<usize>) {
        let (states, _) = walk_graph(
            node,
            &self.value_adj,
            &self.events,
            &self.file_strings,
            false,
            self.interprocedural,
            None,
            None,
        );
        let mut reaches_exit = false;
        let mut seen_sinks: FxHashSet<usize> = FxHashSet::default();
        let mut hit_sinks: Vec<usize> = Vec::new();
        for st in &states {
            if self.events[st.node as usize].role == Role::FunctionExit {
                reaches_exit = true;
            }
            if st.part.is_empty() {
                if let Some(indices) = sinks_by_node.get(&st.node) {
                    for &si in indices {
                        if seen_sinks.insert(si) {
                            hit_sinks.push(si);
                        }
                    }
                }
            }
        }
        hit_sinks.sort_unstable();
        (reaches_exit, hit_sinks)
    }

    fn choose_event(
        &self,
        candidates: &[u32],
        span_sb: usize,
        span_eb: usize,
        captures: &[(String, usize, usize, String)],
        purpose: &str,
        capture_range: Option<(usize, usize)>,
    ) -> Option<u32> {
        let ranges: Vec<(usize, usize)> = match capture_range {
            Some(r) => vec![r],
            None => captures
                .iter()
                .filter(|c| c.0 != "_")
                .map(|c| (c.1, c.2))
                .collect(),
        };

        let (filtered, preferred): (Vec<u32>, &[Role]) =
            if matches!(purpose, "sink" | "sanitizer" | "source_capture") && !ranges.is_empty() {
                let mut f: Vec<u32> = candidates
                    .iter()
                    .copied()
                    .filter(|&n| {
                        let ev = &self.events[n as usize];
                        ranges.iter().any(|&(s, e)| ev.start_byte >= s && ev.end_byte <= e)
                    })
                    .collect();
                if f.is_empty() && purpose != "source_capture" {
                    let texts: FxHashMap<(usize, usize), &str> = captures
                        .iter()
                        .map(|c| ((c.1, c.2), c.3.as_str()))
                        .collect();
                    f = candidates
                        .iter()
                        .copied()
                        .filter(|&n| {
                            let ev = &self.events[n as usize];
                            ev.role == Role::Use
                                && ranges.iter().any(|&(s, e)| {
                                    ev.start_byte == s
                                        && ev.end_byte > e
                                        && below(
                                            ev.access_path(&self.file_strings).unwrap_or(""),
                                            texts.get(&(s, e)).copied().unwrap_or("\0"),
                                        )
                                })
                        })
                        .collect();
                }
                let pref: &[Role] = if purpose == "source_capture" {
                    &[Role::Use, Role::CallArg, Role::ParamIn, Role::Def]
                } else {
                    &[
                        Role::CallArg,
                        Role::Use,
                        Role::CallResult,
                        Role::Mutation,
                        Role::Def,
                        Role::ParamIn,
                    ]
                };
                (f, pref)
            } else {
                let f: Vec<u32> = candidates
                    .iter()
                    .copied()
                    .filter(|&n| {
                        let ev = &self.events[n as usize];
                        ev.start_byte >= span_sb && ev.end_byte <= span_eb
                    })
                    .collect();
                let pref: &[Role] = if purpose == "source" {
                    &[
                        Role::CallResult,
                        Role::ReturnOut,
                        Role::ParamIn,
                        Role::Use,
                        Role::Def,
                        Role::CallArg,
                        Role::Call,
                    ]
                } else {
                    &[
                        Role::Call,
                        Role::Mutation,
                        Role::CallArg,
                        Role::Use,
                        Role::CallResult,
                        Role::Def,
                    ]
                };
                (f, pref)
            };

        for &role in preferred {
            if let Some(best) = filtered
                .iter()
                .copied()
                .filter(|&n| self.events[n as usize].role == role)
                // Python's `max()` returns the FIRST element achieving the maximum.
                .reduce(|acc, n| {
                    if self.events[n as usize].ordinal > self.events[acc as usize].ordinal {
                        n
                    } else {
                        acc
                    }
                })
            {
                return Some(best);
            }
        }
        filtered.into_iter().reduce(|acc, n| {
            if self.events[n as usize].ordinal > self.events[acc as usize].ordinal {
                n
            } else {
                acc
            }
        })
    }
}

// ---------------------------------------------------------------------------
// PyO3 wrapper: PyFlowEngine
// ---------------------------------------------------------------------------

#[cfg(feature = "python")]
#[pyclass]
pub struct PyFlowEngine {
    inner: FlowEngineInner,
}

#[cfg(feature = "python")]
impl PyFlowEngine {
    #[allow(clippy::too_many_arguments)]
    pub(crate) fn from_native_inputs(
        py: Python<'_>,
        blobs: Vec<(String, Vec<u8>)>,
        calls: Vec<(String, String, i64, i64)>,
        symbols: Vec<(String, String, String, String, i64, i64)>,
        ext_to_lang: FxHashMap<String, String>,
        constructors: FxHashMap<String, Vec<String>>,
        parent_receivers: FxHashMap<String, String>,
        container_mutations: FxHashMap<String, Vec<String>>,
        interprocedural: bool,
        forced_language: Option<String>,
    ) -> PyResult<Self> {
        let call_inputs: Vec<CallInput> = calls
            .into_iter()
            .map(|(callee_qn, file_path, line, col)| CallInput {
                callee_qn,
                file_path,
                line,
                col,
            })
            .collect();
        let sym_inputs: Vec<SymbolInput> = symbols
            .into_iter()
            .map(|(qualified_name, file_path, name, kind, line, end_line)| SymbolInput {
                qualified_name,
                file_path,
                name,
                kind,
                line,
                end_line,
            })
            .collect();
        let cm: FxHashMap<String, FxHashSet<String>> = container_mutations
            .into_iter()
            .map(|(k, v)| (k, v.into_iter().collect()))
            .collect();
        let lang_meta = LangMeta {
            ext_to_lang,
            constructors,
            parent_receivers,
            container_mutations: cm,
            forced_language,
        };
        let inner = py
            .detach(|| FlowEngineInner::build(blobs, call_inputs, sym_inputs, lang_meta, interprocedural))
            .map_err(PyValueError::new_err)?;
        Ok(Self { inner })
    }
}

#[cfg(feature = "python")]
#[pymethods]
impl PyFlowEngine {
    #[new]
    #[pyo3(signature = (flow_blobs, calls, symbols, ext_to_lang, constructors, parent_receivers, container_mutations, interprocedural, forced_language=None))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        py: Python<'_>,
        flow_blobs: Vec<(String, Bound<'_, PyBytes>)>,
        calls: Vec<(String, String, i64, i64)>, // (callee_qn, file_path, line, col)
        symbols: Vec<(String, String, String, String, i64, i64)>, // (qn, fp, name, kind, line, end_line)
        ext_to_lang: FxHashMap<String, String>,
        constructors: FxHashMap<String, Vec<String>>,
        parent_receivers: FxHashMap<String, String>,
        container_mutations: FxHashMap<String, Vec<String>>,
        interprocedural: bool,
        forced_language: Option<String>,
    ) -> PyResult<Self> {
        let blobs: Vec<(String, Vec<u8>)> = flow_blobs
            .into_iter()
            .map(|(p, b)| (p, b.as_bytes().to_vec()))
            .collect();
        let call_inputs: Vec<CallInput> = calls
            .into_iter()
            .map(|(callee_qn, file_path, line, col)| CallInput {
                callee_qn,
                file_path,
                line,
                col,
            })
            .collect();
        let sym_inputs: Vec<SymbolInput> = symbols
            .into_iter()
            .map(|(qualified_name, file_path, name, kind, line, end_line)| SymbolInput {
                qualified_name,
                file_path,
                name,
                kind,
                line,
                end_line,
            })
            .collect();
        let cm: FxHashMap<String, FxHashSet<String>> = container_mutations
            .into_iter()
            .map(|(k, v)| (k, v.into_iter().collect()))
            .collect();
        let lang_meta = LangMeta {
            ext_to_lang,
            constructors,
            parent_receivers,
            container_mutations: cm,
            forced_language,
        };
        let inner = py
            .detach(|| FlowEngineInner::build(blobs, call_inputs, sym_inputs, lang_meta, interprocedural))
            .map_err(PyValueError::new_err)?;
        Ok(Self { inner })
    }

    fn is_empty(&self) -> bool {
        self.inner.events.is_empty()
    }

    /// Work counters for the scaling tests.
    ///
    /// - `events`: rows in the event table.
    /// - `link_event_scans` / `link_event_reads`: whole-table scans and row
    ///   reads made while linking calls to their callees.
    /// - `container_event_scans` / `container_event_reads`: the same, while
    ///   linking container mutations.
    /// - `walker_function_counts`: for each control-path walker built so far,
    ///   how many functions it covers (sorted).
    /// - `returns_normally_calls`: how often "can this function return?" was
    ///   asked so far, answered from its cache or not.
    fn stats<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, pyo3::types::PyDict>> {
        let stats = &self.inner.stats;
        let out = pyo3::types::PyDict::new(py);
        out.set_item("events", self.inner.events.len())?;
        out.set_item("link_event_scans", stats.link_event_scans)?;
        out.set_item("link_event_reads", stats.link_event_reads)?;
        out.set_item("container_event_scans", stats.container_event_scans)?;
        out.set_item("container_event_reads", stats.container_event_reads)?;
        let mut counts = stats
            .walker_function_counts
            .lock()
            .map(|counts| counts.clone())
            .unwrap_or_default();
        counts.sort_unstable();
        out.set_item("walker_function_counts", counts)?;
        out.set_item(
            "returns_normally_calls",
            stats.returns_normally_calls.load(Ordering::Relaxed),
        )?;
        Ok(out)
    }

    /// Resolve pattern spans to `(span_idx, node_id, variable, completion_node_id_or_none)`.
    ///
    /// Each span input is `(stored_path, start_byte, end_byte, text, captures)`
    /// where `captures` is `[(name, start_byte, end_byte, text), ...]`.
    #[allow(clippy::type_complexity)]
    fn resolve_endpoints(
        &self,
        purpose: &str,
        spans: Vec<(String, usize, usize, String, Vec<(String, usize, usize, String)>)>,
    ) -> Vec<(usize, u32, String, Option<u32>)> {
        self.inner.resolve_endpoints(purpose, &spans)
    }

    /// Expand resolved source matches for downstream def/mutation transfer or
    /// `source_capture` reverse reaching-definition lookup.
    ///
    /// Input `sources`: `(source_idx, node_id, variable, stored_path, sb, eb, captures)`
    /// Returns: `(source_idx, node_id, variable)`
    #[allow(clippy::type_complexity)]
    fn expand_sources(
        &self,
        sources: Vec<(usize, u32, String, String, usize, usize, Vec<(String, usize, usize, String)>)>,
        has_source_capture: bool,
    ) -> Vec<(usize, u32, String)> {
        self.inner.expand_sources(sources, has_source_capture)
    }

    /// Resolve effect sinks (`writes` or `reads`) for allowed stored file paths.
    ///
    /// Returns `(node_id, stored_path, loc_sb, loc_eb, loc_sl, loc_sc, loc_el, loc_ec, variable)`.
    #[allow(clippy::type_complexity)]
    fn resolve_effect_sinks(
        &self,
        effect: &str,
        allowed_stored_paths: Vec<String>,
    ) -> Vec<(u32, String, usize, usize, u32, u32, u32, u32, String)> {
        self.inner.resolve_effect_sinks(effect, &allowed_stored_paths)
    }

    /// Evaluate one compiled rule over resolved sources, sinks, and sanitizers.
    ///
    /// - `sources`: `[(node_id, stored_path, span_sb, span_eb)]`
    /// - `sinks`: `[node_id]`
    /// - `sanitizers`: `[(node_id, control_node_id, stored_path, span_sb, span_eb)]`
    /// - `return_sanitizers`: `[node_id]`
    /// - `scope_sanitizers`: `[control_node_id]`
    ///
    /// Returns list of `(source_idx, sink_idx, via_call, event_path_details)` where
    /// `event_path_details` is `[(node_id, stored_path, start_line, start_col, role_str, binding_or_empty), ...]`.
    /// Empty `event_path_details` indicates correlation budget/recursion fallback.
    #[pyo3(signature = (sources, sinks, sanitizers, return_sanitizers, scope_sanitizers, quantifier, max_call_depth=None, value_state_limit=None))]
    #[allow(clippy::too_many_arguments)]
    fn evaluate_rule<'py>(
        &self,
        py: Python<'py>,
        sources: Vec<(u32, String, usize, usize)>,
        sinks: Vec<u32>,
        sanitizers: Vec<(u32, u32, String, usize, usize)>,
        return_sanitizers: Vec<u32>,
        scope_sanitizers: Vec<u32>,
        quantifier: &str,
        max_call_depth: Option<usize>,
        value_state_limit: Option<usize>,
    ) -> PyResult<Bound<'py, PyList>> {
        let engine = &self.inner;
        let hits = py
            .detach(|| {
                engine.evaluate_rule(
                    &sources,
                    &sinks,
                    &sanitizers,
                    &return_sanitizers,
                    &scope_sanitizers,
                    quantifier,
                    max_call_depth,
                    value_state_limit,
                )
            })
            .map_err(PyValueError::new_err)?;

        let output = PyList::empty(py);
        for FlowHit { source_idx, sink_idx, via_call, path } in hits {
            let py_path = PyList::empty(py);
            for node in path {
                let ev = &engine.events[node as usize];
                let binding = ev.binding(&engine.file_strings).unwrap_or("");
                py_path.append(PyTuple::new(
                    py,
                    [
                        node.into_pyobject(py)?.into_any(),
                        engine.file_paths[ev.file_idx as usize].as_str().into_pyobject(py)?.into_any(),
                        ev.start_line.into_pyobject(py)?.into_any(),
                        ev.start_col.into_pyobject(py)?.into_any(),
                        ev.role_str(&engine.file_strings).into_pyobject(py)?.into_any(),
                        binding.into_pyobject(py)?.into_any(),
                    ],
                )?)?;
            }
            output.append((source_idx, sink_idx, via_call, py_path))?;
        }
        Ok(output)
    }

    /// Every parameter of every function, as `(file_path, func_id, func_name,
    /// start_line, var_name)`.  Cheap: nothing is walked.  `project_summaries`
    /// reports on the same parameters in the same order.
    #[allow(clippy::type_complexity)]
    fn summary_parameters(&self) -> Vec<(String, String, String, u32, Option<String>)> {
        let engine = &self.inner;
        engine
            .param_nodes()
            .into_iter()
            .map(|node| {
                let ev = &engine.events[node as usize];
                (
                    engine.file_paths[ev.file_idx as usize].clone(),
                    engine.func_ids[ev.func_idx as usize].clone(),
                    engine.func_names[ev.func_idx as usize].clone(),
                    ev.start_line,
                    ev.var(&engine.file_strings).map(str::to_owned),
                )
            })
            .collect()
    }

    /// Project parameter summaries in parallel for `run_interprocedural_trace`.
    ///
    /// For each parameter, in `summary_parameters` order, runs value-graph
    /// reachability and returns `(reaches_exit, matched_sink_indices)`.
    ///
    /// The walk is the evaluator's own: no bound on call depth, and a value
    /// that leaves by the function's return is followed into its callers.
    /// `reaches_exit` is whether any function's exit is reached that way.
    /// One walk can cover much of a project, so this is far more expensive
    /// than `summary_parameters`; callers that only count summaries skip it.
    fn project_summaries(&self, py: Python<'_>, sink_nodes: Vec<u32>) -> Vec<(bool, Vec<usize>)> {
        let engine = &self.inner;
        let mut sinks_by_node: FxHashMap<u32, Vec<usize>> = FxHashMap::default();
        for (idx, &sn) in sink_nodes.iter().enumerate() {
            sinks_by_node.entry(sn).or_default().push(idx);
        }
        let param_nodes = engine.param_nodes();
        py.detach(|| {
            param_nodes
                .par_iter()
                .map(|&node| engine.summarize_parameter(node, &sinks_by_node))
                .collect()
        })
    }
}

// ---------------------------------------------------------------------------
// Pure-Rust NativeFlowEngine facade (for standalone CLI / MCP / checks)
// ---------------------------------------------------------------------------

/// A single witness step in a native flow trace.
#[derive(Debug, Clone, serde::Serialize)]
pub struct NativeWitnessStep {
    pub file_path: String,
    pub line: u32,
    pub col: u32,
    pub role: String,
    pub binding: String,
}

/// A native flow hit returned by `NativeFlowEngine::evaluate_simple`.
#[derive(Debug, Clone, serde::Serialize)]
pub struct NativeFlowHit {
    pub source_idx: usize,
    pub sink_idx: usize,
    pub via_call: bool,
    pub path: Vec<NativeWitnessStep>,
}

/// Pure-Rust occurrence-based flow engine (no PyO3 dependency).
pub struct NativeFlowEngine {
    inner: FlowEngineInner,
}

impl NativeFlowEngine {
    #[allow(clippy::type_complexity)]
    pub fn build(
        blobs: Vec<(String, Vec<u8>)>,
        calls: Vec<(String, String, i64, i64)>,
        symbols: Vec<(String, String, String, String, i64, i64)>,
        interprocedural: bool,
    ) -> Result<Self, String> {
        let mut ext_to_lang: FxHashMap<String, String> = FxHashMap::default();
        for (ext, lang) in [
            ("py", "python"),
            ("pyi", "python"),
            ("ts", "typescript"),
            ("tsx", "typescript"),
            ("js", "typescript"),
            ("jsx", "typescript"),
            ("rs", "rust"),
        ] {
            ext_to_lang.insert(ext.to_string(), lang.to_string());
        }
        let mut constructors: FxHashMap<String, Vec<String>> = FxHashMap::default();
        constructors.insert("python".to_string(), vec!["__init__".to_string()]);
        constructors.insert("typescript".to_string(), vec!["constructor".to_string()]);
        constructors.insert("rust".to_string(), vec!["new".to_string()]);

        let mut parent_receivers: FxHashMap<String, String> = FxHashMap::default();
        parent_receivers.insert("python".to_string(), "super".to_string());
        parent_receivers.insert("typescript".to_string(), "super".to_string());

        let mut container_mutations: FxHashMap<String, FxHashSet<String>> = FxHashMap::default();
        container_mutations.insert(
            "python".to_string(),
            ["append", "extend", "update", "insert", "add", "pop", "remove"]
                .into_iter()
                .map(str::to_string)
                .collect(),
        );
        container_mutations.insert(
            "typescript".to_string(),
            ["push", "splice", "unshift", "concat", "set", "add", "delete", "pop", "shift"]
                .into_iter()
                .map(str::to_string)
                .collect(),
        );
        container_mutations.insert(
            "rust".to_string(),
            ["push", "insert", "extend", "push_back", "push_front", "append", "remove", "pop"]
                .into_iter()
                .map(str::to_string)
                .collect(),
        );

        let call_inputs: Vec<CallInput> = calls
            .into_iter()
            .map(|(callee_qn, file_path, line, col)| CallInput {
                callee_qn,
                file_path,
                line,
                col,
            })
            .collect();
        let sym_inputs: Vec<SymbolInput> = symbols
            .into_iter()
            .map(|(qualified_name, file_path, name, kind, line, end_line)| SymbolInput {
                qualified_name,
                file_path,
                name,
                kind,
                line,
                end_line,
            })
            .collect();
        let lang_meta = LangMeta {
            ext_to_lang,
            constructors,
            parent_receivers,
            container_mutations,
            forced_language: None,
        };
        let inner =
            FlowEngineInner::build(blobs, call_inputs, sym_inputs, lang_meta, interprocedural)?;
        Ok(Self { inner })
    }

    pub fn is_empty(&self) -> bool {
        self.inner.events.is_empty()
    }

    /// Resolve pattern spans `(stored_path, start_byte, end_byte, text, captures)`
    /// into `(span_idx, node_id, variable, completion_node_id)`.
    ///
    /// `purpose` is `"source"`, `"sink"`, `"sanitizer"` or `"scope"`; resolve
    /// an `effect: returns` sanitizer as a `"source"`.  A sanitizer or scope
    /// sanitizer acts where its call completes: pass
    /// `completion_node_id.unwrap_or(node_id)` as its control node.
    #[allow(clippy::type_complexity)]
    pub fn resolve_endpoints(
        &self,
        purpose: &str,
        spans: &[(String, usize, usize, String, Vec<(String, usize, usize, String)>)],
    ) -> Vec<(usize, u32, String, Option<u32>)> {
        self.inner.resolve_endpoints(purpose, spans)
    }

    /// Move each resolved source `(source_idx, node_id, variable, stored_path,
    /// start_byte, end_byte, captures)` to the occurrence the evaluator starts
    /// from, as `(source_idx, node_id, variable)`: a source assigned to a name
    /// is reported under that name, and with `has_source_capture` a captured
    /// expression is traced back to its reaching definitions.
    #[allow(clippy::type_complexity)]
    pub fn expand_sources(
        &self,
        sources: Vec<(usize, u32, String, String, usize, usize, Vec<(String, usize, usize, String)>)>,
        has_source_capture: bool,
    ) -> Vec<(usize, u32, String)> {
        self.inner.expand_sources(sources, has_source_capture)
    }

    /// The occurrences an effect sink (`"writes"` or `"reads"`) matches in the
    /// given stored files, as `(node_id, stored_path, start_byte, end_byte,
    /// start_line, start_col, end_line, end_col, variable)`.
    #[allow(clippy::type_complexity)]
    pub fn resolve_effect_sinks(
        &self,
        effect: &str,
        allowed_stored_paths: &[String],
    ) -> Vec<(u32, String, usize, usize, u32, u32, u32, u32, String)> {
        self.inner.resolve_effect_sinks(effect, allowed_stored_paths)
    }

    /// Evaluate one flow rule with the full evaluator, the one the Python
    /// surfaces run through `PyFlowEngine::evaluate_rule`.
    ///
    /// Inputs are occurrence nodes from `resolve_endpoints` (and
    /// `expand_sources` / `resolve_effect_sinks`):
    ///
    /// - `sources`: `(node, stored_path, span_start_byte, span_end_byte)`
    /// - `sinks`: sink nodes; a hit's `sink_idx` indexes this slice
    /// - `sanitizers`: `(node, control_node, stored_path, span_start_byte,
    ///   span_end_byte)` for value sanitizers (`not-through`)
    /// - `return_sanitizers`: nodes of `effect: returns` sanitizers, whose
    ///   result is clean while their argument stays tainted
    /// - `scope_sanitizers`: control nodes of scope sanitizers, which clear
    ///   every tainted value where control meets them
    /// - `quantifier`: `"all_paths"`, the default of a rule (the value must
    ///   be sanitized on every control path to the sink), or `"some_path"`
    /// - `max_call_depth`: nested resolved calls a flow may cross; `None`
    ///   for no limit, which is the default of every Python surface
    ///
    /// Each hit carries the witness as steps whose `line` is 0-based.  A hit
    /// with an empty `path` was kept conservatively: the control/value
    /// correlation met recursion or ran out of its state budget.
    #[allow(clippy::too_many_arguments)]
    pub fn evaluate_rule(
        &self,
        sources: &[(u32, String, usize, usize)],
        sinks: &[u32],
        sanitizers: &[(u32, u32, String, usize, usize)],
        return_sanitizers: &[u32],
        scope_sanitizers: &[u32],
        quantifier: &str,
        max_call_depth: Option<usize>,
    ) -> Result<Vec<NativeFlowHit>, String> {
        let engine = &self.inner;
        let hits = engine.evaluate_rule(
            sources,
            sinks,
            sanitizers,
            return_sanitizers,
            scope_sanitizers,
            quantifier,
            max_call_depth,
            None,
        )?;
        Ok(hits
            .into_iter()
            .map(|hit| NativeFlowHit {
                source_idx: hit.source_idx,
                sink_idx: hit.sink_idx,
                via_call: hit.via_call,
                path: hit
                    .path
                    .into_iter()
                    .map(|node| {
                        let ev = &engine.events[node as usize];
                        NativeWitnessStep {
                            file_path: engine.file_paths[ev.file_idx as usize].clone(),
                            line: ev.start_line,
                            col: ev.start_col,
                            role: ev.role_str(&engine.file_strings).to_owned(),
                            binding: ev.binding(&engine.file_strings).unwrap_or("").to_owned(),
                        }
                    })
                    .collect(),
            })
            .collect())
    }

    /// `evaluate_rule` for a rule that has only value sanitizers, each of
    /// which must be met on every path (`"all_paths"`, as a `not-through`
    /// rule means): no scope or `returns` sanitizers.
    pub fn evaluate_simple(
        &self,
        sources: &[(u32, String, usize, usize)],
        sinks: &[u32],
        sanitizers: &[(u32, u32, String, usize, usize)],
        max_call_depth: Option<usize>,
    ) -> Vec<NativeFlowHit> {
        self.evaluate_rule(sources, sinks, sanitizers, &[], &[], "all_paths", max_call_depth)
            .expect("all_paths is a valid quantifier")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    type Span = (String, usize, usize, String, Vec<(String, usize, usize, String)>);

    const SOURCE: &str = "\
def enclosed():
    x = \"ok\"
    y = validate(x, source())
    sink(y)

def one_branch(flag):
    x = source()
    if flag:
        validate(x, 1)
    sink(x)

def every_path():
    x = source()
    validate(x, 1)
    sink(x)
";

    fn engine() -> NativeFlowEngine {
        let facts = crate::cfg::build_flow_facts(SOURCE, "py");
        let blob = crate::flow_blob::encode(facts.events, facts.edges);
        NativeFlowEngine::build(vec![("app.py".to_owned(), blob)], Vec::new(), Vec::new(), false)
            .expect("flow engine")
    }

    /// Every match of `text`, capturing as `$X` the first `capture` inside it.
    fn spans(text_start: &str, capture: Option<&str>) -> Vec<Span> {
        let mut found = Vec::new();
        let mut from = 0;
        while let Some(offset) = SOURCE[from..].find(text_start) {
            let start = from + offset;
            let end = start + SOURCE[start..].find('\n').expect("line end");
            let text = &SOURCE[start..end];
            let captures = capture
                .map(|name| {
                    let at = start + text.find(name).expect("capture");
                    vec![("X".to_owned(), at, at + name.len(), name.to_owned())]
                })
                .unwrap_or_default();
            found.push(("app.py".to_owned(), start, end, text.to_owned(), captures));
            from = end;
        }
        found
    }

    fn line_of(byte: usize) -> usize {
        SOURCE[..byte].matches('\n').count() + 1
    }

    /// The lines of the sinks a rule with `validate($X, $_)` as its only
    /// sanitizer reports, by the given evaluation.
    fn reported(
        evaluate: impl Fn(
            &NativeFlowEngine,
            &[(u32, String, usize, usize)],
            &[u32],
            &[(u32, u32, String, usize, usize)],
        ) -> Vec<NativeFlowHit>,
    ) -> Vec<usize> {
        let engine = engine();
        let source_spans = spans("source()", None);
        // `source()` ends at its closing parenthesis, not at the line's end.
        let source_spans: Vec<Span> = source_spans
            .into_iter()
            .map(|(path, start, _end, _text, captures)| {
                (path, start, start + "source()".len(), "source()".to_owned(), captures)
            })
            .collect();
        let sink_spans: Vec<Span> = ["sink(y)", "sink(x)"]
            .iter()
            .flat_map(|text| spans(text, Some(&text[5..6])))
            .collect();
        let sanitizer_spans = spans("validate(x", Some("x"));

        let sources: Vec<_> = engine
            .resolve_endpoints("source", &source_spans)
            .into_iter()
            .map(|(span, node, _variable, _completion)| {
                let (path, start, end, _, _) = &source_spans[span];
                (node, path.clone(), *start, *end)
            })
            .collect();
        let resolved_sinks = engine.resolve_endpoints("sink", &sink_spans);
        let sinks: Vec<u32> = resolved_sinks.iter().map(|row| row.1).collect();
        let sanitizers: Vec<_> = engine
            .resolve_endpoints("sanitizer", &sanitizer_spans)
            .into_iter()
            .map(|(span, node, _variable, completion)| {
                let (path, start, end, _, _) = &sanitizer_spans[span];
                (node, completion.unwrap_or(node), path.clone(), *start, *end)
            })
            .collect();
        assert_eq!((sources.len(), sinks.len(), sanitizers.len()), (3, 3, 3));

        let mut lines: Vec<usize> = evaluate(&engine, &sources, &sinks, &sanitizers)
            .into_iter()
            .map(|hit| line_of(sink_spans[resolved_sinks[hit.sink_idx].0].1))
            .collect();
        lines.sort_unstable();
        lines.dedup();
        lines
    }

    #[test]
    fn a_sanitizer_must_be_met_on_every_path_by_default() {
        let lines = reported(|engine, sources, sinks, sanitizers| {
            engine
                .evaluate_rule(sources, sinks, sanitizers, &[], &[], "all_paths", None)
                .unwrap()
        });
        // `enclosed`: the sanitizer call holds the source but validates `x`.
        // `one_branch`: the path that skips the `if` is not sanitized.
        assert_eq!(lines, vec![4, 10]);
    }

    #[test]
    fn some_path_accepts_a_sanitizer_on_one_branch() {
        let lines = reported(|engine, sources, sinks, sanitizers| {
            engine
                .evaluate_rule(sources, sinks, sanitizers, &[], &[], "some_path", None)
                .unwrap()
        });
        assert_eq!(lines, vec![4]);
    }

    #[test]
    fn evaluate_simple_is_the_default_evaluation() {
        // It used to accept a sanitizer on any one path, and to drop a source
        // whenever a sanitizer's text merely enclosed it.
        let lines = reported(|engine, sources, sinks, sanitizers| {
            engine.evaluate_simple(sources, sinks, sanitizers, None)
        });
        assert_eq!(lines, vec![4, 10]);
    }

    #[test]
    fn a_witness_runs_from_the_source_to_the_sink() {
        let engine = engine();
        let source_spans: Vec<Span> = spans("source()", None)
            .into_iter()
            .map(|(path, start, _end, _text, captures)| {
                (path, start, start + "source()".len(), "source()".to_owned(), captures)
            })
            .collect();
        let sink_spans = spans("sink(x)", Some("x"));
        let sources: Vec<_> = engine
            .resolve_endpoints("source", &source_spans)
            .into_iter()
            .map(|(span, node, _, _)| {
                let (path, start, end, _, _) = &source_spans[span];
                (node, path.clone(), *start, *end)
            })
            .collect();
        let sinks: Vec<u32> = engine
            .resolve_endpoints("sink", &sink_spans)
            .into_iter()
            .map(|row| row.1)
            .collect();

        let hits = engine
            .evaluate_rule(&sources, &sinks, &[], &[], &[], "all_paths", None)
            .unwrap();

        // Without a sanitizer both `sink(x)` are reached, each from the
        // `source()` of its own function.
        assert_eq!(hits.len(), 2);
        for hit in &hits {
            assert!(!hit.via_call);
            let first = hit.path.first().expect("witness");
            let last = hit.path.last().expect("witness");
            assert_eq!(first.file_path, "app.py");
            assert_eq!(first.line as usize + 1, line_of(sources[hit.source_idx].2));
            assert_eq!(last.line as usize + 1, line_of(sink_spans[hit.sink_idx].1));
        }
    }
}
