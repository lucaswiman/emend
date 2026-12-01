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

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct IdentifierMappingRs {
    pub source_project: String,
    pub source_identifier: String,
    #[serde(default)]
    pub source_kind: String,
    #[serde(default)]
    pub target_project: String,
    #[serde(default)]
    pub target_identifier: String,
    #[serde(default)]
    pub target_kind: String,
    #[serde(default = "default_relationship")]
    pub relationship: String,
    #[serde(default = "default_confidence")]
    pub confidence: f64,
    #[serde(default = "default_provenance")]
    pub provenance: String,
    #[serde(default)]
    pub evidence: String,
}

fn default_relationship() -> String {
    "equivalent".to_string()
}
fn default_confidence() -> f64 {
    1.0
}
fn default_provenance() -> String {
    "manual".to_string()
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct ModuleMappingRs {
    pub module_prefix: String,
    #[serde(default)]
    pub repo: String,
    #[serde(default)]
    pub local_path: String,
    #[serde(default)]
    pub branch: String,
    #[serde(default)]
    pub subpath: String,
    #[serde(default = "default_provenance")]
    pub provenance: String,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct MappingsFileRs {
    #[serde(default)]
    pub mappings: Vec<IdentifierMappingRs>,
    #[serde(default)]
    pub module_mappings: Vec<ModuleMappingRs>,
}

impl MappingsFileRs {
    pub fn yaml_path(project_root: &Path) -> PathBuf {
        crate::store::resolve_shared_data_root_rs(project_root)
            .join(".emend")
            .join("mappings.yaml")
    }

    pub fn load(project_root: &Path) -> Self {
        let path = Self::yaml_path(project_root);
        let Ok(text) = std::fs::read_to_string(&path) else {
            return Self::default();
        };
        let Ok(val) = parse_yaml_to_json(&text) else {
            return Self::default();
        };
        serde_json::from_value(val).unwrap_or_default()
    }

    pub fn save(&self, project_root: &Path) -> Result<(), String> {
        let path = Self::yaml_path(project_root);
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
        }
        // Emit clean human-readable YAML
        let mut out = String::new();
        if !self.mappings.is_empty() {
            out.push_str("mappings:\n");
            for m in &self.mappings {
                out.push_str(&format!(
                    "- source_project: {}\n  source_identifier: {}\n",
                    yaml_quote(&m.source_project),
                    yaml_quote(&m.source_identifier)
                ));
                if !m.source_kind.is_empty() {
                    out.push_str(&format!("  source_kind: {}\n", yaml_quote(&m.source_kind)));
                }
                out.push_str(&format!(
                    "  target_project: {}\n  target_identifier: {}\n",
                    yaml_quote(&m.target_project),
                    yaml_quote(&m.target_identifier)
                ));
                if !m.target_kind.is_empty() {
                    out.push_str(&format!("  target_kind: {}\n", yaml_quote(&m.target_kind)));
                }
                if m.relationship != "equivalent" {
                    out.push_str(&format!("  relationship: {}\n", yaml_quote(&m.relationship)));
                }
                if (m.confidence - 1.0).abs() > f64::EPSILON {
                    out.push_str(&format!("  confidence: {}\n", m.confidence));
                }
                if m.provenance != "manual" {
                    out.push_str(&format!("  provenance: {}\n", yaml_quote(&m.provenance)));
                }
                if !m.evidence.is_empty() {
                    out.push_str(&format!("  evidence: {}\n", yaml_quote(&m.evidence)));
                }
            }
        }
        if !self.module_mappings.is_empty() {
            out.push_str("module_mappings:\n");
            for mm in &self.module_mappings {
                out.push_str(&format!(
                    "- module_prefix: {}\n",
                    yaml_quote(&mm.module_prefix)
                ));
                if !mm.repo.is_empty() {
                    out.push_str(&format!("  repo: {}\n", yaml_quote(&mm.repo)));
                }
                if !mm.local_path.is_empty() {
                    out.push_str(&format!("  local_path: {}\n", yaml_quote(&mm.local_path)));
                }
                if !mm.branch.is_empty() {
                    out.push_str(&format!("  branch: {}\n", yaml_quote(&mm.branch)));
                }
                if !mm.subpath.is_empty() {
                    out.push_str(&format!("  subpath: {}\n", yaml_quote(&mm.subpath)));
                }
                if mm.provenance != "manual" {
                    out.push_str(&format!("  provenance: {}\n", yaml_quote(&mm.provenance)));
                }
            }
        }
        if out.is_empty() {
            out.push_str("{}\n");
        }
        std::fs::write(&path, out).map_err(|e| e.to_string())
    }

    pub fn lookup(&self, query: &str) -> Vec<&IdentifierMappingRs> {
        self.mappings
            .iter()
            .filter(|m| m.source_identifier == query || m.target_identifier == query)
            .collect()
    }

    pub fn search(&self, query: &str) -> Vec<&IdentifierMappingRs> {
        let q = query.to_lowercase();
        self.mappings
            .iter()
            .filter(|m| {
                m.source_identifier.to_lowercase().contains(&q)
                    || m.target_identifier.to_lowercase().contains(&q)
                    || m.evidence.to_lowercase().contains(&q)
            })
            .collect()
    }
}

fn yaml_quote(s: &str) -> String {
    serde_json::to_string(s).unwrap_or_else(|_| format!("\"{s}\""))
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
