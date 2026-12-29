//! Native recursive-descent parsers for emend pattern syntax and extended
//! component selectors.
//!
//! Replaces the Python Lark LALR parsers (`pattern.lark` and `selector.lark`)
//! with zero-dependency, fast Rust implementations.

#[cfg(feature = "python")]
use pyo3::exceptions::PyValueError;
#[cfg(feature = "python")]
use pyo3::prelude::*;

/// A scoped expression may contain the selector separator as an operator
/// (e.g. Lean list cons). Keep an explicit file, glob or directory prefix.
#[cfg_attr(feature = "python", pyfunction)]
pub fn is_scoped_expression(query: &str, ext: &str) -> bool {
    let cfg = crate::scope::config_for_ext(ext);
    let pm = &cfg.pattern_matching;
    if pm.expression_prefix.is_empty() {
        return false;
    }
    if let Some((left, _)) = query.split_once("::") {
        if left.is_empty() || left.contains('*') {
            return false;
        }
        let path = std::path::Path::new(left);
        return !path.extension().and_then(|e| e.to_str()).is_some_and(|ext| {
            let ext = ext.to_ascii_lowercase();
            crate::scope::config_for_ext(&ext).language.file_extensions.contains(&ext)
        }) && !path.exists();
    }
    query.contains('$') || query.contains(char::is_whitespace)
        || pm.literal_patterns.iter().any(|p| p == query)
}

/// A parsed metavariable from an emend pattern string.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedMetaVar {
    pub name: String,
    pub ellipsis: bool,
    pub type_constraint: Option<String>,
}

/// Simple type constraint names recognized after `$NAME:` or `$NAME:!`.
const SIMPLE_TYPE_CONSTRAINTS: &[&str] = &[
    "identifier",
    "float",
    "expr",
    "stmt",
    "call",
    "attr",
    "int",
    "str",
    "any",
];

fn is_ident_continue(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

/// Try to parse a type constraint starting at `bytes[pos]` (where `bytes[pos] == b':'`).
/// Returns `Some((constraint_without_colon, new_pos))` if a valid constraint matches.
fn try_parse_type_constraint(s: &str, pos: usize) -> Option<(String, usize)> {
    let bytes = s.as_bytes();
    if pos >= bytes.len() || bytes[pos] != b':' {
        return None;
    }
    let after_colon = &s[pos + 1..];

    // 1. Oracle type constraint: `:type[...]` or `:returns[...]` with balanced brackets.
    let oracle_prefix = if after_colon.starts_with("type[") {
        Some("type")
    } else if after_colon.starts_with("returns[") {
        Some("returns")
    } else {
        None
    };
    if let Some(kind) = oracle_prefix {
        let open_idx = pos + 1 + kind.len(); // points at '['
        let mut depth: usize = 0;
        let mut i = open_idx;
        while i < bytes.len() {
            match bytes[i] {
                b'[' => depth += 1,
                b']' => {
                    depth -= 1;
                    if depth == 0 {
                        let end = i + 1;
                        return Some((s[pos + 1..end].to_string(), end));
                    }
                }
                _ => {}
            }
            i += 1;
        }
        // Unclosed bracket -> fall through and let ':' be treated as code_chunk
        // (matching the Lark grammar fallback).
        return None;
    }

    // 2. Simple type constraint: `:!?<name>`
    let (negated, rest) = if let Some(r) = after_colon.strip_prefix('!') {
        (true, r)
    } else {
        (false, after_colon)
    };
    for &kw in SIMPLE_TYPE_CONSTRAINTS {
        if rest.starts_with(kw) {
            let end = pos + 1 + (if negated { 1 } else { 0 }) + kw.len();
            // Do not split an identifier like `:int_var` into `:int` + `_var`.
            if end < bytes.len() && is_ident_continue(bytes[end]) {
                continue;
            }
            return Some((s[pos + 1..end].to_string(), end));
        }
    }

    None
}

/// Parse an emend pattern string and extract all metavariables in source order.
///
/// Mirrors `src/emend/grammars/pattern.lark`:
/// - `pattern: (code_chunk | metavar)+`
/// - `metavar: "$" ("...")? /[A-Z][A-Z0-9_]*/ type_constraint? | "$" "_"`
pub fn parse_pattern_metavars_rs(pattern_str: &str) -> Result<Vec<ParsedMetaVar>, String> {
    if pattern_str.is_empty() {
        return Err("Empty pattern".to_string());
    }
    let bytes = pattern_str.as_bytes();
    let len = bytes.len();
    let mut pos = 0;
    let mut metavars = Vec::new();

    while pos < len {
        if bytes[pos] != b'$' {
            pos += 1;
            continue;
        }
        let dollar_pos = pos;
        pos += 1;
        if pos >= len {
            return Err(format!("Trailing '$' at byte {dollar_pos} in pattern"));
        }

        // Anonymous metavar: `$_`
        if bytes[pos] == b'_' {
            pos += 1;
            metavars.push(ParsedMetaVar {
                name: "_".to_string(),
                ellipsis: false,
                type_constraint: None,
            });
            continue;
        }

        // Optional ellipsis: `$...NAME`
        let ellipsis = if bytes[pos..].starts_with(b"...") {
            pos += 3;
            true
        } else {
            false
        };

        // METAVAR_NAME: /[A-Z][A-Z0-9_]*/
        if pos >= len || !bytes[pos].is_ascii_uppercase() {
            return Err(format!(
                "Invalid metavariable at byte {dollar_pos} in pattern {pattern_str:?}"
            ));
        }
        let name_start = pos;
        pos += 1;
        while pos < len
            && (bytes[pos].is_ascii_uppercase()
                || bytes[pos].is_ascii_digit()
                || bytes[pos] == b'_')
        {
            pos += 1;
        }
        let name = pattern_str[name_start..pos].to_string();

        // Optional type constraint
        let type_constraint = if pos < len && bytes[pos] == b':' {
            if let Some((tc, new_pos)) = try_parse_type_constraint(pattern_str, pos) {
                pos = new_pos;
                Some(tc)
            } else {
                None
            }
        } else {
            None
        };

        metavars.push(ParsedMetaVar {
            name,
            ellipsis,
            type_constraint,
        });
    }

    Ok(metavars)
}

fn metavar_pattern_str(mv: &ParsedMetaVar) -> String {
    let prefix = if mv.ellipsis { "$..." } else { "$" };
    match &mv.type_constraint {
        Some(tc) => format!("{prefix}{}:{tc}", mv.name),
        None => format!("{prefix}{}", mv.name),
    }
}

/// Replace metavariables in `pattern_str` with valid identifier placeholders
/// (`__META_<NAME>__`) and perform Python dict-ellipsis / spread fixups.
///
/// Mirrors `_build_metavar_map_and_replace()` in `src/emend/pattern.py`.
pub fn replace_pattern_metavars_rs(
    pattern_str: &str,
    language: &str,
) -> Result<(String, Vec<(String, ParsedMetaVar)>), String> {
    let metavars = parse_pattern_metavars_rs(pattern_str)?;
    let mut temp_code = pattern_str.to_string();

    // Sort longest literal representation first so `$XY` is replaced before `$X`.
    let mut sorted_metavars = metavars.clone();
    sorted_metavars.sort_by(|a, b| metavar_pattern_str(b).len().cmp(&metavar_pattern_str(a).len()));

    let mut metavar_entries: Vec<(String, ParsedMetaVar)> = Vec::new();
    for mv in &sorted_metavars {
        let placeholder = format!("__META_{}__", mv.name);
        let literal = metavar_pattern_str(mv);
        temp_code = temp_code.replace(&literal, &placeholder);
        if let Some(existing) = metavar_entries.iter_mut().find(|(k, _)| k == &placeholder) {
            existing.1 = mv.clone();
        } else {
            metavar_entries.push((placeholder, mv.clone()));
        }
    }

    if language != "python" {
        return Ok((temp_code, metavar_entries));
    }

    // Fix ellipsis metavars in Python dict context by appending `: None`.
    let mut seen_placeholders = rustc_hash::FxHashSet::default();
    for mv in &sorted_metavars {
        if !mv.ellipsis {
            continue;
        }
        let placeholder = format!("__META_{}__", mv.name);
        if !seen_placeholders.insert(placeholder.clone()) {
            continue;
        }

        let mut search_from = 0;
        while let Some(rel_idx) = temp_code[search_from..].find(&placeholder) {
            let idx = search_from + rel_idx;
            let end = idx + placeholder.len();

            if temp_code[end..].trim_start().starts_with(':') {
                search_from = end;
                continue;
            }

            let mut inserted = false;
            let bytes = temp_code.as_bytes();
            let mut brace_depth: usize = 0;
            let mut i = idx;
            while i > 0 {
                i -= 1;
                match bytes[i] {
                    b'}' => brace_depth += 1,
                    b'{' => {
                        if brace_depth == 0 {
                            let mut found_colon = false;
                            let mut inner_depth: usize = 0;
                            let mut j = i + 1;
                            while j < bytes.len() {
                                match bytes[j] {
                                    b'{' | b'[' | b'(' => inner_depth += 1,
                                    b'}' | b']' | b')' => {
                                        if inner_depth == 0 {
                                            break;
                                        }
                                        inner_depth -= 1;
                                    }
                                    b':' if inner_depth == 0 => {
                                        found_colon = true;
                                        break;
                                    }
                                    _ => {}
                                }
                                j += 1;
                            }
                            if found_colon {
                                temp_code.insert_str(end, ": None");
                                inserted = true;
                            }
                            break;
                        }
                        brace_depth -= 1;
                    }
                    _ => {}
                }
            }

            search_from = end + if inserted { ": None".len() } else { 0 };
        }
    }

    // Replace literal `...` followed by optional whitespace and `}` with `**__EMEND_SPREAD__}`
    temp_code = replace_dict_spread(&temp_code);

    Ok((temp_code, metavar_entries))
}

/// Replace regex `\.\.\.\s*}` with `**__EMEND_SPREAD__}`.
fn replace_dict_spread(s: &str) -> String {
    let bytes = s.as_bytes();
    let len = bytes.len();
    let mut out = String::with_capacity(len);
    let mut i = 0;
    while i < len {
        if i + 3 <= len && &bytes[i..i + 3] == b"..." {
            let mut j = i + 3;
            while j < len && bytes[j].is_ascii_whitespace() {
                j += 1;
            }
            if j < len && bytes[j] == b'}' {
                out.push_str("**__EMEND_SPREAD__}");
                i = j + 1;
                continue;
            }
        }
        // Advance by one UTF-8 char
        let ch = s[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

// ---------------------------------------------------------------------------
// Extended Selector Parser (`selector.lark`)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq)]
#[cfg_attr(feature = "python", derive(pyo3::FromPyObject))]
pub enum SelectorAccessor {
    Int(i64),
    Name(String),
}

#[derive(Debug, Clone, PartialEq, Eq)]
#[cfg_attr(feature = "python", derive(pyo3::FromPyObject))]
pub struct ParsedSelector {
    pub file_path: String,
    pub symbol_path: Vec<String>,
    pub component: Option<String>,
    pub accessor: Option<SelectorAccessor>,
    pub pseudo_class: Option<String>,
    pub line_start: Option<i64>,
    pub line_end: Option<i64>,
    pub type_filter: Option<String>,
}

const VALID_COMPONENTS: &[&str] = &[
    "params",
    "returns",
    "decorators",
    "bases",
    "body",
    "statement",
    "proof",
    "binders",
    "attributes",
    "imports",
];

const VALID_PSEUDO_CLASSES: &[&str] = &[
    "KEYWORD_ONLY",
    "POSITIONAL_ONLY",
    "POSITIONAL_OR_KEYWORD",
];

/// Try to match a line-based selector `^(.+):([0-9]+)(?:-([0-9]+))?$` (no `::`).
///
/// As in the regex this replaces, `$` also matches before one trailing
/// newline (`a.py:10\n`, e.g. a selector read from a pipe) and `.` never
/// matches a newline, so any other newline rules the line form out.
fn try_parse_line_selector(s: &str) -> Option<ParsedSelector> {
    if s.contains("::") {
        return None;
    }
    let s = s.strip_suffix('\n').unwrap_or(s);
    if s.contains('\n') {
        return None;
    }
    // Find the last ':' so paths containing colons still work with greedy `.+`.
    let colon = s.rfind(':')?;
    if colon == 0 {
        return None;
    }
    let file_part = &s[..colon];
    let range_part = &s[colon + 1..];
    if range_part.is_empty() {
        return None;
    }
    let (start_str, end_str) = match range_part.split_once('-') {
        Some((a, b)) => (a, Some(b)),
        None => (range_part, None),
    };
    if start_str.is_empty() || !start_str.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let line_start: i64 = start_str.parse().ok()?;
    let line_end: i64 = match end_str {
        Some(es) => {
            if es.is_empty() || !es.bytes().all(|b| b.is_ascii_digit()) {
                return None;
            }
            es.parse().ok()?
        }
        None => line_start,
    };
    Some(ParsedSelector {
        file_path: file_part.to_string(),
        symbol_path: Vec::new(),
        component: None,
        accessor: None,
        pseudo_class: None,
        line_start: Some(line_start),
        line_end: Some(line_end),
        type_filter: None,
    })
}

struct SelectorCursor<'a> {
    src: &'a str,
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> SelectorCursor<'a> {
    fn new(src: &'a str) -> Self {
        Self {
            src,
            bytes: src.as_bytes(),
            pos: 0,
        }
    }

    fn skip_ws(&mut self) {
        while self.pos < self.bytes.len() && self.bytes[self.pos].is_ascii_whitespace() {
            self.pos += 1;
        }
    }

    fn rest(&self) -> &'a str {
        &self.src[self.pos..]
    }

    fn is_eof(&self) -> bool {
        self.pos >= self.bytes.len()
    }

    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }

    /// Paths can have spaces, including in explicit selectors.
    fn parse_path(&mut self) -> Result<String, String> {
        self.skip_ws();
        let start = self.pos;
        while self.pos < self.bytes.len() {
            let b = self.bytes[self.pos];
            if b == b':' || b == b'[' || b.is_ascii_control() {
                break;
            }
            self.pos += 1;
        }
        if self.pos == start {
            return Err(format!("Expected file path at byte {start} in {:?}", self.src));
        }
        Ok(self.src[start..self.pos].trim_end().to_string())
    }

    /// Accept Unicode names and primes in declaration selectors.
    fn try_parse_symbol_segment(&mut self) -> Option<String> {
        self.skip_ws();
        let start = self.pos;
        let rest = &self.src[start..];
        if rest.starts_with('«') {
            self.pos += rest.find('»')? + '»'.len_utf8();
        } else {
            for c in rest.chars() {
                if c == '_' || c == '*' || c.is_alphabetic()
                    || (self.pos > start && (c.is_numeric() || matches!(c, '\'' | '!' | '?')))
                {
                    self.pos += c.len_utf8();
                } else {
                    break;
                }
            }
        }
        (self.pos > start).then(|| self.src[start..self.pos].to_string())
    }

    /// Parse `symbol_path: symbol_segment ("." symbol_segment)*`.
    fn try_parse_symbol_path(&mut self) -> Result<Option<Vec<String>>, String> {
        self.skip_ws();
        let Some(first) = self.try_parse_symbol_segment() else {
            return Ok(None);
        };
        let mut segments = vec![first];
        loop {
            self.skip_ws();
            if self.peek() == Some(b'.') {
                self.pos += 1;
                match self.try_parse_symbol_segment() {
                    Some(seg) => segments.push(seg),
                    None => {
                        return Err(format!(
                            "Expected symbol segment after '.' at byte {} in {:?}",
                            self.pos, self.src
                        ));
                    }
                }
            } else {
                break;
            }
        }
        Ok(Some(segments))
    }

    /// Parse optional `TYPE_FILTER: /:(?:returns|type)\[...\]/`.
    fn try_parse_type_filter(&mut self) -> Result<Option<String>, String> {
        self.skip_ws();
        if self.peek() != Some(b':') {
            return Ok(None);
        }
        let after = &self.src[self.pos + 1..];
        let kind = if after.starts_with("returns[") {
            "returns"
        } else if after.starts_with("type[") {
            "type"
        } else {
            return Ok(None);
        };
        let open_idx = self.pos + 1 + kind.len();
        let mut depth: usize = 0;
        let mut i = open_idx;
        while i < self.bytes.len() {
            match self.bytes[i] {
                b'[' => depth += 1,
                b']' => {
                    depth -= 1;
                    if depth == 0 {
                        let end = i + 1;
                        let val = self.src[self.pos + 1..end].to_string();
                        self.pos = end;
                        return Ok(Some(val));
                    }
                }
                _ => {}
            }
            i += 1;
        }
        Err(format!(
            "Unclosed '[' in type filter at byte {} in {:?}",
            self.pos, self.src
        ))
    }

    /// Parse zero or more `component: "[" COMPONENT_NAME "]" accessor? pseudo_class?`.
    fn parse_components(
        &mut self,
    ) -> Result<Vec<(String, Option<SelectorAccessor>, Option<String>)>, String> {
        let mut components = Vec::new();
        loop {
            self.skip_ws();
            if self.peek() != Some(b'[') {
                break;
            }
            self.pos += 1; // '['
            self.skip_ws();
            let name_start = self.pos;
            while self.pos < self.bytes.len() && self.bytes[self.pos].is_ascii_alphabetic() {
                self.pos += 1;
            }
            let comp_name = &self.src[name_start..self.pos];
            if !VALID_COMPONENTS.contains(&comp_name) {
                return Err(format!(
                    "Invalid component name {comp_name:?} in selector {:?}",
                    self.src
                ));
            }
            self.skip_ws();
            if self.peek() != Some(b']') {
                return Err(format!(
                    "Expected ']' after component {comp_name:?} in selector {:?}",
                    self.src
                ));
            }
            self.pos += 1; // ']'

            // Optional accessor: `[IDENTIFIER | INT]`.
            //
            // A bracket group directly after `[COMPONENT_NAME]` is always the
            // accessor, even when it spells a component keyword: `f[params][body]`
            // is the parameter named `body`, not two components.  (The LALR grammar
            // shifts the `[`, and its lexer then only offers IDENTIFIER and INT.)
            // A further `[...]` after the accessor starts the next component.
            let mut accessor: Option<SelectorAccessor> = None;
            let saved = self.pos;
            self.skip_ws();
            if self.peek() == Some(b'[') {
                self.pos += 1;
                self.skip_ws();
                let val_start = self.pos;
                // INT: /-?[0-9]+/
                let acc = if self.peek() == Some(b'-')
                    || self.peek().is_some_and(|b| b.is_ascii_digit())
                {
                    if self.peek() == Some(b'-') {
                        self.pos += 1;
                    }
                    let digits_start = self.pos;
                    while self.pos < self.bytes.len() && self.bytes[self.pos].is_ascii_digit() {
                        self.pos += 1;
                    }
                    if self.pos == digits_start {
                        return Err(format!(
                            "Invalid integer accessor at byte {val_start} in {:?}",
                            self.src
                        ));
                    }
                    let int_str = &self.src[val_start..self.pos];
                    let v: i64 = int_str.parse().map_err(|e| format!("Invalid integer: {e}"))?;
                    SelectorAccessor::Int(v)
                } else if self
                    .peek()
                    .is_some_and(|b| b.is_ascii_alphabetic() || b == b'_')
                {
                    self.pos += 1;
                    while self.pos < self.bytes.len() && is_ident_continue(self.bytes[self.pos]) {
                        self.pos += 1;
                    }
                    SelectorAccessor::Name(self.src[val_start..self.pos].to_string())
                } else {
                    return Err(format!(
                        "Expected accessor identifier or integer at byte {val_start} in {:?}",
                        self.src
                    ));
                };

                self.skip_ws();
                if self.peek() != Some(b']') {
                    return Err(format!(
                        "Expected ']' after accessor at byte {} in {:?}",
                        self.pos, self.src
                    ));
                }
                self.pos += 1;
                accessor = Some(acc);
            } else {
                self.pos = saved;
            }

            // Optional pseudo_class: `:KEYWORD_ONLY | :POSITIONAL_ONLY | :POSITIONAL_OR_KEYWORD`
            let mut pseudo_class: Option<String> = None;
            self.skip_ws();
            if self.peek() == Some(b':') {
                let after = &self.src[self.pos + 1..];
                let mut matched = None;
                for &pc in VALID_PSEUDO_CLASSES {
                    if let Some(rest_after) = after.strip_prefix(pc) {
                        if rest_after
                            .as_bytes()
                            .first()
                            .is_none_or(|&b| !is_ident_continue(b))
                        {
                            matched = Some(pc);
                            break;
                        }
                    }
                }
                if let Some(pc) = matched {
                    self.pos += 1 + pc.len();
                    pseudo_class = Some(pc.to_string());
                } else {
                    return Err(format!(
                        "Invalid pseudo-class at byte {} in selector {:?}",
                        self.pos, self.src
                    ));
                }
            }

            components.push((comp_name.to_string(), accessor, pseudo_class));
        }
        Ok(components)
    }
}

fn parse_explicit_selector(src: &str) -> Result<ParsedSelector, String> {
    let mut cur = SelectorCursor::new(src);
    let file_path = cur.parse_path()?;
    cur.skip_ws();
    if !cur.rest().starts_with("::") {
        return Err(format!(
            "Expected '::' at byte {} in selector {:?}",
            cur.pos, src
        ));
    }
    cur.pos += 2;

    let symbol_path = cur.try_parse_symbol_path()?.unwrap_or_default();
    let type_filter = cur.try_parse_type_filter()?;
    let components = cur.parse_components()?;

    cur.skip_ws();
    if !cur.is_eof() {
        return Err(format!(
            "Unexpected trailing input {:?} at byte {} in selector {:?}",
            cur.rest(),
            cur.pos,
            src
        ));
    }

    let (component, accessor, pseudo_class) = components
        .into_iter()
        .next()
        .map(|(c, a, p)| (Some(c), a, p))
        .unwrap_or((None, None, None));

    Ok(ParsedSelector {
        file_path,
        symbol_path,
        component,
        accessor,
        pseudo_class,
        line_start: None,
        line_end: None,
        type_filter,
    })
}

fn parse_dotted_selector(src: &str) -> Result<ParsedSelector, String> {
    let mut cur = SelectorCursor::new(src);
    let symbol_path = cur.try_parse_symbol_path()?.ok_or_else(|| {
        format!("Expected symbol path at byte {} in selector {:?}", cur.pos, src)
    })?;
    let type_filter = cur.try_parse_type_filter()?;
    let components = cur.parse_components()?;

    cur.skip_ws();
    if !cur.is_eof() {
        return Err(format!(
            "Unexpected trailing input {:?} at byte {} in selector {:?}",
            cur.rest(),
            cur.pos,
            src
        ));
    }

    let (component, accessor, pseudo_class) = components
        .into_iter()
        .next()
        .map(|(c, a, p)| (Some(c), a, p))
        .unwrap_or((None, None, None));

    Ok(ParsedSelector {
        file_path: String::new(),
        symbol_path,
        component,
        accessor,
        pseudo_class,
        line_start: None,
        line_end: None,
        type_filter,
    })
}

/// Parse an extended selector string (`file.py::Sym[comp][acc]`, `a.b.Sym`,
/// `file.py:42`, `file.py:10-20`).
pub fn parse_extended_selector_rs(selector_str: &str) -> Result<ParsedSelector, String> {
    if !selector_str.contains("::") {
        if let Some(line_sel) = try_parse_line_selector(selector_str) {
            return Ok(line_sel);
        }
        return parse_dotted_selector(selector_str);
    }
    parse_explicit_selector(selector_str)
}

// ---------------------------------------------------------------------------
// PyO3 entry points
// ---------------------------------------------------------------------------

/// Parse metavariables from a pattern string.
/// Returns `list[(name, ellipsis, type_constraint)]`.
#[cfg(feature = "python")]
#[pyfunction]
pub fn parse_pattern_metavars(
    pattern_str: &str,
) -> PyResult<Vec<(String, bool, Option<String>)>> {
    let metavars =
        parse_pattern_metavars_rs(pattern_str).map_err(PyValueError::new_err)?;
    Ok(metavars
        .into_iter()
        .map(|mv| (mv.name, mv.ellipsis, mv.type_constraint))
        .collect())
}

/// Parse metavariables and replace them with `__META_<NAME>__` placeholders.
/// Returns `(temp_code, list[(placeholder, name, ellipsis, type_constraint)])`.
#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (pattern_str, language="python"))]
pub fn replace_pattern_metavars(
    pattern_str: &str,
    language: &str,
) -> PyResult<(String, Vec<(String, String, bool, Option<String>)>)> {
    let (temp_code, entries) =
        replace_pattern_metavars_rs(pattern_str, language).map_err(PyValueError::new_err)?;
    let py_entries = entries
        .into_iter()
        .map(|(ph, mv)| (ph, mv.name, mv.ellipsis, mv.type_constraint))
        .collect();
    Ok((temp_code, py_entries))
}

/// Parse an extended selector string into its constituent fields.
/// Returns `(file_path, symbol_path, component, accessor, pseudo_class, line_start, line_end, type_filter)`.
#[cfg(feature = "python")]
#[pyfunction]
pub fn parse_extended_selector(
    py: Python<'_>,
    selector_str: &str,
) -> PyResult<(
    String,
    Vec<String>,
    Option<String>,
    Option<Py<PyAny>>,
    Option<String>,
    Option<i64>,
    Option<i64>,
    Option<String>,
)> {
    let parsed =
        parse_extended_selector_rs(selector_str).map_err(PyValueError::new_err)?;
    let py_accessor: Option<Py<PyAny>> = match parsed.accessor {
        Some(SelectorAccessor::Int(n)) => Some(n.into_pyobject(py)?.into_any().unbind()),
        Some(SelectorAccessor::Name(s)) => Some(s.into_pyobject(py)?.into_any().unbind()),
        None => None,
    };
    Ok((
        parsed.file_path,
        parsed.symbol_path,
        parsed.component,
        py_accessor,
        parsed.pseudo_class,
        parsed.line_start,
        parsed.line_end,
        parsed.type_filter,
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pattern_metavars_basic_and_nested_oracle() {
        assert_eq!(
            parse_pattern_metavars_rs("print($MSG)").unwrap(),
            vec![ParsedMetaVar {
                name: "MSG".into(),
                ellipsis: false,
                type_constraint: None
            }]
        );
        assert_eq!(
            parse_pattern_metavars_rs("func($...ARGS, $_, $X:str, $Y:!int)").unwrap(),
            vec![
                ParsedMetaVar { name: "ARGS".into(), ellipsis: true, type_constraint: None },
                ParsedMetaVar { name: "_".into(), ellipsis: false, type_constraint: None },
                ParsedMetaVar { name: "X".into(), ellipsis: false, type_constraint: Some("str".into()) },
                ParsedMetaVar { name: "Y".into(), ellipsis: false, type_constraint: Some("!int".into()) },
            ]
        );
        assert_eq!(
            parse_pattern_metavars_rs("$X:returns[Dict[str, List[Optional[int]]]]").unwrap(),
            vec![ParsedMetaVar {
                name: "X".into(),
                ellipsis: false,
                type_constraint: Some("returns[Dict[str, List[Optional[int]]]]".into()),
            }]
        );
        assert_eq!(
            parse_pattern_metavars_rs("{$K: $V}").unwrap(),
            vec![
                ParsedMetaVar { name: "K".into(), ellipsis: false, type_constraint: None },
                ParsedMetaVar { name: "V".into(), ellipsis: false, type_constraint: None },
            ]
        );
        assert!(parse_pattern_metavars_rs("").is_err());
        assert!(parse_pattern_metavars_rs("$bad").is_err());
        assert!(parse_pattern_metavars_rs("foo$").is_err());
    }

    #[test]
    fn pattern_replacement_dict_ellipsis() {
        let (code, _) =
            replace_pattern_metavars_rs("f({\"k\": 1, $...A}, {\"k\": 2, $...A})", "python")
                .unwrap();
        assert_eq!(
            code,
            "f({\"k\": 1, __META_A__: None}, {\"k\": 2, __META_A__: None})"
        );
        let (code2, _) = replace_pattern_metavars_rs("{\"k\": 1, ...}", "python").unwrap();
        assert_eq!(code2, "{\"k\": 1, **__EMEND_SPREAD__}");
    }

    #[test]
    fn selector_parsing_variants() {
        let s1 = parse_extended_selector_rs("src/mod/file.py::Class.method[params][0]:KEYWORD_ONLY")
            .unwrap();
        assert_eq!(s1.file_path, "src/mod/file.py");
        assert_eq!(s1.symbol_path, vec!["Class", "method"]);
        assert_eq!(s1.component.as_deref(), Some("params"));
        assert_eq!(s1.accessor, Some(SelectorAccessor::Int(0)));
        assert_eq!(s1.pseudo_class.as_deref(), Some("KEYWORD_ONLY"));

        let s2 = parse_extended_selector_rs("file.py:10-20").unwrap();
        assert_eq!(s2.file_path, "file.py");
        assert_eq!(s2.line_start, Some(10));
        assert_eq!(s2.line_end, Some(20));

        let s2n = parse_extended_selector_rs("file.py:10-20\n").unwrap();
        assert_eq!((s2n.file_path.as_str(), s2n.line_start, s2n.line_end), ("file.py", Some(10), Some(20)));
        assert!(parse_extended_selector_rs("file.py:10\n\n").is_err());
        assert!(parse_extended_selector_rs("a\nfile.py:10").is_err());

        let s3 = parse_extended_selector_rs("path.to.file.SomeSymbol[params][ctx]").unwrap();
        assert_eq!(s3.file_path, "");
        assert_eq!(s3.symbol_path, vec!["path", "to", "file", "SomeSymbol"]);
        assert_eq!(s3.component.as_deref(), Some("params"));
        assert_eq!(s3.accessor, Some(SelectorAccessor::Name("ctx".into())));

        let s4 = parse_extended_selector_rs("**/*.py::Test*:returns[Dict[str, List[int]]]").unwrap();
        assert_eq!(s4.file_path, "**/*.py");
        assert_eq!(s4.symbol_path, vec!["Test*"]);
        assert_eq!(s4.type_filter.as_deref(), Some("returns[Dict[str, List[int]]]"));

        let s5 = parse_extended_selector_rs("file.py::[imports]").unwrap();
        assert_eq!(s5.file_path, "file.py");
        assert!(s5.symbol_path.is_empty());
        assert_eq!(s5.component.as_deref(), Some("imports"));

        // A bracket group right after a component is its accessor, whatever it spells.
        for keyword in VALID_COMPONENTS {
            let s6 = parse_extended_selector_rs(&format!("file.py::func[params][{keyword}]")).unwrap();
            assert_eq!(s6.component.as_deref(), Some("params"));
            assert_eq!(s6.accessor, Some(SelectorAccessor::Name((*keyword).to_string())));
        }
        let s7 = parse_extended_selector_rs("f[params][params]:KEYWORD_ONLY").unwrap();
        assert_eq!(s7.accessor, Some(SelectorAccessor::Name("params".into())));
        assert_eq!(s7.pseudo_class.as_deref(), Some("KEYWORD_ONLY"));
        // After the accessor, a bracket group must be a component again.
        assert!(parse_extended_selector_rs("file.py::func[params][body][0]").is_err());
        assert!(parse_extended_selector_rs("file.py::func[params][0][body]").is_ok());

        assert!(parse_extended_selector_rs("Vec::new()").is_err());
        assert!(parse_extended_selector_rs("std::collections::HashMap").is_err());
        assert!(parse_extended_selector_rs("file.py::func[unknown]").is_err());
    }
}
