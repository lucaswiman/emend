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
    // ReadDir preserves a leading "./" in paths. Directory walks, single
    // files and rule patterns must use the same spelling for exact exclusions.
    fn normalized(path: &str) -> String {
        let text = path.replace('\\', "/");
        if text.starts_with("./") || text.contains("/./") || text.contains("//") {
            let clean: PathBuf = Path::new(&text).components()
                .filter(|c| *c != std::path::Component::CurDir)
                .collect();
            clean.to_string_lossy().replace('\\', "/")
        } else {
            text
        }
    }
    let mut candidate = normalized(file_path);
    let mut pat = normalized(pattern);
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

fn yaml_key_text(k: &Yaml) -> Option<String> {
    match k {
        Yaml::String(s) => Some(s.clone()),
        Yaml::Integer(i) => Some(i.to_string()),
        Yaml::Boolean(b) => Some(b.to_string()),
        Yaml::Real(r) => Some(r.clone()),
        _ => None,
    }
}

/// Convert a YAML value to JSON, applying YAML merge keys (`<<: *anchor` and
/// `<<: [*a, *b]`) the way PyYAML's `safe_load` does: explicit keys win over
/// merged ones, and earlier merge sources win over later ones.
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
            let mut merged: Vec<serde_json::Value> = Vec::new();
            for (k, v) in map {
                if matches!(k, Yaml::String(s) if s == "<<") {
                    match yaml_to_json(v) {
                        serde_json::Value::Array(sources) => merged.extend(sources),
                        source => merged.push(source),
                    }
                    continue;
                }
                let Some(key) = yaml_key_text(k) else { continue };
                obj.insert(key, yaml_to_json(v));
            }
            for source in merged {
                if let serde_json::Value::Object(source) = source {
                    for (k, v) in source {
                        obj.entry(k).or_insert(v);
                    }
                }
            }
            serde_json::Value::Object(obj)
        }
        Yaml::Alias(_) => serde_json::Value::Null,
    }
}

fn load_single_yaml(yaml_text: &str) -> Result<Yaml, String> {
    let mut docs = YamlLoader::load_from_str(yaml_text).map_err(|e| e.to_string())?;
    if docs.len() > 1 {
        return Err("expected a single YAML document, found several".to_string());
    }
    Ok(docs.pop().unwrap_or(Yaml::Null))
}

pub fn parse_yaml_to_json(yaml_text: &str) -> Result<serde_json::Value, String> {
    Ok(yaml_to_json(&load_single_yaml(yaml_text)?))
}

/// Keys of a mapping in document order (JSON objects here are sorted).
fn yaml_key_order(root: &Yaml, section: &str) -> Vec<String> {
    let Yaml::Hash(top) = root else { return Vec::new() };
    match top.get(&Yaml::String(section.to_string())) {
        Some(Yaml::Hash(map)) => map.keys().filter_map(yaml_key_text).collect(),
        _ => Vec::new(),
    }
}

// ---------------------------------------------------------------------------
// Rules YAML loader (`.emend/rules.yaml`) for standalone CLI
// ---------------------------------------------------------------------------
//
// The reference is `checks/rules_config.py::compile_rules_document`. Whatever
// that compiler gives a meaning to is either evaluated here or recorded in
// `CompiledRulesDocRs::unsupported_*`, so a caller can refuse to report a
// result it did not fully compute. Keys the Python compiler ignores are
// ignored here too.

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
    pub sources: Vec<String>,
    pub sinks: Vec<String>,
    pub sanitizers: Vec<String>,
    pub files: Vec<String>,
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

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DeadcodeRuleRs {
    pub name: String,
    pub message: String,
    pub kind: Option<String>,
    pub include_private: bool,
    pub entry_point_decorators: Vec<String>,
    pub entry_point_names: Vec<String>,
    pub exclude_paths: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DuplicateRuleRs {
    pub message: String,
    pub mode: String,
    pub min_lines: usize,
    pub min_score: f64,
    pub cross_file_only: bool,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct CompiledRulesDocRs {
    pub patterns: Vec<PatternRuleRs>,
    pub flows: Vec<FlowRuleRs>,
    pub datalog: Vec<DatalogRuleRs>,
    pub deadcode: Option<DeadcodeRuleRs>,
    pub duplicates: Option<DuplicateRuleRs>,
    /// Rule configuration (`rules`, `deadcode`, `duplicate-code`) that the
    /// native binary cannot evaluate. `lint`, `check` and `analyze trace`
    /// must not report a clean result while this is non-empty.
    pub unsupported_rules: Vec<String>,
    /// `policies:` entries; none of the policy check kinds are evaluated natively.
    pub unsupported_policies: Vec<String>,
    /// `trace:` / `taint:` / `presets:` configuration, which `analyze trace`
    /// would have to evaluate.
    pub unsupported_trace: Vec<String>,
}

type JsonMap = serde_json::Map<String, serde_json::Value>;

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

/// Select the same input files for the native CLI and MCP.
pub(crate) fn rule_files(
    files: &[String],
    languages: &[String],
    globs: &[String],
    exclude: &[String],
    root: &str,
) -> Vec<String> {
    files
        .iter()
        .filter(|f| languages.is_empty() || crate::store::source_language(Path::new(f))
            .is_some_and(|lang| languages.iter().any(|l| l == lang)))
        .filter(|f| globs.is_empty() || globs.iter().any(|g| path_matches_glob_rs(f, g, Some(root))))
        .filter(|f| !exclude.iter().any(|g| path_matches_glob_rs(f, g, Some(root))))
        .cloned()
        .collect()
}

/// An absent inclusion filter selects everything. Never treat a malformed
/// or conflicting filter as absent, especially for migrations.
fn rule_filter(
    settings: &JsonMap, what: &str, aliases: &[&str], unsupported: &mut Vec<String>,
) -> Vec<String> {
    let mut fields = aliases.iter().filter_map(|key| settings.get(*key).map(|v| (*key, v)));
    let Some((key, value)) = fields.next() else { return Vec::new() };
    let valid = |v: &serde_json::Value| v.as_str().is_some_and(|s| !s.trim().is_empty());
    let usable = match value.as_array() {
        Some(items) => (key.starts_with("exclude") || !items.is_empty()) && items.iter().all(valid),
        None => valid(value),
    };
    if !usable || fields.next().is_some() {
        unsupported.push(format!("{what}.{key} (expected one filter with nonempty strings)"));
    }
    json_str_list(Some(value))
}

/// Look a key up in its `snake_case` or `kebab-case` spelling.
fn yaml_key<'a>(obj: &'a JsonMap, snake: &str) -> Option<&'a serde_json::Value> {
    let kebab = snake.replace('_', "-");
    obj.get(snake).or_else(|| obj.get(&kebab))
}

fn has_key(obj: &JsonMap, snake: &str) -> bool {
    yaml_key(obj, snake).is_some()
}

/// Python's `bool(value)` for a value PyYAML would have loaded.
///
/// PyYAML resolves the YAML 1.1 words `yes/no/on/off` to booleans; this
/// parser leaves them as strings, so they are resolved here.
fn truthy(v: Option<&serde_json::Value>, default: bool) -> bool {
    match v {
        None => default,
        Some(serde_json::Value::Null) => false,
        Some(serde_json::Value::Bool(b)) => *b,
        Some(serde_json::Value::Number(n)) => n.as_f64().is_some_and(|x| x != 0.0),
        Some(serde_json::Value::String(s)) => match s.to_ascii_lowercase().as_str() {
            "yes" | "on" | "true" => true,
            "no" | "off" | "false" | "" => false,
            _ => true,
        },
        Some(serde_json::Value::Array(a)) => !a.is_empty(),
        Some(serde_json::Value::Object(o)) => !o.is_empty(),
    }
}

fn is_empty_section(v: &serde_json::Value) -> bool {
    match v {
        serde_json::Value::Null => true,
        serde_json::Value::Array(a) => a.is_empty(),
        serde_json::Value::Object(o) => o.is_empty(),
        _ => false,
    }
}

/// Expand `{name}` macro references, one pass per macro in definition order.
fn expand_macros(text: &str, macros: &[(String, String)]) -> String {
    let mut expanded = text.to_string();
    for (name, replacement) in macros {
        expanded = expanded.replace(&format!("{{{name}}}"), replacement);
    }
    expanded
}

fn scalar_text(v: &serde_json::Value) -> Option<String> {
    match v {
        serde_json::Value::String(s) => Some(s.clone()),
        serde_json::Value::Number(n) => Some(n.to_string()),
        serde_json::Value::Bool(b) => Some(b.to_string()),
        _ => None,
    }
}

/// One flow endpoint: a pattern string, or `{pattern: ...}` with nothing else.
fn flow_endpoint(
    value: &serde_json::Value,
    macros: &[(String, String)],
    what: &str,
    unsupported: &mut Vec<String>,
) -> Option<String> {
    let check_effect = |expanded: &str, unsupported: &mut Vec<String>| -> bool {
        let trimmed = expanded.trim();
        if let Some((pred, _)) = trimmed.split_once('(') {
            if trimmed.ends_with(')') && matches!(pred.trim(), "writes" | "reads") {
                unsupported.push(format!("{what} (inline effect predicate `{trimmed}`)"));
                return true;
            }
        }
        false
    };
    match value {
        serde_json::Value::String(s) => {
            let expanded = expand_macros(s, macros);
            if check_effect(&expanded, unsupported) {
                None
            } else {
                Some(expanded)
            }
        }
        serde_json::Value::Object(o) => {
            for key in o.keys().filter(|k| k.as_str() != "pattern") {
                unsupported.push(format!("{what}.{key} (endpoint effects and type constraints)"));
            }
            o.get("pattern")
                .and_then(|p| p.as_str())
                .and_then(|p| {
                    let expanded = expand_macros(p, macros);
                    if check_effect(&expanded, unsupported) {
                        None
                    } else {
                        Some(expanded)
                    }
                })
        }
        _ => {
            unsupported.push(format!("{what} (expected one pattern)"));
            None
        }
    }
}

fn compile_deadcode(
    raw: &serde_json::Value,
    name: &str,
    what: &str,
    unsupported: &mut Vec<String>,
) -> Result<Option<DeadcodeRuleRs>, String> {
    let empty = JsonMap::new();
    let values = match raw {
        serde_json::Value::Null => return Ok(None),
        serde_json::Value::Bool(false) => return Ok(None),
        serde_json::Value::Bool(true) => &empty,
        serde_json::Value::Object(o) => o,
        serde_json::Value::String(s) => {
            // `deadcode: off` is a boolean to PyYAML.
            return match s.to_ascii_lowercase().as_str() {
                "no" | "off" => Ok(None),
                "yes" | "on" => compile_deadcode(&serde_json::Value::Bool(true), name, what, unsupported),
                _ => Err(format!("`{what}` must be a mapping or a boolean")),
            };
        }
        _ => return Err(format!("`{what}` must be a mapping or a boolean")),
    };
    if !truthy(values.get("enabled"), true) {
        return Ok(None);
    }
    // Options the native analysis has no counterpart for. Naming them keeps a
    // configured exclusion from silently not applying.
    for key in ["exclude_references_from", "options"] {
        if yaml_key(values, key).is_some_and(|v| !is_empty_section(v)) {
            unsupported.push(format!("{what}.{}", key.replace('_', "-")));
        }
    }
    if truthy(yaml_key(values, "include_test_references"), false)
        || !truthy(yaml_key(values, "exclude_test_references"), true)
    {
        unsupported.push(format!("{what}.include-test-references"));
    }
    for key in ["strings_count_as_references", "unused_modules"] {
        if yaml_key(values, key).is_some_and(|v| truthy(Some(v), true)) {
            unsupported.push(format!("{what}.{}", key.replace('_', "-")));
        }
    }
    let mut decorators = json_str_list(yaml_key(values, "entry_point_decorators"));
    let mut names = json_str_list(yaml_key(values, "entry_point_names"));
    if let Some(serde_json::Value::Object(entry_points)) = yaml_key(values, "entry_points") {
        if decorators.is_empty() {
            decorators = json_str_list(entry_points.get("decorators"));
        }
        if names.is_empty() {
            names = json_str_list(entry_points.get("names"));
        }
    }
    Ok(Some(DeadcodeRuleRs {
        name: name.to_string(),
        message: values
            .get("message")
            .and_then(scalar_text)
            .unwrap_or_else(|| "Symbol appears to be unused".to_string()),
        kind: values.get("kind").and_then(scalar_text),
        include_private: truthy(yaml_key(values, "include_private"), true),
        entry_point_decorators: decorators,
        entry_point_names: names,
        exclude_paths: json_str_list(yaml_key(values, "exclude_paths")),
    }))
}

fn compile_duplicates(
    raw: &serde_json::Value,
    what: &str,
    unsupported: &mut Vec<String>,
) -> Result<Option<DuplicateRuleRs>, String> {
    let empty = JsonMap::new();
    let values = match raw {
        serde_json::Value::Null | serde_json::Value::Bool(false) => return Ok(None),
        serde_json::Value::Bool(true) => &empty,
        serde_json::Value::Object(o) => o,
        serde_json::Value::String(s) if matches!(s.to_ascii_lowercase().as_str(), "no" | "off") => {
            return Ok(None)
        }
        serde_json::Value::String(s) if matches!(s.to_ascii_lowercase().as_str(), "yes" | "on") => &empty,
        _ => return Err(format!("`{what}` must be a mapping or a boolean")),
    };
    if !truthy(values.get("enabled"), true) {
        return Ok(None);
    }
    if values.get("options").is_some_and(|v| !is_empty_section(v)) {
        unsupported.push(format!("{what}.options"));
    }
    let mode = values
        .get("mode")
        .and_then(scalar_text)
        .unwrap_or_else(|| "all".to_string());
    if !matches!(mode.as_str(), "all" | "exact" | "sequence") {
        return Err(format!("`{what}.mode` must be all, exact or sequence, not {mode:?}"));
    }
    let number = |key: &str, default: f64| -> Result<f64, String> {
        match yaml_key(values, key) {
            None | Some(serde_json::Value::Null) => Ok(default),
            Some(v) => v
                .as_f64()
                .ok_or_else(|| format!("`{what}.{key}` must be a number")),
        }
    };
    Ok(Some(DuplicateRuleRs {
        message: values
            .get("message")
            .and_then(scalar_text)
            .unwrap_or_else(|| "Duplicate code detected".to_string()),
        mode,
        min_lines: number("min_lines", 5.0)?.max(0.0) as usize,
        min_score: number("min_score", 50.0)?,
        cross_file_only: truthy(yaml_key(values, "cross_file_only"), true),
    }))
}

/// Compile a parsed rules document.
pub fn compile_rules_doc_rs(root: &Yaml) -> Result<CompiledRulesDocRs, String> {
    let val = yaml_to_json(root);
    let top = match &val {
        serde_json::Value::Null => return Ok(CompiledRulesDocRs::default()),
        serde_json::Value::Object(o) => o,
        _ => return Err("Rules document must be a mapping".to_string()),
    };
    let mut doc = CompiledRulesDocRs::default();

    // `macros` in definition order: an expansion may mention a later macro.
    let macro_values = top.get("macros").and_then(|v| v.as_object());
    let mut macros: Vec<(String, String)> = Vec::new();
    if let Some(values) = macro_values {
        let mut names = yaml_key_order(root, "macros");
        names.extend(values.keys().filter(|k| !names.contains(*k)).cloned().collect::<Vec<_>>());
        for name in names {
            if let Some(text) = values.get(&name).and_then(scalar_text) {
                macros.push((name, text));
            }
        }
    }
    let exclude_keys = ["exclude_paths", "exclude-paths"];
    let top_excludes = rule_filter(top, "config", &exclude_keys, &mut doc.unsupported_rules);

    let rules = match top.get("rules") {
        None | Some(serde_json::Value::Null) => None,
        Some(serde_json::Value::Object(o)) => Some(o),
        Some(_) => {
            return Err(
                "'rules' must map each rule name to its settings, as in \
                 {my-rule: {find: ..., message: ...}}"
                    .to_string(),
            )
        }
    };
    let mut embedded_deadcode = None;
    if let Some(rules) = rules {
        let mut names = yaml_key_order(root, "rules");
        names.retain(|n| rules.contains_key(n));
        names.extend(rules.keys().filter(|k| !names.contains(*k)).cloned().collect::<Vec<_>>());
        for name in &names {
            let Some(def) = rules[name].as_object() else {
                return Err(format!(
                    "rule {name:?} must be a mapping of settings such as 'find' and 'message'"
                ));
            };
            let what = format!("rules.{name}");
            let enabled = truthy(def.get("enabled"), true);
            // A disabled rule is not evaluated, so nothing in it can be missed.
            let mut ignored = Vec::new();
            let unsupported = if enabled { &mut doc.unsupported_rules } else { &mut ignored };

            // Settings the Python engine interprets and this one does not.
            for (key, why) in [
                ("flow", "nested flow definitions"),
                ("dsl", "embedded-DSL rules"),
                ("where", "where constraints"),
                ("type_check", "type checks"),
                ("type_constraint", "type constraints"),
                ("not_through_scope", "scope sanitizers"),
                ("scope_sanitizers", "scope sanitizers"),
                ("effect", "effect predicates"),
            ] {
                if has_key(def, key) {
                    unsupported.push(format!("{what}.{} ({why})", key.replace('_', "-")));
                }
            }
            if def
                .get("quantifier")
                .is_some_and(|q| q.as_str() != Some("all_paths"))
            {
                unsupported.push(format!("{what}.quantifier (path quantifiers)"));
            }
            if def.get("options").is_some_and(|v| !is_empty_section(v)) {
                unsupported.push(format!("{what}.options"));
            }

            let severity = def
                .get("severity")
                .and_then(scalar_text)
                .unwrap_or_else(|| "warning".to_string());
            let message = def.get("message").and_then(scalar_text).unwrap_or_default();
            let files = rule_filter(def, &what, &["files", "file"], unsupported);
            let languages = rule_filter(def, &what, &["language"], unsupported);
            let local_excludes = rule_filter(def, &what, &exclude_keys, unsupported);
            let mut evaluated = false;

            if let Some(raw) = def.get("deadcode") {
                let compiled = compile_deadcode(raw, name, &format!("{what}.deadcode"), unsupported)?;
                if let Some(mut rule) = compiled {
                    if !message.is_empty() {
                        rule.message = message.clone();
                    }
                    if enabled && embedded_deadcode.is_none() {
                        embedded_deadcode = Some(rule);
                    }
                }
                evaluated = true;
            }

            let flows_from = yaml_key(def, "flows_from");
            let flows_to = yaml_key(def, "flows_to");
            let source = flows_from
                .and_then(|v| flow_endpoint(v, &macros, &format!("{what}.flows-from"), unsupported))
                .filter(|p| !p.is_empty());
            let sink = flows_to
                .and_then(|v| flow_endpoint(v, &macros, &format!("{what}.flows-to"), unsupported))
                .filter(|p| !p.is_empty());
            if flows_from.is_some() != flows_to.is_some() {
                unsupported.push(format!("{what} (needs both flows-from and flows-to)"));
            }
            let is_flow = source.is_some() && sink.is_some();
            if let (Some(source), Some(sink)) = (source, sink) {
                let sanitizers = match yaml_key(def, "not_through") {
                    None | Some(serde_json::Value::Null) => Vec::new(),
                    Some(serde_json::Value::String(s)) => vec![expand_macros(s, &macros)],
                    Some(serde_json::Value::Array(items)) => items
                        .iter()
                        .enumerate()
                        .filter_map(|(i, item)| {
                            flow_endpoint(item, &macros, &format!("{what}.not-through[{i}]"), unsupported)
                        })
                        .collect(),
                    Some(other) => {
                        flow_endpoint(other, &macros, &format!("{what}.not-through"), unsupported)
                            .into_iter()
                            .collect()
                    }
                };
                // The native flow engine stops a flow at a sanitizer found on
                // *some* path; the rule means *all* paths (`quantifier:
                // all_paths`). With `if flag: q = escape(q)` it would report
                // nothing where the Python engine reports the unsanitized
                // branch, so sanitized flow rules are not evaluated here.
                if !sanitizers.is_empty() {
                    unsupported.push(format!(
                        "{what}.not-through (sanitizers need the path-sensitive flow evaluator)"
                    ));
                }
                let mut exclude_paths = local_excludes.clone();
                if exclude_paths.is_empty() {
                    exclude_paths = top_excludes.clone();
                }
                if enabled {
                    doc.flows.push(FlowRuleRs {
                        name: name.clone(),
                        message: message.clone(),
                        severity: severity.clone(),
                        sources: vec![source],
                        sinks: vec![sink],
                        sanitizers,
                        files: files.clone(),
                        exclude_paths,
                        languages: languages.clone(),
                    });
                }
                evaluated = true;
            }

            // `match` wins over `find`; a flow rule's pattern is `find` only.
            let pattern = if is_flow {
                def.get("find")
            } else {
                def.get("match").or_else(|| def.get("find"))
            };
            match pattern {
                Some(serde_json::Value::String(find)) if !find.is_empty() => {
                    if enabled {
                        // An invalid constraint must never turn a scoped fix into a global one.
                        let mut inside = None;
                        let mut not_inside = None;
                        for (key, value) in def {
                            let slot = match key.as_str() {
                                "within" | "inside" => &mut inside,
                                "not-within" | "not_within" | "not-inside" | "not_inside" => &mut not_inside,
                                _ => continue,
                            };
                            let scope = value.as_str().map(|v| expand_macros(v, &macros));
                            if slot.is_some() || scope.as_ref().is_none_or(|s| s.trim().is_empty()) {
                                unsupported.push(format!("{what}.{key} (expected one nonempty scope)"));
                            }
                            *slot = scope;
                        }
                        if inside.is_some() && not_inside.is_some() {
                            unsupported.push(format!("{what} (conflicting scope constraints)"));
                        }
                        let replacement = def.get("fix").or_else(|| def.get("replace"));
                        if let Some(value) = replacement.filter(|value| !value.is_null()) {
                            if !value.is_string() {
                                unsupported.push(format!("{what}.replace (expected a string)"));
                            }
                            for key in def.keys() {
                                if !matches!(key.replace('-', "_").as_str(),
                                    "find" | "match" | "fix" | "replace" | "within" | "inside"
                                    | "not_within" | "not_inside" | "file" | "files" | "language"
                                    | "exclude_paths" | "message" | "severity" | "enabled"
                                    | "description" | "label" | "options" | "datalog"
                                ) {
                                    unsupported.push(format!("{what}.{key} (migration setting)"));
                                }
                            }
                        }
                        doc.patterns.push(PatternRuleRs {
                            name: name.clone(),
                            find: expand_macros(find, &macros),
                            message: message.clone(),
                            replace: replacement
                                .and_then(|v| v.as_str())
                                .map(|v| expand_macros(v, &macros)),
                            severity: severity.clone(),
                            inside,
                            not_inside,
                            files: files.clone(),
                            exclude_paths: [top_excludes.as_slice(), local_excludes.as_slice()].concat(),
                            languages: languages.clone(),
                        });
                    }
                    evaluated = true;
                }
                None | Some(serde_json::Value::String(_)) | Some(serde_json::Value::Null) => {}
                Some(_) => unsupported.push(format!("{what}.find (expected one pattern)")),
            }

            // Datalog: the Python spelling is `datalog: <query>` or
            // `datalog: {query: ...}`; `cozoscript` / `query` are native aliases.
            let query = match def.get("datalog") {
                Some(serde_json::Value::String(q)) => Some(q.clone()),
                Some(serde_json::Value::Object(o)) => o
                    .get("query")
                    .or_else(|| o.get("cozoscript"))
                    .and_then(|q| q.as_str())
                    .map(str::to_string),
                Some(_) => {
                    unsupported.push(format!("{what}.datalog (expected a query)"));
                    None
                }
                None => def
                    .get("cozoscript")
                    .or_else(|| def.get("query"))
                    .and_then(|q| q.as_str())
                    .map(str::to_string),
            };
            if let Some(query) = query {
                if enabled {
                    doc.datalog.push(DatalogRuleRs {
                        name: name.clone(),
                        message: message.clone(),
                        severity: severity.clone(),
                        query,
                    });
                }
                evaluated = true;
            }

            if !evaluated {
                unsupported.push(format!(
                    "{what} (no find/match, flows-from/flows-to, datalog or deadcode setting)"
                ));
            }
        }
    }

    doc.deadcode = match top.get("deadcode") {
        Some(raw) => compile_deadcode(raw, "deadcode", "deadcode", &mut doc.unsupported_rules)?,
        None => None,
    }
    .or(embedded_deadcode);

    // `duplicate-code` wins over the legacy `duplicate` spelling.
    let (dup_key, dup_raw) = match (yaml_key(top, "duplicate_code"), top.get("duplicate")) {
        (Some(v), _) => ("duplicate-code", Some(v)),
        (None, Some(v)) => ("duplicate", Some(v)),
        (None, None) => ("duplicate-code", None),
    };
    if let Some(raw) = dup_raw {
        doc.duplicates = compile_duplicates(raw, dup_key, &mut doc.unsupported_rules)?;
    }

    match top.get("policies") {
        None | Some(serde_json::Value::Null) => {}
        Some(serde_json::Value::Array(items)) => {
            for (idx, item) in items.iter().enumerate() {
                let policy = item.as_object();
                if policy.is_some_and(|p| !truthy(p.get("enabled"), true)) {
                    continue;
                }
                let label = policy
                    .and_then(|p| p.get("name"))
                    .and_then(scalar_text)
                    .unwrap_or_else(|| idx.to_string());
                let mut kinds: Vec<String> = policy
                    .and_then(|p| p.get("checks"))
                    .and_then(|c| c.as_array())
                    .map(|checks| {
                        checks
                            .iter()
                            .filter_map(|c| c.get("type").and_then(scalar_text))
                            .collect()
                    })
                    .unwrap_or_default();
                kinds.sort();
                kinds.dedup();
                doc.unsupported_policies.push(if kinds.is_empty() {
                    format!("policies[{label}]")
                } else {
                    format!("policies[{label}] ({} checks)", kinds.join(", "))
                });
            }
        }
        Some(_) => doc.unsupported_policies.push("policies".to_string()),
    }

    for key in ["trace", "taint", "presets"] {
        if top.get(key).is_some_and(|v| !is_empty_section(v)) {
            doc.unsupported_trace.push(key.to_string());
        }
    }

    Ok(doc)
}

/// Load `.emend/rules.yaml` (or explicit path) into a `CompiledRulesDocRs`.
pub fn load_rules_doc_rs(path: &Path) -> Result<CompiledRulesDocRs, String> {
    let text = std::fs::read_to_string(path)
        .map_err(|e| format!("Config file not found: {} ({e})", path.display()))?;
    let root = load_single_yaml(&text).map_err(|e| format!("{}: {e}", path.display()))?;
    compile_rules_doc_rs(&root).map_err(|e| format!("{}: {e}", path.display()))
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

fn json_to_yaml(value: &serde_json::Value) -> Yaml {
    match value {
        serde_json::Value::Null => Yaml::Null,
        serde_json::Value::Bool(b) => Yaml::Boolean(*b),
        serde_json::Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                Yaml::Integer(i)
            } else {
                Yaml::Real(n.to_string())
            }
        }
        serde_json::Value::String(s) => Yaml::String(s.clone()),
        serde_json::Value::Array(arr) => Yaml::Array(arr.iter().map(json_to_yaml).collect()),
        serde_json::Value::Object(map) => {
            let mut h = yaml_rust2::yaml::Hash::new();
            for (k, v) in map {
                h.insert(Yaml::String(k.clone()), json_to_yaml(v));
            }
            Yaml::Hash(h)
        }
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
    if m.metadata.as_object().is_some_and(|o| !o.is_empty()) {
        entry.insert(ykey("metadata"), json_to_yaml(&m.metadata));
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
    if m.metadata.as_object().is_some_and(|o| !o.is_empty()) {
        entry.insert(ykey("metadata"), json_to_yaml(&m.metadata));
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
        assert!(path_matches_glob_rs("./src/main.py", "src/main.py", None));
        assert!(path_matches_glob_rs("src/main.py", "./src/./main.py", None));
        assert!(path_matches_glob_rs("src//main.py", "./src/main.py", None));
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
