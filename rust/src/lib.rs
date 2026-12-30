//! emend_core: Fast Rust static analysis, pattern matching, refactoring, and
//! Datalog/flow engine for emend.
//!
//! Compiles either as:
//! - A Python extension module (`--features python`, default) via PyO3/maturin, or
//! - A pure-Rust library (`--no-default-features`) linked into the standalone
//!   `emend` CLI / Editor Server / MCP binary (`--features cli`).

#[cfg(feature = "python")]
use pyo3::prelude::*;
#[cfg(feature = "python")]
use rayon::prelude::*;
#[cfg(feature = "python")]
use std::path::{Path, PathBuf};

pub mod cfg;
#[cfg(feature = "cli")]
pub mod cli;
pub mod datalog;
mod namespaces;
pub mod dsl;
pub mod duplicate;
pub mod editor_search;
pub mod editor_server;
pub mod fact_db;
pub mod fact_linker;
pub mod fact_rows;
pub mod flow_blob;
pub mod flow_engine;
mod literals;
pub mod matcher;
pub mod mcp;
pub mod pattern;
pub mod refactor;
pub mod rules_config;
pub mod scanner;
pub mod scope;
pub mod store;
pub mod symbols;
pub mod syntax;
pub mod transform;
pub mod type_oracle;

#[cfg(feature = "python")]
mod cfg_py;
#[cfg(feature = "python")]
mod scope_py;
#[cfg(feature = "python")]
mod transform_py;
#[cfg(feature = "python")]
mod tree_py;

/// A match result returned to Python or native callers.
#[cfg(feature = "python")]
#[pyclass(from_py_object)]
#[derive(Clone, Debug)]
pub struct Match {
    #[pyo3(get)]
    pub file: String,
    #[pyo3(get)]
    pub line: usize,
    #[pyo3(get)]
    pub column: usize,
    #[pyo3(get)]
    pub end_line: usize,
    #[pyo3(get)]
    pub end_column: usize,
    #[pyo3(get)]
    pub matched_text: String,
}

/// A match result returned to native callers (the build without Python).
#[cfg(not(feature = "python"))]
#[derive(Clone, Debug)]
pub struct Match {
    pub file: String,
    pub line: usize,
    pub column: usize,
    pub end_line: usize,
    pub end_column: usize,
    pub matched_text: String,
}

/// Collect all Python files under `root`, skipping common non-project dirs.
///
/// Uses parallel directory walking for speed.
#[cfg(feature = "python")]
#[pyfunction]
fn collect_python_files(root: &str) -> PyResult<Vec<String>> {
    let files = scanner::collect_python_files(Path::new(root));
    Ok(files
        .into_iter()
        .map(|p| p.to_string_lossy().into_owned())
        .collect())
}

/// Collect all files under `root` with specific extensions, skipping non-project dirs.
///
/// Extensions should NOT include the leading dot.
#[cfg(feature = "python")]
#[pyfunction(signature = (root, extensions, skip_dirs=None))]
fn collect_files(
    root: &str,
    extensions: Vec<String>,
    skip_dirs: Option<Vec<String>>,
) -> PyResult<Vec<String>> {
    let exts_ref: Vec<&str> = extensions.iter().map(|s| s.as_str()).collect();
    let skip_dirs = skip_dirs.as_ref();
    let skip_ref: Vec<&str> = skip_dirs.map_or(scanner::SKIP_DIRS.to_vec(), |items| {
        items.iter().map(String::as_str).collect()
    });
    let files = scanner::collect_files(Path::new(root), &exts_ref, &skip_ref);
    Ok(files
        .into_iter()
        .map(|p| p.to_string_lossy().into_owned())
        .collect())
}

/// Find all occurrences of a literal name in Python files using tree-sitter.
///
/// This is the fast path for simple patterns (no metavariables). It parses
/// each file with tree-sitter and finds all `identifier` nodes matching the
/// target name. Files are processed in parallel.
#[cfg(feature = "python")]
#[pyfunction]
fn find_name_in_files(files: Vec<String>, name: &str) -> PyResult<Vec<Match>> {
    let target = name.to_string();
    let results: Vec<Vec<Match>> = files
        .into_par_iter()
        .filter_map(|path| {
            let content = std::fs::read_to_string(&path).ok()?;
            // Fast pre-filter: skip files that don't contain the name
            if !content.contains(&target) {
                return None;
            }
            let matches = pattern::find_identifiers(&content, &target, &path);
            if matches.is_empty() {
                None
            } else {
                Some(matches)
            }
        })
        .collect();
    Ok(results.into_iter().flatten().collect())
}

#[cfg(feature = "python")]
fn read_source_file(path: &str) -> std::io::Result<String> {
    std::fs::read_to_string(path)
        .map_err(|error| std::io::Error::new(error.kind(), format!("Cannot read {path}: {error}")))
}

/// Read files in parallel and return (path, content) for files matching all hints.
///
/// If hints is empty, reads all files (parallel I/O only).
/// All hint strings must appear in the file content (AND logic).
#[cfg(feature = "python")]
#[pyfunction(signature = (files, hints, *, strict=false))]
fn read_and_filter_files(files: Vec<String>, hints: Vec<String>, strict: bool) -> PyResult<Vec<(String, String)>> {
    let results: std::io::Result<Vec<(String, String)>> = files
        .into_par_iter()
        .filter_map(|path| {
            let content = match read_source_file(&path) {
                Ok(content) => content,
                Err(error) if strict => return Some(Err(error)),
                Err(_) => return None,
            };
            for hint in &hints {
                if !content.contains(hint.as_str()) {
                    return None;
                }
            }
            Some(Ok((path, content)))
        })
        .collect();
    Ok(results?)
}

/// Extract all import statements from Python files in parallel.
///
/// Returns a list of `(file_path, list[module_name])` tuples for files that
/// contain at least one import.
#[cfg(feature = "python")]
#[pyfunction]
fn extract_imports(files: Vec<String>) -> PyResult<Vec<(String, Vec<String>)>> {
    let results: Vec<(String, Vec<String>)> = files
        .into_par_iter()
        .filter_map(|path| {
            let content = std::fs::read_to_string(&path).ok()?;
            let modules = pattern::extract_import_modules(&content);
            if modules.is_empty() {
                None
            } else {
                Some((path, modules))
            }
        })
        .collect();
    Ok(results)
}

/// Find files that import or reference a specific target module.
///
/// Parses and scope-indexes each file in parallel using the configured
/// language grammar, returning paths whose scoped imports or qualified
/// references match `target_module`.
#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (files, target_module, project_root=None, module_root=None, root_module_file=None))]
fn files_importing_module(
    files: Vec<String>,
    target_module: &str,
    project_root: Option<&str>,
    module_root: Option<&str>,
    root_module_file: Option<&str>,
) -> PyResult<Vec<String>> {
    let target = target_module.to_string();
    let project = PathBuf::from(project_root.unwrap_or("."));
    let modules = PathBuf::from(module_root.unwrap_or_else(|| project_root.unwrap_or(".")));
    let root_file = root_module_file.map(PathBuf::from);
    let result: std::io::Result<Vec<String>> = files
        .into_par_iter()
        .map(|path| {
            let file = Path::new(&path);
            let ext = file.extension().and_then(|value| value.to_str()).unwrap_or_default();
            let content = read_source_file(&path)?;
            let config = scope::LanguageConfig::load_for_extension(ext, &project)
                .map_err(std::io::Error::other)?;
            let separator = config.qualified_names.module_separator.clone();
            let tree = pattern::parse_by_extension(&content, ext)
                .ok_or_else(|| std::io::Error::other(format!("Cannot parse {path}")))?;
            let mut resolver = scope::ScopeResolver::new_with_module_root(
                config,
                project.clone(),
                modules.clone(),
                root_file.clone(),
            );
            resolver.index_file(file, &content, &tree);
            let matches = resolver.file_scopes.get(file).is_some_and(|scope| {
                scope
                    .scoped_imports
                    .iter()
                    .any(|scoped| scoped.binding.module_path == target)
                    || scope.references.iter().any(|reference| {
                        reference.qn.name == target
                            || reference
                                .qn
                                .name
                                .starts_with(&format!("{target}{separator}"))
                    })
            });
            Ok(matches.then_some(path))
        })
        .filter_map(Result::transpose)
        .collect();
    Ok(result?)
}

/// Collect identifier and attribute positions with the configured grammar.
///
/// Returns a list of (name, line, start_col, end_col) tuples, all 0-indexed
/// (tree-sitter native rows and byte columns).
#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (source, ext="py", project_root="."))]
fn collect_identifier_positions(
    source: &str,
    ext: &str,
    project_root: &str,
) -> PyResult<Vec<(String, usize, usize, usize)>> {
    let config = scope::LanguageConfig::load_for_extension(ext, &PathBuf::from(project_root))
        .map_err(pyo3::exceptions::PyValueError::new_err)?;
    pattern::collect_identifier_positions(source, ext, &config)
        .map_err(pyo3::exceptions::PyValueError::new_err)
}

/// Collect all string literal nodes from source code.
///
/// Returns a list of (start_byte, end_byte, start_line, start_col, end_line, end_col, content)
/// tuples where content is the unquoted inner text of the string.
///
/// Lines are **1-indexed**, columns are **0-indexed UTF-8 byte offsets**.
///
/// The `ext` parameter selects the tree-sitter language (e.g. "py", "ts", "rs").
/// Defaults to "py" if not provided.
#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (source, ext="py"))]
fn collect_string_literals(
    source: &str,
    ext: &str,
) -> PyResult<Vec<(u32, u32, u32, u32, u32, u32, String)>> {
    Ok(pattern::collect_string_literals(source, ext))
}

/// Collect all comment nodes from source code.
///
/// Returns a list of (start_line, start_col, text) tuples where text is the
/// full comment text including the leading comment prefix (e.g. `# ...`).
///
/// Convention exception: `start_line` is **1-indexed**, `start_col` is
/// **0-indexed**, matching `collect_string_literals`.
///
/// The `ext` parameter selects the tree-sitter language (e.g. "py", "ts", "rs").
/// Defaults to "py" if not provided.
#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (source, ext="py"))]
fn collect_comments(source: &str, ext: &str) -> PyResult<Vec<(u32, u32, String)>> {
    Ok(pattern::collect_comments(source, ext))
}

/// Parse a source-text fragment as a single string literal and return its content.
///
/// If `text` (after trimming whitespace) is a single string literal in the given
/// language, returns `Some(content)` with the inner content (quotes stripped).
/// Otherwise returns `None` — e.g. for f-strings, concatenated strings, or
/// non-string expressions.
///
/// The `ext` parameter selects the tree-sitter language (e.g. "py", "ts", "rs").
/// Defaults to "py" if not provided.
#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (text, ext="py"))]
fn parse_string_literal(text: &str, ext: &str) -> PyResult<Option<String>> {
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return Ok(None);
    }
    let literals = pattern::collect_string_literals(trimmed, ext);
    // Require exactly one literal that spans the whole trimmed input.
    if literals.len() != 1 {
        return Ok(None);
    }
    let (start, end, _sl, _sc, _el, _ec, content) = &literals[0];
    if *start as usize != 0 || *end as usize != trimmed.len() {
        return Ok(None);
    }
    Ok(Some(content.clone()))
}

/// The body of `validate_syntax`, for callers inside the crate.
pub fn validate_syntax_rs(code: &str, ext: &str, fragment: bool) -> bool {
    if parses_clean(code, ext) {
        return true;
    }
    if !fragment {
        return false;
    }
    if pattern::compile_fragment(code, ext, scope::config_for_ext(ext), |_, _| ()).is_some() {
        return true;
    }
    if let Some(wrapped) = wrap_as_expression(code, ext) {
        if parses_clean(&wrapped, ext) {
            return true;
        }
    }
    if let Some(wrapped) = wrap_as_statement(code, ext) {
        if parses_clean(&wrapped, ext) {
            return true;
        }
    }
    false
}

/// Check `code` for structural errors reported by tree-sitter.
///
/// Uses tree-sitter to parse the code. Mirrors the permissive "is this a
/// reasonable replacement snippet?" contract: accepts any of (a) parse as
/// top-level, (b) parse wrapped in an expression context, (c) parse wrapped
/// in a statement context. Returns `true` if any form parses cleanly.
/// Set `fragment=false` to validate a complete module without wrappers.
/// This is not compiler validation: grammars may accept invalid indentation
/// or constructs forbidden by the language in their surrounding context.
///
/// The `ext` parameter selects the tree-sitter language (e.g. "py", "ts", "rs").
/// Defaults to "py" if not provided.
#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (code, ext="py", *, fragment=true))]
fn validate_syntax(code: &str, ext: &str, fragment: bool) -> PyResult<bool> {
    Ok(validate_syntax_rs(code, ext, fragment))
}

fn parses_clean(code: &str, ext: &str) -> bool {
    first_syntax_error(code, ext).is_none()
}

fn wrap_as_expression(code: &str, ext: &str) -> Option<String> {
    let cfg = crate::scope::config_for_ext(ext);
    let prefix = &cfg.pattern_matching.expression_prefix;
    if !prefix.is_empty() {
        return Some(format!("{prefix}{code}"));
    }
    match cfg.language.name.as_str() {
        "python" => Some(format!("_ = ({})", code)),
        "rust" => Some(format!("fn __v() {{ let _ = ({}); }}", code)),
        "typescript" => Some(format!("const __v = ({});", code)),
        _ => None,
    }
}

fn wrap_as_statement(code: &str, ext: &str) -> Option<String> {
    match crate::scope::config_for_ext(ext).language.name.as_str() {
        "python" => {
            let indented = code.replace('\n', "\n    ");
            Some(format!("def __v():\n    {}", indented))
        }
        "rust" => Some(format!("fn __v() {{ {} }}", code)),
        "typescript" => Some(format!("function __v() {{ {} }}", code)),
        _ => None,
    }
}

/// First whole-file Tree-sitter issue as (line, character column), both one-based.
#[cfg_attr(feature = "python", pyfunction)]
fn first_syntax_error(code: &str, ext: &str) -> Option<(usize, usize)> {
    let Some(tree) = pattern::parse_raw(code, ext) else {
        return Some((1, 1));
    };
    let blocks = &scope::config_for_ext(ext).cfg.block_nodes;
    let issue = first_issue_node(tree.root_node(), blocks)?;
    let start = issue.start_byte();
    let point = issue.start_position();
    let column = code[start - point.column..start].chars().count();
    Some((point.row + 1, column + 1))
}

fn first_issue_node<'a>(
    root: tree_sitter::Node<'a>,
    blocks: &[String],
) -> Option<tree_sitter::Node<'a>> {
    let mut cursor = root.walk();
    loop {
        let node = cursor.node();
        // Some grammars emit an empty suite instead of a missing node.
        // Empty modules are valid and empty braced blocks have nonzero spans.
        if node.is_error()
            || node.is_missing()
            || (node.start_byte() == node.end_byte()
                && node.parent().is_some()
                && blocks.iter().any(|kind| kind == node.kind()))
        {
            return Some(node);
        }
        if cursor.goto_first_child() {
            continue;
        }
        while !cursor.goto_next_sibling() {
            if !cursor.goto_parent() {
                return None;
            }
        }
    }
}

/// Scan source files in parallel for candidate symbol names occurring inside string literals.
#[cfg(feature = "python")]
#[pyfunction]
fn find_names_in_string_literals(
    py: Python<'_>,
    file_paths: Vec<String>,
    candidate_names: Vec<String>,
) -> PyResult<Vec<String>> {
    Ok(py.detach(|| pattern::find_names_in_string_literals_rs(&file_paths, &candidate_names)))
}

#[cfg(feature = "python")]
#[pyfunction]
fn require_component_range(
    source: &str, selector: syntax::ParsedSelector, ext: &str,
) -> PyResult<(usize, usize)> {
    refactor::require_component_range_rs(source, &selector, ext)
        .map_err(pyo3::exceptions::PyValueError::new_err)
}

#[cfg(feature = "python")]
#[pyfunction]
fn component_text(source: &str, selector: syntax::ParsedSelector, ext: &str) -> PyResult<String> {
    refactor::component_text_rs(source, &selector, ext)
        .map_err(pyo3::exceptions::PyValueError::new_err)
}

#[cfg(feature = "python")]
#[pyfunction]
fn set_components(
    source: &str, selectors: Vec<syntax::ParsedSelector>, value: &str, ext: &str,
) -> PyResult<String> {
    refactor::set_components_rs(source, &selectors, value, ext)
        .map_err(pyo3::exceptions::PyValueError::new_err)
}

/// Python module definition.
#[cfg(feature = "python")]
#[pymodule(gil_used = false)]
fn emend_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Match>()?;
    m.add_function(wrap_pyfunction!(collect_python_files, m)?)?;
    m.add_function(wrap_pyfunction!(collect_files, m)?)?;
    m.add_function(wrap_pyfunction!(find_name_in_files, m)?)?;
    m.add_function(wrap_pyfunction!(read_and_filter_files, m)?)?;
    m.add_function(wrap_pyfunction!(extract_imports, m)?)?;
    m.add_function(wrap_pyfunction!(files_importing_module, m)?)?;
    m.add_function(wrap_pyfunction!(scope::resolve_node_import, m)?)?;
    m.add_function(wrap_pyfunction!(symbols::collect_symbols_batch, m)?)?;
    m.add_function(wrap_pyfunction!(symbols::collect_symbols_from_str, m)?)?;
    m.add_function(wrap_pyfunction!(syntax::is_scoped_expression, m)?)?;
    m.add_function(wrap_pyfunction!(namespaces::declaration_ranges, m)?)?;
    m.add_function(wrap_pyfunction!(require_component_range, m)?)?;
    m.add_function(wrap_pyfunction!(component_text, m)?)?;
    m.add_function(wrap_pyfunction!(set_components, m)?)?;
    m.add_function(wrap_pyfunction!(symbols::get_symbol_component_range, m)?)?;
    m.add_function(wrap_pyfunction!(symbols::get_symbol_component_list_items, m)?)?;
    m.add_function(wrap_pyfunction!(symbols::get_statement_ranges, m)?)?;
    m.add_function(wrap_pyfunction!(collect_identifier_positions, m)?)?;
    m.add_function(wrap_pyfunction!(collect_string_literals, m)?)?;
    m.add_function(wrap_pyfunction!(collect_comments, m)?)?;
    m.add_function(wrap_pyfunction!(parse_string_literal, m)?)?;
    m.add_function(wrap_pyfunction!(validate_syntax, m)?)?;
    m.add_function(wrap_pyfunction!(first_syntax_error, m)?)?;
    m.add_function(wrap_pyfunction!(refactor::is_reserved_binding, m)?)?;
    m.add_function(wrap_pyfunction!(matcher::find_pattern_in_files, m)?)?;
    m.add_function(wrap_pyfunction!(matcher::find_pattern_spans_in_files, m)?)?;
    m.add_function(wrap_pyfunction!(matcher::find_multi_pattern_spans_in_files, m)?)?;
    m.add_function(wrap_pyfunction!(matcher::find_multi_patterns_in_files, m)?)?;
    m.add_function(wrap_pyfunction!(matcher::compile_pattern_treesitter, m)?)?;
    m.add_class::<scope_py::PyScopeResolver>()?;
    m.add_class::<transform_py::PyFileTransform>()?;
    m.add_class::<fact_db::PyFactDb>()?;
    m.add_class::<fact_linker::PyModuleCatalog>()?;
    m.add_function(wrap_pyfunction!(fact_linker::normalize_qn, m)?)?;
    m.add_class::<cfg_py::PyCfg>()?;
    m.add_function(wrap_pyfunction!(cfg_py::build_cfgs, m)?)?;
    m.add_function(wrap_pyfunction!(cfg_py::build_flow_facts, m)?)?;
    m.add_function(wrap_pyfunction!(fact_rows::extract_file_fact_rows, m)?)?;
    m.add_function(wrap_pyfunction!(fact_rows::extract_exported_names, m)?)?;
    m.add_function(wrap_pyfunction!(flow_blob::encode_flow_facts, m)?)?;
    m.add_function(wrap_pyfunction!(flow_blob::decode_flow_events, m)?)?;
    m.add_function(wrap_pyfunction!(flow_blob::decode_flow_edges, m)?)?;
    m.add_function(wrap_pyfunction!(flow_blob::decode_flow_facts, m)?)?;
    m.add_class::<flow_engine::PyFlowEngine>()?;
    m.add_class::<tree_py::PyTree>()?;
    m.add_class::<tree_py::PyNode>()?;
    m.add_function(wrap_pyfunction!(tree_py::parse_source, m)?)?;
    m.add_function(wrap_pyfunction!(tree_py::parse_file, m)?)?;
    m.add_function(wrap_pyfunction!(syntax::parse_pattern_metavars, m)?)?;
    m.add_function(wrap_pyfunction!(syntax::replace_pattern_metavars, m)?)?;
    m.add_function(wrap_pyfunction!(syntax::parse_extended_selector, m)?)?;
    m.add_function(wrap_pyfunction!(duplicate::build_duplicate_payload, m)?)?;
    m.add_function(wrap_pyfunction!(duplicate::build_duplicate_payloads_batch, m)?)?;
    m.add_function(wrap_pyfunction!(duplicate::extract_duplicate_payloads_from_paths, m)?)?;
    m.add_function(wrap_pyfunction!(duplicate::cluster_exact_duplicates, m)?)?;
    m.add_function(wrap_pyfunction!(duplicate::cluster_sequence_duplicates, m)?)?;
    m.add_function(wrap_pyfunction!(find_names_in_string_literals, m)?)?;
    m.add_function(wrap_pyfunction!(dsl::detect_dsl_regions, m)?)?;
    m.add_function(wrap_pyfunction!(dsl::extract_sql_symbols, m)?)?;
    m.add_function(wrap_pyfunction!(dsl::extract_jinja_symbols, m)?)?;
    m.add_function(wrap_pyfunction!(dsl::extract_graphql_symbols, m)?)?;
    m.add_function(wrap_pyfunction!(dsl::index_classes_and_tablenames, m)?)?;
    m.add_function(wrap_pyfunction!(dsl::extract_regex_named_groups, m)?)?;
    m.add_function(wrap_pyfunction!(dsl::find_regex_group_references, m)?)?;
    m.add_function(wrap_pyfunction!(editor_search::split_identifier, m)?)?;
    m.add_function(wrap_pyfunction!(editor_search::is_fuzzy_subsequence, m)?)?;
    m.add_function(wrap_pyfunction!(editor_search::score_file, m)?)?;
    m.add_function(wrap_pyfunction!(editor_search::score_symbol, m)?)?;
    m.add_function(wrap_pyfunction!(editor_search::normalize_partial_pattern, m)?)?;
    m.add_function(wrap_pyfunction!(editor_search::rebuild_fts_db, m)?)?;
    m.add_function(wrap_pyfunction!(editor_search::search_symbols_db, m)?)?;
    m.add_function(wrap_pyfunction!(editor_search::filter_and_score_files, m)?)?;
    m.add_function(wrap_pyfunction!(store::compact_sqlite_db, m)?)?;
    m.add_function(wrap_pyfunction!(store::find_project_root_native, m)?)?;
    m.add_function(wrap_pyfunction!(store::resolve_shared_data_root_native, m)?)?;
    m.add_function(wrap_pyfunction!(type_oracle::parse_type_string_native, m)?)?;
    m.add_function(wrap_pyfunction!(type_oracle::split_type_balanced, m)?)?;
    m.add_function(wrap_pyfunction!(rules_config::path_matches_glob_native, m)?)?;
    Ok(())
}
