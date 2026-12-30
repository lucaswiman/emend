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
    component_text_rs, edit_selector_rs, find_pattern_in_files_rs, rename_symbol_in_project_rs,
    replace_pattern_in_files_rs, require_symbol_rs, symbol_source_rs, unified_diff_rs,
    write_file_atomic_rs, SelectorEdit,
};
use crate::rules_config::{
    load_rules_doc_rs, path_matches_glob_rs, FlowRuleRs, IdentifierMappingRs, MappingsFileRs,
    ModuleMappingRs,
};
use crate::store::{
    cache_dir_for, collect_source_files_rs, collect_target_files_rs, find_project_root_rs,
    index_symbols_to_parse_db,
};
use crate::symbols::{collect_symbols_from_source, RustSymbol};
use crate::syntax::parse_extended_selector_rs;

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
    Lint(LintArgs),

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
    #[arg(long, short = 'o')]
    pub output: Option<String>,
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
    /// Max call-chain depth (default: unlimited).
    #[arg(long)]
    pub max_chain_depth: Option<usize>,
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
    pub json: bool,
}

#[derive(Args, Debug)]
pub struct LintArgs {
    #[command(flatten)]
    pub check: CheckArgs,
    /// Apply each rule's `fix` / `replace` template (writes files).
    #[arg(long)]
    pub fix: bool,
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
            if Path::new(file).is_file() {
                return find_project_root_rs(Path::new(file));
            }
        }
    }
    project_root_from(project)
}

// Directory search and replacement follow the Python CLI's default.
// collect_target_files_rs still accepts any explicitly named file.
fn default_extensions() -> Vec<&'static str> {
    crate::scope::config_for_ext("py").language.file_extensions.iter().map(String::as_str).collect()
}

fn resolve_input_files(paths: &[String], extensions: &[&str]) -> Vec<String> {
    if paths.is_empty() {
        let cwd = std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
        return collect_target_files_rs(&cwd, extensions);
    }
    let mut out = Vec::new();
    for p in paths {
        out.extend(collect_target_files_rs(Path::new(p), extensions));
    }
    out.sort();
    out.dedup();
    out
}

fn file_extension(file: &str) -> &str {
    Path::new(file).extension().and_then(|e| e.to_str()).unwrap_or("py")
}

fn pattern_files(paths: &[String]) -> Result<Vec<String>, String> {
    let files = resolve_input_files(paths, &default_extensions());
    if let Some(first) = files.first() {
        let expected = language_of(first);
        if files.iter().any(|file| language_of(file) != expected) {
            return Err("Mixed-language file arguments require separate commands".into());
        }
    }
    Ok(files)
}

fn has_namespaces(file: &str) -> bool {
    crate::scope::config_for_ext(file_extension(file)).symbols.namespaces.is_some()
}

/// Match the Python CLI's flat, qualified declaration records, including the
/// original selector so clients can request components without rebuilding it.
fn declaration_info(file: &str, sym: &RustSymbol) -> Value {
    let mut row = json!({
        "path": format!("{file}::{}", sym.path.join(".")),
        "name": sym.name, "kind": sym.kind, "line": sym.line, "end_line": sym.end_line,
    });
    if !sym.param_names.is_empty() {
        row["parameters"] = json!(sym.param_names);
    }
    if let Some(returns) = &sym.returns {
        row["returns"] = json!(returns);
    }
    if !sym.decorators.is_empty() {
        row["decorators"] = json!(sym.decorators.iter().map(|d| format!("@{d}")).collect::<Vec<_>>());
    }
    row
}

fn print_symbols_tree(file: &str, syms: &[RustSymbol], indent: usize, max_depth: usize) {
    if indent == 0 && has_namespaces(file) {
        println!("\nModule: {file}");
        if max_depth > 0 {
            for sym in syms {
                let sig = sym.signature.as_ref().map(|s| format!(" {s}")).unwrap_or_default();
                let end = if sym.line == sym.end_line { String::new() } else { format!("-L{}", sym.end_line) };
                println!("  {} {}{sig}  [L{}{end}]", sym.kind, sym.path.join("."), sym.line);
            }
        }
        return;
    }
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

/// Reject a value this binary does not implement instead of silently
/// treating it as the default.
fn require_one_of(flag: &str, value: &str, supported: &[&str]) -> Result<(), String> {
    if supported.contains(&value) {
        return Ok(());
    }
    Err(format!(
        "{flag} {value:?} is not supported by the native binary (supported: {})",
        supported.join(", ")
    ))
}

fn run_find(args: FindArgs) -> Result<i32, String> {
    let output = args.output.as_deref();
    let is_json = args.json || output == Some("json");
    let q = args.query.trim();
    let output_in = |mode: &str, supported: &[&str]| -> Result<(), String> {
        if let Some(output) = output {
            require_one_of(&format!("--output for a {mode} query:"), output, supported)?;
        }
        Ok(())
    };
    let pattern_only = |mode: &str| -> Result<(), String> {
        if args.within.is_some() || args.not_within.is_some() {
            return Err(format!("--within / --not-within apply to pattern queries, not to a {mode} query"));
        }
        Ok(())
    };

    // The scoped form "find name file" uses the same parser as file::name.
    let expression = args.paths.first().is_some_and(|file| {
        crate::syntax::is_scoped_expression(q, file_extension(file))
    });
    let scoped = match args.paths.as_slice() {
        [file] if has_namespaces(file) && !expression && !q.contains("::") => {
            Some(format!("{file}::{q}"))
        }
        files if files.len() > 1
            && !expression
            && !q.contains("::")
            && !q.contains('$')
            && files.iter().all(|f| has_namespaces(f)) =>
        {
            return Err("Multiple file scopes are only supported for pattern searches.".into());
        }
        _ => None,
    };
    let q = scoped.as_deref().unwrap_or(q);
    // In JSON queries --depth filters the declaration depth. Namespace
    // commands qualify names, but their declarations all have depth one.
    let exclude_declarations = |file: &str| {
        is_json && args.depth.is_some_and(|depth| depth != 1) && has_namespaces(file)
    };
    if q.contains("::") && !expression {
        pattern_only("selector")?;
        let sel = parse_extended_selector_rs(q)?;
        if sel.component.is_some() {
            output_in("component", &["code", "json"])?;
        } else {
            output_in("symbol", &["summary", "code", "json"])?;
        }
        let content = std::fs::read_to_string(&sel.file_path)
            .map_err(|e| format!("failed to read {}: {e}", sel.file_path))?;
        let ext = file_extension(&sel.file_path);
        if exclude_declarations(&sel.file_path) {
            println!("[]");
            return Ok(0);
        }
        if let Some(ref comp) = sel.component {
            let text = component_text_rs(&content, &sel, ext)?;
            if is_json && has_namespaces(&sel.file_path) {
                println!("{}", json!([{"symbol": sel.symbol_path.join("."), "value": text}]));
            } else if is_json {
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
        let qualified = has_namespaces(&sel.file_path);
        if is_json && qualified {
            let rows: Vec<_> = syms.iter().map(|s| declaration_info(&sel.file_path, s)).collect();
            println!("{}", json!(rows));
        } else if is_json {
            println!("{}", serde_json::to_string_pretty(&syms).unwrap_or_default());
        } else if qualified && sel.symbol_path.is_empty() && output != Some("summary") {
            return Err("Expected a symbol after :: or --output=summary".into());
        } else if output == Some("code") || (qualified && output != Some("summary")) {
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
        pattern_only("file summary")?;
        output_in("file summary", &["summary", "json"])?;
        if q_path.is_dir() && is_json {
            return Err("JSON directory summaries are unsupported by the native binary".into());
        }
        let files = collect_target_files_rs(q_path, &default_extensions());
        let max_depth = args.depth.unwrap_or(usize::MAX);
        let mut entries = Vec::new();
        for file in &files {
            let content = match std::fs::read_to_string(file) {
                Ok(content) => content,
                Err(e) if files.len() > 1 => {
                    eprintln!("warning: failed to read {file}: {e}");
                    continue;
                }
                Err(e) => return Err(format!("failed to read {file}: {e}")),
            };
            if exclude_declarations(file) {
                continue;
            }
            let syms = collect_symbols_from_source(&content, max_depth, &None, file_extension(file));
            if !is_json {
                print_symbols_tree(file, &syms, 0, max_depth);
            } else if has_namespaces(file) {
                entries.extend(syms.iter().map(|sym| declaration_info(file, sym)));
            } else {
                entries.push(json!({ "file": file, "symbols": syms }));
            }
        }
        if is_json {
            println!("{}", json!(entries));
        }
        return Ok(0);
    }

    // 3. Pattern mode
    output_in("pattern", &["location", "code", "json", "count"])?;
    let files = pattern_files(&args.paths)?;
    let code = !is_json && matches!(output, None | Some("code"));
    use crate::refactor::MatchOutput;
    let matches = crate::refactor::find_pattern_matches(
        q, &files, args.within.as_deref(), args.not_within.as_deref(),
        if code { MatchOutput::Lines } else { MatchOutput::Exact },
    )?;
    if is_json && !files.is_empty() && files.iter().all(|f| has_namespaces(f)) {
        let rows: Vec<_> = matches.iter().map(|m| json!({
            "file": m.file, "line": m.line, "code": m.matched_text.trim(), "captures": m.captures,
        })).collect();
        println!("{}", json!({"count": rows.len(), "matches": rows}));
    } else if is_json {
        println!("{}", serde_json::to_string_pretty(&matches).unwrap_or_default());
    } else if output == Some("count") {
        println!("{}", matches.len());
    } else {
        for m in &matches {
            let end = crate::refactor::last_match_line(m.line, m.end_line, m.end_column);
            if !code {
                println!("{}:{}", m.file, m.line);
            } else if m.line == end {
                println!("{}:{}\n{}", m.file, m.line, m.matched_text);
            } else {
                println!("{}:{}-{}\n{}", m.file, m.line, end, m.matched_text);
            }
        }
    }
    Ok(0)
}

fn run_replace(args: ReplaceArgs) -> Result<i32, String> {
    let files = pattern_files(&args.paths)?;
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
    edit: SelectorEdit<'_>,
    apply: bool,
    as_json: bool,
) -> Result<i32, String> {
    let sel = parse_extended_selector_rs(selector)?;
    let content = std::fs::read_to_string(&sel.file_path)
        .map_err(|e| format!("failed to read {}: {e}", sel.file_path))?;
    let ext = file_extension(&sel.file_path);
    let updated = edit_selector_rs(&content, &sel, ext, edit)?;
    let diff = unified_diff_rs(&sel.file_path, &content, &updated);
    if apply && updated != content {
        write_file_atomic_rs(Path::new(&sel.file_path), &updated)?;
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
    if sel.component.is_some() {
        return Err("rename takes a symbol selector without a [component]".to_string());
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
            require_one_of("--format", &args.format, &["plain", "json", "dot"])?;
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
            require_one_of("--output", &args.output, &["symbols", "graph"])?;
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
            require_one_of(
                "--engine",
                &args.engine,
                &["pyrefly", "pyright", "ty", "typescript", "rust-analyzer", "auto"],
            )?;
            if !Path::new(&args.path).exists() {
                return Err(format!("{}: No such file or directory", args.path));
            }
            // Type inference comes from an external engine (pyrefly, pyright,
            // ty, tsc, rust-analyzer). This binary drives none of them, and
            // printing the annotations written in the source as "inferred
            // types" would misreport what was computed.
            Err("`emend analyze types` is not supported by the native binary: it has no \
                 type-engine integration. Use the Python CLI."
                .to_string())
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
            // Sources, sinks and sanitizers of a `trace:` section (and its
            // presets) are not evaluated here; reporting "no flows" for such a
            // config would be a false all-clear.
            let mut unsupported = doc.unsupported_trace.clone();
            unsupported.extend(
                doc.unsupported_rules
                    .iter()
                    .filter(|entry| entry.starts_with("rules."))
                    .cloned(),
            );
            if !unsupported.is_empty() {
                return Err(unsupported_config_error("analyze trace", &cfg_path, &unsupported));
            }
            let files = match args.path.as_deref() {
                Some(p) => collect_target_files_rs(Path::new(p), &[]),
                None => collect_source_files_rs(&root),
            };
            let findings = evaluate_flow_rules(
                &root,
                &files,
                &doc.flows,
                args.interprocedural,
                args.max_chain_depth,
            )?;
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
            require_one_of("--format", &args.format, &["text", "json", "dot"])?;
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
            require_one_of("--mode", &args.mode, &["all", "exact", "sequence"])?;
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

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum CheckMode {
    Lint,
    Policy,
    Check,
}

fn unsupported_config_error(command: &str, config: &Path, entries: &[String]) -> String {
    format!(
        "`emend {command}` in the native binary cannot evaluate these settings of {}:\n  {}\n\
         No result is reported for a configuration that was only partly evaluated; \
         use the Python CLI for it.",
        config.display(),
        entries.join("\n  ")
    )
}

/// The language a file is analysed as (`[language] name` of its config).
fn language_of(path: &str) -> &'static str {
    crate::scope::config_for_ext(file_extension(path)).language.name.as_str()
}

/// Files a rule applies to: its `language:` and `files:` scope, minus `exclude` globs.
fn rule_files(
    files: &[String],
    languages: &[String],
    globs: &[String],
    exclude: &[String],
    root: &str,
) -> Vec<String> {
    files
        .iter()
        .filter(|f| languages.is_empty() || languages.iter().any(|l| l == language_of(f)))
        .filter(|f| globs.is_empty() || globs.iter().any(|g| path_matches_glob_rs(f, g, Some(root))))
        .filter(|f| !exclude.iter().any(|g| path_matches_glob_rs(f, g, Some(root))))
        .cloned()
        .collect()
}

/// Evaluate `flows-from` / `flows-to` / `not-through` rules over `files`.
///
/// Every pattern must compile and the fact database must open: a rule that
/// could not be evaluated is an error, never an empty result.
fn evaluate_flow_rules(
    root: &Path,
    files: &[String],
    rules: &[FlowRuleRs],
    interprocedural: bool,
    max_chain_depth: Option<usize>,
) -> Result<Vec<Value>, String> {
    let mut findings = Vec::new();
    if rules.is_empty() {
        return Ok(findings);
    }
    let root_str = root.to_string_lossy().to_string();
    let mut db = NativeFactDb::open_or_build(root)?;
    let engine = db.build_flow_engine_native(interprocedural)?;
    type Span = (String, usize, usize, String, Vec<(String, usize, usize, String)>);
    let to_spans = |ms: &[crate::refactor::PatternMatchRs]| -> Vec<Span> {
        ms.iter()
            .map(|m| {
                let abs = std::fs::canonicalize(&m.file).unwrap_or_else(|_| PathBuf::from(&m.file));
                let rel = abs
                    .strip_prefix(root)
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
    for rule in rules {
        let scope = rule_files(files, &rule.languages, &rule.files, &rule.exclude_paths, &root_str);
        let matches_of = |patterns: &[String]| -> Result<Vec<crate::refactor::PatternMatchRs>, String> {
            let mut all = Vec::new();
            for pattern in patterns {
                all.extend(
                    find_pattern_in_files_rs(pattern, &scope, None, None)
                        .map_err(|e| format!("rule {}: {e}", rule.name))?,
                );
            }
            Ok(all)
        };
        let src_matches = matches_of(&rule.sources)?;
        let sink_matches = matches_of(&rule.sinks)?;
        let san_matches = matches_of(&rule.sanitizers)?;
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
        let hits = engine.evaluate_simple(&src_inputs, &sink_nodes, &san_inputs, max_chain_depth);
        for h in hits {
            let source = &src_matches[res_src[h.source_idx].0];
            let sink = &sink_matches[res_sink[h.sink_idx].0];
            findings.push(json!({
                "rule": rule.name,
                "message": rule.message,
                "severity": rule.severity,
                "source_file": source.file,
                "source_line": source.line,
                "sink_file": sink.file,
                "sink_line": sink.line,
                "sink_col": sink.column,
                "via_call": h.via_call,
                "witness": h.path,
            }));
        }
    }
    Ok(findings)
}

/// The files among `files` that contain `noqa` suppression comments.
///
/// The Python engine drops a violation whose statement carries `# noqa` or
/// `# noqa: emend:<rule>`. Suppressions are not evaluated here, so for such a
/// file this binary would report (and `--fix` would rewrite) code the
/// reference implementation leaves alone. Callers refuse instead.
fn files_with_noqa<'a>(files: impl Iterator<Item = &'a str>, root: &Path) -> Vec<String> {
    let mut found = std::collections::BTreeSet::new();
    for file in files {
        let raw = Path::new(file);
        let path = if raw.is_absolute() {
            raw.to_path_buf()
        } else {
            let under_root = root.join(raw);
            if under_root.is_file() {
                under_root
            } else {
                raw.to_path_buf()
            }
        };
        if std::fs::read_to_string(&path)
            .is_ok_and(|text| text.to_ascii_lowercase().contains("noqa"))
        {
            found.insert(file.to_string());
        }
    }
    found.into_iter().collect()
}

fn violation(
    rule: &str,
    kind: &str,
    severity: &str,
    message: &str,
    file: &str,
    line: usize,
    col: usize,
) -> Value {
    json!({
        "rule": rule,
        "kind": kind,
        "severity": severity,
        "message": message,
        "file": file,
        "line": line,
        "col": col,
    })
}

fn run_check(mode: CheckMode, args: &CheckArgs, fix: bool) -> Result<i32, String> {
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

    let command_name = match mode {
        CheckMode::Lint => "lint",
        CheckMode::Policy => "policy",
        CheckMode::Check => "check",
    };

    // Refuse unsupported config sections BEFORE running `--fix` or emitting
    // partial results.
    let mut unsupported_cfg = Vec::new();
    if mode != CheckMode::Lint {
        unsupported_cfg.extend(doc.unsupported_policies.iter().cloned());
    }
    unsupported_cfg.extend(doc.unsupported_rules.iter().cloned());
    if !unsupported_cfg.is_empty() {
        return Err(unsupported_config_error(command_name, &cfg_path, &unsupported_cfg));
    }

    if mode == CheckMode::Policy {
        let has_unified = !doc.patterns.is_empty()
            || !doc.flows.is_empty()
            || !doc.datalog.is_empty()
            || doc.deadcode.is_some()
            || doc.duplicates.is_some();
        if !has_unified {
            if args.json {
                println!("[]");
            } else {
                println!("No policy violations found.");
            }
            return Ok(0);
        }
    }

    let files = resolve_input_files(&args.paths, &[]);
    let root_str = root.to_string_lossy().to_string();
    let wanted = |name: &str| args.rule.as_deref().is_none_or(|want| want == name);
    let mut violations: Vec<Value> = Vec::new();

    if fix {
        // Before anything is written: no fix may touch a file with `noqa`
        // comments, whichever rule it belongs to.
        let mut to_fix: Vec<String> = Vec::new();
        for rule in doc.patterns.iter().filter(|r| wanted(&r.name) && r.replace.is_some()) {
            let scope = rule_files(&files, &rule.languages, &rule.files, &[], &root_str);
            let hits = find_pattern_in_files_rs(
                &rule.find,
                &scope,
                rule.inside.as_deref(),
                rule.not_inside.as_deref(),
            )
            .map_err(|e| format!("rule {}: {e}", rule.name))?;
            to_fix.extend(hits.into_iter().map(|h| h.file));
        }
        let suppressed = files_with_noqa(to_fix.iter().map(String::as_str), &root);
        if !suppressed.is_empty() {
            return Err(format!(
                "--fix would rewrite files that use `noqa` suppression comments, which the \
                 native binary does not evaluate; nothing written:\n  {}",
                suppressed.join("\n  ")
            ));
        }
    }

    for rule in doc.patterns.iter().filter(|r| wanted(&r.name)) {
        let scope = rule_files(&files, &rule.languages, &rule.files, &[], &root_str);
        if fix {
            if let Some(ref template) = rule.replace {
                replace_pattern_in_files_rs(
                    &rule.find,
                    template,
                    &scope,
                    rule.inside.as_deref(),
                    rule.not_inside.as_deref(),
                    true,
                )
                .map_err(|e| format!("rule {}: {e}", rule.name))?;
            }
        }
        // After a fix this reports what is left, like any other run.
        let hits = find_pattern_in_files_rs(
            &rule.find,
            &scope,
            rule.inside.as_deref(),
            rule.not_inside.as_deref(),
        )
        .map_err(|e| format!("rule {}: {e}", rule.name))?;
        for h in hits {
            let mut v = violation(&rule.name, "match", &rule.severity, &rule.message, &h.file, h.line, h.column);
            v["matched_text"] = json!(h.matched_text);
            violations.push(v);
        }
    }

    let flow_rules: Vec<FlowRuleRs> = doc.flows.iter().filter(|r| wanted(&r.name)).cloned().collect();
    // Lint flow rules follow calls, as the Python lint engine does.
    for f in evaluate_flow_rules(&root, &files, &flow_rules, true, None)? {
        let mut v = violation(
            f["rule"].as_str().unwrap_or(""),
            "flow",
            f["severity"].as_str().unwrap_or("warning"),
            f["message"].as_str().unwrap_or(""),
            f["sink_file"].as_str().unwrap_or(""),
            f["sink_line"].as_u64().unwrap_or(0) as usize,
            f["sink_col"].as_u64().unwrap_or(0) as usize,
        );
        v["source_file"] = f["source_file"].clone();
        v["source_line"] = f["source_line"].clone();
        v["witness"] = f["witness"].clone();
        violations.push(v);
    }

    let datalog_rules: Vec<_> = doc.datalog.iter().filter(|r| wanted(&r.name)).collect();
    if !datalog_rules.is_empty() {
        let mut db = NativeFactDb::open_or_build(&root)?;
        for rule in datalog_rules {
            // A query that fails was not evaluated; that is an error, not "no rows".
            let res = db
                .run_datalog(&rule.query, &FxHashMap::default())
                .map_err(|e| format!("rule {}: datalog query failed: {e}", rule.name))?;
            let column = |names: &[&str]| res.headers.iter().position(|h| names.contains(&h.as_str()));
            let file_col = column(&["file_path", "file"]);
            let line_col = column(&["line"]);
            for row in &res.rows {
                let cols: Vec<Value> = row.iter().map(|c| c.to_json()).collect();
                let file = file_col
                    .and_then(|i| cols.get(i))
                    .and_then(|v| v.as_str())
                    .unwrap_or("");
                let line = line_col
                    .and_then(|i| cols.get(i))
                    .and_then(|v| v.as_u64())
                    .unwrap_or(0) as usize;
                let mut v = violation(&rule.name, "datalog", &rule.severity, &rule.message, file, line, 0);
                v["row"] = json!(cols);
                violations.push(v);
            }
        }
    }

    if let Some(rule) = doc.deadcode.as_ref().filter(|r| wanted(&r.name)) {
        let mut db = NativeFactDb::open_or_build(&root)?;
        // Like the Python rule: symbols nothing refers to, not also the
        // symbols that only such dead code refers to.
        let (dead, _) = db.dead_code_filtered(
            rule.kind.as_deref(),
            rule.include_private,
            &rule.exclude_paths,
            &rule.entry_point_decorators,
            &rule.entry_point_names,
            false,
        )?;
        for (fp, name, _qn, _kind, line, _end, _parent, _decorators) in dead {
            let message = format!("{}: {name}", rule.message);
            violations.push(violation(&rule.name, "deadcode", "warning", &message, &fp, line.max(0) as usize, 0));
        }
    }

    if let Some(rule) = doc.duplicates.as_ref().filter(|_| wanted("duplicate-code")) {
        let clusters =
            find_duplicates_in_files_rs(&files, &rule.mode, rule.min_lines, rule.min_score, 50);
        for c in clusters {
            let mut cluster_files: Vec<&str> = c.members.iter().map(|m| m.file.as_str()).collect();
            cluster_files.sort_unstable();
            cluster_files.dedup();
            if rule.cross_file_only && cluster_files.len() < 2 {
                continue;
            }
            for (idx, member) in c.members.iter().enumerate() {
                let Some(other) = c.members.iter().enumerate().find(|(j, _)| *j != idx).map(|(_, m)| m)
                else {
                    continue;
                };
                let message = format!(
                    "{}: {} (also at {}:{})",
                    rule.message, c.explanation, other.file, other.start_line
                );
                violations.push(violation(
                    "duplicate-code",
                    "duplicate-code",
                    "warning",
                    &message,
                    &member.file,
                    member.start_line,
                    0,
                ));
            }
        }
    }

    violations.sort_by(|a, b| {
        let key = |v: &Value| {
            (
                v["file"].as_str().unwrap_or("").to_string(),
                v["line"].as_u64().unwrap_or(0),
                v["col"].as_u64().unwrap_or(0),
                v["rule"].as_str().unwrap_or("").to_string(),
            )
        };
        key(a).cmp(&key(b))
    });

    // Check for `noqa` suppression comments BEFORE printing violations so a
    // refused run never prints misleading output to stdout.
    let reported = violations.iter().filter_map(|v| v["file"].as_str());
    let noqa_issues: Vec<String> = files_with_noqa(reported, &root)
        .into_iter()
        .map(|file| format!("`noqa` suppression comments in {file}"))
        .collect();
    if !noqa_issues.is_empty() {
        return Err(unsupported_config_error(command_name, &cfg_path, &noqa_issues));
    }

    if args.json {
        println!("{}", serde_json::to_string_pretty(&violations).unwrap_or_default());
    } else if mode == CheckMode::Policy && violations.is_empty() {
        println!("No policy violations found.");
    } else {
        for v in &violations {
            println!(
                "{}:{}:{}: [{}:{}] {}",
                v["file"].as_str().unwrap_or(""),
                v["line"].as_u64().unwrap_or(0),
                v["col"].as_u64().unwrap_or(0),
                v["kind"].as_str().unwrap_or(""),
                v["rule"].as_str().unwrap_or(""),
                v["message"].as_str().unwrap_or(""),
            );
        }
    }
    Ok(if violations.is_empty() { 0 } else { 1 })
}

fn print_mappings(hits: &[IdentifierMappingRs], as_json: bool) {
    if as_json {
        println!("{}", serde_json::to_string_pretty(hits).unwrap_or_default());
    } else {
        for m in hits {
            println!(
                "{} -> {} [{}]",
                m.source_identifier, m.target_identifier, m.relationship
            );
        }
    }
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
            let mut store = MappingsFileRs::load(&root)?;
            store.add_mapping(&IdentifierMappingRs {
                source_project: root
                    .file_name()
                    .and_then(|n| n.to_str())
                    .unwrap_or("local")
                    .to_string(),
                source_identifier: source,
                target_project: target_repo.unwrap_or_default(),
                target_identifier: target,
                relationship,
                ..Default::default()
            });
            store.save()?;
            Ok(0)
        }
        MapSub::AddModule {
            source_prefix,
            target_repo,
            target_prefix,
            project,
        } => {
            let root = project_root_from(project.as_deref());
            let mut store = MappingsFileRs::load(&root)?;
            store.add_module_mapping(&ModuleMappingRs {
                module_prefix: source_prefix,
                repo: target_repo,
                subpath: target_prefix,
                ..Default::default()
            });
            store.save()?;
            Ok(0)
        }
        MapSub::Lookup {
            query,
            project,
            json: as_json,
        } => {
            let root = project_root_from(project.as_deref());
            let store = MappingsFileRs::load(&root)?;
            print_mappings(&store.lookup(&query), as_json);
            Ok(0)
        }
        MapSub::Search {
            query,
            project,
            json: as_json,
        } => {
            let root = project_root_from(project.as_deref());
            let store = MappingsFileRs::load(&root)?;
            print_mappings(&store.search(&query), as_json);
            Ok(0)
        }
        MapSub::Rm {
            source,
            target,
            project,
        } => {
            let root = project_root_from(project.as_deref());
            let mut store = MappingsFileRs::load(&root)?;
            if store.remove_mappings(&source, target.as_deref()) == 0 {
                // Nothing matched: leave the file exactly as it is.
                eprintln!("No mappings found for '{source}'.");
                return Ok(1);
            }
            store.save()?;
            Ok(0)
        }
        MapSub::RmModule {
            source_prefix,
            target_repo,
            project,
        } => {
            let root = project_root_from(project.as_deref());
            let mut store = MappingsFileRs::load(&root)?;
            if store.remove_module_mappings(&source_prefix, target_repo.as_deref()) == 0 {
                eprintln!("Module mapping '{source_prefix}' not found.");
                return Ok(1);
            }
            store.save()?;
            Ok(0)
        }
        MapSub::ListModules {
            project,
            json: as_json,
        } => {
            let root = project_root_from(project.as_deref());
            let modules = MappingsFileRs::load(&root)?.module_mappings();
            if as_json {
                println!("{}", serde_json::to_string_pretty(&modules).unwrap_or_default());
            } else {
                for m in &modules {
                    if !m.repo.is_empty() {
                        println!("{} -> {}:{}", m.module_prefix, m.repo, m.subpath);
                    } else {
                        println!("{} -> {}", m.module_prefix, m.local_path);
                    }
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
            let files = collect_source_files_rs(&root);
            for file in &files {
                let ext = file_extension(file).to_lowercase();
                if crate::scope::config_for_ext(&ext).language.compiler_references {
                    return Err(format!(
                        "compiler-backed .{ext} project analysis is unsupported by the native binary"
                    ));
                }
            }
            let stats = index_symbols_to_parse_db(&root, &[])?;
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
            EditSub::Set(args) => run_selector_edit(
                &args.selector,
                SelectorEdit::Set(&args.value),
                args.apply,
                args.json,
            ),
            EditSub::Rm(args) | EditSub::Delete(args) => {
                run_selector_edit(&args.selector, SelectorEdit::Remove, args.apply, args.json)
            }
            EditSub::Add(args) => run_selector_edit(
                &args.selector,
                SelectorEdit::Add(&args.value),
                args.apply,
                args.json,
            ),
            EditSub::Rename(args) => run_rename(args),
        },
        Commands::Analyze { sub } => run_analyze(sub),
        Commands::Lint(args) => run_check(CheckMode::Lint, &args.check, args.fix),
        Commands::Policy(args) => run_check(CheckMode::Policy, &args, false),
        Commands::Check(args) => run_check(CheckMode::Check, &args, false),
        Commands::Map { sub } => run_map(sub),
        Commands::Tool { sub } => run_tool(sub),
        Commands::Replace(args) => run_replace(args),
        Commands::Rename(args) => run_rename(args),
        Commands::Rm(args) => {
            run_selector_edit(&args.selector, SelectorEdit::Remove, args.apply, args.json)
        }
    };
    match res {
        Ok(code) => code,
        // 1 means "ran and found violations"; a failure to run is 2, as in the Python CLI.
        Err(msg) => {
            eprintln!("error: {msg}");
            2
        }
    }
}
