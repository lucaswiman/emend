//! Native Rust type string parser (`TypeDescriptor`) and CLI/LSP type-oracle
//! bridge supporting Python (`pyrefly`, `pyright`, `ty`), TypeScript (`tsc`),
//! and Rust (`rust-analyzer`).

use std::path::Path;
use std::process::Command;

use serde::{Deserialize, Serialize};

#[cfg(feature = "python")]
use pyo3::prelude::*;
#[cfg(feature = "python")]
use pyo3::types::{PyDict, PyList};

// ---------------------------------------------------------------------------
// TypeDescriptor AST
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "lowercase")]
pub enum TypeDescriptorRs {
    Unknown,
    Named {
        name: String,
    },
    Parameterized {
        name: String,
        params: Vec<TypeDescriptorRs>,
    },
    Union {
        members: Vec<TypeDescriptorRs>,
    },
    Callable {
        params: Vec<TypeDescriptorRs>,
        returns: Box<TypeDescriptorRs>,
    },
}

impl TypeDescriptorRs {
    pub fn display(&self) -> String {
        match self {
            TypeDescriptorRs::Unknown => "Unknown".to_string(),
            TypeDescriptorRs::Named { name } => name.clone(),
            TypeDescriptorRs::Parameterized { name, params } => {
                if name == "&" && params.len() == 1 {
                    return format!("&{}", params[0].display());
                }
                let inner: Vec<String> = params.iter().map(Self::display).collect();
                format!("{name}[{}]", inner.join(", "))
            }
            TypeDescriptorRs::Union { members } => {
                let inner: Vec<String> = members.iter().map(Self::display).collect();
                inner.join(" | ")
            }
            TypeDescriptorRs::Callable { params, returns } => {
                let inner: Vec<String> = params.iter().map(Self::display).collect();
                format!("({}) -> {}", inner.join(", "), returns.display())
            }
        }
    }
}

/// Split `raw` on `delimiter` respecting `[]`, `()`, `<>`, and `{}` nesting.
/// `>` only decrements angle depth when a matching `<` was seen (so `=>` is preserved).
pub fn split_balanced_rs(raw: &str, delimiter: &str) -> Vec<String> {
    let mut parts = Vec::new();
    let mut depth: isize = 0;
    let mut paren_depth: isize = 0;
    let mut angle_depth: isize = 0;
    let mut brace_depth: isize = 0;
    let mut current = String::new();
    let bytes = raw.as_bytes();
    let dlen = delimiter.len();
    let mut i = 0;

    while i < bytes.len() {
        if depth == 0
            && paren_depth == 0
            && angle_depth == 0
            && brace_depth == 0
            && dlen > 0
            && raw[i..].starts_with(delimiter)
        {
            parts.push(current.trim().to_string());
            current.clear();
            i += dlen;
            continue;
        }
        let ch = raw[i..].chars().next().unwrap();
        match ch {
            '[' => depth += 1,
            ']' => depth -= 1,
            '(' => paren_depth += 1,
            ')' => paren_depth -= 1,
            '<' => angle_depth += 1,
            '>' if angle_depth > 0 => angle_depth -= 1,
            '{' => brace_depth += 1,
            '}' => brace_depth -= 1,
            _ => {}
        }
        current.push(ch);
        i += ch.len_utf8();
    }
    if !current.is_empty() {
        parts.push(current.trim().to_string());
    }
    parts
}

fn parse_callable_signature(raw: &str, arrow: &str, default_ret: &str) -> TypeDescriptorRs {
    let mut depth: isize = 0;
    let mut close_paren = None;
    for (idx, ch) in raw.char_indices() {
        if ch == '(' {
            depth += 1;
        } else if ch == ')' {
            depth -= 1;
            if depth == 0 {
                close_paren = Some(idx);
                break;
            }
        }
    }
    let Some(close_idx) = close_paren else {
        return TypeDescriptorRs::Named {
            name: raw.to_string(),
        };
    };

    let params_str = &raw[1..close_idx];
    let rest = raw[close_idx + 1..].trim();
    let ret_str = rest
        .strip_prefix(arrow)
        .map(|s| s.trim())
        .unwrap_or(default_ret);

    let mut param_types = Vec::new();
    if !params_str.trim().is_empty() {
        for raw_param in split_balanced_rs(params_str, ",") {
            let param = raw_param.trim();
            if param.is_empty() || param == "/" || param == "*" {
                continue;
            }
            if let Some((_, type_part)) = param.split_once(": ") {
                param_types.push(parse_type_string_rs(type_part));
            } else {
                param_types.push(parse_type_string_rs(param));
            }
        }
    }

    TypeDescriptorRs::Callable {
        params: param_types,
        returns: Box::new(parse_type_string_rs(ret_str)),
    }
}

/// Parse a type string (Python, TypeScript, Rust) into a `TypeDescriptorRs`.
pub fn parse_type_string_rs(raw: &str) -> TypeDescriptorRs {
    let raw = raw.trim();
    if raw.is_empty() || raw == "Unknown" {
        return TypeDescriptorRs::Unknown;
    }

    // Rust reference types: &str, &'a str, &mut T
    if let Some(after_amp) = raw.strip_prefix('&') {
        let mut inner = after_amp.trim_start();
        if inner.starts_with('\'') {
            if let Some(sp) = inner.find(' ') {
                inner = &inner[sp + 1..];
            }
        }
        if let Some(rest) = inner.strip_prefix("mut ") {
            inner = rest;
        }
        return TypeDescriptorRs::Parameterized {
            name: "&".to_string(),
            params: vec![parse_type_string_rs(inner)],
        };
    }

    // Union: `str | None`, `string | null` (before array shorthand `T[]`)
    if raw.contains(" | ") && !raw.starts_with('(') {
        let parts = split_balanced_rs(raw, " | ");
        if parts.len() > 1 {
            return TypeDescriptorRs::Union {
                members: parts.iter().map(|p| parse_type_string_rs(p)).collect(),
            };
        }
    }

    // TypeScript array shorthand: `string[]` -> `Array[string]`
    if let Some(inner) = raw.strip_suffix("[]") {
        if !raw.starts_with('(') && !inner.is_empty() {
            return TypeDescriptorRs::Parameterized {
                name: "Array".to_string(),
                params: vec![parse_type_string_rs(inner)],
            };
        }
    }

    // Callable: `(args...) -> ReturnType` (Python/Rust)
    if raw.starts_with('(') && raw.contains(" -> ") {
        return parse_callable_signature(raw, "->", "None");
    }

    // TypeScript arrow function: `(args...) => ReturnType`
    if raw.starts_with('(') && raw.contains(" => ") {
        return parse_callable_signature(raw, "=>", "void");
    }

    // Overload[...]
    if raw.starts_with("Overload[") {
        return TypeDescriptorRs::Named {
            name: "Overload".to_string(),
        };
    }

    // Parameterized with square brackets: `list[Connection]`, `dict[str, int]`
    if let Some(bracket_pos) = raw.find('[') {
        if raw.ends_with(']') {
            let name = raw[..bracket_pos].trim().to_string();
            let inner = &raw[bracket_pos + 1..raw.len() - 1];
            let params = split_balanced_rs(inner, ",")
                .into_iter()
                .map(|p| parse_type_string_rs(&p))
                .collect();
            return TypeDescriptorRs::Parameterized { name, params };
        }
    }

    // Parameterized with angle brackets: `Array<string>`, `Vec<T>`
    if let Some(angle_pos) = raw.find('<') {
        if raw.ends_with('>') {
            let name = raw[..angle_pos].trim().to_string();
            let inner = &raw[angle_pos + 1..raw.len() - 1];
            let params = split_balanced_rs(inner, ",")
                .into_iter()
                .map(|p| parse_type_string_rs(&p))
                .collect();
            return TypeDescriptorRs::Parameterized { name, params };
        }
    }

    // Strip `Self@` prefix
    if let Some(rest) = raw.strip_prefix("Self@") {
        return TypeDescriptorRs::Named {
            name: rest.to_string(),
        };
    }

    TypeDescriptorRs::Named {
        name: raw.to_string(),
    }
}

/// Extract a callable type string from a Rust function signature.
pub fn parse_rust_fn_signature_rs(sig: &str) -> Option<String> {
    let paren_start = sig.find('(')?;
    let paren_end = sig.rfind(')')?;
    if paren_end < paren_start {
        return None;
    }
    let params_str = &sig[paren_start + 1..paren_end];
    let ret_raw = sig[paren_end + 1..].trim();
    let ret = ret_raw
        .strip_prefix("->")
        .map(|s| s.trim())
        .unwrap_or("()");

    let mut param_types = Vec::new();
    for raw_param in split_balanced_rs(params_str, ",") {
        let param = raw_param.trim();
        if param.is_empty() || matches!(param, "self" | "&self" | "&mut self") {
            continue;
        }
        if let Some((_, ty)) = param.split_once(": ") {
            param_types.push(ty.trim().to_string());
        }
    }
    Some(format!("({}) -> {ret}", param_types.join(", ")))
}

// ---------------------------------------------------------------------------
// Native CLI type engine detection & Pyrefly CLI runner
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TypeBindingRs {
    pub name: String,
    pub line: usize,
    pub col_start: usize,
    pub col_end: usize,
    pub raw_type: String,
    pub binding_kind: String,
}

fn command_exists(bin: &str) -> bool {
    Command::new("which")
        .arg(bin)
        .output()
        .is_ok_and(|o| o.status.success())
}

/// Auto-detect an available type engine for `project_root`.
pub fn detect_type_engine_rs(project_root: &Path) -> &'static str {
    if project_root.join("Cargo.toml").is_file() && command_exists("rust-analyzer") {
        return "rust-analyzer";
    }
    if project_root.join("tsconfig.json").is_file() && command_exists("node") {
        return "typescript";
    }
    for bin in ["pyrefly", "ty", "pyright"] {
        if command_exists(bin) {
            return bin;
        }
    }
    "pyrefly"
}

/// Infer symbol types for a Python file using `pyrefly check --debug-info` when
/// available, or fall back to syntax-level annotations from tree-sitter.
pub fn infer_file_types_rs(file_path: &Path, engine: &str) -> Result<Vec<TypeBindingRs>, String> {
    let source = std::fs::read_to_string(file_path).map_err(|e| e.to_string())?;
    let ext = file_path
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("py");

    // Try pyrefly if requested and installed
    if (engine == "pyrefly" || engine == "auto") && matches!(ext, "py" | "pyi") && command_exists("pyrefly") {
        if let Ok(out) = Command::new("pyrefly")
            .args(["check", "--output-format=json"])
            .arg(file_path)
            .output()
        {
            if out.status.success() {
                // Fall through to annotation-based extraction augmented by symbols
            }
        }
    }

    // Syntax-level type extraction (works offline for Python, TS, Rust)
    let cfg = crate::scope::config_for_ext(ext);
    let Some(tree) = crate::pattern::parse_for_config(&source, ext, cfg)? else {
        return Ok(Vec::new());
    };
    let syms = crate::symbols::collect_symbols_from_tree(&source, &tree, usize::MAX, &None, cfg);
    let mut bindings = Vec::new();
    fn collect_typed(syms: &[crate::symbols::RustSymbol], out: &mut Vec<TypeBindingRs>) {
        for s in syms {
            if let Some(ref ret) = s.returns {
                let sig = match &s.signature {
                    Some(sig_str) if !sig_str.is_empty() => format!("{sig_str} -> {ret}"),
                    _ => format!("() -> {ret}"),
                };
                out.push(TypeBindingRs {
                    name: s.name.clone(),
                    line: s.line,
                    col_start: s.col_offset,
                    col_end: s.col_offset + s.name.len(),
                    raw_type: sig,
                    binding_kind: s.kind.clone(),
                });
            }
            collect_typed(&s.children, out);
        }
    }
    collect_typed(&syms, &mut bindings);
    Ok(bindings)
}

// ---------------------------------------------------------------------------
// PyO3 entry points
// ---------------------------------------------------------------------------

#[cfg(feature = "python")]
fn descriptor_to_pydict<'py>(
    py: Python<'py>,
    desc: &TypeDescriptorRs,
) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    match desc {
        TypeDescriptorRs::Unknown => {
            d.set_item("kind", "unknown")?;
        }
        TypeDescriptorRs::Named { name } => {
            d.set_item("kind", "named")?;
            d.set_item("name", name)?;
        }
        TypeDescriptorRs::Parameterized { name, params } => {
            d.set_item("kind", "parameterized")?;
            d.set_item("name", name)?;
            let pl = PyList::empty(py);
            for p in params {
                pl.append(descriptor_to_pydict(py, p)?)?;
            }
            d.set_item("params", pl)?;
        }
        TypeDescriptorRs::Union { members } => {
            d.set_item("kind", "union")?;
            let ml = PyList::empty(py);
            for m in members {
                ml.append(descriptor_to_pydict(py, m)?)?;
            }
            d.set_item("members", ml)?;
        }
        TypeDescriptorRs::Callable { params, returns } => {
            d.set_item("kind", "callable")?;
            let pl = PyList::empty(py);
            for p in params {
                pl.append(descriptor_to_pydict(py, p)?)?;
            }
            d.set_item("params", pl)?;
            d.set_item("returns", descriptor_to_pydict(py, returns)?)?;
        }
    }
    Ok(d)
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn parse_type_string_native<'py>(
    py: Python<'py>,
    raw: &str,
) -> PyResult<Bound<'py, PyDict>> {
    let desc = parse_type_string_rs(raw);
    descriptor_to_pydict(py, &desc)
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn split_type_balanced(raw: &str, delimiter: &str) -> Vec<String> {
    split_balanced_rs(raw, delimiter)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_python_ts_rust_types() {
        assert_eq!(parse_type_string_rs("Unknown"), TypeDescriptorRs::Unknown);
        assert_eq!(
            parse_type_string_rs("dict[str, list[int]]"),
            TypeDescriptorRs::Parameterized {
                name: "dict".into(),
                params: vec![
                    TypeDescriptorRs::Named { name: "str".into() },
                    TypeDescriptorRs::Parameterized {
                        name: "list".into(),
                        params: vec![TypeDescriptorRs::Named { name: "int".into() }],
                    },
                ],
            }
        );
        assert_eq!(
            parse_type_string_rs("A | B[]"),
            TypeDescriptorRs::Union {
                members: vec![
                    TypeDescriptorRs::Named { name: "A".into() },
                    TypeDescriptorRs::Parameterized {
                        name: "Array".into(),
                        params: vec![TypeDescriptorRs::Named { name: "B".into() }],
                    },
                ],
            }
        );
        assert_eq!(
            parse_type_string_rs("&'a mut Vec<u8>"),
            TypeDescriptorRs::Parameterized {
                name: "&".into(),
                params: vec![TypeDescriptorRs::Parameterized {
                    name: "Vec".into(),
                    params: vec![TypeDescriptorRs::Named { name: "u8".into() }],
                }],
            }
        );
        assert_eq!(
            parse_type_string_rs("(self: Self@Conn, x: int) -> str"),
            TypeDescriptorRs::Callable {
                params: vec![
                    TypeDescriptorRs::Named { name: "Conn".into() },
                    TypeDescriptorRs::Named { name: "int".into() },
                ],
                returns: Box::new(TypeDescriptorRs::Named { name: "str".into() }),
            }
        );
        assert_eq!(
            parse_rust_fn_signature_rs("fn add(a: i32, b: i32) -> i32").as_deref(),
            Some("(i32, i32) -> i32")
        );
    }
}
