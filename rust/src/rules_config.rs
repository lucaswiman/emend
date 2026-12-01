//! Native Rust glob matcher, YAML rules/presets loader (`.emend/rules.yaml`),
//! and cross-service identifier/module mapping store (`.emend/mappings.yaml`).

use std::path::{Path, PathBuf};

use rustc_hash::FxHashMap;
use serde::{Deserialize, Serialize};
use yaml_rust2::{Yaml, YamlLoader};

#[cfg(feature = "python")]
use pyo3::prelude::*;

// ---------------------------------------------------------------------------
// Component-aware glob matching (exact port of checks/rules_config.py)
// ---------------------------------------------------------------------------

/// Match `text` against a single shell-style glob segment (Python `fnmatchcase`).
/// Supports `*`, `?`, `[seq]`, and `[!seq]`.
pub fn fnmatchcase_rs(text: &str, pattern: &str) -> bool {
    let t: Vec<char> = text.chars().collect();
    let p: Vec<char> = pattern.chars().collect();

    fn go(t: &[char], p: &[char], ti: usize, pi: usize, memo: &mut FxHashMap<(usize, usize), bool>) -> bool {
        if let Some(&res) = memo.get(&(ti, pi)) {
            return res;
        }
        let ans = if pi == p.len() {
            ti == t.len()
        } else if p[pi] == '*' {
            // Collapse consecutive `*`
            let mut next_pi = pi + 1;
            while next_pi < p.len() && p[next_pi] == '*' {
                next_pi += 1;
            }
            go(t, p, ti, next_pi, memo) || (ti < t.len() && go(t, p, ti + 1, pi, memo))
        } else if p[pi] == '?' {
            ti < t.len() && go(t, p, ti + 1, pi + 1, memo)
        } else if p[pi] == '[' {
            // Find closing `]` (matching Python fnmatch bracket rules)
            let mut j = pi + 1;
            if j < p.len() && p[j] == '!' {
                j += 1;
            }
            if j < p.len() && p[j] == ']' {
                j += 1;
            }
            while j < p.len() && p[j] != ']' {
                j += 1;
            }
            if j >= p.len() {
                // Literal '['
                ti < t.len() && t[ti] == '[' && go(t, p, ti + 1, pi + 1, memo)
            } else if ti >= t.len() {
                false
            } else {
                let negated = p[pi + 1] == '!';
                let start = if negated { pi + 2 } else { pi + 1 };
                let ch = t[ti];
                let mut matched = false;
                let mut k = start;
                while k < j {
                    if k + 2 < j && p[k + 1] == '-' {
                        if ch >= p[k] && ch <= p[k + 2] {
                            matched = true;
                        }
                        k += 3;
                    } else {
                        if ch == p[k] {
                            matched = true;
                        }
                        k += 1;
                    }
                }
                if negated {
                    matched = !matched;
                }
                matched && go(t, p, ti + 1, j + 1, memo)
            }
        } else {
            ti < t.len() && t[ti] == p[pi] && go(t, p, ti + 1, pi + 1, memo)
        };
        memo.insert((ti, pi), ans);
        ans
    }

    let mut memo = FxHashMap::default();
    go(&t, &p, 0, 0, &mut memo)
}

fn glob_matches_components(candidate: &str, pattern: &str) -> bool {
    let path_parts: Vec<&str> = candidate.split('/').filter(|s| !s.is_empty()).collect();
    let pat_parts: Vec<&str> = pattern.split('/').filter(|s| !s.is_empty()).collect();

    fn matches(
        path_parts: &[&str],
        pat_parts: &[&str],
        pi: usize,
        qi: usize,
        memo: &mut FxHashMap<(usize, usize), bool>,
    ) -> bool {
        if let Some(&res) = memo.get(&(pi, qi)) {
            return res;
        }
        let ans = if qi == pat_parts.len() {
            pi == path_parts.len()
        } else if pat_parts[qi] == "**" {
            matches(path_parts, pat_parts, pi, qi + 1, memo)
                || (pi < path_parts.len() && matches(path_parts, pat_parts, pi + 1, qi, memo))
        } else {
            pi < path_parts.len()
                && fnmatchcase_rs(path_parts[pi], pat_parts[qi])
                && matches(path_parts, pat_parts, pi + 1, qi + 1, memo)
        };
        memo.insert((pi, qi), ans);
        ans
    }

    let mut memo = FxHashMap::default();
    matches(&path_parts, &pat_parts, 0, 0, &mut memo)
}

/// Match `file_path` against `pattern` by path components with directory and `**`
/// semantics (exact mirror of `checks/rules_config.py::path_matches_glob`).
pub fn path_matches_glob_rs(
    file_path: &str,
    pattern: &str,
    project_root: Option<&str>,
) -> bool {
    let mut candidate = file_path.replace('\\', "/");
    let mut pat = pattern.replace('\\', "/");
    let cand_is_abs = Path::new(&candidate).is_absolute();
    let pat_is_abs = Path::new(&pat).is_absolute();

    if cand_is_abs && !pat_is_abs {
        if let Some(root) = project_root {
            let resolved_root =
                std::fs::canonicalize(root).unwrap_or_else(|_| PathBuf::from(root));
            if let Ok(rel) = Path::new(&candidate).strip_prefix(&resolved_root) {
                candidate = rel.to_string_lossy().replace('\\', "/");
            }
        }
    }

    // Plain directory patterns (no wildcard chars)
    if !pat.contains('*') && !pat.contains('?') && !pat.contains('[') {
        let clean_pat = pat.trim_matches('/');
        let clean_cand = candidate.trim_matches('/');
        return clean_cand == clean_pat
            || (clean_cand.len() > clean_pat.len()
                && clean_cand.starts_with(clean_pat)
                && clean_cand.as_bytes()[clean_pat.len()] == b'/');
    }

    // Unqualified globs (`*.py`) match any component
    if !pat.contains('/') && !pat_is_abs {
        return candidate.split('/').any(|part| fnmatchcase_rs(part, &pat));
    }

    if let Some(rest) = pat.strip_prefix("*/") {
        pat = format!("**/{rest}");
    }

    let stripped = candidate.trim_matches('/');
    let mut variants: Vec<String> = vec![stripped.to_string()];
    if !pat_is_abs {
        let comps: Vec<&str> = stripped.split('/').collect();
        for idx in 1..comps.len() {
            variants.push(comps[idx..].join("/"));
        }
    }
    variants.iter().any(|v| glob_matches_components(v, &pat))
}

// ---------------------------------------------------------------------------
// YAML -> serde_json::Value conversion (powered by yaml-rust2)
// ---------------------------------------------------------------------------

pub fn yaml_to_json(y: &Yaml) -> serde_json::Value {
    match y {
        Yaml::Null | Yaml::BadValue => serde_json::Value::Null,
        Yaml::Boolean(b) => serde_json::Value::Bool(*b),
        Yaml::Integer(i) => serde_json::Value::Number((*i).into()),
        Yaml::Real(s) => s
            .parse::<f64>()
            .ok()
            .and_then(serde_json::Number::from_f64)
            .map(serde_json::Value::Number)
            .unwrap_or_else(|| serde_json::Value::String(s.clone())),
        Yaml::String(s) => serde_json::Value::String(s.clone()),
        Yaml::Array(arr) => serde_json::Value::Array(arr.iter().map(yaml_to_json).collect()),
        Yaml::Hash(map) => {
            let mut obj = serde_json::Map::new();
            for (k, v) in map {
                let key = match k {
                    Yaml::String(s) => s.clone(),
                    Yaml::Integer(i) => i.to_string(),
                    Yaml::Boolean(b) => b.to_string(),
                    _ => continue,
                };
                obj.insert(key, yaml_to_json(v));
            }
            serde_json::Value::Object(obj)
        }
        Yaml::Alias(_) => serde_json::Value::Null,
    }
}

pub fn parse_yaml_to_json(yaml_text: &str) -> Result<serde_json::Value, String> {
    let docs = YamlLoader::load_from_str(yaml_text).map_err(|e| e.to_string())?;
    Ok(docs
        .first()
        .map(yaml_to_json)
        .unwrap_or(serde_json::Value::Null))
}

// ---------------------------------------------------------------------------
// Rules YAML loader (`.emend/rules.yaml`) for standalone CLI
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PatternRuleRs {
    pub name: String,
    pub find: String,
    pub message: String,
    pub replace: Option<String>,
    pub severity: String,
    pub inside: Option<String>,
    pub not_inside: Option<String>,
    pub files: Vec<String>,
    pub exclude_paths: Vec<String>,
    pub languages: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FlowRuleRs {
    pub name: String,
    pub message: String,
    pub severity: String,
    pub label: String,
    pub sources: Vec<String>,
    pub sinks: Vec<String>,
    pub sanitizers: Vec<String>,
    pub exclude_paths: Vec<String>,
    pub languages: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DatalogRuleRs {
    pub name: String,
    pub message: String,
    pub severity: String,
    pub query: String,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct CompiledRulesDocRs {
    pub patterns: Vec<PatternRuleRs>,
    pub flows: Vec<FlowRuleRs>,
    pub datalog: Vec<DatalogRuleRs>,
    pub check_deadcode: bool,
    pub check_duplicates: bool,
    pub top_excludes: Vec<String>,
}

fn json_str_list(v: Option<&serde_json::Value>) -> Vec<String> {
    match v {
        Some(serde_json::Value::String(s)) => vec![s.clone()],
        Some(serde_json::Value::Array(arr)) => arr
            .iter()
            .filter_map(|x| x.as_str().map(str::to_string))
            .collect(),
        _ => Vec::new(),
    }
}

fn yaml_key<'a>(obj: &'a serde_json::Map<String, serde_json::Value>, snake: &str) -> Option<&'a serde_json::Value> {
    let kebab = snake.replace('_', "-");
    obj.get(snake).or_else(|| obj.get(&kebab))
}

/// Load `.emend/rules.yaml` (or explicit path) into a `CompiledRulesDocRs`.
pub fn load_rules_doc_rs(path: &Path) -> Result<CompiledRulesDocRs, String> {
    let text = std::fs::read_to_string(path).map_err(|e| e.to_string())?;
    let val = parse_yaml_to_json(&text)?;
    let Some(root) = val.as_object() else {
        return Err("Rules document must be a mapping".to_string());
    };

    let mut doc = CompiledRulesDocRs {
        top_excludes: json_str_list(yaml_key(root, "exclude_paths")),
        ..Default::default()
    };

    if yaml_key(root, "deadcode").is_some() {
        doc.check_deadcode = true;
    }
    if yaml_key(root, "duplicate_code").is_some() {
        doc.check_duplicates = true;
    }

    if let Some(rules_val) = root.get("rules") {
        let Some(rules_map) = rules_val.as_object() else {
            return Err("'rules' must be a mapping of rule name to rule definition".to_string());
        };
        for (name, def_val) in rules_map {
            let Some(def) = def_val.as_object() else {
                continue;
            };
            if def.get("enabled").and_then(|v| v.as_bool()) == Some(false) {
                continue;
            }
            let severity = def
                .get("severity")
                .and_then(|v| v.as_str())
                .unwrap_or("warning")
                .to_string();
            let message = def
                .get("message")
                .and_then(|v| v.as_str())
                .unwrap_or(name)
                .to_string();
            let mut excludes = doc.top_excludes.clone();
            excludes.extend(json_str_list(yaml_key(def, "exclude_paths")));
            let files = json_str_list(def.get("files"));
            let languages = json_str_list(def.get("languages"));

            if let Some(find) = def.get("find").and_then(|v| v.as_str()) {
                doc.patterns.push(PatternRuleRs {
                    name: name.clone(),
                    find: find.to_string(),
                    message,
                    replace: def.get("replace").and_then(|v| v.as_str()).map(str::to_string),
                    severity,
                    inside: yaml_key(def, "within")
                        .or_else(|| yaml_key(def, "inside"))
                        .and_then(|v| v.as_str())
                        .map(str::to_string),
                    not_inside: yaml_key(def, "not_within")
                        .or_else(|| yaml_key(def, "not_inside"))
                        .and_then(|v| v.as_str())
                        .map(str::to_string),
                    files,
                    exclude_paths: excludes,
                    languages,
                });
            } else if yaml_key(def, "flows_from").is_some() && yaml_key(def, "flows_to").is_some() {
                doc.flows.push(FlowRuleRs {
                    name: name.clone(),
                    message,
                    severity,
                    label: def
                        .get("label")
                        .and_then(|v| v.as_str())
                        .unwrap_or(name)
                        .to_string(),
                    sources: json_str_list(yaml_key(def, "flows_from")),
                    sinks: json_str_list(yaml_key(def, "flows_to")),
                    sanitizers: json_str_list(yaml_key(def, "not_through")),
                    exclude_paths: excludes,
                    languages,
                });
            } else if let Some(q) = def
                .get("cozoscript")
                .or_else(|| def.get("query"))
                .and_then(|v| v.as_str())
            {
                doc.datalog.push(DatalogRuleRs {
                    name: name.clone(),
                    message,
                    severity,
                    query: q.to_string(),
                });
            }
        }
    }

    Ok(doc)
}

// ---------------------------------------------------------------------------
// MappingStore (`.emend/mappings.yaml`) for standalone CLI
// ---------------------------------------------------------------------------
//
// The file belongs to the user and is shared with the Python CLI
// (`knowledge.py::MappingStore`), so this store keeps the parsed document and
// edits only the two lists it understands: `identifier_mappings` and
// `module_mappings`. Other keys, unknown fields of an entry and the order of
// everything survive a rewrite. A file that cannot be read or parsed is never
// rewritten.

const IDENTIFIER_MAPPINGS_KEY: &str = "identifier_mappings";
const MODULE_MAPPINGS_KEY: &str = "module_mappings";

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct IdentifierMappingRs {
    pub source_project: String,
    pub source_identifier: String,
    pub source_kind: String,
    pub target_project: String,
    pub target_identifier: String,
    pub target_kind: String,
    pub relationship: String,
    pub confidence: f64,
    pub provenance: String,
    pub evidence: String,
    pub metadata: serde_json::Value,
}

impl Default for IdentifierMappingRs {
    fn default() -> Self {
        Self {
            source_project: String::new(),
            source_identifier: String::new(),
            source_kind: String::new(),
            target_project: String::new(),
            target_identifier: String::new(),
            target_kind: String::new(),
            relationship: "equivalent".to_string(),
            confidence: 1.0,
            provenance: "manual".to_string(),
            evidence: String::new(),
            metadata: serde_json::Value::Object(serde_json::Map::new()),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ModuleMappingRs {
    pub module_prefix: String,
    pub repo: String,
    pub local_path: String,
    pub branch: String,
    pub subpath: String,
    pub provenance: String,
    pub metadata: serde_json::Value,
}

impl Default for ModuleMappingRs {
    fn default() -> Self {
        Self {
            module_prefix: String::new(),
            repo: String::new(),
            local_path: String::new(),
            branch: String::new(),
            subpath: String::new(),
            provenance: "manual".to_string(),
            metadata: serde_json::Value::Object(serde_json::Map::new()),
        }
    }
}

fn ykey(name: &str) -> Yaml {
    Yaml::String(name.to_string())
}

fn ystr(entry: &yaml_rust2::yaml::Hash, name: &str) -> Option<String> {
    match entry.get(&ykey(name))? {
        Yaml::String(s) => Some(s.clone()),
        Yaml::Integer(i) => Some(i.to_string()),
        Yaml::Real(r) => Some(r.clone()),
        Yaml::Boolean(b) => Some(b.to_string()),
        _ => None,
    }
}

fn yaml_metadata(entry: &yaml_rust2::yaml::Hash) -> serde_json::Value {
    match entry.get(&ykey("metadata")) {
        Some(value @ Yaml::Hash(_)) => yaml_to_json(value),
        _ => serde_json::Value::Object(serde_json::Map::new()),
    }
}

fn identifier_mapping_from_yaml(entry: &yaml_rust2::yaml::Hash) -> IdentifierMappingRs {
    let defaults = IdentifierMappingRs::default();
    IdentifierMappingRs {
        source_project: ystr(entry, "source_project").unwrap_or_default(),
        source_identifier: ystr(entry, "source_identifier").unwrap_or_default(),
        source_kind: ystr(entry, "source_kind").unwrap_or_default(),
        target_project: ystr(entry, "target_project").unwrap_or_default(),
        target_identifier: ystr(entry, "target_identifier").unwrap_or_default(),
        target_kind: ystr(entry, "target_kind").unwrap_or_default(),
        relationship: ystr(entry, "relationship").unwrap_or(defaults.relationship),
        confidence: match entry.get(&ykey("confidence")) {
            Some(Yaml::Real(r)) => r.parse().unwrap_or(defaults.confidence),
            Some(Yaml::Integer(i)) => *i as f64,
            _ => defaults.confidence,
        },
        provenance: ystr(entry, "provenance").unwrap_or(defaults.provenance),
        evidence: ystr(entry, "evidence").unwrap_or_default(),
        metadata: yaml_metadata(entry),
    }
}

fn module_mapping_from_yaml(entry: &yaml_rust2::yaml::Hash) -> ModuleMappingRs {
    ModuleMappingRs {
        module_prefix: ystr(entry, "module_prefix").unwrap_or_default(),
        repo: ystr(entry, "repo").unwrap_or_default(),
        local_path: ystr(entry, "path")
            .or_else(|| ystr(entry, "local_path"))
            .unwrap_or_default(),
        branch: ystr(entry, "branch").unwrap_or_default(),
        subpath: ystr(entry, "subpath").unwrap_or_default(),
        provenance: ystr(entry, "provenance").unwrap_or_else(|| "manual".to_string()),
        metadata: yaml_metadata(entry),
    }
}

/// Serialize like `knowledge.py::_identifier_mapping_to_yaml`: defaults are omitted.
fn identifier_mapping_to_yaml(m: &IdentifierMappingRs) -> Yaml {
    let mut entry = yaml_rust2::yaml::Hash::new();
    let mut put = |key: &str, value: &str| {
        entry.insert(ykey(key), Yaml::String(value.to_string()));
    };
    put("source_project", &m.source_project);
    put("source_identifier", &m.source_identifier);
    if !m.source_kind.is_empty() {
        put("source_kind", &m.source_kind);
    }
    put("target_project", &m.target_project);
    put("target_identifier", &m.target_identifier);
    if !m.target_kind.is_empty() {
        put("target_kind", &m.target_kind);
    }
    if m.relationship != "equivalent" {
        put("relationship", &m.relationship);
    }
    if m.provenance != "manual" {
        put("provenance", &m.provenance);
    }
    if !m.evidence.is_empty() {
        put("evidence", &m.evidence);
    }
    if (m.confidence - 1.0).abs() > f64::EPSILON {
        entry.insert(ykey("confidence"), Yaml::Real(m.confidence.to_string()));
    }
    Yaml::Hash(entry)
}

/// Serialize like `knowledge.py::_module_mapping_to_yaml` (the directory key is `path`).
fn module_mapping_to_yaml(m: &ModuleMappingRs) -> Yaml {
    let mut entry = yaml_rust2::yaml::Hash::new();
    let mut put = |key: &str, value: &str| {
        entry.insert(ykey(key), Yaml::String(value.to_string()));
    };
    put("module_prefix", &m.module_prefix);
    for (key, value) in [
        ("repo", &m.repo),
        ("path", &m.local_path),
        ("branch", &m.branch),
        ("subpath", &m.subpath),
    ] {
        if !value.is_empty() {
            put(key, value);
        }
    }
    if m.provenance != "manual" {
        put("provenance", &m.provenance);
    }
    Yaml::Hash(entry)
}

/// The parsed `.emend/mappings.yaml` document.
#[derive(Debug, Clone)]
pub struct MappingsFileRs {
    path: PathBuf,
    doc: yaml_rust2::yaml::Hash,
}

impl MappingsFileRs {
    pub fn yaml_path(project_root: &Path) -> PathBuf {
        crate::store::resolve_shared_data_root_rs(project_root)
            .join(".emend")
            .join("mappings.yaml")
    }

    /// Load the store. A missing or empty file is an empty store; a file that
    /// cannot be read, parsed, or is not a mapping is an error, so that a
    /// later save cannot replace content this code failed to understand.
    pub fn load(project_root: &Path) -> Result<Self, String> {
        let path = Self::yaml_path(project_root);
        if !path.exists() {
            return Ok(Self { path, doc: yaml_rust2::yaml::Hash::new() });
        }
        let text = std::fs::read_to_string(&path)
            .map_err(|e| format!("cannot read {}: {e}", path.display()))?;
        let mut docs = YamlLoader::load_from_str(&text)
            .map_err(|e| format!("cannot parse {}: {e}", path.display()))?;
        if docs.len() > 1 {
            return Err(format!("{} holds more than one YAML document", path.display()));
        }
        let doc = match docs.pop() {
            None | Some(Yaml::Null) => yaml_rust2::yaml::Hash::new(),
            Some(Yaml::Hash(h)) => h,
            Some(_) => return Err(format!("{} is not a YAML mapping", path.display())),
        };
        for key in [IDENTIFIER_MAPPINGS_KEY, MODULE_MAPPINGS_KEY] {
            if !matches!(doc.get(&ykey(key)), None | Some(Yaml::Array(_)) | Some(Yaml::Null)) {
                return Err(format!("`{key}` in {} is not a list", path.display()));
            }
        }
        Ok(Self { path, doc })
    }

    fn entries(&self, key: &str) -> impl Iterator<Item = &yaml_rust2::yaml::Hash> {
        let items = match self.doc.get(&ykey(key)) {
            Some(Yaml::Array(items)) => items.as_slice(),
            _ => &[],
        };
        items.iter().filter_map(|item| match item {
            Yaml::Hash(entry) => Some(entry),
            _ => None,
        })
    }

    fn list_mut(&mut self, key: &str) -> &mut Vec<Yaml> {
        // Not `entry().or_insert_with()`: on this map that moves an existing
        // key to the end, reordering the user's file.
        let key = ykey(key);
        if !matches!(self.doc.get(&key), Some(Yaml::Array(_))) {
            // `load` only admits a list or null here; null becomes a list in place.
            match self.doc.get_mut(&key) {
                Some(slot) => *slot = Yaml::Array(Vec::new()),
                None => {
                    self.doc.insert(key.clone(), Yaml::Array(Vec::new()));
                }
            }
        }
        match self.doc.get_mut(&key) {
            Some(Yaml::Array(items)) => items,
            _ => unreachable!("the key was just made a list"),
        }
    }

    pub fn identifier_mappings(&self) -> Vec<IdentifierMappingRs> {
        self.entries(IDENTIFIER_MAPPINGS_KEY)
            .map(identifier_mapping_from_yaml)
            .collect()
    }

    pub fn module_mappings(&self) -> Vec<ModuleMappingRs> {
        self.entries(MODULE_MAPPINGS_KEY)
            .map(module_mapping_from_yaml)
            .collect()
    }

    pub fn add_mapping(&mut self, mapping: &IdentifierMappingRs) {
        self.list_mut(IDENTIFIER_MAPPINGS_KEY)
            .push(identifier_mapping_to_yaml(mapping));
    }

    /// Add a module mapping, replacing an existing one with the same prefix.
    pub fn add_module_mapping(&mut self, mapping: &ModuleMappingRs) {
        let new_entry = module_mapping_to_yaml(mapping);
        let list = self.list_mut(MODULE_MAPPINGS_KEY);
        let existing = list.iter_mut().find(|item| {
            matches!(item, Yaml::Hash(entry)
                if ystr(entry, "module_prefix").as_deref() == Some(mapping.module_prefix.as_str()))
        });
        match existing {
            Some(slot) => *slot = new_entry,
            None => list.push(new_entry),
        }
    }

    /// Remove identifier mappings for `source` (and `target`, when given).
    /// Returns how many were removed.
    pub fn remove_mappings(&mut self, source: &str, target: Option<&str>) -> usize {
        let list = self.list_mut(IDENTIFIER_MAPPINGS_KEY);
        let before = list.len();
        list.retain(|item| {
            let Yaml::Hash(entry) = item else { return true };
            ystr(entry, "source_identifier").as_deref() != Some(source)
                || target.is_some_and(|t| ystr(entry, "target_identifier").as_deref() != Some(t))
        });
        before - list.len()
    }

    /// Remove module mappings for `prefix` (and `repo`, when given).
    pub fn remove_module_mappings(&mut self, prefix: &str, repo: Option<&str>) -> usize {
        let list = self.list_mut(MODULE_MAPPINGS_KEY);
        let before = list.len();
        list.retain(|item| {
            let Yaml::Hash(entry) = item else { return true };
            ystr(entry, "module_prefix").as_deref() != Some(prefix)
                || repo.is_some_and(|r| ystr(entry, "repo").as_deref() != Some(r))
        });
        before - list.len()
    }

    /// Write the document back through a temporary file and a rename.
    pub fn save(&self) -> Result<(), String> {
        if let Some(parent) = self.path.parent() {
            std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
        }
        let mut out = String::new();
        if self.doc.is_empty() {
            out.push_str("{}");
        } else {
            let mut emitter = yaml_rust2::YamlEmitter::new(&mut out);
            emitter
                .dump(&Yaml::Hash(self.doc.clone()))
                .map_err(|e| format!("cannot serialise mappings: {e:?}"))?;
        }
        let body = out.strip_prefix("---\n").unwrap_or(&out);
        let mut text = body.to_string();
        if !text.ends_with('\n') {
            text.push('\n');
        }
        crate::refactor::write_file_atomic_rs(&self.path, &text)
    }

    pub fn lookup(&self, query: &str) -> Vec<IdentifierMappingRs> {
        self.identifier_mappings()
            .into_iter()
            .filter(|m| m.source_identifier == query || m.target_identifier == query)
            .collect()
    }

    pub fn search(&self, query: &str) -> Vec<IdentifierMappingRs> {
        let q = query.to_lowercase();
        self.identifier_mappings()
            .into_iter()
            .filter(|m| {
                m.source_identifier.to_lowercase().contains(&q)
                    || m.target_identifier.to_lowercase().contains(&q)
                    || m.evidence.to_lowercase().contains(&q)
            })
            .collect()
    }
}

// ---------------------------------------------------------------------------
// PyO3 entry points
// ---------------------------------------------------------------------------

#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (file_path, pattern, project_root=None))]
pub fn path_matches_glob_native(
    file_path: &str,
    pattern: &str,
    project_root: Option<&str>,
) -> bool {
    path_matches_glob_rs(file_path, pattern, project_root)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn glob_matching_semantics() {
        assert!(path_matches_glob_rs("src/main.py", "src/**/*.py", None));
        assert!(path_matches_glob_rs("src/a/b/main.py", "src/**/*.py", None));
        assert!(path_matches_glob_rs("tests/unit/test_a.py", "tests", None));
        assert!(!path_matches_glob_rs("tests_helper.py", "tests", None));
        assert!(path_matches_glob_rs("/abs/proj/src/foo.py", "*/src/*.py", None));
        assert!(path_matches_glob_rs("a/b/foo.py", "*.py", None));
    }

    #[test]
    fn yaml_rules_parsing() {
        let yaml = r#"
exclude_paths: ["tests"]
rules:
  no-eval:
    find: "eval($X)"
    message: "Do not use eval"
    severity: error
  sql-inj:
    flows-from: "request.args.get($X)"
    flows-to: "cursor.execute($Y)"
    message: "SQL injection"
"#;
        let v = parse_yaml_to_json(yaml).unwrap();
        assert_eq!(v["rules"]["no-eval"]["find"], "eval($X)");
        assert_eq!(v["rules"]["sql-inj"]["flows-to"], "cursor.execute($Y)");
    }
}
