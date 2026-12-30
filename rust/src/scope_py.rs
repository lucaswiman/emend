//! PyO3 bindings for the scope resolver.

use pyo3::prelude::*;
use std::path::PathBuf;

use crate::scope::{config_for_ext, LanguageConfig, ScopeResolver, StructuredImport};

/// Convert a `StructuredImport` to a Python dict.
fn structured_import_to_pydict(py: Python, si: &StructuredImport) -> PyResult<Py<PyAny>> {
    let dict = pyo3::types::PyDict::new(py);
    dict.set_item("module", &si.module)?;
    dict.set_item("level", si.level)?;
    let names: Vec<(String, Option<String>)> = si
        .names
        .iter()
        .map(|n| (n.name.clone(), n.alias.clone()))
        .collect();
    dict.set_item("names", names)?;
    let name_spans: Vec<(String, usize, usize, Option<String>, Option<usize>, Option<usize>)> = si
        .names
        .iter()
        .map(|n| (
            n.name.clone(),
            n.name_start_byte,
            n.name_end_byte,
            n.alias.clone(),
            n.alias_range.map(|range| range.0),
            n.alias_range.map(|range| range.1),
        ))
        .collect();
    dict.set_item("name_spans", name_spans)?;
    dict.set_item("start_byte", si.start_byte)?;
    dict.set_item("end_byte", si.end_byte)?;
    dict.set_item("start_line", si.start_line)?;
    dict.set_item("end_line", si.end_line)?;
    dict.set_item("is_plain", si.is_plain)?;
    Ok(dict.into())
}

/// Python-visible scope resolver.
#[pyclass]
pub struct PyScopeResolver {
    inner: ScopeResolver,
}

#[pymethods]
impl PyScopeResolver {
    #[new]
    #[pyo3(signature = (project_root, extension=None, module_root=None, root_module_file=None))]
    fn new(project_root: &str, extension: Option<&str>, module_root: Option<&str>, root_module_file: Option<&str>) -> PyResult<Self> {
        let root = PathBuf::from(project_root);
        let config = if let Some(ext) = extension {
            // A malformed project-local override must not change the requested
            // language. Fall back to that language's embedded configuration.
            LanguageConfig::load_for_extension(ext, &root)
                .unwrap_or_else(|_| config_for_ext(ext).clone())
        } else {
            LanguageConfig::python_default()
        };
        let mut inner = match module_root {
            Some(module_root) => ScopeResolver::new_with_module_root(
                config, root, PathBuf::from(module_root), None,
            ),
            None => ScopeResolver::new(config, root),
        };
        inner.root_module_file = root_module_file.map(PathBuf::from);
        Ok(Self { inner })
    }

    /// Index a single file.  Re-indexes only if content hash changed.
    #[pyo3(signature = (path, source, extension=None))]
    fn index_file(&mut self, path: &str, source: &str, extension: Option<&str>) -> PyResult<()> {
        let path_buf = PathBuf::from(path);
        let ext = extension
            .map(|e| e.trim_start_matches('.'))
            .or_else(|| path_buf.extension().and_then(|e| e.to_str()))
            .unwrap_or("");
        let tree = crate::pattern::parse_by_extension(source, ext).ok_or_else(|| {
            PyErr::new::<pyo3::exceptions::PyRuntimeError, _>("Failed to parse file")
        })?;
        self.inner.index_file(&path_buf, source, &tree);
        Ok(())
    }

    /// Return the canonical module identity for a file under this resolver's
    /// configured module/project roots, without parsing the file.
    fn module_name_for_file(&self, path: &str) -> String {
        self.inner.module_name_for_file(&PathBuf::from(path))
    }

    /// Returns (name, line, column) for each definition.  ``line`` and
    /// ``column`` are **0-indexed** (matching ``scopes_in_file``).
    fn definitions_in_file(&self, path: &str) -> Vec<(String, usize, usize)> {
        let path = PathBuf::from(path);
        self.inner
            .file_scopes
            .get(&path)
            .map(|fs| {
                fs.definitions
                    .iter()
                    .map(|(qn, loc)| (qn.name.clone(), loc.line, loc.column))
                    .collect()
            })
            .unwrap_or_default()
    }

    fn all_qualified_names(&self) -> Vec<String> {
        self.inner.qn_index.keys().cloned().collect()
    }

    fn imports_in_file(&self, path: &str) -> Vec<(String, String, Option<String>, bool)> {
        let path = PathBuf::from(path);
        self.inner
            .file_scopes
            .get(&path)
            .map(|fs| {
                fs.imports
                    .values()
                    .map(|imp| {
                        (
                            imp.local_name.clone(),
                            imp.module_path.clone(),
                            imp.imported_name.clone(),
                            imp.is_star,
                        )
                    })
                    .collect()
            })
            .unwrap_or_default()
    }

    /// Returns (scope_kind, start_line, end_line, [(name, binding_kind, line, column)]).
    fn scopes_in_file(&self, path: &str) -> Vec<(&'static str, usize, usize, Vec<(String, &'static str, usize, usize)>)> {
        let path = PathBuf::from(path);
        self.inner
            .file_scopes
            .get(&path)
            .map(|fs| {
                fs.scopes
                    .iter()
                    .map(|scope| {
                        let bindings: Vec<_> = scope
                            .bindings
                            .values()
                            .map(|b| (b.name.clone(), b.kind.as_str(), b.line, b.column))
                            .collect();
                        (scope.kind.as_str(), scope.start_line, scope.end_line, bindings)
                    })
                    .collect()
            })
            .unwrap_or_default()
    }

    /// Returns all references in a file as (target_qn, line, col, start_byte, end_byte, kind, in_annotation).
    #[pyo3(signature = (path, lexical=false))]
    fn references_in_file(&self, path: &str, lexical: bool) -> Vec<(String, usize, usize, usize, usize, &'static str, bool)> {
        let path = PathBuf::from(path);
        self.inner
            .file_scopes
            .get(&path)
            .map(|fs| {
                fs.references
                    .iter()
                    .map(|r| ((if lexical { &r.lexical_qn } else { &r.qn.name }).clone(), r.line, r.column, r.byte_offset, r.end_byte, r.kind.as_str(), r.in_annotation))
                    .collect()
            })
            .unwrap_or_default()
    }

    /// Plan token edits, then check that re-resolving the result preserves bindings.
    ///
    /// The planner itself is `ScopeResolver::rename_symbol_content_rs`, shared
    /// with the standalone binary.
    fn rename_symbol_content(&self, path: &str, source: &str, target: &str, new_name: &str) -> PyResult<String> {
        self.inner
            .rename_symbol_content_rs(std::path::Path::new(path), source, target, new_name)
            .map_err(pyo3::exceptions::PyValueError::new_err)
    }

    /// Positions of references resolved through an exact lexical import
    /// binding.  Local shadows of an imported spelling are excluded.
    fn import_bound_reference_positions(&self, path: &str) -> Vec<(usize, usize)> {
        let path = PathBuf::from(path);
        self.inner.file_scopes.get(&path).map(|fs| {
            fs.references.iter()
                .filter(|reference| reference.import_binding_id.is_some())
                .map(|reference| (reference.line, reference.column))
                .collect()
        }).unwrap_or_default()
    }

    /// Returns structured import statements in a file.
    ///
    /// Each entry is a dict with keys: module, level, names, start_byte,
    /// end_byte, start_line, end_line, is_plain.  ``start_line``/``end_line``
    /// are **0-indexed** (matching ``scopes_in_file``).  ``names`` is a list of
    /// (name, alias) tuples where alias may be None.  ``is_plain`` is true
    /// for plain ``import X`` statements, false for ``from X import Y``.
    fn structured_imports_in_file(&self, py: Python, path: &str) -> PyResult<Vec<Py<PyAny>>> {
        let path_buf = PathBuf::from(path);
        let fs = match self.inner.file_scopes.get(&path_buf) {
            Some(fs) => fs,
            None => return Ok(Vec::new()),
        };
        // Re-parse the file to get the tree (FileScope doesn't store it).
        let ext = path_buf.extension().and_then(|e| e.to_str()).unwrap_or("");
        let source = std::fs::read_to_string(&path_buf).unwrap_or_default();
        let tree = match crate::pattern::parse_by_extension(&source, ext) {
            Some(t) => t,
            None => return Ok(Vec::new()),
        };
        let _ = fs; // we only needed to verify the file was indexed

        let structured = self.inner.collect_structured_imports(&tree, &source);
        structured.iter().map(|si| structured_import_to_pydict(py, si)).collect()
    }

    /// Returns all identifier names with annotation context from a source string.
    ///
    /// Each entry is ``(name, in_annotation)``.  Includes every identifier
    /// node that is not the attribute-field of an attribute access and not
    /// a language keyword.  Works on a source string directly; the file does
    /// not need to be indexed.
    #[pyo3(signature = (source, ext=None))]
    fn collect_identifiers_from_source(
        &self,
        source: &str,
        ext: Option<&str>,
    ) -> Vec<(String, bool)> {
        let ext = ext.unwrap_or("py");
        let tree = match crate::pattern::parse_by_extension(source, ext) {
            Some(t) => t,
            None => return Vec::new(),
        };
        self.inner
            .collect_identifiers_with_annotation(&tree, source)
    }

    /// Returns structured imports from a source string.
    ///
    /// Like ``structured_imports_in_file`` but works on a source string
    /// directly without requiring the file to be indexed.
    #[pyo3(signature = (source, ext=None))]
    fn collect_structured_imports_from_source(
        &self,
        py: Python,
        source: &str,
        ext: Option<&str>,
    ) -> PyResult<Vec<Py<PyAny>>> {
        let ext = ext.unwrap_or("py");
        let tree = match crate::pattern::parse_by_extension(source, ext) {
            Some(t) => t,
            None => return Ok(Vec::new()),
        };
        let structured = self.inner.collect_structured_imports(&tree, source);
        structured.iter().map(|si| structured_import_to_pydict(py, si)).collect()
    }

    /// Returns all qualified name strings mentioned in a file (for pre-filter index).
    fn all_qnames_in_file(&self, path: &str) -> Vec<String> {
        let path = PathBuf::from(path);
        self.inner
            .file_scopes
            .get(&path)
            .map(|fs| fs.all_qnames.clone())
            .unwrap_or_default()
    }

    /// Returns all symbols defined in a file as a list of dicts.
    fn get_symbols(&self, py: Python, path: &str) -> PyResult<Vec<Py<PyAny>>> {
        let path = std::path::PathBuf::from(path);
        let symbols = self.inner.get_symbols(&path);
        let mut result = Vec::with_capacity(symbols.len());
        for sym in symbols {
            result.push(crate::symbols::symbol_to_pydict(py, &sym)?);
        }
        Ok(result)
    }
}
