//! Pure project linking for file-local extracted analysis facts in Rust.
//!
//! Direct native port of `src/emend/analysis_linking.py` so cold and
//! incremental indexing never round-trips hundreds of thousands of fact rows
//! through Python.

use std::path::Path;

#[cfg(feature = "python")]
use pyo3::exceptions::PyValueError;
#[cfg(feature = "python")]
use pyo3::prelude::*;
#[cfg(feature = "python")]
use pyo3::types::{PyBool, PyBytes, PyDict, PyList};
use rustc_hash::{FxHashMap, FxHashSet};

use crate::fact_rows::{Cell, FactBatch};

#[cfg_attr(feature = "python", pyfunction)]
pub fn normalize_qn(value: &str) -> String {
    let trimmed = value.trim_matches(['\'', '"']);
    let replaced = trimmed.replace("::", ".").replace(['/', '\\'], ".");
    let mut parts = replaced.split('.').filter(|p| !p.is_empty());
    let mut out = String::with_capacity(replaced.len());
    if let Some(first) = parts.next() {
        out.push_str(first);
        for part in parts {
            out.push('.');
            out.push_str(part);
        }
    }
    out
}

fn file_stem(path: &str) -> &str {
    Path::new(path)
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("")
}

pub(crate) struct ModuleCatalog {
    aliases: FxHashMap<String, String>,
    language_aliases: FxHashMap<String, FxHashMap<String, String>>,
    rust_roots: Vec<String>,
}

impl ModuleCatalog {
    /// Build catalog from normalized module names (no per-language index aliases).
    #[cfg_attr(not(feature = "python"), allow(dead_code))]
    pub(crate) fn from_module_names(modules: &[String]) -> Self {
        let mut aliases: FxHashMap<String, String> = FxHashMap::default();
        for module in modules {
            let norm = normalize_qn(module);
            if !norm.is_empty() {
                aliases.insert(norm.clone(), norm);
            }
        }
        Self {
            aliases,
            language_aliases: FxHashMap::default(),
            rust_roots: Vec::new(),
        }
    }

    /// Build catalog from `(file_path, language, module_name)` triples.
    pub(crate) fn from_inventory(revisions: &[(String, String, String)]) -> Self {
        let mut aliases: FxHashMap<String, String> = FxHashMap::default();
        let mut language_aliases: FxHashMap<String, FxHashMap<String, String>> =
            FxHashMap::default();
        let mut rust_roots: Vec<String> = Vec::new();

        for (file_path, language, module_name) in revisions {
            let module = normalize_qn(module_name);
            if !module.is_empty() {
                aliases.insert(module.clone(), module.clone());
            }
            let stem = file_stem(file_path);
            let lang_map = language_aliases.entry(language.clone()).or_default();
            lang_map.insert(module.clone(), module.clone());
            if matches!(language.as_str(), "typescript" | "javascript") && stem == "index" {
                let parent = module
                    .rsplit_once('.')
                    .map(|(p, _)| p.to_owned())
                    .unwrap_or_default();
                lang_map.entry(parent).or_insert_with(|| module.clone());
            } else if language == "rust" && matches!(stem, "lib" | "main") {
                rust_roots.push(module);
            }
        }
        rust_roots.sort_by(|a, b| (a != "lib", a).cmp(&(b != "lib", b)));
        Self {
            aliases,
            language_aliases,
            rust_roots,
        }
    }

    fn matching_alias(&self, normalized: &str, language: &str) -> String {
        let aliases = self
            .language_aliases
            .get(language)
            .unwrap_or(&self.aliases);
        let mut prefix = normalized;
        while !prefix.is_empty() && !aliases.contains_key(prefix) {
            prefix = prefix.rsplit_once('.').map(|(p, _)| p).unwrap_or("");
        }
        prefix.to_owned()
    }

    pub(crate) fn resolve(&self, candidate: &str, language: &str) -> String {
        let normalized = normalize_qn(candidate);
        let aliases = self
            .language_aliases
            .get(language)
            .unwrap_or(&self.aliases);
        if normalized.is_empty() {
            return aliases.get("").cloned().unwrap_or_default();
        }
        let alias = self.matching_alias(&normalized, language);
        if !alias.is_empty() {
            let target = &aliases[&alias];
            format!("{target}{}", &normalized[alias.len()..])
        } else {
            normalized
        }
    }

    fn represents(&self, candidate: &str, language: &str) -> bool {
        !self.matching_alias(&normalize_qn(candidate), language).is_empty()
    }
}

fn lexical_suffix(lexical: &str, local_name: &str) -> String {
    let lexical_qn = normalize_qn(lexical);
    let local_qn = normalize_qn(local_name);
    if lexical_qn == local_qn {
        return String::new();
    }
    let prefix = format!("{local_qn}.");
    lexical_qn
        .strip_prefix(&prefix)
        .unwrap_or("")
        .to_owned()
}

fn python_module(raw: &str, importing_file: &str, module_name: &str) -> Option<String> {
    let stripped = raw.trim_start_matches('.');
    let level = raw.len() - stripped.len();
    if level == 0 {
        return Some(raw.to_owned());
    }
    let norm = normalize_qn(module_name);
    let mut package: Vec<&str> = if norm.is_empty() {
        Vec::new()
    } else {
        norm.split('.').collect()
    };
    if file_stem(importing_file) != "__init__" && !package.is_empty() {
        package.pop();
    }
    if level > package.len() {
        return None;
    }
    let keep = package.len().saturating_sub(level - 1);
    let mut parts: Vec<&str> = package[..keep].to_vec();
    for seg in stripped.split(['.', '/']).filter(|s| !s.is_empty()) {
        parts.push(seg);
    }
    Some(parts.join("."))
}

fn rust_module(raw: &str, module_name: &str, catalog: &ModuleCatalog) -> Option<String> {
    let parts: Vec<&str> = raw.split("::").filter(|p| !p.is_empty()).collect();
    if parts.is_empty() {
        return Some(String::new());
    }
    let norm = normalize_qn(module_name);
    let current: Vec<&str> = if norm.is_empty() {
        Vec::new()
    } else {
        norm.split('.').collect()
    };
    if parts[0] == "crate" {
        let tail = parts[1..].join(".");
        if !tail.is_empty() {
            if catalog.represents(&tail, "rust") {
                return Some(catalog.resolve(&tail, "rust"));
            }
            let root = catalog
                .rust_roots
                .first()
                .map(String::as_str)
                .unwrap_or("crate");
            return Some(format!("{root}.{tail}"));
        }
        return Some(
            catalog
                .rust_roots
                .first()
                .cloned()
                .unwrap_or_else(|| "crate".to_owned()),
        );
    }
    if parts[0] == "self" {
        let mut combined = current;
        combined.extend_from_slice(&parts[1..]);
        return Some(combined.join("."));
    }
    let mut supers = 0usize;
    while supers < parts.len() && parts[supers] == "super" {
        supers += 1;
    }
    if supers > 0 {
        let joined_cur = current.join(".");
        if catalog.rust_roots.iter().any(|r| r == &joined_cur) {
            return None;
        }
        let keep = current.len().saturating_sub(supers);
        let mut combined: Vec<&str> = current[..keep].to_vec();
        combined.extend_from_slice(&parts[supers..]);
        return Some(combined.join("."));
    }
    Some(raw.to_owned())
}

fn cell_str(cell: &Cell) -> &str {
    match cell {
        Cell::String(s) => s.as_str(),
        _ => "",
    }
}

fn cell_int(cell: &Cell) -> i64 {
    match cell {
        Cell::Int(i) => *i,
        Cell::Bool(b) => i64::from(*b),
        _ => 0,
    }
}

fn cell_bool(cell: &Cell) -> bool {
    match cell {
        Cell::Bool(b) => *b,
        Cell::Int(i) => *i != 0,
        _ => false,
    }
}

fn import_target(row: &[Cell], lexical: &str, catalog: &ModuleCatalog) -> String {
    let importing_file = cell_str(&row[0]);
    let local_name = cell_str(&row[2]);
    let raw = cell_str(&row[3]);
    let mut imported_name = cell_str(&row[4]);
    let is_star = cell_bool(&row[5]);
    let language = cell_str(&row[11]);
    let module_name = cell_str(&row[12]);

    let module_opt: Option<String> = match language {
        "python" => {
            let plain_root = raw.split('.').next().unwrap_or(raw);
            let effective_raw = if imported_name.is_empty() && local_name == plain_root {
                plain_root
            } else {
                raw
            };
            python_module(effective_raw, importing_file, module_name)
        }
        "typescript" | "javascript" => {
            crate::scope::resolve_node_import(raw, module_name)
        }
        "rust" => {
            let imported = if !imported_name.is_empty() && !is_star {
                imported_name
            } else {
                ""
            };
            let combined = match (raw.is_empty(), imported.is_empty()) {
                (true, true) => String::new(),
                (false, true) => raw.to_owned(),
                (true, false) => imported.to_owned(),
                (false, false) => format!("{raw}::{imported}"),
            };
            imported_name = "";
            rust_module(&combined, module_name, catalog)
        }
        _ => Some(raw.to_owned()),
    };

    let Some(module) = module_opt else {
        return normalize_qn(lexical);
    };
    let resolved_module = catalog.resolve(&module, language);
    let suffix = lexical_suffix(lexical, local_name);
    let mut parts: Vec<&str> = Vec::with_capacity(3);
    if !resolved_module.is_empty() {
        parts.push(&resolved_module);
    }
    if !imported_name.is_empty() && !is_star && imported_name != "*" {
        parts.push(imported_name);
    }
    if !suffix.is_empty() {
        parts.push(&suffix);
    }
    normalize_qn(&parts.join("."))
}

/// Link a freshly extracted `FactBatch` in place, populating `fg_refs` (with
/// an extra trailing `is_def_site` bool/int cell for native SQLite), `calls`,
/// `noncall_private_member_refs`, `method_calls`, `file_namespace`, and adding
/// `file_path` to `dec` rows.
pub(crate) fn link_batch_in_place(
    batch: &mut FactBatch,
    stored_path: &str,
    module_name: &str,
    config_language: &str,
    catalog: &ModuleCatalog,
) {
    // Append stored_path to decorator rows (matching _extract_file_facts)
    if let Some(decs) = batch.rows.get_mut("dec") {
        for row in decs.iter_mut() {
            if row.len() == 2 {
                row.push(Cell::String(stored_path.to_owned()));
            }
        }
    }
    batch.rows.insert(
        "file_namespace",
        vec![vec![
            Cell::String(stored_path.to_owned()),
            Cell::String(config_language.to_owned()),
        ]],
    );

    let definitions: FxHashSet<(String, i64)> = batch
        .rows
        .get("fg_sym")
        .into_iter()
        .flatten()
        .map(|row| (cell_str(&row[0]).to_owned(), cell_int(&row[4])))
        .collect();

    let local_imports = batch.rows.remove("local_imports").unwrap_or_default();
    let import_map: FxHashMap<&str, &[Cell]> = local_imports
        .iter()
        .map(|row| (cell_str(&row[1]), row.as_slice()))
        .collect();

    let local_refs = batch.rows.remove("local_refs").unwrap_or_default();
    let norm_module = normalize_qn(module_name);

    let mut fg_refs: Vec<Vec<Cell>> = Vec::with_capacity(local_refs.len());
    let mut calls: Vec<Vec<Cell>> = Vec::new();
    let mut noncall_priv: Vec<Vec<Cell>> = Vec::new();
    let mut method_calls: Vec<Vec<Cell>> = Vec::new();

    for local_ref in &local_refs {
        let file_path = cell_str(&local_ref[0]);
        let lexical_qn = cell_str(&local_ref[1]);
        let local_qn = cell_str(&local_ref[2]);
        let target_kind = cell_str(&local_ref[3]);
        let binding_id = cell_str(&local_ref[4]);
        let kind = cell_str(&local_ref[5]);
        let line = cell_int(&local_ref[6]);
        let col = cell_int(&local_ref[7]);
        let func_qn = cell_str(&local_ref[8]);
        let block_id = cell_int(&local_ref[9]);
        let caller_raw = cell_str(&local_ref[10]);

        let target = match target_kind {
            "local" | "builtin" => {
                let n = normalize_qn(local_qn);
                if n.is_empty() {
                    normalize_qn(lexical_qn)
                } else {
                    n
                }
            }
            "import" => match import_map.get(binding_id) {
                Some(binding) => import_target(binding, lexical_qn, catalog),
                None => normalize_qn(lexical_qn),
            },
            _ => normalize_qn(lexical_qn),
        };

        let caller_qn = if caller_raw.is_empty() {
            norm_module.as_str()
        } else {
            caller_raw
        };

        let definition_site = definitions.contains(&(target.clone(), line));
        // Store 8th cell `is_def_site` (0 or 1) so native SQLite derives
        // ref_by_block and module_level_ref without storing 154k duplicate rows.
        fg_refs.push(vec![
            Cell::String(target.clone()),
            Cell::String(file_path.to_owned()),
            Cell::Int(line),
            Cell::Int(col),
            Cell::String(kind.to_owned()),
            Cell::String(func_qn.to_owned()),
            Cell::Int(block_id),
            Cell::Int(i64::from(definition_site)),
        ]);

        if !func_qn.is_empty() && block_id >= 0 && !definition_site {
            if kind != "call" && target.contains('.') {
                if let Some((_, member)) = target.rsplit_once('.') {
                    if member.starts_with('_') && !member.starts_with("__") {
                        noncall_priv.push(vec![
                            Cell::String(file_path.to_owned()),
                            Cell::String(func_qn.to_owned()),
                            Cell::Int(block_id),
                            Cell::String(member.to_owned()),
                        ]);
                    }
                }
            }
        }

        if kind != "call" {
            continue;
        }
        calls.push(vec![
            Cell::String(caller_qn.to_owned()),
            Cell::String(target),
            Cell::String(file_path.to_owned()),
            Cell::Int(line),
            Cell::Int(col),
            Cell::String(func_qn.to_owned()),
            Cell::Int(block_id),
        ]);
        let lexical = normalize_qn(lexical_qn);
        if let Some((receiver, method)) = lexical.rsplit_once('.') {
            let recv_leaf = receiver.rsplit_once('.').map(|(_, r)| r).unwrap_or(receiver);
            method_calls.push(vec![
                Cell::String(file_path.to_owned()),
                Cell::String(if func_qn.is_empty() { "<module>".to_owned() } else { func_qn.to_owned() }),
                Cell::String(recv_leaf.to_owned()),
                Cell::String(method.to_owned()),
                Cell::Int(if !func_qn.is_empty() && block_id >= 0 { block_id } else { 0 }),
                Cell::Int(line - 1),
            ]);
        }
    }

    batch.rows.insert("fg_refs", fg_refs);
    batch.rows.insert("calls", calls);
    batch.rows.insert("noncall_private_member_refs", noncall_priv);
    batch.rows.insert("method_calls", method_calls);
    // Clear obsolete mirror relations
    batch.rows.remove("calls_by_callee");
    batch.rows.remove("calls_by_file");
    batch.rows.remove("ref_by_block");
    batch.rows.remove("module_level_refs");
}

// ---------------------------------------------------------------------------
// PyO3 facade: PyModuleCatalog (single source of truth for analysis_linking.py)
// ---------------------------------------------------------------------------

#[cfg(feature = "python")]
fn py_to_cell(obj: &Bound<'_, PyAny>) -> PyResult<Cell> {
    if obj.is_none() {
        return Ok(Cell::String(String::new()));
    }
    if let Ok(b) = obj.cast_exact::<PyBool>() {
        return Ok(Cell::Bool(b.is_true()));
    }
    if let Ok(i) = obj.extract::<i64>() {
        return Ok(Cell::Int(i));
    }
    if let Ok(s) = obj.extract::<String>() {
        return Ok(Cell::String(s));
    }
    if let Ok(b) = obj.cast_exact::<PyBytes>() {
        return Ok(Cell::Bytes(b.as_bytes().to_vec()));
    }
    Ok(Cell::String(obj.str()?.to_string()))
}

#[cfg(feature = "python")]
fn py_rows_to_cells(dict: &Bound<'_, PyDict>, key: &str) -> PyResult<Vec<Vec<Cell>>> {
    let Some(val) = dict.get_item(key)? else {
        return Ok(Vec::new());
    };
    let mut rows = Vec::new();
    for item in val.try_iter()? {
        let item = item?;
        let mut row = Vec::new();
        for cell in item.try_iter()? {
            row.push(py_to_cell(&cell?)?);
        }
        rows.push(row);
    }
    Ok(rows)
}

#[cfg(feature = "python")]
fn cell_to_py(py: Python<'_>, cell: &Cell) -> PyResult<Py<PyAny>> {
    Ok(match cell {
        Cell::String(s) => s.into_pyobject(py)?.into_any().unbind(),
        Cell::Int(i) => i.into_pyobject(py)?.into_any().unbind(),
        Cell::Bool(b) => b.into_pyobject(py)?.to_owned().into_any().unbind(),
        Cell::Bytes(b) => PyBytes::new(py, b).into_any().unbind(),
    })
}

#[cfg(feature = "python")]
fn cells_to_py_list<'py>(py: Python<'py>, rows: &[Vec<Cell>]) -> PyResult<Bound<'py, PyList>> {
    let outer = PyList::empty(py);
    for row in rows {
        let inner = PyList::empty(py);
        for cell in row {
            inner.append(cell_to_py(py, cell)?)?;
        }
        outer.append(inner)?;
    }
    Ok(outer)
}

#[cfg(feature = "python")]
#[pyclass]
pub struct PyModuleCatalog {
    inner: ModuleCatalog,
}

#[cfg(feature = "python")]
#[pymethods]
impl PyModuleCatalog {
    #[new]
    fn new(modules: Vec<String>) -> Self {
        Self {
            inner: ModuleCatalog::from_module_names(&modules),
        }
    }

    #[staticmethod]
    fn from_inventory(revisions: Vec<(String, String, String)>) -> Self {
        Self {
            inner: ModuleCatalog::from_inventory(&revisions),
        }
    }

    fn resolve(&self, candidate: &str, language: &str) -> String {
        self.inner.resolve(candidate, language)
    }

    fn link_file_rows<'py>(
        &self,
        py: Python<'py>,
        rows: &Bound<'py, PyDict>,
        module_name: &str,
    ) -> PyResult<Bound<'py, PyDict>> {
        let fg_sym = py_rows_to_cells(rows, "fg_sym")?;
        let local_imports = py_rows_to_cells(rows, "local_imports")?;
        let local_refs = py_rows_to_cells(rows, "local_refs")?;

        let definitions: FxHashSet<(String, i64)> = fg_sym
            .iter()
            .filter(|r| r.len() >= 5)
            .map(|r| (cell_str(&r[0]).to_owned(), cell_int(&r[4])))
            .collect();
        let import_map: FxHashMap<&str, &[Cell]> = local_imports
            .iter()
            .filter(|r| r.len() >= 13)
            .map(|r| (cell_str(&r[1]), r.as_slice()))
            .collect();
        let norm_module = normalize_qn(module_name);

        let mut fg_refs: Vec<Vec<Cell>> = Vec::with_capacity(local_refs.len());
        let mut ref_by_block: Vec<Vec<Cell>> = Vec::new();
        let mut module_level_refs: Vec<Vec<Cell>> = Vec::new();
        let mut noncall_priv: Vec<Vec<Cell>> = Vec::new();
        let mut calls: Vec<Vec<Cell>> = Vec::new();
        let mut calls_by_callee: Vec<Vec<Cell>> = Vec::new();
        let mut calls_by_file: Vec<Vec<Cell>> = Vec::new();
        let mut method_calls: Vec<Vec<Cell>> = Vec::new();

        for local_ref in &local_refs {
            if local_ref.len() < 11 {
                continue;
            }
            let file_path = cell_str(&local_ref[0]);
            let lexical_qn = cell_str(&local_ref[1]);
            let local_qn = cell_str(&local_ref[2]);
            let target_kind = cell_str(&local_ref[3]);
            let binding_id = cell_str(&local_ref[4]);
            let kind = cell_str(&local_ref[5]);
            let line = cell_int(&local_ref[6]);
            let col = cell_int(&local_ref[7]);
            let func_qn = cell_str(&local_ref[8]);
            let block_id = cell_int(&local_ref[9]);
            let caller_raw = cell_str(&local_ref[10]);

            let target = match target_kind {
                "local" | "builtin" => {
                    let n = normalize_qn(local_qn);
                    if n.is_empty() { normalize_qn(lexical_qn) } else { n }
                }
                "import" => match import_map.get(binding_id) {
                    Some(binding) => import_target(binding, lexical_qn, &self.inner),
                    None => normalize_qn(lexical_qn),
                },
                "unresolved" => normalize_qn(lexical_qn),
                other => {
                    return Err(PyValueError::new_err(format!(
                        "unknown local reference target kind: {other:?}"
                    )));
                }
            };

            let caller_qn = if caller_raw.is_empty() {
                norm_module.as_str()
            } else {
                caller_raw
            };
            let definition_site = definitions.contains(&(target.clone(), line));
            fg_refs.push(vec![
                Cell::String(target.clone()),
                Cell::String(file_path.to_owned()),
                Cell::Int(line),
                Cell::Int(col),
                Cell::String(kind.to_owned()),
                Cell::String(func_qn.to_owned()),
                Cell::Int(block_id),
            ]);

            if !func_qn.is_empty() && block_id >= 0 && !definition_site {
                ref_by_block.push(vec![
                    Cell::String(file_path.to_owned()),
                    Cell::String(func_qn.to_owned()),
                    Cell::Int(block_id),
                    Cell::String(target.clone()),
                ]);
                if kind != "call" && target.contains('.') {
                    if let Some((_, member)) = target.rsplit_once('.') {
                        if member.starts_with('_') && !member.starts_with("__") {
                            noncall_priv.push(vec![
                                Cell::String(file_path.to_owned()),
                                Cell::String(func_qn.to_owned()),
                                Cell::Int(block_id),
                                Cell::String(member.to_owned()),
                            ]);
                        }
                    }
                }
            } else {
                module_level_refs.push(vec![
                    Cell::String(target.clone()),
                    Cell::String(file_path.to_owned()),
                    Cell::Int(line),
                ]);
            }

            if kind != "call" {
                continue;
            }
            calls.push(vec![
                Cell::String(caller_qn.to_owned()),
                Cell::String(target.clone()),
                Cell::String(file_path.to_owned()),
                Cell::Int(line),
                Cell::Int(col),
                Cell::String(func_qn.to_owned()),
                Cell::Int(block_id),
            ]);
            calls_by_callee.push(vec![
                Cell::String(target.clone()),
                Cell::String(caller_qn.to_owned()),
                Cell::String(file_path.to_owned()),
                Cell::Int(line),
                Cell::Int(col),
                Cell::String(func_qn.to_owned()),
                Cell::Int(block_id),
            ]);
            calls_by_file.push(vec![
                Cell::String(file_path.to_owned()),
                Cell::String(caller_qn.to_owned()),
                Cell::String(target),
                Cell::Int(line),
                Cell::Int(col),
                Cell::String(func_qn.to_owned()),
                Cell::Int(block_id),
            ]);
            let lexical = normalize_qn(lexical_qn);
            if let Some((receiver, method)) = lexical.rsplit_once('.') {
                let recv_leaf = receiver.rsplit_once('.').map(|(_, r)| r).unwrap_or(receiver);
                method_calls.push(vec![
                    Cell::String(file_path.to_owned()),
                    Cell::String(if func_qn.is_empty() { "<module>".to_owned() } else { func_qn.to_owned() }),
                    Cell::String(recv_leaf.to_owned()),
                    Cell::String(method.to_owned()),
                    Cell::Int(if !func_qn.is_empty() && block_id >= 0 { block_id } else { 0 }),
                    Cell::Int(line - 1),
                ]);
            }
        }

        let out = PyDict::new(py);
        out.set_item("fg_refs", cells_to_py_list(py, &fg_refs)?)?;
        out.set_item("ref_by_block", cells_to_py_list(py, &ref_by_block)?)?;
        out.set_item("module_level_refs", cells_to_py_list(py, &module_level_refs)?)?;
        out.set_item("noncall_private_member_refs", cells_to_py_list(py, &noncall_priv)?)?;
        out.set_item("calls", cells_to_py_list(py, &calls)?)?;
        out.set_item("calls_by_callee", cells_to_py_list(py, &calls_by_callee)?)?;
        out.set_item("calls_by_file", cells_to_py_list(py, &calls_by_file)?)?;
        out.set_item("method_calls", cells_to_py_list(py, &method_calls)?)?;
        Ok(out)
    }
}
