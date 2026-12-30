//! Tree-sitter-based pattern matching.

use crate::scope::{config_for_ext, LanguageConfig};
use crate::Match;
use tree_sitter::{Node, Parser, Tree};

/// JSX-bearing files use the TSX grammar within the TypeScript config.
pub(crate) fn uses_tsx_grammar(ext: &str) -> bool {
    ext.eq_ignore_ascii_case("tsx") || ext.eq_ignore_ascii_case("jsx")
}

fn parser_for_config(ext: &str, config: &LanguageConfig) -> Result<Parser, String> {
    let language = match config.language.tree_sitter_grammar.as_str() {
        "tree-sitter-python" | "python" => tree_sitter_python::LANGUAGE,
        "tree-sitter-typescript" | "typescript" => {
            if uses_tsx_grammar(ext) {
                tree_sitter_typescript::LANGUAGE_TSX
            } else {
                tree_sitter_typescript::LANGUAGE_TYPESCRIPT
            }
        }
        "tree-sitter-rust" | "rust" => tree_sitter_rust::LANGUAGE,
        "tree-sitter-html" | "html" => tree_sitter_html::LANGUAGE,
        "tree-sitter-css" | "css" => tree_sitter_css::LANGUAGE,
        "tree-sitter-sequel" | "tree-sitter-sql" | "sql" => tree_sitter_sequel::LANGUAGE,
        "tree-sitter-jinja2" | "jinja2" => tree_sitter_jinja2::LANGUAGE,
        "tree-sitter-lean" | "lean" => tree_sitter_lean::LANGUAGE,
        "tree-sitter-souffle" | "datalog" => tree_sitter_souffle::LANGUAGE,
        other => return Err(format!("tree-sitter grammar {other:?} is not compiled in")),
    };
    let mut parser = Parser::new();
    parser.set_language(&language.into()).map_err(|e| e.to_string())?;
    Ok(parser)
}

pub(crate) fn parse_for_config(
    source: &str,
    ext: &str,
    config: &LanguageConfig,
) -> Result<Option<Tree>, String> {
    let mut parser = parser_for_config(ext, config)?;
    let bytes = source.as_bytes();
    let Some(tree) = parser.parse(bytes, None) else {
        return Ok(None);
    };
    if let Some(ns) = &config.symbols.namespaces {
        return Ok(Some(crate::namespaces::recover(&mut parser, &tree, bytes, config, ns)
            .unwrap_or(tree)));
    }
    Ok(Some(tree))
}

pub(crate) fn parse_python(source: &str) -> Option<Tree> {
    parse_raw(source, "py")
}

/// Validation and pattern compilation must see the unabridged syntax tree.
pub(crate) fn parse_raw(source: &str, ext: &str) -> Option<Tree> {
    parser_for_config(ext, config_for_ext(ext))
        .expect("bundled grammar must be compiled in")
        .parse(source.as_bytes(), None)
}

pub(crate) fn parse_by_extension(source: &str, ext: &str) -> Option<Tree> {
    parse_for_config(source, ext, config_for_ext(ext)).expect("bundled grammar must be compiled in")
}

/// A wrapper only supplies the missing parse context. Never compile a parent
/// that includes the wrapper or just the first part of the supplied snippet.
pub(crate) fn compile_fragment<T>(
    source: &str,
    ext: &str,
    config: &LanguageConfig,
    compile: impl Fn(Node, &[u8]) -> T,
) -> Option<T> {
    let fragment = source.trim();
    if fragment.is_empty() {
        return None;
    }
    for (prefix, suffix) in &config.pattern_matching.fragment_contexts {
        let text = format!("{prefix}{fragment}{suffix}");
        let tree = parse_raw(&text, ext)?;
        let root = tree.root_node();
        if root.has_error() {
            continue;
        }
        let range = prefix.len()..prefix.len() + fragment.len();
        if let Some(node) = root.named_descendant_for_byte_range(range.start, range.end) {
            if node.byte_range() == range && !node.is_extra() {
                return Some(compile(node, text.as_bytes()));
            }
        }
    }
    None
}

/// Compile a single command or a term in a grammar-provided command context.
/// Reject partial parses, especially a valid first command followed by junk.
pub(crate) fn contextual_pattern<T>(
    source: &str,
    ext: &str,
    config: &LanguageConfig,
    compile: impl Fn(Node, &[u8]) -> T,
) -> Option<T> {
    let pm = &config.pattern_matching;
    let wrapped = format!("{}{source}", pm.expression_prefix);
    for (text, context) in [(source, false), (wrapped.as_str(), true)] {
        let tree = parse_raw(text, ext)?;
        let root = tree.root_node();
        if root.has_error() || root.named_child_count() != 1 {
            continue;
        }
        let command = root.named_child(0)?;
        if context {
            let term = command.child_by_field_name(&pm.expression_field)?;
            return Some(compile(term, text.as_bytes()));
        }
        if pm.statement_nodes.iter().any(|kind| kind == command.kind()) {
            // A bare declaration pattern can match under modifiers without
            // consuming them when rewriting. Explicit modifiers stay structural.
            let node = if command.named_child_count() == 1
                && config.symbols.definition_wrappers.iter().any(|k| k == command.kind())
            {
                command.named_child(0)?
            } else {
                command
            };
            return Some(compile(node, text.as_bytes()));
        }
    }
    None
}

/// Find all `identifier` nodes in the tree that match `target_name`.
pub fn find_identifiers(source: &str, target_name: &str, file_path: &str) -> Vec<Match> {
    let tree = match parse_python(source) {
        Some(t) => t,
        None => return Vec::new(),
    };

    let mut matches = Vec::new();
    let source_bytes = source.as_bytes();

    walk_tree(tree.root_node(), &mut |node| {
        if node.kind() == "identifier" {
            let text = &source_bytes[node.start_byte()..node.end_byte()];
            if text == target_name.as_bytes() {
                matches.push(Match {
                    file: file_path.to_string(),
                    line: node.start_position().row + 1,
                    column: node.start_position().column,
                    end_line: node.end_position().row + 1,
                    end_column: node.end_position().column,
                    matched_text: target_name.to_string(),
                });
            }
        }
    });

    matches
}

/// Extract all module names from import statements.
///
/// Returns a list of dotted module names that the file imports from.
pub fn extract_import_modules(source: &str) -> Vec<String> {
    let tree = match parse_python(source) {
        Some(t) => t,
        None => return Vec::new(),
    };

    let mut modules = Vec::new();
    let source_bytes = source.as_bytes();

    walk_tree(tree.root_node(), &mut |node| {
        match node.kind() {
            // `import foo.bar` or `import foo.bar as baz`
            "import_statement" => {
                for i in 0..node.named_child_count() {
                    if let Some(child) = node.named_child(i) {
                        if child.kind() == "dotted_name" || child.kind() == "aliased_import" {
                            let name_node = if child.kind() == "aliased_import" {
                                child.child_by_field_name("name")
                            } else {
                                Some(child)
                            };
                            if let Some(n) = name_node {
                                let text = std::str::from_utf8(
                                    &source_bytes[n.start_byte()..n.end_byte()],
                                )
                                .unwrap_or("");
                                if !text.is_empty() {
                                    // Add full module and all prefixes
                                    let parts: Vec<&str> = text.split('.').collect();
                                    for j in 1..=parts.len() {
                                        modules.push(parts[..j].join("."));
                                    }
                                }
                            }
                        }
                    }
                }
            }
            // `from foo.bar import baz`
            "import_from_statement" => {
                if let Some(mod_node) = node.child_by_field_name("module_name") {
                    let text = std::str::from_utf8(
                        &source_bytes[mod_node.start_byte()..mod_node.end_byte()],
                    )
                    .unwrap_or("");
                    // Skip relative imports (starting with .)
                    if !text.is_empty() && !text.starts_with('.') {
                        let parts: Vec<&str> = text.split('.').collect();
                        for j in 1..=parts.len() {
                            modules.push(parts[..j].join("."));
                        }
                    }
                }
            }
            _ => {}
        }
    });

    modules.sort();
    modules.dedup();
    modules
}

/// Walk all nodes in a tree-sitter tree, calling `f` on each node.
fn walk_tree<F>(node: Node, f: &mut F)
where
    F: FnMut(Node),
{
    f(node);
    let mut cursor = node.walk();
    if cursor.goto_first_child() {
        loop {
            walk_tree(cursor.node(), f);
            if !cursor.goto_next_sibling() {
                break;
            }
        }
    }
}

/// Collect configured identifier and attribute positions from source.
///
/// Returns a list of (name, line, start_col, end_col) tuples, all 0-indexed
/// (tree-sitter native rows and byte columns).  Used by type_oracle to collect
/// symbol positions from the parse tree.
pub fn collect_identifier_positions(source: &str, ext: &str, config: &LanguageConfig) -> Result<Vec<(String, usize, usize, usize)>, String> {
    let tree = match parse_for_config(source, ext, config)? {
        Some(t) => t,
        None => return Ok(vec![]),
    };

    let source_bytes = source.as_bytes();
    let root = tree.root_node();
    let mut results: Vec<(String, usize, usize, usize)> = Vec::new();

    fn collect(node: Node, source: &[u8], config: &crate::scope::PatternMatchingSection, results: &mut Vec<(String, usize, usize, usize)>) {
        let attribute = node.kind() == config.attribute;
        if attribute || node.kind() == config.identifier
            || config.extra_identifiers.iter().any(|kind| kind == node.kind())
        {
            let text = std::str::from_utf8(&source[node.start_byte()..node.end_byte()]).unwrap_or("");
            results.push((text.to_string(), node.start_position().row,
                          node.start_position().column, node.end_position().column));
            // Preserve the full member name rather than overlapping children.
            if attribute { return; }
        }
        let mut cursor = node.walk();
        if cursor.goto_first_child() {
            loop {
                collect(cursor.node(), source, config, results);
                if !cursor.goto_next_sibling() {
                    break;
                }
            }
        }
    }

    collect(root, source_bytes, &config.pattern_matching, &mut results);
    Ok(results)
}

/// Direct string elements of module-level Python ``__all__`` assignments,
/// using a caller-owned parse tree.
pub(crate) fn python_all_names_from_tree(source: &str, tree: &Tree) -> Vec<String> {
    let mut names = Vec::new();
    for statement in tree.root_node().named_children(&mut tree.root_node().walk()) {
        if statement.kind() != "expression_statement" {
            continue;
        }
        let Some(assignment) = statement.named_child(0) else {
            continue;
        };
        let supported = assignment.kind() == "assignment"
            || (assignment.kind() == "augmented_assignment"
                && assignment
                    .child_by_field_name("operator")
                    .and_then(|operator| operator.utf8_text(source.as_bytes()).ok())
                    == Some("+="));
        if !supported || assignment.has_error() {
            continue;
        }
        let Some(left) = assignment.child_by_field_name("left") else {
            continue;
        };
        if left.kind() != "identifier" || left.utf8_text(source.as_bytes()).ok() != Some("__all__") {
            continue;
        }
        let Some(value) = assignment.child_by_field_name("right") else {
            continue;
        };
        if !matches!(value.kind(), "list" | "tuple") {
            continue;
        }
        for element in value.named_children(&mut value.walk()) {
            if element.kind() != "string" {
                continue;
            }
            let prefix = element
                .child(0)
                .and_then(|n| n.utf8_text(source.as_bytes()).ok())
                .unwrap_or("")
                .to_ascii_lowercase();
            if prefix.contains('f') || prefix.contains('b') {
                continue;
            }
            names.push(extract_string_content(element, source.as_bytes()));
        }
    }
    names
}

fn extract_string_content(node: Node, source: &[u8]) -> String {
    let parts: Vec<_> = node
        .children(&mut node.walk())
        .filter(|child| {
            !matches!(
                child.kind(),
                "string_start" | "string_end" | "\"\"\"" | "'''" | "\"" | "'"
            )
        })
        .map(|child| &source[child.byte_range()])
        .collect();
    if parts.is_empty() {
        strip_string_quotes(std::str::from_utf8(&source[node.byte_range()]).unwrap_or(""))
            .to_owned()
    } else {
        String::from_utf8_lossy(&parts.concat()).into_owned()
    }
}


fn is_string_kind(kind: &str) -> bool {
    matches!(kind, "string" | "string_literal" | "raw_string_literal" | "interpreted_string_literal")
}

fn is_comment_kind(kind: &str) -> bool {
    matches!(kind, "comment" | "line_comment" | "block_comment")
}

/// Count non-overlapping exact matches wholly inside a comment or a literal.
/// The caller edits text, so these are the same spans as str.replace, not a
/// second structural search that might resolve a different set of matches.
#[cfg(feature = "python")]
#[pyo3::pyfunction]
pub fn literal_match_contexts(source: &str, text: &str, ext: &str) -> (usize, usize) {
    let mut comments = 0;
    let mut literals = 0;
    if text.is_empty() {
        return (0, 0);
    }
    let Some(tree) = parse_raw(source, ext) else {
        return (0, 0);
    };
    let cfg = config_for_ext(ext);
    let root = tree.root_node();
    for (start, _) in source.match_indices(text) {
        let mut cursor = root.named_descendant_for_byte_range(start, start + text.len());
        while let Some(node) = cursor {
            let kind = node.kind();
            if is_comment_kind(kind) || cfg.duplicates.comment_nodes.iter().any(|c| c == kind) {
                comments += 1;
                break;
            }
            if is_string_kind(kind) || kind == cfg.pattern_matching.string {
                literals += 1;
                break;
            }
            cursor = node.parent();
        }
    }
    (comments, literals)
}

/// Collect all string literal nodes from source code.
///
/// Returns a list of `(start_byte, end_byte, start_line, start_col, end_line, end_col, content)`
/// tuples where `content` is the unquoted string content (inner text only, no surrounding
/// quote characters).  Both single-quoted and triple-quoted strings are handled correctly.
///
/// Convention exception: lines are **1-indexed**, columns are **0-indexed** (matches the
/// `DslRegion` contract consumed by `dsl.py`).
///
/// The `ext` parameter selects the tree-sitter language (e.g. `"py"`, `"ts"`, `"rs"`).
pub fn collect_string_literals(source: &str, ext: &str) -> Vec<(u32, u32, u32, u32, u32, u32, String)> {
    let tree = match parse_by_extension(source, ext) {
        Some(t) => t,
        None => return vec![],
    };
    let source_bytes = source.as_bytes();
    let root = tree.root_node();
    let mut results: Vec<(u32, u32, u32, u32, u32, u32, String)> = Vec::new();

    fn collect_strings(node: Node, source: &[u8], results: &mut Vec<(u32, u32, u32, u32, u32, u32, String)>) {
        let kind = node.kind();
        if is_string_kind(kind) {
            let content = extract_string_content(node, source);
            results.push((
                node.start_byte() as u32,
                node.end_byte() as u32,
                node.start_position().row as u32 + 1,
                node.start_position().column as u32,
                node.end_position().row as u32 + 1,
                node.end_position().column as u32,
                content,
            ));
            // Don't recurse into string children — content already captured
            return;
        }
        let mut cursor = node.walk();
        if cursor.goto_first_child() {
            loop {
                collect_strings(cursor.node(), source, results);
                if !cursor.goto_next_sibling() {
                    break;
                }
            }
        }
    }

    collect_strings(root, source_bytes, &mut results);
    results
}

/// Strip surrounding quote characters from a string literal token.
///
/// Handles single-quoted (`'...'`, `"..."`), triple-quoted (`"""..."""`, `'''...'''`),
/// and prefix-quoted (`r'...'`, `b"..."`, `f'''...'''`, etc.) strings.
fn strip_string_quotes(s: &str) -> &str {
    // Skip prefix characters (r, b, f, u, rb, br, etc.)
    let after_prefix = s.trim_start_matches(|c: char| matches!(c, 'r' | 'R' | 'b' | 'B' | 'f' | 'F' | 'u' | 'U'));
    // Detect triple-quoted
    if after_prefix.starts_with("\"\"\"") && after_prefix.ends_with("\"\"\"") && after_prefix.len() >= 6 {
        return &after_prefix[3..after_prefix.len()-3];
    }
    if after_prefix.starts_with("'''") && after_prefix.ends_with("'''") && after_prefix.len() >= 6 {
        return &after_prefix[3..after_prefix.len()-3];
    }
    // Single-quoted
    if after_prefix.starts_with('"') && after_prefix.ends_with('"') && after_prefix.len() >= 2 {
        return &after_prefix[1..after_prefix.len()-1];
    }
    if after_prefix.starts_with('\'') && after_prefix.ends_with('\'') && after_prefix.len() >= 2 {
        return &after_prefix[1..after_prefix.len()-1];
    }
    s
}

/// Collect all comment nodes from source code.
///
/// Returns a list of `(start_line, start_col, text)` tuples where `text` is the
/// full comment text including the leading comment prefix (e.g. `# ...`).
///
/// Convention exception: `start_line` is **1-indexed**, `start_col` is **0-indexed**.
///
/// The `ext` parameter selects the tree-sitter language (e.g. `"py"`, `"ts"`, `"rs"`).
pub fn collect_comments(source: &str, ext: &str) -> Vec<(u32, u32, String)> {
    let tree = match parse_by_extension(source, ext) {
        Some(t) => t,
        None => return vec![],
    };
    let source_bytes = source.as_bytes();
    let root = tree.root_node();
    let mut results: Vec<(u32, u32, String)> = Vec::new();

    fn collect_comment_nodes(node: Node, source: &[u8], results: &mut Vec<(u32, u32, String)>) {
        let kind = node.kind();
        if is_comment_kind(kind) {
            let text = std::str::from_utf8(&source[node.start_byte()..node.end_byte()]).unwrap_or("");
            results.push((
                node.start_position().row as u32 + 1,
                node.start_position().column as u32,
                text.to_string(),
            ));
            return;
        }
        let mut cursor = node.walk();
        if cursor.goto_first_child() {
            loop {
                collect_comment_nodes(cursor.node(), source, results);
                if !cursor.goto_next_sibling() {
                    break;
                }
            }
        }
    }

    collect_comment_nodes(root, source_bytes, &mut results);
    results
}

/// Collect both string literals and comments in a single tree-sitter parse.
pub(crate) fn collect_strings_and_comments_from_tree(
    source: &str,
    tree: &Tree,
) -> (
    Vec<(u32, u32, u32, u32, u32, u32, String)>,
    Vec<(u32, u32, String)>,
) {
    let source_bytes = source.as_bytes();
    let mut strings = Vec::new();
    let mut comments = Vec::new();

    fn walk(
        node: Node,
        source: &[u8],
        strings: &mut Vec<(u32, u32, u32, u32, u32, u32, String)>,
        comments: &mut Vec<(u32, u32, String)>,
    ) {
        let kind = node.kind();
        if is_string_kind(kind) {
            let content = extract_string_content(node, source);
            strings.push((
                node.start_byte() as u32,
                node.end_byte() as u32,
                node.start_position().row as u32 + 1,
                node.start_position().column as u32,
                node.end_position().row as u32 + 1,
                node.end_position().column as u32,
                content,
            ));
            return;
        }
        if is_comment_kind(kind) {
            let text =
                std::str::from_utf8(&source[node.start_byte()..node.end_byte()]).unwrap_or("");
            comments.push((
                node.start_position().row as u32 + 1,
                node.start_position().column as u32,
                text.to_string(),
            ));
            return;
        }
        let mut cursor = node.walk();
        if cursor.goto_first_child() {
            loop {
                walk(cursor.node(), source, strings, comments);
                if !cursor.goto_next_sibling() {
                    break;
                }
            }
        }
    }

    walk(tree.root_node(), source_bytes, &mut strings, &mut comments);
    (strings, comments)
}

/// Parallel dead-code helper: return the subset of `candidate_names` that appear
/// inside at least one string literal across `file_paths`.
pub fn find_names_in_string_literals_rs(
    file_paths: &[String],
    candidate_names: &[String],
) -> Vec<String> {
    use rayon::prelude::*;
    use rustc_hash::FxHashSet;

    if file_paths.is_empty() || candidate_names.is_empty() {
        return Vec::new();
    }

    let found_per_file: Vec<Vec<usize>> = file_paths
        .par_iter()
        .filter_map(|path| {
            let bytes = std::fs::read(path).ok()?;
            let content = String::from_utf8_lossy(&bytes);
            // Fast prefilter: only collect names that appear anywhere in the raw file.
            let present: Vec<usize> = candidate_names
                .iter()
                .enumerate()
                .filter(|(_, name)| content.contains(name.as_str()))
                .map(|(idx, _)| idx)
                .collect();
            if present.is_empty() {
                return None;
            }
            let ext = std::path::Path::new(path)
                .extension()
                .and_then(|e| e.to_str())
                .unwrap_or("py");
            let literals = collect_string_literals(&content, ext);
            if literals.is_empty() {
                return None;
            }
            let matched: Vec<usize> = present
                .into_iter()
                .filter(|&idx| {
                    let needle = candidate_names[idx].as_str();
                    literals.iter().any(|lit| lit.6.contains(needle))
                })
                .collect();
            if matched.is_empty() {
                None
            } else {
                Some(matched)
            }
        })
        .collect();

    let mut seen: FxHashSet<usize> = FxHashSet::default();
    let mut out = Vec::new();
    for idxs in found_per_file {
        for idx in idxs {
            if seen.insert(idx) {
                out.push(candidate_names[idx].clone());
            }
        }
    }
    out
}
