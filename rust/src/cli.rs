//! Standalone zero-Python `emend` CLI powered by `clap` and `emend_core`.

use std::path::{Path, PathBuf};

use clap::{Args, Parser, Subcommand};
use rustc_hash::FxHashMap;
use serde_json::{json, Value};

use crate::cfg::build_cfgs_for_source;
use crate::dsl::{
    detect_dsl_regions_rs, extract_graphql_symbols_rs, extract_jinja_symbols_rs,
    extract_sql_symbols_rs,
};
use crate::duplicate::find_duplicates_in_files_rs;
use crate::editor_server::{run_editor_server_rs, NativeEditorEngine};
use crate::fact_db::NativeFactDb;
use crate::mcp::{mcp_tools_schema, run_mcp_server_rs};
use crate::refactor::{
    component_text_rs, find_pattern_in_files_rs, rename_symbol_in_project_rs,
    replace_pattern_in_files_rs, require_component_range_rs, require_symbol_rs,
    symbol_removal_range_rs, symbol_source_rs, unified_diff_rs,
};
use crate::rules_config::{
    load_rules_doc_rs, path_matches_glob_rs, IdentifierMappingRs, MappingsFileRs, ModuleMappingRs,
};
use crate::store::{
    cache_dir_for, collect_source_files_rs, collect_target_files_rs, find_project_root_rs,
    index_symbols_to_parse_db,
};
use crate::symbols::{collect_symbols_from_source, RustSymbol};
use crate::syntax::parse_extended_selector_rs;
use crate::type_oracle::{detect_type_engine_rs, infer_file_types_rs};

#[derive(Parser, Debug)]
#[command(
    name = "emend",
    version,
    about = "Fast structural code search, refactoring, and static analysis (native Rust binary)"
)]
pub struct Cli {
    #[command(subcommand)]
    pub command: Commands,
}

#[derive(Subcommand, Debug)]
pub enum Commands {
    /// Unified structural search, symbol lookup, and file summary.
    #[command(visible_alias = "grep", alias = "search", alias = "show", alias = "get", alias = "lookup", alias = "ls")]
    Find(FindArgs),

    /// Modify code (dry-run by default; pass --apply to write changes).
    Edit {
        #[command(subcommand)]
        sub: EditSub,
    },

    /// Read-only static analyses (refs, graph, deadcode, impact, types, trace, facts, cfg, dsl-debug, dupes).
    Analyze {
        #[command(subcommand)]
        sub: AnalyzeSub,
    },

    /// Run pattern, flow, deadcode, and duplicate lint rules from .emend/rules.yaml.
    Lint(CheckArgs),

    /// Run declarative policies from .emend/rules.yaml.
    Policy(CheckArgs),

    /// Unified rule runner (lint + policy checks).
    Check(CheckArgs),

    /// Cross-repo identifier and module mappings (.emend/mappings.yaml).
    Map {
        #[command(subcommand)]
        sub: MapSub,
    },

    /// Indexing, editor integration, and MCP server tools.
    Tool {
        #[command(subcommand)]
        sub: ToolSub,
    },

    // Hidden top-level aliases for muscle memory
    #[command(hide = true)]
    Replace(ReplaceArgs),
    #[command(hide = true)]
    Rename(RenameArgs),
    #[command(hide = true)]
    Rm(SelectorEditArgs),
}

#[derive(Args, Debug)]
pub struct FindArgs {
    /// Pattern (with $METAVARS), symbol selector (file.py::Sym), or file/dir path.
    pub query: String,
    /// Optional paths to search (defaults to current directory or selector file).
    pub paths: Vec<String>,
    /// Output format: code, location, selector, summary, json, count.
    #[arg(long, short = 'o', default_value = "location")]
    pub output: String,
    /// Restrict matches inside a syntactic context (e.g. 'def $F' or 'class $C').
    #[arg(long)]
    pub within: Option<String>,
    /// Exclude matches inside a syntactic context.
    #[arg(long)]
    pub not_within: Option<String>,
    /// Max symbol nesting depth for summary output.
    #[arg(long)]
    pub depth: Option<usize>,
    /// Emit JSON output.
    #[arg(long)]
    pub json: bool,
}

#[derive(Subcommand, Debug)]
pub enum EditSub {
    /// Pattern-based replacement across files.
    Replace(ReplaceArgs),
    /// Replace a symbol component (body, params, returns, decorators, bases).
    Set(SetArgs),
    /// Remove a symbol or component.
    #[command(alias = "remove")]
    Rm(SelectorEditArgs),
    /// Delete a symbol or component.
    Delete(SelectorEditArgs),
    /// Insert into a list component (params, decorators, bases, body).
    #[command(alias = "insert")]
    Add(SetArgs),
    /// Scope-aware symbol rename across the project.
    Rename(RenameArgs),
}

#[derive(Args, Debug)]
pub struct ReplaceArgs {
    pub pattern: String,
    pub replacement: String,
    pub paths: Vec<String>,
    #[arg(long)]
    pub within: Option<String>,
    #[arg(long)]
    pub not_within: Option<String>,
    #[arg(long, short = 'a')]
    pub apply: bool,
    #[arg(long)]
    pub json: bool,
}

#[derive(Args, Debug)]
pub struct SetArgs {
    /// Extended selector, e.g. file.py::Foo.bar[returns]
    pub selector: String,
    /// New value text.
    pub value: String,
    #[arg(long, short = 'a')]
    pub apply: bool,
    #[arg(long)]
    pub json: bool,
}

#[derive(Args, Debug)]
pub struct SelectorEditArgs {
    /// Extended selector, e.g. file.py::Foo.bar[params][x]
    pub selector: String,
    #[arg(long, short = 'a')]
    pub apply: bool,
    #[arg(long)]
    pub json: bool,
}

#[derive(Args, Debug)]
pub struct RenameArgs {
    /// Target symbol selector (file.py::symbol_name).
    pub selector: String,
    /// New symbol name.
    pub new_name: String,
    #[arg(long)]
    pub project: Option<String>,
    #[arg(long, short = 'a')]
    pub apply: bool,
    #[arg(long)]
    pub json: bool,
}

#[derive(Subcommand, Debug)]
pub enum AnalyzeSub {
    /// Find references to a symbol via the FactGraph.
    #[command(alias = "references")]
    Refs(RefsArgs),
    /// Generate the call graph (plain, json, dot).
    Graph(GraphArgs),
    /// Find unreferenced symbols and unreachable CFG blocks.
    #[command(alias = "dead-code")]
    Deadcode(DeadcodeArgs),
    /// Reverse-caller impact closure for changed symbols.
    Impact(ImpactArgs),
    /// Infer symbol types via external type oracle (pyrefly/pyright/ty/tsc/rust-analyzer).
    Types(TypesArgs),
    /// Source-to-sink taint/flow analysis using compressed flow blobs.
    Trace(TraceArgs),
    /// Query the FactGraph (symbols, calls, references, imports, or raw Datalog).
    Facts(FactsArgs),
    /// Per-function control-flow graph.
    Cfg(CfgArgs),
    /// Inspect embedded DSL regions & extracted symbols (SQL/Jinja2/GraphQL).
    #[command(name = "dsl-debug")]
    DslDebug(DslDebugArgs),
    /// Detect exact and statement-sequence duplicate code clusters.
    Dupes(DupesArgs),
}

#[derive(Args, Debug)]
pub struct RefsArgs {
    pub selector: String,
    #[arg(long)]
    pub writes_only: bool,
    #[arg(long)]
    pub reads_only: bool,
    #[arg(long)]
    pub calls_only: bool,
    #[arg(long)]
    pub callers: bool,
    #[arg(long)]
    pub callees: bool,
    #[arg(long)]
    pub project: Option<String>,
    #[arg(long)]
    pub json: bool,
}

#[derive(Args, Debug)]
pub struct GraphArgs {
    pub path: Option<String>,
    #[arg(long, default_value = "plain")]
    pub format: String,
    #[arg(long)]
    pub project: Option<String>,
    #[arg(long)]
    pub json: bool,
}

#[derive(Args, Debug)]
pub struct DeadcodeArgs {
    pub path: Option<String>,
    #[arg(long)]
    pub kind: Option<String>,
    #[arg(long)]
    pub include_private: bool,
    #[arg(long = "exclude-path")]
    pub exclude_paths: Vec<String>,
    #[arg(long = "entry-point-decorator")]
    pub entry_point_decorators: Vec<String>,
    #[arg(long = "entry-point-name")]
    pub entry_point_names: Vec<String>,
    #[arg(long)]
    pub project: Option<String>,
    #[arg(long)]
    pub json: bool,
}

#[derive(Args, Debug)]
pub struct ImpactArgs {
    pub selectors: Vec<String>,
    #[arg(long, default_value_t = 10)]
    pub max_depth: usize,
    #[arg(long, default_value = "symbols")]
    pub output: String,
    #[arg(long)]
    pub project: Option<String>,
    #[arg(long)]
    pub json: bool,
}

#[derive(Args, Debug)]
pub struct TypesArgs {
    pub path: String,
    #[arg(long, default_value = "auto")]
    pub engine: String,
    #[arg(long)]
    pub name: Option<String>,
    #[arg(long)]
    pub kind: Option<String>,
    #[arg(long)]
    pub json: bool,
}

#[derive(Args, Debug)]
pub struct TraceArgs {
    pub path: Option<String>,
    #[arg(long)]
    pub config: Option<String>,
    #[arg(long)]
    pub interprocedural: bool,
    #[arg(long, default_value_t = 6)]
    pub max_chain_depth: usize,
    #[arg(long)]
    pub project: Option<String>,
    #[arg(long)]
    pub json: bool,
}

#[derive(Args, Debug)]
pub struct FactsArgs {
    #[arg(long = "type", default_value = "symbols")]
    pub fact_type: String,
    #[arg(long)]
    pub name: Option<String>,
    #[arg(long)]
    pub kind: Option<String>,
    #[arg(long)]
    pub file: Option<String>,
    #[arg(long)]
    pub symbol: Option<String>,
    #[arg(long)]
    pub query: Option<String>,
    #[arg(long)]
    pub project: Option<String>,
    #[arg(long)]
    pub json: bool,
}

#[derive(Args, Debug)]
pub struct CfgArgs {
    pub file: String,
    #[arg(long)]
    pub function: Option<String>,
    #[arg(long, default_value = "text")]
    pub format: String,
    #[arg(long)]
    pub unreachable: bool,
    #[arg(long)]
    pub json: bool,
}

#[derive(Args, Debug)]
pub struct DslDebugArgs {
    pub path: Option<String>,
    #[arg(long = "type")]
    pub dsl_type: Option<String>,
    #[arg(long)]
    pub json: bool,
}

#[derive(Args, Debug)]
pub struct DupesArgs {
    pub path: Option<String>,
    #[arg(long, default_value = "all")]
    pub mode: String,
    #[arg(long, default_value_t = 5)]
    pub min_lines: usize,
    #[arg(long, default_value_t = 0.0)]
    pub min_score: f64,
    #[arg(long, default_value_t = 50)]
    pub limit: usize,
    #[arg(long)]
    pub json: bool,
}

#[derive(Args, Debug)]
pub struct CheckArgs {
    pub paths: Vec<String>,
    #[arg(long)]
    pub config: Option<String>,
    #[arg(long)]
    pub rule: Option<String>,
    #[arg(long)]
    pub fix: bool,
    #[arg(long)]
    pub json: bool,
}

#[derive(Subcommand, Debug)]
pub enum MapSub {
    Add {
        source: String,
        target: String,
        #[arg(long)]
        target_repo: Option<String>,
        #[arg(long, default_value = "equivalent")]
        relationship: String,
        #[arg(long)]
        project: Option<String>,
    },
    #[command(name = "add-module")]
    AddModule {
        source_prefix: String,
        target_repo: String,
        target_prefix: String,
        #[arg(long)]
        project: Option<String>,
    },
    Lookup {
        query: String,
        #[arg(long)]
        project: Option<String>,
        #[arg(long)]
        json: bool,
    },
    Search {
        query: String,
        #[arg(long)]
        project: Option<String>,
        #[arg(long)]
        json: bool,
    },
    Rm {
        source: String,
        #[arg(long)]
        target: Option<String>,
        #[arg(long)]
        project: Option<String>,
    },
    #[command(name = "rm-module")]
    RmModule {
        source_prefix: String,
        #[arg(long)]
        target_repo: Option<String>,
        #[arg(long)]
        project: Option<String>,
    },
    #[command(name = "list-modules")]
    ListModules {
        #[arg(long)]
        project: Option<String>,
        #[arg(long)]
        json: bool,
    },
}

#[derive(Subcommand, Debug)]
pub enum ToolSub {
    /// Pre-build parse.db (symbols + FTS5) and facts.db in parallel Rust.
    Index {
        path: Option<String>,
        #[arg(long)]
        json: bool,
    },
    /// One-shot JSON editor search.
    #[command(name = "editor-search")]
    EditorSearch {
        query: String,
        #[arg(long)]
        project: Option<String>,
        #[arg(long)]
        mode: Option<String>,
        #[arg(long, default_value_t = 50)]
        limit: usize,
        #[arg(long)]
        file: Option<String>,
    },
    /// Long-running JSON-RPC editor server over stdio.
    #[command(name = "editor-server")]
    EditorServer {
        #[arg(long)]
        project: Option<String>,
    },
    /// Run native Rust MCP server over stdio.
    Mcp {
        #[arg(long)]
        project: Option<String>,
        #[arg(long)]
        schema: bool,
    },
}

fn project_root_from(opt: Option<&str>) -> PathBuf {
    let p = opt
        .map(PathBuf::from)
        .unwrap_or_else(|| std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));
    find_project_root_rs(&p)
}

/// Project root for a command that takes a selector: `--project` wins, then
/// the selector's file (`file.py::Symbol`), then the working directory.
fn project_root_for_selector(project: Option<&str>, selector: &str) -> PathBuf {
    if project.is_none() {
        if let Some((file, _)) = selector.split_once("::") {
            if Path::new(file).exists() {
                return find_project_root_rs(Path::new(file));
            }
        }
    }
    project_root_from(project)
}

fn resolve_input_files(paths: &[String]) -> Vec<String> {
    if paths.is_empty() {
        let cwd = std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
        return collect_target_files_rs(&cwd, &[]);
    }
    let mut out = Vec::new();
    for p in paths {
        out.extend(collect_target_files_rs(Path::new(p), &[]));
    }
    out.sort();
    out.dedup();
    out
}

fn print_symbols_tree(file: &str, syms: &[RustSymbol], indent: usize, max_depth: usize) {
    for s in syms {
        if s.kind == "reference" || s.depth > max_depth {
            continue;
        }
        let pad = "  ".repeat(indent);
        let sig = s.signature.as_deref().unwrap_or("");
        let ret = s
            .returns
            .as_deref()
            .map(|r| format!(" -> {r}"))
            .unwrap_or_default();
        println!(
            "{pad}{} {}{}{} ({}:{})",
            s.kind, s.name, sig, ret, file, s.line
        );
        print_symbols_tree(file, &s.children, indent + 1, max_depth);
    }
}

fn run_find(args: FindArgs) -> Result<i32, String> {
    let is_json = args.json || args.output == "json";
    let q = args.query.trim();

    // 1. Selector mode: contains `::`
    if q.contains("::") {
        let sel = parse_extended_selector_rs(q)?;
        let content = std::fs::read_to_string(&sel.file_path)
            .map_err(|e| format!("failed to read {}: {e}", sel.file_path))?;
        let ext = Path::new(&sel.file_path)
            .extension()
            .and_then(|e| e.to_str())
            .unwrap_or("py");
        if let Some(ref comp) = sel.component {
            let text = component_text_rs(&content, &sel, ext)?;
            if is_json {
                println!(
                    "{}",
                    serde_json::to_string_pretty(&json!({
                        "selector": q,
                        "file_path": sel.file_path,
                        "component": comp,
                        "text": text,
                    }))
                    .unwrap_or_default()
                );
            } else {
                println!("{text}");
            }
            return Ok(0);
        }
        // `file.py::` (no symbol) lists the file; otherwise exactly one symbol.
        let syms = if sel.symbol_path.is_empty() {
            collect_symbols_from_source(&content, usize::MAX, &None, ext)
        } else {
            vec![require_symbol_rs(&content, &sel.symbol_path, ext, &sel.file_path)?]
        };
        if is_json {
            println!("{}", serde_json::to_string_pretty(&syms).unwrap_or_default());
        } else if args.output == "code" {
            for s in &syms {
                print!("{}", symbol_source_rs(&content, s, ext)?);
            }
        } else {
            print_symbols_tree(&sel.file_path, &syms, 0, args.depth.unwrap_or(usize::MAX));
        }
        return Ok(0);
    }

    // 2. Summary mode: query is an existing file or directory and no paths were given
    let q_path = Path::new(q);
    if args.paths.is_empty() && q_path.exists() && !q.contains('$') {
        let files = collect_target_files_rs(q_path, &[]);
        let max_depth = args.depth.unwrap_or(usize::MAX);
        if is_json {
            let mut entries = Vec::new();
            for fp in &files {
                if let Ok(content) = std::fs::read_to_string(fp) {
                    let ext = Path::new(fp)
                        .extension()
                        .and_then(|e| e.to_str())
                        .unwrap_or("py");
                    let syms = collect_symbols_from_source(&content, max_depth, &None, ext);
                    entries.push(json!({ "file": fp, "symbols": syms }));
                }
            }
            println!("{}", serde_json::to_string_pretty(&entries).unwrap_or_default());
        } else {
            for fp in &files {
                if let Ok(content) = std::fs::read_to_string(fp) {
                    let ext = Path::new(fp)
                        .extension()
                        .and_then(|e| e.to_str())
                        .unwrap_or("py");
                    let syms = collect_symbols_from_source(&content, max_depth, &None, ext);
                    print_symbols_tree(fp, &syms, 0, max_depth);
                }
            }
        }
        return Ok(0);
    }

    // 3. Pattern mode
    let files = resolve_input_files(&args.paths);
    let matches = find_pattern_in_files_rs(
        q,
        &files,
        args.within.as_deref(),
        args.not_within.as_deref(),
    )?;
    if is_json {
        println!("{}", serde_json::to_string_pretty(&matches).unwrap_or_default());
    } else if args.output == "count" {
        println!("{}", matches.len());
    } else if args.output == "code" {
        for m in &matches {
            println!("{}:{}\n{}\n", m.file, m.line, m.matched_text);
        }
    } else {
        for m in &matches {
            let first_line = m.matched_text.lines().next().unwrap_or("");
            println!("{}:{}:{}: {}", m.file, m.line, m.column, first_line);
        }
    }
    Ok(0)
}

fn run_replace(args: ReplaceArgs) -> Result<i32, String> {
    let files = resolve_input_files(&args.paths);
    let diffs = replace_pattern_in_files_rs(
        &args.pattern,
        &args.replacement,
        &files,
        args.within.as_deref(),
        args.not_within.as_deref(),
        args.apply,
    )?;
    if args.json {
        println!(
            "{}",
            serde_json::to_string_pretty(&json!({ "applied": args.apply, "files": diffs }))
                .unwrap_or_default()
        );
    } else {
        for d in &diffs {
            print!("{}", d.diff);
        }
    }
    Ok(0)
}

fn run_selector_edit(
    selector: &str,
    new_value: Option<&str>,
    append: bool,
    apply: bool,
    as_json: bool,
) -> Result<i32, String> {
    let sel = parse_extended_selector_rs(selector)?;
    let content = std::fs::read_to_string(&sel.file_path)
        .map_err(|e| format!("failed to read {}: {e}", sel.file_path))?;
    let ext = Path::new(&sel.file_path)
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("py");

    let (sb, eb) = if sel.component.is_some() {
        require_component_range_rs(&content, &sel, ext)?
    } else {
        if sel.symbol_path.is_empty() {
            return Err(format!("selector '{selector}' must name a symbol (file.py::Symbol)"));
        }
        let sym = require_symbol_rs(&content, &sel.symbol_path, ext, &sel.file_path)?;
        if new_value.is_none() {
            symbol_removal_range_rs(&content, &sym)?
        } else {
            match (sym.start_byte, sym.end_byte) {
                (Some(s), Some(e)) => (s, e),
                _ => return Err(format!("missing byte range for selector '{selector}'")),
            }
        }
    };

    let replacement = match (new_value, append) {
        (Some(val), true) => {
            let existing = content.get(sb..eb).unwrap_or("");
            if existing.trim().is_empty() {
                val.to_string()
            } else {
                format!("{existing}, {val}")
            }
        }
        (Some(val), false) => val.to_string(),
        (None, _) => String::new(),
    };

    let mut updated = String::with_capacity(content.len() + replacement.len());
    updated.push_str(&content[..sb]);
    updated.push_str(&replacement);
    updated.push_str(&content[eb..]);

    let diff = unified_diff_rs(&sel.file_path, &content, &updated);
    if apply && updated != content {
        std::fs::write(&sel.file_path, &updated).map_err(|e| e.to_string())?;
    }
    if as_json {
        println!(
            "{}",
            serde_json::to_string_pretty(&json!({
                "file_path": sel.file_path,
                "applied": apply,
                "diff": diff,
            }))
            .unwrap_or_default()
        );
    } else {
        print!("{diff}");
    }
    Ok(0)
}

fn run_rename(args: RenameArgs) -> Result<i32, String> {
    let sel = parse_extended_selector_rs(&args.selector)?;
    if sel.symbol_path.is_empty() {
        return Err("selector must include a symbol name (file.py::symbol)".to_string());
    }
    let target_path = Path::new(&sel.file_path);
    let root = match args.project.as_deref() {
        Some(p) => find_project_root_rs(Path::new(p)),
        None => find_project_root_rs(target_path),
    };
    let diffs = rename_symbol_in_project_rs(
        &root,
        target_path,
        &sel.symbol_path,
        &args.new_name,
        args.apply,
    )?;
    if args.json {
        println!(
            "{}",
            serde_json::to_string_pretty(&json!({ "applied": args.apply, "files": diffs }))
                .unwrap_or_default()
        );
    } else {
        for d in &diffs {
            print!("{}", d.diff);
        }
    }
    Ok(0)
}

fn run_analyze(sub: AnalyzeSub) -> Result<i32, String> {
    match sub {
        AnalyzeSub::Refs(args) => {
            let root = project_root_for_selector(args.project.as_deref(), &args.selector);
            let mut db = NativeFactDb::open_or_build(&root)?;
            let qns = vec![db.resolve_selector_qn(&root, &args.selector)?];
            if args.callers {
                let mut callers = Vec::new();
                for qn in &qns {
                    callers.extend(db.transitive_callers(qn, None)?);
                }
                callers.sort();
                callers.dedup();
                if args.json {
                    println!("{}", serde_json::to_string_pretty(&callers).unwrap_or_default());
                } else {
                    for c in callers {
                        println!("{c}");
                    }
                }
                return Ok(0);
            }
            if args.callees {
                let mut callees = Vec::new();
                for qn in &qns {
                    callees.extend(db.transitive_callees(qn)?);
                }
                callees.sort();
                callees.dedup();
                if args.json {
                    println!("{}", serde_json::to_string_pretty(&callees).unwrap_or_default());
                } else {
                    for c in callees {
                        println!("{c}");
                    }
                }
                return Ok(0);
            }
            let mut items = Vec::new();
            for qn in &qns {
                for (sqn, fp, line, col, rk, fq, _blk) in db.references(
                    Some(qn),
                    args.writes_only,
                    args.reads_only,
                    args.calls_only,
                    true,
                )? {
                    items.push(json!({
                        "symbol_qn": sqn,
                        "file_path": fp,
                        "line": line,
                        "col": col,
                        "ref_kind": rk,
                        "func_qn": fq,
                    }));
                }
            }
            if args.json {
                println!("{}", serde_json::to_string_pretty(&items).unwrap_or_default());
            } else {
                for it in &items {
                    println!(
                        "{}:{}:{} [{}] {}",
                        it["file_path"].as_str().unwrap_or(""),
                        it["line"].as_i64().unwrap_or(0),
                        it["col"].as_i64().unwrap_or(0),
                        it["ref_kind"].as_str().unwrap_or(""),
                        it["symbol_qn"].as_str().unwrap_or(""),
                    );
                }
            }
            Ok(0)
        }
        AnalyzeSub::Graph(args) => {
            let root = project_root_from(args.project.as_deref());
            let mut db = NativeFactDb::open_or_build(&root)?;
            let edges = db.graph_edges(args.path.as_deref())?;
            if args.json || args.format == "json" {
                println!("{}", serde_json::to_string_pretty(&edges).unwrap_or_default());
            } else if args.format == "dot" {
                println!("digraph calls {{");
                for (a, b) in &edges {
                    println!("  \"{a}\" -> \"{b}\";");
                }
                println!("}}");
            } else {
                for (a, b) in &edges {
                    println!("{a} -> {b}");
                }
            }
            Ok(0)
        }
        AnalyzeSub::Deadcode(args) => {
            let root = match args.project.as_deref().or(args.path.as_deref()) {
                Some(p) => find_project_root_rs(Path::new(p)),
                None => project_root_from(None),
            };
            let mut db = NativeFactDb::open_or_build(&root)?;
            let (dead, unreach) = db.dead_code(
                args.kind.as_deref(),
                args.include_private,
                &args.exclude_paths,
                &args.entry_point_decorators,
                &args.entry_point_names,
            )?;
            if args.json {
                let syms: Vec<Value> = dead
                    .iter()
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
                println!(
                    "{}",
                    serde_json::to_string_pretty(&json!({
                        "dead_symbols": syms,
                        "unreachable_blocks": unreach.len(),
                    }))
                    .unwrap_or_default()
                );
            } else {
                for (fp, name, _qn, kind, line, _end_line, _parent, _decs) in &dead {
                    println!("{fp}:{line}: unused {kind} '{name}'");
                }
            }
            Ok(0)
        }
        AnalyzeSub::Impact(args) => {
            let Some(first) = args.selectors.first() else {
                return Err("impact needs at least one symbol (file.py::Symbol or a name)".to_string());
            };
            let root = project_root_for_selector(args.project.as_deref(), first);
            let mut db = NativeFactDb::open_or_build(&root)?;
            let mut seeds = Vec::new();
            for s in &args.selectors {
                seeds.push(db.resolve_selector_qn(&root, s)?);
            }
            let edges = db.impact_closure(&seeds, args.max_depth)?;
            if args.json {
                println!(
                    "{}",
                    serde_json::to_string_pretty(&json!({ "seeds": seeds, "edges": edges }))
                        .unwrap_or_default()
                );
            } else if args.output == "graph" {
                for (a, b) in &edges {
                    println!("{a} -> {b}");
                }
            } else {
                let mut affected: Vec<String> = edges.iter().map(|(a, _)| a.clone()).collect();
                affected.sort();
                affected.dedup();
                for sym in affected {
                    println!("{sym}");
                }
            }
            Ok(0)
        }
        AnalyzeSub::Types(args) => {
            let p = Path::new(&args.path);
            let root = find_project_root_rs(p);
            let engine = if args.engine == "auto" {
                detect_type_engine_rs(&root)
            } else {
                args.engine.as_str()
            };
            let mut bindings = infer_file_types_rs(p, engine)?;
            if let Some(ref n) = args.name {
                bindings.retain(|b| b.name == *n);
            }
            if let Some(ref k) = args.kind {
                bindings.retain(|b| b.binding_kind == *k);
            }
            if args.json {
                println!("{}", serde_json::to_string_pretty(&bindings).unwrap_or_default());
            } else {
                for b in &bindings {
                    println!("{}:{}: {} ({})", b.line, b.name, b.raw_type, b.binding_kind);
                }
            }
            Ok(0)
        }
        AnalyzeSub::Trace(args) => {
            let root = match args.project.as_deref().or(args.path.as_deref()) {
                Some(p) => find_project_root_rs(Path::new(p)),
                None => project_root_from(None),
            };
            let cfg_path = match args.config.as_deref() {
                Some(c) => PathBuf::from(c),
                None => root.join(".emend").join("rules.yaml"),
            };
            let doc = load_rules_doc_rs(&cfg_path)?;
            let mut db = NativeFactDb::open_or_build(&root)?;
            let engine = db.build_flow_engine_native(args.interprocedural)?;
            let files = match args.path.as_deref() {
                Some(p) => collect_target_files_rs(Path::new(p), &[]),
                None => collect_source_files_rs(&root),
            };
            let mut findings = Vec::new();
            for rule in &doc.flows {
                let mut src_matches = Vec::new();
                for s_pat in &rule.sources {
                    if let Ok(ms) = find_pattern_in_files_rs(s_pat, &files, None, None) {
                        src_matches.extend(ms);
                    }
                }
                let mut sink_matches = Vec::new();
                for k_pat in &rule.sinks {
                    if let Ok(ms) = find_pattern_in_files_rs(k_pat, &files, None, None) {
                        sink_matches.extend(ms);
                    }
                }
                let mut san_matches = Vec::new();
                for san_pat in &rule.sanitizers {
                    if let Ok(ms) = find_pattern_in_files_rs(san_pat, &files, None, None) {
                        san_matches.extend(ms);
                    }
                }
                let to_spans = |ms: &[crate::refactor::PatternMatchRs]| -> Vec<(String, usize, usize, String, Vec<(String, usize, usize, String)>)> {
                    ms.iter()
                        .map(|m| {
                            let abs = std::fs::canonicalize(&m.file)
                                .unwrap_or_else(|_| PathBuf::from(&m.file));
                            let rel = abs
                                .strip_prefix(&root)
                                .map(|p| p.to_string_lossy().replace('\\', "/"))
                                .unwrap_or_else(|_| m.file.clone());
                            (
                                rel,
                                m.start_byte,
                                m.end_byte,
                                m.matched_text.clone(),
                                m.capture_spans.clone(),
                            )
                        })
                        .collect()
                };
                let src_spans = to_spans(&src_matches);
                let sink_spans = to_spans(&sink_matches);
                let san_spans = to_spans(&san_matches);
                let res_src = engine.resolve_endpoints("source", &src_spans);
                let res_sink = engine.resolve_endpoints("sink", &sink_spans);
                let res_san = engine.resolve_endpoints("sanitizer", &san_spans);
                let src_inputs: Vec<(u32, String, usize, usize)> = res_src
                    .iter()
                    .map(|(sidx, node, _, _)| {
                        let sp = &src_spans[*sidx];
                        (*node, sp.0.clone(), sp.1, sp.2)
                    })
                    .collect();
                let sink_nodes: Vec<u32> = res_sink.iter().map(|(_, node, _, _)| *node).collect();
                let san_inputs: Vec<(u32, u32, String, usize, usize)> = res_san
                    .iter()
                    .map(|(sidx, node, _, comp)| {
                        let sp = &san_spans[*sidx];
                        (*node, comp.unwrap_or(*node), sp.0.clone(), sp.1, sp.2)
                    })
                    .collect();
                let hits = engine.evaluate_simple(
                    &src_inputs,
                    &sink_nodes,
                    &san_inputs,
                    Some(args.max_chain_depth),
                );
                for h in hits {
                    let s_span_idx = res_src[h.source_idx].0;
                    let k_span_idx = res_sink[h.sink_idx].0;
                    findings.push(json!({
                        "rule": rule.name,
                        "message": rule.message,
                        "source_file": src_matches[s_span_idx].file,
                        "source_line": src_matches[s_span_idx].line,
                        "sink_file": sink_matches[k_span_idx].file,
                        "sink_line": sink_matches[k_span_idx].line,
                        "via_call": h.via_call,
                        "witness": h.path,
                    }));
                }
            }
            if args.json {
                println!("{}", serde_json::to_string_pretty(&findings).unwrap_or_default());
            } else {
                for f in &findings {
                    println!(
                        "{}: {}:{} -> {}:{} ({})",
                        f["rule"].as_str().unwrap_or(""),
                        f["source_file"].as_str().unwrap_or(""),
                        f["source_line"].as_u64().unwrap_or(0),
                        f["sink_file"].as_str().unwrap_or(""),
                        f["sink_line"].as_u64().unwrap_or(0),
                        f["message"].as_str().unwrap_or(""),
                    );
                }
            }
            Ok(0)
        }
        AnalyzeSub::Facts(args) => {
            let root = project_root_from(args.project.as_deref());
            let mut db = NativeFactDb::open_or_build(&root)?;
            if let Some(ref q) = args.query {
                let res = db.run_datalog(q, &FxHashMap::default())?;
                let rows: Vec<Vec<Value>> = res
                    .rows
                    .iter()
                    .map(|r| r.iter().map(|c| c.to_json()).collect())
                    .collect();
                if args.json {
                    println!(
                        "{}",
                        serde_json::to_string_pretty(&json!({ "headers": res.headers, "rows": rows }))
                            .unwrap_or_default()
                    );
                } else {
                    println!("{}", res.headers.join("\t"));
                    for r in &rows {
                        let cols: Vec<String> = r.iter().map(|v| v.to_string()).collect();
                        println!("{}", cols.join("\t"));
                    }
                }
                return Ok(0);
            }
            match args.fact_type.as_str() {
                "symbols" => {
                    let rows = db.symbols(
                        args.name.as_deref(),
                        args.kind.as_deref(),
                        args.file.as_deref(),
                    )?;
                    if args.json {
                        println!("{}", serde_json::to_string_pretty(&rows).unwrap_or_default());
                    } else {
                        for (fp, name, qn, kind, line, _end, _p) in rows {
                            println!("{fp}:{line} {kind} {name} ({qn})");
                        }
                    }
                }
                "calls" => {
                    let edges = db.graph_edges(args.file.as_deref())?;
                    if args.json {
                        println!("{}", serde_json::to_string_pretty(&edges).unwrap_or_default());
                    } else {
                        for (a, b) in edges {
                            println!("{a} -> {b}");
                        }
                    }
                }
                "references" => {
                    let rows = db.references(args.symbol.as_deref(), false, false, false, true)?;
                    if args.json {
                        println!("{}", serde_json::to_string_pretty(&rows).unwrap_or_default());
                    } else {
                        for (sqn, fp, line, col, rk, _fq, _blk) in rows {
                            println!("{fp}:{line}:{col} [{rk}] {sqn}");
                        }
                    }
                }
                "imports" => {
                    let rows = db.imports(args.file.as_deref())?;
                    if args.json {
                        println!("{}", serde_json::to_string_pretty(&rows).unwrap_or_default());
                    } else {
                        for (fp, m, n, alias, line) in rows {
                            println!("{fp}:{line} {m}.{n} as {alias}");
                        }
                    }
                }
                other => return Err(format!("unknown fact type: {other}")),
            }
            Ok(0)
        }
        AnalyzeSub::Cfg(args) => {
            let content = std::fs::read_to_string(&args.file).map_err(|e| e.to_string())?;
            let ext = Path::new(&args.file)
                .extension()
                .and_then(|e| e.to_str())
                .unwrap_or("py");
            let mut cfgs = build_cfgs_for_source(&content, ext);
            if let Some(ref want) = args.function {
                cfgs.retain(|c| c.func_name == *want);
            }
            if args.json || args.format == "json" {
                let out: Vec<Value> = cfgs
                    .iter()
                    .map(|c| {
                        let blocks: Vec<Value> = c
                            .blocks
                            .iter()
                            .map(|b| {
                                json!({
                                    "id": b.id.0,
                                    "start_line": b.start_line,
                                    "end_line": b.end_line,
                                    "defs": b.defs,
                                    "uses": b.uses,
                                })
                            })
                            .collect();
                        let edges: Vec<Value> = c
                            .edges
                            .iter()
                            .map(|e| json!({ "from": e.from.0, "to": e.to.0, "kind": format!("{:?}", e.kind) }))
                            .collect();
                        json!({
                            "func_name": c.func_name,
                            "entry": c.entry.0,
                            "exit": c.exit.0,
                            "blocks": blocks,
                            "edges": edges,
                            "unreachable": c.unreachable_blocks(),
                        })
                    })
                    .collect();
                println!("{}", serde_json::to_string_pretty(&out).unwrap_or_default());
            } else if args.format == "dot" {
                for c in &cfgs {
                    println!("digraph \"{}\" {{", c.func_name);
                    for e in &c.edges {
                        println!("  b{} -> b{} [label=\"{:?}\"];", e.from.0, e.to.0, e.kind);
                    }
                    println!("}}");
                }
            } else {
                for c in &cfgs {
                    let unreach = c.unreachable_blocks();
                    if args.unreachable {
                        if !unreach.is_empty() {
                            println!("{}: unreachable blocks {:?}", c.func_name, unreach);
                        }
                    } else {
                        println!(
                            "CFG {} (blocks={}, edges={}, unreachable={:?})",
                            c.func_name,
                            c.blocks.len(),
                            c.edges.len(),
                            unreach
                        );
                    }
                }
            }
            Ok(0)
        }
        AnalyzeSub::DslDebug(args) => {
            let files = match args.path.as_deref() {
                Some(p) => collect_target_files_rs(Path::new(p), &[]),
                None => collect_source_files_rs(&project_root_from(None)),
            };
            let filter_dsl: Option<Vec<String>> = args.dsl_type.map(|t| vec![t]);
            let mut results = Vec::new();
            for fp in &files {
                let Ok(content) = std::fs::read_to_string(fp) else {
                    continue;
                };
                let regions = detect_dsl_regions_rs(fp, &content, filter_dsl.as_deref());
                for r in regions {
                    let syms = match r.0.as_str() {
                        "sql" => extract_sql_symbols_rs(&r.1, &r.0, &r.2, r.3, r.4),
                        "jinja" | "jinja2" => extract_jinja_symbols_rs(&r.1, &r.0, &r.2, r.3, r.4),
                        "graphql" => extract_graphql_symbols_rs(&r.1, &r.0, &r.2, r.3, r.4),
                        _ => Vec::new(),
                    };
                    results.push(json!({
                        "dsl": r.0,
                        "file": r.2,
                        "start_line": r.3,
                        "end_line": r.5,
                        "symbols": syms.iter().map(|s| json!({
                            "name": s.0, "kind": s.1, "line": s.3, "col": s.4
                        })).collect::<Vec<_>>(),
                    }));
                }
            }
            if args.json {
                println!("{}", serde_json::to_string_pretty(&results).unwrap_or_default());
            } else {
                for r in &results {
                    println!(
                        "[{}] {}:{}-{} ({} symbols)",
                        r["dsl"].as_str().unwrap_or(""),
                        r["file"].as_str().unwrap_or(""),
                        r["start_line"].as_u64().unwrap_or(0),
                        r["end_line"].as_u64().unwrap_or(0),
                        r["symbols"].as_array().map(|a| a.len()).unwrap_or(0),
                    );
                }
            }
            Ok(0)
        }
        AnalyzeSub::Dupes(args) => {
            let files = match args.path.as_deref() {
                Some(p) => collect_target_files_rs(Path::new(p), &[]),
                None => collect_source_files_rs(&project_root_from(None)),
            };
            let clusters = find_duplicates_in_files_rs(
                &files,
                &args.mode,
                args.min_lines,
                args.min_score,
                args.limit,
            );
            if args.json {
                println!("{}", serde_json::to_string_pretty(&clusters).unwrap_or_default());
            } else {
                for (idx, c) in clusters.iter().enumerate() {
                    println!(
                        "Cluster #{} [{} score={:.1}]: {}",
                        idx + 1,
                        c.kind,
                        c.score,
                        c.explanation
                    );
                    for m in &c.members {
                        println!(
                            "  - {}:{}-{} ({})",
                            m.file, m.start_line, m.end_line, m.symbol
                        );
                    }
                }
            }
            Ok(0)
        }
    }
}

fn run_check(args: CheckArgs) -> Result<i32, String> {
    let root = if let Some(first) = args.paths.first() {
        find_project_root_rs(Path::new(first))
    } else {
        project_root_from(None)
    };
    let cfg_path = match args.config.as_deref() {
        Some(p) => PathBuf::from(p),
        None => root.join(".emend").join("rules.yaml"),
    };
    let doc = load_rules_doc_rs(&cfg_path)?;
    let files = resolve_input_files(&args.paths);
    let root_str = root.to_string_lossy().to_string();
    let mut violations: Vec<Value> = Vec::new();

    for rule in &doc.patterns {
        if let Some(ref want) = args.rule {
            if rule.name != *want {
                continue;
            }
        }
        let matching_files: Vec<String> = files
            .iter()
            .filter(|f| {
                if !rule.files.is_empty()
                    && !rule
                        .files
                        .iter()
                        .any(|g| path_matches_glob_rs(f, g, Some(&root_str)))
                {
                    return false;
                }
                if rule
                    .exclude_paths
                    .iter()
                    .any(|g| path_matches_glob_rs(f, g, Some(&root_str)))
                {
                    return false;
                }
                true
            })
            .cloned()
            .collect();

        if args.fix {
            if let Some(ref fix_tpl) = rule.replace {
                let _ = replace_pattern_in_files_rs(
                    &rule.find,
                    fix_tpl,
                    &matching_files,
                    rule.inside.as_deref(),
                    rule.not_inside.as_deref(),
                    true,
                );
                continue;
            }
        }

        let hits = find_pattern_in_files_rs(
            &rule.find,
            &matching_files,
            rule.inside.as_deref(),
            rule.not_inside.as_deref(),
        )?;
        for h in hits {
            violations.push(json!({
                "rule": rule.name,
                "severity": rule.severity,
                "message": rule.message,
                "file_path": h.file,
                "line": h.line,
                "col": h.column,
                "matched_text": h.matched_text,
            }));
        }
    }

    if !doc.datalog.is_empty() {
        if let Ok(mut db) = NativeFactDb::open_or_build(&root) {
            for rule in &doc.datalog {
                if let Some(ref want) = args.rule {
                    if rule.name != *want {
                        continue;
                    }
                }
                if let Ok(res) = db.run_datalog(&rule.query, &FxHashMap::default()) {
                    for row in res.rows {
                        let cols: Vec<Value> = row.iter().map(|c| c.to_json()).collect();
                        violations.push(json!({
                            "rule": rule.name,
                            "severity": rule.severity,
                            "message": rule.message,
                            "row": cols,
                        }));
                    }
                }
            }
        }
    }

    if doc.check_deadcode {
        if let Ok(mut db) = NativeFactDb::open_or_build(&root) {
            if let Ok((dead, _)) = db.dead_code(None, false, &[], &[], &[]) {
                for (fp, name, _qn, kind, line, _end, _p, _decs) in dead {
                    violations.push(json!({
                        "rule": "deadcode",
                        "severity": "warning",
                        "message": format!("unused {kind} '{name}'"),
                        "file_path": fp,
                        "line": line,
                        "col": 1,
                    }));
                }
            }
        }
    }

    if doc.check_duplicates {
        let clusters = find_duplicates_in_files_rs(&files, "all", 5, 0.0, 50);
        for c in clusters {
            if let Some(first) = c.members.first() {
                violations.push(json!({
                    "rule": "duplicate-code",
                    "severity": "warning",
                    "message": c.explanation,
                    "file_path": first.file,
                    "line": first.start_line,
                    "col": 1,
                }));
            }
        }
    }

    if args.json {
        println!("{}", serde_json::to_string_pretty(&violations).unwrap_or_default());
    } else {
        for v in &violations {
            let fp = v["file_path"].as_str().unwrap_or("");
            let line = v["line"].as_u64().unwrap_or(0);
            let sev = v["severity"].as_str().unwrap_or("warning");
            let rule = v["rule"].as_str().unwrap_or("");
            let msg = v["message"].as_str().unwrap_or("");
            println!("{fp}:{line}: [{sev}] ({rule}) {msg}");
        }
    }
    Ok(if violations.is_empty() { 0 } else { 1 })
}

fn run_map(sub: MapSub) -> Result<i32, String> {
    match sub {
        MapSub::Add {
            source,
            target,
            target_repo,
            relationship,
            project,
        } => {
            let root = project_root_from(project.as_deref());
            let mut store = MappingsFileRs::load(&root);
            store.mappings.push(IdentifierMappingRs {
                source_project: root
                    .file_name()
                    .and_then(|n| n.to_str())
                    .unwrap_or("local")
                    .to_string(),
                source_identifier: source,
                target_project: target_repo.unwrap_or_default(),
                target_identifier: target,
                relationship,
                confidence: 1.0,
                provenance: "manual".to_string(),
                ..Default::default()
            });
            store.save(&root)?;
            Ok(0)
        }
        MapSub::AddModule {
            source_prefix,
            target_repo,
            target_prefix,
            project,
        } => {
            let root = project_root_from(project.as_deref());
            let mut store = MappingsFileRs::load(&root);
            store.module_mappings.push(ModuleMappingRs {
                module_prefix: source_prefix,
                repo: target_repo,
                subpath: target_prefix,
                provenance: "manual".to_string(),
                ..Default::default()
            });
            store.save(&root)?;
            Ok(0)
        }
        MapSub::Lookup {
            query,
            project,
            json: as_json,
        } => {
            let root = project_root_from(project.as_deref());
            let store = MappingsFileRs::load(&root);
            let hits = store.lookup(&query);
            if as_json {
                println!("{}", serde_json::to_string_pretty(&hits).unwrap_or_default());
            } else {
                for m in hits {
                    println!(
                        "{} -> {} [{}]",
                        m.source_identifier, m.target_identifier, m.relationship
                    );
                }
            }
            Ok(0)
        }
        MapSub::Search {
            query,
            project,
            json: as_json,
        } => {
            let root = project_root_from(project.as_deref());
            let store = MappingsFileRs::load(&root);
            let hits = store.search(&query);
            if as_json {
                println!("{}", serde_json::to_string_pretty(&hits).unwrap_or_default());
            } else {
                for m in hits {
                    println!(
                        "{} -> {} [{}]",
                        m.source_identifier, m.target_identifier, m.relationship
                    );
                }
            }
            Ok(0)
        }
        MapSub::Rm {
            source,
            target,
            project,
        } => {
            let root = project_root_from(project.as_deref());
            let mut store = MappingsFileRs::load(&root);
            store.mappings.retain(|m| {
                if m.source_identifier != source {
                    return true;
                }
                if let Some(ref t) = target {
                    return m.target_identifier != *t;
                }
                false
            });
            store.save(&root)?;
            Ok(0)
        }
        MapSub::RmModule {
            source_prefix,
            target_repo,
            project,
        } => {
            let root = project_root_from(project.as_deref());
            let mut store = MappingsFileRs::load(&root);
            store.module_mappings.retain(|m| {
                if m.module_prefix != source_prefix {
                    return true;
                }
                if let Some(ref r) = target_repo {
                    return m.repo != *r;
                }
                false
            });
            store.save(&root)?;
            Ok(0)
        }
        MapSub::ListModules {
            project,
            json: as_json,
        } => {
            let root = project_root_from(project.as_deref());
            let store = MappingsFileRs::load(&root);
            if as_json {
                println!(
                    "{}",
                    serde_json::to_string_pretty(&store.module_mappings).unwrap_or_default()
                );
            } else {
                for m in &store.module_mappings {
                    println!("{} -> {}:{}", m.module_prefix, m.repo, m.subpath);
                }
            }
            Ok(0)
        }
    }
}

fn run_tool(sub: ToolSub) -> Result<i32, String> {
    match sub {
        ToolSub::Index { path, json: as_json } => {
            let root = project_root_from(path.as_deref());
            let stats = index_symbols_to_parse_db(&root, &[])?;
            let files = collect_source_files_rs(&root);
            let facts_path = cache_dir_for(&root).join("facts.db");
            let (_db, fact_files) =
                NativeFactDb::build_from_project(facts_path.to_str(), &root, &files)?;
            if as_json {
                println!(
                    "{}",
                    serde_json::to_string_pretty(&json!({
                        "project_root": root.to_string_lossy(),
                        "files_indexed": stats.files_indexed,
                        "symbols_indexed": stats.symbols_indexed,
                        "fts_rows": stats.fts_rows,
                        "facts_files": fact_files,
                    }))
                    .unwrap_or_default()
                );
            } else {
                println!(
                    "Indexed {} files ({} symbols, {} FTS rows, {} fact files) under {}",
                    stats.files_indexed,
                    stats.symbols_indexed,
                    stats.fts_rows,
                    fact_files,
                    root.display()
                );
            }
            Ok(0)
        }
        ToolSub::EditorSearch {
            query,
            project,
            mode,
            limit,
            file,
        } => {
            let root = project_root_from(project.as_deref());
            let mut engine = NativeEditorEngine::new(root);
            let res = engine.search(&query, mode.as_deref(), limit, file.as_deref())?;
            println!("{}", serde_json::to_string_pretty(&res).unwrap_or_default());
            Ok(0)
        }
        ToolSub::EditorServer { project } => {
            let root = project_root_from(project.as_deref());
            run_editor_server_rs(&root)?;
            Ok(0)
        }
        ToolSub::Mcp { project, schema } => {
            if schema {
                println!(
                    "{}",
                    serde_json::to_string_pretty(&mcp_tools_schema()).unwrap_or_default()
                );
                return Ok(0);
            }
            let root = project_root_from(project.as_deref());
            run_mcp_server_rs(&root)?;
            Ok(0)
        }
    }
}

/// Entrypoint for the standalone Rust `emend` CLI binary.
pub fn run_cli() -> i32 {
    let cli = Cli::parse();
    let res = match cli.command {
        Commands::Find(args) => run_find(args),
        Commands::Edit { sub } => match sub {
            EditSub::Replace(args) => run_replace(args),
            EditSub::Set(args) => {
                run_selector_edit(&args.selector, Some(&args.value), false, args.apply, args.json)
            }
            EditSub::Rm(args) | EditSub::Delete(args) => {
                run_selector_edit(&args.selector, None, false, args.apply, args.json)
            }
            EditSub::Add(args) => {
                run_selector_edit(&args.selector, Some(&args.value), true, args.apply, args.json)
            }
            EditSub::Rename(args) => run_rename(args),
        },
        Commands::Analyze { sub } => run_analyze(sub),
        Commands::Lint(args) | Commands::Policy(args) | Commands::Check(args) => run_check(args),
        Commands::Map { sub } => run_map(sub),
        Commands::Tool { sub } => run_tool(sub),
        Commands::Replace(args) => run_replace(args),
        Commands::Rename(args) => run_rename(args),
        Commands::Rm(args) => run_selector_edit(&args.selector, None, false, args.apply, args.json),
    };
    match res {
        Ok(code) => code,
        Err(msg) => {
            eprintln!("error: {msg}");
            1
        }
    }
}
