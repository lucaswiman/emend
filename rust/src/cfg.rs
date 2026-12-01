//! Per-function control flow graph construction from tree-sitter ASTs.
//!
//! Builds basic-block CFGs for functions in any supported language.
//! Language-specific tree-sitter node types and field names are driven by
//! the `[cfg]` section of the language config TOML (see [`CfgSection`]).

use std::collections::{HashMap, HashSet};
use crate::scope::{config_for_ext, CfgSection, LanguageConfig};

// ---------------------------------------------------------------------------
// Data model
// ---------------------------------------------------------------------------

/// Unique identifier for a basic block within a function CFG.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct BlockId(pub u32);

/// The kind of control-flow edge between basic blocks.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EdgeKind {
    /// Normal sequential flow (fallthrough).
    Fallthrough,
    /// Condition was true.
    TrueBranch,
    /// Condition was false.
    FalseBranch,
    /// Exception raised (try body → except handler).
    Exception,
    /// Finally clause (always taken).
    Finally,
    /// Loop back-edge (end of body → loop header).
    BackEdge,
    /// Explicit jump (return, raise, break, continue).
    Jump,
}

impl EdgeKind {
    pub fn as_str(self) -> &'static str {
        match self {
            EdgeKind::Fallthrough => "fallthrough",
            EdgeKind::TrueBranch => "true_branch",
            EdgeKind::FalseBranch => "false_branch",
            EdgeKind::Exception => "exception",
            EdgeKind::Finally => "finally",
            EdgeKind::BackEdge => "back_edge",
            EdgeKind::Jump => "jump",
        }
    }
}

/// A basic block: a maximal sequence of statements with no internal branches.
#[derive(Debug, Clone)]
pub struct BasicBlock {
    pub id: BlockId,
    pub start_byte: usize,
    pub end_byte: usize,
    pub start_line: u32,
    pub end_line: u32,
    /// Byte ranges of statements in this block.
    pub statements: Vec<(usize, usize)>,
    /// Variable definitions: (name, line, col, kind).
    /// Kind is "write", "aug_write", or "del".
    pub defs: Vec<(String, u32, u32, String)>,
    /// Variable uses: (name, line, col, kind).
    /// Kind is "read".
    pub uses: Vec<(String, u32, u32, String)>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct FinallyTransition {
    pub scope: u32,
    pub reason: u32,
    pub entering: bool,
}

/// A control-flow edge.
#[derive(Debug, Clone)]
pub struct CfgEdge {
    pub from: BlockId,
    pub to: BlockId,
    pub kind: EdgeKind,
    /// For conditional edges: byte range of the condition expression.
    pub condition: Option<(usize, usize)>,
    /// Immutable syntactic region whose evaluations may enter this handler.
    pub protected_range: Option<(usize, usize)>,
    pub shadows_outer: bool,
    pub resume_from: Option<BlockId>,
    pub finally_transitions: Vec<FinallyTransition>,
    /// Return evaluation block whose value this normal completion commits.
    pub return_value_from: Option<BlockId>,
}

/// The complete CFG for one function.
#[derive(Debug, Clone)]
pub struct FunctionCfg {
    pub func_name: String,
    pub func_start_line: u32,
    pub func_end_line: u32,
    pub entry: BlockId,
    pub exit: BlockId,
    pub blocks: Vec<BasicBlock>,
    pub edges: Vec<CfgEdge>,
}

impl FunctionCfg {
    /// Return IDs of non-exit basic blocks unreachable from `self.entry`.
    pub fn unreachable_blocks(&self) -> Vec<u32> {
        let mut reachable = std::collections::HashSet::new();
        let mut queue = std::collections::VecDeque::new();
        reachable.insert(self.entry.0);
        queue.push_back(self.entry.0);
        while let Some(cur) = queue.pop_front() {
            for e in &self.edges {
                if e.from.0 == cur && reachable.insert(e.to.0) {
                    queue.push_back(e.to.0);
                }
            }
        }
        self.blocks
            .iter()
            .filter(|b| b.id.0 != self.exit.0 && !b.statements.is_empty() && !reachable.contains(&b.id.0))
            .map(|b| b.id.0)
            .collect()
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FlowEvent {
    pub id: u32,
    pub func_id: String,
    pub func_name: String,
    pub func_start: usize,
    pub role: String,
    pub var: Option<String>,
    pub access_path: Option<String>,
    pub block: u32,
    pub start_byte: usize,
    pub end_byte: usize,
    pub start_line: u32,
    pub start_col: u32,
    pub end_line: u32,
    pub end_col: u32,
    pub ordinal: u32,
    pub call_id: Option<u32>,
    pub arg_index: Option<u32>,
    pub arg_name: Option<String>,
    pub text: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct FlowEdge {
    pub from: u32,
    pub to: u32,
    pub kind: String,
}

#[derive(Debug, Clone, Default)]
pub struct FlowFacts {
    pub events: Vec<FlowEvent>,
    pub edges: Vec<FlowEdge>,
}

// ---------------------------------------------------------------------------
// CFG queries (predecessors, dominators)
// ---------------------------------------------------------------------------

impl FunctionCfg {
    pub fn predecessors(&self, block_id: BlockId) -> Vec<BlockId> {
        self.edges
            .iter()
            .filter(|e| e.to == block_id)
            .map(|e| e.from)
            .collect()
    }

    /// Build predecessor adjacency list (block_id → list of predecessors).
    fn pred_adj(&self) -> HashMap<BlockId, Vec<BlockId>> {
        let mut adj: HashMap<BlockId, Vec<BlockId>> = HashMap::new();
        for b in &self.blocks {
            adj.insert(b.id, Vec::new());
        }
        for e in &self.edges {
            adj.entry(e.to).or_default().push(e.from);
        }
        adj
    }

    /// Iterative dominator fixpoint using pre-built adjacency lists.
    fn compute_dominator_map(
        blocks: &[BasicBlock],
        adj: &HashMap<BlockId, Vec<BlockId>>,
        root: BlockId,
    ) -> HashMap<BlockId, HashSet<BlockId>> {
        let all_ids: HashSet<BlockId> = blocks.iter().map(|b| b.id).collect();
        let mut dom: HashMap<BlockId, HashSet<BlockId>> = HashMap::new();

        for b in blocks {
            if b.id == root {
                let mut s = HashSet::new();
                s.insert(root);
                dom.insert(b.id, s);
            } else {
                dom.insert(b.id, all_ids.clone());
            }
        }

        let mut changed = true;
        while changed {
            changed = false;
            for b in blocks {
                if b.id == root {
                    continue;
                }
                let neighbors = adj.get(&b.id).map(|v| v.as_slice()).unwrap_or(&[]);
                if neighbors.is_empty() {
                    let mut s = HashSet::new();
                    s.insert(b.id);
                    if dom[&b.id] != s {
                        dom.insert(b.id, s);
                        changed = true;
                    }
                    continue;
                }
                let mut new_dom = dom[&neighbors[0]].clone();
                for p in &neighbors[1..] {
                    let pd = &dom[p];
                    new_dom.retain(|x| pd.contains(x));
                }
                new_dom.insert(b.id);
                if dom[&b.id] != new_dom {
                    dom.insert(b.id, new_dom);
                    changed = true;
                }
            }
        }

        dom
    }

    /// Compute the set of dominators for a given block.
    pub fn dominators(&self, block_id: BlockId) -> HashSet<BlockId> {
        let adj = self.pred_adj();
        let dom = Self::compute_dominator_map(&self.blocks, &adj, self.entry);
        dom.get(&block_id).cloned().unwrap_or_default()
    }
}

// ---------------------------------------------------------------------------
// CFG builder
// ---------------------------------------------------------------------------

struct CfgBuilder<'a> {
    source: &'a [u8],
    cfg_sec: &'a CfgSection,
    blocks: Vec<BasicBlock>,
    edges: Vec<CfgEdge>,
    next_id: u32,
    exit_block: BlockId,
    /// Stack of (loop_header, loop_exit) for break/continue.
    loop_stack: Vec<(BlockId, BlockId)>,
    finally_jumps: Vec<usize>,
}

impl<'a> CfgBuilder<'a> {
    fn new(source: &'a [u8], cfg_sec: &'a CfgSection) -> Self {
        let mut builder = CfgBuilder {
            source,
            cfg_sec,
            blocks: Vec::new(),
            edges: Vec::new(),
            next_id: 0,
            exit_block: BlockId(0), // placeholder
            loop_stack: Vec::new(),
            finally_jumps: Vec::new(),
        };
        // Allocate entry block
        let _entry = builder.new_block_at(0, 0, 0);
        // Allocate exit block (synthetic)
        let exit = builder.new_block_at(0, 0, 0);
        builder.exit_block = exit;
        builder
    }

    fn new_block_at(&mut self, start_byte: usize, start_line: u32, end_line: u32) -> BlockId {
        let id = BlockId(self.next_id);
        self.next_id += 1;
        self.blocks.push(BasicBlock {
            id,
            start_byte,
            end_byte: start_byte,
            start_line,
            end_line,
            statements: Vec::new(),
            defs: Vec::new(),
            uses: Vec::new(),
        });
        id
    }

    fn new_block_from_node(&mut self, node: tree_sitter::Node) -> BlockId {
        self.new_block_at(
            node.start_byte(),
            node.start_position().row as u32,
            node.end_position().row as u32,
        )
    }

    fn add_edge(&mut self, from: BlockId, to: BlockId, kind: EdgeKind) {
        self.add_edge_cond(from, to, kind, None);
    }

    fn add_edge_cond(
        &mut self,
        from: BlockId,
        to: BlockId,
        kind: EdgeKind,
        cond: Option<(usize, usize)>,
    ) {
        self.edges.push(CfgEdge {
            from,
            to,
            kind,
            condition: cond,
            protected_range: None,
            shadows_outer: false,
            resume_from: None,
            finally_transitions: Vec::new(),
            return_value_from: None,
        });
    }

    fn add_exception_edge(&mut self, from: BlockId, to: BlockId, region: tree_sitter::Node, shadows_outer: bool) {
        self.edges.push(CfgEdge {
            from, to, kind: EdgeKind::Exception, condition: None,
            protected_range: Some((region.start_byte(), region.end_byte())),
            shadows_outer, resume_from: None, finally_transitions: Vec::new(),
            return_value_from: None,
        });
    }

    fn tag_finally_edge(&mut self, scope: BlockId, reason: u32, entering: bool) {
        self.edges.last_mut().unwrap().finally_transitions.push(FinallyTransition {
            scope: scope.0, reason, entering,
        });
    }

    fn route_finally_jumps(&mut self, region: tree_sitter::Node, finalizer: BlockId, jump_start: usize) -> Vec<(BlockId, EdgeKind, u32)> {
        let inside = |block: &BasicBlock| region.start_byte() <= block.start_byte
            && block.start_byte < region.end_byte();
        let mut continuations = Vec::new();
        for &index in &self.finally_jumps[jump_start..] {
            let edge = &mut self.edges[index];
            if inside(&self.blocks[edge.from.0 as usize]) && !inside(&self.blocks[edge.to.0 as usize]) {
                let reason = continuations.len() as u32 + 2;
                continuations.push((edge.to, edge.kind, reason));
                edge.finally_transitions.push(FinallyTransition { scope: finalizer.0, reason, entering: true });
                edge.to = finalizer;
                edge.kind = EdgeKind::Finally;
            }
        }
        continuations
    }

    fn resume_finally_jumps(&mut self, end: BlockId, scope: BlockId, continuations: Vec<(BlockId, EdgeKind, u32)>) {
        for (target, kind, reason) in continuations {
            self.add_edge(end, target, kind);
            self.tag_finally_edge(scope, reason, false);
            self.finally_jumps.push(self.edges.len() - 1);
        }
    }

    fn block_mut(&mut self, block_id: BlockId) -> &mut BasicBlock {
        &mut self.blocks[block_id.0 as usize]
    }

    fn update_block_range(&mut self, block_id: BlockId, node: tree_sitter::Node) {
        let b = self.block_mut(block_id);
        if b.start_byte == 0 && b.start_line == 0 && b.statements.is_empty() {
            b.start_byte = node.start_byte();
            b.start_line = node.start_position().row as u32;
        }
        b.end_byte = node.end_byte();
        b.end_line = node.end_position().row as u32;
    }

    fn add_statement(&mut self, block_id: BlockId, node: tree_sitter::Node) {
        self.update_block_range(block_id, node);
        let b = self.block_mut(block_id);
        b.statements.push((node.start_byte(), node.end_byte()));
    }

    fn node_text(&self, node: tree_sitter::Node) -> &str {
        node.utf8_text(self.source).unwrap_or("")
    }

    // ---- Def/use extraction ----------------------------------------------

    fn collect_defs_uses(&mut self, block_id: BlockId, node: tree_sitter::Node) {
        let kind = node.kind();

        // Check delete_nodes first (del x → def with kind="del")
        if self.cfg_sec.delete_nodes.iter().any(|n| n == kind) {
            let mut cursor = node.walk();
            for child in node.children(&mut cursor) {
                if child.is_named() {
                    self.collect_defs_from_target(block_id, child, "del");
                }
            }
            return;
        }

        // Check def_use_rules from config
        for rule in &self.cfg_sec.def_use_rules {
            if kind == rule.node {
                // Determine the def kind based on the node type.
                // Augmented assignments (+=, -=, etc.) read-then-write the target.
                let is_augmented = kind.contains("augmented");
                let def_kind = if is_augmented { "aug_write" } else { "write" };

                if let Some(target) = node.child_by_field_name(&rule.target) {
                    self.collect_defs_from_target(block_id, target, def_kind);
                    // For augmented assignment, the target is also read.
                    if is_augmented {
                        self.collect_uses_from_expr(block_id, target);
                    }
                }
                if let Some(value) = node.child_by_field_name(&rule.value) {
                    self.collect_uses_from_expr(block_id, value);
                }
                return;
            }
        }

        // Return/throw: uses from the value expression
        if self.cfg_sec.return_nodes.iter().any(|n| n == kind)
            || self.cfg_sec.throw_nodes.iter().any(|n| n == kind)
        {
            let mut cursor = node.walk();
            for child in node.children(&mut cursor) {
                if child.is_named() {
                    self.collect_uses_from_expr(block_id, child);
                }
            }
            return;
        }

        // Expression statement: unwrap and recurse
        if !self.cfg_sec.expression_statement_node.is_empty()
            && kind == self.cfg_sec.expression_statement_node
        {
            if let Some(child) = node.child(0) {
                self.collect_defs_uses(block_id, child);
            }
            return;
        }

        // Fallback: recurse into named children looking for def_use_rule matches
        // (e.g., lexical_declaration > variable_declarator in TS)
        let mut found_rule = false;
        let rule_nodes: Vec<String> = self.cfg_sec.def_use_rules.iter().map(|r| r.node.clone()).collect();
        let mut cursor = node.walk();
        let children: Vec<_> = node.children(&mut cursor).filter(|c| c.is_named()).collect();
        for child in children {
            if rule_nodes.iter().any(|r| r == child.kind()) {
                self.collect_defs_uses(block_id, child);
                found_rule = true;
            }
        }
        if !found_rule {
            self.collect_uses_from_expr(block_id, node);
        }
    }

    /// Build a dotted qualified name from an attribute access node (e.g. "obj.field").
    /// Returns None if the object is too complex (e.g. a function call).
    fn collect_dotted_name(&self, node: tree_sitter::Node) -> Option<String> {
        let kind = node.kind();
        let id_node = &self.cfg_sec.identifier_node;
        let attr_node = &self.cfg_sec.attribute_node;

        if !id_node.is_empty() && kind == id_node {
            let name = self.node_text(node);
            if self.cfg_sec.skip_identifiers.iter().any(|s| s == name) {
                return None;
            }
            return Some(name.to_string());
        }
        if !attr_node.is_empty() && kind == attr_node {
            let obj_field = &self.cfg_sec.attribute_object_field;
            let name_field = &self.cfg_sec.attribute_name_field;
            if let (Some(obj), Some(attr)) = (
                node.child_by_field_name(obj_field.as_str()),
                node.child_by_field_name(name_field.as_str()),
            ) {
                let prefix = self.collect_dotted_name(obj)?;
                let attr_name = self.node_text(attr);
                return Some(format!("{}.{}", prefix, attr_name));
            }
        }
        None
    }

    /// Build a subscript qualified name like "data['key']" from a subscript node.
    /// Returns None if the index is not a simple string literal.
    fn collect_subscript_name(&self, node: tree_sitter::Node) -> Option<String> {
        let sub_node = &self.cfg_sec.subscript_node;
        if sub_node.is_empty() || node.kind() != sub_node {
            return None;
        }
        let val_field = &self.cfg_sec.subscript_value_field;
        let idx_field = &self.cfg_sec.subscript_index_field;
        if val_field.is_empty() || idx_field.is_empty() {
            return None;
        }
        let obj = node.child_by_field_name(val_field.as_str())?;
        let idx = node.child_by_field_name(idx_field.as_str())?;
        // Only handle string literal keys
        if !self.cfg_sec.string_nodes.iter().any(|s| s == idx.kind()) {
            return None;
        }
        // Get the base name (identifier or dotted attribute)
        let base = if !self.cfg_sec.identifier_node.is_empty() && obj.kind() == self.cfg_sec.identifier_node {
            let name = self.node_text(obj);
            if self.cfg_sec.skip_identifiers.iter().any(|s| s == name) {
                return None;
            }
            name.to_string()
        } else {
            self.collect_dotted_name(obj)?
        };
        let key_text = self.node_text(idx);
        Some(format!("{}[{}]", base, key_text))
    }

    /// Get the base object node from an attribute or subscript access node.
    /// Uses pre-copied field names to avoid borrow conflicts with mutable self.
    fn find_access_base<'b>(&self, node: tree_sitter::Node<'b>) -> Option<tree_sitter::Node<'b>> {
        let kind = node.kind();
        let attr_node = &self.cfg_sec.attribute_node;
        let sub_node = &self.cfg_sec.subscript_node;
        if !attr_node.is_empty() && kind == attr_node {
            return node.child_by_field_name(self.cfg_sec.attribute_object_field.as_str());
        }
        if !sub_node.is_empty() && kind == sub_node {
            return node.child_by_field_name(self.cfg_sec.subscript_value_field.as_str());
        }
        None
    }

    fn collect_defs_from_target(&mut self, block_id: BlockId, node: tree_sitter::Node, def_kind: &str) {
        let kind = node.kind();
        let id_node = &self.cfg_sec.identifier_node;

        if !id_node.is_empty() && kind == id_node {
            let name = self.node_text(node).to_string();
            let line = node.start_position().row as u32;
            let col = node.start_position().column as u32;
            self.block_mut(block_id).defs.push((name, line, col, def_kind.to_string()));
            return;
        }

        // Destructuring targets
        if self.cfg_sec.destructure_nodes.iter().any(|n| n == kind) {
            let mut cursor = node.walk();
            for child in node.children(&mut cursor) {
                if child.is_named() {
                    self.collect_defs_from_target(block_id, child, def_kind);
                }
            }
            return;
        }

        // Attribute access on LHS → emit qualified name as def, base as use
        if self.cfg_sec.attribute_access_nodes.iter().any(|n| n == kind) {
            // Try to build a qualified name for field-level / subscript tracking
            let qualified = self.collect_dotted_name(node)
                .or_else(|| self.collect_subscript_name(node));
            if let Some(qname) = qualified {
                let line = node.start_position().row as u32;
                let col = node.start_position().column as u32;
                // Find base object node before mutable borrow
                let base_node = self.find_access_base(node);
                self.block_mut(block_id).defs.push((qname, line, col, def_kind.to_string()));
                // Also emit the base object as a use (reading obj to set obj.field)
                if let Some(base) = base_node {
                    self.collect_uses_from_expr(block_id, base);
                }
            } else {
                // Fallback: treat as pure uses (complex expressions)
                self.collect_uses_from_expr(block_id, node);
            }
            return;
        }
    }

    fn collect_uses_from_expr(&mut self, block_id: BlockId, node: tree_sitter::Node) {
        let kind = node.kind();
        let id_node = &self.cfg_sec.identifier_node;

        if !id_node.is_empty() && kind == id_node {
            let name = self.node_text(node).to_string();
            if self.cfg_sec.skip_identifiers.iter().any(|s| s == &name) {
                return;
            }
            let line = node.start_position().row as u32;
            let col = node.start_position().column as u32;
            self.block_mut(block_id).uses.push((name, line, col, "read".to_string()));
            return;
        }
        // Attribute/subscript access → emit qualified name as use
        if self.cfg_sec.attribute_access_nodes.iter().any(|n| n == kind) {
            let qualified = self.collect_dotted_name(node)
                .or_else(|| self.collect_subscript_name(node));
            if let Some(qname) = qualified {
                let line = node.start_position().row as u32;
                let col = node.start_position().column as u32;
                let base_node = self.find_access_base(node);
                self.block_mut(block_id).uses.push((qname, line, col, "read".to_string()));
                // Also emit the base object as a use for backward compat
                if let Some(base) = base_node {
                    self.collect_uses_from_expr(block_id, base);
                }
                return;
            }
        }
        // Recurse into children
        let mut cursor = node.walk();
        for child in node.children(&mut cursor) {
            if child.is_named() {
                self.collect_uses_from_expr(block_id, child);
            }
        }
    }

    // ---- Statement dispatch -----------------------------------------------

    /// Walk statements in a body node. Returns the current block after
    /// processing (may differ from `current` if a terminator was hit).
    fn walk_body(&mut self, body: tree_sitter::Node, mut current: BlockId) -> Option<BlockId> {
        // If the body node itself is a control-flow terminator (e.g. a
        // return_expression used as a Rust match-arm value), handle it as a
        // single statement instead of iterating its children.
        let bk = body.kind();
        if self.cfg_sec.return_nodes.iter().any(|n| n == bk)
            || self.cfg_sec.throw_nodes.iter().any(|n| n == bk)
            || self.cfg_sec.break_nodes.iter().any(|n| n == bk)
            || self.cfg_sec.continue_nodes.iter().any(|n| n == bk)
        {
            return self.walk_statement(body, current);
        }

        // Collect children upfront: tree-sitter cursors can't be shared with
        // recursive walks, and the builder mutates self during iteration.
        let mut cursor = body.walk();
        let children: Vec<_> = body.children(&mut cursor)
            .filter(|c| c.is_named() && c.kind() != "comment" && c.kind() != "line_comment"
                    && c.kind() != "block_comment")
            .collect();
        let mut terminated = false;

        for child in children {
            if terminated {
                // After a terminator, remaining statements go into an
                // unreachable block (no incoming edges).
                let unreachable = self.new_block_from_node(child);
                current = unreachable;
                terminated = false;
            }
            match self.walk_statement(child, current) {
                Some(next) => current = next,
                None => {
                    terminated = true;
                }
            }
        }

        if terminated {
            None
        } else {
            Some(current)
        }
    }

    /// Process a single statement. Returns the block to continue from,
    /// or None if control flow was terminated.
    fn walk_statement(
        &mut self,
        node: tree_sitter::Node,
        current: BlockId,
    ) -> Option<BlockId> {
        let kind = node.kind();

        // Unwrap expression_statement to check if inner is a control flow node.
        // Languages like Rust wrap if/match/loop expressions in expression_statement.
        if !self.cfg_sec.expression_statement_node.is_empty()
            && kind == self.cfg_sec.expression_statement_node
        {
            if let Some(inner) = node.named_child(0) {
                let ik = inner.kind();
                let is_cf = self.cfg_sec.if_nodes.iter().any(|n| n == ik)
                    || self.cfg_sec.for_nodes.iter().any(|n| n == ik)
                    || self.cfg_sec.c_style_for_nodes.iter().any(|n| n == ik)
                    || self.cfg_sec.while_nodes.iter().any(|n| n == ik)
                    || self.cfg_sec.loop_nodes.iter().any(|n| n == ik)
                    || self.cfg_sec.try_nodes.iter().any(|n| n == ik)
                    || self.cfg_sec.match_nodes.iter().any(|n| n == ik)
                    || self.cfg_sec.return_nodes.iter().any(|n| n == ik)
                    || self.cfg_sec.throw_nodes.iter().any(|n| n == ik)
                    || self.cfg_sec.break_nodes.iter().any(|n| n == ik)
                    || self.cfg_sec.continue_nodes.iter().any(|n| n == ik);
                if is_cf {
                    return self.walk_statement(inner, current);
                }
            }
        }

        if self.cfg_sec.if_nodes.iter().any(|n| n == kind) {
            return self.walk_if(node, current);
        }
        if self.cfg_sec.for_nodes.iter().any(|n| n == kind) {
            return self.walk_for(node, current);
        }
        if self.cfg_sec.c_style_for_nodes.iter().any(|n| n == kind) {
            return self.walk_c_style_for(node, current);
        }
        if self.cfg_sec.while_nodes.iter().any(|n| n == kind) {
            return self.walk_while(node, current);
        }
        if self.cfg_sec.loop_nodes.iter().any(|n| n == kind) {
            return self.walk_infinite_loop(node, current);
        }
        if self.cfg_sec.try_nodes.iter().any(|n| n == kind) {
            return self.walk_try(node, current);
        }
        if self.cfg_sec.with_nodes.iter().any(|n| n == kind) {
            return self.walk_with(node, current);
        }
        if self.cfg_sec.match_nodes.iter().any(|n| n == kind) {
            return self.walk_match(node, current);
        }
        if self.cfg_sec.return_nodes.iter().any(|n| n == kind)
            || self.cfg_sec.throw_nodes.iter().any(|n| n == kind)
        {
            self.add_statement(current, node);
            self.collect_defs_uses(current, node);
            if self.cfg_sec.return_nodes.iter().any(|n| n == kind) {
                // Outside every protected source span: finalizers intercept the
                // evaluation-to-completion jump, preserving this exact return.
                let completion = self.new_block_at(0, 0, 0);
                self.add_edge(completion, self.exit_block, EdgeKind::Fallthrough);
                self.edges.last_mut().unwrap().return_value_from = Some(current);
                self.add_edge(current, completion, EdgeKind::Jump);
                self.finally_jumps.push(self.edges.len() - 1);
            } else {
                self.add_edge(current, self.exit_block, EdgeKind::Jump);
            }
            return None;
        }
        if self.cfg_sec.break_nodes.iter().any(|n| n == kind) {
            self.add_statement(current, node);
            if let Some(&(_, loop_exit)) = self.loop_stack.last() {
                self.add_edge(current, loop_exit, EdgeKind::Jump);
                self.finally_jumps.push(self.edges.len() - 1);
            }
            return None;
        }
        if self.cfg_sec.continue_nodes.iter().any(|n| n == kind) {
            self.add_statement(current, node);
            if let Some(&(loop_header, _)) = self.loop_stack.last() {
                self.add_edge(current, loop_header, EdgeKind::BackEdge);
                self.finally_jumps.push(self.edges.len() - 1);
            }
            return None;
        }
        if self.cfg_sec.assert_nodes.iter().any(|n| n == kind) {
            self.add_statement(current, node);
            self.collect_defs_uses(current, node);
            return Some(current);
        }
        // Compound definitions (functions, classes) — skip their bodies
        if self.cfg_sec.definition_nodes.iter().any(|n| n == kind) {
            self.add_statement(current, node);
            return Some(current);
        }
        // Decorated definitions
        if !self.cfg_sec.decorated_node.is_empty() && kind == self.cfg_sec.decorated_node {
            self.add_statement(current, node);
            return Some(current);
        }

        // Simple statement: assignment, expression, import, etc.
        self.add_statement(current, node);
        self.collect_defs_uses(current, node);
        Some(current)
    }

    // ---- Compound statement handlers --------------------------------------

    fn walk_if(&mut self, node: tree_sitter::Node, current: BlockId) -> Option<BlockId> {
        if self.cfg_sec.if_style == "alternative" {
            self.walk_if_alternative(node, current)
        } else {
            self.walk_if_children(node, current)
        }
    }

    /// Python-style if: elif_clause / else_clause as direct children.
    fn walk_if_children(&mut self, node: tree_sitter::Node, current: BlockId) -> Option<BlockId> {
        let join = self.new_block_from_node(node);
        let mut all_terminated = true;

        let cond_field = &self.cfg_sec.condition_field;
        let cons_field = &self.cfg_sec.consequence_field;
        let elif_kind = &self.cfg_sec.elif_clause;
        let else_kind = &self.cfg_sec.else_clause;
        let body_field = &self.cfg_sec.body_field;

        let condition = node.child_by_field_name(cond_field);
        let cond_range = condition.map(|c| (c.start_byte(), c.end_byte()));

        if let Some(cond) = condition {
            self.collect_uses_from_expr(current, cond);
        }

        // True branch (consequence)
        if let Some(body) = node.child_by_field_name(cons_field) {
            let true_block = self.new_block_from_node(body);
            self.add_edge_cond(current, true_block, EdgeKind::TrueBranch, cond_range);
            if let Some(end) = self.walk_body(body, true_block) {
                self.add_edge(end, join, EdgeKind::Fallthrough);
                all_terminated = false;
            }
        }

        // elif/else children
        let mut cursor = node.walk();
        let mut has_else = false;
        let alternatives: Vec<_> = node.children(&mut cursor)
            .filter(|c| {
                (!elif_kind.is_empty() && c.kind() == elif_kind.as_str())
                    || (!else_kind.is_empty() && c.kind() == else_kind.as_str())
            })
            .collect();

        let mut prev_false_from = current;
        let mut prev_cond_range = cond_range;

        for alt in &alternatives {
            if !elif_kind.is_empty() && alt.kind() == elif_kind.as_str() {
                let elif_cond = alt.child_by_field_name(cond_field);
                let elif_cond_range = elif_cond.map(|c| (c.start_byte(), c.end_byte()));

                let elif_test_block = self.new_block_from_node(*alt);
                self.add_edge_cond(prev_false_from, elif_test_block, EdgeKind::FalseBranch, prev_cond_range);

                if let Some(cond) = elif_cond {
                    self.collect_uses_from_expr(elif_test_block, cond);
                }

                if let Some(body) = alt.child_by_field_name(cons_field) {
                    let body_block = self.new_block_from_node(body);
                    self.add_edge_cond(elif_test_block, body_block, EdgeKind::TrueBranch, elif_cond_range);
                    if let Some(end) = self.walk_body(body, body_block) {
                        self.add_edge(end, join, EdgeKind::Fallthrough);
                        all_terminated = false;
                    }
                }

                prev_false_from = elif_test_block;
                prev_cond_range = elif_cond_range;
            } else if !else_kind.is_empty() && alt.kind() == else_kind.as_str() {
                has_else = true;
                if let Some(body) = alt.child_by_field_name(body_field) {
                    let else_block = self.new_block_from_node(body);
                    self.add_edge_cond(prev_false_from, else_block, EdgeKind::FalseBranch, prev_cond_range);
                    if let Some(end) = self.walk_body(body, else_block) {
                        self.add_edge(end, join, EdgeKind::Fallthrough);
                        all_terminated = false;
                    }
                }
            }
        }

        if !has_else {
            self.add_edge_cond(prev_false_from, join, EdgeKind::FalseBranch, prev_cond_range);
            all_terminated = false;
        }

        if all_terminated { None } else { Some(join) }
    }

    /// TS/Rust-style if: else is a nested if in the "alternative" field.
    fn walk_if_alternative(&mut self, node: tree_sitter::Node, current: BlockId) -> Option<BlockId> {
        let join = self.new_block_from_node(node);
        let mut all_terminated = true;

        let cond_field = &self.cfg_sec.condition_field;
        let cons_field = &self.cfg_sec.consequence_field;
        let alt_field = &self.cfg_sec.alternative_field;
        let else_wrapper = &self.cfg_sec.else_wrapper;

        let condition = node.child_by_field_name(cond_field);
        let cond_range = condition.map(|c| (c.start_byte(), c.end_byte()));

        if let Some(cond) = condition {
            self.collect_uses_from_expr(current, cond);
        }

        // True branch (consequence)
        if let Some(body) = node.child_by_field_name(cons_field) {
            let true_block = self.new_block_from_node(body);
            self.add_edge_cond(current, true_block, EdgeKind::TrueBranch, cond_range);
            if let Some(end) = self.walk_body(body, true_block) {
                self.add_edge(end, join, EdgeKind::Fallthrough);
                all_terminated = false;
            }
        }

        // Alternative branch
        if let Some(alt) = node.child_by_field_name(alt_field) {
            // Unwrap else_wrapper if configured (Rust: else_clause wraps the body)
            let inner = if !else_wrapper.is_empty() && alt.kind() == else_wrapper.as_str() {
                unwrap_first_named_child(alt)
            } else {
                Some(alt)
            };

            if let Some(inner_node) = inner {
                if self.cfg_sec.if_nodes.iter().any(|n| n == inner_node.kind()) {
                    // else-if chain: recurse
                    let elif_block = self.new_block_from_node(inner_node);
                    self.add_edge_cond(current, elif_block, EdgeKind::FalseBranch, cond_range);
                    if self.walk_if_alternative_chain(inner_node, elif_block, join) {
                        all_terminated = false;
                    }
                } else {
                    // else block
                    let else_block = self.new_block_from_node(inner_node);
                    self.add_edge_cond(current, else_block, EdgeKind::FalseBranch, cond_range);
                    if let Some(end) = self.walk_body(inner_node, else_block) {
                        self.add_edge(end, join, EdgeKind::Fallthrough);
                        all_terminated = false;
                    }
                }
            }
        } else {
            // No alternative — false branch goes to join
            self.add_edge_cond(current, join, EdgeKind::FalseBranch, cond_range);
            all_terminated = false;
        }

        if all_terminated { None } else { Some(join) }
    }

    /// Helper for alternative-style else-if chains. Returns true if any branch is non-terminating.
    fn walk_if_alternative_chain(
        &mut self,
        node: tree_sitter::Node,
        current: BlockId,
        join: BlockId,
    ) -> bool {
        let cond_field = &self.cfg_sec.condition_field;
        let cons_field = &self.cfg_sec.consequence_field;
        let alt_field = &self.cfg_sec.alternative_field;
        let else_wrapper = &self.cfg_sec.else_wrapper;

        let mut any_non_term = false;

        let condition = node.child_by_field_name(cond_field);
        let cond_range = condition.map(|c| (c.start_byte(), c.end_byte()));

        if let Some(cond) = condition {
            self.collect_uses_from_expr(current, cond);
        }

        if let Some(body) = node.child_by_field_name(cons_field) {
            let true_block = self.new_block_from_node(body);
            self.add_edge_cond(current, true_block, EdgeKind::TrueBranch, cond_range);
            if let Some(end) = self.walk_body(body, true_block) {
                self.add_edge(end, join, EdgeKind::Fallthrough);
                any_non_term = true;
            }
        }

        if let Some(alt) = node.child_by_field_name(alt_field) {
            let inner = if !else_wrapper.is_empty() && alt.kind() == else_wrapper.as_str() {
                unwrap_first_named_child(alt)
            } else {
                Some(alt)
            };

            if let Some(inner_node) = inner {
                if self.cfg_sec.if_nodes.iter().any(|n| n == inner_node.kind()) {
                    let elif_block = self.new_block_from_node(inner_node);
                    self.add_edge_cond(current, elif_block, EdgeKind::FalseBranch, cond_range);
                    if self.walk_if_alternative_chain(inner_node, elif_block, join) {
                        any_non_term = true;
                    }
                } else {
                    let else_block = self.new_block_from_node(inner_node);
                    self.add_edge_cond(current, else_block, EdgeKind::FalseBranch, cond_range);
                    if let Some(end) = self.walk_body(inner_node, else_block) {
                        self.add_edge(end, join, EdgeKind::Fallthrough);
                        any_non_term = true;
                    }
                }
            }
        } else {
            self.add_edge_cond(current, join, EdgeKind::FalseBranch, cond_range);
            any_non_term = true;
        }

        any_non_term
    }

    fn walk_for(&mut self, node: tree_sitter::Node, current: BlockId) -> Option<BlockId> {
        let var_field = &self.cfg_sec.for_variable_field;
        let iter_field = &self.cfg_sec.for_iterable_field;
        let body_field = &self.cfg_sec.body_field;
        let else_kind = &self.cfg_sec.else_clause;
        let has_else = self.cfg_sec.for_has_else;

        let header = self.new_block_from_node(node);
        self.add_edge(current, header, EdgeKind::Fallthrough);

        if let Some(left) = node.child_by_field_name(var_field) {
            self.collect_defs_from_target(header, left, "write");
        }
        if let Some(right) = node.child_by_field_name(iter_field) {
            self.collect_uses_from_expr(header, right);
        }

        let exit = self.new_block_from_node(node);

        if let Some(body) = node.child_by_field_name(body_field) {
            let body_block = self.new_block_from_node(body);
            self.add_edge(header, body_block, EdgeKind::TrueBranch);

            self.loop_stack.push((header, exit));
            let body_end = self.walk_body(body, body_block);
            self.loop_stack.pop();

            if let Some(end) = body_end {
                self.add_edge(end, header, EdgeKind::BackEdge);
            }
        }

        // Else clause (Python only: executes when loop completes without break)
        if has_else && !else_kind.is_empty() {
            let mut cursor = node.walk();
            let else_clause = node.children(&mut cursor)
                .find(|c| c.kind() == else_kind.as_str());

            if let Some(else_node) = else_clause {
                if let Some(body) = else_node.child_by_field_name(body_field) {
                    let else_block = self.new_block_from_node(body);
                    self.add_edge(header, else_block, EdgeKind::FalseBranch);
                    if let Some(end) = self.walk_body(body, else_block) {
                        self.add_edge(end, exit, EdgeKind::Fallthrough);
                    }
                }
            } else {
                self.add_edge(header, exit, EdgeKind::FalseBranch);
            }
        } else {
            self.add_edge(header, exit, EdgeKind::FalseBranch);
        }

        Some(exit)
    }

    /// C-style for (TS `for (init; cond; update) { body }`).
    fn walk_c_style_for(&mut self, node: tree_sitter::Node, current: BlockId) -> Option<BlockId> {
        let body_field = &self.cfg_sec.body_field;
        let cond_field = &self.cfg_sec.condition_field;

        // Initializer: collect defs/uses
        if let Some(init) = node.child_by_field_name("initializer") {
            self.collect_defs_uses(current, init);
        }

        let header = self.new_block_from_node(node);
        self.add_edge(current, header, EdgeKind::Fallthrough);

        let condition = node.child_by_field_name(cond_field);
        let cond_range = condition.map(|c| (c.start_byte(), c.end_byte()));
        if let Some(cond) = condition {
            self.collect_uses_from_expr(header, cond);
        }

        let exit = self.new_block_from_node(node);

        if let Some(body) = node.child_by_field_name(body_field) {
            let body_block = self.new_block_from_node(body);
            self.add_edge_cond(header, body_block, EdgeKind::TrueBranch, cond_range);

            self.loop_stack.push((header, exit));
            let body_end = self.walk_body(body, body_block);
            self.loop_stack.pop();

            if let Some(end) = body_end {
                // Update expression
                if let Some(update) = node.child_by_field_name("increment") {
                    self.collect_defs_uses(end, update);
                }
                self.add_edge(end, header, EdgeKind::BackEdge);
            }
        }

        self.add_edge_cond(header, exit, EdgeKind::FalseBranch, cond_range);
        Some(exit)
    }

    fn walk_while(&mut self, node: tree_sitter::Node, current: BlockId) -> Option<BlockId> {
        let cond_field = &self.cfg_sec.condition_field;
        let body_field = &self.cfg_sec.body_field;
        let else_kind = &self.cfg_sec.else_clause;
        let has_else = self.cfg_sec.while_has_else;

        let header = self.new_block_from_node(node);
        self.add_edge(current, header, EdgeKind::Fallthrough);

        let condition = node.child_by_field_name(cond_field);
        let cond_range = condition.map(|c| (c.start_byte(), c.end_byte()));

        if let Some(cond) = condition {
            self.collect_uses_from_expr(header, cond);
        }

        let exit = self.new_block_from_node(node);

        if let Some(body) = node.child_by_field_name(body_field) {
            let body_block = self.new_block_from_node(body);
            self.add_edge_cond(header, body_block, EdgeKind::TrueBranch, cond_range);

            self.loop_stack.push((header, exit));
            let body_end = self.walk_body(body, body_block);
            self.loop_stack.pop();

            if let Some(end) = body_end {
                self.add_edge(end, header, EdgeKind::BackEdge);
            }
        }

        if has_else && !else_kind.is_empty() {
            let mut cursor = node.walk();
            let else_clause = node.children(&mut cursor)
                .find(|c| c.kind() == else_kind.as_str());

            if let Some(else_node) = else_clause {
                if let Some(body) = else_node.child_by_field_name(body_field) {
                    let else_block = self.new_block_from_node(body);
                    self.add_edge_cond(header, else_block, EdgeKind::FalseBranch, cond_range);
                    if let Some(end) = self.walk_body(body, else_block) {
                        self.add_edge(end, exit, EdgeKind::Fallthrough);
                    }
                }
            } else {
                self.add_edge_cond(header, exit, EdgeKind::FalseBranch, cond_range);
            }
        } else {
            self.add_edge_cond(header, exit, EdgeKind::FalseBranch, cond_range);
        }

        Some(exit)
    }

    /// Rust `loop { ... }` — infinite loop, only exits via break.
    fn walk_infinite_loop(&mut self, node: tree_sitter::Node, current: BlockId) -> Option<BlockId> {
        let body_field = &self.cfg_sec.body_field;

        let header = self.new_block_from_node(node);
        self.add_edge(current, header, EdgeKind::Fallthrough);

        let exit = self.new_block_from_node(node);

        if let Some(body) = node.child_by_field_name(body_field) {
            let body_block = self.new_block_from_node(body);
            self.add_edge(header, body_block, EdgeKind::Fallthrough);

            self.loop_stack.push((header, exit));
            let body_end = self.walk_body(body, body_block);
            self.loop_stack.pop();

            if let Some(end) = body_end {
                self.add_edge(end, header, EdgeKind::BackEdge);
            }
        }

        // No false branch — loop only exits via break (which jumps to exit)
        Some(exit)
    }

    fn walk_try(&mut self, node: tree_sitter::Node, current: BlockId) -> Option<BlockId> {
        if self.cfg_sec.try_style == "fields" {
            self.walk_try_fields(node, current)
        } else {
            self.walk_try_children(node, current)
        }
    }

    /// Python-style try: except_clause / else_clause / finally_clause as children.
    fn walk_try_children(&mut self, node: tree_sitter::Node, current: BlockId) -> Option<BlockId> {
        let jump_start = self.finally_jumps.len();
        let join = self.new_block_from_node(node);
        let mut all_terminated = true;

        let try_body_kind = &self.cfg_sec.try_body_node;
        let except_kinds = &self.cfg_sec.except_clauses;
        let else_kind = &self.cfg_sec.try_else_clause;
        let finally_kind = &self.cfg_sec.try_finally_clause;
        let id_node = &self.cfg_sec.identifier_node;
        let body_field = &self.cfg_sec.body_field;

        let mut cursor = node.walk();
        let children: Vec<_> = node.children(&mut cursor).collect();

        let mut try_body = None;
        let mut except_clauses = Vec::new();
        let mut else_clause = None;
        let mut finally_clause = None;

        for child in &children {
            let ck = child.kind();
            if !try_body_kind.is_empty() && ck == try_body_kind.as_str() && try_body.is_none() {
                try_body = Some(*child);
            } else if except_kinds.iter().any(|k| k == ck) {
                except_clauses.push(*child);
            } else if !else_kind.is_empty() && ck == else_kind.as_str() {
                else_clause = Some(*child);
            } else if !finally_kind.is_empty() && ck == finally_kind.as_str() {
                finally_clause = Some(*child);
            }
        }

        let mut try_end = None;
        let mut try_entry = None;
        if let Some(body) = try_body {
            let try_block = self.new_block_from_node(body);
            try_entry = Some(try_block);
            self.add_edge(current, try_block, EdgeKind::Fallthrough);
            try_end = self.walk_body(body, try_block);
        }

        let exhaustive_catch = except_clauses.iter().any(|clause| {
            clause.child_by_field_name(&self.cfg_sec.exception_type_field)
                .map(|value| self.cfg_sec.exhaustive_exception_types
                     .iter().any(|name| name == self.node_text(value)))
                .unwrap_or(true)
        });

        let mut handler_ends = Vec::new();
        let except_target = if !except_clauses.is_empty() {
            let first_except = self.new_block_from_node(except_clauses[0]);

            if let Some(te) = try_entry {
                self.add_exception_edge(te, first_except, try_body.unwrap(), exhaustive_catch);
            }

            let mut prev_dispatch: Option<BlockId> = None;
            for (i, except) in except_clauses.iter().enumerate() {
                let dispatch = if i == 0 { first_except }
                    else { self.new_block_from_node(*except) };
                if let Some(previous) = prev_dispatch {
                    self.add_edge(previous, dispatch, EdgeKind::FalseBranch);
                }
                prev_dispatch = Some(dispatch);
                let mut ec = except.walk();
                for c in except.children(&mut ec) {
                    if !id_node.is_empty() && c.kind() == id_node.as_str() {
                        let name = self.node_text(c).to_string();
                        self.block_mut(dispatch).defs.push((
                            name,
                            c.start_position().row as u32,
                            c.start_position().column as u32,
                            "write".to_string(),
                        ));
                    }
                    if !try_body_kind.is_empty() && c.kind() == try_body_kind.as_str() {
                        // A mismatch skips the body and its writes. Keep header
                        // expressions in dispatch, separate from body occurrences.
                        self.block_mut(dispatch).end_byte = c.start_byte();
                        let body = self.new_block_from_node(c);
                        self.add_edge(dispatch, body, EdgeKind::TrueBranch);
                        if let Some(end) = self.walk_body(c, body) {
                            handler_ends.push(end);
                            if finally_clause.is_none() {
                                self.add_edge(end, join, EdgeKind::Fallthrough);
                            }
                            all_terminated = false;
                        }
                    }
                }
            }

            Some(first_except)
        } else {
            None
        };

        if let Some(else_node) = else_clause {
            if let Some(body) = else_node.child_by_field_name(body_field) {
                let else_block = self.new_block_from_node(body);
                if let Some(te) = try_end {
                    self.add_edge(te, else_block, EdgeKind::Fallthrough);
                }
                match self.walk_body(body, else_block) {
                    Some(end) => {
                        if finally_clause.is_none() {
                            self.add_edge(end, join, EdgeKind::Fallthrough);
                        }
                        all_terminated = false;
                        try_end = Some(end);
                    }
                    None => { try_end = None; }
                }
            }
        } else if let Some(te) = try_end {
            if finally_clause.is_none() {
                self.add_edge(te, join, EdgeKind::Fallthrough);
            }
            all_terminated = false;
        }

        if let Some(fin_node) = finally_clause {
            let mut fc = fin_node.walk();
            for c in fin_node.children(&mut fc) {
                if !try_body_kind.is_empty() && c.kind() == try_body_kind.as_str() {
                    let fin_block = self.new_block_from_node(c);
                    if let Some(te) = try_end {
                        self.add_edge(te, fin_block, EdgeKind::Finally);
                        self.tag_finally_edge(fin_block, 0, true);
                    }
                    for &end in &handler_ends {
                        self.add_edge(end, fin_block, EdgeKind::Finally);
                        self.tag_finally_edge(fin_block, 0, true);
                    }
                    let continuations = self.route_finally_jumps(node, fin_block, jump_start);
                    let exception_start = self.edges.len();
                    if let Some(protected) = except_target.or(try_entry) {
                        for region in except_clauses.iter().copied().chain(else_clause).chain(
                            try_body.into_iter().filter(|_| !exhaustive_catch)
                        ) {
                            self.add_exception_edge(protected, fin_block, region, true);
                            self.tag_finally_edge(fin_block, 1, true);
                        }
                    }
                    let exception_end = self.edges.len();
                    if let Some(end) = self.walk_body(c, fin_block) {
                        self.resume_finally_jumps(end, fin_block, continuations);
                        for edge in &mut self.edges[exception_start..exception_end] {
                            edge.resume_from = Some(end);
                        }
                        all_terminated = try_end.is_none() && handler_ends.is_empty();
                        if !all_terminated {
                            self.add_edge(end, join, EdgeKind::Fallthrough);
                            self.tag_finally_edge(fin_block, 0, false);
                        }
                    } else {
                        all_terminated = true;
                    }
                }
            }
        }

        if all_terminated { None } else { Some(join) }
    }

    /// TS-style try: handler/finalizer as named fields.
    fn walk_try_fields(&mut self, node: tree_sitter::Node, current: BlockId) -> Option<BlockId> {
        let jump_start = self.finally_jumps.len();
        let join = self.new_block_from_node(node);
        let mut all_terminated = true;

        let catch_field = &self.cfg_sec.catch_field;
        let finalizer_field = &self.cfg_sec.finalizer_field;
        let body_field = &self.cfg_sec.body_field;

        // Try body
        let mut try_end = None;
        let mut try_entry = None;
        let mut handler_entry = None;
        let mut handler_end = None;
        if let Some(body) = node.child_by_field_name(body_field) {
            let try_block = self.new_block_from_node(body);
            try_entry = Some(try_block);
            self.add_edge(current, try_block, EdgeKind::Fallthrough);
            try_end = self.walk_body(body, try_block);

            // Exception edge from try entry
            if !catch_field.is_empty() {
                if let Some(handler) = node.child_by_field_name(catch_field) {
                    let handler_block = self.new_block_from_node(handler);
                    handler_entry = Some(handler_block);
                    self.add_exception_edge(try_block, handler_block, body, true);

                    // Walk handler body
                    if let Some(hbody) = handler.child_by_field_name(body_field) {
                        if let Some(end) = self.walk_body(hbody, handler_block) {
                            handler_end = Some(end);
                            if finalizer_field.is_empty()
                                || node.child_by_field_name(finalizer_field).is_none()
                            {
                                self.add_edge(end, join, EdgeKind::Fallthrough);
                            }
                            all_terminated = false;
                        }
                    }
                }
            }
        }

        // Connect try end
        let has_finalizer = !finalizer_field.is_empty()
            && node.child_by_field_name(finalizer_field).is_some();

        if let Some(te) = try_end {
            if !has_finalizer {
                self.add_edge(te, join, EdgeKind::Fallthrough);
            }
            all_terminated = false;
        }

        // Finalizer
        if !finalizer_field.is_empty() {
            if let Some(fin) = node.child_by_field_name(finalizer_field) {
                let fin_block = self.new_block_from_node(fin);
                if let Some(te) = try_end {
                    self.add_edge(te, fin_block, EdgeKind::Finally);
                        self.tag_finally_edge(fin_block, 0, true);
                }
                if let Some(end) = handler_end {
                    self.add_edge(end, fin_block, EdgeKind::Finally);
                        self.tag_finally_edge(fin_block, 0, true);
                }
                let continuations = self.route_finally_jumps(node, fin_block, jump_start);
                let exception_start = self.edges.len();
                if let Some(protected) = handler_entry.or(try_entry) {
                    let region = node.child_by_field_name(catch_field)
                        .or_else(|| node.child_by_field_name(body_field)).unwrap();
                    self.add_exception_edge(protected, fin_block, region, true);
                            self.tag_finally_edge(fin_block, 1, true);
                }
                let exception_end = self.edges.len();
                let body = fin.child_by_field_name(body_field).unwrap_or(fin);
                if let Some(end) = self.walk_body(body, fin_block) {
                    self.resume_finally_jumps(end, fin_block, continuations);
                    for edge in &mut self.edges[exception_start..exception_end] {
                        edge.resume_from = Some(end);
                    }
                    all_terminated = try_end.is_none() && handler_end.is_none();
                    if !all_terminated {
                        self.add_edge(end, join, EdgeKind::Fallthrough);
                        self.tag_finally_edge(fin_block, 0, false);
                    }
                } else {
                    all_terminated = true;
                }
            }
        }

        if all_terminated { None } else { Some(join) }
    }

    fn walk_with(&mut self, node: tree_sitter::Node, current: BlockId) -> Option<BlockId> {
        let body_field = &self.cfg_sec.body_field;

        // Collect context manager uses and "as" defs
        let mut cursor = node.walk();
        for child in node.children(&mut cursor) {
            if child.kind() == "with_clause" || child.kind() == "with_item" {
                let mut ic = child.walk();
                for item in child.children(&mut ic) {
                    if item.kind() == "with_item" {
                        if let Some(val) = item.child_by_field_name("value") {
                            self.collect_uses_from_expr(current, val);
                        }
                        if let Some(alias) = item.child_by_field_name("alias") {
                            self.collect_defs_from_target(current, alias, "write");
                        }
                    } else if item.kind() == "as_pattern" {
                        if let Some(val) = item.child(0) {
                            self.collect_uses_from_expr(current, val);
                        }
                        if let Some(alias) = item.child(2) {
                            self.collect_defs_from_target(current, alias, "write");
                        }
                    }
                }
            }
        }

        if let Some(body) = node.child_by_field_name(body_field) {
            self.walk_body(body, current)
        } else {
            Some(current)
        }
    }

    fn walk_match(&mut self, node: tree_sitter::Node, current: BlockId) -> Option<BlockId> {
        let subject_field = &self.cfg_sec.match_subject_field;
        let body_field_name = &self.cfg_sec.match_body_field;
        let case_kind = &self.cfg_sec.case_clause;
        let default_kind = &self.cfg_sec.case_default;
        let case_body_node = &self.cfg_sec.case_body_node;
        let case_body_field = &self.cfg_sec.case_body_field;
        let fallthrough = self.cfg_sec.switch_fallthrough;

        let join = self.new_block_from_node(node);
        let mut all_terminated = true;

        // Subject expression
        if let Some(subject) = node.child_by_field_name(subject_field) {
            self.collect_uses_from_expr(current, subject);
        }

        // Collect case clauses from the match body (or direct children)
        let case_parent = if !body_field_name.is_empty() {
            node.child_by_field_name(body_field_name)
        } else {
            None
        };
        let parent = case_parent.unwrap_or(node);

        let mut cursor = parent.walk();
        let cases: Vec<_> = parent.children(&mut cursor)
            .filter(|c| {
                (!case_kind.is_empty() && c.kind() == case_kind.as_str())
                    || (!default_kind.is_empty() && c.kind() == default_kind.as_str())
            })
            .collect();

        let mut prev_case_end: Option<BlockId> = None;

        for case in &cases {
            let case_block = self.new_block_from_node(*case);
            self.add_edge(current, case_block, EdgeKind::Fallthrough);

            // Switch fallthrough: previous case falls into this one
            if fallthrough {
                if let Some(prev_end) = prev_case_end {
                    self.add_edge(prev_end, case_block, EdgeKind::Fallthrough);
                }
            }

            // Find the case body via field or by scanning children
            let body_node = if !case_body_field.is_empty() {
                case.child_by_field_name(case_body_field)
            } else {
                None
            };

            if let Some(bn) = body_node {
                // Rust match arms: body is a single expression via field
                match self.walk_body(bn, case_block) {
                    Some(end) => {
                        if !fallthrough {
                            self.add_edge(end, join, EdgeKind::Fallthrough);
                        }
                        all_terminated = false;
                        prev_case_end = Some(end);
                    }
                    None => { prev_case_end = None; }
                }
            } else {
                // Scan children for body block (Python case_clause) or
                // walk all statement children (TS switch_case)
                let mut found_body = false;
                let mut cc = case.walk();
                let case_children: Vec<_> = case.children(&mut cc)
                    .filter(|c| c.is_named())
                    .collect();

                if !case_body_node.is_empty() {
                    // Python: find child of type case_body_node
                    for case_child in &case_children {
                        if case_child.kind() == case_body_node.as_str() {
                            found_body = true;
                            match self.walk_body(*case_child, case_block) {
                                Some(end) => {
                                    self.add_edge(end, join, EdgeKind::Fallthrough);
                                    all_terminated = false;
                                    prev_case_end = Some(end);
                                }
                                None => { prev_case_end = None; }
                            }
                        }
                    }
                }

                if !found_body {
                    // TS switch_case: statements are direct children (skip the
                    // case value which is typically the first child)
                    let stmts: Vec<_> = case_children.iter()
                        .filter(|c| {
                            // Skip the case value/pattern nodes
                            let k = c.kind();
                            k != "string" && k != "number" && k != "identifier"
                                && k != "case_pattern" && k != "match_pattern"
                                && k != ":" && k != "case"
                        })
                        .copied()
                        .collect();

                    let mut case_current = case_block;
                    let mut terminated = false;
                    for stmt in stmts {
                        if terminated {
                            let unreachable = self.new_block_from_node(stmt);
                            case_current = unreachable;
                            terminated = false;
                        }
                        match self.walk_statement(stmt, case_current) {
                            Some(next) => case_current = next,
                            None => { terminated = true; }
                        }
                    }

                    if terminated {
                        prev_case_end = None;
                    } else {
                        if !fallthrough {
                            self.add_edge(case_current, join, EdgeKind::Fallthrough);
                        }
                        all_terminated = false;
                        prev_case_end = Some(case_current);
                    }
                }
            }
        }

        // Connect last case to join in fallthrough mode
        if fallthrough {
            if let Some(prev_end) = prev_case_end {
                self.add_edge(prev_end, join, EdgeKind::Fallthrough);
                all_terminated = false;
            }
        }

        if all_terminated { None } else { Some(join) }
    }
}

/// Get the first named child of a node without borrowing issues.
/// Tree-sitter's `children()` requires a mutable cursor borrow that conflicts
/// with the returned `Node` lifetime; `named_child(0)` avoids this.
fn unwrap_first_named_child(node: tree_sitter::Node) -> Option<tree_sitter::Node> {
    node.named_child(0)
}

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------

/// Build a CFG for a single function definition node.
pub fn build_cfg(node: tree_sitter::Node, source: &[u8], cfg_sec: &CfgSection) -> FunctionCfg {
    let body_field = &cfg_sec.body_field;

    let func_name = node
        .child_by_field_name("name")
        .map(|n| n.utf8_text(source).unwrap_or("").to_string())
        .unwrap_or_else(|| "<anonymous>".to_string());

    let func_start_line = node.start_position().row as u32;
    let func_end_line = node.end_position().row as u32;

    let mut builder = CfgBuilder::new(source, cfg_sec);
    let entry = BlockId(0);

    // Find the function body
    if let Some(body) = node.child_by_field_name(body_field) {
        builder.update_block_range(entry, body);
        let body_end = builder.walk_body(body, entry);
        if let Some(end) = body_end {
            builder.add_edge(end, builder.exit_block, EdgeKind::Fallthrough);
        }
    } else {
        builder.add_edge(entry, builder.exit_block, EdgeKind::Fallthrough);
    }

    FunctionCfg {
        func_name,
        func_start_line,
        func_end_line,
        entry,
        exit: builder.exit_block,
        blocks: builder.blocks,
        edges: builder.edges,
    }
}

/// Build CFGs for all top-level and nested functions in a source file.
pub fn build_cfgs_for_source(source: &str, ext: &str) -> Vec<FunctionCfg> {
    let tree = match crate::pattern::parse_by_extension(source, ext) {
        Some(t) => t,
        None => return Vec::new(),
    };

    build_cfgs_from_tree(source, &tree, config_for_ext(ext))
}

/// Build all function CFGs from a caller-owned parse tree and configuration.
pub fn build_cfgs_from_tree(
    source: &str,
    tree: &tree_sitter::Tree,
    config: &LanguageConfig,
) -> Vec<FunctionCfg> {
    let cfg_sec = &config.cfg;

    // If cfg section has no function_nodes configured, CFG is not supported
    if cfg_sec.function_nodes.is_empty() {
        return Vec::new();
    }

    let mut scopes = Vec::new();
    flow_scopes(tree.root_node(), cfg_sec, &mut scopes);
    scopes.into_iter().map(|node| build_cfg(node, source.as_bytes(), cfg_sec)).collect()
}

// ---------------------------------------------------------------------------
// Exact occurrence/value graph
// ---------------------------------------------------------------------------

#[derive(Debug)]
struct CallRecord {
    result: u32,
    callee: String,
    args: Vec<(u32, Option<String>)>,
    /// The read of the object the method is called on (`b.value` in `b.value()`).
    receiver: Option<u32>,
    /// The object each argument names once the call has returned, by argument.
    outs: Vec<Option<(u32, Option<String>)>>,
    receiver_out: Option<u32>,
    dispatch: Dispatch,
    /// The class the calling function belongs to.
    class: Option<String>,
}

/// What a call is made on, which decides where its method is looked up.
#[derive(Debug, Clone, Copy, PartialEq)]
enum Dispatch {
    /// A plain function, or a method of some other object.
    Plain,
    /// `self.save()`: a method of the caller's own class or of its bases.
    OnReceiver,
    /// `super().save()`: a method of the caller's bases.
    OnParent,
}

/// The class a function is defined in, with the names of that class's bases.
fn enclosing_class(node: tree_sitter::Node, lang: &LanguageConfig, source: &[u8]) -> Option<(String, Vec<String>)> {
    let symbols = &lang.symbols;
    let text = |node: tree_sitter::Node| node.utf8_text(source).unwrap_or("").to_string();
    let mut current = node.parent();
    while let Some(parent) = current {
        // A nested function inside a method is not itself a method of the class.
        if lang.cfg.function_nodes.iter().any(|kind| kind == parent.kind()) {
            return None;
        }
        if parent.kind() == symbols.class_node() {
            let name = text(parent.child_by_field_name(symbols.name_field())?);
            let mut bases = Vec::new();
            let heritage = parent.child_by_field_name(symbols.superclasses_field()).or_else(|| {
                let mut cursor = parent.walk();
                let found = parent.children(&mut cursor)
                    .find(|child| child.kind() == symbols.superclasses_field());
                found
            });
            if let Some(heritage) = heritage {
                let pm = &lang.pattern_matching;
                let keyword = &pm.keyword_argument;
                let mut pending = vec![heritage];
                while let Some(node) = pending.pop() {
                    if !keyword.is_empty() && node.kind() == keyword { continue; }
                    if matches!(node.kind(), "implements_clause" | "type_arguments" | "type_parameters") {
                        continue;
                    }
                    // `Base[T]` in Python: keep `Base`, not its type arguments.
                    if !pm.subscript.is_empty() && node.kind() == pm.subscript {
                        if let Some(base) = node.child_by_field_name(&pm.value_field)
                            .or_else(|| node.child_by_field_name(&pm.object_field))
                        {
                            pending.push(base);
                        }
                        continue;
                    }
                    if node.child_count() == 0 {
                        if node.is_named() && node.kind().contains("identifier") { bases.push(text(node)); }
                        continue;
                    }
                    // `module.Base` names `Base`.
                    if !pm.attribute.is_empty() && node.kind() == pm.attribute {
                        if let Some(attr) = node.child_by_field_name(&pm.attr_field) { bases.push(text(attr)); }
                        continue;
                    }
                    let mut cursor = node.walk();
                    let mut children: Vec<_> = node.children(&mut cursor).collect();
                    children.reverse();
                    pending.extend(children);
                }
            }
            return Some((name, bases));
        }
        if Some(parent.kind()) == symbols.member_container_node() {
            return Some((text(symbols.member_container_owner(parent)?), Vec::new()));
        }
        current = parent.parent();
    }
    None
}

/// The end of every object a path is read from, and of the path itself:
/// `b`, `b.inner` and `b.inner["k"]` for `b.inner["k"]`.
fn path_prefixes(path: &str) -> Vec<usize> {
    let mut ends = Vec::new();
    let (mut depth, mut quote) = (0usize, None);
    for (index, byte) in path.bytes().enumerate() {
        if let Some(open) = quote {
            if byte == open { quote = None; }
            continue;
        }
        match byte {
            b'"' | b'\'' if depth > 0 => quote = Some(byte),
            b'[' => { if depth == 0 { ends.push(index); } depth += 1; }
            b']' => depth = depth.saturating_sub(1),
            b'.' if depth == 0 => ends.push(index),
            _ => {}
        }
    }
    ends.push(path.len());
    ends
}

/// Whether `path` is read from the object at `object`: `b.raw` from `b`.
fn is_below(path: &str, object: &str) -> bool {
    path.len() > object.len() && path.starts_with(object)
        && matches!(path.as_bytes()[object.len()], b'.' | b'[')
}

fn flow_scopes<'a>(node: tree_sitter::Node<'a>, cfg: &CfgSection, out: &mut Vec<tree_sitter::Node<'a>>) {
    if cfg.function_nodes.iter().any(|kind| kind == node.kind()) {
        out.push(node);
    }
    let mut cursor = node.walk();
    for child in node.children(&mut cursor) {
        flow_scopes(child, cfg, out);
    }
}

fn module_cfg(root: tree_sitter::Node, source: &[u8], cfg: &CfgSection) -> FunctionCfg {
    let mut builder = CfgBuilder::new(source, cfg);
    let entry = BlockId(0);
    builder.update_block_range(entry, root);
    if let Some(end) = builder.walk_body(root, entry) {
        builder.add_edge(end, builder.exit_block, EdgeKind::Fallthrough);
    }
    FunctionCfg {
        func_name: "<module>".into(),
        func_start_line: 0,
        func_end_line: root.end_position().row as u32,
        entry,
        exit: builder.exit_block,
        blocks: builder.blocks,
        edges: builder.edges,
    }
}

/// Containment queries over immutable CFG spans, preserving original tie order.
struct BlockSpans {
    spans: Vec<(usize, usize, (usize, usize), u32)>,
    max_end: Vec<usize>,
}

impl BlockSpans {
    fn new(mut spans: Vec<(usize, usize, (usize, usize), u32)>) -> Self {
        spans.sort_unstable_by_key(|row| row.0);
        let mut index = Self { max_end: vec![0; spans.len() * 4], spans };
        if !index.spans.is_empty() { index.build(0, 0, index.spans.len()); }
        index
    }

    fn build(&mut self, node: usize, left: usize, right: usize) -> usize {
        let end = if right - left == 1 { self.spans[left].1 } else {
            let middle = (left + right) / 2;
            self.build(node * 2 + 1, left, middle).max(self.build(node * 2 + 2, middle, right))
        };
        self.max_end[node] = end;
        end
    }

    fn containing(&self, start: usize, end: usize) -> Option<u32> {
        fn visit(index: &BlockSpans, node: usize, left: usize, right: usize,
                 start: usize, end: usize, best: &mut Option<((usize, usize), u32)>) {
            if index.max_end[node] < end || index.spans[left].0 > start { return; }
            if right - left == 1 {
                let (_, _, rank, block) = index.spans[left];
                if best.is_none_or(|(previous, _)| rank < previous) { *best = Some((rank, block)); }
            } else {
                let middle = (left + right) / 2;
                visit(index, node * 2 + 1, left, middle, start, end, best);
                visit(index, node * 2 + 2, middle, right, start, end, best);
            }
        }
        let mut best = None;
        if !self.spans.is_empty() { visit(self, 0, 0, self.spans.len(), start, end, &mut best); }
        best.map(|(_, block)| block)
    }
}

struct FlowExtractor<'a> {
    source: &'a [u8],
    lang: &'a LanguageConfig,
    cfg: &'a FunctionCfg,
    statement_spans: BlockSpans,
    condition_spans: BlockSpans,
    block_spans: BlockSpans,
    func_id: String,
    func_name: String,
    func_start: usize,
    next_id: &'a mut u32,
    ordinal: u32,
    events: Vec<FlowEvent>,
    edges: Vec<FlowEdge>,
    calls: Vec<CallRecord>,
    /// The name of this function's receiver, once its parameter is seen.
    receiver_name: Option<String>,
}

impl<'a> FlowExtractor<'a> {
    fn text(&self, node: tree_sitter::Node) -> &'a str {
        node.utf8_text(self.source).unwrap_or("")
    }

    fn children(node: tree_sitter::Node) -> Vec<tree_sitter::Node> {
        let mut cursor = node.walk();
        node.children(&mut cursor).filter(|child| child.is_named()).collect()
    }

    fn is_function(&self, node: tree_sitter::Node) -> bool {
        self.lang.cfg.function_nodes.iter().any(|kind| kind == node.kind())
    }

    /// `self`, `cls` or `this`: the value a method is called on.
    fn is_receiver(&self, node: tree_sitter::Node) -> bool {
        let names = &self.lang.cfg.receiver_names;
        !names.is_empty() && node.child_count() == 0
            && names.iter().any(|name| name == self.text(node))
    }

    /// `super` or `super()`: the receiver, seen as its parent class.
    fn is_parent_receiver(&self, node: tree_sitter::Node) -> bool {
        let name = &self.lang.cfg.parent_receiver;
        if name.is_empty() { return false; }
        if node.child_count() == 0 { return self.text(node) == name; }
        let pm = &self.lang.pattern_matching;
        !pm.call.is_empty() && node.kind() == pm.call
            && node.child_by_field_name(&pm.func_field).or_else(|| node.named_child(0))
                .is_some_and(|callee| callee.child_count() == 0 && self.text(callee) == name)
    }

    fn path(&self, node: tree_sitter::Node) -> Option<String> {
        let pm = &self.lang.pattern_matching;
        if self.is_receiver(node) { return Some(self.text(node).into()); }
        if node.kind() == pm.identifier || pm.extra_identifiers.iter().any(|k| k == node.kind()) {
            let name = self.text(node);
            return (!self.lang.cfg.skip_identifiers.iter().any(|s| s == name)).then(|| name.into());
        }
        if !pm.attribute.is_empty() && node.kind() == pm.attribute {
            let object = node.child_by_field_name(&pm.object_field)?;
            let attr = node.child_by_field_name(&pm.attr_field)?;
            return Some(format!("{}.{}", self.path(object)?, self.text(attr)));
        }
        if !pm.subscript.is_empty() && node.kind() == pm.subscript {
            let object = node.child_by_field_name(&pm.value_field)
                .or_else(|| node.child_by_field_name(&pm.object_field))?;
            let index = node.child_by_field_name("subscript")
                .or_else(|| node.child_by_field_name("index"))?;
            return Some(format!("{}[{}]", self.path(object)?, self.text(index)));
        }
        None
    }

    fn block(&self, node: tree_sitter::Node) -> u32 {
        let (start, end) = (node.start_byte(), node.end_byte());
        self.statement_spans.containing(start, end)
            .or_else(|| self.condition_spans.containing(start, end))
            .or_else(|| self.block_spans.containing(start, end))
            .unwrap_or(self.cfg.entry.0)
    }

    fn emit(&mut self, node: tree_sitter::Node, role: &str, path: Option<String>, call_id: Option<u32>, arg_index: Option<u32>) -> u32 {
        let id = *self.next_id;
        *self.next_id += 1;
        let start = node.start_position();
        let end = node.end_position();
        let var = path.as_deref().map(|p| p.split(['.', '[']).next().unwrap_or(p).to_string());
        self.events.push(FlowEvent {
            id,
            func_id: self.func_id.clone(),
            func_name: self.func_name.clone(),
            func_start: self.func_start,
            role: role.into(),
            var,
            access_path: path,
            block: self.block(node),
            start_byte: node.start_byte(),
            end_byte: node.end_byte(),
            start_line: start.row as u32,
            start_col: start.column as u32,
            end_line: end.row as u32,
            end_col: end.column as u32,
            ordinal: self.ordinal,
            call_id,
            arg_index,
            arg_name: None,
            text: self.text(node).into(),
        });
        self.ordinal += 1;
        id
    }

    fn edge(&mut self, from: u32, to: u32, kind: &str) {
        if from != to { self.edges.push(FlowEdge { from, to, kind: kind.into() }); }
    }

    fn parameter_name<'b>(&self, node: tree_sitter::Node<'b>) -> Option<tree_sitter::Node<'b>> {
        if node.kind() == self.lang.cfg.identifier_node || self.is_receiver(node) { return Some(node); }
        let field = &self.lang.bindings.parameters.name_field;
        if !field.is_empty() {
            if let Some(found) = node.child_by_field_name(field).and_then(|n| self.parameter_name(n)) {
                return Some(found);
            }
        }
        Self::children(node).into_iter().find_map(|child| self.parameter_name(child))
    }

    /// Whether `function` references the implicit receiver (`this`) or parent
    /// receiver (`super`) in its own scope, ignoring comments, strings, and
    /// nested function definitions.
    fn uses_implicit_receiver(&self, function: tree_sitter::Node) -> bool {
        let pm = &self.lang.pattern_matching;
        let mut pending = Self::children(function);
        while let Some(child) = pending.pop() {
            if self.is_function(child) { continue; }
            if child.kind() == "comment"
                || (!pm.string.is_empty() && child.kind() == pm.string)
                || self.lang.cfg.string_nodes.iter().any(|kind| kind == child.kind())
            {
                continue;
            }
            if self.is_receiver(child) || self.is_parent_receiver(child) { return true; }
            let mut cursor = child.walk();
            pending.extend(child.children(&mut cursor).filter(|n| n.is_named()));
        }
        false
    }

    fn parameters(&mut self, function: tree_sitter::Node) {
        let field = self.lang.symbols.parameters_field();
        let params = function.child_by_field_name(field).or_else(|| {
            Self::children(function).into_iter().find(|child| {
                child.kind() == field || matches!(child.kind(), "parameters" | "formal_parameters")
            })
        });
        let mut index = 0;
        let mut receiver = false;
        for param in params.map(Self::children).unwrap_or_default() {
            if let Some(name) = self.parameter_name(param) {
                if let Some(path) = self.path(name) {
                    // The receiver is bound by the call, not by position.
                    let is_receiver = !receiver && self.is_receiver(name);
                    self.emit(name, "param_in", Some(path), None, (!is_receiver).then_some(index));
                    self.events.last_mut().unwrap().arg_name = Some(self.text(name).to_string());
                    if is_receiver {
                        receiver = true;
                        self.receiver_name = Some(self.text(name).to_string());
                    } else { index += 1; }
                }
            }
        }
        let implicit = self.lang.cfg.implicit_receiver.clone();
        if !receiver && !implicit.is_empty() && self.uses_implicit_receiver(function) {
            self.emit_control(self.cfg.entry, "param_in");
            let event = self.events.last_mut().unwrap();
            event.var = Some(implicit.clone());
            event.arg_name = Some(implicit.clone());
            event.access_path = Some(implicit.clone());
            self.receiver_name = Some(implicit);
        }
    }

    fn targets(&mut self, node: tree_sitter::Node, inputs: &[u32], mutation: bool) -> Vec<u32> {
        if let Some(path) = self.path(node) {
            let role = if node.kind() == self.lang.cfg.identifier_node && !mutation { "def" } else { "mutation" };
            let id = self.emit(node, role, Some(path), None, None);
            for &input in inputs { self.edge(input, id, "transfer"); }
            return vec![id];
        }
        Self::children(node).into_iter().flat_map(|child| self.targets(child, inputs, mutation)).collect()
    }

    fn assignment(&mut self, node: tree_sitter::Node) -> Vec<u32> {
        let Some(rule) = self.lang.cfg.def_use_rules.iter().find(|r| r.node == node.kind()) else {
            return self.generic(node);
        };
        let augmented = node.kind() == self.lang.pattern_matching.augmented_assignment
            || node.kind().contains("augmented") || node.kind().contains("compound_assignment");
        let target = node.child_by_field_name(&rule.target);
        let mut inputs = if augmented { target.map(|n| self.expr(n)).unwrap_or_default() } else { Vec::new() };
        if let Some(value) = node.child_by_field_name(&rule.value) { inputs.extend(self.expr(value)); }
        target.map(|n| self.targets(n, &inputs, augmented)).unwrap_or(inputs)
    }

    fn call(&mut self, node: tree_sitter::Node) -> Vec<u32> {
        let pm = &self.lang.pattern_matching;
        let callee_node = node.child_by_field_name(&pm.func_field).or_else(|| node.named_child(0));
        let mut callee_values = Vec::new();
        let mut callee = callee_node.and_then(|n| { callee_values.extend(self.expr(n)); self.path(n) })
            .unwrap_or_else(|| "<dynamic>".into());
        let member = callee_node.filter(|n| !pm.attribute.is_empty() && n.kind() == pm.attribute);
        let member_object = member.and_then(|member| member.child_by_field_name(&pm.object_field));
        let mut dispatch = match member_object {
            Some(object) if self.is_receiver(object) => Dispatch::OnReceiver,
            _ => Dispatch::Plain,
        };
        if let (Some(member), Some(object), Some(receiver)) = (member, member_object, self.receiver_name.clone()) {
            if self.is_parent_receiver(object) {
                // `super().save()` is `self.save()` looked up in the bases:
                // read the receiver here, as a call on it would.
                if let Some(method) = member.child_by_field_name(&pm.attr_field) {
                    callee = format!("{}.{}", receiver, self.text(method));
                    callee_values.push(self.emit(member, "use", Some(callee.clone()), None, None));
                    dispatch = Dispatch::OnParent;
                }
            }
        }
        let mut args = node.child_by_field_name(&pm.args_field).map(Self::children).unwrap_or_default();
        args.sort_by_key(|arg| arg.start_byte());
        let values: Vec<Vec<u32>> = args.iter().map(|arg| self.expr(*arg)).collect();
        let mut arg_events = Vec::new();
        for (index, (arg, inputs)) in args.iter().zip(values).enumerate() {
            let path = self.path(*arg);
            let id = self.emit(*arg, "call_arg", path, None, Some(index as u32));
            let arg_name = (!pm.keyword_argument.is_empty() && arg.kind() == pm.keyword_argument)
                .then(|| arg.child_by_field_name("name").map(|name| self.text(name).to_string()))
                .flatten();
            self.events.last_mut().unwrap().arg_name = arg_name.clone();
            for input in inputs { self.edge(input, id, "transfer"); }
            arg_events.push((id, arg_name));
        }
        let call = self.emit(node, "call", Some(callee.clone()), None, None);
        let call_event = self.events.last_mut().unwrap();
        call_event.call_id = Some(call);
        // Calls expose the full structural callee path for project-level
        // linking; ordinary value events keep ``var`` as the root binding.
        call_event.var = Some(callee.clone());
        let first_id = self.events[0].id;
        for (id, _) in &arg_events { self.events[(*id - first_id) as usize].call_id = Some(call); }
        // Callee/argument evaluation is sequenced by control edges. It is not
        // an unconditional value transfer through a known function: resolved
        // calls flow through param_in/return_out instead.
        let result = self.emit(node, "call_result", None, Some(call), None);
        for &(arg, _) in &arg_events { self.edge(arg, result, "call_input"); }
        // The value a method is called on is an input like any argument:
        // `data.strip()` is made of `data`.  A plain callee is not.
        let pm = &self.lang.pattern_matching;
        let mut receiver = None;
        let mut receiver_object = None;
        if let Some(member) = callee_node
            .filter(|n| !pm.attribute.is_empty() && n.kind() == pm.attribute)
        {
            // The callee's values are the read of a whole path (`data.strip`)
            // or what its object evaluates to (`make()` in `make().strip`).
            // The member name after a computed object is not a value.
            let object = member.child_by_field_name(&pm.object_field);
            let receivers: Vec<u32> = callee_values.iter().copied().filter(|value| {
                let event = &self.events[(*value - first_id) as usize];
                let whole = event.start_byte == member.start_byte()
                    && event.end_byte == member.end_byte();
                if whole && event.role == "use" { receiver = Some(*value); }
                whole || object.is_some_and(|object| {
                    event.start_byte >= object.start_byte() && event.end_byte <= object.end_byte()
                })
            }).collect();
            for receiver in receivers { self.edge(receiver, result, "call_input"); }
            receiver_object = object.filter(|_| receiver.is_some());
        }
        // The read of a named receiver belongs to this call, as an argument
        // does: a resolved call binds it to the callee's own receiver.
        if let Some(receiver) = receiver {
            self.events[(receiver - first_id) as usize].call_id = Some(call);
        }
        // A callee may store into an object it is given.  What each named
        // argument refers to after the call is an occurrence of its own, so
        // that those stores have somewhere to arrive.
        let receiver_out = receiver_object.and_then(|object| {
            let path = if dispatch == Dispatch::OnParent { self.receiver_name.clone()? } else { self.path(object)? };
            Some(self.emit(object, "arg_out", Some(path), Some(call), None))
        });
        let outs: Vec<Option<(u32, Option<String>)>> = args.iter().enumerate().map(|(index, arg)| {
            let is_kw = !pm.keyword_argument.is_empty() && arg.kind() == pm.keyword_argument;
            let value = arg.child_by_field_name(&pm.value_field)
                .filter(|_| is_kw)
                .unwrap_or(*arg);
            let path = self.path(value)?;
            let id = self.emit(value, "arg_out", Some(path), Some(call), Some(index as u32));
            let arg_name = is_kw
                .then(|| arg.child_by_field_name("name").map(|name| self.text(name).to_string()))
                .flatten();
            self.events.last_mut().unwrap().arg_name = arg_name.clone();
            Some((id, arg_name))
        }).collect();
        self.calls.push(CallRecord {
            result, callee, args: arg_events, receiver, outs, receiver_out, dispatch, class: None,
        });
        vec![result]
    }

    fn generic(&mut self, node: tree_sitter::Node) -> Vec<u32> {
        let pm = &self.lang.pattern_matching;
        if !pm.keyword_argument.is_empty() && node.kind() == pm.keyword_argument {
            return node.child_by_field_name(&pm.value_field).map(|n| self.expr(n)).unwrap_or_default();
        }
        Self::children(node).into_iter().flat_map(|child| self.expr(child)).collect()
    }

    fn expr(&mut self, node: tree_sitter::Node) -> Vec<u32> {
        if self.is_function(node) { return Vec::new(); }
        if !self.lang.pattern_matching.call.is_empty() && node.kind() == self.lang.pattern_matching.call {
            return self.call(node);
        }
        if self.lang.cfg.def_use_rules.iter().any(|r| r.node == node.kind()) {
            return self.assignment(node);
        }
        if let Some(path) = self.path(node) {
            return vec![self.emit(node, "use", Some(path), None, None)];
        }
        let pm = &self.lang.pattern_matching;
        // Composite results are not definite aliases of their tainted inputs.
        // Selection expressions may return an untainted alternative; retaining
        // a distinct identity is conservative until their branches are modeled.
        if [&pm.binary_operator, &pm.unary_operator, &pm.boolean_operator,
            &pm.not_operator, &pm.comparison_operator, &pm.conditional_expression,
            &pm.list, &pm.tuple, &pm.set, &pm.dict, &pm.dict_comprehension,
            &pm.string].iter().any(|kind| kind.as_str() == node.kind())
            || self.lang.cfg.string_nodes.iter().any(|kind| kind == node.kind())
            || self.lang.symbols.receiver_constructor_node() == Some(node.kind())
            || self.lang.scoping.scope_creators.iter().any(|creator| {
                creator.kind == crate::scope::ScopeKind::Comprehension && creator.node_type == node.kind()
            }) {
            let inputs = self.generic(node);
            let result = self.emit(node, "evaluate", None, None, None);
            for input in inputs { self.edge(input, result, "transfer"); }
            return vec![result];
        }
        self.generic(node)
    }

    fn walk(&mut self, node: tree_sitter::Node) {
        if self.is_function(node) { return; }
        let catch_binding = self.lang.bindings.exception.iter()
            .find(|rule| rule.node == node.kind())
            .and_then(|rule| node.child_by_field_name(&rule.target));
        if catch_binding.is_some() || self.lang.cfg.except_clauses.iter().any(|kind| kind == node.kind()) {
            let named_type = node.child_by_field_name(&self.lang.cfg.exception_type_field)
                .filter(|value| self.lang.cfg.nonthrowing_exception_types
                        .iter().any(|name| name == self.text(*value)));
            // Known built-in catch types describe dispatch. Custom and dynamic
            // type expressions remain evaluated; catch parameters are definitions.
            for child in Self::children(node) {
                if Some(child) == catch_binding { self.targets(child, &[], false); }
                else if Some(child) != named_type { self.walk(child); }
            }
            return;
        }
        if self.lang.cfg.throw_nodes.iter().any(|kind| kind == node.kind()) {
            for child in Self::children(node) { self.expr(child); }
            self.emit(node, "throw", None, None, None);
            return;
        }
        if self.lang.cfg.return_nodes.iter().any(|kind| kind == node.kind()) {
            let value = node.child_by_field_name(&self.lang.pattern_matching.value_field).or_else(|| node.named_child(0));
            let inputs = value.map(|n| self.expr(n)).unwrap_or_default();
            let out_node = value.unwrap_or(node);
            let path = self.path(out_node);
            let output = self.emit(out_node, "return_out", path, None, None);
            for input in inputs { self.edge(input, output, "transfer"); }
            return;
        }
        if self.lang.cfg.for_nodes.iter().any(|kind| kind == node.kind()) {
            let iter = node.child_by_field_name(&self.lang.cfg.for_iterable_field);
            let target = node.child_by_field_name(&self.lang.cfg.for_variable_field);
            let inputs = iter.map(|n| self.expr(n)).unwrap_or_default();
            if let Some(target) = target { self.targets(target, &inputs, false); }
            for child in Self::children(node) {
                if Some(child) != iter && Some(child) != target { self.walk(child); }
            }
            return;
        }
        if self.lang.cfg.def_use_rules.iter().any(|r| r.node == node.kind())
            || node.kind() == self.lang.pattern_matching.call || self.path(node).is_some() {
            self.expr(node); return;
        }
        for child in Self::children(node) { self.walk(child); }
    }

    fn control_edges(&mut self) {
        type Target = (u32, Vec<FinallyTransition>);
        let mut successors: Vec<Vec<Target>> = vec![Vec::new(); self.cfg.blocks.len()];
        for edge in &self.cfg.edges {
            if edge.kind != EdgeKind::Exception {
                successors[edge.from.0 as usize].push((edge.to.0, edge.finally_transitions.clone()));
            }
        }
        let regions: Vec<_> = self.cfg.edges.iter()
            .filter_map(|edge| edge.protected_range.map(|range| (range, edge)))
            .collect();
        let handlers = |start: usize, end: usize, enclosing: bool| {
            let contains = |left: usize, right: usize| left <= start && end <= right
                && (!enclosing || right - left > end - start);
            let nearest = regions.iter().filter(|((left, right), edge)|
                contains(*left, *right) && edge.shadows_outer)
                .map(|((left, right), _)| right - left).min().unwrap_or(usize::MAX);
            regions.iter().filter(|((left, right), _)|
                contains(*left, *right) && right - left <= nearest)
                .map(|(_, edge)| (edge.to.0, edge.finally_transitions.clone())).collect::<Vec<_>>()
        };
        for ((start, end), edge) in &regions {
            if let Some(resume) = edge.resume_from {
                let entered = edge.finally_transitions.last().unwrap();
                for (target, mut actions) in handlers(*start, *end, true) {
                    actions.insert(0, FinallyTransition { entering: false, ..*entered });
                    successors[resume.0 as usize].push((target, actions));
                }
            }
        }
        // Retain empty CFG blocks as neutral occurrences. Collapsing them
        // enumerates optional finalizer subsets (or creates dense bypass
        // edges); the evaluator follows the original sparse graph lazily.
        let occupied: HashSet<_> = self.events.iter().map(|event| event.block).collect();
        for block in &self.cfg.blocks {
            if !occupied.contains(&block.id.0) { self.emit_control(block.id, "control"); }
        }
        let mut by_block: HashMap<u32, Vec<(u32, u32)>> = HashMap::new();
        for event in &self.events { by_block.entry(event.block).or_default().push((event.ordinal, event.id)); }
        let mut additions = Vec::new();
        for values in by_block.values_mut() {
            values.sort_unstable();
            additions.extend(values.windows(2).map(|p| FlowEdge { from: p[0].1, to: p[1].1, kind: "control".into() }));
        }
        // The public CFG shares an exit block for return and throw, but a
        // throwing occurrence can only take an exceptional continuation.
        let throws: HashSet<_> = self.events.iter().filter(|event| event.role == "throw")
            .map(|event| event.id).collect();
        let mut exits: Vec<(u32, Vec<Target>)> = by_block.iter().filter_map(|(&block, values)| {
            values.last().filter(|(_, last)| !throws.contains(last))
                .map(|&(_, last)| (last, successors[block as usize].clone()))
        }).collect();
        for event in &self.events {
            if matches!(event.role.as_str(), "call" | "throw" | "use" | "evaluate") {
                let targets = handlers(event.start_byte, event.end_byte, false);
                if !targets.is_empty() { exits.push((event.id, targets)); }
            }
        }
        for (last, targets) in exits {
            for (next, actions) in targets {
                let first = by_block[&next][0].1;
                let mut kind = String::from("control");
                for action in actions {
                    let operation = if action.entering { "enter" } else { "resume" };
                    kind.push_str(&format!(";{},{},{}", operation, action.scope, action.reason));
                }
                additions.push(FlowEdge { from: last, to: first, kind });
            }
        }
        self.edges.extend(additions);
    }

    fn binding(event: &FlowEvent) -> Option<&str> { event.access_path.as_deref().or(event.var.as_deref()) }
    fn is_def(event: &FlowEvent) -> bool { matches!(event.role.as_str(), "def" | "param_in" | "mutation") }
    /// What an object refers to after a call it was passed to: a definition
    /// that joins the ones already reaching instead of replacing them.
    fn is_weak_def(event: &FlowEvent) -> bool { event.role == "arg_out" }
    /// The object an occurrence denotes: a receiver read `b.value` denotes `b`.
    fn object_path(event: &FlowEvent) -> Option<&str> {
        let path = Self::binding(event)?;
        if event.role == "use" && event.call_id.is_some() {
            return path_prefixes(path).into_iter().rev().nth(1).map(|end| &path[..end]);
        }
        Some(path)
    }

    fn define_indexed(
        state: &mut std::rc::Rc<Vec<Vec<u32>>>,
        event: &FlowEvent,
        bind_id: Option<usize>,
        weak: &HashSet<u32>,
        clears_on_def: &[Vec<usize>],
    ) {
        let Some(pid) = bind_id else { return };
        if Self::is_def(event) {
            let needs_clear = clears_on_def[pid].iter().any(|&below| !state[below].is_empty());
            let already_set = state[pid].len() == 1 && state[pid][0] == event.id;
            if !needs_clear && already_set {
                return;
            }
            let state = std::rc::Rc::make_mut(state);
            for &below in &clears_on_def[pid] {
                state[below].clear();
            }
            let slot = &mut state[pid];
            slot.clear();
            slot.push(event.id);
        } else if Self::is_weak_def(event) {
            let state = std::rc::Rc::make_mut(state);
            let slot = &mut state[pid];
            slot.retain(|def| !weak.contains(def));
            match slot.binary_search(&event.id) {
                Ok(_) => {}
                Err(pos) => slot.insert(pos, event.id),
            }
        }
    }

    fn reaching_edges(&mut self) {
        use std::rc::Rc;
        let indices: HashMap<_, _> = self.events.iter().enumerate().map(|(i, event)| (event.id, i)).collect();
        let mut successors = vec![Vec::new(); self.events.len()];
        for edge in self.edges.iter().filter(|edge| edge.kind == "control" || edge.kind.starts_with("control;")) {
            successors[indices[&edge.from]].push(indices[&edge.to]);
        }
        for targets in &mut successors { targets.sort_unstable(); targets.dedup(); }
        // Reaching definitions only observe reads and binding writes. Bypass
        // single-successor evaluations/empty joins in this projection, while
        // retaining every original occurrence in the public control graph.
        let weak: HashSet<u32> = self.events.iter().filter(|event| Self::is_weak_def(event))
            .map(|event| event.id).collect();
        // Intern every bound path to a dense integer ID so dataflow state is a
        // flat Vec<Vec<u32>> rather than HashMap<String, HashSet<u32>>.
        let mut path_to_id: HashMap<&str, usize> = HashMap::new();
        let mut id_to_path: Vec<&str> = Vec::new();
        let mut bound_by_root: HashMap<&str, Vec<usize>> = HashMap::new();
        for event in self.events.iter().filter(|event| Self::is_def(event) || Self::is_weak_def(event)) {
            if let Some(name) = Self::binding(event) {
                let pid = *path_to_id.entry(name).or_insert_with(|| {
                    let id = id_to_path.len();
                    id_to_path.push(name);
                    id
                });
                if let Some(root) = event.var.as_deref() {
                    if name.len() > root.len() {
                        bound_by_root.entry(root).or_default().push(pid);
                    }
                }
            }
        }
        for ids in bound_by_root.values_mut() { ids.sort_unstable(); ids.dedup(); }
        let num_paths = id_to_path.len();
        // Precompute which bound paths lie strictly below each bound path.
        let mut clears_on_def: Vec<Vec<usize>> = vec![Vec::new(); num_paths];
        for (pid, &path) in id_to_path.iter().enumerate() {
            let root = path.split(['.', '[']).next().unwrap_or(path);
            if let Some(candidates) = bound_by_root.get(root) {
                for &other_pid in candidates {
                    if other_pid != pid && is_below(id_to_path[other_pid], path) {
                        clears_on_def[pid].push(other_pid);
                    }
                }
            }
        }
        let event_bind_id: Vec<Option<usize>> = self.events.iter().map(|event| {
            if Self::is_def(event) || Self::is_weak_def(event) {
                Self::binding(event).and_then(|name| path_to_id.get(name).copied())
            } else {
                None
            }
        }).collect();

        let transparent: Vec<_> = self.events.iter().enumerate().map(|(i, event)|
            successors[i].len() == 1 && !Self::is_def(event) && !Self::is_weak_def(event)
                && !matches!(event.role.as_str(), "use" | "param_out")).collect();
        let mut redirect = vec![None; self.events.len()];
        for start in 0..self.events.len() {
            if redirect[start].is_some() { continue; }
            let mut chain = Vec::new();
            let mut current = start;
            while redirect[current].is_none() && transparent[current] {
                redirect[current] = Some(start);
                chain.push(current);
                current = successors[current][0];
            }
            let target = redirect[current].unwrap_or(current);
            redirect[current] = Some(target);
            for node in chain { redirect[node] = Some(target); }
        }
        let mut predecessors = vec![Vec::new(); self.events.len()];
        for (from, targets) in successors.iter_mut().enumerate() {
            if redirect[from] != Some(from) { targets.clear(); continue; }
            for target in targets.iter_mut() { *target = redirect[*target].unwrap(); }
            targets.sort_unstable(); targets.dedup();
            for &target in targets.iter() { predecessors[target].push(from); }
        }
        // Collapse straight-line event chains before dataflow. Exceptional
        // exits split chains at the evaluation, while large ordinary blocks
        // still need one state transfer, not one traversal per definition.
        let mut owner = vec![usize::MAX; self.events.len()];
        let mut segments = Vec::new();
        for start in 0..self.events.len() {
            if owner[start] != usize::MAX || redirect[start] != Some(start) { continue; }
            let mut segment = Vec::new();
            let mut current = start;
            while owner[current] == usize::MAX {
                owner[current] = segments.len();
                segment.push(current);
                if successors[current].len() != 1 { break; }
                let next = successors[current][0];
                if predecessors[next].len() != 1 { break; }
                current = next;
            }
            segments.push(segment);
        }
        let mut incoming_segments = vec![Vec::new(); segments.len()];
        for (from, targets) in successors.iter().enumerate() {
            for &to in targets {
                if owner[from] != owner[to] || to == segments[owner[to]][0] {
                    incoming_segments[owner[to]].push(owner[from]);
                }
            }
        }
        for preds in &mut incoming_segments { preds.sort_unstable(); preds.dedup(); }
        let empty_state = Rc::new(vec![Vec::<u32>::new(); num_paths]);
        // Most evaluation exits do not change bindings; share their state
        // instead of copying a large environment at every possible throw.
        let mut incoming = vec![Rc::clone(&empty_state); segments.len()];
        let mut outgoing = incoming.clone();
        let mut segment_successors = vec![Vec::new(); segments.len()];
        for (target, sources) in incoming_segments.iter().enumerate() {
            for &source in sources { segment_successors[source].push(target); }
        }
        // Process forward paths before their joins. Synthetic empty blocks
        // are appended after extraction, so event order is not CFG order.
        let mut order = Vec::new();
        let mut visited = vec![false; segments.len()];
        for root in 0..segments.len() {
            if visited[root] { continue; }
            let mut stack = vec![(root, false)];
            let mut finished = Vec::new();
            while let Some((node, returning)) = stack.pop() {
                if returning { finished.push(node); continue; }
                if visited[node] { continue; }
                visited[node] = true;
                stack.push((node, true));
                for &target in &segment_successors[node] { stack.push((target, false)); }
            }
            order.extend(finished.into_iter().rev());
        }
        let mut changed = true;
        while changed {
            changed = false;
            for &index in &order {
                let segment = &segments[index];
                let mut state = if incoming_segments[index].len() == 1 {
                    Rc::clone(&outgoing[incoming_segments[index][0]])
                } else { Rc::clone(&incoming[index]) };
                for &pred in &incoming_segments[index] {
                    let pred_state = &outgoing[pred];
                    if !Rc::ptr_eq(&state, pred_state) {
                        for pid in 0..num_paths {
                            let defs = &pred_state[pid];
                            if defs.is_empty() { continue; }
                            let cur = &state[pid];
                            if cur == defs || defs.iter().all(|d| cur.binary_search(d).is_ok()) {
                                continue;
                            }
                            let slot = &mut Rc::make_mut(&mut state)[pid];
                            for &d in defs {
                                if let Err(pos) = slot.binary_search(&d) {
                                    slot.insert(pos, d);
                                }
                            }
                        }
                    }
                }
                incoming[index] = Rc::clone(&state);
                for &i in segment {
                    Self::define_indexed(&mut state, &self.events[i], event_bind_id[i], &weak, &clears_on_def);
                }
                if !Rc::ptr_eq(&outgoing[index], &state) && outgoing[index] != state {
                    outgoing[index] = state;
                    changed = true;
                }
            }
        }
        let mut additions = Vec::new();
        for (segment, mut state) in segments.iter().zip(incoming) {
            for &i in segment {
                let event = &self.events[i];
                let role = event.role.as_str();
                if matches!(role, "use" | "mutation") {
                    // A read sees the definitions of its own path and of every
                    // object it is read from: `b.inner.raw` sees `b` and `b.inner`.
                    if let Some(path) = Self::binding(event) {
                        for end in path_prefixes(path) {
                            if let Some(&pid) = path_to_id.get(&path[..end]) {
                                for &def in &state[pid] {
                                    additions.push(FlowEdge { from: def, to: event.id, kind: "reaching".into() });
                                }
                            }
                        }
                    }
                } else if matches!(role, "arg_out" | "param_out") {
                    // What earlier calls stored into the object is still in
                    // it: after the next call, and when the function is done.
                    if let Some(path) = Self::binding(event) {
                        if let Some(&pid) = path_to_id.get(path) {
                            for &def in state[pid].iter().filter(|&&def| weak.contains(&def) && def != event.id) {
                                additions.push(FlowEdge { from: def, to: event.id, kind: "reaching".into() });
                            }
                        }
                    }
                }
                // A store below an object is part of the object: `b.raw = x`
                // reaches a later `b`, `return b` and the end of a function
                // that was given `b`.
                if matches!(role, "use" | "param_out") {
                    if let (Some(root), Some(object)) = (event.var.as_deref(), Self::object_path(event)) {
                        for &pid in bound_by_root.get(root).into_iter().flatten() {
                            if is_below(id_to_path[pid], object) {
                                for &def in &state[pid] {
                                    additions.push(FlowEdge { from: def, to: event.id, kind: "store".into() });
                                }
                            }
                        }
                    }
                }
                Self::define_indexed(&mut state, event, event_bind_id[i], &weak, &clears_on_def);
            }
        }
        self.edges.extend(additions);
    }

    fn emit_completion(&mut self, body: tree_sitter::Node, role: &str, block: BlockId) -> u32 {
        let id = self.emit_control(block, role);
        let event = self.events.last_mut().unwrap();
        event.start_byte = body.end_byte();
        event.end_byte = body.end_byte();
        event.start_line = body.end_position().row as u32;
        event.end_line = event.start_line;
        event.start_col = body.end_position().column as u32;
        event.end_col = event.start_col;
        id
    }

    fn emit_control(&mut self, block: BlockId, role: &str) -> u32 {
        let id = *self.next_id;
        *self.next_id += 1;
        let position = &self.cfg.blocks[block.0 as usize];
        self.events.push(FlowEvent {
            id, func_id: self.func_id.clone(), func_name: self.func_name.clone(),
            func_start: self.func_start, role: role.into(), var: None, access_path: None,
            block: block.0, start_byte: position.start_byte, end_byte: position.start_byte,
            start_line: position.start_line, end_line: position.start_line,
            start_col: 0, end_col: 0, ordinal: self.ordinal,
            call_id: None, arg_index: None, arg_name: None, text: String::new(),
        });
        self.ordinal += 1;
        id
    }

    fn finish(mut self) -> (Vec<FlowEvent>, Vec<FlowEdge>, Vec<CallRecord>) {
        self.control_edges();
        let mut seen = HashSet::new();
        self.edges.retain(|e| seen.insert((e.from, e.to, e.kind.clone())));
        self.reaching_edges();
        (self.events, self.edges, self.calls)
    }
}

fn extract_scope(
    source: &[u8], lang: &LanguageConfig, cfg: &FunctionCfg,
    func_name: String, func_start: usize, body: tree_sitter::Node,
    function: Option<tree_sitter::Node>, next_id: &mut u32,
) -> (Vec<FlowEvent>, Vec<FlowEdge>, Vec<CallRecord>) {
    let func_id = format!("{}@{}", func_name, func_start);
    let mut extractor = FlowExtractor {
        source, lang, cfg, func_id, func_name, func_start, next_id,
        statement_spans: BlockSpans::new(cfg.blocks.iter().flat_map(|block|
            block.statements.iter().map(move |&(start, end)| (start, end, block.id.0)))
            .enumerate().map(|(order, (start, end, block))|
                (start, end, (end.saturating_sub(start), order), block)).collect()),
        condition_spans: BlockSpans::new(cfg.edges.iter().enumerate().filter_map(|(order, edge)|
            edge.condition.map(|(start, end)| (start, end, (order, 0), edge.from.0))).collect()),
        block_spans: BlockSpans::new(cfg.blocks.iter().enumerate().map(|(order, block)|
            (block.start_byte, block.end_byte, (block.end_byte.saturating_sub(block.start_byte), order), block.id.0)).collect()),
        ordinal: 0, events: Vec::new(), edges: Vec::new(), calls: Vec::new(),
        receiver_name: None,
    };
    extractor.emit_control(cfg.entry, "function_entry");
    if let Some(function) = function { extractor.parameters(function); }
    extractor.walk(body);
    // Each return completes only after its finalizers. A nested return may be
    // canceled by a caught exception, leaving an earlier pending return intact.
    let returns: HashMap<_, _> = extractor.events.iter().filter(|event| event.role == "return_out")
        .map(|event| (event.block, event.id)).collect();
    let mut completed = Vec::new();
    for edge in &cfg.edges {
        if let Some(returned) = edge.return_value_from.and_then(|block| returns.get(&block.0)) {
            let completion = extractor.emit_completion(body, "return_complete", edge.from);
            extractor.edge(*returned, completion, "transfer");
            completed.push(completion);
        }
    }
    // What a parameter's object holds when the function is done, for the
    // caller that passed it.  Only an object the function stored into, or
    // handed on to another call, can differ from what came in.
    let handed_on: HashSet<String> = extractor.events.iter()
        .filter(|event| event.role == "arg_out"
            || (event.role == "mutation" && event.access_path != event.var))
        .filter_map(|event| event.var.clone()).collect();
    let parameters: Vec<_> = extractor.events.iter()
        .filter(|event| event.role == "param_in")
        .filter(|event| event.var.as_ref().is_some_and(|name| handed_on.contains(name)))
        .map(|event| (event.access_path.clone(), event.arg_index, event.arg_name.clone()))
        .collect();
    for (path, arg_index, arg_name) in parameters {
        extractor.emit_completion(body, "param_out", cfg.exit);
        let event = extractor.events.last_mut().unwrap();
        event.var = path.clone();
        event.access_path = path;
        event.arg_index = arg_index;
        event.arg_name = arg_name;
    }
    let exit = extractor.emit_completion(body, "function_exit", cfg.exit);
    for returned in completed { extractor.edge(returned, exit, "transfer"); }
    extractor.finish()
}

/// Build exact occurrence, value-transfer, reaching-definition, control, and
/// same-buffer call facts. Coordinates are zero-based; byte ranges are exact
/// half-open UTF-8 offsets.
pub fn build_flow_facts(source: &str, ext: &str) -> FlowFacts {
    let Some(tree) = crate::pattern::parse_by_extension(source, ext) else { return FlowFacts::default() };
    let lang = config_for_ext(ext);
    build_flow_facts_from_tree(source, &tree, lang)
}

/// Build flow facts from a caller-owned parse tree and configuration.
pub fn build_flow_facts_from_tree(
    source: &str,
    tree: &tree_sitter::Tree,
    lang: &LanguageConfig,
) -> FlowFacts {
    build_analysis_from_tree(source, tree, lang).1
}

/// Derive control-flow and value-flow facts together, building each CFG once.
pub fn build_analysis_from_tree(
    source: &str,
    tree: &tree_sitter::Tree,
    lang: &LanguageConfig,
) -> (Vec<FunctionCfg>, FlowFacts) {
    if lang.cfg.function_nodes.is_empty() { return (Vec::new(), FlowFacts::default()); }
    let bytes = source.as_bytes();
    let root = tree.root_node();
    let mut events = Vec::new();
    let mut edges = Vec::new();
    let mut calls = Vec::new();
    let mut next_id = 0;
    let cfg = module_cfg(root, bytes, &lang.cfg);
    let (e, d, c) = extract_scope(bytes, lang, &cfg, "<module>".into(), 0, root, None, &mut next_id);
    events.extend(e); edges.extend(d); calls.extend(c);

    let mut scopes = Vec::new();
    flow_scopes(root, &lang.cfg, &mut scopes);
    let cfgs: Vec<_> = scopes.iter().map(|&node| build_cfg(node, bytes, &lang.cfg)).collect();
    struct Callee {
        params: Vec<(u32, Option<String>)>,
        receiver: Option<u32>,
        /// The exit occurrence of each positional parameter, and of the receiver.
        outs: Vec<Option<u32>>,
        receiver_out: Option<u32>,
        returns: Vec<u32>,
        class: Option<String>,
    }
    let mut functions: HashMap<String, Vec<Callee>> = HashMap::new();
    let mut bases: HashMap<String, Vec<String>> = HashMap::new();
    for (node, cfg) in scopes.into_iter().zip(&cfgs) {
        let Some(body) = node.child_by_field_name(&lang.cfg.body_field) else { continue };
        let name = cfg.func_name.clone();
        let start = node.start_byte();
        let (e, d, mut c) = extract_scope(bytes, lang, cfg, name.clone(), start, body, Some(node), &mut next_id);
        let class = enclosing_class(node, lang, bytes).map(|(class, parents)| {
            bases.entry(class.clone()).or_insert(parents);
            class
        });
        for call in &mut c { call.class = class.clone(); }
        let exit_of = |index: Option<u32>| e.iter()
            .find(|v| v.role == "param_out" && v.arg_index == index).map(|v| v.id);
        let positional: Vec<_> = e.iter().filter(|v| v.role == "param_in" && v.arg_index.is_some()).collect();
        functions.entry(name).or_default().push(Callee {
            params: positional.iter().map(|v| (v.id, v.arg_name.clone())).collect(),
            receiver: e.iter().find(|v| v.role == "param_in" && v.arg_index.is_none()).map(|v| v.id),
            outs: positional.iter().map(|v| exit_of(v.arg_index)).collect(),
            receiver_out: exit_of(None),
            returns: e.iter().filter(|v| v.role == "function_exit").map(|v| v.id).collect(),
            class,
        });
        events.extend(e); edges.extend(d); calls.extend(c);
    }
    // A call on the receiver is a method of the caller's class or, failing
    // that, of its bases in this file; a call on the parent starts at the
    // bases.  Neither falls back to a function that merely shares the name.
    let method_of = |call: &CallRecord, named: &'_ Vec<Callee>| -> Option<usize> {
        let class = call.class.as_deref()?;
        let mut pending: std::collections::VecDeque<&str> = std::collections::VecDeque::new();
        if call.dispatch == Dispatch::OnParent {
            pending.extend(bases.get(class).into_iter().flatten().map(String::as_str));
        } else {
            pending.push_back(class);
        }
        let mut seen = HashSet::new();
        while let Some(current) = pending.pop_front() {
            if !seen.insert(current) || seen.len() > 64 { continue; }
            let mut owned = named.iter().enumerate()
                .filter(|(_, callee)| callee.class.as_deref() == Some(current));
            if let Some((index, _)) = owned.next() {
                return owned.next().is_none().then_some(index);
            }
            pending.extend(bases.get(current).into_iter().flatten().map(String::as_str));
        }
        None
    };
    let match_param = |index: usize, arg_name: &Option<String>, params: &[(u32, Option<String>)]| -> Option<usize> {
        if let Some(name) = arg_name {
            params.iter().position(|(_, p_name)| p_name.as_deref() == Some(name.as_str()))
        } else {
            (index < params.len()).then_some(index)
        }
    };
    for call in calls {
        let name = call.callee.rsplit('.').next().unwrap_or(&call.callee);
        let Some(named) = functions.get(name) else { continue };
        let target = if call.dispatch == Dispatch::Plain {
            let mut matching = named.iter().filter(|callee| {
                let is_method = callee.class.is_some() || callee.receiver.is_some();
                call.receiver.is_some() == is_method
            });
            matching.next().filter(|_| matching.next().is_none())
        } else {
            method_of(&call, named).map(|index| &named[index])
        };
        let Some(target) = target else { continue };
        for (index, (arg, arg_name)) in call.args.iter().enumerate() {
            if let Some(param_idx) = match_param(index, arg_name, &target.params) {
                edges.push(FlowEdge { from: *arg, to: target.params[param_idx].0, kind: "call_arg".into() });
            }
        }
        if let (Some(receiver), Some(param)) = (call.receiver, target.receiver) {
            edges.push(FlowEdge { from: receiver, to: param, kind: "call_arg".into() });
        }
        // What the callee stored into an object it was given comes back to
        // the caller's name for that object.
        for (index, out) in call.outs.iter().enumerate() {
            if let Some((out_id, arg_name)) = out {
                if let Some(param_idx) = match_param(index, arg_name, &target.params) {
                    if let Some(exit_id) = target.outs[param_idx] {
                        edges.push(FlowEdge { from: exit_id, to: *out_id, kind: "arg_return".into() });
                    }
                }
            }
        }
        if let (Some(out), Some(exit)) = (call.receiver_out, target.receiver_out) {
            edges.push(FlowEdge { from: exit, to: out, kind: "arg_return".into() });
        }
        for &ret in &target.returns {
            edges.push(FlowEdge { from: ret, to: call.result, kind: "call_return".into() });
        }
    }
    (cfgs, FlowFacts { events, edges })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decorated_functions_retain_nested_control_flow() {
        let source = "@decorate\ndef outer(x):\n    def inner(y):\n        if y:\n            return y\n        return 0\n    return inner(x)\n";
        let cfgs = build_cfgs_for_source(source, "py");
        assert_eq!(cfgs.iter().map(|cfg| cfg.func_name.as_str()).collect::<Vec<_>>(), ["outer", "inner"]);
        let flow = build_flow_facts(source, "py");
        for event in flow.events.iter().filter(|event| event.func_name == "inner") {
            assert!(cfgs[1].blocks.iter().any(|block| block.id.0 == event.block));
        }
    }

    #[test]
    fn test_field_level_defs() {
        let src = "def f():\n    obj.dirty = 1\n    obj.clean = 'safe'\n";
        let cfgs = build_cfgs_for_source(src, "py");
        assert_eq!(cfgs.len(), 1, "Expected 1 CFG");
        let cfg = &cfgs[0];
        let all_defs: Vec<&str> = cfg.blocks.iter()
            .flat_map(|b| b.defs.iter().map(|(name, _, _, _)| name.as_str()))
            .collect();
        assert!(all_defs.contains(&"obj.dirty"), "Expected obj.dirty in defs, got {:?}", all_defs);
        assert!(all_defs.contains(&"obj.clean"), "Expected obj.clean in defs, got {:?}", all_defs);
    }

    #[test]
    fn test_field_level_uses() {
        let src = "def f():\n    x = obj.dirty\n";
        let cfgs = build_cfgs_for_source(src, "py");
        assert_eq!(cfgs.len(), 1);
        let all_uses: Vec<&str> = cfgs[0].blocks.iter()
            .flat_map(|b| b.uses.iter().map(|(name, _, _, _)| name.as_str()))
            .collect();
        assert!(all_uses.contains(&"obj.dirty"), "Expected obj.dirty in uses, got {:?}", all_uses);
        assert!(all_uses.contains(&"obj"), "Expected obj in uses, got {:?}", all_uses);
    }

    #[test]
    fn test_subscript_defs() {
        let src = "def f():\n    data['key'] = 1\n";
        let cfgs = build_cfgs_for_source(src, "py");
        assert_eq!(cfgs.len(), 1);
        let all_defs: Vec<&str> = cfgs[0].blocks.iter()
            .flat_map(|b| b.defs.iter().map(|(name, _, _, _)| name.as_str()))
            .collect();
        assert!(all_defs.iter().any(|d| d.contains("data[") && d.contains("key")),
                "Expected data['key'] in defs, got {:?}", all_defs);
    }

    #[test]
    fn test_subscript_uses() {
        let src = "def f():\n    x = data['key']\n";
        let cfgs = build_cfgs_for_source(src, "py");
        assert_eq!(cfgs.len(), 1);
        let all_uses: Vec<&str> = cfgs[0].blocks.iter()
            .flat_map(|b| b.uses.iter().map(|(name, _, _, _)| name.as_str()))
            .collect();
        assert!(all_uses.iter().any(|u| u.contains("data[") && u.contains("key")),
                "Expected data['key'] in uses, got {:?}", all_uses);
    }

    #[test]
    fn flow_occurrences_preserve_overwrites_and_nested_scopes() {
        let source = "def f(a):\n    x = a; x = 0; y = x\n    def inner(q):\n        return q\n    return y\n";
        let facts = build_flow_facts(source, "py");
        assert!(facts.events.iter().any(|e| e.func_name == "inner" && e.role == "param_in"));
        let defs: Vec<_> = facts.events.iter().filter(|e| {
            e.func_name == "f" && e.role == "def" && e.var.as_deref() == Some("x")
        }).collect();
        let used = facts.events.iter().find(|e| {
            e.func_name == "f" && e.role == "use" && e.var.as_deref() == Some("x")
        }).unwrap();
        let reaching: Vec<_> = facts.edges.iter().filter(|e| {
            e.kind == "reaching" && e.to == used.id
        }).map(|e| e.from).collect();
        assert_eq!(reaching, vec![defs[1].id]);
        assert!(facts.events.iter().all(|e| &source[e.start_byte..e.end_byte] == e.text));
    }

    #[test]
    fn a_method_call_takes_its_receiver_as_an_input() {
        let source = "def f(data):\n    a = data.strip()\n    b = make().strip()\n    c = helper(data)\n";
        let facts = build_flow_facts(source, "py");
        let text = |id: u32| facts.events.iter().find(|e| e.id == id).map(|e| e.text.clone()).unwrap();
        let inputs = |result: &str| -> Vec<String> {
            let result = facts.events.iter()
                .find(|e| e.role == "call_result" && e.text == result).unwrap();
            let mut names: Vec<String> = facts.edges.iter()
                .filter(|e| e.to == result.id && e.kind == "call_input")
                .map(|e| text(e.from)).collect();
            names.sort();
            names
        };
        assert_eq!(inputs("data.strip()"), ["data.strip"]);
        // A receiver that is itself a call: its result is the input.
        assert_eq!(inputs("make().strip()"), ["make()"]);
        // A plain function is not an input of its own call.
        assert_eq!(inputs("helper(data)"), ["data"]);
        assert!(inputs("make()").is_empty());
    }

    #[test]
    fn path_prefixes_end_at_each_object_a_path_is_read_from() {
        let ends = |path: &str| path_prefixes(path).into_iter().map(|end| path[..end].to_string()).collect::<Vec<_>>();
        assert_eq!(ends("b"), ["b"]);
        assert_eq!(ends("b.inner.raw"), ["b", "b.inner", "b.inner.raw"]);
        // A dot or bracket inside a subscript is part of the key.
        assert_eq!(ends("d[\"a.b\"].x"), ["d", "d[\"a.b\"]", "d[\"a.b\"].x"]);
        assert_eq!(ends("d[m[0]][k]"), ["d", "d[m[0]]", "d[m[0]][k]"]);
    }

    #[test]
    fn an_instance_attribute_keeps_the_receiver_as_its_root() {
        let source = "class Box:\n    def store(self, raw):\n        self.raw = raw\n        return self.raw\n";
        let facts = build_flow_facts(source, "py");
        let events: Vec<_> = facts.events.iter().filter(|e| e.func_name == "store").collect();
        let event = |role: &str, path: &str| events.iter().copied()
            .find(|e| e.role == role && e.access_path.as_deref() == Some(path))
            .unwrap_or_else(|| panic!("no {role} of {path}"));
        // `self.raw` is not the local `raw`.
        event("mutation", "self.raw");
        event("use", "self.raw");
        // The receiver is bound by the call, so it takes no argument position.
        assert_eq!(event("param_in", "self").arg_index, None);
        assert_eq!(event("param_in", "raw").arg_index, Some(0));
        // The store is still in the object when the method is done.
        let (stored, exit) = (event("mutation", "self.raw").id, event("param_out", "self").id);
        assert!(facts.edges.iter().any(|e| e.from == stored && e.to == exit && e.kind == "store"));
    }

    #[test]
    fn a_store_reaches_later_reads_of_the_object_until_it_is_replaced() {
        let source = "def f(t):\n    b.raw = t\n    b.raw = 1\n    g(b)\n    b.other = t\n    return b\n";
        let facts = build_flow_facts(source, "py");
        let text = |id: u32| facts.events.iter().find(|e| e.id == id).unwrap();
        let stores_into = |role: &str| -> Vec<String> {
            let mut rows: Vec<String> = facts.edges.iter().filter(|e| e.kind == "store")
                .filter(|e| text(e.to).role == role && text(e.to).access_path.as_deref() == Some("b"))
                .map(|e| format!("{}@{}", text(e.from).access_path.clone().unwrap(), text(e.from).start_line + 1))
                .collect();
            rows.sort();
            rows
        };
        // `g(b)` sees only the second store; `return b` sees both attributes.
        assert_eq!(stores_into("use"), ["b.other@5", "b.raw@3", "b.raw@3"]);
    }

    #[test]
    fn a_call_leaves_an_occurrence_for_each_object_it_was_given() {
        let source = "class Box:\n    def store(self, item):\n        self.raw = item\n\ndef fill(box, item):\n    box.raw = item\n\ndef f(b, t):\n    b.store(t)\n    fill(b, 1)\n    return b.raw\n";
        let facts = build_flow_facts(source, "py");
        let event = |id: u32| facts.events.iter().find(|e| e.id == id).unwrap();
        let describe = |id: u32| format!("{}:{}:{}", event(id).func_name, event(id).role,
            event(id).access_path.clone().unwrap_or_default());
        let edges = |kind: &str| -> Vec<String> {
            let mut rows: Vec<String> = facts.edges.iter().filter(|e| e.kind == kind)
                .map(|e| format!("{} -> {}", describe(e.from), describe(e.to))).collect();
            rows.sort();
            rows
        };
        // What each callee stored comes back to the caller's `b`.
        assert_eq!(edges("arg_return"), [
            "fill:param_out:box -> f:arg_out:b",
            "store:param_out:self -> f:arg_out:b",
        ]);
        // The value a method is called on is bound to the callee's receiver.
        assert!(edges("call_arg").contains(&"f:use:b.store -> store:param_in:self".to_string()));
        // Each call supersedes the one before; the read sees the latest.
        let outs: Vec<u32> = facts.events.iter()
            .filter(|e| e.role == "arg_out" && e.access_path.as_deref() == Some("b")).map(|e| e.id).collect();
        assert_eq!(outs.len(), 2);
        let read = facts.events.iter().find(|e| e.role == "use" && e.access_path.as_deref() == Some("b.raw")).unwrap().id;
        let reaching = |to: u32| -> Vec<u32> { facts.edges.iter()
            .filter(|e| e.kind == "reaching" && e.to == to && outs.contains(&e.from)).map(|e| e.from).collect() };
        assert_eq!(reaching(outs[1]), [outs[0]]);
        assert_eq!(reaching(read), [outs[1]]);
    }

    #[test]
    fn resolved_calls_do_not_implicitly_copy_arguments_to_results() {
        let source = "def safe(value):\n    return 0\ndef f():\n    return safe(source())\n";
        let facts = build_flow_facts(source, "py");
        let safe_call = facts.events.iter().find(|e| {
            e.role == "call" && e.var.as_deref() == Some("safe")
        }).unwrap();
        let result = facts.events.iter().find(|e| {
            e.role == "call_result" && e.call_id == Some(safe_call.id)
        }).unwrap();
        assert!(!facts.edges.iter().any(|e| e.to == result.id && e.kind == "transfer"));
        assert!(facts.edges.iter().any(|e| e.to == result.id && e.kind == "call_input"));
        assert!(facts.edges.iter().any(|e| e.to == result.id && e.kind == "call_return"));
    }

    #[test]
    fn keyword_arguments_retain_parameter_identity() {
        let facts = build_flow_facts("def f(value):\n    return value\nf(value=1)\n", "py");
        assert!(facts.events.iter().any(|e| {
            e.role == "param_in" && e.arg_name.as_deref() == Some("value")
        }));
        assert!(facts.events.iter().any(|e| {
            e.role == "call_arg" && e.arg_name.as_deref() == Some("value")
        }));
    }

    #[test]
    fn same_file_keyword_arguments_link_by_name_not_position() {
        let source = "def f(clean, raw):\n    return raw\ndef g(t):\n    return f(raw=t, clean=1)\n";
        let facts = build_flow_facts(source, "py");
        let event = |id: u32| facts.events.iter().find(|e| e.id == id).unwrap();
        let links: Vec<(String, String)> = facts.edges.iter()
            .filter(|e| e.kind == "call_arg")
            .map(|e| (
                event(e.from).arg_name.clone().unwrap_or_default(),
                event(e.to).arg_name.clone().unwrap_or_default(),
            ))
            .collect();
        assert_eq!(links, vec![
            ("raw".to_string(), "raw".to_string()),
            ("clean".to_string(), "clean".to_string()),
        ]);
    }

    #[test]
    fn typescript_implicit_receiver_ignores_comments_and_strings_but_sees_super() {
        let source = "\
class Base {
    store(x: string): void { this.raw = x; }
}
class Child extends Base {
    store(x: string): void { super.store(x); }
}
function plain(): string {
    // do this
    return \"this\";
}
";
        let facts = build_flow_facts(source, "ts");
        let has_this_param = |func: &str| facts.events.iter().any(|e| {
            e.func_name == func && e.role == "param_in" && e.access_path.as_deref() == Some("this")
        });
        // Both Base.store (uses `this`) and Child.store (uses `super`) get `this` param_in.
        let store_this_count = facts.events.iter().filter(|e| {
            e.func_name == "store" && e.role == "param_in" && e.access_path.as_deref() == Some("this")
        }).count();
        assert_eq!(store_this_count, 2);
        // `plain` only mentions `this` in a comment and string literal.
        assert!(!has_this_param("plain"));
    }
}
