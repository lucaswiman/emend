//! Native Rust project store: project root discovery, `parse.db` schema &
//! symbol/FTS5 indexing, parallel file manifest scanning, cache compaction,
//! and `facts.db` lifecycle management.

use std::path::{Path, PathBuf};

use rayon::prelude::*;
use rustc_hash::FxHashMap;
use sqlite::{Connection, State, Value};

#[cfg(feature = "python")]
use pyo3::prelude::*;

use crate::editor_search::rebuild_fts_conn;
use crate::scanner;
use crate::scope::config_for_ext;
use crate::symbols::{collect_symbols_from_tree, RustSymbol};

pub const PARSE_DB_SCHEMA_VERSION: &str = "15";

/// Supported source extensions for full-project indexing.
pub const DEFAULT_SOURCE_EXTENSIONS: &[&str] = &["py", "pyi", "ts", "tsx", "js", "jsx", "mjs", "cjs", "rs", "lean"];

// ---------------------------------------------------------------------------
// Project root & shared data root discovery
// ---------------------------------------------------------------------------

/// Find the project root for `path`: the nearest directory, walking upward,
/// that is a Git checkout or holds a project file.
///
/// The rules are those of `project_config.py::find_project_root`, so both
/// CLIs agree on the root (and therefore on module names and on which files
/// a rename covers): a `.git` file or a `.git/HEAD`, an emend config file, or
/// a language project file. A bare `.emend/` directory (only a cache) and an
/// empty `.git/` directory are not markers.
pub fn find_project_root_rs(path: &Path) -> PathBuf {
    let abs = std::fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf());
    let start = if abs.is_file() {
        abs.parent().map(Path::to_path_buf).unwrap_or(abs.clone())
    } else {
        abs.clone()
    };

    const MARKERS: &[&str] = &[
        ".emend/config.toml",
        ".emend/rules.yaml",
        ".emend/mappings.yaml",
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "package.json",
        "tsconfig.json",
        "Cargo.toml",
        "lakefile.lean",
        "lakefile.toml",
        "lean-toolchain",
    ];

    let mut cur = start.as_path();
    loop {
        let git = cur.join(".git");
        if git.is_file() || git.join("HEAD").is_file() {
            return cur.to_path_buf();
        }
        if MARKERS.iter().any(|marker| cur.join(marker).exists()) {
            return cur.to_path_buf();
        }
        match cur.parent() {
            Some(parent) => cur = parent,
            None => return start,
        }
    }
}

/// Resolve the main checkout root for user-managed shared data (e.g. `.emend/mappings.yaml`),
/// following git worktree `.git` file pointers to the shared main repo root.
pub fn resolve_shared_data_root_rs(project_root: &Path) -> PathBuf {
    let root = std::fs::canonicalize(project_root).unwrap_or_else(|_| project_root.to_path_buf());
    let git_path = root.join(".git");
    if git_path.exists() {
        if git_path.is_file() {
            if let Ok(text) = std::fs::read_to_string(&git_path) {
                if let Some(rest) = text.trim().strip_prefix("gitdir:") {
                    let raw = PathBuf::from(rest.trim());
                    let gitdir = if raw.is_absolute() {
                        raw
                    } else {
                        std::fs::canonicalize(root.join(raw)).unwrap_or_else(|_| root.join(rest.trim()))
                    };
                    let commondir_file = gitdir.join("commondir");
                    if commondir_file.is_file() {
                        if let Ok(commondir) = std::fs::read_to_string(&commondir_file) {
                            let main_git = std::fs::canonicalize(gitdir.join(commondir.trim()))
                                .unwrap_or_else(|_| gitdir.join(commondir.trim()));
                            if let Some(parent) = main_git.parent() {
                                return parent.to_path_buf();
                            }
                        }
                    }
                }
            }
        } else {
            return root;
        }
    }
    root
}

/// Return `.emend/cache` under `project_root`.
pub fn cache_dir_for(project_root: &Path) -> PathBuf {
    project_root.join(".emend").join("cache")
}

/// Collect all supported source files under `project_root` (sorted paths).
pub fn collect_source_files_rs(project_root: &Path) -> Vec<String> {
    let mut files: Vec<String> = scanner::collect_files(
        project_root,
        DEFAULT_SOURCE_EXTENSIONS,
        scanner::SKIP_DIRS,
    )
    .into_iter()
    .map(|p| p.to_string_lossy().into_owned())
    .collect();
    files.sort();
    files
}

pub(crate) fn source_language(path: &Path) -> Option<&'static str> {
    let ext = path.extension()?.to_str()?;
    Some(&crate::scope::known_config_for_ext(ext)?.language.name)
}

/// Structural search and editing support every bundled grammar, including
/// templates and stylesheets that the project fact index does not scan.
pub(crate) fn collect_pattern_files(target: &Path) -> Result<Vec<String>, String> {
    if target.is_file() {
        if source_language(target).is_none() {
            return Err(format!("unsupported source extension: {}", target.display()));
        }
        return Ok(vec![target.to_string_lossy().into_owned()]);
    }
    if !target.is_dir() {
        return Err(format!("expected a file or directory: {}", target.display()));
    }
    let mut files: Vec<_> = scanner::collect_matching_files(target, scanner::SKIP_DIRS, |name| {
        source_language(Path::new(name)).is_some()
    })
    .into_iter()
    .map(|p| p.to_string_lossy().into_owned())
    .collect();
    files.sort();
    Ok(files)
}

/// Collect source files under `target` (which may be a single file or a directory).
pub fn collect_target_files_rs(target: &Path, extensions: &[&str]) -> Vec<String> {
    if target.is_file() {
        return vec![target.to_string_lossy().into_owned()];
    }
    let exts = if extensions.is_empty() {
        DEFAULT_SOURCE_EXTENSIONS
    } else {
        extensions
    };
    let mut files: Vec<String> = scanner::collect_files(target, exts, scanner::SKIP_DIRS)
        .into_iter()
        .map(|p| p.to_string_lossy().into_owned())
        .collect();
    files.sort();
    files
}

// ---------------------------------------------------------------------------
// SQLite parse.db initialization & compaction
// ---------------------------------------------------------------------------

/// Initialize the `parse.db` schema idempotently (matching `transform/cache.py`).
pub fn init_parse_db_schema(conn: &Connection) -> Result<(), String> {
    conn.execute("PRAGMA journal_mode = WAL")
        .map_err(|e| e.to_string())?;
    conn.execute("PRAGMA synchronous = NORMAL")
        .map_err(|e| e.to_string())?;

    conn.execute(
        "CREATE TABLE IF NOT EXISTS qn_index (\
            file_path TEXT NOT NULL, hash BLOB NOT NULL, names BLOB, \
            PRIMARY KEY (file_path, hash)\
        )",
    )
    .map_err(|e| e.to_string())?;

    conn.execute(
        "CREATE TABLE IF NOT EXISTS index_meta (\
            key TEXT PRIMARY KEY, value TEXT NOT NULL\
        )",
    )
    .map_err(|e| e.to_string())?;

    conn.execute(
        "CREATE TABLE IF NOT EXISTS file_manifest (\
            worktree_id TEXT NOT NULL DEFAULT '',\
            path TEXT NOT NULL,\
            content_hash BLOB NOT NULL,\
            scope_hash BLOB,\
            PRIMARY KEY (worktree_id, path)\
        )",
    )
    .map_err(|e| e.to_string())?;

    conn.execute(
        "CREATE TABLE IF NOT EXISTS symbol_file (\
            id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE\
        )",
    )
    .map_err(|e| e.to_string())?;

    conn.execute(
        "CREATE TABLE IF NOT EXISTS symbol (\
            file_id INTEGER NOT NULL,\
            name TEXT NOT NULL,\
            qualified_name TEXT,\
            module_qn TEXT,\
            kind TEXT,\
            line INTEGER,\
            end_line INTEGER,\
            depth INTEGER NOT NULL DEFAULT 1,\
            parent TEXT,\
            bases TEXT,\
            signature TEXT,\
            returns TEXT,\
            decorators TEXT\
        )",
    )
    .map_err(|e| e.to_string())?;

    conn.execute("CREATE INDEX IF NOT EXISTS idx_sym_name ON symbol(name)")
        .map_err(|e| e.to_string())?;
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sym_qn ON symbol(qualified_name)")
        .map_err(|e| e.to_string())?;
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sym_file ON symbol(file_id)")
        .map_err(|e| e.to_string())?;

    conn.execute(
        "CREATE VIEW IF NOT EXISTS symbol_index AS \
         SELECT symbol.rowid AS rowid, symbol_file.path AS file_path, \
                symbol.name AS name, symbol.qualified_name AS qualified_name, \
                symbol.module_qn AS module_qn, symbol.kind AS kind, \
                symbol.line AS line, symbol.end_line AS end_line, \
                symbol.depth AS depth, symbol.parent AS parent, \
                symbol.bases AS bases, symbol.signature AS signature, \
                symbol.returns AS returns, symbol.decorators AS decorators \
         FROM symbol JOIN symbol_file ON symbol_file.id = symbol.file_id",
    )
    .map_err(|e| e.to_string())?;

    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS symbol_index_insert \
         INSTEAD OF INSERT ON symbol_index BEGIN \
           INSERT OR IGNORE INTO symbol_file (path) VALUES (NEW.file_path); \
           INSERT INTO symbol (file_id, name, qualified_name, module_qn, kind, line, end_line, depth, parent, bases, signature, returns, decorators) \
           VALUES (\
             (SELECT id FROM symbol_file WHERE path = NEW.file_path), \
             NEW.name, NEW.qualified_name, NEW.module_qn, NEW.kind, NEW.line, NEW.end_line, \
             COALESCE(NEW.depth, 1), NEW.parent, NEW.bases, NEW.signature, NEW.returns, NEW.decorators\
           ); \
         END",
    )
    .map_err(|e| e.to_string())?;

    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS symbol_index_delete \
         INSTEAD OF DELETE ON symbol_index BEGIN \
           DELETE FROM symbol WHERE rowid = OLD.rowid; \
         END",
    )
    .map_err(|e| e.to_string())?;

    conn.execute(
        "CREATE TABLE IF NOT EXISTS dup_cache (\
            hash TEXT PRIMARY KEY,\
            version TEXT NOT NULL,\
            data BLOB NOT NULL\
        )",
    )
    .map_err(|e| e.to_string())?;

    Ok(())
}

/// Compact a SQLite cache database (`VACUUM` when >50% free pages and >256 free
/// pages, followed by `PRAGMA wal_checkpoint(TRUNCATE)`).
pub fn compact_sqlite_db_rs(db_path: &Path) -> Result<(), String> {
    if !db_path.is_file() {
        return Ok(());
    }
    let conn = Connection::open(db_path).map_err(|e| e.to_string())?;
    let _ = conn.execute("PRAGMA busy_timeout = 0");

    let mut free: i64 = 0;
    let mut pages: i64 = 0;
    if let Ok(mut st) = conn.prepare("PRAGMA freelist_count") {
        if let Ok(State::Row) = st.next() {
            free = st.read::<i64, _>(0).unwrap_or(0);
        }
    }
    if let Ok(mut st) = conn.prepare("PRAGMA page_count") {
        if let Ok(State::Row) = st.next() {
            pages = st.read::<i64, _>(0).unwrap_or(0);
        }
    }
    if free > 256 && free * 2 > pages {
        let _ = conn.execute("VACUUM");
    }
    if let Ok(mut st) = conn.prepare("PRAGMA wal_checkpoint(TRUNCATE)") {
        while let Ok(State::Row) = st.next() {}
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// Parallel project symbol + FTS5 indexing into parse.db
// ---------------------------------------------------------------------------

#[derive(Debug, Clone)]
pub struct FlatSymbolRow {
    pub file_path: String,
    pub name: String,
    pub qualified_name: String,
    pub kind: String,
    pub line: i64,
    pub end_line: i64,
    pub depth: i64,
    pub parent: Option<String>,
    pub bases: Option<String>,
    pub signature: Option<String>,
    pub returns: Option<String>,
}

fn flatten_rust_symbols(
    file_path: &str,
    syms: &[RustSymbol],
    parent_qn: Option<&str>,
    depth: i64,
    out: &mut Vec<FlatSymbolRow>,
) {
    for sym in syms {
        if sym.kind == "reference" {
            continue;
        }
        let qn = match parent_qn {
            Some(p) => format!("{p}.{}", sym.name),
            None => sym.name.clone(),
        };
        let bases = if sym.bases.is_empty() {
            None
        } else {
            serde_json::to_string(&sym.bases).ok()
        };
        let signature = sym.signature.clone();
        out.push(FlatSymbolRow {
            file_path: file_path.to_string(),
            name: sym.name.clone(),
            qualified_name: qn.clone(),
            kind: sym.kind.clone(),
            line: sym.line as i64,
            end_line: sym.end_line as i64,
            depth,
            parent: parent_qn.map(str::to_string),
            bases,
            signature,
            returns: sym.returns.clone(),
        });
        flatten_rust_symbols(file_path, &sym.children, Some(&qn), depth + 1, out);
    }
}

/// Statistics returned from indexing a project.
#[derive(Debug, Clone, Default)]
pub struct ProjectIndexStats {
    pub files_indexed: usize,
    pub symbols_indexed: usize,
    pub fts_rows: usize,
}

/// Index all source files under `project_root` into `parse.db` (symbols + FTS5)
/// in parallel using `rayon`.
pub fn index_symbols_to_parse_db(
    project_root: &Path,
    extensions: &[&str],
) -> Result<ProjectIndexStats, String> {
    let cache_dir = cache_dir_for(project_root);
    std::fs::create_dir_all(&cache_dir).map_err(|e| e.to_string())?;
    let db_path = cache_dir.join("parse.db");

    let exts = if extensions.is_empty() {
        DEFAULT_SOURCE_EXTENSIONS
    } else {
        extensions
    };
    let files = scanner::collect_files(project_root, exts, scanner::SKIP_DIRS);
    let file_strs: Vec<String> = files
        .into_iter()
        .map(|p| p.to_string_lossy().into_owned())
        .collect();

    // Parse & collect symbols in parallel
    let per_file: Vec<(String, Vec<FlatSymbolRow>)> = file_strs
        .par_iter()
        .filter_map(|fp| {
            let bytes = std::fs::read(fp).ok()?;
            let content = String::from_utf8_lossy(&bytes);
            let ext = Path::new(fp)
                .extension()
                .and_then(|e| e.to_str())
                .unwrap_or("py");
            let cfg = config_for_ext(ext);
            let tree = crate::pattern::parse_for_config(&content, ext, cfg).ok()??;
            let syms = collect_symbols_from_tree(&content, &tree, usize::MAX, &None, cfg);
            let mut rows = Vec::new();
            flatten_rust_symbols(fp, &syms, None, 1, &mut rows);
            Some((fp.clone(), rows))
        })
        .collect();

    let conn = Connection::open(&db_path).map_err(|e| e.to_string())?;
    let _ = conn.execute("PRAGMA busy_timeout = 30000");
    init_parse_db_schema(&conn)?;

    let mut total_symbols = 0usize;
    conn.execute("BEGIN IMMEDIATE").map_err(|e| e.to_string())?;
    let res: Result<(), String> = (|| {
        conn.execute("DELETE FROM symbol").map_err(|e| e.to_string())?;
        conn.execute("DELETE FROM symbol_file").map_err(|e| e.to_string())?;

        let mut ins_file = conn
            .prepare("INSERT INTO symbol_file (path) VALUES (?)")
            .map_err(|e| e.to_string())?;
        let mut get_file_id = conn
            .prepare("SELECT id FROM symbol_file WHERE path = ?")
            .map_err(|e| e.to_string())?;
        let mut ins_sym = conn
            .prepare(
                "INSERT INTO symbol \
                 (file_id, name, qualified_name, kind, line, end_line, depth, parent, bases, signature, returns) \
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            )
            .map_err(|e| e.to_string())?;

        for (fp, rows) in &per_file {
            ins_file.reset().map_err(|e| e.to_string())?;
            ins_file.bind((1, fp.as_str())).map_err(|e| e.to_string())?;
            while let Ok(State::Row) = ins_file.next() {}

            get_file_id.reset().map_err(|e| e.to_string())?;
            get_file_id.bind((1, fp.as_str())).map_err(|e| e.to_string())?;
            let fid = if let Ok(State::Row) = get_file_id.next() {
                get_file_id.read::<i64, _>(0).unwrap_or(0)
            } else {
                continue;
            };

            for r in rows {
                ins_sym.reset().map_err(|e| e.to_string())?;
                ins_sym.bind((1, fid)).map_err(|e| e.to_string())?;
                ins_sym.bind((2, r.name.as_str())).map_err(|e| e.to_string())?;
                ins_sym.bind((3, r.qualified_name.as_str())).map_err(|e| e.to_string())?;
                ins_sym.bind((4, r.kind.as_str())).map_err(|e| e.to_string())?;
                ins_sym.bind((5, r.line)).map_err(|e| e.to_string())?;
                ins_sym.bind((6, r.end_line)).map_err(|e| e.to_string())?;
                ins_sym.bind((7, r.depth)).map_err(|e| e.to_string())?;
                ins_sym
                    .bind((8, r.parent.as_deref().map(|s| Value::String(s.to_string())).unwrap_or(Value::Null)))
                    .map_err(|e| e.to_string())?;
                ins_sym
                    .bind((9, r.bases.as_deref().map(|s| Value::String(s.to_string())).unwrap_or(Value::Null)))
                    .map_err(|e| e.to_string())?;
                ins_sym
                    .bind((10, r.signature.as_deref().map(|s| Value::String(s.to_string())).unwrap_or(Value::Null)))
                    .map_err(|e| e.to_string())?;
                ins_sym
                    .bind((11, r.returns.as_deref().map(|s| Value::String(s.to_string())).unwrap_or(Value::Null)))
                    .map_err(|e| e.to_string())?;
                while let Ok(State::Row) = ins_sym.next() {}
                total_symbols += 1;
            }
        }

        let mut meta = conn
            .prepare("INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)")
            .map_err(|e| e.to_string())?;
        meta.bind((1, "schema_version")).map_err(|e| e.to_string())?;
        meta.bind((2, PARSE_DB_SCHEMA_VERSION)).map_err(|e| e.to_string())?;
        while let Ok(State::Row) = meta.next() {}
        Ok(())
    })();

    if let Err(e) = res {
        let _ = conn.execute("ROLLBACK");
        return Err(e);
    }
    conn.execute("COMMIT").map_err(|e| e.to_string())?;

    let fts_rows = rebuild_fts_conn(&conn).unwrap_or(0);
    drop(conn);
    let _ = compact_sqlite_db_rs(&db_path);

    Ok(ProjectIndexStats {
        files_indexed: per_file.len(),
        symbols_indexed: total_symbols,
        fts_rows,
    })
}

/// Parallel file-content reader returning `(path, content)` for all readable files.
pub fn read_files_parallel(paths: &[String]) -> FxHashMap<String, String> {
    let entries: Vec<(String, String)> = paths
        .par_iter()
        .filter_map(|p| {
            let bytes = std::fs::read(p).ok()?;
            Some((p.clone(), String::from_utf8_lossy(&bytes).into_owned()))
        })
        .collect();
    entries.into_iter().collect()
}

// ---------------------------------------------------------------------------
// PyO3 entry points
// ---------------------------------------------------------------------------

#[cfg(feature = "python")]
#[pyfunction]
pub fn compact_sqlite_db(py: Python<'_>, db_path: &str) -> PyResult<()> {
    py.detach(|| compact_sqlite_db_rs(Path::new(db_path)))
        .map_err(pyo3::exceptions::PyRuntimeError::new_err)
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn find_project_root_native(path: &str) -> String {
    find_project_root_rs(Path::new(path))
        .to_string_lossy()
        .into_owned()
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn resolve_shared_data_root_native(project_root: &str) -> String {
    resolve_shared_data_root_rs(Path::new(project_root))
        .to_string_lossy()
        .into_owned()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_db_index_and_fts_search_roundtrip() {
        let tmp = std::env::temp_dir().join(format!(
            "emend_store_test_{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&tmp);
        std::fs::create_dir_all(&tmp).unwrap();
        std::fs::write(
            tmp.join("sample.py"),
            "class Greeter:\n    def say_hello(self, name: str) -> str:\n        return f'hi {name}'\n",
        )
        .unwrap();

        let stats = index_symbols_to_parse_db(&tmp, &["py"]).unwrap();
        assert_eq!(stats.files_indexed, 1);
        assert!(stats.symbols_indexed >= 2);

        let db_path = cache_dir_for(&tmp).join("parse.db");
        let hits = crate::editor_search::search_symbols_db_rs(
            db_path.to_str().unwrap(),
            "say_hello",
            10,
            None,
            None,
        )
        .unwrap();
        assert!(!hits.is_empty());
        assert_eq!(hits[0].name, "say_hello");
        assert_eq!(hits[0].qualified_name, "Greeter.say_hello");

        let _ = std::fs::remove_dir_all(&tmp);
    }
}
