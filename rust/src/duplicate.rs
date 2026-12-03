//! Native Rust duplicate-code detection engine.
//!
//! Replaces the hot AST-canonicalization, Merkle-hashing, exact-duplicate
//! clustering, boilerplate heuristics, and suffix-array sibling-sequence
//! clustering previously implemented in Python (`src/emend/duplicate.py` and
//! the since-removed `duplicate_heuristics.py`).
//!
//! Each source file is parsed **once** with tree-sitter in parallel via
//! `rayon`, reusing the same parse tree for scope resolution, symbol
//! indexing, subtree canonicalization, and statement-sequence hashing.

use std::cmp::Reverse;
use std::path::{Path, PathBuf};

#[cfg(feature = "python")]
use pyo3::exceptions::{PyIndexError, PyKeyError};
#[cfg(feature = "python")]
use pyo3::prelude::*;
#[cfg(feature = "python")]
use pyo3::types::{PyDict, PyList};
#[cfg(feature = "python")]
use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};
use tree_sitter::Node;

use crate::scope::{config_for_ext, LanguageConfig, ScopeKind, ScopeResolver};
use crate::symbols::{collect_symbols_from_tree, RustSymbol};

// ---------------------------------------------------------------------------
// Constants (matching duplicate.py production thresholds)
// ---------------------------------------------------------------------------

pub const MIN_SEQUENCE_STATEMENTS: usize = 4;
const MIN_NODE_COUNT: usize = 8;
const MIN_DEPTH: usize = 3;
const MIN_UNIQUE_NON_KW: usize = 4;
const HALSTEAD_VOLUME_MIN: f64 = 30.0;

// ---------------------------------------------------------------------------
// Pure-Rust RFC 7693 BLAKE2b (128-bit / 16-byte digest)
// ---------------------------------------------------------------------------
// Produces digests byte-for-byte identical to Python's
// `hashlib.blake2b(..., digest_size=16).hexdigest()`.

const BLAKE2B_IV: [u64; 8] = [
    0x6a09e667f3bcc908,
    0xbb67ae8584caa73b,
    0x3c6ef372fe94f82b,
    0xa54ff53a5f1d36f1,
    0x510e527fade682d1,
    0x9b05688c2b3e6c1f,
    0x1f83d9abfb41bd6b,
    0x5be0cd19137e2179,
];

const BLAKE2B_SIGMA: [[usize; 16]; 12] = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15],
    [14, 10, 4, 8, 9, 15, 13, 6, 1, 12, 0, 2, 11, 7, 5, 3],
    [11, 8, 12, 0, 5, 2, 15, 13, 10, 14, 3, 6, 7, 1, 9, 4],
    [7, 9, 3, 1, 13, 12, 11, 14, 2, 6, 5, 10, 4, 0, 15, 8],
    [9, 0, 5, 7, 2, 4, 10, 15, 14, 1, 11, 12, 6, 8, 3, 13],
    [2, 12, 6, 10, 0, 11, 8, 3, 4, 13, 7, 5, 15, 14, 1, 9],
    [12, 5, 1, 15, 14, 13, 4, 10, 0, 7, 6, 3, 9, 2, 8, 11],
    [13, 11, 7, 14, 12, 1, 3, 9, 5, 0, 15, 4, 8, 6, 2, 10],
    [6, 15, 14, 9, 11, 3, 0, 8, 12, 2, 13, 7, 1, 4, 10, 5],
    [10, 2, 8, 4, 7, 6, 1, 5, 15, 11, 9, 14, 3, 12, 13, 0],
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15],
    [14, 10, 4, 8, 9, 15, 13, 6, 1, 12, 0, 2, 11, 7, 5, 3],
];

struct Blake2b128 {
    h: [u64; 8],
    t: u128,
    buf: [u8; 128],
    buflen: usize,
}

impl Blake2b128 {
    fn new() -> Self {
        let mut h = BLAKE2B_IV;
        // Parameter block: fanout=1, depth=1, digest_len=16 -> 0x0101_0010
        h[0] ^= 0x0101_0010;
        Self {
            h,
            t: 0,
            buf: [0u8; 128],
            buflen: 0,
        }
    }

    #[inline(always)]
    fn g(v: &mut [u64; 16], a: usize, b: usize, c: usize, d: usize, x: u64, y: u64) {
        v[a] = v[a].wrapping_add(v[b]).wrapping_add(x);
        v[d] = (v[d] ^ v[a]).rotate_right(32);
        v[c] = v[c].wrapping_add(v[d]);
        v[b] = (v[b] ^ v[c]).rotate_right(24);
        v[a] = v[a].wrapping_add(v[b]).wrapping_add(y);
        v[d] = (v[d] ^ v[a]).rotate_right(16);
        v[c] = v[c].wrapping_add(v[d]);
        v[b] = (v[b] ^ v[c]).rotate_right(63);
    }

    fn compress(&mut self, block: &[u8; 128], is_last: bool) {
        let mut m = [0u64; 16];
        for i in 0..16 {
            m[i] = u64::from_le_bytes(block[i * 8..(i + 1) * 8].try_into().unwrap());
        }
        let mut v = [0u64; 16];
        v[..8].copy_from_slice(&self.h);
        v[8..].copy_from_slice(&BLAKE2B_IV);
        v[12] ^= self.t as u64;
        v[13] ^= (self.t >> 64) as u64;
        if is_last {
            v[14] = !v[14];
        }
        for s in &BLAKE2B_SIGMA {
            Self::g(&mut v, 0, 4, 8, 12, m[s[0]], m[s[1]]);
            Self::g(&mut v, 1, 5, 9, 13, m[s[2]], m[s[3]]);
            Self::g(&mut v, 2, 6, 10, 14, m[s[4]], m[s[5]]);
            Self::g(&mut v, 3, 7, 11, 15, m[s[6]], m[s[7]]);
            Self::g(&mut v, 0, 5, 10, 15, m[s[8]], m[s[9]]);
            Self::g(&mut v, 1, 6, 11, 12, m[s[10]], m[s[11]]);
            Self::g(&mut v, 2, 7, 8, 13, m[s[12]], m[s[13]]);
            Self::g(&mut v, 3, 4, 9, 14, m[s[14]], m[s[15]]);
        }
        for i in 0..8 {
            self.h[i] ^= v[i] ^ v[i + 8];
        }
    }

    fn update(&mut self, mut data: &[u8]) {
        while !data.is_empty() {
            if self.buflen == 128 {
                self.t += 128;
                let block = self.buf;
                self.compress(&block, false);
                self.buflen = 0;
            }
            let take = (128 - self.buflen).min(data.len());
            self.buf[self.buflen..self.buflen + take].copy_from_slice(&data[..take]);
            self.buflen += take;
            data = &data[take..];
        }
    }

    fn finalize_hex(mut self) -> String {
        self.t += self.buflen as u128;
        for b in &mut self.buf[self.buflen..] {
            *b = 0;
        }
        let block = self.buf;
        self.compress(&block, true);
        let mut out = [0u8; 16];
        out[..8].copy_from_slice(&self.h[0].to_le_bytes());
        out[8..].copy_from_slice(&self.h[1].to_le_bytes());
        const HEX: &[u8; 16] = b"0123456789abcdef";
        let mut hex = String::with_capacity(32);
        for b in out {
            hex.push(HEX[(b >> 4) as usize] as char);
            hex.push(HEX[(b & 0xf) as usize] as char);
        }
        hex
    }
}

fn canonical_hash_hex(kind_seq: &[String], token_seq: &[String]) -> String {
    let mut h = Blake2b128::new();
    for k in kind_seq {
        h.update(k.as_bytes());
        h.update(b"|");
    }
    h.update(b"##");
    for t in token_seq {
        h.update(t.as_bytes());
        h.update(b"|");
    }
    h.finalize_hex()
}

// ---------------------------------------------------------------------------
// Language helpers & derived duplicate config
// ---------------------------------------------------------------------------

pub fn language_for_path(path: &str) -> &'static str {
    let ext = Path::new(path)
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("");
    match ext {
        "py" | "pyi" => "python",
        "ts" | "tsx" | "js" | "jsx" => "typescript",
        "rs" => "rust",
        _ => "",
    }
}

fn ext_for_path(path: &str) -> &str {
    Path::new(path)
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("py")
}

struct DupConfig<'a> {
    class_nodes: FxHashSet<&'a str>,
    candidate_nodes: FxHashSet<&'a str>,
    control_nodes: FxHashSet<&'a str>,
    block_nodes: FxHashSet<&'a str>,
    function_nodes: FxHashSet<&'a str>,
    comment_nodes: FxHashSet<&'a str>,
    label_fields: FxHashMap<&'a str, &'a str>,
    keywords: FxHashSet<&'a str>,
}

impl<'a> DupConfig<'a> {
    fn from_lang(cfg: &'a LanguageConfig) -> Self {
        let mut class_nodes = FxHashSet::default();
        for sc in &cfg.scoping.scope_creators {
            if sc.kind == ScopeKind::Class {
                class_nodes.insert(sc.node_type.as_str());
            }
        }
        let mut candidate_nodes = FxHashSet::default();
        for n in &cfg.cfg.function_nodes {
            candidate_nodes.insert(n.as_str());
        }
        for &n in &class_nodes {
            candidate_nodes.insert(n);
        }
        for n in &cfg.cfg.container_nodes {
            candidate_nodes.insert(n.as_str());
        }
        for n in &cfg.duplicates.extra_candidate_nodes {
            candidate_nodes.insert(n.as_str());
        }

        let mut control_nodes = FxHashSet::default();
        for list in [
            &cfg.cfg.if_nodes,
            &cfg.cfg.for_nodes,
            &cfg.cfg.while_nodes,
            &cfg.cfg.try_nodes,
            &cfg.cfg.loop_nodes,
            &cfg.cfg.match_nodes,
        ] {
            for n in list {
                control_nodes.insert(n.as_str());
            }
        }

        let block_nodes: FxHashSet<&str> = cfg.cfg.block_nodes.iter().map(String::as_str).collect();
        let function_nodes: FxHashSet<&str> =
            cfg.cfg.function_nodes.iter().map(String::as_str).collect();
        let comment_nodes: FxHashSet<&str> = cfg
            .duplicates
            .comment_nodes
            .iter()
            .map(String::as_str)
            .collect();

        let mut label_fields = FxHashMap::default();
        if !cfg.pattern_matching.attribute.is_empty() && !cfg.pattern_matching.attr_field.is_empty()
        {
            label_fields.insert(
                cfg.pattern_matching.attribute.as_str(),
                cfg.pattern_matching.attr_field.as_str(),
            );
        }
        for (k, v) in &cfg.duplicates.extra_label_fields {
            label_fields.insert(k.as_str(), v.as_str());
        }

        let mut keywords = FxHashSet::default();
        for k in &cfg.trace.keywords {
            keywords.insert(k.as_str());
        }
        for k in &cfg.duplicates.extra_keywords {
            keywords.insert(k.as_str());
        }

        Self {
            class_nodes,
            candidate_nodes,
            control_nodes,
            block_nodes,
            function_nodes,
            comment_nodes,
            label_fields,
            keywords,
        }
    }
}

// ---------------------------------------------------------------------------
// Data structs
// ---------------------------------------------------------------------------

#[derive(Debug, Clone)]
pub struct SubtreePayload {
    pub start_line: usize,
    pub end_line: usize,
    pub symbol: String,
    pub root_kind: String,
    pub node_count: usize,
    pub total_lines: usize,
    pub canonical_hash: String,
    pub score: f64,
    pub kind_seq: Vec<String>,
    pub token_seq: Vec<String>,
}

#[derive(Debug, Clone)]
pub struct SequencePayload {
    pub function_qn: String,
    pub start_line: usize,
    pub end_line: usize,
    pub hashes: Vec<String>,
    pub line_ranges: Vec<[usize; 2]>,
    pub kinds: Vec<String>,
}

#[derive(Debug, Clone, Default)]
pub struct FileDuplicatePayload {
    pub subtrees: Vec<SubtreePayload>,
    pub sequences: Vec<SequencePayload>,
}

#[derive(Debug, Clone, serde::Serialize)]
pub struct DupMemberOut {
    pub file: String,
    pub symbol: String,
    pub start_line: usize,
    pub end_line: usize,
    pub node_count: usize,
    pub stmt_count: usize,
}

#[derive(Debug, Clone, serde::Serialize)]
pub struct DupClusterOut {
    pub kind: String,
    pub score: f64,
    pub members: Vec<DupMemberOut>,
    pub explanation: String,
}

/// High-level parallel duplicate-code detection across `files`.
/// `mode` is one of `"all"`, `"exact"`, or `"sequence"`.
pub fn find_duplicates_in_files_rs(
    files: &[String],
    mode: &str,
    min_lines: usize,
    min_score: f64,
    limit: usize,
) -> Vec<DupClusterOut> {
    use rayon::prelude::*;
    let payloads: Vec<(String, FileDuplicatePayload)> = files
        .par_iter()
        .filter_map(|fp| {
            // Decode with replacement, like `extract_duplicate_payloads_from_paths`:
            // one invalid byte must not hide a whole file from the analysis.
            let bytes = std::fs::read(fp).ok()?;
            let content = String::from_utf8_lossy(&bytes);
            let payload = extract_file_duplicate_payload(fp, &content, mode);
            Some((fp.clone(), payload))
        })
        .collect();

    let mut clusters: Vec<DupClusterOut> = Vec::new();
    if mode == "all" || mode == "exact" {
        clusters.extend(cluster_exact_duplicates_rs(&payloads, min_lines, None));
    }
    if mode == "all" || mode == "sequence" {
        let mut seqs: Vec<SeqInput> = Vec::new();
        for (fp, payload) in &payloads {
            for s in &payload.sequences {
                seqs.push(SeqInput {
                    file: fp.clone(),
                    function_qn: s.function_qn.clone(),
                    hashes: s.hashes.clone(),
                    line_ranges: s.line_ranges.clone(),
                    kinds: s.kinds.clone(),
                });
            }
        }
        clusters.extend(cluster_sequence_duplicates_rs(&seqs, min_lines, None));
    }
    clusters.retain(|c| c.score >= min_score);
    clusters.sort_by(|a, b| {
        b.score
            .partial_cmp(&a.score)
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    if limit > 0 && clusters.len() > limit {
        clusters.truncate(limit);
    }
    clusters
}

// ---------------------------------------------------------------------------
// AST helpers & canonicalization
// ---------------------------------------------------------------------------

fn flatten_symbols(syms: &[RustSymbol], prefix: &str, out: &mut Vec<(String, usize, usize)>) {
    for sym in syms {
        if sym.kind == "variable" || sym.kind == "reference" {
            continue;
        }
        let qn = if prefix.is_empty() {
            sym.name.clone()
        } else {
            format!("{prefix}.{}", sym.name)
        };
        let sl = sym.line.saturating_sub(1);
        let el = sym.end_line.saturating_sub(1);
        out.push((qn.clone(), sl, el));
        flatten_symbols(&sym.children, &qn, out);
    }
}

fn find_containing_symbol(line: usize, symbol_index: &[(String, usize, usize)]) -> String {
    let mut best = "";
    let mut best_span = usize::MAX;
    for (qn, sl, el) in symbol_index {
        if *sl <= line && line <= *el {
            let span = el - sl;
            if span < best_span {
                best = qn.as_str();
                best_span = span;
            }
        }
    }
    best.to_string()
}

fn node_depth(node: Node) -> usize {
    if node.named_child_count() == 0 {
        return 1;
    }
    let mut max_child = 0;
    let mut cursor = node.walk();
    for child in node.named_children(&mut cursor) {
        let d = node_depth(child);
        if d > max_child {
            max_child = d;
        }
    }
    1 + max_child
}

fn collect_candidates<'a>(node: Node<'a>, cfg: &DupConfig, out: &mut Vec<Node<'a>>) {
    let k = node.kind();
    if cfg.candidate_nodes.contains(k) {
        out.push(node);
        if let Some(body) = node.child_by_field_name("body") {
            if cfg.block_nodes.contains(body.kind()) && body.named_child_count() >= 2 {
                out.push(body);
            }
        }
    } else if cfg.control_nodes.contains(k) {
        let body = node
            .child_by_field_name("body")
            .or_else(|| node.child_by_field_name("consequence"));
        if let Some(b) = body {
            if b.named_child_count() >= 2 {
                out.push(node);
            }
        }
    }
    let mut cursor = node.walk();
    for child in node.named_children(&mut cursor) {
        collect_candidates(child, cfg, out);
    }
}

#[inline]
fn point_tuple(p: tree_sitter::Point) -> (usize, usize) {
    (p.row, p.column)
}

#[inline]
fn is_bound_inside(
    qn: &str,
    def_loc: &FxHashMap<String, (usize, usize)>,
    subtree_start: (usize, usize),
    subtree_end: (usize, usize),
) -> bool {
    match def_loc.get(qn) {
        Some(&loc) => subtree_start <= loc && loc < subtree_end,
        None => false,
    }
}

fn canonicalize_subtree_rs(
    node: Node,
    source: &[u8],
    qn_at: &FxHashMap<(usize, usize), String>,
    def_loc: &FxHashMap<String, (usize, usize)>,
    binding_scope: Option<((usize, usize), (usize, usize))>,
    bound_map: &mut FxHashMap<String, String>,
    cfg: &DupConfig,
) -> (Vec<String>, Vec<String>) {
    let (subtree_start, subtree_end) =
        binding_scope.unwrap_or_else(|| (point_tuple(node.start_position()), point_tuple(node.end_position())));

    let mut class_scopes: FxHashSet<&str> = FxHashSet::default();

    fn record_class<'b>(
        n: Node,
        qn_at: &'b FxHashMap<(usize, usize), String>,
        cfg: &DupConfig,
        class_scopes: &mut FxHashSet<&'b str>,
    ) {
        if cfg.class_nodes.contains(n.kind()) {
            if let Some(name) = n.child_by_field_name("name") {
                if let Some(qn) = qn_at.get(&point_tuple(name.start_position())) {
                    class_scopes.insert(qn.as_str());
                }
            }
        }
    }

    fn collect_classes<'b>(
        n: Node,
        qn_at: &'b FxHashMap<(usize, usize), String>,
        cfg: &DupConfig,
        class_scopes: &mut FxHashSet<&'b str>,
    ) {
        record_class(n, qn_at, cfg, class_scopes);
        let mut cursor = n.walk();
        for child in n.named_children(&mut cursor) {
            collect_classes(child, qn_at, cfg, class_scopes);
        }
    }

    collect_classes(node, qn_at, cfg, &mut class_scopes);
    let mut anc = node.parent();
    while let Some(a) = anc {
        record_class(a, qn_at, cfg, &mut class_scopes);
        anc = a.parent();
    }

    let mut kind_seq = Vec::new();
    let mut token_seq = Vec::new();

    #[allow(clippy::too_many_arguments)]
    fn walk(
        n: Node,
        preserve_name: bool,
        source: &[u8],
        qn_at: &FxHashMap<(usize, usize), String>,
        def_loc: &FxHashMap<String, (usize, usize)>,
        subtree_start: (usize, usize),
        subtree_end: (usize, usize),
        class_scopes: &FxHashSet<&str>,
        bound_map: &mut FxHashMap<String, String>,
        cfg: &DupConfig,
        kind_seq: &mut Vec<String>,
        token_seq: &mut Vec<String>,
    ) {
        let k = n.kind();
        if cfg.comment_nodes.contains(k) {
            return;
        }
        kind_seq.push(k.to_string());

        if n.child_count() == 0 || k == "string_content" {
            let raw_text = std::str::from_utf8(&source[n.byte_range()]).unwrap_or("");
            if k == "identifier" && !preserve_name {
                if let Some(qn) = qn_at.get(&point_tuple(n.start_position())) {
                    let parent_prefix = qn.rsplit_once('.').map(|(p, _)| p).unwrap_or("");
                    if !class_scopes.contains(parent_prefix)
                        && is_bound_inside(qn, def_loc, subtree_start, subtree_end)
                    {
                        let next_id = bound_map.len();
                        let alias = bound_map
                            .entry(qn.clone())
                            .or_insert_with(|| format!("bound_{next_id}"))
                            .clone();
                        token_seq.push(alias);
                        return;
                    }
                }
            }
            token_seq.push(raw_text.to_string());
        } else {
            let label_start = cfg
                .label_fields
                .get(k)
                .and_then(|field| n.child_by_field_name(field))
                .map(|lbl| lbl.start_byte());
            let mut cursor = n.walk();
            if cursor.goto_first_child() {
                loop {
                    let child = cursor.node();
                    let is_label = label_start == Some(child.start_byte());
                    walk(
                        child,
                        is_label,
                        source,
                        qn_at,
                        def_loc,
                        subtree_start,
                        subtree_end,
                        class_scopes,
                        bound_map,
                        cfg,
                        kind_seq,
                        token_seq,
                    );
                    if !cursor.goto_next_sibling() {
                        break;
                    }
                }
            }
        }
    }

    walk(
        node,
        false,
        source,
        qn_at,
        def_loc,
        subtree_start,
        subtree_end,
        &class_scopes,
        bound_map,
        cfg,
        &mut kind_seq,
        &mut token_seq,
    );

    (kind_seq, token_seq)
}

fn is_trivial(
    kind_seq: &[String],
    token_seq: &[String],
    node_count: usize,
    depth: usize,
    keywords: &FxHashSet<&str>,
) -> bool {
    if node_count < MIN_NODE_COUNT || depth < MIN_DEPTH {
        return true;
    }
    let mut uniq_tokens: FxHashSet<&str> = FxHashSet::default();
    let mut unique_non_kw = 0usize;
    for t in token_seq {
        if uniq_tokens.insert(t.as_str()) && !keywords.contains(t.as_str()) {
            unique_non_kw += 1;
        }
    }
    if unique_non_kw < MIN_UNIQUE_NON_KW {
        return true;
    }
    let uniq_kinds: FxHashSet<&str> = kind_seq.iter().map(String::as_str).collect();
    let vocab = uniq_kinds.len() + uniq_tokens.len();
    let volume = (node_count as f64) * (vocab.max(2) as f64).log2();
    if volume < HALSTEAD_VOLUME_MIN {
        return true;
    }
    if let Some(first) = kind_seq.first() {
        if matches!(
            first.as_str(),
            "return_statement" | "pass_statement" | "raise_statement"
        ) {
            return true;
        }
    }
    false
}

/// Extract duplicate payloads (`subtrees` and/or `sequences`) for a single file
/// using a single tree-sitter parse.
pub fn extract_file_duplicate_payload(
    file_path: &str,
    content: &str,
    mode: &str,
) -> FileDuplicatePayload {
    let lang = language_for_path(file_path);
    if lang.is_empty() {
        return FileDuplicatePayload::default();
    }
    let ext = ext_for_path(file_path);
    let lang_cfg = config_for_ext(ext);
    let Some(tree) = crate::pattern::parse_for_config(content, ext, lang_cfg)
        .ok()
        .flatten()
    else {
        return FileDuplicatePayload::default();
    };

    let path_buf = PathBuf::from(file_path);
    let project_root = path_buf
        .parent()
        .map(Path::to_path_buf)
        .unwrap_or_else(|| PathBuf::from("."));
    let mut resolver = ScopeResolver::new(lang_cfg.clone(), project_root);
    resolver.index_file(&path_buf, content, &tree);

    let mut qn_at: FxHashMap<(usize, usize), String> = FxHashMap::default();
    let mut def_loc: FxHashMap<String, (usize, usize)> = FxHashMap::default();
    if let Some(fs) = resolver.file_scopes.get(&path_buf) {
        for r in &fs.references {
            let key = (r.line.saturating_sub(1), r.column);
            qn_at.insert(key, r.qn.name.clone());
            let kind = r.kind.as_str();
            if matches!(kind, "definition" | "write" | "parameter") {
                def_loc.entry(r.qn.name.clone()).or_insert(key);
            }
        }
    }

    let raw_syms = collect_symbols_from_tree(content, &tree, usize::MAX, &None, lang_cfg);
    let mut symbol_index: Vec<(String, usize, usize)> = Vec::new();
    flatten_symbols(&raw_syms, "", &mut symbol_index);
    symbol_index.sort_by_key(|(_, sl, el)| (*sl, Reverse(el.saturating_sub(*sl))));

    let dup_cfg = DupConfig::from_lang(lang_cfg);
    let source_bytes = content.as_bytes();
    let mut payload = FileDuplicatePayload::default();

    // 1. Subtrees
    if mode == "exact" || mode == "all" {
        let mut candidates = Vec::new();
        collect_candidates(tree.root_node(), &dup_cfg, &mut candidates);
        for cand in candidates {
            let mut bound_map = FxHashMap::default();
            let (kind_seq, token_seq) = canonicalize_subtree_rs(
                cand,
                source_bytes,
                &qn_at,
                &def_loc,
                None,
                &mut bound_map,
                &dup_cfg,
            );
            let node_count = kind_seq.len();
            let depth = node_depth(cand);
            if is_trivial(&kind_seq, &token_seq, node_count, depth, &dup_cfg.keywords) {
                continue;
            }
            let start_line = cand.start_position().row;
            let end_line = cand.end_position().row;
            let total_lines = end_line - start_line + 1;
            let symbol = find_containing_symbol(start_line, &symbol_index);
            let canonical_hash = canonical_hash_hex(&kind_seq, &token_seq);
            let uniq_k: FxHashSet<&str> = kind_seq.iter().map(String::as_str).collect();
            let uniq_t: FxHashSet<&str> = token_seq.iter().map(String::as_str).collect();
            let vocab = uniq_k.len() + uniq_t.len();
            let score = (node_count as f64) * (vocab.max(2) as f64).log2();
            let root_kind = kind_seq.first().cloned().unwrap_or_default();

            payload.subtrees.push(SubtreePayload {
                start_line,
                end_line,
                symbol,
                root_kind,
                node_count,
                total_lines,
                canonical_hash,
                score,
                kind_seq,
                token_seq,
            });
        }
    }

    // 2. Sibling statement sequences
    if mode == "sequence" || mode == "all" {
        #[allow(clippy::too_many_arguments)]
        fn visit_funcs(
            node: Node,
            source_bytes: &[u8],
            qn_at: &FxHashMap<(usize, usize), String>,
            def_loc: &FxHashMap<String, (usize, usize)>,
            symbol_index: &[(String, usize, usize)],
            dup_cfg: &DupConfig,
            out: &mut Vec<SequencePayload>,
        ) {
            if dup_cfg.function_nodes.contains(node.kind()) {
                let func_start = node.start_position().row;
                let func_end = node.end_position().row;
                let func_qn = find_containing_symbol(func_start, symbol_index);
                if let Some(body) = node.child_by_field_name("body") {
                    if dup_cfg.block_nodes.contains(body.kind()) {
                        let scope = (
                            point_tuple(node.start_position()),
                            point_tuple(node.end_position()),
                        );
                        let mut bound_map = FxHashMap::default();
                        if let Some(params) = node
                            .child_by_field_name("parameters")
                            .or_else(|| node.child_by_field_name("parameter"))
                        {
                            canonicalize_subtree_rs(
                                params,
                                source_bytes,
                                qn_at,
                                def_loc,
                                Some(scope),
                                &mut bound_map,
                                dup_cfg,
                            );
                        }
                        let mut hashes = Vec::new();
                        let mut line_ranges = Vec::new();
                        let mut kinds = Vec::new();
                        let mut body_cursor = body.walk();
                        for stmt in body.named_children(&mut body_cursor) {
                            if dup_cfg.comment_nodes.contains(stmt.kind()) {
                                continue;
                            }
                            let (ks, ts) = canonicalize_subtree_rs(
                                stmt,
                                source_bytes,
                                qn_at,
                                def_loc,
                                Some(scope),
                                &mut bound_map,
                                dup_cfg,
                            );
                            hashes.push(canonical_hash_hex(&ks, &ts));
                            line_ranges
                                .push([stmt.start_position().row, stmt.end_position().row]);
                            kinds.push(stmt.kind().to_string());
                        }
                        if hashes.len() >= 2 {
                            out.push(SequencePayload {
                                function_qn: func_qn,
                                start_line: func_start,
                                end_line: func_end,
                                hashes,
                                line_ranges,
                                kinds,
                            });
                        }
                    }
                }
            }
            let mut cursor = node.walk();
            for child in node.named_children(&mut cursor) {
                visit_funcs(
                    child,
                    source_bytes,
                    qn_at,
                    def_loc,
                    symbol_index,
                    dup_cfg,
                    out,
                );
            }
        }

        let mut root_cursor = tree.root_node().walk();
        for child in tree.root_node().named_children(&mut root_cursor) {
            visit_funcs(
                child,
                source_bytes,
                &qn_at,
                &def_loc,
                &symbol_index,
                &dup_cfg,
                &mut payload.sequences,
            );
        }
    }

    payload
}

// ---------------------------------------------------------------------------
// Boilerplate heuristics
//
// Each returns a penalty subtracted from an exact cluster's score (0.0 = not
// applicable; >= 500 effectively suppresses the cluster).  They are the only
// implementation: `TestProductionHeuristics` in tests/test_emend/test_duplicate.py
// pins each penalty through `cluster_exact_duplicates`.
// ---------------------------------------------------------------------------

#[inline]
fn is_basic_control_flow(kind: &str) -> bool {
    matches!(
        kind,
        "if_statement" | "for_statement" | "while_statement" | "with_statement" | "try_statement"
    )
}

fn heuristic_is_abstract_stub(kind_seq: &[String], token_seq: &[String]) -> f64 {
    let has_ni = token_seq
        .iter()
        .any(|t| t == "NotImplementedError" || t == "NotImplemented");
    if !has_ni {
        return 0.0;
    }
    let raise_kinds = kind_seq
        .iter()
        .filter(|k| k.as_str() == "raise_statement")
        .count();
    let has_non_trivial = kind_seq.iter().any(|k| {
        is_basic_control_flow(k)
            || matches!(
                k.as_str(),
                "match_statement" | "assignment" | "augmented_assignment" | "return_statement"
            )
    });
    if raise_kinds >= 1 && !has_non_trivial {
        1000.0
    } else {
        0.0
    }
}

fn heuristic_is_trivial_validator(
    node_count: usize,
    kind_seq: &[String],
    token_seq: &[String],
) -> f64 {
    if node_count >= 12 {
        return 0.0;
    }
    let is_if_root = kind_seq.first().is_some_and(|k| k == "if_statement");
    let has_isinstance = token_seq.iter().any(|t| t == "isinstance")
        || kind_seq.iter().any(|k| k == "isinstance");
    if is_if_root && has_isinstance {
        500.0
    } else {
        0.0
    }
}

fn heuristic_is_property_wrapper(kind_seq: &[String], token_seq: &[String]) -> f64 {
    if !kind_seq.iter().any(|k| k == "return_statement") {
        return 0.0;
    }
    let has_meaningful = kind_seq.iter().any(|k| {
        is_basic_control_flow(k)
            || matches!(k.as_str(), "assignment" | "augmented_assignment" | "call")
    });
    if has_meaningful {
        return 0.0;
    }
    let has_self = token_seq.iter().any(|t| t == "self");
    if has_self && token_seq.len() <= 8 {
        500.0
    } else {
        0.0
    }
}

fn heuristic_is_tiny_same_file_fragment(unique_file_count: usize, node_count: usize) -> f64 {
    if node_count >= 15 {
        return 0.0;
    }
    if unique_file_count == 1 {
        300.0
    } else {
        0.0
    }
}

fn heuristic_is_init_self_assignment(kind_seq: &[String], token_seq: &[String]) -> f64 {
    let has_assignment = kind_seq
        .iter()
        .any(|k| k == "assignment" || k == "augmented_assignment");
    let has_self = token_seq.iter().any(|t| t == "self");
    if !(has_assignment && has_self) {
        return 0.0;
    }
    if kind_seq
        .iter()
        .any(|k| is_basic_control_flow(k) || k == "match_statement")
    {
        return 0.0;
    }
    let assignment_count = kind_seq
        .iter()
        .filter(|k| k.as_str() == "assignment" || k.as_str() == "augmented_assignment")
        .count();
    let total_kinds = kind_seq.len();
    if total_kinds > 0 && (assignment_count as f64) / (total_kinds as f64) >= 0.6 {
        500.0
    } else {
        0.0
    }
}

fn heuristic_is_dunder_boilerplate(symbol: &str, kind_seq: &[String]) -> f64 {
    let base = symbol.rsplit('.').next().unwrap_or(symbol);
    let is_trivial_dunder = matches!(
        base,
        "__repr__"
            | "__str__"
            | "__eq__"
            | "__hash__"
            | "__bool__"
            | "__len__"
            | "__ne__"
            | "__lt__"
            | "__le__"
            | "__gt__"
            | "__ge__"
    );
    if !is_trivial_dunder {
        return 0.0;
    }
    if kind_seq.iter().any(|k| is_basic_control_flow(k)) {
        return 0.0;
    }
    400.0
}

// ---------------------------------------------------------------------------
// Exact-duplicate clustering
// ---------------------------------------------------------------------------

struct ExactCand<'a> {
    file: &'a str,
    symbol: &'a str,
    start_line_1: usize,
    end_line_1: usize,
    node_count: usize,
    unique_non_kw: usize,
    kind_seq: &'a [String],
    token_seq: &'a [String],
}

pub fn cluster_exact_duplicates_rs(
    files_payloads: &[(String, FileDuplicatePayload)],
    min_lines: usize,
    cross_file: Option<bool>,
) -> Vec<DupClusterOut> {
    // Preserve insertion order for determinism by storing keys in a Vec.
    let mut hash_to_idx: FxHashMap<(&'static str, &str), usize> = FxHashMap::default();
    let mut groups: Vec<Vec<ExactCand<'_>>> = Vec::new();

    for (file_path, payload) in files_payloads {
        let lang = language_for_path(file_path);
        let ext = ext_for_path(file_path);
        let dup_cfg = DupConfig::from_lang(config_for_ext(ext));
        for s in &payload.subtrees {
            let total_lines = if s.total_lines > 0 {
                s.total_lines
            } else {
                s.end_line.saturating_sub(s.start_line).saturating_add(1)
            };
            if total_lines < min_lines {
                continue;
            }
            let uniq_non_kw = {
                let mut seen = FxHashSet::default();
                let mut count = 0usize;
                for t in &s.token_seq {
                    if seen.insert(t.as_str()) && !dup_cfg.keywords.contains(t.as_str()) {
                        count += 1;
                    }
                }
                count
            };
            let key = (lang, s.canonical_hash.as_str());
            let idx = if let Some(&idx) = hash_to_idx.get(&key) {
                idx
            } else {
                let idx = groups.len();
                hash_to_idx.insert(key, idx);
                groups.push(Vec::new());
                idx
            };
            groups[idx].push(ExactCand {
                file: file_path.as_str(),
                symbol: s.symbol.as_str(),
                start_line_1: s.start_line.saturating_add(1),
                end_line_1: s.end_line.saturating_add(1),
                node_count: s.node_count,
                unique_non_kw: uniq_non_kw,
                kind_seq: &s.kind_seq,
                token_seq: &s.token_seq,
            });
        }
    }

    let mut clusters = Vec::new();
    for cands in groups {
        if cands.len() < 2 {
            continue;
        }
        let files: FxHashSet<&str> = cands.iter().map(|c| c.file).collect();
        if cross_file == Some(true) && files.len() < 2 {
            continue;
        }
        if cross_file == Some(false) && files.len() > 1 {
            continue;
        }
        let members: Vec<DupMemberOut> = cands
            .iter()
            .map(|c| DupMemberOut {
                file: c.file.to_string(),
                symbol: c.symbol.to_string(),
                start_line: c.start_line_1,
                end_line: c.end_line_1,
                node_count: c.node_count,
                stmt_count: 0,
            })
            .collect();
        let n = cands.len() as f64;
        let avg_nc = cands.iter().map(|c| c.node_count as f64).sum::<f64>() / n;
        let avg_uniq = cands.iter().map(|c| c.unique_non_kw as f64).sum::<f64>() / n;
        let mut score = avg_nc * (avg_uniq + 1.0).max(2.0).log2();
        if files.len() > 1 {
            score += 20.0;
        }
        let rep = &cands[0];
        let avg_nc_int = avg_nc as usize;
        let mut penalty = heuristic_is_tiny_same_file_fragment(files.len(), avg_nc_int);
        if language_for_path(rep.file) == "python" {
            penalty += heuristic_is_abstract_stub(rep.kind_seq, rep.token_seq)
                + heuristic_is_trivial_validator(avg_nc_int, rep.kind_seq, rep.token_seq)
                + heuristic_is_property_wrapper(rep.kind_seq, rep.token_seq)
                + heuristic_is_init_self_assignment(rep.kind_seq, rep.token_seq)
                + heuristic_is_dunder_boilerplate(rep.symbol, rep.kind_seq);
        }
        score = (score - penalty).max(0.0);
        if score <= 0.0 {
            continue;
        }
        clusters.push(DupClusterOut {
            kind: "exact".to_string(),
            score,
            members,
            explanation: "same canonical subtree (alpha-renamed AST)".to_string(),
        });
    }
    clusters
}

// ---------------------------------------------------------------------------
// Sequence-duplicate clustering (Suffix Array + Kasai LCP + DSU)
// ---------------------------------------------------------------------------

pub struct SeqInput {
    pub file: String,
    pub function_qn: String,
    pub hashes: Vec<String>,
    pub line_ranges: Vec<[usize; 2]>,
    pub kinds: Vec<String>,
}

pub fn cluster_sequence_duplicates_rs(
    all_seqs: &[SeqInput],
    min_lines: usize,
    cross_file: Option<bool>,
) -> Vec<DupClusterOut> {
    if all_seqs.is_empty() {
        return Vec::new();
    }

    let mut tokens: Vec<i64> = Vec::new();
    let mut locations: Vec<(usize, usize)> = Vec::new();
    let mut token_ids: FxHashMap<(&'static str, &str), i64> = FxHashMap::default();
    let mut next_tok: i64 = 0;

    for (i, seq) in all_seqs.iter().enumerate() {
        let lang = language_for_path(&seq.file);
        for (pos, h) in seq.hashes.iter().enumerate() {
            let id = *token_ids.entry((lang, h.as_str())).or_insert_with(|| {
                let id = next_tok;
                next_tok += 1;
                id
            });
            tokens.push(id);
            locations.push((i, pos));
        }
        tokens.push(-(i as i64) - 1);
        locations.push((i, seq.hashes.len()));
    }

    let size = tokens.len();
    if size < MIN_SEQUENCE_STATEMENTS * 2 {
        return Vec::new();
    }

    // Prefix-doubling suffix array construction
    let mut suffixes: Vec<usize> = (0..size).collect();
    let mut ranks: Vec<i64> = tokens.clone();
    let mut updated: Vec<i64> = vec![0; size];
    let sentinel = -(size as i64) - 1;
    let mut width = 1usize;
    while width < size {
        suffixes.sort_unstable_by_key(|&i| {
            let r2 = if i + width < size {
                ranks[i + width]
            } else {
                sentinel
            };
            (ranks[i], r2)
        });
        updated[suffixes[0]] = 0;
        for idx in 1..size {
            let a = suffixes[idx - 1];
            let b = suffixes[idx];
            let ka = (
                ranks[a],
                if a + width < size {
                    ranks[a + width]
                } else {
                    sentinel
                },
            );
            let kb = (
                ranks[b],
                if b + width < size {
                    ranks[b + width]
                } else {
                    sentinel
                },
            );
            updated[b] = updated[a] + i64::from(ka != kb);
        }
        std::mem::swap(&mut ranks, &mut updated);
        if ranks[suffixes[size - 1]] == (size as i64) - 1 {
            break;
        }
        width *= 2;
    }

    let mut inv_rank = vec![0usize; size];
    for (rank, &start) in suffixes.iter().enumerate() {
        inv_rank[start] = rank;
    }

    // Kasai's algorithm for adjacent LCP lengths
    let mut edges: Vec<(usize, usize, usize)> = Vec::new();
    let mut lcp_len = 0usize;
    for start in 0..size {
        let rank = inv_rank[start];
        if rank == 0 {
            lcp_len = 0;
            continue;
        }
        let other = suffixes[rank - 1];
        while start + lcp_len < size
            && other + lcp_len < size
            && tokens[start + lcp_len] == tokens[other + lcp_len]
        {
            lcp_len += 1;
        }
        if lcp_len >= MIN_SEQUENCE_STATEMENTS {
            edges.push((lcp_len, rank - 1, rank));
        }
        lcp_len = lcp_len.saturating_sub(1);
    }

    if edges.is_empty() {
        return Vec::new();
    }

    // Sort longest LCP first
    edges.sort_unstable_by(|a, b| b.cmp(a));

    let mut parent: Vec<usize> = (0..size).collect();
    let mut members: Vec<Vec<usize>> = suffixes.iter().map(|&pos| vec![pos]).collect();
    let mut bounds: Vec<FxHashMap<usize, (usize, usize)>> = suffixes
        .iter()
        .map(|&pos| {
            let (seq_i, seq_pos) = locations[pos];
            let mut m = FxHashMap::default();
            m.insert(seq_i, (seq_pos, seq_pos));
            m
        })
        .collect();

    fn find(parent: &mut [usize], mut i: usize) -> usize {
        while parent[i] != i {
            parent[i] = parent[parent[i]];
            i = parent[i];
        }
        i
    }

    let mut covered: FxHashMap<usize, Vec<(usize, usize)>> = FxHashMap::default();
    let mut clusters: Vec<DupClusterOut> = Vec::new();

    let mut edge_idx = 0;
    while edge_idx < edges.len() {
        let length = edges[edge_idx].0;
        let mut touched: Vec<usize> = Vec::new();
        while edge_idx < edges.len() && edges[edge_idx].0 == length {
            let (_, a0, b0) = edges[edge_idx];
            edge_idx += 1;
            let mut a = find(&mut parent, a0);
            let mut b = find(&mut parent, b0);
            if a != b {
                if members[a].len() < members[b].len() {
                    std::mem::swap(&mut a, &mut b);
                }
                parent[b] = a;
                let mut b_members = std::mem::take(&mut members[b]);
                members[a].append(&mut b_members);
                let b_bounds = std::mem::take(&mut bounds[b]);
                for (seq_i, (start, end)) in b_bounds {
                    bounds[a]
                        .entry(seq_i)
                        .and_modify(|(lo, hi)| {
                            *lo = (*lo).min(start);
                            *hi = (*hi).max(end);
                        })
                        .or_insert((start, end));
                }
            }
            touched.push(a);
        }

        let mut roots: Vec<usize> = touched.into_iter().map(|i| find(&mut parent, i)).collect();
        roots.sort_unstable();
        roots.dedup();

        for root in roots {
            // Single-function group cannot contain two non-overlapping copies
            // if even its outermost occurrences overlap.
            if bounds[root].len() == 1
                && bounds[root]
                    .values()
                    .any(|&(start, end)| end.saturating_sub(start) < length)
            {
                continue;
            }
            // Quick containment check using per-function occurrence bounds
            let all_bounds_covered = bounds[root].iter().all(|(&seq_i, &(start, end))| {
                covered.get(&seq_i).is_some_and(|intervals| {
                    intervals
                        .iter()
                        .any(|&(left, right)| left <= start && end + length <= right)
                })
            });
            if all_bounds_covered {
                continue;
            }

            let mut occs: Vec<(usize, usize)> =
                members[root].iter().map(|&pos| locations[pos]).collect();
            occs.sort_unstable();

            let mut nonoverlapping: Vec<(usize, usize)> = Vec::new();
            let mut last_end: FxHashMap<usize, usize> = FxHashMap::default();
            for (seq_i, pos) in occs {
                let ranges = &all_seqs[seq_i].line_ranges;
                if pos + length > ranges.len() {
                    continue;
                }
                // Signed, as in `end - start + 1 < min_lines`: a reversed range
                // (possible in a cached payload) is a negative span, never a wrap.
                let span = ranges[pos + length - 1][1] as i128 - ranges[pos][0] as i128 + 1;
                if span < min_lines as i128 {
                    continue;
                }
                if pos >= *last_end.get(&seq_i).unwrap_or(&0) {
                    nonoverlapping.push((seq_i, pos));
                    last_end.insert(seq_i, pos + length);
                }
            }
            if nonoverlapping.len() < 2 {
                continue;
            }
            let all_occs_covered = nonoverlapping.iter().all(|&(seq_i, pos)| {
                covered.get(&seq_i).is_some_and(|intervals| {
                    intervals
                        .iter()
                        .any(|&(start, end)| start <= pos && pos + length <= end)
                })
            });
            if all_occs_covered {
                continue;
            }

            let mut cluster_members = Vec::with_capacity(nonoverlapping.len());
            let mut kinds: FxHashSet<&str> = FxHashSet::default();
            let mut files: FxHashSet<&str> = FxHashSet::default();
            for &(seq_i, pos) in &nonoverlapping {
                let s = &all_seqs[seq_i];
                let start_1 = s.line_ranges[pos][0].saturating_add(1);
                let end_1 = s.line_ranges[pos + length - 1][1].saturating_add(1);
                // `kinds` may be shorter than `hashes` in a cached payload; like a
                // Python slice, take what is there.
                for k in s.kinds.iter().skip(pos).take(length) {
                    kinds.insert(k.as_str());
                }
                files.insert(s.file.as_str());
                cluster_members.push(DupMemberOut {
                    file: s.file.clone(),
                    symbol: s.function_qn.clone(),
                    start_line: start_1,
                    end_line: end_1,
                    node_count: 0,
                    stmt_count: length,
                });
            }

            if cross_file == Some(true) && files.len() < 2 {
                continue;
            }
            if cross_file == Some(false) && files.len() > 1 {
                continue;
            }

            let mut score = (length as f64) * 10.0 + ((kinds.len() as f64) * 3.0).min(15.0);
            if files.len() > 1 {
                score += 20.0;
            }

            clusters.push(DupClusterOut {
                kind: "sequence".to_string(),
                score,
                members: cluster_members,
                explanation: format!("shared contiguous statement run ({length} stmts)"),
            });

            for (seq_i, pos) in nonoverlapping {
                let intervals = covered.entry(seq_i).or_default();
                intervals.push((pos, pos + length));
                intervals.sort_unstable();
                let mut merged: Vec<(usize, usize)> = Vec::with_capacity(intervals.len());
                for (start, end) in intervals.drain(..) {
                    if let Some(last) = merged.last_mut() {
                        if start <= last.1 {
                            last.1 = last.1.max(end);
                            continue;
                        }
                    }
                    merged.push((start, end));
                }
                *intervals = merged;
            }
        }
    }

    clusters
}

// ---------------------------------------------------------------------------
// PyO3 conversions & entry points
// ---------------------------------------------------------------------------

#[cfg(feature = "python")]
fn payload_to_pydict<'py>(
    py: Python<'py>,
    payload: &FileDuplicatePayload,
) -> PyResult<Bound<'py, PyDict>> {
    let root = PyDict::new(py);
    let subtrees_list = PyList::empty(py);
    for s in &payload.subtrees {
        let d = PyDict::new(py);
        d.set_item("start_line", s.start_line)?;
        d.set_item("end_line", s.end_line)?;
        d.set_item("symbol", &s.symbol)?;
        d.set_item("root_kind", &s.root_kind)?;
        d.set_item("node_count", s.node_count)?;
        d.set_item("total_lines", s.total_lines)?;
        d.set_item("canonical_hash", &s.canonical_hash)?;
        d.set_item("score", s.score)?;
        d.set_item("kind_seq", &s.kind_seq)?;
        d.set_item("token_seq", &s.token_seq)?;
        subtrees_list.append(d)?;
    }

    let seqs_list = PyList::empty(py);
    for seq in &payload.sequences {
        let d = PyDict::new(py);
        d.set_item("function_qn", &seq.function_qn)?;
        d.set_item("start_line", seq.start_line)?;
        d.set_item("end_line", seq.end_line)?;
        d.set_item("hashes", &seq.hashes)?;
        let ranges: Vec<Vec<usize>> = seq.line_ranges.iter().map(|r| vec![r[0], r[1]]).collect();
        d.set_item("line_ranges", ranges)?;
        d.set_item("kinds", &seq.kinds)?;
        seqs_list.append(d)?;
    }

    root.set_item("subtrees", subtrees_list)?;
    root.set_item("sequences", seqs_list)?;
    Ok(root)
}

#[cfg(feature = "python")]
fn clusters_to_pylist<'py>(
    py: Python<'py>,
    clusters: &[DupClusterOut],
) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    for c in clusters {
        let cd = PyDict::new(py);
        cd.set_item("kind", &c.kind)?;
        cd.set_item("score", c.score)?;
        cd.set_item("explanation", &c.explanation)?;
        let ml = PyList::empty(py);
        for m in &c.members {
            let md = PyDict::new(py);
            md.set_item("file", &m.file)?;
            md.set_item("symbol", &m.symbol)?;
            md.set_item("start_line", m.start_line)?;
            md.set_item("end_line", m.end_line)?;
            md.set_item("node_count", m.node_count)?;
            md.set_item("stmt_count", m.stmt_count)?;
            ml.append(md)?;
        }
        cd.set_item("members", ml)?;
        out.append(cd)?;
    }
    Ok(out)
}

/// Build duplicate payload (`{"subtrees": [...], "sequences": [...]}`) for a
/// single file using a single tree-sitter parse in Rust.
#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (file_path, content, mode="all"))]
pub fn build_duplicate_payload<'py>(
    py: Python<'py>,
    file_path: &str,
    content: &str,
    mode: &str,
) -> PyResult<Bound<'py, PyDict>> {
    let payload = py.detach(|| extract_file_duplicate_payload(file_path, content, mode));
    payload_to_pydict(py, &payload)
}

/// Build duplicate payloads for many `(file_path, content)` pairs in parallel.
#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (files, mode="all"))]
pub fn build_duplicate_payloads_batch<'py>(
    py: Python<'py>,
    files: Vec<(String, String)>,
    mode: &str,
) -> PyResult<Bound<'py, PyDict>> {
    let mode_owned = mode.to_string();
    let results: Vec<(String, FileDuplicatePayload)> = py.detach(|| {
        files
            .into_par_iter()
            .filter(|(p, _)| !language_for_path(p).is_empty())
            .map(|(path, content)| {
                let payload = extract_file_duplicate_payload(&path, &content, &mode_owned);
                (path, payload)
            })
            .collect()
    });
    let dict = PyDict::new(py);
    for (path, payload) in results {
        dict.set_item(path, payload_to_pydict(py, &payload)?)?;
    }
    Ok(dict)
}

/// Read files from disk and build duplicate payloads in parallel in Rust.
#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (file_paths, mode="all"))]
pub fn extract_duplicate_payloads_from_paths<'py>(
    py: Python<'py>,
    file_paths: Vec<String>,
    mode: &str,
) -> PyResult<Bound<'py, PyDict>> {
    let mode_owned = mode.to_string();
    let results: Vec<(String, FileDuplicatePayload)> = py.detach(|| {
        file_paths
            .into_par_iter()
            .filter(|p| !language_for_path(p).is_empty())
            .filter_map(|path| {
                let bytes = std::fs::read(&path).ok()?;
                let content = String::from_utf8_lossy(&bytes);
                let payload = extract_file_duplicate_payload(&path, &content, &mode_owned);
                Some((path, payload))
            })
            .collect()
    });
    let dict = PyDict::new(py);
    for (path, payload) in results {
        dict.set_item(path, payload_to_pydict(py, &payload)?)?;
    }
    Ok(dict)
}

/// `d[key]`, raising `KeyError` like Python when the key is absent.
///
/// Payloads reach the clustering entry points from `dup_cache` rows, which are
/// untrusted: a malformed row must surface as an ordinary exception, as it did
/// when clustering was Python, never as a panic.
#[cfg(feature = "python")]
fn required_item<'py>(d: &Bound<'py, PyDict>, key: &str) -> PyResult<Bound<'py, PyAny>> {
    d.get_item(key)?
        .ok_or_else(|| PyKeyError::new_err(key.to_string()))
}

/// Cluster exact duplicate subtrees in Rust (including all boilerplate heuristics).
///
/// `cached_subtrees` is a list of `(file_path, list[subtree_dict])` pairs.
/// Raises `KeyError` for a subtree without `start_line`, `end_line`,
/// `node_count` or `canonical_hash`, and `TypeError` for values of the wrong type.
#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (cached_subtrees, min_lines=3, cross_file=None))]
pub fn cluster_exact_duplicates<'py>(
    py: Python<'py>,
    cached_subtrees: &Bound<'py, PyList>,
    min_lines: usize,
    cross_file: Option<bool>,
) -> PyResult<Bound<'py, PyList>> {
    let mut files_payloads: Vec<(String, FileDuplicatePayload)> =
        Vec::with_capacity(cached_subtrees.len());
    for item in cached_subtrees.iter() {
        let (file_path, subtrees_obj): (String, Bound<'py, PyList>) = item.extract()?;
        let mut subtrees = Vec::with_capacity(subtrees_obj.len());
        for s_obj in subtrees_obj.iter() {
            let d = s_obj.cast::<PyDict>()?;
            let start_line: usize = required_item(d, "start_line")?.extract()?;
            let end_line: usize = required_item(d, "end_line")?.extract()?;
            let total_lines: usize = match d.get_item("total_lines")? {
                Some(v) => v.extract()?,
                None => end_line.saturating_sub(start_line).saturating_add(1),
            };
            let symbol: String = match d.get_item("symbol")? {
                Some(v) => v.extract()?,
                None => String::new(),
            };
            let root_kind: String = match d.get_item("root_kind")? {
                Some(v) => v.extract()?,
                None => String::new(),
            };
            let node_count: usize = required_item(d, "node_count")?.extract()?;
            let canonical_hash: String = required_item(d, "canonical_hash")?.extract()?;
            let score: f64 = match d.get_item("score")? {
                Some(v) => v.extract()?,
                None => 0.0,
            };
            let kind_seq: Vec<String> = match d.get_item("kind_seq")? {
                Some(v) => v.extract()?,
                None => Vec::new(),
            };
            let token_seq: Vec<String> = match d.get_item("token_seq")? {
                Some(v) => v.extract()?,
                None => Vec::new(),
            };
            subtrees.push(SubtreePayload {
                start_line,
                end_line,
                symbol,
                root_kind,
                node_count,
                total_lines,
                canonical_hash,
                score,
                kind_seq,
                token_seq,
            });
        }
        files_payloads.push((
            file_path,
            FileDuplicatePayload {
                subtrees,
                sequences: Vec::new(),
            },
        ));
    }

    let clusters =
        py.detach(|| cluster_exact_duplicates_rs(&files_payloads, min_lines, cross_file));
    clusters_to_pylist(py, &clusters)
}

/// Cluster contiguous statement-sequence duplicates in Rust using suffix-array LCP + DSU.
///
/// Raises `KeyError` for a sequence without `file`, `hashes`, `line_ranges` or
/// `kinds`, and `IndexError` when `line_ranges` has fewer entries than `hashes`
/// or an entry that is not a `[start, end]` pair.
#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (all_seqs, min_lines=3, cross_file=None))]
pub fn cluster_sequence_duplicates<'py>(
    py: Python<'py>,
    all_seqs: &Bound<'py, PyList>,
    min_lines: usize,
    cross_file: Option<bool>,
) -> PyResult<Bound<'py, PyList>> {
    let mut seqs: Vec<SeqInput> = Vec::with_capacity(all_seqs.len());
    for item in all_seqs.iter() {
        let d = item.cast::<PyDict>()?;
        let file: String = required_item(d, "file")?.extract()?;
        let function_qn: String = match d.get_item("function_qn")? {
            Some(v) => v.extract()?,
            None => String::new(),
        };
        let hashes: Vec<String> = required_item(d, "hashes")?.extract()?;
        let raw_ranges: Vec<Vec<usize>> = required_item(d, "line_ranges")?.extract()?;
        if raw_ranges.len() < hashes.len() {
            return Err(PyIndexError::new_err(format!(
                "line_ranges has {} entries for {} hashes in {file}",
                raw_ranges.len(),
                hashes.len()
            )));
        }
        let line_ranges: Vec<[usize; 2]> = raw_ranges
            .iter()
            .map(|r| match r.as_slice() {
                [start, end, ..] => Ok([*start, *end]),
                _ => Err(PyIndexError::new_err(format!(
                    "line_ranges entry is not a [start, end] pair in {file}"
                ))),
            })
            .collect::<PyResult<_>>()?;
        let kinds: Vec<String> = required_item(d, "kinds")?.extract()?;
        seqs.push(SeqInput {
            file,
            function_qn,
            hashes,
            line_ranges,
            kinds,
        });
    }

    let clusters = py.detach(|| cluster_sequence_duplicates_rs(&seqs, min_lines, cross_file));
    clusters_to_pylist(py, &clusters)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn blake2b128_matches_python_hashlib() {
        // hashlib.blake2b(b"", digest_size=16).hexdigest()
        let empty = Blake2b128::new().finalize_hex();
        assert_eq!(empty, "cae66941d9efbd404e4d88758ea67670");

        // hashlib.blake2b(b"abc", digest_size=16).hexdigest()
        let mut h = Blake2b128::new();
        h.update(b"abc");
        assert_eq!(h.finalize_hex(), "cf4ab791c62b8d2b2109c90275287816");

        // Multi-block (> 128 bytes): hashlib.blake2b(b"a" * 200, digest_size=16).hexdigest()
        let mut h2 = Blake2b128::new();
        h2.update(&[b'a'; 200]);
        assert_eq!(h2.finalize_hex(), "d63a46941ee0449fd1a7292005e08096");
    }

    #[test]
    fn duplicate_extraction_and_clustering_python() {
        let src_a = "\
def process_data(items):
    result = []
    for item in items:
        if item.is_valid():
            transformed = item.transform()
            result.append(transformed)
    return result
";
        let src_b = "\
def handle_records(records):
    output = []
    for record in records:
        if record.is_valid():
            converted = record.transform()
            output.append(converted)
    return output
";
        let pa = extract_file_duplicate_payload("a.py", src_a, "all");
        let pb = extract_file_duplicate_payload("b.py", src_b, "all");
        assert!(!pa.subtrees.is_empty());
        assert!(!pb.subtrees.is_empty());

        let exact = cluster_exact_duplicates_rs(
            &[("a.py".into(), pa.clone()), ("b.py".into(), pb.clone())],
            3,
            None,
        );
        assert!(!exact.is_empty(), "expected exact duplicate cluster");
        assert_eq!(exact[0].members.len(), 2);
    }

    #[test]
    fn file_duplicates_read_invalid_utf8_lossily() {
        // A stray Latin-1 byte must not make a file invisible: the PyO3 path
        // (`extract_duplicate_payloads_from_paths`) and the Python code before
        // it decode with replacement, and so must this entry point.
        let body = "\
    result = []
    for item in items:
        if item.is_valid():
            transformed = item.transform()
            result.append(transformed)
    return result
";
        let dir = std::env::temp_dir().join(format!("emend-dup-lossy-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let mut files = Vec::new();
        for name in ["a.py", "b.py"] {
            let mut bytes = b"# caf\xe9 \xff\n".to_vec();
            bytes.extend_from_slice(format!("def process_{}(items):\n{body}", &name[..1]).as_bytes());
            assert!(std::str::from_utf8(&bytes).is_err());
            let path = dir.join(name);
            std::fs::write(&path, bytes).unwrap();
            files.push(path.to_string_lossy().into_owned());
        }

        let clusters = find_duplicates_in_files_rs(&files, "all", 3, 0.0, 50);
        std::fs::remove_dir_all(&dir).ok();

        assert!(!clusters.is_empty(), "files with invalid UTF-8 were skipped");
        let mut members: Vec<&str> = clusters[0].members.iter().map(|m| m.file.as_str()).collect();
        members.sort_unstable();
        assert_eq!(members, files.iter().map(String::as_str).collect::<Vec<_>>());
    }

    #[test]
    fn sequence_clustering_separates_languages() {
        let seqs: Vec<SeqInput> = ["py", "ts", "rs"]
            .into_iter()
            .map(|ext| SeqInput {
                file: format!("file.{ext}"),
                function_qn: "compute".into(),
                hashes: vec!["a".into(); 4],
                line_ranges: (0..4).map(|n| [n, n]).collect(),
                kinds: vec!["statement".into(); 4],
            })
            .collect();
        assert!(cluster_sequence_duplicates_rs(&seqs, 1, None).is_empty());
    }
}
