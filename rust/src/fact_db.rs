//! Native SQLite fact storage and custom Rust graph/query engine.
#![cfg_attr(not(feature = "python"), allow(dead_code))]
//!
//! Replaces CozoDB with normalized `WITHOUT ROWID` SQLite tables, real
//! secondary B-tree indexes, an in-memory string-interning dictionary,
//! parallel Rust extraction+linking directly into SQLite, native Rust graph
//! algorithms (`dead_code_unified`, transitive closures, impact, cascade,
//! unreachable blocks), and our custom semi-naive Datalog evaluator.

use std::collections::{BTreeSet, VecDeque};
use std::path::Path;
#[cfg(feature = "python")]
use std::sync::Mutex;

#[cfg(feature = "python")]
use pyo3::exceptions::PyRuntimeError;
#[cfg(feature = "python")]
use pyo3::prelude::*;
#[cfg(feature = "python")]
use pyo3::types::{PyBytes, PyDict, PyList};
use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};
use sqlite::{Connection, ConnectionThreadSafe, OpenFlags, State, Value};

use crate::datalog::{self, DValue};
use crate::fact_linker::{link_batch_in_place, ModuleCatalog};
use crate::fact_rows::{self, Cell, FactBatch};

pub(crate) const ID_BASE: i64 = 1 << 40;
const ABSENT: i64 = -1;
/// Ids are dense from `ID_BASE`; none is ever stored at or above this, which
/// leaves the counter room it cannot use up.
const ID_LIMIT: i64 = ID_BASE << 1;

// ---------------------------------------------------------------------------
// Schema definitions
// ---------------------------------------------------------------------------

const SCHEMA_TABLES: &str = r#"
CREATE TABLE IF NOT EXISTS intern (
    id INTEGER PRIMARY KEY,
    text TEXT UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS symbol (
    qualified_name INTEGER NOT NULL,
    file_path INTEGER NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    parent INTEGER NOT NULL,
    PRIMARY KEY (qualified_name, file_path)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS search_symbol (
    file_path INTEGER NOT NULL,
    module_qualified_name INTEGER NOT NULL,
    name TEXT NOT NULL,
    qualified_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    depth INTEGER NOT NULL,
    parent INTEGER NOT NULL,
    signature TEXT NOT NULL,
    returns TEXT NOT NULL,
    decorators TEXT NOT NULL,
    PRIMARY KEY (file_path, module_qualified_name)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS call (
    caller_qn INTEGER NOT NULL,
    callee_qn INTEGER NOT NULL,
    file_path INTEGER NOT NULL,
    line INTEGER NOT NULL,
    col INTEGER NOT NULL,
    func_qn INTEGER NOT NULL,
    block_id INTEGER NOT NULL,
    PRIMARY KEY (caller_qn, callee_qn, file_path, line, col)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS reference (
    symbol_qn INTEGER NOT NULL,
    file_path INTEGER NOT NULL,
    line INTEGER NOT NULL,
    col INTEGER NOT NULL,
    ref_kind TEXT NOT NULL,
    func_qn INTEGER NOT NULL,
    block_id INTEGER NOT NULL,
    is_def_site INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (symbol_qn, file_path, line, col)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS trace_flow (
    source_var TEXT NOT NULL,
    sink_var TEXT NOT NULL,
    label TEXT NOT NULL,
    file_path INTEGER NOT NULL,
    func_qn INTEGER NOT NULL,
    source_line INTEGER NOT NULL,
    sink_line INTEGER NOT NULL,
    PRIMARY KEY (source_var, sink_var, label, file_path, func_qn, source_line, sink_line)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS type_binding (
    symbol_qn INTEGER NOT NULL,
    file_path INTEGER NOT NULL,
    line INTEGER NOT NULL,
    binding_kind TEXT NOT NULL,
    type_str TEXT NOT NULL,
    PRIMARY KEY (symbol_qn, file_path, line, binding_kind)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS import (
    importing_file INTEGER NOT NULL,
    imported_module TEXT NOT NULL,
    imported_name TEXT NOT NULL,
    line INTEGER NOT NULL,
    alias TEXT NOT NULL,
    PRIMARY KEY (importing_file, imported_module, imported_name, line)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS cfg_edge (
    file_path INTEGER NOT NULL,
    func_qn INTEGER NOT NULL,
    from_block INTEGER NOT NULL,
    to_block INTEGER NOT NULL,
    edge_kind TEXT NOT NULL,
    from_line INTEGER NOT NULL,
    to_line INTEGER NOT NULL,
    PRIMARY KEY (file_path, func_qn, from_block, to_block, edge_kind, from_line, to_line)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS flow_blob (
    file_path INTEGER PRIMARY KEY,
    payload BLOB NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS def_use (
    file_path INTEGER NOT NULL,
    func_qn INTEGER NOT NULL,
    var_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    def_block INTEGER NOT NULL,
    use_block INTEGER NOT NULL,
    def_line INTEGER NOT NULL,
    use_line INTEGER NOT NULL,
    def_col INTEGER NOT NULL,
    use_col INTEGER NOT NULL,
    PRIMARY KEY (file_path, func_qn, var_name, kind, def_block, use_block, def_line, use_line)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS method_call (
    file_path INTEGER NOT NULL,
    func_qn INTEGER NOT NULL,
    receiver TEXT NOT NULL,
    method TEXT NOT NULL,
    block_id INTEGER NOT NULL,
    line INTEGER NOT NULL,
    PRIMARY KEY (file_path, func_qn, receiver, method, block_id, line)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS cfg_block (
    file_path INTEGER NOT NULL,
    func_qn INTEGER NOT NULL,
    block_id INTEGER NOT NULL,
    is_entry INTEGER NOT NULL,
    is_exit INTEGER NOT NULL,
    PRIMARY KEY (file_path, func_qn, block_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS decorator_on (
    symbol_qn INTEGER NOT NULL,
    decorator TEXT NOT NULL,
    file_path INTEGER NOT NULL,
    PRIMARY KEY (symbol_qn, decorator, file_path)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS source_loc (
    file_path INTEGER NOT NULL,
    loc_kind TEXT NOT NULL,
    loc_id TEXT NOT NULL,
    line INTEGER NOT NULL,
    col INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    rel_line INTEGER NOT NULL,
    PRIMARY KEY (file_path, loc_kind, loc_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS func_summary (
    func_qn INTEGER NOT NULL,
    param_name TEXT NOT NULL,
    file_path INTEGER NOT NULL,
    flows_to_return INTEGER NOT NULL,
    flows_to_sink INTEGER NOT NULL,
    sink_label TEXT NOT NULL,
    PRIMARY KEY (func_qn, param_name, file_path)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS entry_point_decorator (
    decorator TEXT PRIMARY KEY
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS entry_point_name (
    name TEXT PRIMARY KEY
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS entry_point_prefix (
    prefix TEXT PRIMARY KEY
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS exported_symbol (
    file_path INTEGER NOT NULL,
    qualified_name INTEGER NOT NULL,
    PRIMARY KEY (file_path, qualified_name)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS file_revision (
    file_path TEXT PRIMARY KEY,
    content_hash TEXT NOT NULL,
    language TEXT NOT NULL,
    module_name TEXT NOT NULL,
    origin TEXT NOT NULL,
    version INTEGER NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS file_namespace (
    file_path INTEGER PRIMARY KEY,
    namespace TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS noncall_private_member_ref (
    file_path INTEGER NOT NULL,
    func_qn INTEGER NOT NULL,
    block_id INTEGER NOT NULL,
    member_name TEXT NOT NULL,
    PRIMARY KEY (file_path, func_qn, block_id, member_name)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS reachable_block (
    file_path INTEGER NOT NULL,
    func_qn INTEGER NOT NULL,
    block_id INTEGER NOT NULL,
    PRIMARY KEY (file_path, func_qn, block_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS facts_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;
"#;

const SCHEMA_INDEXES: &str = r#"
CREATE INDEX IF NOT EXISTS idx_symbol_file ON symbol(file_path);
CREATE INDEX IF NOT EXISTS idx_symbol_name ON symbol(name);
CREATE INDEX IF NOT EXISTS idx_search_symbol_name ON search_symbol(name);
CREATE INDEX IF NOT EXISTS idx_search_symbol_qn ON search_symbol(qualified_name);
CREATE INDEX IF NOT EXISTS idx_search_symbol_mqn ON search_symbol(module_qualified_name);
CREATE INDEX IF NOT EXISTS idx_call_callee ON call(callee_qn);
CREATE INDEX IF NOT EXISTS idx_call_file ON call(file_path);
CREATE INDEX IF NOT EXISTS idx_reference_file ON reference(file_path);
CREATE INDEX IF NOT EXISTS idx_import_mod ON import(imported_module);
CREATE INDEX IF NOT EXISTS idx_decorator_file ON decorator_on(file_path);
CREATE INDEX IF NOT EXISTS idx_source_loc_id ON source_loc(loc_id);
CREATE INDEX IF NOT EXISTS idx_type_binding_file ON type_binding(file_path);
CREATE INDEX IF NOT EXISTS idx_trace_flow_file ON trace_flow(file_path);
CREATE INDEX IF NOT EXISTS idx_func_summary_file ON func_summary(file_path);
"#;

const DROP_INDEXES: &str = r#"
DROP INDEX IF EXISTS idx_symbol_file;
DROP INDEX IF EXISTS idx_symbol_name;
DROP INDEX IF EXISTS idx_search_symbol_name;
DROP INDEX IF EXISTS idx_search_symbol_qn;
DROP INDEX IF EXISTS idx_search_symbol_mqn;
DROP INDEX IF EXISTS idx_call_callee;
DROP INDEX IF EXISTS idx_call_file;
DROP INDEX IF EXISTS idx_reference_file;
DROP INDEX IF EXISTS idx_import_mod;
DROP INDEX IF EXISTS idx_decorator_file;
DROP INDEX IF EXISTS idx_source_loc_id;
DROP INDEX IF EXISTS idx_type_binding_file;
DROP INDEX IF EXISTS idx_trace_flow_file;
DROP INDEX IF EXISTS idx_func_summary_file;
"#;

/// Tables owned by a source file (deleted on incremental file replacement).
const FILE_OWNED_TABLES: &[(&str, &str)] = &[
    ("decorator_on", "file_path"),
    ("func_summary", "file_path"),
    ("symbol", "file_path"),
    ("file_namespace", "file_path"),
    ("search_symbol", "file_path"),
    ("call", "file_path"),
    ("reference", "file_path"),
    ("trace_flow", "file_path"),
    ("type_binding", "file_path"),
    ("cfg_edge", "file_path"),
    ("flow_blob", "file_path"),
    ("def_use", "file_path"),
    ("method_call", "file_path"),
    ("cfg_block", "file_path"),
    ("source_loc", "file_path"),
    ("noncall_private_member_ref", "file_path"),
    ("reachable_block", "file_path"),
    ("exported_symbol", "file_path"),
    ("import", "importing_file"),
];

// ---------------------------------------------------------------------------
// Dictionary (text <-> dense integer ID starting at ID_BASE)
// ---------------------------------------------------------------------------

#[derive(Default)]
struct Dictionary {
    text_to_id: FxHashMap<String, i64>,
    id_to_text: FxHashMap<i64, String>,
    next_id: i64,
    loaded: bool,
}

impl Dictionary {
    fn ensure_loaded(&mut self, conn: &Connection) -> Result<(), String> {
        if self.loaded {
            return Ok(());
        }
        let mut stmt = conn
            .prepare("SELECT id, text FROM intern")
            .map_err(|e| e.to_string())?;
        let mut max_id = ID_BASE - 1;
        let mut text_to_id = FxHashMap::default();
        let mut id_to_text = FxHashMap::default();
        while let State::Row = stmt.next().map_err(|e| e.to_string())? {
            let id: i64 = stmt.read(0).map_err(|e| e.to_string())?;
            let text: String = stmt.read(1).map_err(|e| e.to_string())?;
            // The table is a row of an untrusted cache.  An id outside the
            // range would wrap the counter or be read back as a number.
            if !(ID_BASE..ID_LIMIT).contains(&id) {
                return Err(format!("intern table holds id {id}, outside the id range"));
            }
            if id > max_id {
                max_id = id;
            }
            text_to_id.insert(text.clone(), id);
            id_to_text.insert(id, text);
        }
        if max_id >= ID_LIMIT - 1 {
            return Err(format!("intern table id {max_id} leaves no room in the id range"));
        }
        self.text_to_id = text_to_id;
        self.id_to_text = id_to_text;
        self.next_id = max_id + 1;
        self.loaded = true;
        Ok(())
    }

    fn lookup_id(&self, text: &str) -> i64 {
        if text.is_empty() {
            return ID_BASE;
        }
        self.text_to_id.get(text).copied().unwrap_or(ABSENT)
    }

    fn text_of(&self, id: i64) -> &str {
        if id == ID_BASE {
            return "";
        }
        self.id_to_text.get(&id).map(String::as_str).unwrap_or("")
    }

    fn intern(&mut self, text: &str, pending: &mut Vec<(i64, String)>) -> i64 {
        if let Some(&id) = self.text_to_id.get(text) {
            return id;
        }
        if self.next_id == ID_BASE && !self.text_to_id.contains_key("") {
            self.text_to_id.insert(String::new(), ID_BASE);
            self.id_to_text.insert(ID_BASE, String::new());
            pending.push((ID_BASE, String::new()));
            self.next_id = ID_BASE + 1;
            if text.is_empty() {
                return ID_BASE;
            }
        }
        let id = self.next_id;
        self.next_id += 1;
        let owned = text.to_owned();
        self.text_to_id.insert(owned.clone(), id);
        self.id_to_text.insert(id, owned.clone());
        pending.push((id, owned));
        id
    }

    fn rollback_intern(&mut self, pending: &[(i64, String)]) {
        for (id, text) in pending.iter().rev() {
            self.text_to_id.remove(text);
            self.id_to_text.remove(id);
        }
        if let Some(&(first_id, _)) = pending.first() {
            self.next_id = first_id;
        }
    }
}

// ---------------------------------------------------------------------------
// Core FactDbInner
// ---------------------------------------------------------------------------

pub(crate) struct FactDbInner {
    conn: Option<ConnectionThreadSafe>,
    dict: Dictionary,
    read_only: bool,
}

impl FactDbInner {
    fn open(
        path: Option<&str>,
        read_only: bool,
        initialize_schema: bool,
        initialize_indexes: bool,
        busy_timeout_ms: i64,
    ) -> Result<Self, String> {
        let conn = match path {
            None | Some("") => {
                Connection::open_thread_safe(":memory:").map_err(|e| e.to_string())?
            }
            Some(p) => {
                if read_only {
                    let flags = OpenFlags::new().with_read_only();
                    Connection::open_thread_safe_with_flags(p, flags).map_err(|e| e.to_string())?
                } else {
                    Connection::open_thread_safe(p).map_err(|e| e.to_string())?
                }
            }
        };
        let _ = conn.execute(format!(
            "PRAGMA busy_timeout = {busy_timeout_ms}; PRAGMA temp_store = MEMORY; PRAGMA cache_size = -32768;"
        ));
        if !read_only && initialize_schema {
            conn.execute(SCHEMA_TABLES).map_err(|e| e.to_string())?;
            if initialize_indexes {
                conn.execute(SCHEMA_INDEXES).map_err(|e| e.to_string())?;
            }
        }
        Ok(Self {
            conn: Some(conn),
            dict: Dictionary::default(),
            read_only,
        })
    }

    fn conn(&self) -> Result<&ConnectionThreadSafe, String> {
        self.conn
            .as_ref()
            .ok_or_else(|| "FactDb connection is closed".to_owned())
    }

    fn ensure_writable(&self) -> Result<(), String> {
        if self.read_only {
            return Err("FactDb is opened read-only".to_owned());
        }
        Ok(())
    }

    fn ensure_dict(&mut self) -> Result<(), String> {
        let conn = self.conn.as_ref().ok_or("FactDb connection is closed")?;
        self.dict.ensure_loaded(conn)
    }

    /// End a write transaction: commit when `outcome` is `Ok`, else undo it.
    ///
    /// A `COMMIT` that fails (another connection still holds a read lock)
    /// leaves the transaction open, so it is rolled back like a failed body.
    /// Either failure also forgets the ids interned for the transaction
    /// (`pending`): they were never stored, and the next write must be able
    /// to begin a transaction of its own.
    fn finish_tx<T>(
        &mut self,
        outcome: Result<T, String>,
        pending: &[(i64, String)],
    ) -> Result<T, String> {
        let outcome = outcome.and_then(|value| {
            self.conn()?.execute("COMMIT").map_err(|e| e.to_string())?;
            Ok(value)
        });
        if outcome.is_err() {
            self.dict.rollback_intern(pending);
            if let Ok(conn) = self.conn() {
                let _ = conn.execute("ROLLBACK");
            }
        }
        outcome
    }

    fn flush_intern(&self, pending: &[(i64, String)]) -> Result<(), String> {
        if pending.is_empty() {
            return Ok(());
        }
        let conn = self.conn()?;
        let mut stmt = conn
            .prepare("INSERT OR IGNORE INTO intern (id, text) VALUES (?, ?)")
            .map_err(|e| e.to_string())?;
        for (id, text) in pending {
            stmt.reset().map_err(|e| e.to_string())?;
            stmt.bind((1, *id)).map_err(|e| e.to_string())?;
            stmt.bind((2, text.as_str())).map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
        }
        Ok(())
    }

    pub(crate) fn decode_dvalue(&mut self, value: &mut DValue) -> Result<(), String> {
        self.ensure_dict()?;
        match value {
            DValue::Int(i) if datalog::is_interned_id(*i) => {
                if let Some(text) = self.dict.id_to_text.get(i) {
                    *value = DValue::Str(text.clone());
                } else if *i == ID_BASE {
                    *value = DValue::Str(String::new());
                }
            }
            DValue::List(items) => {
                for item in items {
                    self.decode_dvalue(item)?;
                }
            }
            _ => {}
        }
        Ok(())
    }

    /// Column metadata for Datalog queries (includes virtual compatibility views).
    pub(crate) fn relation_columns(&self, name: &str) -> Option<&'static [&'static str]> {
        Some(match name {
            "intern" => &["text", "id"],
            "interned" => &["id", "text"],
            "symbol" => &["qualified_name", "file_path", "name", "kind", "line", "end_line", "parent"],
            "search_symbol" => &[
                "file_path", "module_qualified_name", "name", "qualified_name", "kind",
                "line", "end_line", "depth", "parent", "signature", "returns", "decorators",
            ],
            "call" => &["caller_qn", "callee_qn", "file_path", "line", "col", "func_qn", "block_id"],
            "call_by_callee" => &["callee_qn", "caller_qn", "file_path", "line", "col", "func_qn", "block_id"],
            "call_by_file" => &["file_path", "caller_qn", "callee_qn", "line", "col", "func_qn", "block_id"],
            "reference" => &["symbol_qn", "file_path", "line", "col", "ref_kind", "func_qn", "block_id"],
            "ref_by_block" => &["file_path", "func_qn", "block_id", "symbol_qn"],
            "module_level_ref" => &["symbol_qn", "file_path", "line"],
            "trace_flow" => &["source_var", "sink_var", "label", "file_path", "func_qn", "source_line", "sink_line"],
            "type_binding" => &["symbol_qn", "file_path", "line", "binding_kind", "type_str"],
            "import" => &["importing_file", "imported_module", "imported_name", "line", "alias"],
            "cfg_edge" => &["file_path", "func_qn", "from_block", "to_block", "edge_kind", "from_line", "to_line"],
            "flow_blob" => &["file_path", "payload"],
            "def_use" => &["file_path", "func_qn", "var_name", "kind", "def_block", "use_block", "def_line", "use_line", "def_col", "use_col"],
            "method_call" => &["file_path", "func_qn", "receiver", "method", "block_id", "line"],
            "cfg_block" => &["file_path", "func_qn", "block_id", "is_entry", "is_exit"],
            "decorator_on" => &["symbol_qn", "decorator", "file_path"],
            "source_loc" => &["file_path", "loc_kind", "loc_id", "line", "col", "end_line", "rel_line"],
            "func_summary" => &["func_qn", "param_name", "file_path", "flows_to_return", "flows_to_sink", "sink_label"],
            "entry_point_decorator" => &["decorator"],
            "entry_point_name" => &["name"],
            "entry_point_prefix" => &["prefix"],
            "exported_symbol" => &["file_path", "qualified_name"],
            "file_revision" => &["file_path", "content_hash", "language", "module_name", "origin", "version"],
            "file_namespace" => &["file_path", "namespace"],
            "noncall_private_member_ref" => &["file_path", "func_qn", "block_id", "member_name"],
            "reachable_block" => &["file_path", "func_qn", "block_id"],
            "facts_meta" => &["key", "value"],
            _ => return None,
        })
    }

    pub(crate) fn relation_names(&self) -> Vec<String> {
        vec![
            "call", "cfg_block", "cfg_edge", "decorator_on", "def_use",
            "entry_point_decorator", "entry_point_name", "entry_point_prefix",
            "exported_symbol", "facts_meta", "file_namespace", "file_revision",
            "flow_blob", "func_summary", "import", "intern", "interned",
            "method_call", "noncall_private_member_ref", "reachable_block",
            "reference", "search_symbol", "source_loc", "symbol",
            "trace_flow", "type_binding",
        ]
        .into_iter()
        .map(str::to_owned)
        .collect()
    }

    /// Scan a stored (or virtual compatibility) relation with pushed-down column equality filters.
    pub(crate) fn scan_relation(
        &mut self,
        rel: &str,
        filters: &[(usize, DValue)],
    ) -> Result<Vec<Vec<DValue>>, String> {
        let cols = self
            .relation_columns(rel)
            .ok_or_else(|| format!("unknown relation {rel}"))?;

        let (base_sql, base_where, bool_cols): (&str, Option<&str>, &[usize]) = match rel {
            "intern" => ("SELECT text, id FROM intern", None, &[]),
            "interned" => ("SELECT id, text FROM intern", None, &[]),
            "call_by_callee" => (
                "SELECT callee_qn, caller_qn, file_path, line, col, func_qn, block_id FROM call",
                None,
                &[],
            ),
            "call_by_file" => (
                "SELECT file_path, caller_qn, callee_qn, line, col, func_qn, block_id FROM call",
                None,
                &[],
            ),
            "reference" => (
                "SELECT symbol_qn, file_path, line, col, ref_kind, func_qn, block_id FROM reference",
                None,
                &[],
            ),
            "ref_by_block" => (
                "SELECT DISTINCT file_path, func_qn, block_id, symbol_qn FROM reference",
                Some("func_qn != 1099511627776 AND block_id >= 0 AND is_def_site = 0"),
                &[],
            ),
            "module_level_ref" => (
                "SELECT DISTINCT symbol_qn, file_path, line FROM reference",
                Some("(func_qn = 1099511627776 OR block_id < 0 OR is_def_site = 1)"),
                &[],
            ),
            "cfg_block" => (
                "SELECT file_path, func_qn, block_id, is_entry, is_exit FROM cfg_block",
                None,
                &[3, 4],
            ),
            "func_summary" => (
                "SELECT func_qn, param_name, file_path, flows_to_return, flows_to_sink, sink_label FROM func_summary",
                None,
                &[3, 4],
            ),
            _ => {
                // Direct table scan
                ("", None, &[])
            }
        };

        let mut sql = if base_sql.is_empty() {
            format!("SELECT {} FROM {rel}", cols.join(", "))
        } else {
            base_sql.to_owned()
        };

        let mut where_parts: Vec<String> = Vec::new();
        if let Some(bw) = base_where {
            where_parts.push(bw.to_owned());
        }
        let mut bind_vals: Vec<Value> = Vec::new();
        for (col_idx, val) in filters {
            let col_name = cols[*col_idx];
            where_parts.push(format!("{col_name} = ?"));
            bind_vals.push(dvalue_to_sqlite(val));
        }
        if !where_parts.is_empty() {
            sql.push_str(" WHERE ");
            sql.push_str(&where_parts.join(" AND "));
        }

        let conn = self.conn()?;
        let mut stmt = conn.prepare(&sql).map_err(|e| e.to_string())?;
        for (idx, v) in bind_vals.into_iter().enumerate() {
            stmt.bind((idx + 1, v)).map_err(|e| e.to_string())?;
        }

        let ncols = cols.len();
        let mut out = Vec::new();
        while let State::Row = stmt.next().map_err(|e| e.to_string())? {
            let mut row = Vec::with_capacity(ncols);
            for i in 0..ncols {
                let raw: Value = stmt.read(i).map_err(|e| e.to_string())?;
                let dv = if bool_cols.contains(&i) {
                    match raw {
                        Value::Integer(n) => DValue::Bool(n != 0),
                        _ => sqlite_to_dvalue(raw),
                    }
                } else {
                    sqlite_to_dvalue(raw)
                };
                row.push(dv);
            }
            out.push(row);
        }
        Ok(out)
    }

    // -----------------------------------------------------------------------
    // File removal & batch insertion
    // -----------------------------------------------------------------------

    fn remove_files_in_tx(&mut self, stored_paths: &[String]) -> Result<(), String> {
        if stored_paths.is_empty() {
            return Ok(());
        }
        self.ensure_dict()?;
        let file_ids: Vec<i64> = stored_paths
            .iter()
            .map(|p| self.dict.lookup_id(p))
            .filter(|&id| id >= 0)
            .collect();
        if file_ids.is_empty() {
            return Ok(());
        }
        let conn = self.conn()?;
        // Chunk IN (...) clauses to stay well below SQLite's variable limit (999)
        for chunk in file_ids.chunks(500) {
            let placeholders = vec!["?"; chunk.len()].join(",");
            for &(table, col) in FILE_OWNED_TABLES {
                let sql = format!("DELETE FROM {table} WHERE {col} IN ({placeholders})");
                let mut stmt = conn.prepare(&sql).map_err(|e| e.to_string())?;
                for (i, &fid) in chunk.iter().enumerate() {
                    stmt.bind((i + 1, fid)).map_err(|e| e.to_string())?;
                }
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        Ok(())
    }
}

struct BatchInserter<'a> {
    symbol: sqlite::Statement<'a>,
    search_symbol: sqlite::Statement<'a>,
    decorator_on: sqlite::Statement<'a>,
    reference: sqlite::Statement<'a>,
    call: sqlite::Statement<'a>,
    cfg_block: sqlite::Statement<'a>,
    cfg_edge: sqlite::Statement<'a>,
    reachable_block: sqlite::Statement<'a>,
    flow_blob: sqlite::Statement<'a>,
    def_use: sqlite::Statement<'a>,
    method_call: sqlite::Statement<'a>,
    source_loc: sqlite::Statement<'a>,
    import: sqlite::Statement<'a>,
    noncall_private_member_ref: sqlite::Statement<'a>,
    exported_symbol: sqlite::Statement<'a>,
    file_namespace: sqlite::Statement<'a>,
}

impl<'a> BatchInserter<'a> {
    fn prepare(conn: &'a ConnectionThreadSafe) -> Result<Self, String> {
        Ok(Self {
            symbol: conn.prepare("INSERT OR REPLACE INTO symbol (qualified_name, file_path, name, kind, line, end_line, parent) VALUES (?,?,?,?,?,?,?)").map_err(|e| e.to_string())?,
            search_symbol: conn.prepare("INSERT OR REPLACE INTO search_symbol (file_path, module_qualified_name, name, qualified_name, kind, line, end_line, depth, parent, signature, returns, decorators) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)").map_err(|e| e.to_string())?,
            decorator_on: conn.prepare("INSERT OR REPLACE INTO decorator_on (symbol_qn, decorator, file_path) VALUES (?,?,?)").map_err(|e| e.to_string())?,
            reference: conn.prepare("INSERT OR REPLACE INTO reference (symbol_qn, file_path, line, col, ref_kind, func_qn, block_id, is_def_site) VALUES (?,?,?,?,?,?,?,?)").map_err(|e| e.to_string())?,
            call: conn.prepare("INSERT OR REPLACE INTO call (caller_qn, callee_qn, file_path, line, col, func_qn, block_id) VALUES (?,?,?,?,?,?,?)").map_err(|e| e.to_string())?,
            cfg_block: conn.prepare("INSERT OR REPLACE INTO cfg_block (file_path, func_qn, block_id, is_entry, is_exit) VALUES (?,?,?,?,?)").map_err(|e| e.to_string())?,
            cfg_edge: conn.prepare("INSERT OR REPLACE INTO cfg_edge (file_path, func_qn, from_block, to_block, edge_kind, from_line, to_line) VALUES (?,?,?,?,?,?,?)").map_err(|e| e.to_string())?,
            reachable_block: conn.prepare("INSERT OR REPLACE INTO reachable_block (file_path, func_qn, block_id) VALUES (?,?,?)").map_err(|e| e.to_string())?,
            flow_blob: conn.prepare("INSERT OR REPLACE INTO flow_blob (file_path, payload) VALUES (?,?)").map_err(|e| e.to_string())?,
            def_use: conn.prepare("INSERT OR REPLACE INTO def_use (file_path, func_qn, var_name, kind, def_block, use_block, def_line, def_col, use_line, use_col) VALUES (?,?,?,?,?,?,?,?,?,?)").map_err(|e| e.to_string())?,
            method_call: conn.prepare("INSERT OR REPLACE INTO method_call (file_path, func_qn, receiver, method, block_id, line) VALUES (?,?,?,?,?,?)").map_err(|e| e.to_string())?,
            source_loc: conn.prepare("INSERT OR REPLACE INTO source_loc (file_path, loc_kind, loc_id, line, col, end_line, rel_line) VALUES (?,?,?,?,?,?,?)").map_err(|e| e.to_string())?,
            import: conn.prepare("INSERT OR REPLACE INTO import (importing_file, imported_module, imported_name, line, alias) VALUES (?,?,?,?,?)").map_err(|e| e.to_string())?,
            noncall_private_member_ref: conn.prepare("INSERT OR REPLACE INTO noncall_private_member_ref (file_path, func_qn, block_id, member_name) VALUES (?,?,?,?)").map_err(|e| e.to_string())?,
            exported_symbol: conn.prepare("INSERT OR REPLACE INTO exported_symbol (file_path, qualified_name) VALUES (?,?)").map_err(|e| e.to_string())?,
            file_namespace: conn.prepare("INSERT OR REPLACE INTO file_namespace (file_path, namespace) VALUES (?,?)").map_err(|e| e.to_string())?,
        })
    }

    fn insert_batch(
        &mut self,
        batch: &FactBatch,
        dict: &mut Dictionary,
        new_interns: &mut Vec<(i64, String)>,
    ) -> Result<(), String> {
        macro_rules! intern_str {
            ($cell:expr) => {{
                let s = match $cell {
                    Cell::String(s) => s.as_str(),
                    _ => "",
                };
                dict.intern(s, new_interns)
            }};
        }
        macro_rules! cell_s {
            ($cell:expr) => {
                match $cell {
                    Cell::String(s) => s.as_str(),
                    _ => "",
                }
            };
        }
        macro_rules! cell_i {
            ($cell:expr) => {
                match $cell {
                    Cell::Int(i) => *i,
                    Cell::Bool(b) => i64::from(*b),
                    _ => 0,
                }
            };
        }

        if let Some(rows) = batch.rows.get("fg_sym") {
            let stmt = &mut self.symbol;
            for r in rows {
                let qn = intern_str!(&r[0]);
                let fp = intern_str!(&r[1]);
                let parent = intern_str!(&r[6]);
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, qn)).map_err(|e| e.to_string())?;
                stmt.bind((2, fp)).map_err(|e| e.to_string())?;
                stmt.bind((3, cell_s!(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, cell_s!(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, cell_i!(&r[4]))).map_err(|e| e.to_string())?;
                stmt.bind((6, cell_i!(&r[5]))).map_err(|e| e.to_string())?;
                stmt.bind((7, parent)).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        if let Some(rows) = batch.rows.get("search_sym") {
            let stmt = &mut self.search_symbol;
            for r in rows {
                let fp = intern_str!(&r[0]);
                let mqn = intern_str!(&r[1]);
                let parent = intern_str!(&r[8]);
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, mqn)).map_err(|e| e.to_string())?;
                stmt.bind((3, cell_s!(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, cell_s!(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, cell_s!(&r[4]))).map_err(|e| e.to_string())?;
                stmt.bind((6, cell_i!(&r[5]))).map_err(|e| e.to_string())?;
                stmt.bind((7, cell_i!(&r[6]))).map_err(|e| e.to_string())?;
                stmt.bind((8, cell_i!(&r[7]))).map_err(|e| e.to_string())?;
                stmt.bind((9, parent)).map_err(|e| e.to_string())?;
                stmt.bind((10, cell_s!(&r[9]))).map_err(|e| e.to_string())?;
                stmt.bind((11, cell_s!(&r[10]))).map_err(|e| e.to_string())?;
                stmt.bind((12, cell_s!(&r[11]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        if let Some(rows) = batch.rows.get("dec") {
            let stmt = &mut self.decorator_on;
            for r in rows {
                let sqn = intern_str!(&r[0]);
                let fp = intern_str!(&r[2]);
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, sqn)).map_err(|e| e.to_string())?;
                stmt.bind((2, cell_s!(&r[1]))).map_err(|e| e.to_string())?;
                stmt.bind((3, fp)).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        if let Some(rows) = batch.rows.get("fg_refs") {
            let stmt = &mut self.reference;
            for r in rows {
                let sqn = intern_str!(&r[0]);
                let fp = intern_str!(&r[1]);
                let fqn = intern_str!(&r[5]);
                let is_def = if r.len() > 7 { cell_i!(&r[7]) } else { 0 };
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, sqn)).map_err(|e| e.to_string())?;
                stmt.bind((2, fp)).map_err(|e| e.to_string())?;
                stmt.bind((3, cell_i!(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, cell_i!(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, cell_s!(&r[4]))).map_err(|e| e.to_string())?;
                stmt.bind((6, fqn)).map_err(|e| e.to_string())?;
                stmt.bind((7, cell_i!(&r[6]))).map_err(|e| e.to_string())?;
                stmt.bind((8, is_def)).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        if let Some(rows) = batch.rows.get("calls") {
            let stmt = &mut self.call;
            for r in rows {
                let caller = intern_str!(&r[0]);
                let callee = intern_str!(&r[1]);
                let fp = intern_str!(&r[2]);
                let fqn = intern_str!(&r[5]);
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, caller)).map_err(|e| e.to_string())?;
                stmt.bind((2, callee)).map_err(|e| e.to_string())?;
                stmt.bind((3, fp)).map_err(|e| e.to_string())?;
                stmt.bind((4, cell_i!(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, cell_i!(&r[4]))).map_err(|e| e.to_string())?;
                stmt.bind((6, fqn)).map_err(|e| e.to_string())?;
                stmt.bind((7, cell_i!(&r[6]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        if let Some(rows) = batch.rows.get("cfg_blocks") {
            let stmt = &mut self.cfg_block;
            for r in rows {
                let fp = intern_str!(&r[0]);
                let fqn = intern_str!(&r[1]);
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, fqn)).map_err(|e| e.to_string())?;
                stmt.bind((3, cell_i!(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, cell_i!(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, cell_i!(&r[4]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        if let Some(rows) = batch.rows.get("cfg_edges") {
            let stmt = &mut self.cfg_edge;
            for r in rows {
                let fp = intern_str!(&r[0]);
                let fqn = intern_str!(&r[1]);
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, fqn)).map_err(|e| e.to_string())?;
                stmt.bind((3, cell_i!(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, cell_i!(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, cell_s!(&r[4]))).map_err(|e| e.to_string())?;
                stmt.bind((6, cell_i!(&r[5]))).map_err(|e| e.to_string())?;
                stmt.bind((7, cell_i!(&r[6]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        if let Some(rows) = batch.rows.get("reachable_blocks") {
            let stmt = &mut self.reachable_block;
            for r in rows {
                let fp = intern_str!(&r[0]);
                let fqn = intern_str!(&r[1]);
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, fqn)).map_err(|e| e.to_string())?;
                stmt.bind((3, cell_i!(&r[2]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        if let Some(rows) = batch.rows.get("flow_blob") {
            let stmt = &mut self.flow_blob;
            for r in rows {
                let fp = intern_str!(&r[0]);
                let bytes = match &r[1] {
                    Cell::Bytes(b) => b.as_slice(),
                    _ => &[],
                };
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, bytes)).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        if let Some(rows) = batch.rows.get("def_uses") {
            let stmt = &mut self.def_use;
            for r in rows {
                let fp = intern_str!(&r[0]);
                let fqn = intern_str!(&r[1]);
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, fqn)).map_err(|e| e.to_string())?;
                stmt.bind((3, cell_s!(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, cell_s!(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, cell_i!(&r[4]))).map_err(|e| e.to_string())?;
                stmt.bind((6, cell_i!(&r[5]))).map_err(|e| e.to_string())?;
                stmt.bind((7, cell_i!(&r[6]))).map_err(|e| e.to_string())?;
                stmt.bind((8, cell_i!(&r[7]))).map_err(|e| e.to_string())?;
                stmt.bind((9, cell_i!(&r[8]))).map_err(|e| e.to_string())?;
                stmt.bind((10, cell_i!(&r[9]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        if let Some(rows) = batch.rows.get("method_calls") {
            let stmt = &mut self.method_call;
            for r in rows {
                let fp = intern_str!(&r[0]);
                let fqn = intern_str!(&r[1]);
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, fqn)).map_err(|e| e.to_string())?;
                stmt.bind((3, cell_s!(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, cell_s!(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, cell_i!(&r[4]))).map_err(|e| e.to_string())?;
                stmt.bind((6, cell_i!(&r[5]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        if let Some(rows) = batch.rows.get("source_locs") {
            let stmt = &mut self.source_loc;
            for r in rows {
                let fp = intern_str!(&r[0]);
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, cell_s!(&r[1]))).map_err(|e| e.to_string())?;
                stmt.bind((3, cell_s!(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, cell_i!(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, cell_i!(&r[4]))).map_err(|e| e.to_string())?;
                stmt.bind((6, cell_i!(&r[5]))).map_err(|e| e.to_string())?;
                stmt.bind((7, cell_i!(&r[6]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        if let Some(rows) = batch.rows.get("imports") {
            let stmt = &mut self.import;
            for r in rows {
                let fp = intern_str!(&r[0]);
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, cell_s!(&r[1]))).map_err(|e| e.to_string())?;
                stmt.bind((3, cell_s!(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, cell_i!(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, cell_s!(&r[4]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        if let Some(rows) = batch.rows.get("noncall_private_member_refs") {
            let stmt = &mut self.noncall_private_member_ref;
            for r in rows {
                let fp = intern_str!(&r[0]);
                let fqn = intern_str!(&r[1]);
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, fqn)).map_err(|e| e.to_string())?;
                stmt.bind((3, cell_i!(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, cell_s!(&r[3]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        if let Some(rows) = batch.rows.get("exported_qns") {
            let stmt = &mut self.exported_symbol;
            for r in rows {
                let fp = intern_str!(&r[0]);
                let qn = intern_str!(&r[1]);
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, qn)).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        if let Some(rows) = batch.rows.get("file_namespace") {
            let stmt = &mut self.file_namespace;
            for r in rows {
                let fp = intern_str!(&r[0]);
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, cell_s!(&r[1]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        Ok(())
    }
}

impl FactDbInner {

    // -----------------------------------------------------------------------
    // Native Rust Graph Algorithms
    // -----------------------------------------------------------------------

    fn load_namespaces(&mut self) -> Result<FxHashMap<i64, String>, String> {
        let conn = self.conn()?;
        let mut stmt = conn
            .prepare("SELECT file_path, namespace FROM file_namespace")
            .map_err(|e| e.to_string())?;
        let mut map = FxHashMap::default();
        while let State::Row = stmt.next().map_err(|e| e.to_string())? {
            let fp: i64 = stmt.read(0).map_err(|e| e.to_string())?;
            let ns: String = stmt.read(1).map_err(|e| e.to_string())?;
            map.insert(fp, ns);
        }
        Ok(map)
    }

    fn distinct_namespaces(&mut self) -> Result<Vec<String>, String> {
        let conn = self.conn()?;
        let mut stmt = conn
            .prepare("SELECT DISTINCT namespace FROM file_namespace ORDER BY namespace")
            .map_err(|e| e.to_string())?;
        let mut out = Vec::new();
        while let State::Row = stmt.next().map_err(|e| e.to_string())? {
            out.push(stmt.read::<String, _>(0).map_err(|e| e.to_string())?);
        }
        Ok(out)
    }

    #[allow(clippy::type_complexity, clippy::too_many_arguments)]
    fn dead_code_unified_native(
        &mut self,
        entry_point_decorators: &[String],
        entry_point_names: &[String],
        entry_point_prefixes: &[String],
        entry_point_qns: &[String],
        excluded_files: &[String],
        exclude_paths: &[String],
        exclude_segments: &[String],
        include_transitive: bool,
        namespace: Option<&str>,
    ) -> Result<
        (
            Vec<(String, String, String, String, i64, i64, String, Vec<String>)>,
            Vec<(String, String, i64, bool, bool)>,
        ),
        String,
    > {
        self.ensure_dict()?;
        let ns_map = self.load_namespaces()?;
        let namespaces: Vec<String> = match namespace {
            Some(ns) => vec![ns.to_owned()],
            None => {
                let set: BTreeSet<String> = ns_map.values().cloned().collect();
                set.into_iter().collect()
            }
        };

        let mut excluded_ids: FxHashSet<i64> = excluded_files
            .iter()
            .map(|f| self.dict.lookup_id(f))
            .filter(|&id| id >= 0)
            .collect();
        if !exclude_paths.is_empty() || !exclude_segments.is_empty() {
            let seg_set: FxHashSet<&str> = exclude_segments.iter().map(String::as_str).collect();
            let path_objs: Vec<&Path> = exclude_paths.iter().map(Path::new).collect();
            for (&fp_id, _) in &ns_map {
                let fp_str = self.dict.text_of(fp_id);
                let p = Path::new(fp_str);
                let matches_path = path_objs.iter().any(|prefix| p.starts_with(prefix));
                let matches_seg = !seg_set.is_empty()
                    && p.parent().is_some_and(|parent| {
                        parent
                            .components()
                            .any(|c| c.as_os_str().to_str().is_some_and(|s| seg_set.contains(s)))
                    });
                if matches_path || matches_seg {
                    excluded_ids.insert(fp_id);
                }
            }
        }

        let conn = self.conn()?;

        // Load global entry point tables
        let mut ep_decs: FxHashSet<String> = entry_point_decorators
            .iter()
            .map(|s| s.to_lowercase())
            .collect();
        {
            let mut stmt = conn
                .prepare("SELECT decorator FROM entry_point_decorator")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                ep_decs.insert(stmt.read::<String, _>(0).map_err(|e| e.to_string())?.to_lowercase());
            }
        }
        let mut ep_names: FxHashSet<String> = entry_point_names.iter().cloned().collect();
        {
            let mut stmt = conn
                .prepare("SELECT name FROM entry_point_name")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                ep_names.insert(stmt.read::<String, _>(0).map_err(|e| e.to_string())?);
            }
        }
        let mut ep_prefixes: Vec<String> = entry_point_prefixes.to_vec();
        {
            let mut stmt = conn
                .prepare("SELECT prefix FROM entry_point_prefix")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                ep_prefixes.push(stmt.read::<String, _>(0).map_err(|e| e.to_string())?);
            }
        }
        let seed_ep_qns: FxHashSet<i64> = entry_point_qns
            .iter()
            .map(|q| self.dict.lookup_id(q))
            .filter(|&id| id >= 0)
            .collect();

        // Load tables once in bulk (fast sequential SQLite scans, all integer IDs!)
        struct SymRec {
            qn: i64,
            fp: i64,
            name: String,
            kind: String,
            line: i64,
            end_line: i64,
            parent: i64,
        }
        let mut syms_by_ns: FxHashMap<String, Vec<SymRec>> = FxHashMap::default();
        {
            let mut stmt = conn
                .prepare("SELECT qualified_name, file_path, name, kind, line, end_line, parent FROM symbol")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let fp: i64 = stmt.read(1).map_err(|e| e.to_string())?;
                let Some(ns) = ns_map.get(&fp) else { continue };
                syms_by_ns.entry(ns.clone()).or_default().push(SymRec {
                    qn: stmt.read(0).map_err(|e| e.to_string())?,
                    fp,
                    name: stmt.read(2).map_err(|e| e.to_string())?,
                    kind: stmt.read(3).map_err(|e| e.to_string())?,
                    line: stmt.read(4).map_err(|e| e.to_string())?,
                    end_line: stmt.read(5).map_err(|e| e.to_string())?,
                    parent: stmt.read(6).map_err(|e| e.to_string())?,
                });
            }
        }

        let mut reachable: FxHashSet<(i64, i64, i64)> = FxHashSet::default();
        {
            let mut stmt = conn
                .prepare("SELECT file_path, func_qn, block_id FROM reachable_block")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                reachable.insert((
                    stmt.read(0).map_err(|e| e.to_string())?,
                    stmt.read(1).map_err(|e| e.to_string())?,
                    stmt.read(2).map_err(|e| e.to_string())?,
                ));
            }
        }

        let mut exported_by_ns: FxHashMap<String, FxHashSet<i64>> = FxHashMap::default();
        {
            let mut stmt = conn
                .prepare("SELECT file_path, qualified_name FROM exported_symbol")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let fp: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                let qn: i64 = stmt.read(1).map_err(|e| e.to_string())?;
                if let Some(ns) = ns_map.get(&fp) {
                    exported_by_ns.entry(ns.clone()).or_default().insert(qn);
                }
            }
        }

        let mut dec_ep_by_ns: FxHashMap<String, FxHashSet<i64>> = FxHashMap::default();
        if !ep_decs.is_empty() {
            let mut stmt = conn
                .prepare("SELECT symbol_qn, decorator, file_path FROM decorator_on")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let dec: String = stmt.read(1).map_err(|e| e.to_string())?;
                if ep_decs.contains(&dec.to_lowercase()) {
                    let sqn: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                    let fp: i64 = stmt.read(2).map_err(|e| e.to_string())?;
                    if let Some(ns) = ns_map.get(&fp) {
                        dec_ep_by_ns.entry(ns.clone()).or_default().insert(sqn);
                    }
                }
            }
        }

        // References by namespace
        struct RefRec {
            sqn: i64,
            fp: i64,
            line: i64,
            fqn: i64,
            bid: i64,
            is_def_site: bool,
        }
        let mut refs_by_ns: FxHashMap<String, Vec<RefRec>> = FxHashMap::default();
        {
            let mut stmt = conn
                .prepare("SELECT symbol_qn, file_path, line, func_qn, block_id, is_def_site FROM reference")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let fp: i64 = stmt.read(1).map_err(|e| e.to_string())?;
                if excluded_ids.contains(&fp) {
                    continue;
                }
                let Some(ns) = ns_map.get(&fp) else { continue };
                refs_by_ns.entry(ns.clone()).or_default().push(RefRec {
                    sqn: stmt.read(0).map_err(|e| e.to_string())?,
                    fp,
                    line: stmt.read(2).map_err(|e| e.to_string())?,
                    fqn: stmt.read(3).map_err(|e| e.to_string())?,
                    bid: stmt.read(4).map_err(|e| e.to_string())?,
                    is_def_site: stmt.read::<i64, _>(5).map_err(|e| e.to_string())? != 0,
                });
            }
        }

        // Method calls & noncall_private_member_refs by namespace
        let module_fq = self.dict.lookup_id("<module>");
        let mut live_priv_by_ns: FxHashMap<String, Vec<(i64, String)>> = FxHashMap::default();
        {
            let mut stmt = conn
                .prepare("SELECT file_path, func_qn, method, block_id FROM method_call")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let fp: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                if excluded_ids.contains(&fp) {
                    continue;
                }
                let Some(ns) = ns_map.get(&fp) else { continue };
                let fqn: i64 = stmt.read(1).map_err(|e| e.to_string())?;
                let bid: i64 = stmt.read(3).map_err(|e| e.to_string())?;
                if fqn == module_fq || reachable.contains(&(fp, fqn, bid)) {
                    let meth: String = stmt.read(2).map_err(|e| e.to_string())?;
                    live_priv_by_ns.entry(ns.clone()).or_default().push((fqn, meth));
                }
            }
        }
        {
            let mut stmt = conn
                .prepare("SELECT file_path, func_qn, block_id, member_name FROM noncall_private_member_ref")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let fp: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                if excluded_ids.contains(&fp) {
                    continue;
                }
                let Some(ns) = ns_map.get(&fp) else { continue };
                let fqn: i64 = stmt.read(1).map_err(|e| e.to_string())?;
                let bid: i64 = stmt.read(2).map_err(|e| e.to_string())?;
                if reachable.contains(&(fp, fqn, bid)) {
                    let member: String = stmt.read(3).map_err(|e| e.to_string())?;
                    live_priv_by_ns.entry(ns.clone()).or_default().push((fqn, member));
                }
            }
        }

        // Unreachable blocks
        let mut unreachable_out: Vec<(String, String, i64, bool, bool)> = Vec::new();
        {
            let target_ns: FxHashSet<&str> = namespaces.iter().map(String::as_str).collect();
            let mut stmt = conn
                .prepare("SELECT file_path, func_qn, block_id, is_entry, is_exit FROM cfg_block WHERE is_exit = 0")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let fp: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                let Some(ns) = ns_map.get(&fp) else { continue };
                if !target_ns.contains(ns.as_str()) {
                    continue;
                }
                let fqn: i64 = stmt.read(1).map_err(|e| e.to_string())?;
                let bid: i64 = stmt.read(2).map_err(|e| e.to_string())?;
                if !reachable.contains(&(fp, fqn, bid)) {
                    let is_entry = stmt.read::<i64, _>(3).map_err(|e| e.to_string())? != 0;
                    unreachable_out.push((
                        self.dict.text_of(fp).to_owned(),
                        self.dict.text_of(fqn).to_owned(),
                        bid,
                        is_entry,
                        false,
                    ));
                }
            }
        }

        // Per-namespace dead-code analysis
        let mut dead_out: Vec<(String, String, String, String, i64, i64, String, Vec<String>)> =
            Vec::new();

        for ns in &namespaces {
            let Some(syms) = syms_by_ns.get(ns) else {
                continue;
            };
            if syms.is_empty() {
                continue;
            }

            // Entry points
            let mut entry_points: FxHashSet<i64> = seed_ep_qns.clone();
            if let Some(exps) = exported_by_ns.get(ns) {
                entry_points.extend(exps.iter().copied());
            }
            if let Some(decs) = dec_ep_by_ns.get(ns) {
                entry_points.extend(decs.iter().copied());
            }

            let mut sym_defs: FxHashMap<i64, Vec<(i64, i64)>> = FxHashMap::default();
            let mut private_methods: FxHashMap<&str, Vec<i64>> = FxHashMap::default();
            for s in syms {
                sym_defs.entry(s.qn).or_default().push((s.fp, s.line));
                if (s.name.starts_with("__") && s.name.ends_with("__"))
                    || ep_names.contains(&s.name)
                    || ep_prefixes.iter().any(|p| s.name.starts_with(p.as_str()))
                {
                    entry_points.insert(s.qn);
                }
                if matches!(s.kind.as_str(), "method" | "async_method")
                    && s.name.starts_with('_')
                    && !s.name.starts_with("__")
                {
                    private_methods.entry(s.name.as_str()).or_default().push(s.qn);
                }
            }
            for targets in private_methods.values_mut() {
                targets.sort_unstable();
                targets.dedup();
            }

            // Build reference_edge & external_ref
            let mut ref_edges: FxHashMap<i64, FxHashSet<i64>> = FxHashMap::default();
            let mut rev_ref_edges: FxHashMap<i64, FxHashSet<i64>> = FxHashMap::default();
            let mut external_ref: FxHashSet<i64> = FxHashSet::default();
            let mut live_ref: FxHashSet<i64> = FxHashSet::default();

            if let Some(refs) = refs_by_ns.get(ns) {
                for r in refs {
                    if r.fqn != ID_BASE && r.bid >= 0 && !r.is_def_site {
                        if r.sqn != r.fqn && reachable.contains(&(r.fp, r.fqn, r.bid)) {
                            ref_edges.entry(r.fqn).or_default().insert(r.sqn);
                            rev_ref_edges.entry(r.sqn).or_default().insert(r.fqn);
                            live_ref.insert(r.sqn);
                        }
                    } else if let Some(defs) = sym_defs.get(&r.sqn) {
                        if defs.iter().any(|&(sfp, sline)| !(r.fp == sfp && r.line == sline)) {
                            external_ref.insert(r.sqn);
                            live_ref.insert(r.sqn);
                        }
                    }
                }
            }

            if let Some(live_privs) = live_priv_by_ns.get(ns) {
                for (fqn, mname) in live_privs {
                    if let Some(targets) = private_methods.get(mname.as_str()) {
                        if targets.len() == 1 {
                            let target = targets[0];
                            ref_edges.entry(*fqn).or_default().insert(target);
                            rev_ref_edges.entry(target).or_default().insert(*fqn);
                            live_ref.insert(target);
                        } else if targets.len() > 1 {
                            for &t in targets {
                                external_ref.insert(t);
                                live_ref.insert(t);
                            }
                        }
                    }
                }
            }

            // Eligible symbols
            let mut eligible_qns: FxHashSet<i64> = FxHashSet::default();
            let mut eligible_syms: Vec<&SymRec> = Vec::new();
            for s in syms {
                if entry_points.contains(&s.qn) {
                    continue;
                }
                let is_top = s.parent == ID_BASE;
                let is_live_priv_method = s.parent != ID_BASE
                    && matches!(s.kind.as_str(), "method" | "async_method")
                    && s.name.starts_with('_')
                    && !s.name.starts_with("__")
                    && (live_ref.contains(&s.parent) || entry_points.contains(&s.parent));
                if is_top || is_live_priv_method {
                    eligible_qns.insert(s.qn);
                    eligible_syms.push(s);
                }
            }

            // Direct roots
            let roots: FxHashSet<i64> = eligible_qns
                .iter()
                .copied()
                .filter(|qn| !live_ref.contains(qn))
                .collect();

            let mut reported_causes: FxHashMap<i64, Vec<String>> = FxHashMap::default();
            for &r in &roots {
                reported_causes.insert(r, Vec::new());
            }

            if include_transitive && !roots.is_empty() {
                // candidate = forward closure from roots along ref_edges within eligible_qns
                let mut candidate: FxHashSet<i64> = roots.clone();
                let mut queue: VecDeque<i64> = roots.iter().copied().collect();
                while let Some(cur) = queue.pop_front() {
                    if let Some(outs) = ref_edges.get(&cur) {
                        for &tgt in outs {
                            if eligible_qns.contains(&tgt) && candidate.insert(tgt) {
                                queue.push_back(tgt);
                            }
                        }
                    }
                }

                // retained = candidates with external_ref or incoming edge from outside candidate,
                // plus forward closure within candidate
                let mut retained: FxHashSet<i64> = FxHashSet::default();
                let mut rqueue: VecDeque<i64> = VecDeque::new();
                for &q in &candidate {
                    let has_outside = external_ref.contains(&q)
                        || rev_ref_edges
                            .get(&q)
                            .is_some_and(|srcs| srcs.iter().any(|s| !candidate.contains(s)));
                    if has_outside && retained.insert(q) {
                        rqueue.push_back(q);
                    }
                }
                while let Some(cur) = rqueue.pop_front() {
                    if let Some(outs) = ref_edges.get(&cur) {
                        for &tgt in outs {
                            if candidate.contains(&tgt) && retained.insert(tgt) {
                                rqueue.push_back(tgt);
                            }
                        }
                    }
                }

                let unused: FxHashSet<i64> = candidate
                    .into_iter()
                    .filter(|q| !retained.contains(q))
                    .collect();

                // cause[root, target]
                let mut causes_by_node: FxHashMap<i64, BTreeSet<String>> = FxHashMap::default();
                for &r in &roots {
                    let root_name = self.dict.text_of(r).to_owned();
                    let mut seen: FxHashSet<i64> = FxHashSet::default();
                    seen.insert(r);
                    let mut cqueue = VecDeque::new();
                    cqueue.push_back(r);
                    while let Some(cur) = cqueue.pop_front() {
                        if let Some(outs) = ref_edges.get(&cur) {
                            for &tgt in outs {
                                if unused.contains(&tgt) && seen.insert(tgt) {
                                    if !roots.contains(&tgt) {
                                        causes_by_node
                                            .entry(tgt)
                                            .or_default()
                                            .insert(root_name.clone());
                                    }
                                    cqueue.push_back(tgt);
                                }
                            }
                        }
                    }
                }
                for (qn, root_set) in causes_by_node {
                    reported_causes.insert(qn, root_set.into_iter().collect());
                }
            }

            for s in eligible_syms {
                if let Some(causes) = reported_causes.get(&s.qn) {
                    dead_out.push((
                        self.dict.text_of(s.fp).to_owned(),
                        s.name.clone(),
                        self.dict.text_of(s.qn).to_owned(),
                        s.kind.clone(),
                        s.line,
                        s.end_line,
                        self.dict.text_of(s.parent).to_owned(),
                        causes.clone(),
                    ));
                }
            }
        }

        dead_out.sort_unstable();
        unreachable_out.sort_unstable();
        Ok((dead_out, unreachable_out))
    }

    fn transitive_callers_native(
        &mut self,
        symbol_qn: &str,
        max_depth: Option<usize>,
    ) -> Result<Vec<String>, String> {
        if max_depth == Some(0) {
            return Ok(Vec::new());
        }
        self.ensure_dict()?;
        let target_id = self.dict.lookup_id(symbol_qn);
        if target_id < 0 {
            return Ok(Vec::new());
        }
        let ns_map = self.load_namespaces()?;
        let conn = self.conn()?;
        // Build callee -> callers per namespace
        let mut by_ns: FxHashMap<String, FxHashMap<i64, Vec<i64>>> = FxHashMap::default();
        let mut stmt = conn
            .prepare("SELECT caller_qn, callee_qn, file_path FROM call")
            .map_err(|e| e.to_string())?;
        while let State::Row = stmt.next().map_err(|e| e.to_string())? {
            let caller: i64 = stmt.read(0).map_err(|e| e.to_string())?;
            let callee: i64 = stmt.read(1).map_err(|e| e.to_string())?;
            let fp: i64 = stmt.read(2).map_err(|e| e.to_string())?;
            if let Some(ns) = ns_map.get(&fp) {
                by_ns.entry(ns.clone()).or_default().entry(callee).or_default().push(caller);
            }
        }

        let mut reached: FxHashSet<i64> = FxHashSet::default();
        for adj in by_ns.values() {
            let mut visited: FxHashSet<i64> = FxHashSet::default();
            let mut queue: VecDeque<(i64, usize)> = VecDeque::new();
            queue.push_back((target_id, 0));
            while let Some((cur, depth)) = queue.pop_front() {
                if max_depth.is_some_and(|m| depth >= m) {
                    continue;
                }
                if let Some(callers) = adj.get(&cur) {
                    for &caller in callers {
                        if visited.insert(caller) {
                            reached.insert(caller);
                            queue.push_back((caller, depth + 1));
                        }
                    }
                }
            }
        }
        reached.remove(&target_id);
        let mut out: Vec<String> = reached
            .into_iter()
            .map(|id| self.dict.text_of(id).to_owned())
            .collect();
        out.sort_unstable();
        Ok(out)
    }

    fn transitive_callees_native(&mut self, symbol_qn: &str) -> Result<Vec<String>, String> {
        self.ensure_dict()?;
        let start_id = self.dict.lookup_id(symbol_qn);
        if start_id < 0 {
            return Ok(Vec::new());
        }
        let ns_map = self.load_namespaces()?;
        let conn = self.conn()?;
        let mut by_ns: FxHashMap<String, FxHashMap<i64, Vec<i64>>> = FxHashMap::default();
        let mut stmt = conn
            .prepare("SELECT caller_qn, callee_qn, file_path FROM call")
            .map_err(|e| e.to_string())?;
        while let State::Row = stmt.next().map_err(|e| e.to_string())? {
            let caller: i64 = stmt.read(0).map_err(|e| e.to_string())?;
            let callee: i64 = stmt.read(1).map_err(|e| e.to_string())?;
            let fp: i64 = stmt.read(2).map_err(|e| e.to_string())?;
            if let Some(ns) = ns_map.get(&fp) {
                by_ns.entry(ns.clone()).or_default().entry(caller).or_default().push(callee);
            }
        }

        let mut reached: FxHashSet<i64> = FxHashSet::default();
        for adj in by_ns.values() {
            let mut visited: FxHashSet<i64> = FxHashSet::default();
            let mut queue: VecDeque<i64> = VecDeque::new();
            queue.push_back(start_id);
            while let Some(cur) = queue.pop_front() {
                if let Some(callees) = adj.get(&cur) {
                    for &callee in callees {
                        if visited.insert(callee) {
                            reached.insert(callee);
                            queue.push_back(callee);
                        }
                    }
                }
            }
        }
        reached.remove(&start_id);
        let mut out: Vec<String> = reached
            .into_iter()
            .map(|id| self.dict.text_of(id).to_owned())
            .collect();
        out.sort_unstable();
        Ok(out)
    }

    fn impact_closure_native(
        &mut self,
        changed_qns: &[String],
        max_depth: usize,
    ) -> Result<Vec<(String, String)>, String> {
        if changed_qns.is_empty() || max_depth == 0 {
            return Ok(Vec::new());
        }
        self.ensure_dict()?;
        let changed: FxHashSet<i64> = changed_qns
            .iter()
            .map(|q| self.dict.lookup_id(q))
            .filter(|&id| id >= 0)
            .collect();
        if changed.is_empty() {
            return Ok(Vec::new());
        }
        let ns_map = self.load_namespaces()?;
        let conn = self.conn()?;
        let mut by_ns: FxHashMap<String, Vec<(i64, i64)>> = FxHashMap::default();
        let mut stmt = conn
            .prepare("SELECT caller_qn, callee_qn, file_path FROM call")
            .map_err(|e| e.to_string())?;
        while let State::Row = stmt.next().map_err(|e| e.to_string())? {
            let caller: i64 = stmt.read(0).map_err(|e| e.to_string())?;
            let callee: i64 = stmt.read(1).map_err(|e| e.to_string())?;
            let fp: i64 = stmt.read(2).map_err(|e| e.to_string())?;
            if let Some(ns) = ns_map.get(&fp) {
                by_ns.entry(ns.clone()).or_default().push((caller, callee));
            }
        }

        let mut edges_out: BTreeSet<(String, String)> = BTreeSet::new();
        for edges in by_ns.values() {
            let mut rev: FxHashMap<i64, Vec<i64>> = FxHashMap::default();
            for &(caller, callee) in edges {
                rev.entry(callee).or_default().push(caller);
            }
            let causes = within_caller_steps(&rev, &changed, max_depth - 1);
            for &(caller, callee) in edges {
                if changed.contains(&caller) {
                    continue;
                }
                if causes.contains(&callee) {
                    edges_out.insert((
                        self.dict.text_of(caller).to_owned(),
                        self.dict.text_of(callee).to_owned(),
                    ));
                }
            }
        }
        Ok(edges_out.into_iter().collect())
    }

    #[allow(clippy::type_complexity)]
    fn impact_with_selectors_native(
        &mut self,
        changed_ns_mqns: &[(String, String)],
        max_depth: usize,
    ) -> Result<Vec<(String, String, String, String, String)>, String> {
        if changed_ns_mqns.is_empty() || max_depth == 0 {
            return Ok(Vec::new());
        }
        self.ensure_dict()?;
        let mut changed_by_ns: FxHashMap<String, FxHashSet<i64>> = FxHashMap::default();
        for (ns, mqn) in changed_ns_mqns {
            let id = self.dict.lookup_id(mqn);
            if id >= 0 {
                changed_by_ns.entry(ns.clone()).or_default().insert(id);
            }
        }
        if changed_by_ns.is_empty() {
            return Ok(Vec::new());
        }
        let ns_map = self.load_namespaces()?;
        let conn = self.conn()?;
        let mut by_ns: FxHashMap<String, Vec<(i64, i64)>> = FxHashMap::default();
        {
            let mut stmt = conn
                .prepare("SELECT caller_qn, callee_qn, file_path FROM call")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let caller: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                let callee: i64 = stmt.read(1).map_err(|e| e.to_string())?;
                let fp: i64 = stmt.read(2).map_err(|e| e.to_string())?;
                if let Some(ns) = ns_map.get(&fp) {
                    if changed_by_ns.contains_key(ns) {
                        by_ns.entry(ns.clone()).or_default().push((caller, callee));
                    }
                }
            }
        }
        let mut search_by_ns_mqn: FxHashMap<(String, i64), Vec<(i64, String)>> = FxHashMap::default();
        {
            let mut stmt = conn
                .prepare("SELECT file_path, module_qualified_name, qualified_name FROM search_symbol")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let fp: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                let Some(ns) = ns_map.get(&fp) else { continue };
                if !changed_by_ns.contains_key(ns) {
                    continue;
                }
                let mqn: i64 = stmt.read(1).map_err(|e| e.to_string())?;
                let local: String = stmt.read(2).map_err(|e| e.to_string())?;
                search_by_ns_mqn.entry((ns.clone(), mqn)).or_default().push((fp, local));
            }
        }

        let mut rows: BTreeSet<(String, String, String, String, String)> = BTreeSet::new();
        for (ns, changed) in &changed_by_ns {
            let Some(edges) = by_ns.get(ns) else { continue };
            let mut rev: FxHashMap<i64, Vec<i64>> = FxHashMap::default();
            for &(caller, callee) in edges {
                rev.entry(callee).or_default().push(caller);
            }
            let causes = within_caller_steps(&rev, changed, max_depth - 1);
            for &(caller, callee) in edges {
                if changed.contains(&caller) {
                    continue;
                }
                if causes.contains(&callee) {
                    if let Some(matches) = search_by_ns_mqn.get(&(ns.clone(), caller)) {
                        for (fp, local_name) in matches {
                            rows.insert((
                                ns.clone(),
                                self.dict.text_of(caller).to_owned(),
                                self.dict.text_of(*fp).to_owned(),
                                local_name.clone(),
                                self.dict.text_of(callee).to_owned(),
                            ));
                        }
                    }
                }
            }
        }
        Ok(rows.into_iter().collect())
    }

    fn unreachable_blocks_native(
        &mut self,
        func_qn: Option<&str>,
    ) -> Result<Vec<(String, String, i64, bool, bool)>, String> {
        self.ensure_dict()?;
        let filter_fq = match func_qn {
            Some(fq) => {
                let id = self.dict.lookup_id(fq);
                if id < 0 {
                    return Ok(Vec::new());
                }
                Some(id)
            }
            None => None,
        };
        let conn = self.conn()?;
        let mut blocks: Vec<(i64, i64, i64, bool, bool)> = Vec::new();
        {
            let sql = if filter_fq.is_some() {
                "SELECT file_path, func_qn, block_id, is_entry, is_exit FROM cfg_block WHERE func_qn = ?"
            } else {
                "SELECT file_path, func_qn, block_id, is_entry, is_exit FROM cfg_block"
            };
            let mut stmt = conn.prepare(sql).map_err(|e| e.to_string())?;
            if let Some(fq) = filter_fq {
                stmt.bind((1, fq)).map_err(|e| e.to_string())?;
            }
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                blocks.push((
                    stmt.read(0).map_err(|e| e.to_string())?,
                    stmt.read(1).map_err(|e| e.to_string())?,
                    stmt.read(2).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(3).map_err(|e| e.to_string())? != 0,
                    stmt.read::<i64, _>(4).map_err(|e| e.to_string())? != 0,
                ));
            }
        }
        let mut adj: FxHashMap<(i64, i64, i64), Vec<i64>> = FxHashMap::default();
        {
            let sql = if filter_fq.is_some() {
                "SELECT file_path, func_qn, from_block, to_block FROM cfg_edge WHERE func_qn = ?"
            } else {
                "SELECT file_path, func_qn, from_block, to_block FROM cfg_edge"
            };
            let mut stmt = conn.prepare(sql).map_err(|e| e.to_string())?;
            if let Some(fq) = filter_fq {
                stmt.bind((1, fq)).map_err(|e| e.to_string())?;
            }
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let fp: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                let fq: i64 = stmt.read(1).map_err(|e| e.to_string())?;
                let fb: i64 = stmt.read(2).map_err(|e| e.to_string())?;
                let tb: i64 = stmt.read(3).map_err(|e| e.to_string())?;
                adj.entry((fp, fq, fb)).or_default().push(tb);
            }
        }

        let mut reachable: FxHashSet<(i64, i64, i64)> = FxHashSet::default();
        let mut queue: VecDeque<(i64, i64, i64)> = VecDeque::new();
        for &(fp, fq, bid, is_entry, _) in &blocks {
            if is_entry && reachable.insert((fp, fq, bid)) {
                queue.push_back((fp, fq, bid));
            }
        }
        while let Some((fp, fq, bid)) = queue.pop_front() {
            if let Some(nexts) = adj.get(&(fp, fq, bid)) {
                for &tb in nexts {
                    if reachable.insert((fp, fq, tb)) {
                        queue.push_back((fp, fq, tb));
                    }
                }
            }
        }

        let mut out: Vec<(String, String, i64, bool, bool)> = blocks
            .into_iter()
            .filter(|&(fp, fq, bid, _, is_exit)| !is_exit && !reachable.contains(&(fp, fq, bid)))
            .map(|(fp, fq, bid, is_entry, is_exit)| {
                (
                    self.dict.text_of(fp).to_owned(),
                    self.dict.text_of(fq).to_owned(),
                    bid,
                    is_entry,
                    is_exit,
                )
            })
            .collect();
        out.sort_unstable();
        Ok(out)
    }

    #[allow(clippy::type_complexity)]
    fn cascade_step_native(
        &mut self,
        deleted_qns: &[String],
        namespace: &str,
    ) -> Result<Vec<(String, String, String, String, i64)>, String> {
        self.ensure_dict()?;
        let deleted: FxHashSet<i64> = deleted_qns
            .iter()
            .map(|q| self.dict.lookup_id(q))
            .filter(|&id| id >= 0)
            .collect();
        if deleted.is_empty() {
            return Ok(Vec::new());
        }
        let ns_map = self.load_namespaces()?;
        let conn = self.conn()?;

        let mut callees: FxHashSet<i64> = FxHashSet::default();
        {
            let mut stmt = conn
                .prepare("SELECT caller_qn, callee_qn, file_path FROM call")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let fp: i64 = stmt.read(2).map_err(|e| e.to_string())?;
                if ns_map.get(&fp).map(String::as_str) != Some(namespace) {
                    continue;
                }
                let caller: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                let callee: i64 = stmt.read(1).map_err(|e| e.to_string())?;
                if deleted.contains(&caller) && !deleted.contains(&callee) {
                    callees.insert(callee);
                }
            }
        }
        if callees.is_empty() {
            return Ok(Vec::new());
        }

        // Load symbols for callees in this namespace
        let mut sym_info: FxHashMap<i64, Vec<(i64, String, String, i64, i64)>> = FxHashMap::default();
        {
            let mut stmt = conn
                .prepare("SELECT qualified_name, file_path, name, kind, line, parent FROM symbol")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let fp: i64 = stmt.read(1).map_err(|e| e.to_string())?;
                if ns_map.get(&fp).map(String::as_str) != Some(namespace) {
                    continue;
                }
                let qn: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                if callees.contains(&qn) {
                    sym_info.entry(qn).or_default().push((
                        fp,
                        stmt.read(2).map_err(|e| e.to_string())?,
                        stmt.read(3).map_err(|e| e.to_string())?,
                        stmt.read(4).map_err(|e| e.to_string())?,
                        stmt.read(5).map_err(|e| e.to_string())?,
                    ));
                }
            }
        }

        let mut has_ext_ref: FxHashSet<i64> = FxHashSet::default();
        {
            let mut stmt = conn
                .prepare("SELECT symbol_qn, file_path, line, ref_kind, func_qn FROM reference")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let sqn: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                if !callees.contains(&sqn) {
                    continue;
                }
                let fp: i64 = stmt.read(1).map_err(|e| e.to_string())?;
                if ns_map.get(&fp).map(String::as_str) != Some(namespace) {
                    continue;
                }
                let ref_kind: String = stmt.read(3).map_err(|e| e.to_string())?;
                if ref_kind == "import" || ref_kind == "definition" {
                    continue;
                }
                let ref_mqn: i64 = stmt.read(4).map_err(|e| e.to_string())?;
                if deleted.contains(&ref_mqn) {
                    continue;
                }
                let ref_line: i64 = stmt.read(2).map_err(|e| e.to_string())?;
                if let Some(defs) = sym_info.get(&sqn) {
                    if defs.iter().any(|&(sfp, _, _, sline, _)| !(fp == sfp && ref_line == sline)) {
                        has_ext_ref.insert(sqn);
                    }
                }
            }
        }

        let mut out = Vec::new();
        for (qn, defs) in sym_info {
            if has_ext_ref.contains(&qn) {
                continue;
            }
            for (fp, name, kind, line, parent) in defs {
                if parent == ID_BASE {
                    out.push((
                        self.dict.text_of(qn).to_owned(),
                        name,
                        kind,
                        self.dict.text_of(fp).to_owned(),
                        line,
                    ));
                }
            }
        }
        out.sort_unstable();
        Ok(out)
    }

    #[allow(clippy::type_complexity)]
    fn cascade_dead_native(
        &mut self,
        initial_deletes: &[String],
        namespace: Option<&str>,
    ) -> Result<Vec<(String, String, String, String, i64, i64, String)>, String> {
        self.ensure_dict()?;
        let to_delete: FxHashSet<i64> = initial_deletes
            .iter()
            .map(|q| self.dict.lookup_id(q))
            .filter(|&id| id >= 0)
            .collect();
        if to_delete.is_empty() {
            return Ok(Vec::new());
        }
        let ns_map = self.load_namespaces()?;
        let namespaces: Vec<String> = match namespace {
            Some(ns) => vec![ns.to_owned()],
            None => {
                let set: BTreeSet<String> = ns_map.values().cloned().collect();
                set.into_iter().collect()
            }
        };
        let conn = self.conn()?;
        let mut calls_by_ns: FxHashMap<String, Vec<(i64, i64)>> = FxHashMap::default();
        {
            let mut stmt = conn
                .prepare("SELECT caller_qn, callee_qn, file_path FROM call")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let fp: i64 = stmt.read(2).map_err(|e| e.to_string())?;
                if let Some(ns) = ns_map.get(&fp) {
                    calls_by_ns.entry(ns.clone()).or_default().push((
                        stmt.read(0).map_err(|e| e.to_string())?,
                        stmt.read(1).map_err(|e| e.to_string())?,
                    ));
                }
            }
        }
        let mut syms_by_ns: FxHashMap<String, Vec<(i64, i64, String, String, i64, i64, i64)>> =
            FxHashMap::default();
        {
            let mut stmt = conn
                .prepare("SELECT qualified_name, file_path, name, kind, line, end_line, parent FROM symbol")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let fp: i64 = stmt.read(1).map_err(|e| e.to_string())?;
                if let Some(ns) = ns_map.get(&fp) {
                    syms_by_ns.entry(ns.clone()).or_default().push((
                        stmt.read(0).map_err(|e| e.to_string())?,
                        fp,
                        stmt.read(2).map_err(|e| e.to_string())?,
                        stmt.read(3).map_err(|e| e.to_string())?,
                        stmt.read(4).map_err(|e| e.to_string())?,
                        stmt.read(5).map_err(|e| e.to_string())?,
                        stmt.read(6).map_err(|e| e.to_string())?,
                    ));
                }
            }
        }

        let mut out = Vec::new();
        for ns in &namespaces {
            let Some(calls) = calls_by_ns.get(ns) else { continue };
            let mut callee_of_deleted: FxHashSet<i64> = FxHashSet::default();
            let mut has_ext_caller: FxHashSet<i64> = FxHashSet::default();
            for &(caller, callee) in calls {
                if to_delete.contains(&caller) {
                    callee_of_deleted.insert(callee);
                } else {
                    has_ext_caller.insert(callee);
                }
            }
            let cascade: FxHashSet<i64> = callee_of_deleted
                .into_iter()
                .filter(|q| !has_ext_caller.contains(q) && !to_delete.contains(q))
                .collect();
            if let Some(syms) = syms_by_ns.get(ns) {
                for (qn, fp, name, kind, line, end_line, parent) in syms {
                    if cascade.contains(qn) {
                        out.push((
                            self.dict.text_of(*fp).to_owned(),
                            name.clone(),
                            self.dict.text_of(*qn).to_owned(),
                            kind.clone(),
                            *line,
                            *end_line,
                            self.dict.text_of(*parent).to_owned(),
                        ));
                    }
                }
            }
        }
        out.sort_unstable();
        Ok(out)
    }

    #[allow(clippy::type_complexity)]
    fn unreferenced_symbols_native(
        &mut self,
        exclude_qns: Option<&[String]>,
    ) -> Result<Vec<(String, String, String, String, i64, i64, String)>, String> {
        self.ensure_dict()?;
        let ns_map = self.load_namespaces()?;
        let conn = self.conn()?;
        let mut syms_by_ns: FxHashMap<String, Vec<(i64, i64, String, String, i64, i64, i64)>> =
            FxHashMap::default();
        {
            let mut stmt = conn
                .prepare("SELECT qualified_name, file_path, name, kind, line, end_line, parent FROM symbol")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let fp: i64 = stmt.read(1).map_err(|e| e.to_string())?;
                if let Some(ns) = ns_map.get(&fp) {
                    syms_by_ns.entry(ns.clone()).or_default().push((
                        stmt.read(0).map_err(|e| e.to_string())?,
                        fp,
                        stmt.read(2).map_err(|e| e.to_string())?,
                        stmt.read(3).map_err(|e| e.to_string())?,
                        stmt.read(4).map_err(|e| e.to_string())?,
                        stmt.read(5).map_err(|e| e.to_string())?,
                        stmt.read(6).map_err(|e| e.to_string())?,
                    ));
                }
            }
        }
        let mut alive_by_ns: FxHashMap<String, FxHashSet<i64>> = FxHashMap::default();
        if let Some(excl) = exclude_qns {
            let excl_ids: FxHashSet<i64> = excl
                .iter()
                .map(|q| self.dict.lookup_id(q))
                .filter(|&id| id >= 0)
                .collect();
            let mut stmt = conn
                .prepare("SELECT caller_qn, callee_qn, file_path FROM call")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let caller: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                if excl_ids.contains(&caller) {
                    continue;
                }
                let callee: i64 = stmt.read(1).map_err(|e| e.to_string())?;
                let fp: i64 = stmt.read(2).map_err(|e| e.to_string())?;
                if let Some(ns) = ns_map.get(&fp) {
                    alive_by_ns.entry(ns.clone()).or_default().insert(callee);
                }
            }
        } else {
            let mut stmt = conn
                .prepare("SELECT symbol_qn, file_path FROM reference")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let sqn: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                let fp: i64 = stmt.read(1).map_err(|e| e.to_string())?;
                if let Some(ns) = ns_map.get(&fp) {
                    alive_by_ns.entry(ns.clone()).or_default().insert(sqn);
                }
            }
        }

        let mut out = Vec::new();
        for (ns, syms) in syms_by_ns {
            let alive = alive_by_ns.get(&ns);
            for (qn, fp, name, kind, line, end_line, parent) in syms {
                if alive.is_none_or(|a| !a.contains(&qn)) {
                    out.push((
                        self.dict.text_of(fp).to_owned(),
                        name,
                        self.dict.text_of(qn).to_owned(),
                        kind,
                        line,
                        end_line,
                        self.dict.text_of(parent).to_owned(),
                    ));
                }
            }
        }
        out.sort_unstable();
        Ok(out)
    }

    fn entry_point_qns_native(
        &mut self,
        entry_point_decorators: &[String],
        entry_point_names: &[String],
        entry_point_prefixes: &[String],
        entry_point_qns: &[String],
        namespace: Option<&str>,
    ) -> Result<Vec<String>, String> {
        self.ensure_dict()?;
        let ns_map = self.load_namespaces()?;
        let namespaces: FxHashSet<String> = match namespace {
            Some(ns) => FxHashSet::from_iter([ns.to_owned()]),
            None => ns_map.values().cloned().collect(),
        };
        let conn = self.conn()?;
        let mut ep_decs: FxHashSet<String> = entry_point_decorators
            .iter()
            .map(|s| s.to_lowercase())
            .collect();
        {
            let mut stmt = conn.prepare("SELECT decorator FROM entry_point_decorator").map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                ep_decs.insert(stmt.read::<String, _>(0).map_err(|e| e.to_string())?.to_lowercase());
            }
        }
        let mut ep_names: FxHashSet<String> = entry_point_names.iter().cloned().collect();
        {
            let mut stmt = conn.prepare("SELECT name FROM entry_point_name").map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                ep_names.insert(stmt.read::<String, _>(0).map_err(|e| e.to_string())?);
            }
        }
        let mut ep_prefixes: Vec<String> = entry_point_prefixes.to_vec();
        {
            let mut stmt = conn.prepare("SELECT prefix FROM entry_point_prefix").map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                ep_prefixes.push(stmt.read::<String, _>(0).map_err(|e| e.to_string())?);
            }
        }

        let mut out: BTreeSet<String> = entry_point_qns.iter().cloned().collect();
        {
            let mut stmt = conn.prepare("SELECT qualified_name, file_path, name FROM symbol").map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let fp: i64 = stmt.read(1).map_err(|e| e.to_string())?;
                if !ns_map.get(&fp).is_some_and(|ns| namespaces.contains(ns)) {
                    continue;
                }
                let name: String = stmt.read(2).map_err(|e| e.to_string())?;
                if (name.starts_with("__") && name.ends_with("__"))
                    || ep_names.contains(&name)
                    || ep_prefixes.iter().any(|p| name.starts_with(p.as_str()))
                {
                    let qn: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                    out.insert(self.dict.text_of(qn).to_owned());
                }
            }
        }
        {
            let mut stmt = conn.prepare("SELECT file_path, qualified_name FROM exported_symbol").map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let fp: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                if ns_map.get(&fp).is_some_and(|ns| namespaces.contains(ns)) {
                    let qn: i64 = stmt.read(1).map_err(|e| e.to_string())?;
                    out.insert(self.dict.text_of(qn).to_owned());
                }
            }
        }
        if !ep_decs.is_empty() {
            let mut stmt = conn.prepare("SELECT symbol_qn, decorator, file_path FROM decorator_on").map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let fp: i64 = stmt.read(2).map_err(|e| e.to_string())?;
                if !ns_map.get(&fp).is_some_and(|ns| namespaces.contains(ns)) {
                    continue;
                }
                let dec: String = stmt.read(1).map_err(|e| e.to_string())?;
                if ep_decs.contains(&dec.to_lowercase()) {
                    let sqn: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                    out.insert(self.dict.text_of(sqn).to_owned());
                }
            }
        }
        Ok(out.into_iter().collect())
    }
}

/// The symbols within `max_steps` caller steps of `seeds`, seeds included.
///
/// A call edge is a witness of impact when its callee is one of these: the
/// callee changed, or was itself reached at an earlier step.  The walk ends
/// when no new caller turns up, so `max_steps` only ever limits it; it is
/// never a number of rounds to run or a size to reserve.
fn within_caller_steps(
    callers_of: &FxHashMap<i64, Vec<i64>>,
    seeds: &FxHashSet<i64>,
    max_steps: usize,
) -> FxHashSet<i64> {
    let mut reached = seeds.clone();
    let mut frontier: Vec<i64> = seeds.iter().copied().collect();
    let mut steps = 0;
    while steps < max_steps && !frontier.is_empty() {
        let mut next = Vec::new();
        for symbol in frontier {
            for &caller in callers_of.get(&symbol).into_iter().flatten() {
                if reached.insert(caller) {
                    next.push(caller);
                }
            }
        }
        frontier = next;
        steps += 1;
    }
    reached
}

fn dvalue_to_sqlite(v: &DValue) -> Value {
    match v {
        DValue::Null => Value::Null,
        DValue::Bool(b) => Value::Integer(i64::from(*b)),
        DValue::Int(i) => Value::Integer(*i),
        DValue::Float(f) => Value::Float(*f),
        DValue::Str(s) => Value::String(s.clone()),
        DValue::Bytes(b) => Value::Binary(b.clone()),
        DValue::List(_) => Value::Null,
    }
}

fn sqlite_to_dvalue(v: Value) -> DValue {
    match v {
        Value::Null => DValue::Null,
        Value::Integer(i) => DValue::Int(i),
        Value::Float(f) => DValue::Float(f),
        Value::String(s) => DValue::Str(s),
        Value::Binary(b) => DValue::Bytes(b),
    }
}

// ---------------------------------------------------------------------------
// PyO3 class: PyFactDb
// ---------------------------------------------------------------------------

#[cfg(feature = "python")]
#[pyclass]
pub struct PyFactDb {
    inner: Mutex<FactDbInner>,
}

#[cfg(feature = "python")]
fn lock_err<T>(e: std::sync::PoisonError<T>) -> PyErr {
    PyRuntimeError::new_err(format!("FactDb mutex poisoned: {e}"))
}

#[cfg(feature = "python")]
fn runtime_err(msg: String) -> PyErr {
    PyRuntimeError::new_err(msg)
}

#[cfg(feature = "python")]
#[pymethods]
impl PyFactDb {
    #[new]
    #[pyo3(signature = (path=None, *, read_only=false, initialize_schema=true, initialize_indexes=true, busy_timeout_ms=30000))]
    fn new(
        py: Python<'_>,
        path: Option<&str>,
        read_only: bool,
        initialize_schema: bool,
        initialize_indexes: bool,
        busy_timeout_ms: i64,
    ) -> PyResult<Self> {
        let owned = path.map(str::to_owned);
        let inner = py
            .detach(|| {
                FactDbInner::open(
                    owned.as_deref(),
                    read_only,
                    initialize_schema,
                    initialize_indexes,
                    busy_timeout_ms,
                )
            })
            .map_err(runtime_err)?;
        Ok(Self {
            inner: Mutex::new(inner),
        })
    }

    fn compact(&self, py: Python<'_>) -> PyResult<()> {
        py.detach(|| {
            let inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_writable()?;
            inner.conn()?.execute("VACUUM").map_err(|e| e.to_string())
        })
        .map_err(runtime_err)
    }

    #[classattr]
    #[pyo3(name = "ID_BASE")]
    fn id_base() -> i64 {
        ID_BASE
    }

    fn close(&self) -> PyResult<()> {
        let mut inner = self.inner.lock().map_err(lock_err)?;
        inner.conn = None;
        Ok(())
    }

    fn intern_ids(&self, py: Python<'_>, texts: Vec<String>) -> PyResult<Vec<i64>> {
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            Ok(texts.iter().map(|t| inner.dict.lookup_id(t)).collect())
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (fragments, limit, *, ignore_case=false))]
    fn texts_containing(
        &self,
        py: Python<'_>,
        fragments: Vec<String>,
        limit: usize,
        ignore_case: bool,
    ) -> PyResult<Vec<(String, i64)>> {
        if fragments.is_empty() || limit == 0 {
            return Ok(Vec::new());
        }
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let needles: Vec<String> = if ignore_case {
                fragments.iter().map(|f| f.to_lowercase()).collect()
            } else {
                fragments
            };
            let mut found: Vec<(String, i64)> = inner
                .dict
                .text_to_id
                .par_iter()
                .filter(|(text, &id)| {
                    if id == ABSENT {
                        return false;
                    }
                    if ignore_case {
                        let lower = text.to_lowercase();
                        needles.iter().any(|n| lower.contains(n.as_str()))
                    } else {
                        needles.iter().any(|n| text.contains(n.as_str()))
                    }
                })
                .map(|(text, &id)| (text.clone(), id))
                .collect();
            if found.len() > limit {
                found.select_nth_unstable(limit);
                found.truncate(limit);
            }
            found.sort_unstable();
            Ok(found)
        })
        .map_err(runtime_err)
    }

    /// Run a read-only CozoScript / Datalog query against this native SQLite database.
    #[pyo3(signature = (query, params=None, *, read_only=true, decode=true))]
    fn run(
        &self,
        py: Python<'_>,
        query: &str,
        params: Option<&Bound<'_, PyDict>>,
        read_only: bool,
        decode: bool,
    ) -> PyResult<Py<PyAny>> {
        let mut native_params: FxHashMap<String, DValue> = FxHashMap::default();
        if let Some(p) = params {
            for (k, v) in p.iter() {
                native_params.insert(k.extract::<String>()?, DValue::from_py(&v)?);
            }
        }
        let result = py
            .detach(|| {
                let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
                datalog::run_datalog(&mut inner, query, &native_params, read_only, decode)
            })
            .map_err(runtime_err)?;

        let dict = PyDict::new(py);
        dict.set_item("headers", result.headers)?;
        let rows = PyList::empty(py);
        for row in result.rows {
            let py_row = PyList::empty(py);
            for cell in row {
                py_row.append(cell.into_py(py)?)?;
            }
            rows.append(py_row)?;
        }
        dict.set_item("rows", rows)?;
        dict.set_item("next", py.None())?;
        Ok(dict.into_any().unbind())
    }

    /// Parallel Rust extraction + linking + direct SQLite insertion!
    ///
    /// - `inventory`: `[(file_path, language, module_name), ...]` for the full snapshot
    /// - `changed_files`: `[(abs_path, rel_path, module_name, language, config_language, ext, config_toml, project_root, module_root, content), ...]`
    /// - `removed_paths`: stored paths to delete
    /// - `bulk_cold`: when true, drops secondary indexes during bulk insert and rebuilds them once
    ///
    /// Returns `[(rel_path, imports_list)]` where `imports_list` is `[(module, name_or_none)]`.
    #[pyo3(signature = (inventory, changed_files, removed_paths, *, bulk_cold=false))]
    #[allow(clippy::type_complexity)]
    fn extract_and_replace_files(
        &self,
        py: Python<'_>,
        inventory: Vec<(String, String, String)>,
        changed_files: Vec<(String, String, String, String, String, String, String, String, String, String)>,
        removed_paths: Vec<String>,
        bulk_cold: bool,
    ) -> PyResult<Vec<(String, Vec<(String, Option<String>)>)>> {
        py.detach(|| {
            let catalog = ModuleCatalog::from_inventory(&inventory);
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_writable()?;
            let mut file_imports: Vec<(String, Vec<(String, Option<String>)>)> =
                Vec::with_capacity(changed_files.len());

            if bulk_cold {
                inner
                    .conn()?
                    .execute("PRAGMA synchronous = OFF; PRAGMA journal_mode = MEMORY;")
                    .map_err(|e| e.to_string())?;
                inner.conn()?.execute(DROP_INDEXES).map_err(|e| e.to_string())?;
            }

            inner.ensure_dict()?;
            inner.conn()?.execute("BEGIN IMMEDIATE").map_err(|e| e.to_string())?;
            let mut new_interns: Vec<(i64, String)> = Vec::new();
            let res: Result<(), String> = (|| {
                if !bulk_cold {
                    let mut to_remove: Vec<String> = removed_paths;
                    to_remove.extend(changed_files.iter().map(|f| f.1.clone()));
                    inner.remove_files_in_tx(&to_remove)?;
                }

                {
                    let FactDbInner { conn, dict, .. } = &mut *inner;
                    let conn = conn.as_ref().ok_or("FactDb connection is closed")?;
                    let mut inserter = BatchInserter::prepare(conn)?;

                    // Process in chunks of 64 files to bound peak memory on huge repos
                    for chunk in changed_files.chunks(64) {
                        let batches: Vec<(String, FactBatch)> = chunk
                            .par_iter()
                            .map(|(abs_path, rel_path, module_name, language, config_lang, ext, config_toml, project_root, module_root, content)| {
                                let mut batch = fact_rows::extract_batch(
                                    content,
                                    ext,
                                    abs_path,
                                    rel_path,
                                    module_name,
                                    language,
                                    config_toml,
                                    project_root,
                                    module_root,
                                )?;
                                link_batch_in_place(&mut batch, rel_path, module_name, config_lang, &catalog);
                                Ok((rel_path.clone(), batch))
                            })
                            .collect::<Result<Vec<_>, String>>()?;

                        for (rel_path, batch) in batches {
                            let imps: Vec<(String, Option<String>)> = batch
                                .rows
                                .get("imports")
                                .into_iter()
                                .flatten()
                                .map(|r| {
                                    let m = match &r[1] { Cell::String(s) => s.clone(), _ => String::new() };
                                    let n = match &r[2] {
                                        Cell::String(s) if !s.is_empty() => Some(s.clone()),
                                        _ => None,
                                    };
                                    (m, n)
                                })
                                .collect();
                            file_imports.push((rel_path, imps));
                            inserter.insert_batch(&batch, dict, &mut new_interns)?;
                        }
                    }
                }
                inner.flush_intern(&new_interns)?;
                Ok(())
            })();

            if let Err(err) = inner.finish_tx(res, &new_interns) {
                if bulk_cold {
                    let _ = inner.conn().and_then(|c| c.execute("PRAGMA journal_mode = DELETE; PRAGMA synchronous = NORMAL;").map_err(|e| e.to_string()));
                }
                return Err(err);
            }

            if bulk_cold {
                inner.conn()?.execute(SCHEMA_INDEXES).map_err(|e| e.to_string())?;
                inner
                    .conn()?
                    .execute("PRAGMA journal_mode = DELETE; PRAGMA synchronous = NORMAL;")
                    .map_err(|e| e.to_string())?;
            }
            Ok(file_imports)
        })
        .map_err(runtime_err)
    }

    fn remove_files(&self, py: Python<'_>, stored_paths: Vec<String>) -> PyResult<()> {
        if stored_paths.is_empty() {
            return Ok(());
        }
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_writable()?;
            inner.conn()?.execute("BEGIN IMMEDIATE").map_err(|e| e.to_string())?;
            let res = inner.remove_files_in_tx(&stored_paths);
            inner.finish_tx(res, &[])
        })
        .map_err(runtime_err)
    }

    /// Bulk insert/replace rows into relations from Python (used by `add_*_batch`
    /// and the custom `extract` callback path of `AnalysisStore`).
    #[pyo3(signature = (data, *, remove_paths=None, auto_namespaces=None))]
    fn put_relations(
        &self,
        py: Python<'_>,
        data: &Bound<'_, PyDict>,
        remove_paths: Option<Vec<String>>,
        auto_namespaces: Option<Vec<(String, String)>>,
    ) -> PyResult<()> {
        // Convert Python rows into native values before detaching.
        let mut parsed: Vec<(String, Vec<Vec<DValue>>)> = Vec::new();
        for (k, v) in data.iter() {
            let rel: String = k.extract()?;
            let list = v.cast::<PyList>()?;
            let mut rows = Vec::with_capacity(list.len());
            for item in list.iter() {
                let row_list = item.cast::<PyList>()?;
                let mut cells = Vec::with_capacity(row_list.len());
                for cell in row_list.iter() {
                    cells.push(DValue::from_py(&cell)?);
                }
                rows.push(cells);
            }
            parsed.push((rel, rows));
        }

        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_writable()?;
            inner.ensure_dict()?;
            inner.conn()?.execute("BEGIN IMMEDIATE").map_err(|e| e.to_string())?;
            let mut new_interns: Vec<(i64, String)> = Vec::new();
            let res: Result<(), String> = (|| {
                if let Some(ref paths) = remove_paths {
                    inner.remove_files_in_tx(paths)?;
                }
                if let Some(ref ns_rows) = auto_namespaces {
                    let FactDbInner { conn, dict, .. } = &mut *inner;
                    let conn = conn.as_ref().ok_or("closed")?;
                    let mut stmt = conn
                        .prepare("INSERT OR IGNORE INTO file_namespace (file_path, namespace) VALUES (?, ?)")
                        .map_err(|e| e.to_string())?;
                    for (fp, ns) in ns_rows {
                        let fid = dict.intern(fp, &mut new_interns);
                        stmt.reset().map_err(|e| e.to_string())?;
                        stmt.bind((1, fid)).map_err(|e| e.to_string())?;
                        stmt.bind((2, ns.as_str())).map_err(|e| e.to_string())?;
                        while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
                    }
                }
                for (rel, rows) in &parsed {
                    if rows.is_empty() {
                        continue;
                    }
                    put_relation_rows(&mut inner, rel, rows, &mut new_interns)?;
                }
                inner.flush_intern(&new_interns)?;
                Ok(())
            })();
            inner.finish_tx(res, &new_interns)
        })
        .map_err(|msg| {
            if let Some(rest) = msg.strip_prefix("TYPE:") {
                pyo3::exceptions::PyTypeError::new_err(rest.to_owned())
            } else {
                runtime_err(msg)
            }
        })
    }

    fn replace_types(&self, py: Python<'_>, rows: Vec<(String, String, i64, String, String)>) -> PyResult<()> {
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_writable()?;
            inner.ensure_dict()?;
            inner.conn()?.execute("BEGIN IMMEDIATE").map_err(|e| e.to_string())?;
            let mut new_interns = Vec::new();
            let res: Result<(), String> = (|| {
                inner.conn()?.execute("DELETE FROM type_binding").map_err(|e| e.to_string())?;
                {
                    let FactDbInner { conn, dict, .. } = &mut *inner;
                    let conn = conn.as_ref().ok_or("closed")?;
                    let mut stmt = conn
                        .prepare("INSERT OR REPLACE INTO type_binding (symbol_qn, file_path, line, binding_kind, type_str) VALUES (?,?,?,?,?)")
                        .map_err(|e| e.to_string())?;
                    for (sqn, fp, line, bk, ts) in &rows {
                        let sqn_id = dict.intern(sqn, &mut new_interns);
                        let fp_id = dict.intern(fp, &mut new_interns);
                        stmt.reset().map_err(|e| e.to_string())?;
                        stmt.bind((1, sqn_id)).map_err(|e| e.to_string())?;
                        stmt.bind((2, fp_id)).map_err(|e| e.to_string())?;
                        stmt.bind((3, *line)).map_err(|e| e.to_string())?;
                        stmt.bind((4, bk.as_str())).map_err(|e| e.to_string())?;
                        stmt.bind((5, ts.as_str())).map_err(|e| e.to_string())?;
                        while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
                    }
                }
                inner.flush_intern(&new_interns)?;
                Ok(())
            })();
            inner.finish_tx(res, &new_interns)
        })
        .map_err(runtime_err)
    }

    // -----------------------------------------------------------------------
    // Snapshot metadata
    // -----------------------------------------------------------------------

    fn published_snapshot_id(&self, py: Python<'_>) -> PyResult<Option<String>> {
        py.detach(|| {
            let inner = self.inner.lock().map_err(|e| e.to_string())?;
            let conn = inner.conn()?;
            let mut stmt = conn
                .prepare("SELECT value FROM facts_meta WHERE key = 'snapshot_id'")
                .map_err(|e| e.to_string())?;
            if let State::Row = stmt.next().map_err(|e| e.to_string())? {
                Ok(Some(stmt.read::<String, _>(0).map_err(|e| e.to_string())?))
            } else {
                Ok(None)
            }
        })
        .map_err(runtime_err)
    }

    #[allow(clippy::type_complexity)]
    fn published_snapshot_data(
        &self,
        py: Python<'_>,
        expected_schema_version: &str,
    ) -> PyResult<Option<(String, String, Vec<(String, String, String, String, String, i64)>)>> {
        let expected = expected_schema_version.to_owned();
        py.detach(|| {
            let inner = self.inner.lock().map_err(|e| e.to_string())?;
            let conn = inner.conn()?;
            let mut meta: FxHashMap<String, String> = FxHashMap::default();
            {
                let mut stmt = conn.prepare("SELECT key, value FROM facts_meta").map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                    meta.insert(
                        stmt.read::<String, _>(0).map_err(|e| e.to_string())?,
                        stmt.read::<String, _>(1).map_err(|e| e.to_string())?,
                    );
                }
            }
            if meta.get("schema_version").map(String::as_str) != Some(expected.as_str()) {
                return Ok(None);
            }
            let Some(snapshot_id) = meta.get("snapshot_id").cloned() else {
                return Ok(None);
            };
            let ctx_id = meta.get("analysis_context_id").cloned().unwrap_or_default();
            let mut revs = Vec::new();
            let mut stmt = conn
                .prepare("SELECT file_path, content_hash, language, module_name, origin, version FROM file_revision ORDER BY file_path")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                revs.push((
                    stmt.read::<String, _>(0).map_err(|e| e.to_string())?,
                    stmt.read::<String, _>(1).map_err(|e| e.to_string())?,
                    stmt.read::<String, _>(2).map_err(|e| e.to_string())?,
                    stmt.read::<String, _>(3).map_err(|e| e.to_string())?,
                    stmt.read::<String, _>(4).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(5).map_err(|e| e.to_string())?,
                ));
            }
            Ok(Some((snapshot_id, ctx_id, revs)))
        })
        .map_err(runtime_err)
    }

    #[allow(clippy::too_many_arguments)]
    fn publish_snapshot_data(
        &self,
        py: Python<'_>,
        schema_version: &str,
        project_root: &str,
        snapshot_id: &str,
        analysis_context_id: &str,
        revisions: Vec<(String, String, String, String, String, i64)>,
    ) -> PyResult<()> {
        let sv = schema_version.to_owned();
        let pr = project_root.to_owned();
        let sid = snapshot_id.to_owned();
        let cid = analysis_context_id.to_owned();
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_writable()?;
            let conn = inner.conn()?;
            conn.execute("BEGIN IMMEDIATE").map_err(|e| e.to_string())?;
            let res: Result<(), String> = (|| {
                conn.execute("DELETE FROM file_revision").map_err(|e| e.to_string())?;
                {
                    let mut stmt = conn
                        .prepare("INSERT INTO file_revision (file_path, content_hash, language, module_name, origin, version) VALUES (?,?,?,?,?,?)")
                        .map_err(|e| e.to_string())?;
                    for (fp, h, lang, m, orig, ver) in &revisions {
                        stmt.reset().map_err(|e| e.to_string())?;
                        stmt.bind((1, fp.as_str())).map_err(|e| e.to_string())?;
                        stmt.bind((2, h.as_str())).map_err(|e| e.to_string())?;
                        stmt.bind((3, lang.as_str())).map_err(|e| e.to_string())?;
                        stmt.bind((4, m.as_str())).map_err(|e| e.to_string())?;
                        stmt.bind((5, orig.as_str())).map_err(|e| e.to_string())?;
                        stmt.bind((6, *ver)).map_err(|e| e.to_string())?;
                        while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
                    }
                }
                {
                    let mut stmt = conn
                        .prepare("INSERT OR REPLACE INTO facts_meta (key, value) VALUES (?, ?)")
                        .map_err(|e| e.to_string())?;
                    for (k, v) in [
                        ("schema_version", sv.as_str()),
                        ("project_root", pr.as_str()),
                        ("snapshot_id", sid.as_str()),
                        ("analysis_context_id", cid.as_str()),
                    ] {
                        stmt.reset().map_err(|e| e.to_string())?;
                        stmt.bind((1, k)).map_err(|e| e.to_string())?;
                        stmt.bind((2, v)).map_err(|e| e.to_string())?;
                        while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
                    }
                }
                Ok(())
            })();
            inner.finish_tx(res, &[])
        })
        .map_err(runtime_err)
    }

    fn clear_snapshot_marker(&self, py: Python<'_>) -> PyResult<()> {
        py.detach(|| {
            let inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_writable()?;
            inner
                .conn()?
                .execute("DELETE FROM facts_meta WHERE key = 'snapshot_id'")
                .map_err(|e| e.to_string())
        })
        .map_err(runtime_err)
    }

    fn backup(&self, py: Python<'_>, path: &str) -> PyResult<()> {
        let dest = path.to_owned();
        py.detach(|| {
            let inner = self.inner.lock().map_err(|e| e.to_string())?;
            let conn = inner.conn()?;
            let mut stmt = conn.prepare("VACUUM INTO ?").map_err(|e| e.to_string())?;
            stmt.bind((1, dest.as_str())).map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            Ok::<(), String>(())
        })
        .map_err(runtime_err)
    }

    // -----------------------------------------------------------------------
    // Fast native read queries
    // -----------------------------------------------------------------------

    #[pyo3(signature = (name=None, kind=None, file_path=None))]
    #[allow(clippy::type_complexity)]
    fn symbols(
        &self,
        py: Python<'_>,
        name: Option<&str>,
        kind: Option<&str>,
        file_path: Option<&str>,
    ) -> PyResult<Vec<(String, String, String, String, i64, i64, String)>> {
        let name = name.map(str::to_owned);
        let kind = kind.map(str::to_owned);
        let file_path = file_path.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let mut clauses = Vec::new();
            let mut binds: Vec<Value> = Vec::new();
            if let Some(ref n) = name {
                clauses.push("name = ?");
                binds.push(Value::String(n.clone()));
            }
            if let Some(ref k) = kind {
                clauses.push("kind = ?");
                binds.push(Value::String(k.clone()));
            }
            if let Some(ref fp) = file_path {
                let fid = inner.dict.lookup_id(fp);
                if fid < 0 {
                    return Ok(Vec::new());
                }
                clauses.push("file_path = ?");
                binds.push(Value::Integer(fid));
            }
            let mut sql = "SELECT file_path, name, qualified_name, kind, line, end_line, parent FROM symbol".to_owned();
            if !clauses.is_empty() {
                sql.push_str(" WHERE ");
                sql.push_str(&clauses.join(" AND "));
            }
            let conn = inner.conn()?;
            let mut stmt = conn.prepare(&sql).map_err(|e| e.to_string())?;
            for (i, b) in binds.into_iter().enumerate() {
                stmt.bind((i + 1, b)).map_err(|e| e.to_string())?;
            }
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let fp_id: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                let qn_id: i64 = stmt.read(2).map_err(|e| e.to_string())?;
                let p_id: i64 = stmt.read(6).map_err(|e| e.to_string())?;
                out.push((
                    inner.dict.text_of(fp_id).to_owned(),
                    stmt.read::<String, _>(1).map_err(|e| e.to_string())?,
                    inner.dict.text_of(qn_id).to_owned(),
                    stmt.read::<String, _>(3).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(4).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(5).map_err(|e| e.to_string())?,
                    inner.dict.text_of(p_id).to_owned(),
                ));
            }
            out.sort_unstable();
            Ok(out)
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (caller_qn=None, callee_qn=None, namespace=None))]
    #[allow(clippy::type_complexity)]
    fn calls(
        &self,
        py: Python<'_>,
        caller_qn: Option<&str>,
        callee_qn: Option<&str>,
        namespace: Option<&str>,
    ) -> PyResult<Vec<(String, String, String, i64, i64, String, i64)>> {
        let caller_qn = caller_qn.map(str::to_owned);
        let callee_qn = callee_qn.map(str::to_owned);
        let namespace = namespace.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let mut clauses = Vec::new();
            let mut binds: Vec<Value> = Vec::new();
            if let Some(ref c) = caller_qn {
                let id = inner.dict.lookup_id(c);
                if id < 0 { return Ok(Vec::new()); }
                clauses.push("c.caller_qn = ?");
                binds.push(Value::Integer(id));
            }
            if let Some(ref c) = callee_qn {
                let id = inner.dict.lookup_id(c);
                if id < 0 { return Ok(Vec::new()); }
                clauses.push("c.callee_qn = ?");
                binds.push(Value::Integer(id));
            }
            let sql = if let Some(ref ns) = namespace {
                clauses.push("fn.namespace = ?");
                binds.push(Value::String(ns.clone()));
                format!(
                    "SELECT c.caller_qn, c.callee_qn, c.file_path, c.line, c.col, c.func_qn, c.block_id \
                     FROM call c JOIN file_namespace fn ON c.file_path = fn.file_path WHERE {}",
                    clauses.join(" AND ")
                )
            } else if clauses.is_empty() {
                "SELECT caller_qn, callee_qn, file_path, line, col, func_qn, block_id FROM call".to_owned()
            } else {
                format!(
                    "SELECT c.caller_qn, c.callee_qn, c.file_path, c.line, c.col, c.func_qn, c.block_id \
                     FROM call c WHERE {}",
                    clauses.join(" AND ")
                )
            };
            let conn = inner.conn()?;
            let mut stmt = conn.prepare(&sql).map_err(|e| e.to_string())?;
            for (i, b) in binds.into_iter().enumerate() {
                stmt.bind((i + 1, b)).map_err(|e| e.to_string())?;
            }
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push((
                    inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                    inner.dict.text_of(stmt.read(1).map_err(|e| e.to_string())?).to_owned(),
                    inner.dict.text_of(stmt.read(2).map_err(|e| e.to_string())?).to_owned(),
                    stmt.read::<i64, _>(3).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(4).map_err(|e| e.to_string())?,
                    inner.dict.text_of(stmt.read(5).map_err(|e| e.to_string())?).to_owned(),
                    stmt.read::<i64, _>(6).map_err(|e| e.to_string())?,
                ));
            }
            out.sort_unstable();
            Ok(out)
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (file_path=None))]
    fn graph_edges(&self, py: Python<'_>, file_path: Option<&str>) -> PyResult<Vec<(String, String)>> {
        let file_path = file_path.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let fid = match file_path {
                Some(ref fp) => {
                    let id = inner.dict.lookup_id(fp);
                    if id < 0 { return Ok(Vec::new()); }
                    Some(id)
                }
                None => None,
            };
            let sql = if fid.is_some() {
                "SELECT DISTINCT caller_qn, callee_qn FROM call WHERE file_path = ?"
            } else {
                "SELECT DISTINCT caller_qn, callee_qn FROM call"
            };
            let conn = inner.conn()?;
            let mut stmt = conn.prepare(sql).map_err(|e| e.to_string())?;
            if let Some(id) = fid {
                stmt.bind((1, id)).map_err(|e| e.to_string())?;
            }
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push((
                    inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                    inner.dict.text_of(stmt.read(1).map_err(|e| e.to_string())?).to_owned(),
                ));
            }
            out.sort_unstable();
            Ok(out)
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (symbol_qn=None, *, writes_only=false, reads_only=false, calls_only=false, include_definition=true, include_imports=true, namespace=None))]
    #[allow(clippy::too_many_arguments, clippy::type_complexity)]
    fn references(
        &self,
        py: Python<'_>,
        symbol_qn: Option<&str>,
        writes_only: bool,
        reads_only: bool,
        calls_only: bool,
        include_definition: bool,
        include_imports: bool,
        namespace: Option<&str>,
    ) -> PyResult<Vec<(String, String, i64, i64, String, String, i64)>> {
        let symbol_qn = symbol_qn.map(str::to_owned);
        let namespace = namespace.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let mut clauses = Vec::new();
            let mut binds: Vec<Value> = Vec::new();
            if let Some(ref qn) = symbol_qn {
                let id = inner.dict.lookup_id(qn);
                if id < 0 { return Ok(Vec::new()); }
                clauses.push("r.symbol_qn = ?");
                binds.push(Value::Integer(id));
            }
            if writes_only {
                clauses.push("r.ref_kind = 'write'");
            } else if reads_only {
                clauses.push("r.ref_kind = 'read'");
            } else if calls_only {
                clauses.push("r.ref_kind = 'call'");
            }
            if !include_definition {
                clauses.push("r.ref_kind != 'definition'");
            }
            if !include_imports {
                clauses.push("r.ref_kind != 'import'");
            }
            let sql = if let Some(ref ns) = namespace {
                clauses.push("fn.namespace = ?");
                binds.push(Value::String(ns.clone()));
                format!(
                    "SELECT r.symbol_qn, r.file_path, r.line, r.col, r.ref_kind, r.func_qn, r.block_id \
                     FROM reference r JOIN file_namespace fn ON r.file_path = fn.file_path WHERE {}",
                    clauses.join(" AND ")
                )
            } else if clauses.is_empty() {
                "SELECT symbol_qn, file_path, line, col, ref_kind, func_qn, block_id FROM reference".to_owned()
            } else {
                format!(
                    "SELECT r.symbol_qn, r.file_path, r.line, r.col, r.ref_kind, r.func_qn, r.block_id \
                     FROM reference r WHERE {}",
                    clauses.join(" AND ")
                )
            };
            let conn = inner.conn()?;
            let mut stmt = conn.prepare(&sql).map_err(|e| e.to_string())?;
            for (i, b) in binds.into_iter().enumerate() {
                stmt.bind((i + 1, b)).map_err(|e| e.to_string())?;
            }
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push((
                    inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                    inner.dict.text_of(stmt.read(1).map_err(|e| e.to_string())?).to_owned(),
                    stmt.read::<i64, _>(2).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(3).map_err(|e| e.to_string())?,
                    stmt.read::<String, _>(4).map_err(|e| e.to_string())?,
                    inner.dict.text_of(stmt.read(5).map_err(|e| e.to_string())?).to_owned(),
                    stmt.read::<i64, _>(6).map_err(|e| e.to_string())?,
                ));
            }
            out.sort_unstable();
            Ok(out)
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (symbol_qn, *, ref_kind=None, limit=None))]
    fn reference_locations(
        &self,
        py: Python<'_>,
        symbol_qn: &str,
        ref_kind: Option<&str>,
        limit: Option<usize>,
    ) -> PyResult<Vec<(String, i64, i64, String)>> {
        let qn = symbol_qn.to_owned();
        let rk = ref_kind.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let qid = inner.dict.lookup_id(&qn);
            if qid < 0 {
                return Ok(Vec::new());
            }
            let sql = if rk.is_some() {
                "SELECT file_path, line, col, ref_kind FROM reference WHERE symbol_qn = ? AND ref_kind = ?"
            } else {
                "SELECT file_path, line, col, ref_kind FROM reference WHERE symbol_qn = ?"
            };
            let conn = inner.conn()?;
            let mut stmt = conn.prepare(sql).map_err(|e| e.to_string())?;
            stmt.bind((1, qid)).map_err(|e| e.to_string())?;
            if let Some(ref kind) = rk {
                stmt.bind((2, kind.as_str())).map_err(|e| e.to_string())?;
            }
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push((
                    inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                    stmt.read::<i64, _>(1).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(2).map_err(|e| e.to_string())?,
                    stmt.read::<String, _>(3).map_err(|e| e.to_string())?,
                ));
            }
            out.sort_unstable();
            if let Some(lim) = limit {
                out.truncate(lim);
            }
            Ok(out)
        })
        .map_err(runtime_err)
    }

    fn qualified_names_of(&self, py: Python<'_>, name: &str) -> PyResult<Vec<String>> {
        let name = name.to_owned();
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let conn = inner.conn()?;
            let mut stmt = conn
                .prepare("SELECT DISTINCT module_qualified_name FROM search_symbol WHERE kind != 'reference' AND (qualified_name = ? OR name = ?)")
                .map_err(|e| e.to_string())?;
            stmt.bind((1, name.as_str())).map_err(|e| e.to_string())?;
            stmt.bind((2, name.as_str())).map_err(|e| e.to_string())?;
            let mut out = BTreeSet::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.insert(inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned());
            }
            Ok(out.into_iter().collect())
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (fragment, *, limit, file_paths=None))]
    fn references_to_names_containing(
        &self,
        py: Python<'_>,
        fragment: &str,
        limit: usize,
        file_paths: Option<Vec<String>>,
    ) -> PyResult<Vec<(String, String, i64, i64, String)>> {
        if limit == 0 || fragment.is_empty() {
            return Ok(Vec::new());
        }
        let needle = fragment.to_lowercase();
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let allowed_files: Option<FxHashSet<i64>> = file_paths.map(|fps| {
                fps.iter()
                    .map(|p| inner.dict.lookup_id(p))
                    .filter(|&id| id >= 0)
                    .collect()
            });
            if allowed_files.as_ref().is_some_and(FxHashSet::is_empty) {
                return Ok(Vec::new());
            }
            // Match candidate names in dictionary sorted by name order
            let mut candidates: Vec<(String, i64)> = inner
                .dict
                .text_to_id
                .par_iter()
                .filter(|(text, &id)| id != ABSENT && text.to_lowercase().contains(&needle))
                .map(|(text, &id)| (text.clone(), id))
                .collect();
            candidates.sort_unstable();

            let conn = inner.conn()?;
            let mut stmt = conn
                .prepare("SELECT file_path, line, col, ref_kind FROM reference WHERE symbol_qn = ?")
                .map_err(|e| e.to_string())?;
            let mut collected: Vec<(String, String, i64, i64, String)> = Vec::new();
            for (name, nid) in candidates {
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, nid)).map_err(|e| e.to_string())?;
                let mut name_rows = Vec::new();
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                    let fid: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                    if allowed_files.as_ref().is_some_and(|af| !af.contains(&fid)) {
                        continue;
                    }
                    name_rows.push((
                        name.clone(),
                        inner.dict.text_of(fid).to_owned(),
                        stmt.read::<i64, _>(1).map_err(|e| e.to_string())?,
                        stmt.read::<i64, _>(2).map_err(|e| e.to_string())?,
                        stmt.read::<String, _>(3).map_err(|e| e.to_string())?,
                    ));
                }
                name_rows.sort_by(|a, b| (&a.1, a.2, a.3).cmp(&(&b.1, b.2, b.3)));
                collected.extend(name_rows);
                if collected.len() >= limit {
                    collected.truncate(limit);
                    break;
                }
            }
            collected.sort_by(|a, b| (&a.1, a.2, a.3, &a.0).cmp(&(&b.1, b.2, b.3, &b.0)));
            Ok(collected)
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (fragments, *, limit))]
    fn referenced_names_containing(
        &self,
        py: Python<'_>,
        fragments: Vec<String>,
        limit: usize,
    ) -> PyResult<Vec<String>> {
        if limit == 0 || fragments.is_empty() {
            return Ok(Vec::new());
        }
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let mut candidates: Vec<(String, i64)> = inner
                .dict
                .text_to_id
                .par_iter()
                .filter(|(text, &id)| {
                    id != ABSENT && fragments.iter().any(|f| text.contains(f.as_str()))
                })
                .map(|(text, &id)| (text.clone(), id))
                .collect();
            candidates.sort_unstable();

            let conn = inner.conn()?;
            let mut stmt = conn
                .prepare("SELECT 1 FROM reference WHERE symbol_qn = ? LIMIT 1")
                .map_err(|e| e.to_string())?;
            let mut out = Vec::new();
            for (name, nid) in candidates {
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, nid)).map_err(|e| e.to_string())?;
                if let State::Row = stmt.next().map_err(|e| e.to_string())? {
                    out.push(name);
                    if out.len() >= limit {
                        break;
                    }
                }
            }
            Ok(out)
        })
        .map_err(runtime_err)
    }

    fn reference_count(&self, py: Python<'_>) -> PyResult<i64> {
        py.detach(|| {
            let inner = self.inner.lock().map_err(|e| e.to_string())?;
            let conn = inner.conn()?;
            let mut stmt = conn.prepare("SELECT COUNT(*) FROM reference").map_err(|e| e.to_string())?;
            if let State::Row = stmt.next().map_err(|e| e.to_string())? {
                stmt.read::<i64, _>(0).map_err(|e| e.to_string())
            } else {
                Ok(0)
            }
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (file_path=None))]
    fn flow_blobs<'py>(&self, py: Python<'py>, file_path: Option<&str>) -> PyResult<Vec<(String, Py<PyBytes>)>> {
        let fp = file_path.map(str::to_owned);
        let raw: Vec<(String, Vec<u8>)> = py
            .detach(|| {
                let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
                inner.ensure_dict()?;
                let fid = match fp {
                    Some(ref p) => {
                        let id = inner.dict.lookup_id(p);
                        if id < 0 { return Ok(Vec::new()); }
                        Some(id)
                    }
                    None => None,
                };
                let sql = if fid.is_some() {
                    "SELECT file_path, payload FROM flow_blob WHERE file_path = ?"
                } else {
                    "SELECT file_path, payload FROM flow_blob"
                };
                let conn = inner.conn()?;
                let mut stmt = conn.prepare(sql).map_err(|e| e.to_string())?;
                if let Some(id) = fid {
                    stmt.bind((1, id)).map_err(|e| e.to_string())?;
                }
                let mut out = Vec::new();
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                    let f: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                    let b: Vec<u8> = stmt.read(1).map_err(|e| e.to_string())?;
                    out.push((inner.dict.text_of(f).to_owned(), b));
                }
                out.sort_by(|a, b| a.0.cmp(&b.0));
                Ok(out)
            })
            .map_err(runtime_err)?;
        Ok(raw
            .into_iter()
            .map(|(p, b)| (p, PyBytes::new(py, &b).unbind()))
            .collect())
    }

    /// Direct Rust-to-Rust builder for `PyFlowEngine` (zero Python blob/call/symbol copying!).
    #[pyo3(signature = (ext_to_lang, constructors, parent_receivers, container_mutations, interprocedural, forced_language=None, allowed_stored_paths=None))]
    #[allow(clippy::too_many_arguments)]
    fn build_flow_engine(
        &self,
        py: Python<'_>,
        ext_to_lang: FxHashMap<String, String>,
        constructors: FxHashMap<String, Vec<String>>,
        parent_receivers: FxHashMap<String, String>,
        container_mutations: FxHashMap<String, Vec<String>>,
        interprocedural: bool,
        forced_language: Option<String>,
        allowed_stored_paths: Option<Vec<String>>,
    ) -> PyResult<crate::flow_engine::PyFlowEngine> {
        let (blobs, calls, symbols) = py
            .detach(|| {
                let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
                inner.ensure_dict()?;

                let mut blobs: Vec<(String, Vec<u8>)> = Vec::new();
                if let Some(ref allowed) = allowed_stored_paths {
                    if !interprocedural && allowed.len() <= 8 {
                        let conn = inner.conn()?;
                        let mut stmt = conn
                            .prepare("SELECT payload FROM flow_blob WHERE file_path = ?")
                            .map_err(|e| e.to_string())?;
                        for sp in allowed {
                            let fid = inner.dict.lookup_id(sp);
                            if fid < 0 { continue; }
                            stmt.reset().map_err(|e| e.to_string())?;
                            stmt.bind((1, fid)).map_err(|e| e.to_string())?;
                            if let State::Row = stmt.next().map_err(|e| e.to_string())? {
                                let b: Vec<u8> = stmt.read(0).map_err(|e| e.to_string())?;
                                blobs.push((sp.clone(), b));
                            }
                        }
                    }
                }
                if blobs.is_empty() && (interprocedural || allowed_stored_paths.as_ref().is_none_or(|a| a.len() > 8)) {
                    let conn = inner.conn()?;
                    let mut stmt = conn
                        .prepare("SELECT file_path, payload FROM flow_blob")
                        .map_err(|e| e.to_string())?;
                    while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                        let f: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                        let b: Vec<u8> = stmt.read(1).map_err(|e| e.to_string())?;
                        blobs.push((inner.dict.text_of(f).to_owned(), b));
                    }
                }

                let mut calls = Vec::new();
                let mut symbols = Vec::new();
                if interprocedural && !blobs.is_empty() {
                    let conn = inner.conn()?;
                    {
                        let mut stmt = conn
                            .prepare("SELECT callee_qn, file_path, line, col FROM call")
                            .map_err(|e| e.to_string())?;
                        while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                            calls.push((
                                inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                                inner.dict.text_of(stmt.read(1).map_err(|e| e.to_string())?).to_owned(),
                                stmt.read::<i64, _>(2).map_err(|e| e.to_string())?,
                                stmt.read::<i64, _>(3).map_err(|e| e.to_string())?,
                            ));
                        }
                    }
                    {
                        let mut stmt = conn
                            .prepare("SELECT qualified_name, file_path, name, kind, line, end_line FROM symbol")
                            .map_err(|e| e.to_string())?;
                        while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                            symbols.push((
                                inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                                inner.dict.text_of(stmt.read(1).map_err(|e| e.to_string())?).to_owned(),
                                stmt.read::<String, _>(2).map_err(|e| e.to_string())?,
                                stmt.read::<String, _>(3).map_err(|e| e.to_string())?,
                                stmt.read::<i64, _>(4).map_err(|e| e.to_string())?,
                                stmt.read::<i64, _>(5).map_err(|e| e.to_string())?,
                            ));
                        }
                    }
                }
                Ok::<_, String>((blobs, calls, symbols))
            })
            .map_err(runtime_err)?;

        crate::flow_engine::PyFlowEngine::from_native_inputs(
            py,
            blobs,
            calls,
            symbols,
            ext_to_lang,
            constructors,
            parent_receivers,
            container_mutations,
            interprocedural,
            forced_language,
        )
    }

    #[pyo3(signature = (symbol_qn=None))]
    fn types_for(&self, py: Python<'_>, symbol_qn: Option<&str>) -> PyResult<Vec<(String, String, String, i64, String)>> {
        let qn = symbol_qn.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let qid = match qn {
                Some(ref q) => {
                    let id = inner.dict.lookup_id(q);
                    if id < 0 { return Ok(Vec::new()); }
                    Some(id)
                }
                None => None,
            };
            let sql = if qid.is_some() {
                "SELECT symbol_qn, type_str, file_path, line, binding_kind FROM type_binding WHERE symbol_qn = ?"
            } else {
                "SELECT symbol_qn, type_str, file_path, line, binding_kind FROM type_binding"
            };
            let conn = inner.conn()?;
            let mut stmt = conn.prepare(sql).map_err(|e| e.to_string())?;
            if let Some(id) = qid {
                stmt.bind((1, id)).map_err(|e| e.to_string())?;
            }
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push((
                    inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                    stmt.read::<String, _>(1).map_err(|e| e.to_string())?,
                    inner.dict.text_of(stmt.read(2).map_err(|e| e.to_string())?).to_owned(),
                    stmt.read::<i64, _>(3).map_err(|e| e.to_string())?,
                    stmt.read::<String, _>(4).map_err(|e| e.to_string())?,
                ));
            }
            out.sort_unstable();
            Ok(out)
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (file_path=None))]
    fn imports(&self, py: Python<'_>, file_path: Option<&str>) -> PyResult<Vec<(String, String, String, String, i64)>> {
        let fp = file_path.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let fid = match fp {
                Some(ref p) => {
                    let id = inner.dict.lookup_id(p);
                    if id < 0 { return Ok(Vec::new()); }
                    Some(id)
                }
                None => None,
            };
            let sql = if fid.is_some() {
                "SELECT importing_file, imported_module, imported_name, alias, line FROM import WHERE importing_file = ?"
            } else {
                "SELECT importing_file, imported_module, imported_name, alias, line FROM import"
            };
            let conn = inner.conn()?;
            let mut stmt = conn.prepare(sql).map_err(|e| e.to_string())?;
            if let Some(id) = fid {
                stmt.bind((1, id)).map_err(|e| e.to_string())?;
            }
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push((
                    inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                    stmt.read::<String, _>(1).map_err(|e| e.to_string())?,
                    stmt.read::<String, _>(2).map_err(|e| e.to_string())?,
                    stmt.read::<String, _>(3).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(4).map_err(|e| e.to_string())?,
                ));
            }
            out.sort_unstable();
            Ok(out)
        })
        .map_err(runtime_err)
    }

    fn files_importing_module(&self, py: Python<'_>, imported_module: &str) -> PyResult<Vec<String>> {
        let m = imported_module.to_owned();
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let conn = inner.conn()?;
            let mut stmt = conn
                .prepare("SELECT DISTINCT importing_file FROM import WHERE imported_module = ?")
                .map_err(|e| e.to_string())?;
            stmt.bind((1, m.as_str())).map_err(|e| e.to_string())?;
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push(inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned());
            }
            out.sort_unstable();
            Ok(out)
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (func_qn=None, file_path=None))]
    #[allow(clippy::type_complexity)]
    fn cfg_edges(
        &self,
        py: Python<'_>,
        func_qn: Option<&str>,
        file_path: Option<&str>,
    ) -> PyResult<Vec<(String, String, i64, i64, String, i64, i64)>> {
        let fq = func_qn.map(str::to_owned);
        let fp = file_path.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let mut clauses = Vec::new();
            let mut binds: Vec<i64> = Vec::new();
            if let Some(ref q) = fq {
                let id = inner.dict.lookup_id(q);
                if id < 0 { return Ok(Vec::new()); }
                clauses.push("func_qn = ?");
                binds.push(id);
            }
            if let Some(ref p) = fp {
                let id = inner.dict.lookup_id(p);
                if id < 0 { return Ok(Vec::new()); }
                clauses.push("file_path = ?");
                binds.push(id);
            }
            let mut sql = "SELECT file_path, func_qn, from_block, to_block, edge_kind, from_line, to_line FROM cfg_edge".to_owned();
            if !clauses.is_empty() {
                sql.push_str(" WHERE ");
                sql.push_str(&clauses.join(" AND "));
            }
            let conn = inner.conn()?;
            let mut stmt = conn.prepare(&sql).map_err(|e| e.to_string())?;
            for (i, b) in binds.into_iter().enumerate() {
                stmt.bind((i + 1, b)).map_err(|e| e.to_string())?;
            }
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push((
                    inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                    inner.dict.text_of(stmt.read(1).map_err(|e| e.to_string())?).to_owned(),
                    stmt.read::<i64, _>(2).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(3).map_err(|e| e.to_string())?,
                    stmt.read::<String, _>(4).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(5).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(6).map_err(|e| e.to_string())?,
                ));
            }
            out.sort_unstable();
            Ok(out)
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (func_qn=None, file_path=None))]
    fn cfg_blocks(
        &self,
        py: Python<'_>,
        func_qn: Option<&str>,
        file_path: Option<&str>,
    ) -> PyResult<Vec<(String, String, i64, bool, bool)>> {
        let fq = func_qn.map(str::to_owned);
        let fp = file_path.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let mut clauses = Vec::new();
            let mut binds: Vec<i64> = Vec::new();
            if let Some(ref q) = fq {
                let id = inner.dict.lookup_id(q);
                if id < 0 { return Ok(Vec::new()); }
                clauses.push("func_qn = ?");
                binds.push(id);
            }
            if let Some(ref p) = fp {
                let id = inner.dict.lookup_id(p);
                if id < 0 { return Ok(Vec::new()); }
                clauses.push("file_path = ?");
                binds.push(id);
            }
            let mut sql = "SELECT file_path, func_qn, block_id, is_entry, is_exit FROM cfg_block".to_owned();
            if !clauses.is_empty() {
                sql.push_str(" WHERE ");
                sql.push_str(&clauses.join(" AND "));
            }
            let conn = inner.conn()?;
            let mut stmt = conn.prepare(&sql).map_err(|e| e.to_string())?;
            for (i, b) in binds.into_iter().enumerate() {
                stmt.bind((i + 1, b)).map_err(|e| e.to_string())?;
            }
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push((
                    inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                    inner.dict.text_of(stmt.read(1).map_err(|e| e.to_string())?).to_owned(),
                    stmt.read::<i64, _>(2).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(3).map_err(|e| e.to_string())? != 0,
                    stmt.read::<i64, _>(4).map_err(|e| e.to_string())? != 0,
                ));
            }
            out.sort_unstable();
            Ok(out)
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (func_qn=None, var_name=None, file_path=None))]
    #[allow(clippy::type_complexity)]
    fn def_uses(
        &self,
        py: Python<'_>,
        func_qn: Option<&str>,
        var_name: Option<&str>,
        file_path: Option<&str>,
    ) -> PyResult<Vec<(String, String, String, String, i64, i64, i64, i64, i64, i64)>> {
        let fq = func_qn.map(str::to_owned);
        let vn = var_name.map(str::to_owned);
        let fp = file_path.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let mut clauses = Vec::new();
            let mut binds: Vec<Value> = Vec::new();
            if let Some(ref q) = fq {
                let id = inner.dict.lookup_id(q);
                if id < 0 { return Ok(Vec::new()); }
                clauses.push("func_qn = ?");
                binds.push(Value::Integer(id));
            }
            if let Some(ref v) = vn {
                clauses.push("var_name = ?");
                binds.push(Value::String(v.clone()));
            }
            if let Some(ref p) = fp {
                let id = inner.dict.lookup_id(p);
                if id < 0 { return Ok(Vec::new()); }
                clauses.push("file_path = ?");
                binds.push(Value::Integer(id));
            }
            let mut sql = "SELECT file_path, func_qn, var_name, kind, def_block, use_block, def_line, def_col, use_line, use_col FROM def_use".to_owned();
            if !clauses.is_empty() {
                sql.push_str(" WHERE ");
                sql.push_str(&clauses.join(" AND "));
            }
            let conn = inner.conn()?;
            let mut stmt = conn.prepare(&sql).map_err(|e| e.to_string())?;
            for (i, b) in binds.into_iter().enumerate() {
                stmt.bind((i + 1, b)).map_err(|e| e.to_string())?;
            }
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push((
                    inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                    inner.dict.text_of(stmt.read(1).map_err(|e| e.to_string())?).to_owned(),
                    stmt.read::<String, _>(2).map_err(|e| e.to_string())?,
                    stmt.read::<String, _>(3).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(4).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(5).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(6).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(7).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(8).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(9).map_err(|e| e.to_string())?,
                ));
            }
            out.sort_unstable();
            Ok(out)
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (func_qn=None, file_path=None))]
    #[allow(clippy::type_complexity)]
    fn method_calls(
        &self,
        py: Python<'_>,
        func_qn: Option<&str>,
        file_path: Option<&str>,
    ) -> PyResult<Vec<(String, String, String, String, i64, i64)>> {
        let fq = func_qn.map(str::to_owned);
        let fp = file_path.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let mut clauses = Vec::new();
            let mut binds: Vec<i64> = Vec::new();
            if let Some(ref q) = fq {
                let id = inner.dict.lookup_id(q);
                if id < 0 { return Ok(Vec::new()); }
                clauses.push("func_qn = ?");
                binds.push(id);
            }
            if let Some(ref p) = fp {
                let id = inner.dict.lookup_id(p);
                if id < 0 { return Ok(Vec::new()); }
                clauses.push("file_path = ?");
                binds.push(id);
            }
            let mut sql = "SELECT file_path, func_qn, receiver, method, block_id, line FROM method_call".to_owned();
            if !clauses.is_empty() {
                sql.push_str(" WHERE ");
                sql.push_str(&clauses.join(" AND "));
            }
            let conn = inner.conn()?;
            let mut stmt = conn.prepare(&sql).map_err(|e| e.to_string())?;
            for (i, b) in binds.into_iter().enumerate() {
                stmt.bind((i + 1, b)).map_err(|e| e.to_string())?;
            }
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push((
                    inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                    inner.dict.text_of(stmt.read(1).map_err(|e| e.to_string())?).to_owned(),
                    stmt.read::<String, _>(2).map_err(|e| e.to_string())?,
                    stmt.read::<String, _>(3).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(4).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(5).map_err(|e| e.to_string())?,
                ));
            }
            out.sort_unstable();
            Ok(out)
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (symbol_qn=None))]
    fn decorators_on(&self, py: Python<'_>, symbol_qn: Option<&str>) -> PyResult<Vec<(String, String, String)>> {
        let qn = symbol_qn.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let qid = match qn {
                Some(ref q) => {
                    let id = inner.dict.lookup_id(q);
                    if id < 0 { return Ok(Vec::new()); }
                    Some(id)
                }
                None => None,
            };
            let sql = if qid.is_some() {
                "SELECT symbol_qn, decorator, file_path FROM decorator_on WHERE symbol_qn = ?"
            } else {
                "SELECT symbol_qn, decorator, file_path FROM decorator_on"
            };
            let conn = inner.conn()?;
            let mut stmt = conn.prepare(sql).map_err(|e| e.to_string())?;
            if let Some(id) = qid {
                stmt.bind((1, id)).map_err(|e| e.to_string())?;
            }
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push((
                    inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                    stmt.read::<String, _>(1).map_err(|e| e.to_string())?,
                    inner.dict.text_of(stmt.read(2).map_err(|e| e.to_string())?).to_owned(),
                ));
            }
            out.sort_unstable();
            Ok(out)
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (loc_id=None, loc_kind=None))]
    #[allow(clippy::type_complexity)]
    fn source_locs(
        &self,
        py: Python<'_>,
        loc_id: Option<&str>,
        loc_kind: Option<&str>,
    ) -> PyResult<Vec<(String, String, String, i64, i64, i64, i64)>> {
        let lid = loc_id.map(str::to_owned);
        let lk = loc_kind.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let mut clauses = Vec::new();
            let mut binds: Vec<String> = Vec::new();
            if let Some(id) = lid {
                clauses.push("loc_id = ?");
                binds.push(id);
            }
            if let Some(k) = lk {
                clauses.push("loc_kind = ?");
                binds.push(k);
            }
            let mut sql = "SELECT file_path, loc_kind, loc_id, line, col, end_line, rel_line FROM source_loc".to_owned();
            if !clauses.is_empty() {
                sql.push_str(" WHERE ");
                sql.push_str(&clauses.join(" AND "));
            }
            let conn = inner.conn()?;
            let mut stmt = conn.prepare(&sql).map_err(|e| e.to_string())?;
            for (i, b) in binds.iter().enumerate() {
                stmt.bind((i + 1, b.as_str())).map_err(|e| e.to_string())?;
            }
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push((
                    inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                    stmt.read::<String, _>(1).map_err(|e| e.to_string())?,
                    stmt.read::<String, _>(2).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(3).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(4).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(5).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(6).map_err(|e| e.to_string())?,
                ));
            }
            out.sort_unstable();
            Ok(out)
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (func_qn=None))]
    #[allow(clippy::type_complexity)]
    fn func_summaries(&self, py: Python<'_>, func_qn: Option<&str>) -> PyResult<Vec<(String, String, bool, bool, String, String)>> {
        let fq = func_qn.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let fqid = match fq {
                Some(ref q) => {
                    let id = inner.dict.lookup_id(q);
                    if id < 0 { return Ok(Vec::new()); }
                    Some(id)
                }
                None => None,
            };
            let sql = if fqid.is_some() {
                "SELECT func_qn, param_name, flows_to_return, flows_to_sink, sink_label, file_path FROM func_summary WHERE func_qn = ?"
            } else {
                "SELECT func_qn, param_name, flows_to_return, flows_to_sink, sink_label, file_path FROM func_summary"
            };
            let conn = inner.conn()?;
            let mut stmt = conn.prepare(sql).map_err(|e| e.to_string())?;
            if let Some(id) = fqid {
                stmt.bind((1, id)).map_err(|e| e.to_string())?;
            }
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push((
                    inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                    stmt.read::<String, _>(1).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(2).map_err(|e| e.to_string())? != 0,
                    stmt.read::<i64, _>(3).map_err(|e| e.to_string())? != 0,
                    stmt.read::<String, _>(4).map_err(|e| e.to_string())?,
                    inner.dict.text_of(stmt.read(5).map_err(|e| e.to_string())?).to_owned(),
                ));
            }
            out.sort_unstable();
            Ok(out)
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (file_path=None, qualified_name=None))]
    fn exported_symbols(
        &self,
        py: Python<'_>,
        file_path: Option<&str>,
        qualified_name: Option<&str>,
    ) -> PyResult<Vec<(String, String)>> {
        let fp = file_path.map(str::to_owned);
        let qn = qualified_name.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let mut clauses = Vec::new();
            let mut binds = Vec::new();
            if let Some(ref p) = fp {
                let id = inner.dict.lookup_id(p);
                if id < 0 { return Ok(Vec::new()); }
                clauses.push("file_path = ?");
                binds.push(id);
            }
            if let Some(ref q) = qn {
                let id = inner.dict.lookup_id(q);
                if id < 0 { return Ok(Vec::new()); }
                clauses.push("qualified_name = ?");
                binds.push(id);
            }
            let mut sql = "SELECT file_path, qualified_name FROM exported_symbol".to_owned();
            if !clauses.is_empty() {
                sql.push_str(" WHERE ");
                sql.push_str(&clauses.join(" AND "));
            }
            let conn = inner.conn()?;
            let mut stmt = conn.prepare(&sql).map_err(|e| e.to_string())?;
            for (i, b) in binds.into_iter().enumerate() {
                stmt.bind((i + 1, b)).map_err(|e| e.to_string())?;
            }
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push((
                    inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                    inner.dict.text_of(stmt.read(1).map_err(|e| e.to_string())?).to_owned(),
                ));
            }
            out.sort_unstable();
            Ok(out)
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (label=None, file_path=None))]
    #[allow(clippy::type_complexity)]
    fn trace_flows(
        &self,
        py: Python<'_>,
        label: Option<&str>,
        file_path: Option<&str>,
    ) -> PyResult<Vec<(String, String, String, String, String, i64, i64)>> {
        let lbl = label.map(str::to_owned);
        let fp = file_path.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let mut clauses = Vec::new();
            let mut binds: Vec<Value> = Vec::new();
            if let Some(l) = lbl {
                clauses.push("label = ?");
                binds.push(Value::String(l));
            }
            if let Some(ref p) = fp {
                let id = inner.dict.lookup_id(p);
                if id < 0 { return Ok(Vec::new()); }
                clauses.push("file_path = ?");
                binds.push(Value::Integer(id));
            }
            let mut sql = "SELECT source_var, sink_var, label, file_path, func_qn, source_line, sink_line FROM trace_flow".to_owned();
            if !clauses.is_empty() {
                sql.push_str(" WHERE ");
                sql.push_str(&clauses.join(" AND "));
            }
            let conn = inner.conn()?;
            let mut stmt = conn.prepare(&sql).map_err(|e| e.to_string())?;
            for (i, b) in binds.into_iter().enumerate() {
                stmt.bind((i + 1, b)).map_err(|e| e.to_string())?;
            }
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push((
                    stmt.read::<String, _>(0).map_err(|e| e.to_string())?,
                    stmt.read::<String, _>(1).map_err(|e| e.to_string())?,
                    stmt.read::<String, _>(2).map_err(|e| e.to_string())?,
                    inner.dict.text_of(stmt.read(3).map_err(|e| e.to_string())?).to_owned(),
                    inner.dict.text_of(stmt.read(4).map_err(|e| e.to_string())?).to_owned(),
                    stmt.read::<i64, _>(5).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(6).map_err(|e| e.to_string())?,
                ));
            }
            out.sort_unstable();
            Ok(out)
        })
        .map_err(runtime_err)
    }

    fn entry_point_decorators(&self, py: Python<'_>) -> PyResult<Vec<String>> {
        py.detach(|| {
            let inner = self.inner.lock().map_err(|e| e.to_string())?;
            let conn = inner.conn()?;
            let mut stmt = conn.prepare("SELECT decorator FROM entry_point_decorator ORDER BY decorator").map_err(|e| e.to_string())?;
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push(stmt.read::<String, _>(0).map_err(|e| e.to_string())?);
            }
            Ok(out)
        })
        .map_err(runtime_err)
    }

    fn entry_point_names(&self, py: Python<'_>) -> PyResult<Vec<String>> {
        py.detach(|| {
            let inner = self.inner.lock().map_err(|e| e.to_string())?;
            let conn = inner.conn()?;
            let mut stmt = conn.prepare("SELECT name FROM entry_point_name ORDER BY name").map_err(|e| e.to_string())?;
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push(stmt.read::<String, _>(0).map_err(|e| e.to_string())?);
            }
            Ok(out)
        })
        .map_err(runtime_err)
    }

    fn file_namespaces(&self, py: Python<'_>) -> PyResult<Vec<(String, String)>> {
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let conn = inner.conn()?;
            let mut stmt = conn.prepare("SELECT file_path, namespace FROM file_namespace").map_err(|e| e.to_string())?;
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push((
                    inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                    stmt.read::<String, _>(1).map_err(|e| e.to_string())?,
                ));
            }
            out.sort_unstable();
            Ok(out)
        })
        .map_err(runtime_err)
    }

    fn namespaces(&self, py: Python<'_>) -> PyResult<Vec<String>> {
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.distinct_namespaces()
        })
        .map_err(runtime_err)
    }

    fn namespace_for_paths(&self, py: Python<'_>, paths: Vec<String>) -> PyResult<Option<String>> {
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let conn = inner.conn()?;
            let mut stmt = conn
                .prepare("SELECT namespace FROM file_namespace WHERE file_path = ?")
                .map_err(|e| e.to_string())?;
            for p in &paths {
                let id = inner.dict.lookup_id(p);
                if id < 0 { continue; }
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, id)).map_err(|e| e.to_string())?;
                if let State::Row = stmt.next().map_err(|e| e.to_string())? {
                    return Ok(Some(stmt.read::<String, _>(0).map_err(|e| e.to_string())?));
                }
            }
            Ok(None)
        })
        .map_err(runtime_err)
    }

    fn symbol_owners(&self, py: Python<'_>, qn: &str) -> PyResult<Vec<String>> {
        let qn = qn.to_owned();
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let qid = inner.dict.lookup_id(&qn);
            if qid < 0 {
                return Ok(Vec::new());
            }
            let conn = inner.conn()?;
            let mut stmt = conn
                .prepare("SELECT file_path FROM symbol WHERE qualified_name = ?")
                .map_err(|e| e.to_string())?;
            stmt.bind((1, qid)).map_err(|e| e.to_string())?;
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push(inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned());
            }
            Ok(out)
        })
        .map_err(runtime_err)
    }

    /// Fast indexed `search_symbol` query (backs `_query_symbol_index_facts`).
    #[pyo3(signature = (name_pattern=None, kind=None, file_path=None, qualified_name=None, limit=0))]
    #[allow(clippy::type_complexity)]
    fn search_symbols(
        &self,
        py: Python<'_>,
        name_pattern: Option<&str>,
        kind: Option<&str>,
        file_path: Option<&str>,
        qualified_name: Option<&str>,
        limit: usize,
    ) -> PyResult<Vec<(String, String, String, String, i64, i64, i64, String, String, String, String)>> {
        let np = name_pattern.map(str::to_owned);
        let k = kind.map(str::to_owned);
        let fp = file_path.map(str::to_owned);
        let qn = qualified_name.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let mut clauses = Vec::new();
            let mut binds: Vec<Value> = Vec::new();
            if let Some(ref pat) = np {
                if pat.contains('*') || pat.contains('?') {
                    clauses.push("name GLOB ?");
                    binds.push(Value::String(pat.clone()));
                } else {
                    clauses.push("name = ?");
                    binds.push(Value::String(pat.clone()));
                }
            }
            if let Some(ref kind_str) = k {
                clauses.push("kind = ?");
                binds.push(Value::String(kind_str.clone()));
            }
            if let Some(ref path) = fp {
                let fid = inner.dict.lookup_id(path);
                if fid < 0 { return Ok(Vec::new()); }
                clauses.push("file_path = ?");
                binds.push(Value::Integer(fid));
            }
            let mut sql = "SELECT name, qualified_name, kind, file_path, line, end_line, depth, parent, signature, returns, decorators, module_qualified_name FROM search_symbol".to_owned();
            if !clauses.is_empty() {
                sql.push_str(" WHERE ");
                sql.push_str(&clauses.join(" AND "));
            }
            let qn_prefix = qn.as_ref().map(|q| format!("{q}."));
            let qn_id = qn.as_ref().map(|q| inner.dict.lookup_id(q));

            let conn = inner.conn()?;
            let mut stmt = conn.prepare(&sql).map_err(|e| e.to_string())?;
            for (i, b) in binds.into_iter().enumerate() {
                stmt.bind((i + 1, b)).map_err(|e| e.to_string())?;
            }
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let local_qn: String = stmt.read(1).map_err(|e| e.to_string())?;
                let mqn_id: i64 = stmt.read(11).map_err(|e| e.to_string())?;
                if let Some(ref wanted_qn) = qn {
                    let mqn_text = inner.dict.text_of(mqn_id);
                    let matched = local_qn == *wanted_qn
                        || qn_id == Some(mqn_id)
                        || mqn_text.starts_with(qn_prefix.as_deref().unwrap_or(""));
                    if !matched {
                        continue;
                    }
                }
                let fp_id: i64 = stmt.read(3).map_err(|e| e.to_string())?;
                let parent_id: i64 = stmt.read(7).map_err(|e| e.to_string())?;
                out.push((
                    stmt.read::<String, _>(0).map_err(|e| e.to_string())?,
                    local_qn,
                    stmt.read::<String, _>(2).map_err(|e| e.to_string())?,
                    inner.dict.text_of(fp_id).to_owned(),
                    stmt.read::<i64, _>(4).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(5).map_err(|e| e.to_string())?,
                    stmt.read::<i64, _>(6).map_err(|e| e.to_string())?,
                    inner.dict.text_of(parent_id).to_owned(),
                    stmt.read::<String, _>(8).map_err(|e| e.to_string())?,
                    stmt.read::<String, _>(9).map_err(|e| e.to_string())?,
                    stmt.read::<String, _>(10).map_err(|e| e.to_string())?,
                ));
            }
            out.sort_by(|a, b| (&a.0, &a.3, a.4).cmp(&(&b.0, &b.3, b.4)));
            if limit > 0 && out.len() > limit {
                out.truncate(limit);
            }
            Ok(out)
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (file_path, local_qn, name=None))]
    fn lookup_search_symbol_mqn(
        &self,
        py: Python<'_>,
        file_path: &str,
        local_qn: &str,
        name: Option<&str>,
    ) -> PyResult<Vec<String>> {
        let fp = file_path.to_owned();
        let lqn = local_qn.to_owned();
        let nm = name.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let fid = inner.dict.lookup_id(&fp);
            if fid < 0 { return Ok(Vec::new()); }
            let sql = if nm.is_some() {
                "SELECT module_qualified_name FROM search_symbol WHERE file_path = ? AND qualified_name = ? AND name = ?"
            } else {
                "SELECT module_qualified_name FROM search_symbol WHERE file_path = ? AND qualified_name = ?"
            };
            let conn = inner.conn()?;
            let mut stmt = conn.prepare(sql).map_err(|e| e.to_string())?;
            stmt.bind((1, fid)).map_err(|e| e.to_string())?;
            stmt.bind((2, lqn.as_str())).map_err(|e| e.to_string())?;
            if let Some(ref n) = nm {
                stmt.bind((3, n.as_str())).map_err(|e| e.to_string())?;
            }
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push(inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned());
            }
            Ok(out)
        })
        .map_err(runtime_err)
    }

    fn all_search_symbol_local_names(&self, py: Python<'_>) -> PyResult<Vec<(String, String, String)>> {
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.ensure_dict()?;
            let conn = inner.conn()?;
            let mut stmt = conn
                .prepare("SELECT file_path, module_qualified_name, qualified_name FROM search_symbol")
                .map_err(|e| e.to_string())?;
            let mut out = Vec::new();
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push((
                    inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                    inner.dict.text_of(stmt.read(1).map_err(|e| e.to_string())?).to_owned(),
                    stmt.read::<String, _>(2).map_err(|e| e.to_string())?,
                ));
            }
            Ok(out)
        })
        .map_err(runtime_err)
    }

    // -----------------------------------------------------------------------
    // Native Graph Algorithms exposed to Python
    // -----------------------------------------------------------------------

    #[pyo3(signature = (entry_point_decorators, entry_point_names, entry_point_prefixes, entry_point_qns, excluded_files, exclude_paths, exclude_segments, include_transitive, namespace=None))]
    #[allow(clippy::too_many_arguments, clippy::type_complexity)]
    fn dead_code_unified(
        &self,
        py: Python<'_>,
        entry_point_decorators: Vec<String>,
        entry_point_names: Vec<String>,
        entry_point_prefixes: Vec<String>,
        entry_point_qns: Vec<String>,
        excluded_files: Vec<String>,
        exclude_paths: Vec<String>,
        exclude_segments: Vec<String>,
        include_transitive: bool,
        namespace: Option<&str>,
    ) -> PyResult<(
        Vec<(String, String, String, String, i64, i64, String, Vec<String>)>,
        Vec<(String, String, i64, bool, bool)>,
    )> {
        let ns = namespace.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.dead_code_unified_native(
                &entry_point_decorators,
                &entry_point_names,
                &entry_point_prefixes,
                &entry_point_qns,
                &excluded_files,
                &exclude_paths,
                &exclude_segments,
                include_transitive,
                ns.as_deref(),
            )
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (entry_point_decorators, entry_point_names, entry_point_prefixes, entry_point_qns, namespace=None))]
    fn entry_point_qualified_names(
        &self,
        py: Python<'_>,
        entry_point_decorators: Vec<String>,
        entry_point_names: Vec<String>,
        entry_point_prefixes: Vec<String>,
        entry_point_qns: Vec<String>,
        namespace: Option<&str>,
    ) -> PyResult<Vec<String>> {
        let ns = namespace.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.entry_point_qns_native(
                &entry_point_decorators,
                &entry_point_names,
                &entry_point_prefixes,
                &entry_point_qns,
                ns.as_deref(),
            )
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (symbol_qn, max_depth=None))]
    fn transitive_callers(&self, py: Python<'_>, symbol_qn: &str, max_depth: Option<usize>) -> PyResult<Vec<String>> {
        let qn = symbol_qn.to_owned();
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.transitive_callers_native(&qn, max_depth)
        })
        .map_err(runtime_err)
    }

    fn transitive_callees(&self, py: Python<'_>, symbol_qn: &str) -> PyResult<Vec<String>> {
        let qn = symbol_qn.to_owned();
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.transitive_callees_native(&qn)
        })
        .map_err(runtime_err)
    }

    fn impact_closure(&self, py: Python<'_>, changed_qns: Vec<String>, max_depth: usize) -> PyResult<Vec<(String, String)>> {
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.impact_closure_native(&changed_qns, max_depth)
        })
        .map_err(runtime_err)
    }

    #[allow(clippy::type_complexity)]
    fn impact_with_selectors(
        &self,
        py: Python<'_>,
        changed_ns_mqns: Vec<(String, String)>,
        max_depth: usize,
    ) -> PyResult<Vec<(String, String, String, String, String)>> {
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.impact_with_selectors_native(&changed_ns_mqns, max_depth)
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (func_qn=None))]
    fn unreachable_blocks(&self, py: Python<'_>, func_qn: Option<&str>) -> PyResult<Vec<(String, String, i64, bool, bool)>> {
        let fq = func_qn.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.unreachable_blocks_native(fq.as_deref())
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (initial_deletes, namespace=None))]
    #[allow(clippy::type_complexity)]
    fn cascade_dead(
        &self,
        py: Python<'_>,
        initial_deletes: Vec<String>,
        namespace: Option<&str>,
    ) -> PyResult<Vec<(String, String, String, String, i64, i64, String)>> {
        let ns = namespace.map(str::to_owned);
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.cascade_dead_native(&initial_deletes, ns.as_deref())
        })
        .map_err(runtime_err)
    }

    #[allow(clippy::type_complexity)]
    fn cascade_step(
        &self,
        py: Python<'_>,
        deleted_qns: Vec<String>,
        namespace: &str,
    ) -> PyResult<Vec<(String, String, String, String, i64)>> {
        let ns = namespace.to_owned();
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.cascade_step_native(&deleted_qns, &ns)
        })
        .map_err(runtime_err)
    }

    #[pyo3(signature = (exclude_qns=None))]
    #[allow(clippy::type_complexity)]
    fn unreferenced_symbols(
        &self,
        py: Python<'_>,
        exclude_qns: Option<Vec<String>>,
    ) -> PyResult<Vec<(String, String, String, String, i64, i64, String)>> {
        py.detach(|| {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            inner.unreferenced_symbols_native(exclude_qns.as_deref())
        })
        .map_err(runtime_err)
    }
}

// ---------------------------------------------------------------------------
// Generic relation insertion helper for `put_relations`
// ---------------------------------------------------------------------------

fn str_cell(dv: &DValue) -> &str {
    match dv {
        DValue::Str(s) => s.as_str(),
        _ => "",
    }
}

fn int_cell(dv: &DValue) -> i64 {
    match dv {
        DValue::Int(i) => *i,
        DValue::Bool(b) => i64::from(*b),
        _ => 0,
    }
}

fn intern_cell(dict: &mut Dictionary, dv: &DValue, pending: &mut Vec<(i64, String)>) -> Result<i64, String> {
    match dv {
        DValue::Str(s) => Ok(dict.intern(s, pending)),
        other => Err(format!("TYPE:expected str in interned column, got {other:?}")),
    }
}

fn check_arity(rel: &str, r: &[DValue], min_cols: usize) -> Result<(), String> {
    if r.len() < min_cols {
        return Err(format!("relation {rel:?} expects at least {min_cols} columns, got {}", r.len()));
    }
    Ok(())
}

fn put_relation_rows(
    inner: &mut FactDbInner,
    rel: &str,
    rows: &[Vec<DValue>],
    new_interns: &mut Vec<(i64, String)>,
) -> Result<(), String> {
    let FactDbInner { conn, dict, .. } = inner;
    let conn = conn.as_ref().ok_or("FactDb connection is closed")?;

    match rel {
        "symbol" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO symbol (qualified_name, file_path, name, kind, line, end_line, parent) VALUES (?,?,?,?,?,?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 7)?;
                let qn = intern_cell(dict, &r[0], new_interns)?;
                let fp = intern_cell(dict, &r[1], new_interns)?;
                let p = intern_cell(dict, &r[6], new_interns)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, qn)).map_err(|e| e.to_string())?;
                stmt.bind((2, fp)).map_err(|e| e.to_string())?;
                stmt.bind((3, str_cell(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, str_cell(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, int_cell(&r[4]))).map_err(|e| e.to_string())?;
                stmt.bind((6, int_cell(&r[5]))).map_err(|e| e.to_string())?;
                stmt.bind((7, p)).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "search_symbol" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO search_symbol (file_path, module_qualified_name, name, qualified_name, kind, line, end_line, depth, parent, signature, returns, decorators) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 12)?;
                let fp = intern_cell(dict, &r[0], new_interns)?;
                let mqn = intern_cell(dict, &r[1], new_interns)?;
                let p = intern_cell(dict, &r[8], new_interns)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, mqn)).map_err(|e| e.to_string())?;
                stmt.bind((3, str_cell(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, str_cell(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, str_cell(&r[4]))).map_err(|e| e.to_string())?;
                stmt.bind((6, int_cell(&r[5]))).map_err(|e| e.to_string())?;
                stmt.bind((7, int_cell(&r[6]))).map_err(|e| e.to_string())?;
                stmt.bind((8, int_cell(&r[7]))).map_err(|e| e.to_string())?;
                stmt.bind((9, p)).map_err(|e| e.to_string())?;
                stmt.bind((10, str_cell(&r[9]))).map_err(|e| e.to_string())?;
                stmt.bind((11, str_cell(&r[10]))).map_err(|e| e.to_string())?;
                stmt.bind((12, str_cell(&r[11]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "call" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO call (caller_qn, callee_qn, file_path, line, col, func_qn, block_id) VALUES (?,?,?,?,?,?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 7)?;
                let c1 = intern_cell(dict, &r[0], new_interns)?;
                let c2 = intern_cell(dict, &r[1], new_interns)?;
                let fp = intern_cell(dict, &r[2], new_interns)?;
                let fq = intern_cell(dict, &r[5], new_interns)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, c1)).map_err(|e| e.to_string())?;
                stmt.bind((2, c2)).map_err(|e| e.to_string())?;
                stmt.bind((3, fp)).map_err(|e| e.to_string())?;
                stmt.bind((4, int_cell(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, int_cell(&r[4]))).map_err(|e| e.to_string())?;
                stmt.bind((6, fq)).map_err(|e| e.to_string())?;
                stmt.bind((7, int_cell(&r[6]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "reference" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO reference (symbol_qn, file_path, line, col, ref_kind, func_qn, block_id, is_def_site) VALUES (?,?,?,?,?,?,?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 7)?;
                let sq = intern_cell(dict, &r[0], new_interns)?;
                let fp = intern_cell(dict, &r[1], new_interns)?;
                let fq = intern_cell(dict, &r[5], new_interns)?;
                let is_def = if r.len() > 7 { int_cell(&r[7]) } else { 0 };
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, sq)).map_err(|e| e.to_string())?;
                stmt.bind((2, fp)).map_err(|e| e.to_string())?;
                stmt.bind((3, int_cell(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, int_cell(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, str_cell(&r[4]))).map_err(|e| e.to_string())?;
                stmt.bind((6, fq)).map_err(|e| e.to_string())?;
                stmt.bind((7, int_cell(&r[6]))).map_err(|e| e.to_string())?;
                stmt.bind((8, is_def)).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "trace_flow" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO trace_flow (source_var, sink_var, label, file_path, func_qn, source_line, sink_line) VALUES (?,?,?,?,?,?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 7)?;
                let fp = intern_cell(dict, &r[3], new_interns)?;
                let fq = intern_cell(dict, &r[4], new_interns)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, str_cell(&r[0]))).map_err(|e| e.to_string())?;
                stmt.bind((2, str_cell(&r[1]))).map_err(|e| e.to_string())?;
                stmt.bind((3, str_cell(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, fp)).map_err(|e| e.to_string())?;
                stmt.bind((5, fq)).map_err(|e| e.to_string())?;
                stmt.bind((6, int_cell(&r[5]))).map_err(|e| e.to_string())?;
                stmt.bind((7, int_cell(&r[6]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "type_binding" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO type_binding (symbol_qn, file_path, line, binding_kind, type_str) VALUES (?,?,?,?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 5)?;
                let sq = intern_cell(dict, &r[0], new_interns)?;
                let fp = intern_cell(dict, &r[1], new_interns)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, sq)).map_err(|e| e.to_string())?;
                stmt.bind((2, fp)).map_err(|e| e.to_string())?;
                stmt.bind((3, int_cell(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, str_cell(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, str_cell(&r[4]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "import" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO import (importing_file, imported_module, imported_name, line, alias) VALUES (?,?,?,?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 5)?;
                let fp = intern_cell(dict, &r[0], new_interns)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, str_cell(&r[1]))).map_err(|e| e.to_string())?;
                stmt.bind((3, str_cell(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, int_cell(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, str_cell(&r[4]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "cfg_edge" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO cfg_edge (file_path, func_qn, from_block, to_block, edge_kind, from_line, to_line) VALUES (?,?,?,?,?,?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 7)?;
                let fp = intern_cell(dict, &r[0], new_interns)?;
                let fq = intern_cell(dict, &r[1], new_interns)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, fq)).map_err(|e| e.to_string())?;
                stmt.bind((3, int_cell(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, int_cell(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, str_cell(&r[4]))).map_err(|e| e.to_string())?;
                stmt.bind((6, int_cell(&r[5]))).map_err(|e| e.to_string())?;
                stmt.bind((7, int_cell(&r[6]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "flow_blob" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO flow_blob (file_path, payload) VALUES (?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 2)?;
                let fp = intern_cell(dict, &r[0], new_interns)?;
                let bytes = match &r[1] { DValue::Bytes(b) => b.as_slice(), _ => &[] };
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, bytes)).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "def_use" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO def_use (file_path, func_qn, var_name, kind, def_block, use_block, def_line, def_col, use_line, use_col) VALUES (?,?,?,?,?,?,?,?,?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 10)?;
                let fp = intern_cell(dict, &r[0], new_interns)?;
                let fq = intern_cell(dict, &r[1], new_interns)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, fq)).map_err(|e| e.to_string())?;
                stmt.bind((3, str_cell(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, str_cell(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, int_cell(&r[4]))).map_err(|e| e.to_string())?;
                stmt.bind((6, int_cell(&r[5]))).map_err(|e| e.to_string())?;
                stmt.bind((7, int_cell(&r[6]))).map_err(|e| e.to_string())?;
                stmt.bind((8, int_cell(&r[7]))).map_err(|e| e.to_string())?;
                stmt.bind((9, int_cell(&r[8]))).map_err(|e| e.to_string())?;
                stmt.bind((10, int_cell(&r[9]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "method_call" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO method_call (file_path, func_qn, receiver, method, block_id, line) VALUES (?,?,?,?,?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 6)?;
                let fp = intern_cell(dict, &r[0], new_interns)?;
                let fq = intern_cell(dict, &r[1], new_interns)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, fq)).map_err(|e| e.to_string())?;
                stmt.bind((3, str_cell(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, str_cell(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, int_cell(&r[4]))).map_err(|e| e.to_string())?;
                stmt.bind((6, int_cell(&r[5]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "cfg_block" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO cfg_block (file_path, func_qn, block_id, is_entry, is_exit) VALUES (?,?,?,?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 5)?;
                let fp = intern_cell(dict, &r[0], new_interns)?;
                let fq = intern_cell(dict, &r[1], new_interns)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, fq)).map_err(|e| e.to_string())?;
                stmt.bind((3, int_cell(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, int_cell(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, int_cell(&r[4]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "decorator_on" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO decorator_on (symbol_qn, decorator, file_path) VALUES (?,?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 3)?;
                let sq = intern_cell(dict, &r[0], new_interns)?;
                let fp = intern_cell(dict, &r[2], new_interns)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, sq)).map_err(|e| e.to_string())?;
                stmt.bind((2, str_cell(&r[1]))).map_err(|e| e.to_string())?;
                stmt.bind((3, fp)).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "source_loc" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO source_loc (file_path, loc_kind, loc_id, line, col, end_line, rel_line) VALUES (?,?,?,?,?,?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 7)?;
                let fp = intern_cell(dict, &r[0], new_interns)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, str_cell(&r[1]))).map_err(|e| e.to_string())?;
                stmt.bind((3, str_cell(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, int_cell(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, int_cell(&r[4]))).map_err(|e| e.to_string())?;
                stmt.bind((6, int_cell(&r[5]))).map_err(|e| e.to_string())?;
                stmt.bind((7, int_cell(&r[6]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "func_summary" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO func_summary (func_qn, param_name, file_path, flows_to_return, flows_to_sink, sink_label) VALUES (?,?,?,?,?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 6)?;
                let fq = intern_cell(dict, &r[0], new_interns)?;
                let fp = intern_cell(dict, &r[2], new_interns)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fq)).map_err(|e| e.to_string())?;
                stmt.bind((2, str_cell(&r[1]))).map_err(|e| e.to_string())?;
                stmt.bind((3, fp)).map_err(|e| e.to_string())?;
                stmt.bind((4, int_cell(&r[3]))).map_err(|e| e.to_string())?;
                stmt.bind((5, int_cell(&r[4]))).map_err(|e| e.to_string())?;
                stmt.bind((6, str_cell(&r[5]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "entry_point_decorator" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO entry_point_decorator (decorator) VALUES (?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 1)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, str_cell(&r[0]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "entry_point_name" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO entry_point_name (name) VALUES (?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 1)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, str_cell(&r[0]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "entry_point_prefix" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO entry_point_prefix (prefix) VALUES (?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 1)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, str_cell(&r[0]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "exported_symbol" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO exported_symbol (file_path, qualified_name) VALUES (?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 2)?;
                let fp = intern_cell(dict, &r[0], new_interns)?;
                let qn = intern_cell(dict, &r[1], new_interns)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, qn)).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "file_namespace" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO file_namespace (file_path, namespace) VALUES (?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 2)?;
                let fp = intern_cell(dict, &r[0], new_interns)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, str_cell(&r[1]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "noncall_private_member_ref" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO noncall_private_member_ref (file_path, func_qn, block_id, member_name) VALUES (?,?,?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 4)?;
                let fp = intern_cell(dict, &r[0], new_interns)?;
                let fq = intern_cell(dict, &r[1], new_interns)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, fq)).map_err(|e| e.to_string())?;
                stmt.bind((3, int_cell(&r[2]))).map_err(|e| e.to_string())?;
                stmt.bind((4, str_cell(&r[3]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        "reachable_block" => {
            let mut stmt = conn.prepare("INSERT OR REPLACE INTO reachable_block (file_path, func_qn, block_id) VALUES (?,?,?)").map_err(|e| e.to_string())?;
            for r in rows {
                check_arity(rel, r, 3)?;
                let fp = intern_cell(dict, &r[0], new_interns)?;
                let fq = intern_cell(dict, &r[1], new_interns)?;
                stmt.reset().map_err(|e| e.to_string())?;
                stmt.bind((1, fp)).map_err(|e| e.to_string())?;
                stmt.bind((2, fq)).map_err(|e| e.to_string())?;
                stmt.bind((3, int_cell(&r[2]))).map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
            }
        }
        // Silently ignore obsolete mirror tables if a caller still sends them
        "call_by_callee" | "call_by_file" | "ref_by_block" | "module_level_ref" => {}
        other => {
            return Err(format!("unknown relation {other:?}"));
        }
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// Pure-Rust NativeFactDb facade (for standalone CLI / MCP / editor-server)
// ---------------------------------------------------------------------------

/// Compute a language-appropriate module name for a project-relative file path.
fn module_name_for_rel_path(rel_path: &str, ext: &str) -> String {
    let mut s = rel_path.replace('\\', "/");
    if let Some(stripped) = s.strip_prefix("src/") {
        s = stripped.to_string();
    }
    let suffix = format!(".{ext}");
    if let Some(stripped) = s.strip_suffix(&suffix) {
        s = stripped.to_string();
    }
    if ext == "py" {
        if let Some(stripped) = s.strip_suffix("/__init__") {
            s = stripped.to_string();
        } else if s == "__init__" {
            return String::new();
        }
        s.replace('/', ".")
    } else if ext == "rs" {
        if let Some(stripped) = s.strip_suffix("/mod") {
            s = stripped.to_string();
        }
        s.replace('/', "::")
    } else {
        s
    }
}

fn config_lang_for_ext(ext: &str) -> &'static str {
    match ext {
        "py" | "pyi" => "python",
        "ts" | "tsx" | "js" | "jsx" | "mjs" | "cjs" => "typescript",
        "rs" => "rust",
        "html" | "htm" => "html",
        "css" => "css",
        "sql" => "sql",
        "jinja" | "jinja2" | "j2" => "jinja2",
        _ => "python",
    }
}

/// Identifies a database built by this binary and the form of its revision
/// records (`file_revision` rows with origin `native`). Change the suffix when
/// that form changes.
const NATIVE_BUILDER: &str = concat!("emend-native-", env!("CARGO_PKG_VERSION"), "-r1");

/// `(size, modification time in nanoseconds)` of a file.
fn file_stat(path: &Path) -> Option<(u64, i64)> {
    let meta = std::fs::metadata(path).ok()?;
    let mtime = meta
        .modified()
        .ok()?
        .duration_since(std::time::UNIX_EPOCH)
        .ok()?
        .as_nanos();
    Some((meta.len(), i64::try_from(mtime).ok()?))
}

/// `"<size>:<hash>"` of a file's bytes, for deciding whether a cached
/// database still matches it. Not a cryptographic digest and not comparable
/// with the Python store's hashes.
fn native_content_hash(bytes: &[u8]) -> String {
    use std::hash::Hasher;
    let mut hasher = std::collections::hash_map::DefaultHasher::new();
    hasher.write(bytes);
    format!("{}:{:016x}", bytes.len(), hasher.finish())
}

/// Remove a SQLite database file and the logs SQLite keeps beside it.
fn remove_sqlite_files(db: &Path) {
    let _ = std::fs::remove_file(db);
    for suffix in ["-wal", "-shm", "-journal"] {
        let _ = std::fs::remove_file(format!("{}{suffix}", db.display()));
    }
}

/// Make the finished, self-contained database `built` the published one.
///
/// Publication is serialised with the Python store through the same
/// `facts.lock` it uses (an immediate transaction on that SQLite file).
fn publish_facts_file(built: &Path, published: &Path) -> Result<(), String> {
    let lock_path = published.with_file_name("facts.lock");
    let lock = Connection::open(&lock_path).map_err(|e| format!("{}: {e}", lock_path.display()))?;
    lock.execute("PRAGMA busy_timeout = 120000; BEGIN IMMEDIATE;")
        .map_err(|e| format!("cannot lock {}: {e}", lock_path.display()))?;
    // Logs left beside the published name belong to the file being replaced.
    // Remove them first: a log that outlives its database would be applied
    // to the new one.
    for suffix in ["-wal", "-shm", "-journal"] {
        let _ = std::fs::remove_file(format!("{}{suffix}", published.display()));
    }
    let renamed = std::fs::rename(built, published)
        .map_err(|e| format!("cannot publish {}: {e}", published.display()));
    let _ = lock.execute("ROLLBACK");
    renamed
}

/// Pure-Rust handle to emend's SQLite fact graph (`facts.db` or `:memory:`).
pub struct NativeFactDb {
    inner: FactDbInner,
}

impl NativeFactDb {
    /// Open or create a fact database at `path` (or `None` for in-memory).
    pub fn open(path: Option<&str>, read_only: bool) -> Result<Self, String> {
        let init = !read_only;
        let inner = FactDbInner::open(path, read_only, init, init, 30_000)?;
        Ok(Self { inner })
    }

    /// Build a fact database for `project_root` from `files` and return it
    /// with the number of files indexed.
    ///
    /// With a `db_path` the database is built in a temporary sibling and
    /// renamed into place, so `db_path` is never written while another
    /// process may be reading it: readers keep the complete previous file
    /// until the complete new one replaces it. The returned handle is
    /// read-only. Without a path the database is in memory.
    pub fn build_from_project(
        db_path: Option<&str>,
        project_root: &Path,
        files: &[String],
    ) -> Result<(Self, usize), String> {
        let Some(final_path) = db_path.filter(|p| !p.is_empty()).map(Path::new) else {
            let mut db = Self::open(None, false)?;
            let indexed = db.rebuild_files(project_root, files)?;
            return Ok((db, indexed));
        };
        let dir = final_path
            .parent()
            .filter(|d| !d.as_os_str().is_empty())
            .unwrap_or_else(|| Path::new("."));
        static TMP_COUNTER: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        let seq = TMP_COUNTER.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        std::fs::create_dir_all(dir).map_err(|e| format!("{}: {e}", dir.display()))?;
        let tmp = dir.join(format!("native-build-{}-{seq}.facts.db", std::process::id()));
        remove_sqlite_files(&tmp);
        let built = (|| -> Result<usize, String> {
            let mut db = Self::open(tmp.to_str(), false)?;
            let indexed = db.rebuild_files(project_root, files)?;
            // Fold the log into the file: after the rename the file alone
            // must be the whole database.
            db.inner
                .conn()?
                .execute("PRAGMA wal_checkpoint(TRUNCATE); PRAGMA journal_mode = DELETE;")
                .map_err(|e| e.to_string())?;
            drop(db);
            publish_facts_file(&tmp, final_path)?;
            Ok(indexed)
        })();
        remove_sqlite_files(&tmp);
        let indexed = built?;
        Ok((Self::open(final_path.to_str(), true)?, indexed))
    }

    /// The fact database for `project_root`, guaranteed to describe the
    /// source files as they are now: the published `facts.db` is used only if
    /// its recorded revisions match the files on disk, and is rebuilt (to a
    /// temporary file, then renamed into place) otherwise.
    pub fn open_or_build(project_root: &Path) -> Result<Self, String> {
        let cache_dir = crate::store::cache_dir_for(project_root);
        let facts_path = cache_dir.join("facts.db");
        let files = crate::store::collect_source_files_rs(project_root);
        if facts_path.exists() {
            if let Ok(mut db) = Self::open(facts_path.to_str(), true) {
                if db.is_fresh_for(&files).unwrap_or(false) {
                    return Ok(db);
                }
            }
        }
        let (db, _) = Self::build_from_project(facts_path.to_str(), project_root, &files)?;
        Ok(db)
    }

    /// Whether this database was built by this binary from exactly `files`
    /// as they are on disk now.
    ///
    /// A database published by the Python package records its revisions in
    /// another form and is not recognised here; it is rebuilt rather than
    /// trusted.
    fn is_fresh_for(&mut self, files: &[String]) -> Result<bool, String> {
        let conn = self.inner.conn()?;
        let mut builder = None;
        {
            let mut stmt = conn
                .prepare("SELECT value FROM facts_meta WHERE key = 'native_builder'")
                .map_err(|e| e.to_string())?;
            if let State::Row = stmt.next().map_err(|e| e.to_string())? {
                builder = Some(stmt.read::<String, _>(0).map_err(|e| e.to_string())?);
            }
        }
        if builder.as_deref() != Some(NATIVE_BUILDER) {
            return Ok(false);
        }
        let mut recorded: FxHashMap<String, (String, i64)> = FxHashMap::default();
        {
            let mut stmt = conn
                .prepare("SELECT file_path, content_hash, version FROM file_revision")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                recorded.insert(
                    stmt.read::<String, _>(0).map_err(|e| e.to_string())?,
                    (
                        stmt.read::<String, _>(1).map_err(|e| e.to_string())?,
                        stmt.read::<i64, _>(2).map_err(|e| e.to_string())?,
                    ),
                );
            }
        }
        if recorded.len() != files.len() {
            return Ok(false);
        }
        for file in files {
            let Some((hash, mtime)) = recorded.get(file) else {
                return Ok(false);
            };
            // Same size and modification time: taken as unchanged. Otherwise
            // the content decides.
            if let Some((size, now)) = file_stat(Path::new(file)) {
                if now == *mtime && hash.starts_with(&format!("{size}:")) {
                    continue;
                }
            }
            match std::fs::read(file) {
                Ok(bytes) if native_content_hash(&bytes) == *hash => {}
                // Unreadable when the facts were built and still unreadable.
                Err(_) if hash.is_empty() => {}
                _ => return Ok(false),
            }
        }
        Ok(true)
    }

    /// Parallel Rust extraction + linking + bulk SQLite insertion of `files`.
    pub fn rebuild_files(
        &mut self,
        project_root: &Path,
        files: &[String],
    ) -> Result<usize, String> {
        self.inner.ensure_writable()?;
        let root_str = project_root.to_string_lossy().to_string();
        let mut work: Vec<(String, String, String, &'static str, String)> =
            Vec::with_capacity(files.len());
        let mut inventory: Vec<(String, String, String)> = Vec::with_capacity(files.len());

        for f in files {
            let p = Path::new(f);
            let ext = p
                .extension()
                .and_then(|e| e.to_str())
                .unwrap_or("py")
                .to_lowercase();
            let lang = config_lang_for_ext(&ext);
            let rel = p
                .strip_prefix(project_root)
                .map(|r| r.to_string_lossy().replace('\\', "/"))
                .unwrap_or_else(|_| f.replace('\\', "/"));
            let mod_name = module_name_for_rel_path(&rel, &ext);
            inventory.push((rel.clone(), lang.to_string(), mod_name.clone()));
            work.push((f.clone(), rel, mod_name, lang, ext));
        }

        let catalog = ModuleCatalog::from_inventory(&inventory);

        // What the facts will be built from, recorded before extraction: a
        // file edited while this runs then differs from its record, and the
        // next `open_or_build` rebuilds.
        let revisions: Vec<(String, String, i64)> = files
            .par_iter()
            .map(|f| {
                let path = Path::new(f);
                let mtime = file_stat(path).map_or(-1, |(_, mtime)| mtime);
                let hash = std::fs::read(path)
                    .map(|bytes| native_content_hash(&bytes))
                    .unwrap_or_default();
                (f.clone(), hash, mtime)
            })
            .collect();

        self.inner
            .conn()?
            .execute("PRAGMA synchronous = OFF; PRAGMA journal_mode = MEMORY;")
            .map_err(|e| e.to_string())?;
        self.inner
            .conn()?
            .execute(DROP_INDEXES)
            .map_err(|e| e.to_string())?;
        self.inner.ensure_dict()?;
        self.inner
            .conn()?
            .execute("BEGIN IMMEDIATE")
            .map_err(|e| e.to_string())?;

        let mut new_interns: Vec<(i64, String)> = Vec::new();
        let mut indexed = 0usize;
        let res: Result<(), String> = (|| {
            // Clear existing fact tables for clean rebuild.
            {
                let conn = self.inner.conn()?;
                for tbl in &[
                    "symbol",
                    "search_symbol",
                    "call",
                    "reference",
                    "trace_flow",
                    "type_binding",
                    "import",
                    "cfg_edge",
                    "cfg_block",
                    "def_use",
                    "method_call",
                    "decorator_on",
                    "source_loc",
                    "flow_blob",
                    "func_summary",
                    "exported_symbol",
                    "file_namespace",
                    "noncall_private_member_ref",
                    "reachable_block",
                ] {
                    let _ = conn.execute(format!("DELETE FROM {tbl}"));
                }
            }
            {
                let FactDbInner { conn, dict, .. } = &mut self.inner;
                let conn = conn.as_ref().ok_or("FactDb connection is closed")?;
                let mut inserter = BatchInserter::prepare(conn)?;

                for chunk in work.chunks(64) {
                    let batches: Vec<Option<FactBatch>> = chunk
                        .par_iter()
                        .map(|(abs_path, rel_path, mod_name, lang, ext)| {
                            let content = match std::fs::read_to_string(abs_path) {
                                Ok(c) => c,
                                Err(_) => return Ok(None),
                            };
                            let mut batch = fact_rows::extract_batch(
                                &content,
                                ext,
                                abs_path,
                                rel_path,
                                mod_name,
                                lang,
                                crate::scope::config_toml_for_ext(ext),
                                &root_str,
                                &root_str,
                            )?;
                            link_batch_in_place(&mut batch, rel_path, mod_name, lang, &catalog);
                            Ok(Some(batch))
                        })
                        .collect::<Result<Vec<_>, String>>()?;

                    for b_opt in batches {
                        if let Some(batch) = b_opt {
                            inserter.insert_batch(&batch, dict, &mut new_interns)?;
                            indexed += 1;
                        }
                    }
                }
            }
            self.inner.flush_intern(&new_interns)?;
            {
                let conn = self.inner.conn()?;
                conn.execute("DELETE FROM file_revision; DELETE FROM facts_meta;")
                    .map_err(|e| e.to_string())?;
                let mut stmt = conn
                    .prepare(
                        "INSERT INTO file_revision \
                         (file_path, content_hash, language, module_name, origin, version) \
                         VALUES (?, ?, ?, ?, 'native', ?)",
                    )
                    .map_err(|e| e.to_string())?;
                for ((path, hash, mtime), (_, lang, module)) in revisions.iter().zip(&inventory) {
                    stmt.reset().map_err(|e| e.to_string())?;
                    stmt.bind((1, path.as_str())).map_err(|e| e.to_string())?;
                    stmt.bind((2, hash.as_str())).map_err(|e| e.to_string())?;
                    stmt.bind((3, lang.as_str())).map_err(|e| e.to_string())?;
                    stmt.bind((4, module.as_str())).map_err(|e| e.to_string())?;
                    stmt.bind((5, *mtime)).map_err(|e| e.to_string())?;
                    while let State::Row = stmt.next().map_err(|e| e.to_string())? {}
                }
                // Only `native_builder` and `project_root`: without the
                // Python store's `schema_version` / `snapshot_id` that store
                // does not mistake this file for one of its own snapshots.
                let mut meta = conn
                    .prepare("INSERT INTO facts_meta (key, value) VALUES (?, ?)")
                    .map_err(|e| e.to_string())?;
                for (key, value) in [("native_builder", NATIVE_BUILDER), ("project_root", root_str.as_str())] {
                    meta.reset().map_err(|e| e.to_string())?;
                    meta.bind((1, key)).map_err(|e| e.to_string())?;
                    meta.bind((2, value)).map_err(|e| e.to_string())?;
                    while let State::Row = meta.next().map_err(|e| e.to_string())? {}
                }
            }
            Ok(())
        })();

        let finish = self.inner.finish_tx(res, &new_interns);
        let idx_res = match finish {
            Ok(()) => self
                .inner
                .conn()
                .and_then(|c| c.execute(SCHEMA_INDEXES).map_err(|e| e.to_string())),
            Err(e) => Err(e),
        };
        if let Ok(conn) = self.inner.conn() {
            let _ = conn.execute("PRAGMA journal_mode = WAL; PRAGMA synchronous = NORMAL;");
        }
        idx_res?;
        Ok(indexed)
    }

    pub fn symbol_count(&mut self) -> Result<i64, String> {
        let conn = self.inner.conn()?;
        let mut stmt = conn
            .prepare("SELECT COUNT(*) FROM symbol")
            .map_err(|e| e.to_string())?;
        if let State::Row = stmt.next().map_err(|e| e.to_string())? {
            return stmt.read::<i64, _>(0).map_err(|e| e.to_string());
        }
        Ok(0)
    }

    pub fn run_datalog(
        &mut self,
        query: &str,
        params: &FxHashMap<String, DValue>,
    ) -> Result<datalog::QueryResult, String> {
        datalog::run_datalog(&mut self.inner, query, params, true, true)
    }

    /// Query symbols: `(file_path, name, qualified_name, kind, line, end_line, parent)`.
    #[allow(clippy::type_complexity)]
    pub fn symbols(
        &mut self,
        name: Option<&str>,
        kind: Option<&str>,
        file_path: Option<&str>,
    ) -> Result<Vec<(String, String, String, String, i64, i64, String)>, String> {
        self.inner.ensure_dict()?;
        let mut clauses = Vec::new();
        let mut binds: Vec<Value> = Vec::new();
        if let Some(n) = name {
            clauses.push("name = ?");
            binds.push(Value::String(n.to_owned()));
        }
        if let Some(k) = kind {
            clauses.push("kind = ?");
            binds.push(Value::String(k.to_owned()));
        }
        if let Some(fp) = file_path {
            let fid = self.inner.dict.lookup_id(fp);
            if fid < 0 {
                return Ok(Vec::new());
            }
            clauses.push("file_path = ?");
            binds.push(Value::Integer(fid));
        }
        let mut sql =
            "SELECT file_path, name, qualified_name, kind, line, end_line, parent FROM symbol"
                .to_owned();
        if !clauses.is_empty() {
            sql.push_str(" WHERE ");
            sql.push_str(&clauses.join(" AND "));
        }
        let conn = self.inner.conn()?;
        let mut stmt = conn.prepare(&sql).map_err(|e| e.to_string())?;
        for (i, b) in binds.into_iter().enumerate() {
            stmt.bind((i + 1, b)).map_err(|e| e.to_string())?;
        }
        let mut out = Vec::new();
        while let State::Row = stmt.next().map_err(|e| e.to_string())? {
            let fp_id: i64 = stmt.read(0).map_err(|e| e.to_string())?;
            let qn_id: i64 = stmt.read(2).map_err(|e| e.to_string())?;
            let p_id: i64 = stmt.read(6).map_err(|e| e.to_string())?;
            out.push((
                self.inner.dict.text_of(fp_id).to_owned(),
                stmt.read::<String, _>(1).map_err(|e| e.to_string())?,
                self.inner.dict.text_of(qn_id).to_owned(),
                stmt.read::<String, _>(3).map_err(|e| e.to_string())?,
                stmt.read::<i64, _>(4).map_err(|e| e.to_string())?,
                stmt.read::<i64, _>(5).map_err(|e| e.to_string())?,
                self.inner.dict.text_of(p_id).to_owned(),
            ));
        }
        out.sort_unstable();
        Ok(out)
    }

    /// Resolve a short symbol name or qualified name to matching qualified names.
    pub fn resolve_symbol_qns(&mut self, query: &str) -> Result<Vec<String>, String> {
        self.inner.ensure_dict()?;
        let mut out: Vec<String> = Vec::new();
        // Exact QN match first
        let exact_id = self.inner.dict.lookup_id(query);
        if exact_id >= 0 {
            let conn = self.inner.conn()?;
            let mut stmt = conn
                .prepare("SELECT qualified_name FROM symbol WHERE qualified_name = ? LIMIT 1")
                .map_err(|e| e.to_string())?;
            stmt.bind((1, exact_id)).map_err(|e| e.to_string())?;
            if let State::Row = stmt.next().map_err(|e| e.to_string())? {
                out.push(query.to_owned());
                return Ok(out);
            }
        }
        // Fallback: match by short `name` or suffix `.<query>`
        let syms = self.symbols(Some(query), None, None)?;
        for s in syms {
            out.push(s.2);
        }
        if out.is_empty() {
            let suffix = format!(".{query}");
            let conn = self.inner.conn()?;
            let mut stmt = conn
                .prepare("SELECT DISTINCT qualified_name FROM symbol")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let qn_id: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                let text = self.inner.dict.text_of(qn_id);
                if text.ends_with(&suffix) {
                    out.push(text.to_owned());
                }
            }
        }
        out.sort();
        out.dedup();
        Ok(out)
    }

    /// Resolve what a user typed for `refs`, `impact`, callers or callees to
    /// the one qualified name it identifies.
    ///
    /// `file.py::Class.method` is exactly the definition at that path in that
    /// file. A bare or qualified name must identify a single symbol: a name
    /// shared by several definitions is an error that lists them, never the
    /// union of their references.
    pub fn resolve_selector_qn(
        &mut self,
        project_root: &Path,
        selector: &str,
    ) -> Result<String, String> {
        let selector = selector.trim();
        if selector.is_empty() {
            return Err("empty symbol selector".to_string());
        }
        if !selector.contains("::") {
            let mut qns = self.resolve_symbol_qns(selector)?;
            return match qns.len() {
                0 => Err(format!("No symbol matches {selector:?}")),
                1 => Ok(qns.remove(0)),
                _ => Err(format!(
                    "{selector:?} is ambiguous ({}); use file.py::Symbol or a qualified name",
                    qns.join(", ")
                )),
            };
        }
        let sel = crate::syntax::parse_extended_selector_rs(selector)?;
        let Some(leaf) = sel.symbol_path.last() else {
            return Err(format!("selector {selector:?} must name a symbol (file.py::Symbol)"));
        };
        let raw_path = Path::new(&sel.file_path);
        let abs = if raw_path.is_relative() {
            let under_root = project_root.join(raw_path);
            std::fs::canonicalize(&under_root)
                .or_else(|_| std::fs::canonicalize(raw_path))
                .map_err(|e| format!("{}: {e}", sel.file_path))?
        } else {
            std::fs::canonicalize(raw_path)
                .map_err(|e| format!("{}: {e}", sel.file_path))?
        };
        let root = std::fs::canonicalize(project_root).unwrap_or_else(|_| project_root.to_path_buf());
        let rel = abs
            .strip_prefix(&root)
            .map_err(|_| {
                format!("{} is outside the project root {}", abs.display(), root.display())
            })?
            .to_string_lossy()
            .replace('\\', "/");
        let ext = abs.extension().and_then(|e| e.to_str()).unwrap_or("py");
        let stored_module = {
            let conn = self.inner.conn()?;
            let mut stmt = conn
                .prepare("SELECT module_name FROM file_revision WHERE file_path = ?")
                .map_err(|e| e.to_string())?;
            stmt.bind((1, rel.as_str())).map_err(|e| e.to_string())?;
            if let State::Row = stmt.next().map_err(|e| e.to_string())? {
                Some(stmt.read::<String, _>(0).map_err(|e| e.to_string())?)
            } else {
                None
            }
        };
        let module_name = stored_module
            .unwrap_or_else(|| module_name_for_rel_path(&rel, ext))
            .replace("::", ".");
        let suffix = sel.symbol_path.join(".");
        let exact = if module_name.is_empty() {
            suffix.clone()
        } else {
            format!("{module_name}.{suffix}")
        };
        let matching: Vec<String> = self
            .symbols(Some(leaf), None, Some(&rel))?
            .into_iter()
            .map(|row| row.2)
            .filter(|qn| *qn == exact)
            .collect();
        if let Some(found) = matching.into_iter().next() {
            Ok(found)
        } else {
            Err(format!("Symbol {suffix} not found in {rel}"))
        }
    }

    /// Query references: `(symbol_qn, file_path, line, col, ref_kind, func_qn, block_id)`.
    #[allow(clippy::type_complexity)]
    pub fn references(
        &mut self,
        symbol_qn: Option<&str>,
        writes_only: bool,
        reads_only: bool,
        calls_only: bool,
        include_definition: bool,
    ) -> Result<Vec<(String, String, i64, i64, String, String, i64)>, String> {
        self.inner.ensure_dict()?;
        let mut clauses = Vec::new();
        let mut binds: Vec<Value> = Vec::new();
        if let Some(qn) = symbol_qn {
            let id = self.inner.dict.lookup_id(qn);
            if id < 0 {
                return Ok(Vec::new());
            }
            clauses.push("symbol_qn = ?");
            binds.push(Value::Integer(id));
        }
        if writes_only {
            clauses.push("ref_kind = 'write'");
        } else if reads_only {
            clauses.push("ref_kind = 'read'");
        } else if calls_only {
            clauses.push("ref_kind = 'call'");
        }
        if !include_definition {
            clauses.push("ref_kind != 'definition'");
        }
        let mut sql =
            "SELECT symbol_qn, file_path, line, col, ref_kind, func_qn, block_id FROM reference"
                .to_owned();
        if !clauses.is_empty() {
            sql.push_str(" WHERE ");
            sql.push_str(&clauses.join(" AND "));
        }
        let conn = self.inner.conn()?;
        let mut stmt = conn.prepare(&sql).map_err(|e| e.to_string())?;
        for (i, b) in binds.into_iter().enumerate() {
            stmt.bind((i + 1, b)).map_err(|e| e.to_string())?;
        }
        let mut out = Vec::new();
        while let State::Row = stmt.next().map_err(|e| e.to_string())? {
            out.push((
                self.inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                self.inner.dict.text_of(stmt.read(1).map_err(|e| e.to_string())?).to_owned(),
                stmt.read::<i64, _>(2).map_err(|e| e.to_string())?,
                stmt.read::<i64, _>(3).map_err(|e| e.to_string())?,
                stmt.read::<String, _>(4).map_err(|e| e.to_string())?,
                self.inner.dict.text_of(stmt.read(5).map_err(|e| e.to_string())?).to_owned(),
                stmt.read::<i64, _>(6).map_err(|e| e.to_string())?,
            ));
        }
        out.sort_unstable();
        Ok(out)
    }

    /// Query distinct call graph edges `(caller_qn, callee_qn)`.
    pub fn graph_edges(&mut self, file_path: Option<&str>) -> Result<Vec<(String, String)>, String> {
        self.inner.ensure_dict()?;
        let fid = match file_path {
            Some(fp) => {
                let id = self.inner.dict.lookup_id(fp);
                if id < 0 {
                    return Ok(Vec::new());
                }
                Some(id)
            }
            None => None,
        };
        let sql = if fid.is_some() {
            "SELECT DISTINCT caller_qn, callee_qn FROM call WHERE file_path = ?"
        } else {
            "SELECT DISTINCT caller_qn, callee_qn FROM call"
        };
        let conn = self.inner.conn()?;
        let mut stmt = conn.prepare(sql).map_err(|e| e.to_string())?;
        if let Some(id) = fid {
            stmt.bind((1, id)).map_err(|e| e.to_string())?;
        }
        let mut out = Vec::new();
        while let State::Row = stmt.next().map_err(|e| e.to_string())? {
            out.push((
                self.inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                self.inner.dict.text_of(stmt.read(1).map_err(|e| e.to_string())?).to_owned(),
            ));
        }
        out.sort_unstable();
        Ok(out)
    }

    /// Query imports: `(file_path, imported_module, imported_name, alias, line)`.
    pub fn imports(
        &mut self,
        file_path: Option<&str>,
    ) -> Result<Vec<(String, String, String, String, i64)>, String> {
        self.inner.ensure_dict()?;
        let fid = match file_path {
            Some(fp) => {
                let id = self.inner.dict.lookup_id(fp);
                if id < 0 {
                    return Ok(Vec::new());
                }
                Some(id)
            }
            None => None,
        };
        // The table's file column is `importing_file`.
        let sql = if fid.is_some() {
            "SELECT importing_file, imported_module, imported_name, alias, line FROM import WHERE importing_file = ?"
        } else {
            "SELECT importing_file, imported_module, imported_name, alias, line FROM import"
        };
        let conn = self.inner.conn()?;
        let mut stmt = conn.prepare(sql).map_err(|e| e.to_string())?;
        if let Some(id) = fid {
            stmt.bind((1, id)).map_err(|e| e.to_string())?;
        }
        let mut out = Vec::new();
        while let State::Row = stmt.next().map_err(|e| e.to_string())? {
            out.push((
                self.inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                stmt.read::<String, _>(1).map_err(|e| e.to_string())?,
                stmt.read::<String, _>(2).map_err(|e| e.to_string())?,
                stmt.read::<String, _>(3).map_err(|e| e.to_string())?,
                stmt.read::<i64, _>(4).map_err(|e| e.to_string())?,
            ));
        }
        out.sort_unstable();
        Ok(out)
    }

    pub fn transitive_callers(
        &mut self,
        symbol_qn: &str,
        max_depth: Option<usize>,
    ) -> Result<Vec<String>, String> {
        self.inner.transitive_callers_native(symbol_qn, max_depth)
    }

    pub fn transitive_callees(&mut self, symbol_qn: &str) -> Result<Vec<String>, String> {
        self.inner.transitive_callees_native(symbol_qn)
    }

    pub fn impact_closure(
        &mut self,
        seeds: &[String],
        max_depth: usize,
    ) -> Result<Vec<(String, String)>, String> {
        self.inner.impact_closure_native(seeds, max_depth)
    }

    /// Unified dead-code analysis: returns
    /// `(dead_symbols, unreachable_blocks)` where `dead_symbols` are
    /// `(file_path, name, qualified_name, kind, line, end_line, parent, decorators)`
    /// filtered by optional `kind` and `include_private`.
    #[allow(clippy::too_many_arguments, clippy::type_complexity)]
    pub fn dead_code(
        &mut self,
        kind: Option<&str>,
        include_private: bool,
        exclude_paths: &[String],
        entry_point_decorators: &[String],
        entry_point_names: &[String],
    ) -> Result<
        (
            Vec<(String, String, String, String, i64, i64, String, Vec<String>)>,
            Vec<(String, String, i64, bool, bool)>,
        ),
        String,
    > {
        self.dead_code_filtered(
            kind,
            include_private,
            exclude_paths,
            entry_point_decorators,
            entry_point_names,
            true,
        )
    }

    /// `dead_code` with a choice of whether symbols referenced only by dead
    /// code are reported too (`include_transitive`).
    #[allow(clippy::too_many_arguments, clippy::type_complexity)]
    pub fn dead_code_filtered(
        &mut self,
        kind: Option<&str>,
        include_private: bool,
        exclude_paths: &[String],
        entry_point_decorators: &[String],
        entry_point_names: &[String],
        include_transitive: bool,
    ) -> Result<
        (
            Vec<(String, String, String, String, i64, i64, String, Vec<String>)>,
            Vec<(String, String, i64, bool, bool)>,
        ),
        String,
    > {
        let (dead, unreach) = self.inner.dead_code_unified_native(
            entry_point_decorators,
            entry_point_names,
            &[],
            &[],
            &[],
            exclude_paths,
            &[],
            include_transitive,
            None,
        )?;
        let filtered = dead
            .into_iter()
            .filter(|(_, name, _, k, _, _, _, _)| {
                if let Some(want_kind) = kind {
                    if k != want_kind {
                        return false;
                    }
                }
                if !include_private && name.starts_with('_') {
                    return false;
                }
                true
            })
            .collect();
        Ok((filtered, unreach))
    }

    pub fn unreachable_blocks(
        &mut self,
        func_qn: Option<&str>,
    ) -> Result<Vec<(String, String, i64, bool, bool)>, String> {
        self.inner.unreachable_blocks_native(func_qn)
    }

    /// Build a pure-Rust `NativeFlowEngine` directly from this fact database's
    /// compressed `flow_blob`, `call`, and `symbol` tables.
    pub fn build_flow_engine_native(
        &mut self,
        interprocedural: bool,
    ) -> Result<crate::flow_engine::NativeFlowEngine, String> {
        self.inner.ensure_dict()?;
        let conn = self.inner.conn()?;
        let mut blobs: Vec<(String, Vec<u8>)> = Vec::new();
        {
            let mut stmt = conn
                .prepare("SELECT file_path, payload FROM flow_blob")
                .map_err(|e| e.to_string())?;
            while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                let f: i64 = stmt.read(0).map_err(|e| e.to_string())?;
                let b: Vec<u8> = stmt.read(1).map_err(|e| e.to_string())?;
                blobs.push((self.inner.dict.text_of(f).to_owned(), b));
            }
        }
        let mut calls = Vec::new();
        let mut symbols = Vec::new();
        if interprocedural && !blobs.is_empty() {
            {
                let mut stmt = conn
                    .prepare("SELECT callee_qn, file_path, line, col FROM call")
                    .map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                    calls.push((
                        self.inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                        self.inner.dict.text_of(stmt.read(1).map_err(|e| e.to_string())?).to_owned(),
                        stmt.read::<i64, _>(2).map_err(|e| e.to_string())?,
                        stmt.read::<i64, _>(3).map_err(|e| e.to_string())?,
                    ));
                }
            }
            {
                let mut stmt = conn
                    .prepare("SELECT qualified_name, file_path, name, kind, line, end_line FROM symbol")
                    .map_err(|e| e.to_string())?;
                while let State::Row = stmt.next().map_err(|e| e.to_string())? {
                    symbols.push((
                        self.inner.dict.text_of(stmt.read(0).map_err(|e| e.to_string())?).to_owned(),
                        self.inner.dict.text_of(stmt.read(1).map_err(|e| e.to_string())?).to_owned(),
                        stmt.read::<String, _>(2).map_err(|e| e.to_string())?,
                        stmt.read::<String, _>(3).map_err(|e| e.to_string())?,
                        stmt.read::<i64, _>(4).map_err(|e| e.to_string())?,
                        stmt.read::<i64, _>(5).map_err(|e| e.to_string())?,
                    ));
                }
            }
        }
        crate::flow_engine::NativeFlowEngine::build(blobs, calls, symbols, interprocedural)
    }
}
