//! Native Rust editor search engine: fuzzy subsequence matching, relevance
//! scoring, partial-pattern normalization, FTS5 trigram index management, and
//! fast SQLite symbol/file search over `parse.db`.

use std::path::Path;

use rustc_hash::FxHashMap;
use sqlite::{Connection, State, Value};

#[cfg(feature = "python")]
use pyo3::prelude::*;
#[cfg(feature = "python")]
use pyo3::types::{PyDict, PyList};

// ---------------------------------------------------------------------------
// Identifier splitting, fuzzy matching, and scoring
// ---------------------------------------------------------------------------

/// Split `name` at snake_case (`_`) and camelCase (`[a-z][A-Z]`) boundaries.
pub fn split_identifier_rs(name: &str) -> Vec<String> {
    let mut parts = Vec::new();
    let mut current = String::new();
    let mut prev_lower = false;

    for ch in name.chars() {
        if ch == '_' {
            if !current.is_empty() {
                parts.push(std::mem::take(&mut current));
            }
            prev_lower = false;
            continue;
        }
        if prev_lower && ch.is_ascii_uppercase() {
            if !current.is_empty() {
                parts.push(std::mem::take(&mut current));
            }
        }
        current.push(ch);
        prev_lower = ch.is_ascii_lowercase();
    }
    if !current.is_empty() {
        parts.push(current);
    }
    parts
}

/// Check if `search` is a subsequence of `path` with at most `max_subs`
/// substitutions. Single linear traversal of `path` in O(n + m) time.
pub fn is_fuzzy_subsequence_rs(search: &str, path: &str, max_subs: usize) -> bool {
    let s: Vec<char> = search.to_lowercase().chars().collect();
    let p: Vec<char> = path.to_lowercase().chars().collect();
    let n = s.len();
    let m = p.len();

    if n == 0 {
        return true;
    }
    if n > m + max_subs {
        return false;
    }

    let mut si: Vec<isize> = vec![-1; max_subs + 1];
    si[0] = 0;

    for c in p {
        for k in (0..=max_subs).rev() {
            let cur = si[k];
            if cur < 0 || (cur as usize) >= n {
                continue;
            }
            let u = cur as usize;
            if s[u] == c {
                si[k] = cur + 1;
            } else if k < max_subs {
                let new_si = cur + 1;
                if si[k + 1] < new_si {
                    si[k + 1] = new_si;
                }
            }
        }
        if si.iter().any(|&x| x >= n as isize) {
            return true;
        }
    }

    si.iter().any(|&x| x >= n as isize)
}

/// Score a file path against `query`. Higher is more relevant.
pub fn score_file_rs(file_path: &str, query: &str) -> f64 {
    let q = query.to_lowercase();
    let p = file_path.to_lowercase();
    let basename = Path::new(file_path)
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_lowercase();

    let q_len = q.chars().count();
    let p_len = p.chars().count();
    let base_len = basename.chars().count();

    if basename == q {
        return 1100.0;
    }
    if basename.starts_with(&q) {
        return 1080.0 - (base_len.saturating_sub(q_len) as f64);
    }
    if p.contains(&q) {
        return 1050.0 - (p_len.saturating_sub(q_len).min(100) as f64);
    }
    if is_fuzzy_subsequence_rs(&q, &p, 1) {
        return 300.0 - (p_len.saturating_sub(q_len).min(100) as f64);
    }
    0.0
}

/// Score a symbol against `query`. Higher is more relevant.
pub fn score_symbol_rs(name: &str, qualified_name: &str, query: &str) -> f64 {
    let q = query.to_lowercase();
    let n = name.to_lowercase();
    let name_len = name.chars().count();
    let query_len = query.chars().count();

    // Exact match
    if n == q {
        return 1000.0;
    }

    // Prefix match
    if n.starts_with(&q) {
        let penalty = (name_len as isize - query_len as isize) * 2;
        return 900.0 - (penalty.min(100) as f64);
    }

    // Segment-start match (snake_case or camelCase boundary)
    let segments = split_identifier_rs(name);
    for (i, seg) in segments.iter().enumerate() {
        if seg.to_lowercase().starts_with(&q) {
            let penalty = (name_len as isize - query_len as isize) * 2;
            return 800.0 - (i as f64) * 50.0 - (penalty.min(100) as f64);
        }
    }

    // Contiguous substring match (use char index to match Python str.find)
    if let Some(byte_idx) = n.find(&q) {
        let char_idx = n[..byte_idx].chars().count();
        let preceded_by_underscore = char_idx > 0
            && name
                .chars()
                .nth(char_idx - 1)
                .is_some_and(|ch| ch == '_');
        if preceded_by_underscore {
            return 700.0 - ((char_idx * 5).min(100) as f64);
        }
        return 600.0 - ((char_idx * 5).min(100) as f64);
    }

    // Qualified-name substring
    let qn = qualified_name.to_lowercase();
    if qn.contains(&q) {
        return 400.0;
    }

    // Fuzzy subsequence match — query chars appear in order
    let n_chars: Vec<char> = n.chars().collect();
    let mut j = 0usize;
    for ch in q.chars() {
        let Some(rel) = n_chars[j..].iter().position(|&c| c == ch) else {
            return 0.0;
        };
        j = j + rel + 1;
    }
    200.0 - ((j * 2).min(100) as f64)
}

// ---------------------------------------------------------------------------
// Partial pattern normalization
// ---------------------------------------------------------------------------

fn is_python_keyword(tok: &str) -> bool {
    matches!(
        tok,
        "True"
            | "False"
            | "None"
            | "and"
            | "or"
            | "not"
            | "in"
            | "is"
            | "if"
            | "else"
            | "elif"
            | "for"
            | "while"
            | "return"
            | "import"
            | "from"
            | "as"
            | "def"
            | "class"
            | "with"
            | "try"
            | "except"
            | "finally"
            | "raise"
            | "pass"
            | "break"
            | "continue"
            | "yield"
            | "assert"
            | "del"
            | "global"
            | "nonlocal"
            | "lambda"
            | "async"
            | "await"
    )
}

/// Try to make an incomplete pattern parseable.
/// Returns `(normalized_pattern_or_None, literal_hints)`.
pub fn normalize_partial_pattern_rs(raw: &str) -> (Option<String>, Vec<String>) {
    // Extract identifier literals (`[a-zA-Z_]\w*`)
    let mut literals = Vec::new();
    let chars: Vec<char> = raw.chars().collect();
    let mut i = 0;
    while i < chars.len() {
        let ch = chars[i];
        if ch.is_ascii_alphabetic() || ch == '_' {
            let start = i;
            i += 1;
            while i < chars.len() && (chars[i].is_alphanumeric() || chars[i] == '_') {
                i += 1;
            }
            let tok: String = chars[start..i].iter().collect();
            if !is_python_keyword(&tok) && !tok.starts_with('$') {
                literals.push(tok);
            }
        } else {
            i += 1;
        }
    }

    let mut normalized = raw.trim_end().to_string();

    // Trailing bare `$` -> `$_`
    if normalized.ends_with('$') {
        normalized.push('_');
    } else if normalized.ends_with("$...") {
        // Trailing `$...` without name -> `$...TAIL`
        normalized.push_str("TAIL");
    }

    // Close unclosed grouping characters
    for (open_ch, close_ch) in [('(', ')'), ('[', ']'), ('{', '}')] {
        let opens = normalized.chars().filter(|&c| c == open_ch).count();
        let closes = normalized.chars().filter(|&c| c == close_ch).count();
        if opens > closes {
            for _ in 0..(opens - closes) {
                normalized.push(close_ch);
            }
        }
    }

    if crate::syntax::parse_pattern_metavars_rs(&normalized).is_ok() {
        (Some(normalized), literals)
    } else {
        (None, literals)
    }
}

// ---------------------------------------------------------------------------
// SQLite FTS5 trigram index & fast symbol/file search
// ---------------------------------------------------------------------------

#[derive(Debug, Clone)]
pub struct SymbolSearchHit {
    pub name: String,
    pub qualified_name: String,
    pub kind: String,
    pub file_path: String,
    pub line: i64,
    pub end_line: i64,
    pub signature: Option<String>,
    pub returns: Option<String>,
    pub depth: i64,
    pub parent: Option<String>,
    pub score: f64,
}

#[derive(Debug, Clone)]
pub struct FileSearchHit {
    pub name: String,
    pub file_path: String,
    pub line: i64,
    pub score: f64,
}

pub fn fts5_available(conn: &Connection) -> bool {
    let ok = conn
        .execute("CREATE VIRTUAL TABLE IF NOT EXISTS _fts5_probe USING fts5(x, tokenize='trigram')")
        .is_ok();
    let _ = conn.execute("DROP TABLE IF EXISTS _fts5_probe");
    ok
}

/// Rebuild the `symbol_fts` and `file_fts` trigram tables on `conn`.
pub fn rebuild_fts_conn(conn: &Connection) -> Result<usize, String> {
    if !fts5_available(conn) {
        return Ok(0);
    }
    conn.execute("DROP TABLE IF EXISTS symbol_fts")
        .map_err(|e| e.to_string())?;
    conn.execute(
        "CREATE VIRTUAL TABLE symbol_fts USING fts5(\
            name, qualified_name, signature,\
            content='symbol_index', content_rowid='rowid',\
            tokenize='trigram', detail=none\
        )",
    )
    .map_err(|e| e.to_string())?;
    conn.execute(
        "INSERT INTO symbol_fts(rowid, name, qualified_name, signature) \
         SELECT rowid, name, qualified_name, COALESCE(signature, '') FROM symbol_index",
    )
    .map_err(|e| e.to_string())?;

    conn.execute("DROP TABLE IF EXISTS file_fts")
        .map_err(|e| e.to_string())?;
    conn.execute(
        "CREATE VIRTUAL TABLE file_fts USING fts5(\
            file_path,\
            tokenize='trigram'\
        )",
    )
    .map_err(|e| e.to_string())?;
    conn.execute(
        "INSERT INTO file_fts(file_path) SELECT DISTINCT file_path FROM symbol_index",
    )
    .map_err(|e| e.to_string())?;

    let mut count = 0usize;
    if let Ok(mut st) = conn.prepare("SELECT COUNT(*) FROM symbol_fts") {
        if let Ok(State::Row) = st.next() {
            count += st.read::<i64, _>(0).unwrap_or(0).max(0) as usize;
        }
    }
    if let Ok(mut st) = conn.prepare("SELECT COUNT(*) FROM file_fts") {
        if let Ok(State::Row) = st.next() {
            count += st.read::<i64, _>(0).unwrap_or(0).max(0) as usize;
        }
    }
    Ok(count)
}

/// Rebuild FTS5 tables on a `parse.db` path.
pub fn rebuild_fts_db_rs(db_path: &str) -> Result<usize, String> {
    let conn = Connection::open(db_path).map_err(|e| e.to_string())?;
    let _ = conn.execute("PRAGMA busy_timeout = 30000");
    let _ = conn.execute("PRAGMA journal_mode = WAL");
    rebuild_fts_conn(&conn)
}

fn has_fts_table(conn: &Connection, name: &str) -> bool {
    let Ok(mut st) = conn.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?") else {
        return false;
    };
    if st.bind((1, name)).is_err() {
        return false;
    }
    matches!(st.next(), Ok(State::Row))
}

fn read_opt_string(st: &sqlite::Statement<'_>, idx: usize) -> Option<String> {
    st.read::<Option<String>, _>(idx).ok().flatten()
}

fn collect_symbol_rows(
    conn: &Connection,
    sql: &str,
    params: &[Value],
    candidates: &mut FxHashMap<i64, SymbolSearchHit>,
) {
    let Ok(mut st) = conn.prepare(sql) else {
        return;
    };
    for (i, v) in params.iter().enumerate() {
        if st.bind((i + 1, v.clone())).is_err() {
            return;
        }
    }
    while let Ok(State::Row) = st.next() {
        let rid = st.read::<i64, _>(0).unwrap_or(0);
        if candidates.contains_key(&rid) {
            continue;
        }
        let name = st.read::<String, _>(1).unwrap_or_default();
        let qualified_name = st.read::<Option<String>, _>(2).ok().flatten().unwrap_or_default();
        let kind = st.read::<Option<String>, _>(3).ok().flatten().unwrap_or_default();
        let file_path = st.read::<String, _>(4).unwrap_or_default();
        let line = st.read::<i64, _>(5).unwrap_or(1);
        let end_line = st.read::<i64, _>(6).unwrap_or(line);
        let signature = read_opt_string(&st, 7);
        let returns = read_opt_string(&st, 8);
        let depth = st.read::<i64, _>(9).unwrap_or(1);
        let parent = read_opt_string(&st, 10);
        candidates.insert(
            rid,
            SymbolSearchHit {
                name,
                qualified_name,
                kind,
                file_path,
                line,
                end_line,
                signature,
                returns,
                depth,
                parent,
                score: 0.0,
            },
        );
    }
}

/// Execute the multi-strategy SQLite + FTS5 symbol search on `parse.db`.
pub fn search_symbols_db_rs(
    db_path: &str,
    query: &str,
    limit: usize,
    file_scope: Option<&str>,
    kind: Option<&str>,
) -> Result<Vec<SymbolSearchHit>, String> {
    let conn = Connection::open(db_path).map_err(|e| e.to_string())?;
    let _ = conn.execute("PRAGMA busy_timeout = 5000");
    let _ = conn.execute("PRAGMA mmap_size = 268435456");
    let _ = conn.execute("PRAGMA cache_size = -65536");
    search_symbols_conn(&conn, query, limit, file_scope, kind)
}

pub fn search_symbols_conn(
    conn: &Connection,
    query: &str,
    limit: usize,
    file_scope: Option<&str>,
    kind: Option<&str>,
) -> Result<Vec<SymbolSearchHit>, String> {
    let query_lower = query.to_lowercase();
    let per_strategy_limit = (limit * 4).max(200) as i64;
    let mut candidates: FxHashMap<i64, SymbolSearchHit> = FxHashMap::default();

    const BASE: &str = "SELECT rowid, name, qualified_name, kind, file_path, \
                        line, end_line, signature, returns, depth, parent \
                        FROM symbol_index";

    // Strategy 1: exact name
    collect_symbol_rows(
        conn,
        &format!("{BASE} WHERE name = ? LIMIT ?"),
        &[Value::String(query.to_string()), Value::Integer(per_strategy_limit)],
        &mut candidates,
    );

    // Strategy 2: case-insensitive exact
    if query != query_lower {
        collect_symbol_rows(
            conn,
            &format!("{BASE} WHERE lower(name) = ? AND name != ? LIMIT ?"),
            &[
                Value::String(query_lower.clone()),
                Value::String(query.to_string()),
                Value::Integer(per_strategy_limit),
            ],
            &mut candidates,
        );
    }

    // Strategy 3: prefix range scan on idx_sym_name
    let upper = if let Some(last) = query.chars().last() {
        let prefix_len = query.len() - last.len_utf8();
        let next_ch = char::from_u32((last as u32) + 1).unwrap_or('~');
        format!("{}{next_ch}", &query[..prefix_len])
    } else {
        "~".to_string()
    };
    collect_symbol_rows(
        conn,
        &format!("{BASE} WHERE name >= ? AND name < ? AND name != ? LIMIT ?"),
        &[
            Value::String(query.to_string()),
            Value::String(upper),
            Value::String(query.to_string()),
            Value::Integer(per_strategy_limit),
        ],
        &mut candidates,
    );

    // Strategy 4: case-insensitive prefix
    collect_symbol_rows(
        conn,
        &format!("{BASE} WHERE lower(name) LIKE ? AND lower(name) != ? LIMIT ?"),
        &[
            Value::String(format!("{query_lower}%")),
            Value::String(query_lower.clone()),
            Value::Integer(per_strategy_limit),
        ],
        &mut candidates,
    );

    // FTS5 strategies (needs >= 3 chars)
    let fts_ok = query.chars().count() >= 3 && has_fts_table(conn, "symbol_fts");
    let like_arg = format!("%{query}%");

    if fts_ok {
        let sql = "SELECT s.rowid, s.name, s.qualified_name, s.kind, s.file_path, \
                   s.line, s.end_line, s.signature, s.returns, s.depth, s.parent \
                   FROM symbol_fts f JOIN symbol_index s ON f.rowid = s.rowid \
                   WHERE f.name LIKE ? AND instr(lower(s.name), lower(?)) > 0 LIMIT ?";
        collect_symbol_rows(
            conn,
            sql,
            &[
                Value::String(like_arg.clone()),
                Value::String(query.to_string()),
                Value::Integer(per_strategy_limit),
            ],
            &mut candidates,
        );
    }

    // Strategy 6: qualified_name for dotted queries
    if query.contains('.') {
        collect_symbol_rows(
            conn,
            &format!("{BASE} WHERE qualified_name LIKE ? LIMIT ?"),
            &[Value::String(like_arg.clone()), Value::Integer(per_strategy_limit)],
            &mut candidates,
        );
        if fts_ok {
            let sql = "SELECT s.rowid, s.name, s.qualified_name, s.kind, s.file_path, \
                       s.line, s.end_line, s.signature, s.returns, s.depth, s.parent \
                       FROM symbol_fts f JOIN symbol_index s ON f.rowid = s.rowid \
                       WHERE f.qualified_name LIKE ? AND instr(lower(s.qualified_name), lower(?)) > 0 LIMIT ?";
            collect_symbol_rows(
                conn,
                sql,
                &[
                    Value::String(like_arg.clone()),
                    Value::String(query.to_string()),
                    Value::Integer(per_strategy_limit),
                ],
                &mut candidates,
            );
        }
    }

    // Strategy 7: signature substring
    if fts_ok {
        let sql = "SELECT s.rowid, s.name, s.qualified_name, s.kind, s.file_path, \
                   s.line, s.end_line, s.signature, s.returns, s.depth, s.parent \
                   FROM symbol_fts f JOIN symbol_index s ON f.rowid = s.rowid \
                   WHERE f.signature LIKE ? AND instr(lower(s.signature), lower(?)) > 0 LIMIT ?";
        collect_symbol_rows(
            conn,
            sql,
            &[
                Value::String(like_arg),
                Value::String(query.to_string()),
                Value::Integer(per_strategy_limit),
            ],
            &mut candidates,
        );
    }

    let mut items: Vec<SymbolSearchHit> = candidates
        .into_values()
        .filter(|c| file_scope.is_none_or(|fs| in_file_scope(&c.file_path, fs)))
        .filter(|c| kind.is_none_or(|k| c.kind == k))
        .map(|mut c| {
            let s = score_symbol_rs(&c.name, &c.qualified_name, query);
            c.score = (s * 10.0).round() / 10.0;
            c
        })
        .collect();

    items.sort_by(|a, b| {
        b.score
            .partial_cmp(&a.score)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| a.name.len().cmp(&b.name.len()))
            .then_with(|| a.file_path.cmp(&b.file_path))
    });
    items.truncate(limit);
    Ok(items)
}

fn in_file_scope(file: &str, scope: &str) -> bool {
    // The editor accepts partial names. An absolute scope from the MCP
    // server names a path, so a.py cannot also select a.pyi.
    if Path::new(scope).is_absolute() {
        Path::new(file).starts_with(scope)
    } else {
        file.contains(scope)
    }
}

/// Filter, fuzzy-match, and score a list of file paths in Rust.
pub fn filter_and_score_files_rs(
    file_paths: &[String],
    project_root: &str,
    query: &str,
    limit: usize,
    file_scope: Option<&str>,
) -> Vec<FileSearchHit> {
    let q_lower = query.to_lowercase();
    let root_path = Path::new(project_root);
    let mut items = Vec::new();
    let mut seen = rustc_hash::FxHashSet::default();

    for fp in file_paths {
        if !seen.insert(fp.as_str()) {
            continue;
        }
        if let Some(fs) = file_scope {
            if !in_file_scope(fp, fs) {
                continue;
            }
        }
        let display_path = Path::new(fp)
            .strip_prefix(root_path)
            .map(|p| p.to_string_lossy().into_owned())
            .unwrap_or_else(|_| fp.clone());

        if !q_lower.is_empty()
            && !display_path.to_lowercase().contains(&q_lower)
            && !is_fuzzy_subsequence_rs(query, &display_path, 1)
        {
            continue;
        }
        let score = score_file_rs(&display_path, query);
        if score > 0.0 {
            let name = Path::new(fp)
                .file_name()
                .and_then(|s| s.to_str())
                .unwrap_or(fp)
                .to_string();
            items.push(FileSearchHit {
                name,
                file_path: fp.clone(),
                line: 1,
                score,
            });
        }
    }

    items.sort_by(|a, b| {
        b.score
            .partial_cmp(&a.score)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| a.file_path.cmp(&b.file_path))
    });
    items.truncate(limit);
    items
}

// ---------------------------------------------------------------------------
// PyO3 entry points
// ---------------------------------------------------------------------------

#[cfg(feature = "python")]
#[pyfunction]
pub fn split_identifier(name: &str) -> Vec<String> {
    split_identifier_rs(name)
}

#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (search, path, max_subs=1))]
pub fn is_fuzzy_subsequence(search: &str, path: &str, max_subs: usize) -> bool {
    is_fuzzy_subsequence_rs(search, path, max_subs)
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn score_file(file_path: &str, query: &str) -> f64 {
    score_file_rs(file_path, query)
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn score_symbol(name: &str, qualified_name: &str, query: &str) -> f64 {
    score_symbol_rs(name, qualified_name, query)
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn normalize_partial_pattern(raw: &str) -> (Option<String>, Vec<String>) {
    normalize_partial_pattern_rs(raw)
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn rebuild_fts_db(py: Python<'_>, db_path: &str) -> PyResult<usize> {
    py.detach(|| rebuild_fts_db_rs(db_path))
        .map_err(pyo3::exceptions::PyRuntimeError::new_err)
}

#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (db_path, query, limit=50, file_scope=None, kind=None))]
pub fn search_symbols_db<'py>(
    py: Python<'py>,
    db_path: &str,
    query: &str,
    limit: usize,
    file_scope: Option<&str>,
    kind: Option<&str>,
) -> PyResult<Bound<'py, PyList>> {
    let hits = py
        .detach(|| search_symbols_db_rs(db_path, query, limit, file_scope, kind))
        .map_err(pyo3::exceptions::PyRuntimeError::new_err)?;
    let list = PyList::empty(py);
    for h in hits {
        let d = PyDict::new(py);
        d.set_item("name", h.name)?;
        d.set_item("qualified_name", h.qualified_name)?;
        d.set_item("kind", h.kind)?;
        d.set_item("file_path", h.file_path)?;
        d.set_item("line", h.line)?;
        d.set_item("end_line", h.end_line)?;
        d.set_item("signature", h.signature)?;
        d.set_item("returns", h.returns)?;
        d.set_item("depth", h.depth)?;
        d.set_item("parent", h.parent)?;
        d.set_item("score", h.score)?;
        list.append(d)?;
    }
    Ok(list)
}

#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (file_paths, project_root, query, limit=50, file_scope=None))]
pub fn filter_and_score_files<'py>(
    py: Python<'py>,
    file_paths: Vec<String>,
    project_root: &str,
    query: &str,
    limit: usize,
    file_scope: Option<&str>,
) -> PyResult<Bound<'py, PyList>> {
    let hits = py.detach(|| {
        filter_and_score_files_rs(&file_paths, project_root, query, limit, file_scope)
    });
    let list = PyList::empty(py);
    for h in hits {
        let d = PyDict::new(py);
        d.set_item("kind", "file")?;
        d.set_item("name", h.name)?;
        d.set_item("file_path", h.file_path)?;
        d.set_item("line", h.line)?;
        d.set_item("score", h.score)?;
        list.append(d)?;
    }
    Ok(list)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn identifier_split_and_fuzzy_subsequence() {
        assert_eq!(split_identifier_rs("parse_pattern"), vec!["parse", "pattern"]);
        assert_eq!(split_identifier_rs("EditorSearchEngine"), vec!["Editor", "Search", "Engine"]);
        assert!(is_fuzzy_subsequence_rs("esrc", "editor_search.py", 1));
        assert!(is_fuzzy_subsequence_rs("foo", "fXo", 1));
        assert!(!is_fuzzy_subsequence_rs("xyz", "abc", 1));
    }

    #[test]
    fn symbol_and_file_scoring_order() {
        let exact = score_symbol_rs("parse_pattern", "mod.parse_pattern", "parse_pattern");
        let prefix = score_symbol_rs("parse_pattern", "mod.parse_pattern", "parse");
        let segment = score_symbol_rs("parse_pattern", "mod.parse_pattern", "pat");
        let qn = score_symbol_rs("other", "parse_mod.other", "parse_mod");
        assert!(exact > prefix);
        assert!(prefix > segment);
        assert!(segment > qn);

        let f_exact = score_file_rs("src/foo.py", "foo.py");
        let f_prefix = score_file_rs("src/foobar.py", "foo");
        let f_sub = score_file_rs("src/bar/baz.py", "bar/b");
        assert!(f_exact > f_prefix);
        assert!(f_prefix > f_sub);
    }

    #[test]
    fn partial_pattern_normalization() {
        let (norm, lits) = normalize_partial_pattern_rs("print($");
        assert_eq!(norm.as_deref(), Some("print($_)"));
        assert_eq!(lits, vec!["print"]);

        let (norm2, _) = normalize_partial_pattern_rs("func($X, $...");
        assert_eq!(norm2.as_deref(), Some("func($X, $...TAIL)"));
    }
}
