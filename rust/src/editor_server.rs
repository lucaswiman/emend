//! Native pure-Rust JSON-RPC editor server & one-shot editor search.
//!
//! Replaces the Python `run_editor_server` / `editor_search` daemon for the
//! standalone Rust `emend` binary with instant startup and direct access to
//! `parse.db` (FTS5 symbols), `facts.db` (FactGraph), `refactor`, `duplicate`,
//! and `.emend/mappings.yaml`.

use std::io::{self, BufRead, Write};
use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use crate::duplicate::find_duplicates_in_files_rs;
use crate::editor_search::{
    filter_and_score_files_rs, normalize_partial_pattern_rs, search_symbols_db_rs,
};
use crate::fact_db::NativeFactDb;
use crate::refactor::{
    find_pattern_matches, rename_symbol_in_project_rs, replace_pattern_in_files_rs, MatchOutput,
};
use crate::rules_config::MappingsFileRs;
use crate::store::{
    cache_dir_for, collect_source_files_rs, find_project_root_rs, index_symbols_to_parse_db,
};
use crate::symbols::collect_symbols_from_source;

/// Stateful pure-Rust editor search & RPC engine.
pub struct NativeEditorEngine {
    pub project_root: PathBuf,
    parse_db_path: PathBuf,
    symbols_dirty: bool,
    facts_db: Option<NativeFactDb>,
    cached_files: Vec<String>,
}

impl NativeEditorEngine {
    pub fn new(project_root: PathBuf) -> Self {
        let root = find_project_root_rs(&project_root);
        let cache = cache_dir_for(&root);
        let parse_db_path = cache.join("parse.db");
        let cached_files = collect_source_files_rs(&root);
        Self {
            project_root: root,
            parse_db_path,
            symbols_dirty: false,
            facts_db: None,
            cached_files,
        }
    }

    pub(crate) fn invalidate_symbols(&mut self) {
        self.symbols_dirty = true;
    }

    fn ensure_parse_db(&mut self) -> Result<(), String> {
        if self.symbols_dirty || !self.parse_db_path.exists() {
            index_symbols_to_parse_db(&self.project_root, &[])?;
            self.symbols_dirty = false;
        }
        Ok(())
    }

    /// The fact database for the sources as they are now. A long-running
    /// server sees files change between requests, so freshness is checked on
    /// every request rather than once.
    fn ensure_facts(&mut self) -> Result<&mut NativeFactDb, String> {
        let db = NativeFactDb::open_or_build(&self.project_root)?;
        Ok(self.facts_db.insert(db))
    }

    pub fn reindex(&mut self) -> Result<Value, String> {
        self.cached_files = collect_source_files_rs(&self.project_root);
        let stats = index_symbols_to_parse_db(&self.project_root, &[])?;
        self.symbols_dirty = false;
        let facts_path = cache_dir_for(&self.project_root).join("facts.db");
        let (db, fact_files) = NativeFactDb::build_from_project(
            facts_path.to_str(),
            &self.project_root,
            &self.cached_files,
        )?;
        self.facts_db = Some(db);
        Ok(json!({
            "files_indexed": stats.files_indexed,
            "symbols_indexed": stats.symbols_indexed,
            "fts_rows": stats.fts_rows,
            "facts_files": fact_files,
        }))
    }

    pub fn status(&mut self) -> Value {
        let parse_exists = self.parse_db_path.exists();
        let facts_exists = cache_dir_for(&self.project_root).join("facts.db").exists();
        let sym_count = self
            .facts_db
            .as_mut()
            .and_then(|db| db.symbol_count().ok())
            .unwrap_or(0);
        json!({
            "project_root": self.project_root.to_string_lossy(),
            "parse_db_ready": parse_exists,
            "facts_db_ready": facts_exists,
            "files": self.cached_files.len(),
            "fact_symbols": sym_count,
            "backend": "rust",
        })
    }

    /// Unified search (auto-detects pattern / symbol / file mode).
    pub fn search(
        &mut self,
        query: &str,
        mode: Option<&str>,
        limit: usize,
        file_scope: Option<&str>,
    ) -> Result<Value, String> {
        let trimmed = query.trim();
        let chosen_mode = mode.unwrap_or_else(|| {
            if trimmed.contains('$') {
                "pattern"
            } else if trimmed.contains("::") {
                "selector"
            } else {
                "hybrid"
            }
        });

        match chosen_mode {
            "pattern" => {
                let (norm, _hints) = normalize_partial_pattern_rs(trimmed);
                let pat = norm.as_deref().unwrap_or(trimmed);
                let files = match file_scope {
                    Some(fp) => {
                        let file = self.project_root.join(fp);
                        if !file.is_file() {
                            return Err(format!("expected a single source file: {}", file.display()));
                        }
                        crate::store::collect_pattern_files(&file)?
                    }
                    None => crate::store::collect_pattern_files(&self.project_root)?,
                };
                let matches = find_pattern_matches(pat, &files, None, None, MatchOutput::Checked)?;
                let items: Vec<Value> = matches
                    .into_iter()
                    .take(limit)
                    .map(|m| {
                        json!({
                            "kind": "pattern",
                            "file_path": m.file,
                            "line": m.line,
                            "col": m.column,
                            "end_line": m.end_line,
                            "end_col": m.end_column,
                            "matched_text": m.matched_text,
                            "captures": m.captures,
                        })
                    })
                    .collect();
                Ok(json!({
                    "mode": "pattern",
                    "query": query,
                    "count": items.len(),
                    "items": items,
                }))
            }
            "file" | "files" => {
                let root_str = self.project_root.to_string_lossy().to_string();
                let scored = filter_and_score_files_rs(
                    &self.cached_files,
                    &root_str,
                    trimmed,
                    limit,
                    file_scope,
                );
                let items: Vec<Value> = scored
                    .into_iter()
                    .map(|h| {
                        json!({
                            "kind": "file",
                            "name": h.name,
                            "file_path": h.file_path,
                            "score": h.score,
                        })
                    })
                    .collect();
                Ok(json!({
                    "mode": "file",
                    "query": query,
                    "count": items.len(),
                    "items": items,
                }))
            }
            "symbol" | "symbols" => {
                self.ensure_parse_db()?;
                let hits = search_symbols_db_rs(
                    self.parse_db_path.to_str().unwrap_or(""),
                    trimmed,
                    limit,
                    file_scope,
                    None,
                )?;
                let items: Vec<Value> = hits
                    .into_iter()
                    .map(|h| {
                        json!({
                            "kind": h.kind,
                            "name": h.name,
                            "qualified_name": h.qualified_name,
                            "file_path": h.file_path,
                            "line": h.line,
                            "end_line": h.end_line,
                            "signature": h.signature,
                            "returns": h.returns,
                            "score": h.score,
                        })
                    })
                    .collect();
                Ok(json!({
                    "mode": "symbol",
                    "query": query,
                    "count": items.len(),
                    "items": items,
                }))
            }
            "hybrid" | "selector" => {
                // Hybrid: combine symbol FTS5 hits + fuzzy file hits
                self.ensure_parse_db()?;
                let mut items: Vec<(f64, Value)> = Vec::new();
                if let Ok(hits) = search_symbols_db_rs(
                    self.parse_db_path.to_str().unwrap_or(""),
                    trimmed,
                    limit,
                    file_scope,
                    None,
                ) {
                    for h in hits {
                        items.push((
                            h.score,
                            json!({
                                "kind": h.kind,
                                "name": h.name,
                                "qualified_name": h.qualified_name,
                                "file_path": h.file_path,
                                "line": h.line,
                                "end_line": h.end_line,
                                "signature": h.signature,
                                "returns": h.returns,
                                "score": h.score,
                            }),
                        ));
                    }
                }
                if file_scope.is_none() && !trimmed.is_empty() {
                    let root_str = self.project_root.to_string_lossy().to_string();
                    for h in filter_and_score_files_rs(
                        &self.cached_files,
                        &root_str,
                        trimmed,
                        limit / 2 + 5,
                        None,
                    ) {
                        items.push((
                            h.score * 0.9,
                            json!({
                                "kind": "file",
                                "name": h.name,
                                "file_path": h.file_path,
                                "score": h.score,
                            }),
                        ));
                    }
                }
                items.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
                let final_items: Vec<Value> = items.into_iter().take(limit).map(|(_, v)| v).collect();
                Ok(json!({
                    "mode": "hybrid",
                    "query": query,
                    "count": final_items.len(),
                    "items": final_items,
                }))
            }
            other => Err(format!(
                "unknown search mode {other:?} (supported: hybrid, pattern, symbol, file)"
            )),
        }
    }

    pub fn dispatch(&mut self, method: &str, params: &Value) -> Result<Value, String> {
        match method {
            "status" | "ping" => Ok(self.status()),
            "reindex" | "index" => self.reindex(),
            "search" => {
                let query = params.get("query").and_then(|v| v.as_str()).unwrap_or("");
                let mode = params.get("mode").and_then(|v| v.as_str());
                let limit = params
                    .get("limit")
                    .and_then(|v| v.as_u64())
                    .unwrap_or(50) as usize;
                let file_scope = params
                    .get("file")
                    .or_else(|| params.get("file_scope"))
                    .and_then(|v| v.as_str());
                self.search(query, mode, limit, file_scope)
            }
            "symbols" | "symbol_search" => {
                let query = params.get("query").and_then(|v| v.as_str()).unwrap_or("");
                let limit = params
                    .get("limit")
                    .and_then(|v| v.as_u64())
                    .unwrap_or(50) as usize;
                let file_scope = params.get("file").and_then(|v| v.as_str());
                self.search(query, Some("symbol"), limit, file_scope)
            }
            "pattern" => {
                let query = params
                    .get("pattern")
                    .or_else(|| params.get("query"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("");
                let limit = params
                    .get("limit")
                    .and_then(|v| v.as_u64())
                    .unwrap_or(200) as usize;
                let file_scope = params.get("file").and_then(|v| v.as_str());
                self.search(query, Some("pattern"), limit, file_scope)
            }
            "file_symbols" => {
                let file = params
                    .get("file")
                    .or_else(|| params.get("path"))
                    .and_then(|v| v.as_str())
                    .ok_or("missing 'file' parameter")?;
                let raw = Path::new(file);
                let resolved = if raw.is_relative() {
                    let under_root = self.project_root.join(raw);
                    if under_root.is_file() {
                        under_root
                    } else {
                        raw.to_path_buf()
                    }
                } else {
                    raw.to_path_buf()
                };
                let content = std::fs::read_to_string(&resolved).map_err(|e| e.to_string())?;
                let ext = resolved
                    .extension()
                    .and_then(|e| e.to_str())
                    .unwrap_or("py");
                let syms = collect_symbols_from_source(&content, usize::MAX, &None, ext);
                Ok(json!({ "file": file, "symbols": syms }))
            }
            "references" | "refs" => {
                let symbol = params
                    .get("symbol")
                    .or_else(|| params.get("qualified_name"))
                    .or_else(|| params.get("selector"))
                    .and_then(|v| v.as_str())
                    .ok_or("missing 'symbol' parameter")?;
                let root = self.project_root.clone();
                let db = self.ensure_facts()?;
                let qns = vec![db.resolve_selector_qn(&root, symbol)?];
                let mut refs = Vec::new();
                for qn in &qns {
                    for (sqn, fp, line, col, rk, fq, _blk) in
                        db.references(Some(qn), false, false, false, true)?
                    {
                        refs.push(json!({
                            "symbol_qn": sqn,
                            "file_path": fp,
                            "line": line,
                            "col": col,
                            "ref_kind": rk,
                            "func_qn": fq,
                        }));
                    }
                }
                Ok(json!({ "symbol": symbol, "qualified_names": qns, "items": refs }))
            }
            "callers" => {
                let symbol = params
                    .get("symbol")
                    .and_then(|v| v.as_str())
                    .ok_or("missing 'symbol' parameter")?;
                let max_depth = params.get("max_depth").and_then(|v| v.as_u64()).map(|n| n as usize);
                let root = self.project_root.clone();
                let db = self.ensure_facts()?;
                let qns = vec![db.resolve_selector_qn(&root, symbol)?];
                let mut all = Vec::new();
                for qn in &qns {
                    all.extend(db.transitive_callers(qn, max_depth)?);
                }
                all.sort();
                all.dedup();
                Ok(json!({ "symbol": symbol, "callers": all }))
            }
            "callees" => {
                let symbol = params
                    .get("symbol")
                    .and_then(|v| v.as_str())
                    .ok_or("missing 'symbol' parameter")?;
                let root = self.project_root.clone();
                let db = self.ensure_facts()?;
                let qns = vec![db.resolve_selector_qn(&root, symbol)?];
                let mut all = Vec::new();
                for qn in &qns {
                    all.extend(db.transitive_callees(qn)?);
                }
                all.sort();
                all.dedup();
                Ok(json!({ "symbol": symbol, "callees": all }))
            }
            "impact" => {
                let symbols: Vec<String> = params
                    .get("symbols")
                    .and_then(|v| v.as_array())
                    .map(|arr| {
                        arr.iter()
                            .filter_map(|x| x.as_str().map(str::to_string))
                            .collect()
                    })
                    .unwrap_or_default();
                let max_depth = params.get("max_depth").and_then(|v| v.as_u64()).unwrap_or(10) as usize;
                if symbols.is_empty() {
                    return Err("missing 'symbols' parameter".to_string());
                }
                let root = self.project_root.clone();
                let db = self.ensure_facts()?;
                let mut resolved = Vec::new();
                for s in &symbols {
                    resolved.push(db.resolve_selector_qn(&root, s)?);
                }
                let edges = db.impact_closure(&resolved, max_depth)?;
                Ok(json!({ "seeds": resolved, "edges": edges }))
            }
            "check_duplicates" | "dupes" => {
                let min_lines = params.get("min_lines").and_then(|v| v.as_u64()).unwrap_or(5) as usize;
                let min_score = params.get("min_score").and_then(|v| v.as_f64()).unwrap_or(0.0);
                let limit = params.get("limit").and_then(|v| v.as_u64()).unwrap_or(50) as usize;
                let mode = params.get("mode").and_then(|v| v.as_str()).unwrap_or("all");
                let clusters =
                    find_duplicates_in_files_rs(&self.cached_files, mode, min_lines, min_score, limit);
                Ok(json!({ "count": clusters.len(), "clusters": clusters }))
            }
            "replace_preview" | "replace_apply" => {
                let pattern = params
                    .get("pattern")
                    .and_then(|v| v.as_str())
                    .ok_or("missing 'pattern'")?;
                let replacement = params
                    .get("replacement")
                    .and_then(|v| v.as_str())
                    .ok_or("missing 'replacement'")?;
                let within = params.get("within").and_then(|v| v.as_str());
                let not_within = params.get("not_within").and_then(|v| v.as_str());
                let apply = method == "replace_apply"
                    || params.get("apply").and_then(|v| v.as_bool()).unwrap_or(false);
                let diffs = replace_pattern_in_files_rs(
                    pattern,
                    replacement,
                    &self.cached_files,
                    within,
                    not_within,
                    apply,
                )?;
                if apply && !diffs.is_empty() {
                    self.invalidate_symbols();
                }
                Ok(json!({ "applied": apply, "files": diffs }))
            }
            "rename_preview" | "rename_apply" => {
                let target_file = params
                    .get("file")
                    .and_then(|v| v.as_str())
                    .ok_or("missing 'file'")?;
                let old_name = params
                    .get("old_name")
                    .or_else(|| params.get("symbol"))
                    .and_then(|v| v.as_str())
                    .ok_or("missing 'old_name'")?;
                let new_name = params
                    .get("new_name")
                    .and_then(|v| v.as_str())
                    .ok_or("missing 'new_name'")?;
                let apply = method == "rename_apply"
                    || params.get("apply").and_then(|v| v.as_bool()).unwrap_or(false);
                let sym_path: Vec<String> = old_name.split('.').map(str::to_string).collect();
                let raw_target = Path::new(target_file);
                let resolved_target = if raw_target.is_relative() {
                    let under_root = self.project_root.join(raw_target);
                    if under_root.is_file() {
                        under_root
                    } else {
                        raw_target.to_path_buf()
                    }
                } else {
                    raw_target.to_path_buf()
                };
                let diffs = rename_symbol_in_project_rs(
                    &self.project_root,
                    &resolved_target,
                    &sym_path,
                    new_name,
                    apply,
                )?;
                if apply && !diffs.is_empty() {
                    self.invalidate_symbols();
                }
                Ok(json!({ "applied": apply, "files": diffs }))
            }
            "mapping_lookup" => {
                let query = params.get("query").and_then(|v| v.as_str()).unwrap_or("");
                let store = MappingsFileRs::load(&self.project_root)?;
                let items = store.lookup(query);
                Ok(json!({ "items": items }))
            }
            "mapping_search" => {
                let query = params.get("query").and_then(|v| v.as_str()).unwrap_or("");
                let store = MappingsFileRs::load(&self.project_root)?;
                let items = store.search(query);
                Ok(json!({ "items": items }))
            }
            other => Err(format!("unknown method: {other}")),
        }
    }
}

/// Run the newline-delimited JSON-RPC editor server on stdin/stdout.
pub fn run_editor_server_rs(project_root: &Path) -> Result<(), String> {
    let mut engine = NativeEditorEngine::new(project_root.to_path_buf());
    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut out = io::BufWriter::new(stdout.lock());

    let mut input = stdin.lock();
    let mut raw = Vec::new();
    loop {
        raw.clear();
        // Read bytes: `lines()` ends the loop on the first line that is not
        // valid UTF-8, which silently shut the server down.
        match input.read_until(b'\n', &mut raw) {
            Ok(0) | Err(_) => break,
            Ok(_) => {}
        }
        let parse_error = |message: String| {
            json!({
                "id": Value::Null,
                "error": { "code": -32700, "message": message }
            })
        };
        let line = match std::str::from_utf8(&raw) {
            Ok(text) => text,
            Err(_) => {
                let resp = parse_error("parse error: request is not valid UTF-8".to_string());
                let _ = writeln!(out, "{resp}");
                let _ = out.flush();
                continue;
            }
        };
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let req: Value = match serde_json::from_str(trimmed) {
            Ok(v) => v,
            Err(e) => {
                let resp = parse_error(format!("parse error: {e}"));
                let _ = writeln!(out, "{resp}");
                let _ = out.flush();
                continue;
            }
        };
        if !req.is_object() {
            let resp = json!({
                "id": Value::Null,
                "error": { "code": -32600, "message": "invalid request: expected a JSON object" }
            });
            let _ = writeln!(out, "{resp}");
            let _ = out.flush();
            continue;
        }
        let id = req.get("id").cloned().unwrap_or(Value::Null);
        let method = req.get("method").and_then(|v| v.as_str()).unwrap_or("");
        if method == "shutdown" || method == "exit" {
            let resp = json!({ "id": id, "result": { "ok": true } });
            let _ = writeln!(out, "{resp}");
            let _ = out.flush();
            break;
        }
        let params = req.get("params").cloned().unwrap_or_else(|| json!({}));
        let resp = match engine.dispatch(method, &params) {
            Ok(result) => json!({ "id": id, "result": result }),
            Err(msg) => json!({
                "id": id,
                "error": { "code": -32000, "message": msg }
            }),
        };
        if writeln!(out, "{resp}").is_err() || out.flush().is_err() {
            break;
        }
    }
    Ok(())
}
