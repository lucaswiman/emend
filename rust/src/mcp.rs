//! Native pure-Rust MCP (Model Context Protocol) JSON-RPC 2.0 stdio server.
//!
//! Exposes emend's core tools (`search`, `transform`, `references`, `analyze`,
//! `check`, `facts_query`, `mappings`) directly from the standalone Rust binary
//! with sub-millisecond dispatch and zero Python dependency.

use std::io::{self, BufRead, Write};
use std::path::Path;

use rustc_hash::FxHashMap;
use serde_json::{json, Value};

use crate::duplicate::find_duplicates_in_files_rs;
use crate::editor_server::NativeEditorEngine;
use crate::fact_db::NativeFactDb;
use crate::refactor::{
    find_pattern_in_files_rs, rename_symbol_in_project_rs, replace_pattern_in_files_rs,
};
use crate::rules_config::{load_rules_doc_rs, path_matches_glob_rs, MappingsFileRs};
use crate::store::{collect_source_files_rs, find_project_root_rs};

/// Return the MCP `tools/list` schema array for emend's native tools.
pub fn mcp_tools_schema() -> Value {
    json!([
        {
            "name": "search",
            "description": "Search symbols, files, or structural code patterns across the project.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": { "type": "string", "description": "Pattern (with $METAVARS), symbol name, or file query." },
                    "mode": { "type": "string", "enum": ["hybrid", "pattern", "symbol", "file"] },
                    "file": { "type": "string", "description": "Optional single file path to scope search." },
                    "limit": { "type": "integer", "default": 50 }
                },
                "required": ["query"]
            }
        },
        {
            "name": "transform",
            "description": "Run structural pattern replacement or scope-aware symbol rename (dry-run by default).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "operation": { "type": "string", "enum": ["replace", "rename"] },
                    "pattern": { "type": "string" },
                    "replacement": { "type": "string" },
                    "file": { "type": "string" },
                    "old_name": { "type": "string" },
                    "new_name": { "type": "string" },
                    "within": { "type": "string" },
                    "not_within": { "type": "string" },
                    "apply": { "type": "boolean", "default": false }
                },
                "required": ["operation"]
            }
        },
        {
            "name": "references",
            "description": "Find references, callers, or callees of a symbol via the FactGraph.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "symbol": { "type": "string" },
                    "mode": { "type": "string", "enum": ["refs", "callers", "callees"], "default": "refs" },
                    "writes_only": { "type": "boolean", "default": false },
                    "reads_only": { "type": "boolean", "default": false },
                    "calls_only": { "type": "boolean", "default": false },
                    "max_depth": { "type": "integer" }
                },
                "required": ["symbol"]
            }
        },
        {
            "name": "analyze",
            "description": "Run static analyses: deadcode, dupes, graph, impact, or cfg.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mode": { "type": "string", "enum": ["deadcode", "dupes", "graph", "impact", "cfg"] },
                    "path": { "type": "string" },
                    "symbols": { "type": "array", "items": { "type": "string" } },
                    "min_lines": { "type": "integer", "default": 5 },
                    "limit": { "type": "integer", "default": 50 }
                },
                "required": ["mode"]
            }
        },
        {
            "name": "check",
            "description": "Run declarative lint/policy rules from .emend/rules.yaml.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "config": { "type": "string" },
                    "rule": { "type": "string" },
                    "fix": { "type": "boolean", "default": false }
                }
            }
        },
        {
            "name": "facts_query",
            "description": "Execute a read-only CozoScript/Datalog query against the project FactGraph.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": { "type": "string" }
                },
                "required": ["query"]
            }
        },
        {
            "name": "mappings",
            "description": "Look up or search cross-repo identifier/module mappings in .emend/mappings.yaml.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": { "type": "string", "enum": ["lookup", "search", "list_modules"], "default": "search" },
                    "query": { "type": "string", "default": "" }
                }
            }
        }
    ])
}

fn dispatch_tool_call(
    engine: &mut NativeEditorEngine,
    name: &str,
    args: &Value,
) -> Result<Value, String> {
    let root = engine.project_root.clone();
    match name {
        "search" => engine.dispatch("search", args),
        "transform" => {
            let op = args
                .get("operation")
                .and_then(|v| v.as_str())
                .ok_or("missing 'operation'")?;
            let apply = args.get("apply").and_then(|v| v.as_bool()).unwrap_or(false);
            let files = collect_source_files_rs(&root);
            match op {
                "replace" => {
                    let pat = args
                        .get("pattern")
                        .and_then(|v| v.as_str())
                        .ok_or("missing 'pattern'")?;
                    let repl = args
                        .get("replacement")
                        .and_then(|v| v.as_str())
                        .ok_or("missing 'replacement'")?;
                    let within = args.get("within").and_then(|v| v.as_str());
                    let not_within = args.get("not_within").and_then(|v| v.as_str());
                    let target_files = match args.get("file").and_then(|v| v.as_str()) {
                        Some(f) => vec![f.to_string()],
                        None => files,
                    };
                    let diffs = replace_pattern_in_files_rs(
                        pat,
                        repl,
                        &target_files,
                        within,
                        not_within,
                        apply,
                    )?;
                    Ok(json!({ "applied": apply, "files": diffs }))
                }
                "rename" => {
                    let target_file = args
                        .get("file")
                        .and_then(|v| v.as_str())
                        .ok_or("missing 'file'")?;
                    let old_name = args
                        .get("old_name")
                        .and_then(|v| v.as_str())
                        .ok_or("missing 'old_name'")?;
                    let new_name = args
                        .get("new_name")
                        .and_then(|v| v.as_str())
                        .ok_or("missing 'new_name'")?;
                    let sym_path: Vec<String> = old_name.split('.').map(str::to_string).collect();
                    let diffs = rename_symbol_in_project_rs(
                        &root,
                        Path::new(target_file),
                        &sym_path,
                        new_name,
                        apply,
                    )?;
                    Ok(json!({ "applied": apply, "files": diffs }))
                }
                other => Err(format!("unknown transform operation: {other}")),
            }
        }
        "references" => {
            let mode = args.get("mode").and_then(|v| v.as_str()).unwrap_or("refs");
            match mode {
                "callers" => engine.dispatch("callers", args),
                "callees" => engine.dispatch("callees", args),
                _ => {
                    let symbol = args
                        .get("symbol")
                        .and_then(|v| v.as_str())
                        .ok_or("missing 'symbol'")?;
                    let writes = args.get("writes_only").and_then(|v| v.as_bool()).unwrap_or(false);
                    let reads = args.get("reads_only").and_then(|v| v.as_bool()).unwrap_or(false);
                    let calls = args.get("calls_only").and_then(|v| v.as_bool()).unwrap_or(false);
                    let mut db = NativeFactDb::open_or_build(&root)?;
                    let qns = vec![db.resolve_selector_qn(&root, symbol)?];
                    let mut out = Vec::new();
                    for qn in &qns {
                        for (sqn, fp, line, col, rk, fq, _blk) in
                            db.references(Some(qn), writes, reads, calls, true)?
                        {
                            out.push(json!({
                                "symbol_qn": sqn,
                                "file_path": fp,
                                "line": line,
                                "col": col,
                                "ref_kind": rk,
                                "func_qn": fq,
                            }));
                        }
                    }
                    Ok(json!({ "symbol": symbol, "items": out }))
                }
            }
        }
        "analyze" => {
            let mode = args
                .get("mode")
                .and_then(|v| v.as_str())
                .ok_or("missing 'mode'")?;
            match mode {
                "deadcode" => {
                    let mut db = NativeFactDb::open_or_build(&root)?;
                    let (dead, unreach) = db.dead_code(None, false, &[], &[], &[])?;
                    let items: Vec<Value> = dead
                        .into_iter()
                        .map(|(fp, name, qn, kind, line, end_line, parent, _decs)| {
                            json!({
                                "file_path": fp,
                                "name": name,
                                "qualified_name": qn,
                                "kind": kind,
                                "line": line,
                                "end_line": end_line,
                                "parent": parent,
                            })
                        })
                        .collect();
                    Ok(json!({
                        "dead_symbols": items,
                        "unreachable_blocks": unreach.len(),
                    }))
                }
                "dupes" => {
                    let min_lines = args.get("min_lines").and_then(|v| v.as_u64()).unwrap_or(5) as usize;
                    let limit = args.get("limit").and_then(|v| v.as_u64()).unwrap_or(50) as usize;
                    let files = match args.get("path").and_then(|v| v.as_str()) {
                        Some(p) => crate::store::collect_target_files_rs(Path::new(p), &[]),
                        None => collect_source_files_rs(&root),
                    };
                    let clusters = find_duplicates_in_files_rs(&files, "all", min_lines, 0.0, limit);
                    Ok(json!({ "count": clusters.len(), "clusters": clusters }))
                }
                "graph" => {
                    let mut db = NativeFactDb::open_or_build(&root)?;
                    let fp = args.get("path").and_then(|v| v.as_str());
                    let edges = db.graph_edges(fp)?;
                    Ok(json!({ "edge_count": edges.len(), "edges": edges }))
                }
                "impact" => engine.dispatch("impact", args),
                "cfg" => {
                    let path = args
                        .get("path")
                        .and_then(|v| v.as_str())
                        .ok_or("missing 'path' for cfg")?;
                    let content = std::fs::read_to_string(path).map_err(|e| e.to_string())?;
                    let ext = Path::new(path)
                        .extension()
                        .and_then(|e| e.to_str())
                        .unwrap_or("py");
                    let cfgs = crate::cfg::build_cfgs_for_source(&content, ext);
                    let out: Vec<Value> = cfgs
                        .iter()
                        .map(|c| {
                            json!({
                                "func_name": c.func_name,
                                "blocks": c.blocks.len(),
                                "edges": c.edges.len(),
                                "unreachable_blocks": c.unreachable_blocks(),
                            })
                        })
                        .collect();
                    Ok(json!({ "file": path, "cfgs": out }))
                }
                other => Err(format!("unknown analyze mode: {other}")),
            }
        }
        "check" => {
            let cfg_path = match args.get("config").and_then(|v| v.as_str()) {
                Some(p) => Path::new(p).to_path_buf(),
                None => root.join(".emend").join("rules.yaml"),
            };
            let doc = load_rules_doc_rs(&cfg_path)?;
            // This tool evaluates pattern rules only. Anything else in the
            // document would go unreported, so say so instead of "0 violations".
            let mut unsupported = doc.unsupported_rules.clone();
            unsupported.extend(doc.unsupported_policies.iter().cloned());
            unsupported.extend(doc.flows.iter().map(|r| format!("rules.{} (flow rule)", r.name)));
            unsupported.extend(doc.datalog.iter().map(|r| format!("rules.{} (datalog rule)", r.name)));
            if doc.deadcode.is_some() {
                unsupported.push("deadcode".to_string());
            }
            if doc.duplicates.is_some() {
                unsupported.push("duplicate-code".to_string());
            }
            if !unsupported.is_empty() {
                return Err(format!(
                    "the native MCP check tool evaluates pattern rules only; {} also configures: {}",
                    cfg_path.display(),
                    unsupported.join(", ")
                ));
            }
            let filter_rule = args.get("rule").and_then(|v| v.as_str());
            let files = collect_source_files_rs(&root);
            let root_str = root.to_string_lossy().to_string();
            let mut violations = Vec::new();
            for rule in &doc.patterns {
                if filter_rule.is_some_and(|want| rule.name != want) {
                    continue;
                }
                let matching_files: Vec<String> = files
                    .iter()
                    .filter(|f| {
                        let ext = Path::new(f.as_str())
                            .extension()
                            .and_then(|e| e.to_str())
                            .unwrap_or("");
                        let language = crate::scope::config_for_ext(ext).language.name.as_str();
                        (rule.languages.is_empty() || rule.languages.iter().any(|l| l == language))
                            && (rule.files.is_empty()
                                || rule
                                    .files
                                    .iter()
                                    .any(|g| path_matches_glob_rs(f, g, Some(&root_str))))
                    })
                    .cloned()
                    .collect();
                let hits = find_pattern_in_files_rs(
                    &rule.find,
                    &matching_files,
                    rule.inside.as_deref(),
                    rule.not_inside.as_deref(),
                )
                .map_err(|e| format!("rule {}: {e}", rule.name))?;
                for h in hits {
                    violations.push(json!({
                        "rule": rule.name,
                        "kind": "match",
                        "severity": rule.severity,
                        "message": rule.message,
                        "file": h.file,
                        "line": h.line,
                        "col": h.column,
                        "matched_text": h.matched_text,
                    }));
                }
            }
            Ok(json!({ "count": violations.len(), "violations": violations }))
        }
        "facts_query" => {
            let query = args
                .get("query")
                .and_then(|v| v.as_str())
                .ok_or("missing 'query'")?;
            let mut db = NativeFactDb::open_or_build(&root)?;
            let res = db.run_datalog(query, &FxHashMap::default())?;
            let rows: Vec<Vec<Value>> = res
                .rows
                .iter()
                .map(|r| r.iter().map(|c| c.to_json()).collect())
                .collect();
            Ok(json!({ "headers": res.headers, "rows": rows }))
        }
        "mappings" => {
            let action = args.get("action").and_then(|v| v.as_str()).unwrap_or("search");
            let query = args.get("query").and_then(|v| v.as_str()).unwrap_or("");
            let store = MappingsFileRs::load(&root)?;
            match action {
                "lookup" => Ok(json!({ "items": store.lookup(query) })),
                "list_modules" => Ok(json!({ "modules": store.module_mappings() })),
                "search" => Ok(json!({ "items": store.search(query) })),
                other => Err(format!("unknown mappings action: {other}")),
            }
        }
        other => Err(format!("unknown MCP tool: {other}")),
    }
}

/// Run the MCP JSON-RPC 2.0 server over stdin/stdout (newline-delimited JSON).
pub fn run_mcp_server_rs(project_root: &Path) -> Result<(), String> {
    let root = find_project_root_rs(project_root);
    let mut engine = NativeEditorEngine::new(root);
    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut out = io::BufWriter::new(stdout.lock());

    for line_res in stdin.lock().lines() {
        let line = match line_res {
            Ok(l) => l,
            Err(_) => break,
        };
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let req: Value = match serde_json::from_str(trimmed) {
            Ok(v) => v,
            Err(e) => {
                let resp = json!({
                    "jsonrpc": "2.0",
                    "id": Value::Null,
                    "error": { "code": -32700, "message": format!("parse error: {e}") }
                });
                let _ = writeln!(out, "{resp}");
                let _ = out.flush();
                continue;
            }
        };
        let id = req.get("id").cloned();
        let method = req.get("method").and_then(|v| v.as_str()).unwrap_or("");
        let params = req.get("params").cloned().unwrap_or_else(|| json!({}));

        // JSON-RPC notifications (no `id`) receive no response.
        if id.is_none() || method.starts_with("notifications/") {
            continue;
        }
        let id = id.unwrap();

        let resp = match method {
            "initialize" => json!({
                "jsonrpc": "2.0",
                "id": id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": { "tools": {} },
                    "serverInfo": {
                        "name": "emend",
                        "version": env!("CARGO_PKG_VERSION"),
                    }
                }
            }),
            "ping" => json!({ "jsonrpc": "2.0", "id": id, "result": {} }),
            "tools/list" => json!({
                "jsonrpc": "2.0",
                "id": id,
                "result": { "tools": mcp_tools_schema() }
            }),
            "tools/call" => {
                let tool_name = params.get("name").and_then(|v| v.as_str()).unwrap_or("");
                let args = params
                    .get("arguments")
                    .cloned()
                    .unwrap_or_else(|| json!({}));
                match dispatch_tool_call(&mut engine, tool_name, &args) {
                    Ok(val) => json!({
                        "jsonrpc": "2.0",
                        "id": id,
                        "result": {
                            "content": [{
                                "type": "text",
                                "text": serde_json::to_string_pretty(&val).unwrap_or_default(),
                            }],
                            "isError": false
                        }
                    }),
                    Err(msg) => json!({
                        "jsonrpc": "2.0",
                        "id": id,
                        "result": {
                            "content": [{ "type": "text", "text": msg }],
                            "isError": true
                        }
                    }),
                }
            }
            other => json!({
                "jsonrpc": "2.0",
                "id": id,
                "error": { "code": -32601, "message": format!("method not found: {other}") }
            }),
        };

        if writeln!(out, "{resp}").is_err() || out.flush().is_err() {
            break;
        }
    }
    Ok(())
}
