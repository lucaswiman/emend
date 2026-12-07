//! Native Rust embedded-DSL detection, symbol extraction, and regex group
//! navigation engine (SQL, Jinja2, GraphQL, ORM tablenames, regex groups).
//!
//! Replaces the regex/double-parse extraction loops in `src/emend/dsl.py` with
//! single-parse tree-sitter extraction and zero-dependency Rust scanners.

use std::path::Path;

#[cfg(feature = "python")]
use pyo3::prelude::*;
use rayon::prelude::*;
use rustc_hash::FxHashSet;

use crate::pattern::{collect_strings_and_comments_from_tree, parse_by_extension};
use crate::scope::config_for_ext;
use crate::symbols::collect_symbols_from_tree;

// ---------------------------------------------------------------------------
// Character / word helpers
// ---------------------------------------------------------------------------

// The scanners below replace Python regexes.  `\w`, `\b` and `\s` in those
// were Unicode aware (`employés` is one word; a no-break space is whitespace)
// and columns counted characters, so the helpers work on characters, not
// bytes.  Positions are still byte offsets into the `&str`.

/// `\w`: a Unicode letter or number, or `_`.
#[inline]
fn is_word_char(c: char) -> bool {
    c == '_' || c.is_alphanumeric()
}

/// `\s`: Unicode whitespace, plus the ASCII separators U+001C..U+001F that
/// Python also treats as whitespace.
#[inline]
fn is_space_char(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// The character starting at byte `pos`, or `None` at the end of `s` or when
/// `pos` falls inside a multi-byte character.
#[inline]
fn char_at(s: &str, pos: usize) -> Option<char> {
    let b = *s.as_bytes().get(pos)?;
    if b < 0x80 {
        Some(b as char)
    } else if s.is_char_boundary(pos) {
        s[pos..].chars().next()
    } else {
        None
    }
}

#[inline]
fn is_word_at(s: &str, pos: usize) -> bool {
    char_at(s, pos).is_some_and(is_word_char)
}

#[inline]
fn is_space_at(s: &str, pos: usize) -> bool {
    char_at(s, pos).is_some_and(is_space_char)
}

/// End of the run of word characters starting at `pos`; `pos` when there is none.
fn word_end(s: &str, mut pos: usize) -> usize {
    while let Some(c) = char_at(s, pos) {
        if !is_word_char(c) {
            break;
        }
        pos += c.len_utf8();
    }
    pos
}

/// `\b` before `idx`: no word character ends at `idx`.
#[inline]
fn is_word_boundary_before(s: &str, idx: usize) -> bool {
    !s.get(..idx)
        .and_then(|prefix| prefix.chars().next_back())
        .is_some_and(is_word_char)
}

/// `\b` after `idx`: no word character starts at `idx`.
#[inline]
fn is_word_boundary_after(s: &str, idx: usize) -> bool {
    !is_word_at(s, idx)
}

/// Is the ASCII keyword `kw` at `pos`, in any case, as a whole word?
fn eq_ignore_ascii_word(s: &str, pos: usize, kw: &[u8]) -> bool {
    let bytes = s.as_bytes();
    let end = pos + kw.len();
    end <= bytes.len()
        && bytes[pos..end].eq_ignore_ascii_case(kw)
        && is_word_boundary_before(s, pos)
        && is_word_boundary_after(s, end)
}

/// `\s*`
fn skip_ws(s: &str, mut pos: usize) -> usize {
    while let Some(c) = char_at(s, pos) {
        if !is_space_char(c) {
            break;
        }
        pos += c.len_utf8();
    }
    pos
}

/// `[-\s]*`
fn skip_dash_ws(s: &str, mut pos: usize) -> usize {
    loop {
        let mut next = skip_ws(s, pos);
        if s.as_bytes().get(next) == Some(&b'-') {
            next += 1;
        }
        if next == pos {
            return pos;
        }
        pos = next;
    }
}

/// `(\w+)` at `pos`: the word and the offset just past it.
fn read_word(s: &str, pos: usize) -> Option<(&str, usize)> {
    let end = word_end(s, pos);
    (end > pos).then(|| (&s[pos..end], end))
}

/// Python's `str.strip()`.
fn strip(s: &str) -> &str {
    s.trim_matches(is_space_char)
}

fn count_newlines(s: &str) -> usize {
    s.as_bytes().iter().filter(|&&b| b == b'\n').count()
}

/// 1-based line and 0-based column, counted in characters, of `byte_offset`.
fn line_col_1_0(source: &str, byte_offset: usize) -> (usize, usize) {
    let prefix = &source[..byte_offset];
    let line = count_newlines(prefix) + 1;
    let line_start = prefix.rfind('\n').map_or(0, |nl| nl + 1);
    (line, prefix[line_start..].chars().count())
}

/// Number of characters on the last line of `source`.
fn last_line_char_count(source: &str) -> usize {
    let line_start = source.rfind('\n').map_or(0, |nl| nl + 1);
    source[line_start..].chars().count()
}

// ---------------------------------------------------------------------------
// Magic comment & DSL region detectors
// ---------------------------------------------------------------------------

/// Return the language keyword from a `# language=<kw>` comment if present.
fn extract_magic_language(comment_text: &str) -> Option<String> {
    let bytes = comment_text.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'#' {
            let mut p = skip_ws(comment_text, i + 1);
            if p + 8 <= bytes.len() && bytes[p..p + 8].eq_ignore_ascii_case(b"language") {
                p = skip_ws(comment_text, p + 8);
                if p < bytes.len() && bytes[p] == b'=' {
                    p = skip_ws(comment_text, p + 1);
                    if let Some((word, _)) = read_word(comment_text, p) {
                        return Some(word.to_lowercase());
                    }
                }
            }
        }
        i += 1;
    }
    None
}

/// Detect whether `text` matches `_SQL_KEYWORD_RE`.
fn has_sql_keyword(text: &str) -> bool {
    let bytes = text.as_bytes();
    let len = bytes.len();
    let mut i = 0;
    while i < len {
        let start = i;
        i = word_end(text, i);
        if i == start {
            i += 1;
            continue;
        }
        let word = &bytes[start..i];
        if word.eq_ignore_ascii_case(b"select") {
            return true;
        }
        // Two-token SQL starters
        let p = skip_ws(text, i);
        if p == i || p >= len {
            continue;
        }
        if word.eq_ignore_ascii_case(b"insert") || word.eq_ignore_ascii_case(b"replace") {
            if eq_ignore_ascii_word(text, p, b"into") {
                return true;
            }
        } else if word.eq_ignore_ascii_case(b"delete") {
            if eq_ignore_ascii_word(text, p, b"from") {
                return true;
            }
        } else if word.eq_ignore_ascii_case(b"create")
            || word.eq_ignore_ascii_case(b"alter")
            || word.eq_ignore_ascii_case(b"drop")
            || word.eq_ignore_ascii_case(b"truncate")
        {
            if eq_ignore_ascii_word(text, p, b"table") {
                return true;
            }
        } else if word.eq_ignore_ascii_case(b"update") || word.eq_ignore_ascii_case(b"with") {
            if is_word_at(text, p) {
                return true;
            }
        }
    }
    false
}

/// Detect whether `text` contains `{{...}}` or `{%...%}`.
fn has_jinja_syntax(text: &str) -> bool {
    if let Some(pos) = text.find("{{") {
        if text[pos + 2..].contains("}}") {
            return true;
        }
    }
    if let Some(pos) = text.find("{%") {
        if text[pos + 2..].contains("%}") {
            return true;
        }
    }
    false
}

/// Detect whether `text` matches `_GRAPHQL_KEYWORD_RE`.
fn has_graphql_keyword(text: &str) -> bool {
    const GQL_KWS: &[&[u8]] = &[
        b"type",
        b"query",
        b"mutation",
        b"subscription",
        b"schema",
        b"input",
        b"enum",
        b"interface",
        b"union",
        b"fragment",
        b"extend",
    ];
    let bytes = text.as_bytes();
    let len = bytes.len();
    let mut i = 0;
    while i < len {
        let start = i;
        i = word_end(text, i);
        if i == start {
            i += 1;
            continue;
        }
        let word = &bytes[start..i];
        if GQL_KWS.iter().any(|kw| word.eq_ignore_ascii_case(kw)) {
            let p = skip_ws(text, i);
            if p > i && is_word_at(text, p) {
                return true;
            }
        }
    }
    false
}

pub type RegionTuple = (String, String, String, usize, usize, usize, usize, String);

/// Detect all DSL regions in `source` using a single tree-sitter parse.
pub fn detect_dsl_regions_rs(
    file_path: &str,
    source: &str,
    dsls: Option<&[String]>,
) -> Vec<RegionTuple> {
    let want = |k: &str| match dsls {
        None => true,
        Some(list) => list.iter().any(|x| x == k),
    };

    let ext_lower = Path::new(file_path)
        .extension()
        .and_then(|e| e.to_str())
        .map(|s| s.to_ascii_lowercase())
        .unwrap_or_default();

    // Standalone Jinja2 template files
    if matches!(ext_lower.as_str(), "html" | "jinja" | "jinja2" | "j2") && want("jinja") {
        let end_line = count_newlines(source) + 1;
        let end_col = last_line_char_count(source);
        return vec![(
            "jinja".to_string(),
            source.to_string(),
            file_path.to_string(),
            1,
            0,
            end_line,
            end_col,
            "file_extension".to_string(),
        )];
    }

    // Standalone GraphQL files
    if matches!(ext_lower.as_str(), "graphql" | "gql") && want("graphql") {
        let end_line = count_newlines(source) + 1;
        let end_col = last_line_char_count(source);
        return vec![(
            "graphql".to_string(),
            source.to_string(),
            file_path.to_string(),
            1,
            0,
            end_line,
            end_col,
            "file_extension".to_string(),
        )];
    }

    let parse_ext = if ext_lower.is_empty() {
        "py"
    } else {
        ext_lower.as_str()
    };
    let Some(tree) = parse_by_extension(source, parse_ext) else {
        return Vec::new();
    };
    let (strings, comments) = collect_strings_and_comments_from_tree(source, &tree);

    let mut magic_langs: FxHashSet<String> = FxHashSet::default();
    for (_line, _col, text) in &comments {
        if let Some(kw) = extract_magic_language(text) {
            magic_langs.insert(kw);
        }
    }

    let mut regions = Vec::new();

    if want("sql") {
        let trigger = if magic_langs.contains("sql") {
            "magic_comment"
        } else {
            "literal"
        };
        let mut seen: FxHashSet<String> = FxHashSet::default();
        for &(sb, eb, _sl, _sc, _el, _ec, ref content) in &strings {
            let stripped = strip(content);
            if stripped.is_empty() || seen.contains(stripped) {
                continue;
            }
            if !has_sql_keyword(stripped) {
                continue;
            }
            seen.insert(stripped.to_string());
            let (sl, sc) = line_col_1_0(source, sb as usize);
            let (el, ec) = line_col_1_0(source, eb as usize);
            regions.push((
                "sql".to_string(),
                stripped.to_string(),
                file_path.to_string(),
                sl,
                sc,
                el,
                ec,
                trigger.to_string(),
            ));
        }
    }

    if want("jinja") {
        let trigger = if magic_langs.contains("jinja") || magic_langs.contains("jinja2") {
            "magic_comment"
        } else {
            "literal"
        };
        let mut seen: FxHashSet<String> = FxHashSet::default();
        for &(sb, eb, _sl, _sc, _el, _ec, ref content) in &strings {
            let stripped = strip(content);
            if stripped.is_empty() || seen.contains(stripped) {
                continue;
            }
            if !has_jinja_syntax(stripped) {
                continue;
            }
            seen.insert(stripped.to_string());
            let (sl, sc) = line_col_1_0(source, sb as usize);
            let (el, ec) = line_col_1_0(source, eb as usize);
            regions.push((
                "jinja".to_string(),
                stripped.to_string(),
                file_path.to_string(),
                sl,
                sc,
                el,
                ec,
                trigger.to_string(),
            ));
        }
    }

    if want("graphql") {
        let trigger = if magic_langs.contains("graphql") {
            "magic_comment"
        } else {
            "literal"
        };
        let mut seen: FxHashSet<String> = FxHashSet::default();
        for &(sb, eb, _sl, _sc, _el, _ec, ref content) in &strings {
            let stripped = strip(content);
            if stripped.is_empty() || seen.contains(stripped) {
                continue;
            }
            if !has_graphql_keyword(stripped) {
                continue;
            }
            seen.insert(stripped.to_string());
            let (sl, sc) = line_col_1_0(source, sb as usize);
            let (el, ec) = line_col_1_0(source, eb as usize);
            regions.push((
                "graphql".to_string(),
                stripped.to_string(),
                file_path.to_string(),
                sl,
                sc,
                el,
                ec,
                trigger.to_string(),
            ));
        }
    }

    regions
}

// ---------------------------------------------------------------------------
// Naming helpers & Symbol extraction (SQL, Jinja2, GraphQL)
// ---------------------------------------------------------------------------

pub type LinkHintTuple = (String, String, String, String);
pub type DslSymbolTuple = (String, String, String, String, usize, usize, Vec<LinkHintTuple>);

pub fn singularize(name: &str) -> String {
    if let Some(stem) = name.strip_suffix("ies") {
        return format!("{stem}y");
    }
    if name.ends_with("sses")
        || name.ends_with("xes")
        || name.ends_with("zes")
        || name.ends_with("ses")
        || name.ends_with("shes")
    {
        return name[..name.len() - 2].to_string();
    }
    if name.ends_with("ches") && name.len() > 4 {
        let prev = name.as_bytes()[name.len() - 5];
        if !matches!(prev, b'a' | b'e' | b'i' | b'o' | b'u') {
            return name[..name.len() - 2].to_string();
        }
    }
    if name.ends_with('s')
        && !name.ends_with("ss")
        && !name.ends_with("us")
        && !name.ends_with("is")
    {
        return name[..name.len() - 1].to_string();
    }
    name.to_string()
}

pub fn to_pascal_case(name: &str) -> String {
    let mut out = String::with_capacity(name.len());
    for word in name.split('_') {
        let mut chars = word.chars();
        if let Some(first) = chars.next() {
            // `str.capitalize()` title-cases the first character: when its
            // upper case is several characters (`ß` -> `SS`), only the first
            // of them stays upper case (`Ss`).
            let mut upper = first.to_uppercase();
            out.extend(upper.next());
            out.extend(upper.flat_map(char::to_lowercase));
            for c in chars {
                for lc in c.to_lowercase() {
                    out.push(lc);
                }
            }
        }
    }
    out
}

fn is_sql_reserved(w: &str) -> bool {
    matches!(
        w,
        "select"
            | "from"
            | "where"
            | "join"
            | "on"
            | "as"
            | "and"
            | "or"
            | "not"
            | "in"
            | "is"
            | "null"
            | "true"
            | "false"
            | "like"
            | "between"
            | "exists"
            | "case"
            | "when"
            | "then"
            | "else"
            | "end"
            | "distinct"
            | "all"
            | "any"
            | "union"
            | "intersect"
            | "except"
            | "order"
            | "by"
            | "group"
            | "having"
            | "limit"
            | "offset"
            | "into"
            | "values"
            | "set"
            | "update"
            | "delete"
            | "insert"
            | "create"
            | "drop"
            | "alter"
            | "table"
            | "index"
            | "view"
            | "count"
            | "sum"
            | "avg"
            | "min"
            | "max"
            | "coalesce"
            | "ifnull"
            | "inner"
            | "outer"
            | "left"
            | "right"
            | "full"
            | "cross"
            | "natural"
            | "asc"
            | "desc"
            | "primary"
            | "key"
            | "foreign"
            | "references"
            | "constraint"
            | "unique"
            | "default"
            | "check"
            | "truncate"
            | "with"
            | "recursive"
            | "returning"
            | "using"
    )
}

fn strip_sql_as_alias(expr: &str) -> String {
    // Strip `\s+AS\s+\w+` (case-insensitive)
    let bytes = expr.as_bytes();
    let len = bytes.len();
    let mut out = String::with_capacity(len);
    let mut i = 0;
    while i < len {
        if is_space_at(expr, i) {
            let ws_start = i;
            let p = skip_ws(expr, i);
            if p + 2 <= len && bytes[p..p + 2].eq_ignore_ascii_case(b"as") {
                let after_as = p + 2;
                let p2 = skip_ws(expr, after_as);
                if p2 > after_as {
                    if let Some((_alias, end)) = read_word(expr, p2) {
                        i = end;
                        continue;
                    }
                }
            }
            out.push_str(&expr[ws_start..p]);
            i = p;
        } else {
            let ch = expr[i..].chars().next().unwrap();
            out.push(ch);
            i += ch.len_utf8();
        }
    }
    out
}

pub fn extract_sql_symbols_rs(
    content: &str,
    dsl: &str,
    host_file: &str,
    host_start_line: usize,
    host_start_col: usize,
) -> Vec<DslSymbolTuple> {
    let mut symbols = Vec::new();
    let mut seen_tables: FxHashSet<String> = FxHashSet::default();
    let mut seen_columns: FxHashSet<String> = FxHashSet::default();
    let bytes = content.as_bytes();
    let len = bytes.len();

    // 1. Extract table names: `\b(?:FROM|JOIN|INTO|UPDATE|TABLE|TRUNCATE)\s+(?:IF\s+(?:NOT\s+)?EXISTS\s+)?`?(\w+)`?`
    const TABLE_KWS: &[&[u8]] = &[b"from", b"join", b"into", b"update", b"table", b"truncate"];
    let mut i = 0;
    while i < len {
        let start = i;
        i = word_end(content, i);
        if i == start {
            i += 1;
            continue;
        }
        let word = &bytes[start..i];
        if !TABLE_KWS.iter().any(|kw| word.eq_ignore_ascii_case(kw)) {
            continue;
        }
        let mut p = skip_ws(content, i);
        if p == i || p >= len {
            continue;
        }
        // Optional `IF [NOT] EXISTS `
        if eq_ignore_ascii_word(content, p, b"if") {
            let p1 = skip_ws(content, p + 2);
            if p1 > p + 2 {
                let p2 = if eq_ignore_ascii_word(content, p1, b"not") {
                    skip_ws(content, p1 + 3)
                } else {
                    p1
                };
                if eq_ignore_ascii_word(content, p2, b"exists") {
                    let p3 = skip_ws(content, p2 + 6);
                    if p3 > p2 + 6 {
                        p = p3;
                    }
                }
            }
        }
        if p < len && bytes[p] == b'`' {
            p += 1;
        }
        if let Some((raw_table, end)) = read_word(content, p) {
            let table_name = raw_table.to_lowercase();
            if !is_sql_reserved(&table_name) && seen_tables.insert(table_name.clone()) {
                let class_name = to_pascal_case(&singularize(&table_name));
                symbols.push((
                    table_name,
                    "table".to_string(),
                    dsl.to_string(),
                    host_file.to_string(),
                    host_start_line,
                    host_start_col,
                    vec![(
                        "orm_model".to_string(),
                        class_name,
                        "class".to_string(),
                        String::new(),
                    )],
                ));
            }
            i = end;
        }
    }

    // 2. Extract columns from first `\bSELECT\s+(.*?)\s+FROM\b` (DOTALL, non-greedy)
    let mut select_body_start = None;
    let mut pos = 0;
    while pos < len {
        if eq_ignore_ascii_word(content, pos, b"select") {
            let after = skip_ws(content, pos + 6);
            if after > pos + 6 {
                select_body_start = Some(after);
                break;
            }
        }
        pos += 1;
    }
    if let Some(body_start) = select_body_start {
        // Find first `\s+FROM\b` at or after `body_start`
        let mut from_end = None;
        let mut scan = body_start;
        while scan < len {
            if is_space_at(content, scan) {
                let p = skip_ws(content, scan);
                if eq_ignore_ascii_word(content, p, b"from") {
                    from_end = Some(scan);
                    break;
                }
                scan = p;
            } else {
                scan += 1;
            }
        }
        if let Some(body_end) = from_end {
            let col_list = &content[body_start..body_end];
            for col_expr in col_list.split(',') {
                let cleaned = strip_sql_as_alias(strip(col_expr));
                let part = strip(&cleaned);
                let part = match part.rfind('.') {
                    Some(dot) => &part[dot + 1..],
                    None => part,
                };
                let col_name = strip(part.trim_matches('`'));
                if col_name.is_empty() || col_name == "*" || col_name.contains('(') {
                    continue;
                }
                let col_lower = col_name.to_lowercase();
                if is_sql_reserved(&col_lower) || !seen_columns.insert(col_lower.clone()) {
                    continue;
                }
                symbols.push((
                    col_lower.clone(),
                    "column".to_string(),
                    dsl.to_string(),
                    host_file.to_string(),
                    host_start_line,
                    host_start_col,
                    vec![(
                        "orm_column".to_string(),
                        col_lower,
                        "variable".to_string(),
                        String::new(),
                    )],
                ));
            }
        }
    }

    symbols
}

fn is_jinja_builtin(w: &str) -> bool {
    matches!(
        w,
        "true"
            | "false"
            | "none"
            | "loop"
            | "range"
            | "lipsum"
            | "dict"
            | "cycler"
            | "joiner"
            | "namespace"
            | "self"
            | "caller"
    )
}

pub fn extract_jinja_symbols_rs(
    content: &str,
    dsl: &str,
    host_file: &str,
    host_start_line: usize,
    host_start_col: usize,
) -> Vec<DslSymbolTuple> {
    let mut symbols = Vec::new();
    let mut seen_vars: FxHashSet<String> = FxHashSet::default();
    let mut seen_blocks: FxHashSet<String> = FxHashSet::default();
    let bytes = content.as_bytes();
    let len = bytes.len();

    // 1. `\{\{\s*(\w+)(?:\.\w+)*\s*(?:\|[^}]*)?\}\}`
    let mut i = 0;
    while i + 1 < len {
        if bytes[i] == b'{' && bytes[i + 1] == b'{' {
            let match_start = i;
            let p = skip_ws(content, i + 2);
            if let Some((var_name, mut end)) = read_word(content, p) {
                while end < len && bytes[end] == b'.' {
                    if let Some((_, next_end)) = read_word(content, end + 1) {
                        end = next_end;
                    } else {
                        break;
                    }
                }
                end = skip_ws(content, end);
                if end < len && bytes[end] == b'|' {
                    while end < len && bytes[end] != b'}' {
                        end += 1;
                    }
                }
                if end + 1 < len && bytes[end] == b'}' && bytes[end + 1] == b'}' {
                    if !is_jinja_builtin(&var_name.to_lowercase())
                        && seen_vars.insert(var_name.to_string())
                    {
                        let line_offset = count_newlines(&content[..match_start]);
                        symbols.push((
                            var_name.to_string(),
                            "template_var".to_string(),
                            dsl.to_string(),
                            host_file.to_string(),
                            host_start_line + line_offset,
                            host_start_col,
                            vec![(
                                "template_var".to_string(),
                                var_name.to_string(),
                                "variable".to_string(),
                                String::new(),
                            )],
                        ));
                    }
                    i = end + 2;
                    continue;
                }
            }
        }
        i += 1;
    }

    // 2. `\{%[-\s]*for\s+\w+\s+in\s+(\w+)`
    i = 0;
    while i + 1 < len {
        if bytes[i] == b'{' && bytes[i + 1] == b'%' {
            let match_start = i;
            let p = skip_dash_ws(content, i + 2);
            if p + 3 <= len && &bytes[p..p + 3] == b"for" {
                let p1 = skip_ws(content, p + 3);
                if p1 > p + 3 {
                    if let Some((_, p2)) = read_word(content, p1) {
                        let p3 = skip_ws(content, p2);
                        if p3 > p2 && p3 + 2 <= len && &bytes[p3..p3 + 2] == b"in" {
                            let p4 = skip_ws(content, p3 + 2);
                            if p4 > p3 + 2 {
                                if let Some((var_name, end)) = read_word(content, p4) {
                                    if !is_jinja_builtin(&var_name.to_lowercase())
                                        && seen_vars.insert(var_name.to_string())
                                    {
                                        let line_offset = count_newlines(&content[..match_start]);
                                        symbols.push((
                                            var_name.to_string(),
                                            "template_var".to_string(),
                                            dsl.to_string(),
                                            host_file.to_string(),
                                            host_start_line + line_offset,
                                            host_start_col,
                                            vec![(
                                                "template_var".to_string(),
                                                var_name.to_string(),
                                                "variable".to_string(),
                                                String::new(),
                                            )],
                                        ));
                                    }
                                    i = end;
                                    continue;
                                }
                            }
                        }
                    }
                }
            }
        }
        i += 1;
    }

    // 3. `\{%[-\s]*block\s+(\w+)`
    i = 0;
    while i + 1 < len {
        if bytes[i] == b'{' && bytes[i + 1] == b'%' {
            let match_start = i;
            let p = skip_dash_ws(content, i + 2);
            if p + 5 <= len && &bytes[p..p + 5] == b"block" {
                let p1 = skip_ws(content, p + 5);
                if p1 > p + 5 {
                    if let Some((block_name, end)) = read_word(content, p1) {
                        if seen_blocks.insert(block_name.to_string()) {
                            let line_offset = count_newlines(&content[..match_start]);
                            symbols.push((
                                block_name.to_string(),
                                "template_var".to_string(),
                                dsl.to_string(),
                                host_file.to_string(),
                                host_start_line + line_offset,
                                host_start_col,
                                vec![(
                                    "template_block".to_string(),
                                    block_name.to_string(),
                                    "block".to_string(),
                                    String::new(),
                                )],
                            ));
                        }
                        i = end;
                        continue;
                    }
                }
            }
        }
        i += 1;
    }

    // 4. `\{%[-\s]*macro\s+(\w+)`
    i = 0;
    while i + 1 < len {
        if bytes[i] == b'{' && bytes[i + 1] == b'%' {
            let match_start = i;
            let p = skip_dash_ws(content, i + 2);
            if p + 5 <= len && &bytes[p..p + 5] == b"macro" {
                let p1 = skip_ws(content, p + 5);
                if p1 > p + 5 {
                    if let Some((macro_name, end)) = read_word(content, p1) {
                        let line_offset = count_newlines(&content[..match_start]);
                        symbols.push((
                            macro_name.to_string(),
                            "template_var".to_string(),
                            dsl.to_string(),
                            host_file.to_string(),
                            host_start_line + line_offset,
                            host_start_col,
                            Vec::new(),
                        ));
                        i = end;
                        continue;
                    }
                }
            }
        }
        i += 1;
    }

    symbols
}

fn is_gql_builtin(w: &str) -> bool {
    matches!(
        w,
        "string"
            | "int"
            | "float"
            | "boolean"
            | "id"
            | "query"
            | "mutation"
            | "subscription"
            | "schema"
    )
}

fn find_gql_type_def_in_line(line: &str) -> Option<&str> {
    const KWS: &[&[u8]] = &[b"type", b"input", b"enum", b"interface", b"union"];
    let bytes = line.as_bytes();
    let len = bytes.len();
    let mut i = 0;
    while i < len {
        let start = i;
        i = word_end(line, i);
        if i == start {
            i += 1;
            continue;
        }
        let word = &bytes[start..i];
        if KWS.iter().any(|kw| word.eq_ignore_ascii_case(kw)) {
            let p = skip_ws(line, i);
            if p > i {
                if let Some((name, _)) = read_word(line, p) {
                    return Some(name);
                }
            }
        }
    }
    None
}

/// Match `^\s+(\w+)\s*(?:\([^)]*\))?\s*:` on a single line.
fn match_gql_field_line(line: &str) -> Option<&str> {
    let bytes = line.as_bytes();
    let len = bytes.len();
    let p0 = skip_ws(line, 0);
    if p0 == 0 || p0 >= len {
        return None;
    }
    let (field_name, mut p) = read_word(line, p0)?;
    p = skip_ws(line, p);
    if p < len && bytes[p] == b'(' {
        p += 1;
        while p < len && bytes[p] != b')' {
            p += 1;
        }
        if p >= len {
            return None;
        }
        p += 1; // ')'
        p = skip_ws(line, p);
    }
    if p < len && bytes[p] == b':' {
        Some(field_name)
    } else {
        None
    }
}

pub fn extract_graphql_symbols_rs(
    content: &str,
    dsl: &str,
    host_file: &str,
    host_start_line: usize,
    host_start_col: usize,
) -> Vec<DslSymbolTuple> {
    let mut symbols = Vec::new();
    let mut seen_types: FxHashSet<String> = FxHashSet::default();
    let mut seen_fields: FxHashSet<String> = FxHashSet::default();
    let bytes = content.as_bytes();
    let len = bytes.len();

    // 1. Type definitions: `\b(?:type|input|enum|interface|union)\s+(\w+)`
    const TYPE_KWS: &[&[u8]] = &[b"type", b"input", b"enum", b"interface", b"union"];
    let mut i = 0;
    while i < len {
        let start = i;
        i = word_end(content, i);
        if i == start {
            i += 1;
            continue;
        }
        let word = &bytes[start..i];
        if TYPE_KWS.iter().any(|kw| word.eq_ignore_ascii_case(kw)) {
            let p = skip_ws(content, i);
            if p > i {
                if let Some((type_name, end)) = read_word(content, p) {
                    if !is_gql_builtin(&type_name.to_lowercase())
                        && seen_types.insert(type_name.to_string())
                    {
                        let line_offset = count_newlines(&content[..start]);
                        symbols.push((
                            type_name.to_string(),
                            "graphql_type".to_string(),
                            dsl.to_string(),
                            host_file.to_string(),
                            host_start_line + line_offset,
                            host_start_col,
                            vec![
                                (
                                    "graphql_type".to_string(),
                                    type_name.to_string(),
                                    "class".to_string(),
                                    String::new(),
                                ),
                                (
                                    "graphql_type".to_string(),
                                    format!("{type_name}Resolver"),
                                    "class".to_string(),
                                    String::new(),
                                ),
                            ],
                        ));
                    }
                    i = end;
                    continue;
                }
            }
        }
    }

    // 2. Field definitions inside type bodies
    let mut current_type: Option<String> = None;
    for (line_offset, line) in content.split('\n').enumerate() {
        if let Some(tn) = find_gql_type_def_in_line(line) {
            current_type = Some(tn.to_string());
            continue;
        }
        if strip(line) == "}" {
            current_type = None;
            continue;
        }
        if let Some(ref ct) = current_type {
            if let Some(field_name) = match_gql_field_line(line) {
                let field_key = format!("{ct}.{field_name}");
                if seen_fields.insert(field_key) {
                    symbols.push((
                        field_name.to_string(),
                        "graphql_field".to_string(),
                        dsl.to_string(),
                        host_file.to_string(),
                        host_start_line + line_offset,
                        host_start_col,
                        vec![(
                            "graphql_field".to_string(),
                            field_name.to_string(),
                            "function".to_string(),
                            ct.clone(),
                        )],
                    ));
                }
            }
        }
    }

    // 3. Query/mutation/subscription operation names
    const OP_KWS: &[&[u8]] = &[b"query", b"mutation", b"subscription"];
    i = 0;
    while i < len {
        let start = i;
        i = word_end(content, i);
        if i == start {
            i += 1;
            continue;
        }
        let word = &bytes[start..i];
        if OP_KWS.iter().any(|kw| word.eq_ignore_ascii_case(kw)) {
            let p = skip_ws(content, i);
            if p > i {
                if let Some((op_name, end)) = read_word(content, p) {
                    if seen_types.insert(op_name.to_string()) {
                        let line_offset = count_newlines(&content[..start]);
                        symbols.push((
                            op_name.to_string(),
                            "graphql_type".to_string(),
                            dsl.to_string(),
                            host_file.to_string(),
                            host_start_line + line_offset,
                            host_start_col,
                            vec![(
                                "graphql_type".to_string(),
                                op_name.to_string(),
                                "function".to_string(),
                                String::new(),
                            )],
                        ));
                    }
                    i = end;
                    continue;
                }
            }
        }
    }

    symbols
}

// ---------------------------------------------------------------------------
// Single-parse ORM class & __tablename__ indexer
// ---------------------------------------------------------------------------

fn is_python_identifier(s: &str) -> bool {
    let mut chars = s.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    if !(first.is_alphabetic() || first == '_') {
        return false;
    }
    chars.all(|c| c.is_alphanumeric() || c == '_')
}

pub fn index_classes_and_tablenames_rs(
    file_path: &str,
) -> (
    Vec<(String, usize)>,
    std::collections::HashMap<String, (String, usize)>,
) {
    let Ok(bytes) = std::fs::read(file_path) else {
        return (Vec::new(), std::collections::HashMap::new());
    };
    let source = String::from_utf8_lossy(&bytes);
    let Some(tree) = parse_by_extension(&source, "py") else {
        return (Vec::new(), std::collections::HashMap::new());
    };

    let cfg = config_for_ext("py");
    let symbols = collect_symbols_from_tree(&source, &tree, usize::MAX, &None, cfg);
    let (string_literals, _) = collect_strings_and_comments_from_tree(&source, &tree);

    let mut strings_by_line: rustc_hash::FxHashMap<usize, Vec<(usize, String)>> =
        rustc_hash::FxHashMap::default();
    for (_sb, _eb, sl, sc, _el, _ec, content) in string_literals {
        strings_by_line
            .entry(sl as usize)
            .or_default()
            .push((sc as usize, content));
    }

    let mut classes = Vec::new();
    let mut tablenames = std::collections::HashMap::new();
    for sym in &symbols {
        if sym.kind != "class" {
            continue;
        }
        classes.push((sym.name.clone(), sym.line));
        for child in &sym.children {
            if child.kind != "variable" || child.name != "__tablename__" {
                continue;
            }
            if let Some(lits) = strings_by_line.get(&child.line) {
                for (col, content) in lits {
                    if *col >= child.col_offset && is_python_identifier(content) {
                        tablenames
                            .entry(content.clone())
                            .or_insert_with(|| (sym.name.clone(), child.line));
                        break;
                    }
                }
            }
        }
    }

    (classes, tablenames)
}

// ---------------------------------------------------------------------------
// Regex named group extraction & parallel reference search
// ---------------------------------------------------------------------------

pub type RegexGroupTuple = (String, String, usize, usize, Vec<(String, usize, usize)>);

fn scan_group_calls<'a>(source: &'a str) -> Vec<(&'a str, usize)> {
    // Matches `\.group\(\s*["'](\w+)["']\s*\)`
    let bytes = source.as_bytes();
    let len = bytes.len();
    let mut out = Vec::new();
    let mut i = 0;
    while i + 7 < len {
        if &bytes[i..i + 7] == b".group(" {
            let match_start = i;
            let p = skip_ws(source, i + 7);
            if p < len && (bytes[p] == b'"' || bytes[p] == b'\'') {
                if let Some((name, after_name)) = read_word(source, p + 1) {
                    if after_name < len
                        && (bytes[after_name] == b'"' || bytes[after_name] == b'\'')
                    {
                        let p2 = skip_ws(source, after_name + 1);
                        if p2 < len && bytes[p2] == b')' {
                            out.push((name, match_start));
                            i = p2 + 1;
                            continue;
                        }
                    }
                }
            }
        }
        i += 1;
    }
    out
}

pub fn extract_regex_named_groups_rs(file_path: &str, source: &str) -> Vec<RegexGroupTuple> {
    let bytes = source.as_bytes();
    let len = bytes.len();
    let mut order: Vec<String> = Vec::new();
    let mut groups: rustc_hash::FxHashMap<String, (usize, usize, Vec<(String, usize, usize)>)> =
        rustc_hash::FxHashMap::default();

    // Find `(?P<(\w+)>`
    let mut i = 0;
    while i + 4 < len {
        if &bytes[i..i + 4] == b"(?P<" {
            let match_start = i;
            if let Some((name, after_name)) = read_word(source, i + 4) {
                if after_name < len && bytes[after_name] == b'>' {
                    if !groups.contains_key(name) {
                        let (line, col) = line_col_1_0(source, match_start);
                        order.push(name.to_string());
                        groups.insert(name.to_string(), (line, col, Vec::new()));
                    }
                    i = after_name + 1;
                    continue;
                }
            }
        }
        i += 1;
    }

    for (name, match_start) in scan_group_calls(source) {
        if let Some((_, _, usages)) = groups.get_mut(name) {
            let (line, col) = line_col_1_0(source, match_start);
            usages.push((file_path.to_string(), line, col));
        }
    }

    order
        .into_iter()
        .filter_map(|name| {
            let (line, col, usages) = groups.remove(&name)?;
            Some((name, file_path.to_string(), line, col, usages))
        })
        .collect()
}

pub fn find_regex_group_references_rs(
    group_name: &str,
    file_paths: &[String],
) -> Vec<(String, usize, usize)> {
    let target = group_name;
    let results: Vec<Vec<(String, usize, usize)>> = file_paths
        .par_iter()
        .filter_map(|path| {
            let bytes = std::fs::read(path).ok()?;
            let source = String::from_utf8_lossy(&bytes);
            if !source.contains(".group(") || !source.contains(target) {
                return None;
            }
            let mut hits = Vec::new();
            for (name, match_start) in scan_group_calls(&source) {
                if name == target {
                    let (line, col) = line_col_1_0(&source, match_start);
                    hits.push((path.clone(), line, col));
                }
            }
            if hits.is_empty() {
                None
            } else {
                Some(hits)
            }
        })
        .collect();
    results.into_iter().flatten().collect()
}

// ---------------------------------------------------------------------------
// PyO3 entry points
// ---------------------------------------------------------------------------

#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (file_path, source, dsls=None))]
pub fn detect_dsl_regions(
    py: Python<'_>,
    file_path: &str,
    source: &str,
    dsls: Option<Vec<String>>,
) -> PyResult<Vec<RegionTuple>> {
    Ok(py.detach(|| detect_dsl_regions_rs(file_path, source, dsls.as_deref())))
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn extract_sql_symbols(
    content: &str,
    dsl: &str,
    host_file: &str,
    host_start_line: usize,
    host_start_col: usize,
) -> PyResult<Vec<DslSymbolTuple>> {
    Ok(extract_sql_symbols_rs(
        content,
        dsl,
        host_file,
        host_start_line,
        host_start_col,
    ))
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn extract_jinja_symbols(
    content: &str,
    dsl: &str,
    host_file: &str,
    host_start_line: usize,
    host_start_col: usize,
) -> PyResult<Vec<DslSymbolTuple>> {
    Ok(extract_jinja_symbols_rs(
        content,
        dsl,
        host_file,
        host_start_line,
        host_start_col,
    ))
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn extract_graphql_symbols(
    content: &str,
    dsl: &str,
    host_file: &str,
    host_start_line: usize,
    host_start_col: usize,
) -> PyResult<Vec<DslSymbolTuple>> {
    Ok(extract_graphql_symbols_rs(
        content,
        dsl,
        host_file,
        host_start_line,
        host_start_col,
    ))
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn index_classes_and_tablenames(
    py: Python<'_>,
    file_path: &str,
) -> PyResult<(
    Vec<(String, usize)>,
    std::collections::HashMap<String, (String, usize)>,
)> {
    Ok(py.detach(|| index_classes_and_tablenames_rs(file_path)))
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn extract_regex_named_groups(
    file_path: &str,
    source: &str,
) -> PyResult<Vec<RegexGroupTuple>> {
    Ok(extract_regex_named_groups_rs(file_path, source))
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn find_regex_group_references(
    py: Python<'_>,
    group_name: &str,
    file_paths: Vec<String>,
) -> PyResult<Vec<(String, usize, usize)>> {
    Ok(py.detach(|| find_regex_group_references_rs(group_name, &file_paths)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sql_region_and_symbol_extraction() {
        let src = "# language=sql\nQUERY = \"SELECT u.id, u.email AS mail FROM users u JOIN orders o ON o.uid = u.id\"\n";
        let regions = detect_dsl_regions_rs("app.py", src, None);
        assert_eq!(regions.len(), 1);
        assert_eq!(regions[0].0, "sql");
        assert_eq!(regions[0].7, "magic_comment");

        let syms = extract_sql_symbols_rs(&regions[0].1, "sql", "app.py", 2, 8);
        let tables: Vec<&str> = syms
            .iter()
            .filter(|s| s.1 == "table")
            .map(|s| s.0.as_str())
            .collect();
        let cols: Vec<&str> = syms
            .iter()
            .filter(|s| s.1 == "column")
            .map(|s| s.0.as_str())
            .collect();
        assert_eq!(tables, vec!["users", "orders"]);
        assert_eq!(cols, vec!["id", "email"]);
    }

    #[test]
    fn scanners_use_unicode_words_and_character_columns() {
        // `\w` is Unicode: identifiers are not cut at the first non-ASCII letter.
        let syms = extract_sql_symbols_rs("SELECT nom, prénom FROM employés", "sql", "q.py", 1, 0);
        let names: Vec<&str> = syms.iter().map(|s| s.0.as_str()).collect();
        assert_eq!(names, vec!["employés", "nom", "prénom"]);
        assert_eq!(syms[0].6[0].1, "Employé");

        let syms = extract_jinja_symbols_rs("{{ prénom }}{% block entête %}", "jinja", "t.html", 1, 0);
        let names: Vec<&str> = syms.iter().map(|s| s.0.as_str()).collect();
        assert_eq!(names, vec!["prénom", "entête"]);

        let syms = extract_graphql_symbols_rs("type Café {\n  nom: String\n}\n", "graphql", "s.gql", 1, 0);
        let names: Vec<&str> = syms.iter().map(|s| s.0.as_str()).collect();
        assert_eq!(names, vec!["Café", "nom"]);

        // `\b` is Unicode too: `éSELECT` is one word, a dash is not a word.
        assert!(has_sql_keyword("UPDATE été SET x = 1"));
        assert!(!has_sql_keyword("éSELECT x"));
        assert!(!has_sql_keyword("SELECTé x"));
        assert!(!has_sql_keyword("UPDATE \u{2014} x"));
        // `\s` includes the no-break space.
        assert!(has_sql_keyword("INSERT\u{a0}INTO t"));

        // Columns count characters, not bytes.
        let src = "é = 1; m.group('year')\npat = r'ß(?P<year>x)'\n";
        let groups = extract_regex_named_groups_rs("m.py", src);
        assert_eq!(groups.len(), 1);
        assert_eq!((groups[0].2, groups[0].3), (2, 9));
        assert_eq!(groups[0].4, vec![("m.py".to_string(), 1, 8)]);
        let regions = detect_dsl_regions_rs("page.html", "{{ a }}\nlast line é", None);
        assert_eq!((regions[0].5, regions[0].6), (2, 11));
    }

    #[test]
    fn singularize_and_pascal_case() {
        assert_eq!(singularize("categories"), "category");
        assert_eq!(singularize("boxes"), "box");
        assert_eq!(singularize("watches"), "watch");
        assert_eq!(singularize("caches"), "cache");
        assert_eq!(singularize("status"), "status");
        assert_eq!(to_pascal_case("user_profile"), "UserProfile");
        assert_eq!(to_pascal_case("école_élève"), "ÉcoleÉlève");
        assert_eq!(to_pascal_case("straße"), "Straße");
        assert_eq!(to_pascal_case("ßtable"), "Sstable");
    }

    #[test]
    fn regex_named_groups_extraction() {
        let src = "pat = r'(?P<year>\\d{4})-(?P<month>\\d{2})'\nm.group('year')\nm.group(\"month\")\n";
        let groups = extract_regex_named_groups_rs("re_mod.py", src);
        assert_eq!(groups.len(), 2);
        assert_eq!(groups[0].0, "year");
        assert_eq!(groups[0].4.len(), 1);
        assert_eq!(groups[1].0, "month");
        assert_eq!(groups[1].4.len(), 1);
    }
}
