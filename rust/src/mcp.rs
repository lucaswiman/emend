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
    find_pattern_matches, rename_symbol_in_project_rs, replace_matches, MatchOutput,
};
use crate::rules_config::{load_rules_doc_rs, path_matches_glob_rs, MappingsFileRs};
use crate::store::{collect_pattern_files, collect_source_files_rs, find_project_root_rs, source_language};

/// Return the MCP `tools/list` schema array for emend's native tools.
pub fn mcp_tools_schema() -> Value {
    json!([
        {
            "name": "search",
            "description": "Search symbols, files, or structural code patterns across the project.",
            "inputSchema": {
                "type": "object",
                "additionalProperties": false,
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
            "description": "Edit code: pattern replace, component edit/add/remove, or scope-aware rename. Dry-run unless apply is true. Argument names are those of the Python server's transform tool; operations and options the native binary does not implement are rejected.",
            "inputSchema": {
                "type": "object",
                "additionalProperties": false,
                "properties": {
                    "operation": { "type": "string", "enum": ["replace", "edit", "add", "remove", "rename", "move"], "description": "replace, edit, add, remove, rename (move is not implemented natively)." },
                    "apply": { "type": "boolean", "default": false, "description": "Write changes to disk. Default is dry-run." },
                    "selector": { "type": "string", "description": "Symbol selector (file.py::Symbol[component]) for edit/add/remove/rename." },
                    "value": { "type": "string", "description": "New component value for edit/add." },
                    "before": { "type": "string", "description": "Not implemented natively." },
                    "after": { "type": "string", "description": "Not implemented natively." },
                    "at": { "type": "integer", "description": "Not implemented natively." },
                    "pattern": { "type": "string", "description": "Code pattern for replace." },
                    "replacement": { "type": "string", "description": "Replacement pattern for replace." },
                    "path": { "type": "string", "description": "File or single-language directory for replace. Use . for the project." },
                    "destination": { "type": "string", "description": "Not implemented natively (move)." },
                    "to": { "type": "string", "description": "New name for rename." },
                    "where": { "type": "string", "description": "Not implemented natively." },
                    "docs": { "type": "boolean", "default": false, "description": "Not implemented natively." },
                    "no_hierarchy": { "type": "boolean", "default": false, "description": "Not implemented natively." },
                    "unsure": { "type": "boolean", "default": false, "description": "Not implemented natively." },
                    "copy_only": { "type": "boolean", "default": false, "description": "Not implemented natively." },
                    "dedent": { "type": "boolean", "default": false, "description": "Not implemented natively." },
                    "no_update_imports": { "type": "boolean", "default": false, "description": "Not implemented natively." },
                    "project": { "type": "string", "description": "Project root for rename (defaults to the server's project)." }
                },
                "required": ["operation"]
            }
        },
        {
            "name": "references",
            "description": "Find references, callers, or callees of a symbol via the FactGraph.",
            "inputSchema": {
                "type": "object",
                "additionalProperties": false,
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
                "additionalProperties": false,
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
            "description": "Check pattern rules from .emend/rules.yaml. Other rule kinds are unsupported.",
            "inputSchema": {
                "type": "object",
                "additionalProperties": false,
                "properties": {
                    "config": { "type": "string" },
                    "rule": { "type": "string" }
                }
            }
        },
        {
            "name": "facts_query",
            "description": "Execute a read-only CozoScript/Datalog query against the project FactGraph.",
            "inputSchema": {
                "type": "object",
                "additionalProperties": false,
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
                "additionalProperties": false,
                "properties": {
                    "action": { "type": "string", "enum": ["lookup", "search", "list_modules"], "default": "search" },
                    "query": { "type": "string", "default": "" }
                }
            }
        }
    ])
}

/// Check `args` against a tool's input schema: every argument must be one
/// the tool declares and have the declared JSON type, and required ones must
/// be present. An argument the tool does not know is an error rather than
/// something to ignore: a caller that passes `path` expects it to matter.
fn validate_tool_args(name: &str, args: &Value) -> Result<(), String> {
    let schema = mcp_tools_schema();
    let tool = schema
        .as_array()
        .and_then(|tools| tools.iter().find(|t| t["name"] == name))
        .ok_or_else(|| format!("unknown MCP tool: {name}"))?;
    let properties = tool["inputSchema"]["properties"].as_object();
    let Some(given) = args.as_object() else {
        return Err(format!("arguments for {name} must be an object"));
    };
    let mut unknown: Vec<&str> = Vec::new();
    for (key, value) in given {
        let Some(property) = properties.and_then(|p| p.get(key)) else {
            unknown.push(key);
            continue;
        };
        let ok = match property["type"].as_str() {
            Some("string") => value.is_string(),
            Some("boolean") => value.is_boolean(),
            Some("integer") => {
                if matches!(key.as_str(), "limit" | "min_lines" | "max_depth") {
                    value.as_u64().is_some()
                } else {
                    value.is_i64() || value.is_u64()
                }
            }
            Some("array") => value.as_array().is_some_and(|arr| {
                property["items"]["type"].as_str() != Some("string")
                    || arr.iter().all(|v| v.is_string())
            }),
            _ => true,
        };
        if !ok {
            return Err(format!(
                "argument '{key}' of {name} must be {}",
                property["type"].as_str().unwrap_or("of the declared type")
            ));
        }
        if matches!(key.as_str(), "path" | "project" | "file" | "pattern" | "to")
            && value.as_str().is_some_and(|s| s.trim().is_empty())
        {
            return Err(format!("argument '{key}' of {name} cannot be blank"));
        }
        if let (Some(allowed), Some(text)) = (property["enum"].as_array(), value.as_str()) {
            if !allowed.iter().any(|a| a == text) {
                return Err(format!("argument '{key}' of {name}: unknown value {text:?}"));
            }
        }
    }
    if !unknown.is_empty() {
        let mut known: Vec<&str> = properties
            .map(|p| p.keys().map(String::as_str).collect())
            .unwrap_or_default();
        known.sort_unstable();
        return Err(format!(
            "unknown argument(s) for {name}: {} (accepted: {})",
            unknown.join(", "),
            known.join(", ")
        ));
    }
    for required in tool["inputSchema"]["required"].as_array().into_iter().flatten() {
        let key = required.as_str().unwrap_or("");
        if given.get(key).is_none_or(Value::is_null) {
            return Err(format!("missing '{key}'"));
        }
    }
    Ok(())
}

/// A path argument, taken relative to the project root unless absolute.
fn project_path(root: &Path, path: &str) -> std::path::PathBuf {
    let p = Path::new(path);
    if p.is_absolute() {
        p.to_path_buf()
    } else {
        root.join(p)
    }
}

fn source_path(root: &Path, path: &str) -> Result<std::path::PathBuf, String> {
    let file = project_path(root, path);
    if !file.is_file() || source_language(&file).is_none() {
        return Err(format!("expected a supported source file: {}", file.display()));
    }
    Ok(file)
}

fn check_options(args: &Value, operation: &str, fields: &[&str]) -> Result<(), String> {
    for (key, value) in args.as_object().into_iter().flatten() {
        if !fields.contains(&key.as_str()) && value.as_bool() != Some(false) {
            return Err(format!("native {operation} does not implement '{key}'"));
        }
    }
    Ok(())
}

/// `transform`, with the Python server's argument names.
fn transform_tool(root: &Path, args: &Value) -> Result<Value, String> {
    let text = |key: &str| args.get(key).and_then(|v| v.as_str());
    let flag = |key: &str| args.get(key).and_then(|v| v.as_bool()).unwrap_or(false);
    let op = text("operation").ok_or("missing 'operation'")?;
    let apply = flag("apply");

    // Arguments each operation implements here. Anything else that is set
    // would change the Python server's result, so it is refused, not dropped.
    let implemented: &[&str] = match op {
        "replace" => &["operation", "apply", "pattern", "replacement", "path"],
        "edit" | "add" => &["operation", "apply", "selector", "value"],
        "remove" => &["operation", "apply", "selector"],
        "rename" => &["operation", "apply", "selector", "to", "project"],
        "move" => {
            return Err("transform operation 'move' is not implemented by the native binary".to_string())
        }
        other => return Err(format!("unknown transform operation: {other}")),
    };
    check_options(args, op, implemented)?;

    let selector_edit = |edit: crate::refactor::SelectorEdit<'_>| -> Result<Value, String> {
        let selector = text("selector").ok_or("missing 'selector'")?;
        let mut sel = crate::syntax::parse_extended_selector_rs(selector)?;
        let file = source_path(root, &sel.file_path)?;
        sel.file_path = file.to_string_lossy().into_owned();
        let content = std::fs::read_to_string(&file)
            .map_err(|e| format!("failed to read {}: {e}", file.display()))?;
        let ext = file.extension().and_then(|e| e.to_str()).unwrap_or("py");
        let updated = crate::refactor::edit_selector_rs(&content, &sel, ext, edit)?;
        let diff = crate::refactor::unified_diff_rs(&sel.file_path, &content, &updated);
        if apply && updated != content {
            crate::refactor::save_edit(&file, &content, &updated)?;
        }
        Ok(json!({ "applied": apply, "files": [{ "file": sel.file_path, "diff": diff }] }))
    };

    match op {
        "replace" => {
            let pattern = text("pattern").ok_or("missing 'pattern'")?;
            let replacement = text("replacement").ok_or("missing 'replacement'")?;
            // No implicit "whole project": the caller names what to rewrite.
            let path = text("path").ok_or("missing 'path' (file or directory to replace in)")?;
            let target = project_path(root, path);
            if !target.exists() {
                return Err(format!(
                    "path {} does not exist (glob paths are not implemented by the native binary)",
                    target.display()
                ));
            }
            let files = collect_pattern_files(&target)?;
            let Some(first) = files.first() else {
                return Err(format!("no source files under {}", target.display()));
            };
            let language = source_language(Path::new(first));
            if files.iter().any(|file| source_language(Path::new(file)) != language) {
                return Err("Mixed languages. Choose a file or single-language directory.".into());
            }
            let matches = find_pattern_matches(pattern, &files, None, None, MatchOutput::Checked)?;
            let diffs = replace_matches(matches, replacement, apply, true)?;
            Ok(json!({ "applied": apply, "files": diffs }))
        }
        "edit" => selector_edit(crate::refactor::SelectorEdit::Set(
            text("value").ok_or("missing 'value'")?,
        )),
        "add" => selector_edit(crate::refactor::SelectorEdit::Add(
            text("value").ok_or("missing 'value'")?,
        )),
        "remove" => selector_edit(crate::refactor::SelectorEdit::Remove),
        _ => {
            let selector = text("selector").ok_or("missing 'selector'")?;
            let new_name = text("to").ok_or("missing 'to'")?;
            let sel = crate::syntax::parse_extended_selector_rs(selector)?;
            if sel.component.is_some() {
                return Err("rename takes a symbol selector without a [component]".to_string());
            }
            let rename_root = match text("project") {
                Some(project) => find_project_root_rs(&project_path(root, project)),
                None => root.to_path_buf(),
            };
            let diffs = rename_symbol_in_project_rs(
                &rename_root,
                &source_path(&rename_root, &sel.file_path)?,
                &sel.symbol_path,
                new_name,
                apply,
            )?;
            Ok(json!({ "applied": apply, "files": diffs }))
        }
    }
}

fn dispatch_tool_call(
    engine: &mut NativeEditorEngine,
    name: &str,
    args: &Value,
) -> Result<Value, String> {
    validate_tool_args(name, args)?;
    let root = engine.project_root.clone();
    match name {
        "search" => {
            let mut search = args.clone();
            if let Some(path) = args["file"].as_str() {
                search["file"] = json!(source_path(&root, path)?);
            }
            engine.dispatch("search", &search)
        }
        "transform" => {
            let result = transform_tool(&root, args)?;
            if result["applied"] == true {
                engine.invalidate_symbols();
            }
            Ok(result)
        }
        "references" => {
            let mode = args.get("mode").and_then(|v| v.as_str()).unwrap_or("refs");
            check_options(args, mode, match mode {
                "callers" => &["mode", "symbol", "max_depth"],
                "callees" => &["mode", "symbol"],
                _ => &["mode", "symbol", "writes_only", "reads_only", "calls_only"],
            })?;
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
            check_options(args, mode, match mode {
                "dupes" => &["mode", "path", "min_lines", "limit"],
                "graph" | "cfg" => &["mode", "path"],
                "impact" => &["mode", "symbols"],
                _ => &["mode"],
            })?;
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
                        Some(p) => crate::store::collect_target_files_rs(&project_path(&root, p), &[]),
                        None => collect_source_files_rs(&root),
                    };
                    let clusters = find_duplicates_in_files_rs(&files, "all", min_lines, 0.0, limit);
                    Ok(json!({ "count": clusters.len(), "clusters": clusters }))
                }
                "graph" => {
                    let mut db = NativeFactDb::open_or_build(&root)?;
                    // File ids in the fact database are relative to the project.
                    let file = args["path"].as_str().map(|path| {
                        let file = source_path(&root, path)?;
                        file.strip_prefix(&root)
                            .map(|p| p.to_string_lossy().into_owned())
                            .map_err(|_| format!("path outside project: {path}"))
                    }).transpose()?;
                    let edges = db.graph_edges(file.as_deref())?;
                    Ok(json!({ "edge_count": edges.len(), "edges": edges }))
                }
                "impact" => engine.dispatch("impact", args),
                "cfg" => {
                    let path = args
                        .get("path")
                        .and_then(|v| v.as_str())
                        .ok_or("missing 'path' for cfg")?;
                    let full_path = source_path(&root, path)?;
                    let content = std::fs::read_to_string(&full_path).map_err(|e| e.to_string())?;
                    let ext = full_path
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
                Some(p) => project_path(&root, p),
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
            if let Some(want) = filter_rule {
                if !doc.patterns.iter().any(|rule| rule.name == want) {
                    return Err(format!("unknown rule '{want}' in {}", cfg_path.display()));
                }
            }
            let files = collect_pattern_files(&root)?;
            let root_str = root.to_string_lossy().to_string();
            let mut violations = Vec::new();
            for rule in &doc.patterns {
                if filter_rule.is_some_and(|want| rule.name != want) {
                    continue;
                }
                let matching_files: Vec<String> = files
                    .iter()
                    .filter(|f| {
                        (rule.languages.is_empty()
                            || source_language(Path::new(f)).is_some_and(|lang| {
                                rule.languages.iter().any(|l| l == lang)
                            }))
                            && (rule.files.is_empty()
                                || rule
                                    .files
                                    .iter()
                                    .any(|g| path_matches_glob_rs(f, g, Some(&root_str))))
                    })
                    .cloned()
                    .collect();
                let hits = find_pattern_matches(
                    &rule.find,
                    &matching_files,
                    rule.inside.as_deref(),
                    rule.not_inside.as_deref(),
                    MatchOutput::Checked,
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
            let mut noqa_files = std::collections::BTreeSet::new();
            for v in &violations {
                if let Some(f) = v["file"].as_str() {
                    let path = project_path(&root, f);
                    if std::fs::read_to_string(&path)
                        .is_ok_and(|text| text.to_ascii_lowercase().contains("noqa"))
                    {
                        noqa_files.insert(f.to_string());
                    }
                }
            }
            if !noqa_files.is_empty() {
                return Err(format!(
                    "the native MCP check tool does not evaluate `noqa` suppression comments found in: {}",
                    noqa_files.into_iter().collect::<Vec<_>>().join(", ")
                ));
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
                "list_modules" => {
                    check_options(args, action, &["action"])?;
                    Ok(json!({ "modules": store.module_mappings() }))
                }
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
    engine.invalidate_symbols();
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
                "jsonrpc": "2.0",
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
            // Batches are not implemented; say so rather than staying silent.
            let resp = json!({
                "jsonrpc": "2.0",
                "id": Value::Null,
                "error": { "code": -32600, "message": "invalid request: expected a JSON object (batch requests are not supported)" }
            });
            let _ = writeln!(out, "{resp}");
            let _ = out.flush();
            continue;
        }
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
