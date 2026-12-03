//! Self-contained semi-naive Datalog / CozoScript read-only query evaluator
//! backed directly by native SQLite `FactDb`.
//!
//! Supports the CozoScript subset used by `FactGraph.run_query()`, user
//! `datalog` policy checks, and temporal sequence queries:
//! - `::relations`
//! - Inline relations (`name[a, b] <- [[...]]` and `<- $param`)
//! - Stored relations (positional `*rel[a, _]` and named `*rel{col: a}`)
//! - Derived & recursive rules (stratified bottom-up fixpoint)
//! - Stratified negation (`not rel[...]`), `or` between atoms and parenthesised
//!   groups; `not (e1, e2)` is `not e1 or not e2`, as in CozoScript
//! - Head aggregations (`count(x)`, `min(x)`, `max(x)`, `collect(x)`)
//! - Expressions (`==`, `!=`, `<`, `<=`, `>`, `>=`, `&&`/`and`, `||`/`or`,
//!   `!`/`not`, `in [...]`, `+`, `-`, `*`, `/`, `starts_with`, `ends_with`,
//!   `lowercase`, `uppercase`, `concat`, `str_includes`, `is_in`, `length`)
//! - `:order` / `:sort`, `:limit`, `:offset`
//! - Read-only enforcement (rejects `:put`, `:rm`, `:replace`, `:create`, `:remove`)

use std::cmp::Ordering;
use std::collections::{BTreeMap, BTreeSet};
use std::hash::{Hash, Hasher};

#[cfg(feature = "python")]
use pyo3::prelude::*;
#[cfg(feature = "python")]
use pyo3::types::{PyBool, PyBytes, PyFloat, PyInt, PyList, PyString};
use rustc_hash::{FxHashMap, FxHashSet};

use crate::fact_db::{FactDbInner, ID_BASE};

// ---------------------------------------------------------------------------
// Dynamic value type with total ordering & hashing
// ---------------------------------------------------------------------------

#[derive(Clone, Debug)]
pub enum DValue {
    Null,
    Bool(bool),
    Int(i64),
    Float(f64),
    Str(String),
    Bytes(Vec<u8>),
    List(Vec<DValue>),
}

impl DValue {
    pub fn to_json(&self) -> serde_json::Value {
        match self {
            DValue::Null => serde_json::Value::Null,
            DValue::Bool(b) => serde_json::Value::Bool(*b),
            DValue::Int(i) => serde_json::json!(*i),
            DValue::Float(f) => serde_json::json!(*f),
            DValue::Str(s) => serde_json::Value::String(s.clone()),
            DValue::Bytes(b) => serde_json::json!(b),
            DValue::List(items) => {
                serde_json::Value::Array(items.iter().map(DValue::to_json).collect())
            }
        }
    }

    fn type_rank(&self) -> u8 {
        match self {
            DValue::Null => 0,
            DValue::Bool(_) => 1,
            DValue::Int(_) | DValue::Float(_) => 2,
            DValue::Str(_) => 3,
            DValue::Bytes(_) => 4,
            DValue::List(_) => 5,
        }
    }

    #[cfg(feature = "python")]
    pub(crate) fn from_py(obj: &Bound<'_, PyAny>) -> PyResult<Self> {
        Self::from_py_nested(obj, 0)
    }

    #[cfg(feature = "python")]
    fn from_py_nested(obj: &Bound<'_, PyAny>, depth: usize) -> PyResult<Self> {
        // One level more than a value may nest: the outermost list of a
        // `<- $rows` parameter is the relation, not a value.
        if depth > MAX_VALUE_NESTING + 1 {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "Datalog parameter nests more than {MAX_VALUE_NESTING} lists deep"
            )));
        }
        if obj.is_none() {
            return Ok(DValue::Null);
        }
        if obj.is_exact_instance_of::<PyBool>() {
            return Ok(DValue::Bool(obj.extract::<bool>()?));
        }
        if obj.is_exact_instance_of::<PyString>() {
            return Ok(DValue::Str(obj.extract::<String>()?));
        }
        if obj.is_exact_instance_of::<PyInt>() {
            if let Ok(i) = obj.extract::<i64>() {
                return Ok(DValue::Int(i));
            }
            return Ok(DValue::Float(obj.extract::<f64>()?));
        }
        if obj.is_exact_instance_of::<PyFloat>() {
            return Ok(DValue::Float(obj.extract::<f64>()?));
        }
        if let Ok(b) = obj.cast_exact::<PyBytes>() {
            return Ok(DValue::Bytes(b.as_bytes().to_vec()));
        }
        if let Ok(list) = obj.cast::<PyList>() {
            let items = list
                .iter()
                .map(|item| Self::from_py_nested(&item, depth + 1))
                .collect::<PyResult<Vec<_>>>()?;
            return Ok(DValue::List(items));
        }
        if let Ok(b) = obj.extract::<bool>() {
            Ok(DValue::Bool(b))
        } else if let Ok(i) = obj.extract::<i64>() {
            Ok(DValue::Int(i))
        } else if let Ok(f) = obj.extract::<f64>() {
            Ok(DValue::Float(f))
        } else if let Ok(s) = obj.extract::<String>() {
            Ok(DValue::Str(s))
        } else {
            Err(pyo3::exceptions::PyTypeError::new_err(format!(
                "Cannot convert {} to Datalog value",
                obj.get_type().name()?
            )))
        }
    }

    #[cfg(feature = "python")]
    pub(crate) fn into_py(self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        Ok(match self {
            DValue::Null => py.None(),
            DValue::Bool(b) => b.into_pyobject(py)?.to_owned().into_any().unbind(),
            DValue::Int(i) => i.into_pyobject(py)?.into_any().unbind(),
            DValue::Float(f) => {
                if f.is_finite() {
                    f.into_pyobject(py)?.into_any().unbind()
                } else {
                    py.None()
                }
            }
            DValue::Str(s) => s.into_pyobject(py)?.into_any().unbind(),
            DValue::Bytes(b) => PyBytes::new(py, &b).into_any().unbind(),
            DValue::List(items) => {
                let converted: Vec<Py<PyAny>> = items
                    .into_iter()
                    .map(|v| v.into_py(py))
                    .collect::<PyResult<_>>()?;
                PyList::new(py, &converted)?.into_any().unbind()
            }
        })
    }
}

impl PartialEq for DValue {
    fn eq(&self, other: &Self) -> bool {
        self.cmp(other) == Ordering::Equal
    }
}

impl Eq for DValue {}

impl Ord for DValue {
    fn cmp(&self, other: &Self) -> Ordering {
        match (self, other) {
            (DValue::Null, DValue::Null) => Ordering::Equal,
            (DValue::Bool(a), DValue::Bool(b)) => a.cmp(b),
            (DValue::Int(a), DValue::Int(b)) => a.cmp(b),
            (DValue::Float(a), DValue::Float(b)) => a.total_cmp(b),
            // 1 and 1.0 are different values, as in CozoDB: both can be rows of
            // one relation and they do not join.  They sort together, the
            // integer first.  (`==` in an expression compares them as numbers:
            // see `values_equal`.)
            (DValue::Int(a), DValue::Float(b)) => {
                (*a as f64).total_cmp(b).then(Ordering::Less)
            }
            (DValue::Float(a), DValue::Int(b)) => {
                a.total_cmp(&(*b as f64)).then(Ordering::Greater)
            }
            (DValue::Str(a), DValue::Str(b)) => a.cmp(b),
            (DValue::Bytes(a), DValue::Bytes(b)) => a.cmp(b),
            (DValue::List(a), DValue::List(b)) => a.cmp(b),
            _ => self.type_rank().cmp(&other.type_rank()),
        }
    }
}

impl PartialOrd for DValue {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Hash for DValue {
    fn hash<H: Hasher>(&self, state: &mut H) {
        self.type_rank().hash(state);
        match self {
            DValue::Null => {}
            DValue::Bool(b) => b.hash(state),
            DValue::Int(i) => i.hash(state),
            DValue::Float(f) => f.to_bits().hash(state),
            DValue::Str(s) => s.hash(state),
            DValue::Bytes(b) => b.hash(state),
            DValue::List(items) => items.hash(state),
        }
    }
}

// ---------------------------------------------------------------------------
// Tokenizer
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq)]
enum Tok {
    Ident(String),
    Param(String),
    Int(i64),
    Float(f64),
    Str(String),
    Question,
    Star,
    LBracket,
    RBracket,
    LBrace,
    RBrace,
    LParen,
    RParen,
    Comma,
    Colon,
    DoubleColon,
    Assign,      // :=
    LeftArrow,   // <-
    Eq,          // ==
    SingleEq,    // =
    Ne,          // !=
    Lt,          // <
    Le,          // <=
    Gt,          // >
    Ge,          // >=
    AndAnd,      // &&
    OrOr,        // ||
    Bang,        // !
    Plus,        // +
    PlusPlus,    // ++
    Percent,     // %
    Caret,       // ^
    Minus,       // -
    Slash,       // /
    FatArrow,    // =>
    Eof,
}

/// A raw string: the text between the `"` at `quote` and the next `"` that is
/// followed by `underscores` underscores, taken as it stands.
///
/// CozoScript reads every double-quoted string this way: a backslash is a
/// backslash, so `"\d+\.py$"` is the regular expression it looks like, and the
/// string cannot contain its own closing delimiter.  Escapes are for `'...'`.
fn raw_string(input: &str, quote: usize, underscores: usize) -> Result<(String, usize), String> {
    let close = format!("\"{}", "_".repeat(underscores));
    let body = quote + 1;
    match input[body..].find(&close) {
        Some(length) => Ok((input[body..body + length].to_owned(), body + length + close.len())),
        None => Err(format!(
            "unterminated string literal in Datalog query (a \"...\" string is raw and ends at \
             the next {close}; write '...' to use backslash escapes)"
        )),
    }
}

/// A single-quoted string, which takes backslash escapes: `\'`, `\"`, `\\`,
/// `\/`, `\b`, `\f`, `\n`, `\r`, `\t` and `\uXXXX`.  Any other escape is an
/// error, as in CozoScript, and not the letter after the backslash.
fn escaped_string(input: &str, quote: usize) -> Result<(String, usize), String> {
    let mut text = String::new();
    let mut chars = input[quote + 1..].char_indices();
    while let Some((offset, ch)) = chars.next() {
        match ch {
            '\'' => return Ok((text, quote + 1 + offset + 1)),
            '\\' => {
                let Some((_, escape)) = chars.next() else {
                    break;
                };
                match escape {
                    '\'' | '"' | '\\' | '/' => text.push(escape),
                    'b' => text.push('\u{8}'),
                    'f' => text.push('\u{c}'),
                    'n' => text.push('\n'),
                    'r' => text.push('\r'),
                    't' => text.push('\t'),
                    'u' => {
                        let digits: String = chars.by_ref().take(4).map(|(_, c)| c).collect();
                        let scalar = (digits.len() == 4
                            && digits.bytes().all(|b| b.is_ascii_hexdigit()))
                            .then(|| u32::from_str_radix(&digits, 16).ok())
                            .flatten()
                            .and_then(char::from_u32);
                        match scalar {
                            Some(decoded) => text.push(decoded),
                            None => {
                                return Err(format!(
                                    "invalid escape sequence \\u{digits} in a '...' string: \
                                     expected four hexadecimal digits naming a Unicode scalar value"
                                ));
                            }
                        }
                    }
                    other => {
                        return Err(format!(
                            "invalid escape sequence \\{other} in a '...' string"
                        ));
                    }
                }
            }
            other => text.push(other),
        }
    }
    Err("unterminated string literal in Datalog query".into())
}

/// The numeric literal that starts at `start`, and where it ends.
///
/// CozoScript's forms: `42`, `1_000`, `0x1F`, `0o17`, `0b101`, `1.5`, `5.`,
/// `1e3`, `1.5e-3`.  A literal with a point or an exponent is a float.
fn number_token(input: &str, start: usize) -> Result<(Tok, usize), String> {
    let bytes = input.as_bytes();
    let len = bytes.len();
    let out_of_range =
        |text: &str| format!("Cannot parse integer literal {text}: it does not fit in 64 bits");

    if bytes[start] == b'0' && start + 1 < len {
        let radix = match bytes[start + 1] {
            b'x' | b'X' => 16,
            b'o' | b'O' => 8,
            b'b' | b'B' => 2,
            _ => 0,
        };
        if radix != 0 {
            let mut end = start + 2;
            while end < len && (bytes[end].is_ascii_alphanumeric() || bytes[end] == b'_') {
                end += 1;
            }
            let digits: String = input[start + 2..end].chars().filter(|c| *c != '_').collect();
            let text = &input[start..end];
            if digits.is_empty() || !digits.chars().all(|c| c.is_digit(radix)) {
                return Err(format!("invalid numeric literal {text}"));
            }
            let value = i64::from_str_radix(&digits, radix).map_err(|_| out_of_range(text))?;
            return Ok((Tok::Int(value), end));
        }
    }

    let mut end = start;
    while end < len && (bytes[end].is_ascii_digit() || bytes[end] == b'_') {
        end += 1;
    }
    let mut is_float = false;
    if end < len && bytes[end] == b'.' {
        is_float = true;
        end += 1;
        while end < len && bytes[end].is_ascii_digit() {
            end += 1;
        }
    }
    if end < len && (bytes[end] == b'e' || bytes[end] == b'E') {
        let mut exponent = end + 1;
        if exponent < len && (bytes[exponent] == b'+' || bytes[exponent] == b'-') {
            exponent += 1;
        }
        if exponent < len && bytes[exponent].is_ascii_digit() {
            is_float = true;
            end = exponent;
            while end < len && bytes[end].is_ascii_digit() {
                end += 1;
            }
        }
    }
    let text = &input[start..end];
    if end < len && (bytes[end].is_ascii_alphabetic() || bytes[end] == b'_') {
        return Err(format!(
            "invalid numeric literal {}",
            &input[start..input[end..].find(|c: char| !(c.is_ascii_alphanumeric() || c == '_')).map_or(len, |n| end + n)]
        ));
    }
    let digits: String = text.chars().filter(|c| *c != '_').collect();
    if is_float {
        let value: f64 = digits
            .parse()
            .map_err(|e| format!("invalid float literal {text}: {e}"))?;
        Ok((Tok::Float(value), end))
    } else {
        let value: i64 = digits.parse().map_err(|_| out_of_range(text))?;
        Ok((Tok::Int(value), end))
    }
}

fn tokenize(input: &str) -> Result<Vec<Tok>, String> {
    let bytes = input.as_bytes();
    let len = bytes.len();
    let mut i = 0;
    let mut out = Vec::new();

    while i < len {
        let b = bytes[i];
        match b {
            // A newline is whitespace, as in CozoScript: a rule ends where the
            // next token cannot continue it, not at the end of a line.
            b' ' | b'\t' | b'\r' | b'\n' => {
                i += 1;
            }
            b'#' => {
                while i < len && bytes[i] != b'\n' {
                    i += 1;
                }
            }
            b'/' if i + 1 < len && bytes[i + 1] == b'*' => {
                // `/* ... */`, which nests.
                let mut open = 1usize;
                i += 2;
                while open > 0 {
                    if i + 1 >= len {
                        return Err("unterminated /* block comment in Datalog query".into());
                    }
                    if bytes[i] == b'/' && bytes[i + 1] == b'*' {
                        open += 1;
                        i += 2;
                    } else if bytes[i] == b'*' && bytes[i + 1] == b'/' {
                        open -= 1;
                        i += 2;
                    } else {
                        i += 1;
                    }
                }
            }
            b'"' => {
                let (text, next) = raw_string(input, i, 0)?;
                out.push(Tok::Str(text));
                i = next;
            }
            b'\'' => {
                let (text, next) = escaped_string(input, i)?;
                out.push(Tok::Str(text));
                i = next;
            }
            b'$' => {
                i += 1;
                let start = i;
                while i < len && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_') {
                    i += 1;
                }
                if i == start {
                    return Err("expected parameter name after '$'".into());
                }
                out.push(Tok::Param(input[start..i].to_owned()));
            }
            b'?' => {
                out.push(Tok::Question);
                i += 1;
            }
            b'*' => {
                out.push(Tok::Star);
                i += 1;
            }
            b'[' => {
                out.push(Tok::LBracket);
                i += 1;
            }
            b']' => {
                out.push(Tok::RBracket);
                i += 1;
            }
            b'{' => {
                out.push(Tok::LBrace);
                i += 1;
            }
            b'}' => {
                out.push(Tok::RBrace);
                i += 1;
            }
            b'(' => {
                out.push(Tok::LParen);
                i += 1;
            }
            b')' => {
                out.push(Tok::RParen);
                i += 1;
            }
            b',' => {
                out.push(Tok::Comma);
                i += 1;
            }
            b'+' => {
                if i + 1 < len && bytes[i + 1] == b'+' {
                    out.push(Tok::PlusPlus);
                    i += 2;
                } else {
                    out.push(Tok::Plus);
                    i += 1;
                }
            }
            b'%' => {
                out.push(Tok::Percent);
                i += 1;
            }
            b'^' => {
                out.push(Tok::Caret);
                i += 1;
            }
            b'-' => {
                out.push(Tok::Minus);
                i += 1;
            }
            b'/' => {
                out.push(Tok::Slash);
                i += 1;
            }
            b':' => {
                if i + 1 < len && bytes[i + 1] == b'=' {
                    out.push(Tok::Assign);
                    i += 2;
                } else if i + 1 < len && bytes[i + 1] == b':' {
                    out.push(Tok::DoubleColon);
                    i += 2;
                } else {
                    out.push(Tok::Colon);
                    i += 1;
                }
            }
            b'<' => {
                if i + 1 < len && bytes[i + 1] == b'-' {
                    out.push(Tok::LeftArrow);
                    i += 2;
                } else if i + 1 < len && bytes[i + 1] == b'=' {
                    out.push(Tok::Le);
                    i += 2;
                } else {
                    out.push(Tok::Lt);
                    i += 1;
                }
            }
            b'>' => {
                if i + 1 < len && bytes[i + 1] == b'=' {
                    out.push(Tok::Ge);
                    i += 2;
                } else {
                    out.push(Tok::Gt);
                    i += 1;
                }
            }
            b'=' => {
                if i + 1 < len && bytes[i + 1] == b'=' {
                    out.push(Tok::Eq);
                    i += 2;
                } else if i + 1 < len && bytes[i + 1] == b'>' {
                    out.push(Tok::FatArrow);
                    i += 2;
                } else {
                    out.push(Tok::SingleEq);
                    i += 1;
                }
            }
            b'!' => {
                if i + 1 < len && bytes[i + 1] == b'=' {
                    out.push(Tok::Ne);
                    i += 2;
                } else {
                    out.push(Tok::Bang);
                    i += 1;
                }
            }
            b'&' if i + 1 < len && bytes[i + 1] == b'&' => {
                out.push(Tok::AndAnd);
                i += 2;
            }
            b'|' if i + 1 < len && bytes[i + 1] == b'|' => {
                out.push(Tok::OrOr);
                i += 2;
            }
            b'0'..=b'9' => {
                let (tok, next) = number_token(input, i)?;
                out.push(tok);
                i = next;
            }
            b'A'..=b'Z' | b'a'..=b'z' | b'_' => {
                let start = i;
                let underscores = bytes[i..].iter().take_while(|b| **b == b'_').count();
                if bytes.get(i + underscores) == Some(&b'"') {
                    // `___"..."___`: a raw string closed by `"` and as many underscores.
                    let (text, next) = raw_string(input, i + underscores, underscores)?;
                    out.push(Tok::Str(text));
                    i = next;
                    continue;
                }
                while i < len && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_') {
                    i += 1;
                }
                out.push(Tok::Ident(input[start..i].to_owned()));
            }
            other => {
                return Err(format!(
                    "unexpected character {:?} in Datalog query",
                    other as char
                ));
            }
        }
    }
    out.push(Tok::Eof);
    Ok(out)
}

// ---------------------------------------------------------------------------
// AST
// ---------------------------------------------------------------------------

#[derive(Debug, Clone)]
enum HeadCol {
    Var(String),
    Agg { func: String, var: String },
}

impl HeadCol {
    fn header_name(&self) -> String {
        match self {
            HeadCol::Var(v) => v.clone(),
            HeadCol::Agg { func, var } => format!("{func}({var})"),
        }
    }
}

#[derive(Debug, Clone)]
enum Term {
    Wildcard,
    Var(String),
    Param(String),
    Lit(DValue),
}

#[derive(Debug, Clone)]
enum AtomArgs {
    Positional(Vec<Term>),
    Named(Vec<(String, Term)>),
}

#[derive(Debug, Clone)]
enum Expr {
    Lit(DValue),
    Var(String),
    Param(String),
    List(Vec<Expr>),
    Not(Box<Expr>),
    Neg(Box<Expr>),
    /// `a && b && c`, kept flat so that a long condition is not a deep tree.
    And(Vec<Expr>),
    /// `a || b || c`, flat like [`Expr::And`].
    Or(Vec<Expr>),
    Bin {
        op: BinOp,
        left: Box<Expr>,
        right: Box<Expr>,
    },
    Call {
        func: String,
        args: Vec<Expr>,
    },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum BinOp {
    Eq,
    Ne,
    Lt,
    Le,
    Gt,
    Ge,
    Add,
    Sub,
    Mul,
    Div,
    Mod,
    Pow,
    Concat,
}

#[derive(Debug, Clone)]
enum BodyItem {
    Atom {
        negated: bool,
        stored: bool,
        name: String,
        args: AtomArgs,
    },
    Bind {
        var: String,
        expr: Expr,
    },
    /// `var in list`: binds `var` to each element in turn, or, when `var` is
    /// bound already, keeps the row if the list contains it.
    Each {
        var: String,
        expr: Expr,
    },
    Filter(Expr),
}

/// A rule body as written: atoms joined by `,` (and), `or` and `not`, with
/// parentheses for grouping.
///
/// [`body_branches`] turns it into the conjunctions that are evaluated, the
/// way CozoScript does: a negation is pushed down to the atoms (De Morgan),
/// and every `or` splits the rule into one rule per alternative.  So
/// `not (a[x], b[x])` means `not a[x] or not b[x]`, each atom negated on its
/// own, with its own existential variables.
#[derive(Debug, Clone)]
enum Body {
    Item(BodyItem),
    And(Vec<Body>),
    Or(Vec<Body>),
    Not(Box<Body>),
}

/// The most conjunctions one rule body may expand to.
const MAX_BODY_BRANCHES: usize = 256;

/// Push negations down to the atoms (negation normal form).
fn push_negation(body: Body, negate: bool) -> Result<Body, String> {
    Ok(match body {
        Body::Not(inner) => push_negation(*inner, !negate)?,
        Body::And(items) | Body::Or(items) if items.len() == 1 => {
            let only = items.into_iter().next().expect("one item");
            push_negation(only, negate)?
        }
        Body::And(items) => {
            let items = items
                .into_iter()
                .map(|item| push_negation(item, negate))
                .collect::<Result<Vec<_>, _>>()?;
            if negate { Body::Or(items) } else { Body::And(items) }
        }
        Body::Or(items) => {
            let items = items
                .into_iter()
                .map(|item| push_negation(item, negate))
                .collect::<Result<Vec<_>, _>>()?;
            if negate { Body::And(items) } else { Body::Or(items) }
        }
        Body::Item(item) if !negate => Body::Item(item),
        Body::Item(BodyItem::Atom { negated, stored, name, args }) => {
            Body::Item(BodyItem::Atom { negated: !negated, stored, name, args })
        }
        Body::Item(BodyItem::Filter(expr)) => {
            Body::Item(BodyItem::Filter(Expr::Not(Box::new(expr))))
        }
        Body::Item(BodyItem::Bind { var, .. }) => {
            return Err(format!(
                "unsafe negation: the unification `{var} = ...` cannot be negated; \
                 compare with `!=` instead"
            ));
        }
        Body::Item(BodyItem::Each { var, .. }) => {
            return Err(format!(
                "unsafe negation: `{var} in ...` cannot be negated; \
                 write `!is_in({var}, list)` instead"
            ));
        }
    })
}

/// The conjunctions of a body in negation normal form (disjunctive normal form).
fn conjunctions(body: Body) -> Result<Vec<Vec<BodyItem>>, String> {
    let too_many = || {
        format!(
            "rule body expands to more than {MAX_BODY_BRANCHES} `or` branches; \
             split it into separate rules"
        )
    };
    Ok(match body {
        Body::Item(item) => vec![vec![item]],
        Body::Not(_) => unreachable!("negations are pushed down before expansion"),
        Body::Or(items) => {
            let mut out = Vec::new();
            for item in items {
                out.extend(conjunctions(item)?);
                if out.len() > MAX_BODY_BRANCHES {
                    return Err(too_many());
                }
            }
            out
        }
        Body::And(items) => {
            let mut out: Vec<Vec<BodyItem>> = vec![Vec::new()];
            for item in items {
                let alternatives = conjunctions(item)?;
                if out.len().saturating_mul(alternatives.len()) > MAX_BODY_BRANCHES {
                    return Err(too_many());
                }
                let mut next = Vec::with_capacity(out.len() * alternatives.len());
                for prefix in &out {
                    for alternative in &alternatives {
                        let mut conjunction = prefix.clone();
                        conjunction.extend(alternative.iter().cloned());
                        next.push(conjunction);
                    }
                }
                out = next;
            }
            out
        }
    })
}

/// The conjunctions a rule body stands for; each becomes a rule of its own.
fn body_branches(body: Body) -> Result<Vec<Vec<BodyItem>>, String> {
    let branches = conjunctions(push_negation(body, false)?)?;
    for branch in &branches {
        check_negation_is_safe(branch)?;
    }
    Ok(branches)
}

fn atom_terms(args: &AtomArgs) -> Vec<&Term> {
    match args {
        AtomArgs::Positional(terms) => terms.iter().collect(),
        AtomArgs::Named(pairs) => pairs.iter().map(|(_, term)| term).collect(),
    }
}

fn atom_vars(args: &AtomArgs) -> impl Iterator<Item = &String> {
    atom_terms(args).into_iter().filter_map(|term| match term {
        Term::Var(name) => Some(name),
        _ => None,
    })
}

/// The variables a conjunction binds: those of its positive atoms, and those
/// unified with an expression over variables that are bound.
fn bound_variables(body: &[BodyItem]) -> FxHashSet<String> {
    let mut bound: FxHashSet<String> = FxHashSet::default();
    for item in body {
        if let BodyItem::Atom { negated: false, args, .. } = item {
            bound.extend(atom_vars(args).cloned());
        }
    }
    loop {
        let mut changed = false;
        for item in body {
            if let BodyItem::Bind { var, expr } | BodyItem::Each { var, expr } = item {
                if var == "_" || bound.contains(var) {
                    continue;
                }
                let mut needed = FxHashSet::default();
                expr_vars(expr, &mut needed);
                if needed.iter().all(|name| bound.contains(name)) {
                    bound.insert(var.clone());
                    changed = true;
                }
            }
        }
        if !changed {
            return bound;
        }
    }
}

/// A negated atom has to share a bound variable with the rest of its rule
/// (its other variables are existential); otherwise it does not depend on the
/// row at all, which CozoScript rejects as unsafe.
fn check_negation_is_safe(body: &[BodyItem]) -> Result<(), String> {
    let bound = bound_variables(body);
    for item in body {
        let BodyItem::Atom { negated: true, stored, name, args } = item else {
            continue;
        };
        let terms = atom_terms(args);
        let open = terms
            .iter()
            .any(|term| matches!(term, Term::Var(_) | Term::Wildcard));
        if open && !atom_vars(args).any(|var| bound.contains(var)) {
            let star = if *stored { "*" } else { "" };
            return Err(format!(
                "unsafe negation: `not {star}{name}[...]` shares no variable with a \
                 positive atom of its rule"
            ));
        }
    }
    Ok(())
}

#[derive(Debug, Clone)]
struct InlineRule {
    name: String,
    cols: Vec<String>,
    source: InlineSource,
}

#[derive(Debug, Clone)]
enum InlineSource {
    Param(String),
    Rows(Vec<Vec<Expr>>),
}

#[derive(Debug, Clone)]
struct Rule {
    name: String,
    head: Vec<HeadCol>,
    body: Vec<BodyItem>,
}

#[derive(Debug, Clone)]
struct Program {
    meta_relations: bool,
    inline_rules: Vec<InlineRule>,
    rules: Vec<Rule>,
    order_by: Vec<(String, bool)>,
    limit: Option<usize>,
    offset: Option<usize>,
    /// `:timeout seconds`
    timeout: Option<f64>,
    /// `:assert some` (true) or `:assert none` (false)
    assertion: Option<bool>,
}

// ---------------------------------------------------------------------------
// Parser
// ---------------------------------------------------------------------------

/// How deeply brackets, unary operators and groups may nest in a query.  The
/// parser, the planner and the evaluator all recurse over that nesting, so the
/// bound is what keeps hostile input from overflowing the stack.
const MAX_NESTING: usize = 100;

/// How many levels an expression tree may have: `a + b + c` has two.
const MAX_EXPR_DEPTH: usize = 200;

/// How deeply list values may nest, whether written, computed or passed in.
const MAX_VALUE_NESTING: usize = 64;

fn value_nesting(value: &DValue) -> usize {
    match value {
        DValue::List(items) => 1 + items.iter().map(value_nesting).max().unwrap_or(0),
        _ => 0,
    }
}

fn checked_list(items: Vec<DValue>) -> Result<DValue, String> {
    let list = DValue::List(items);
    if value_nesting(&list) > MAX_VALUE_NESTING {
        return Err(format!("list nests more than {MAX_VALUE_NESTING} levels deep"));
    }
    Ok(list)
}

/// One more level of expression tree on top of `depth`.
fn deeper(depth: usize) -> Result<usize, String> {
    if depth >= MAX_EXPR_DEPTH {
        return Err(format!(
            "expression has more than {MAX_EXPR_DEPTH} nested operations; split it up"
        ));
    }
    Ok(depth + 1)
}

/// An option that is not a sort key or a row range.
enum QueryOption {
    Timeout(Option<f64>),
    Assert(bool),
}

fn is_reserved_var_name(name: &str) -> bool {
    matches!(name, "true" | "false" | "null")
}

#[derive(Clone, Copy)]
enum BinaryOp {
    And,
    Or,
    Bin(BinOp),
}

struct Parser {
    toks: Vec<Tok>,
    pos: usize,
    /// Current nesting of brackets, unary operators and groups.
    depth: usize,
}

impl Parser {
    fn new(toks: Vec<Tok>) -> Self {
        Self { toks, pos: 0, depth: 0 }
    }

    /// Run `parse` one nesting level down, refusing input nested too deeply.
    fn nested<T>(
        &mut self,
        parse: impl FnOnce(&mut Self) -> Result<T, String>,
    ) -> Result<T, String> {
        if self.depth >= MAX_NESTING {
            return Err(format!("query nests more than {MAX_NESTING} levels deep"));
        }
        self.depth += 1;
        let result = parse(self);
        self.depth -= 1;
        result
    }

    fn peek(&self) -> &Tok {
        self.toks.get(self.pos).unwrap_or(&Tok::Eof)
    }

    fn next(&mut self) -> Tok {
        let t = self.peek().clone();
        if self.pos < self.toks.len() {
            self.pos += 1;
        }
        t
    }

    fn expect(&mut self, expected: &Tok) -> Result<(), String> {
        let got = self.next();
        if &got == expected {
            Ok(())
        } else {
            Err(format!("expected {expected:?}, got {got:?}"))
        }
    }

    /// CozoScript lets a query be written as one `{ ... }` block; a script of
    /// several blocks is a chain of queries, which is not supported.
    fn strip_enclosing_braces(&mut self) -> Result<(), String> {
        if !matches!(self.toks.first(), Some(Tok::LBrace)) {
            return Ok(());
        }
        let mut open = 0usize;
        for (index, tok) in self.toks.iter().enumerate() {
            match tok {
                Tok::LBrace => open += 1,
                Tok::RBrace => {
                    open = open.saturating_sub(1);
                    if open == 0 {
                        if !matches!(self.toks.get(index + 1), Some(Tok::Eof)) {
                            return Err("a script of several `{ ... }` query blocks is not \
                                        supported; run one query at a time"
                                .into());
                        }
                        self.toks.remove(index);
                        self.toks.remove(0);
                        return Ok(());
                    }
                }
                _ => {}
            }
        }
        Err("unbalanced `{` at the start of the Datalog query".into())
    }

    fn parse_program(&mut self, read_only: bool) -> Result<Program, String> {
        self.strip_enclosing_braces()?;
        if matches!(self.peek(), Tok::DoubleColon) {
            self.next();
            if let Tok::Ident(cmd) = self.next() {
                if cmd == "relations" {
                    self.expect(&Tok::Eof)?;
                    return Ok(Program {
                        meta_relations: true,
                        inline_rules: Vec::new(),
                        rules: Vec::new(),
                        order_by: Vec::new(),
                        limit: None,
                        offset: None,
                        timeout: None,
                        assertion: None,
                    });
                }
                return Err(format!("unsupported system command ::{cmd}"));
            }
            return Err("expected command after ::".into());
        }

        let mut inline_rules = Vec::new();
        let mut rules = Vec::new();
        let mut order_by = Vec::new();
        let mut limit = None;
        let mut offset = None;
        let mut timeout = None;
        let mut assertion = None;

        loop {
            match self.peek() {
                Tok::Eof => break,
                Tok::Colon => {
                    match self.parse_directive(read_only, &mut order_by, &mut limit, &mut offset)? {
                        Some(QueryOption::Timeout(seconds)) => timeout = seconds,
                        Some(QueryOption::Assert(some)) => assertion = Some(some),
                        None => {}
                    }
                }
                Tok::Question | Tok::Ident(_) => {
                    let name = match self.next() {
                        Tok::Question => "?".to_owned(),
                        Tok::Ident(s) => s,
                        _ => unreachable!(),
                    };
                    self.expect(&Tok::LBracket)?;
                    let head = self.parse_head_cols()?;
                    self.expect(&Tok::RBracket)?;
                    match self.next() {
                        Tok::LeftArrow => {
                            if let Some(HeadCol::Agg { func, var }) = head
                                .iter()
                                .find(|c| matches!(c, HeadCol::Agg { .. }))
                            {
                                return Err(format!(
                                    "inline relation {name} cannot have aggregate column {func}({var})"
                                ));
                            }
                            let cols: Vec<String> =
                                head.into_iter().map(|c| c.header_name()).collect();
                            let source = self.parse_inline_source()?;
                            inline_rules.push(InlineRule { name, cols, source });
                        }
                        Tok::Assign => {
                            let body = self.parse_body()?;
                            for branch in body_branches(body)? {
                                rules.push(Rule {
                                    name: name.clone(),
                                    head: head.clone(),
                                    body: branch,
                                });
                            }
                        }
                        other => {
                            return Err(format!(
                                "expected ':=' or '<-' after rule head {name}[...], got {other:?}"
                            ));
                        }
                    }
                }
                other => {
                    return Err(format!("unexpected token {other:?} at top level of Datalog query"));
                }
            }
        }

        Ok(Program {
            meta_relations: false,
            inline_rules,
            rules,
            order_by,
            limit,
            offset,
            timeout,
            assertion,
        })
    }

    /// A query option, `:name ...`, written after the rules.
    ///
    /// The options that write to a stored relation are refused here, where
    /// they are options: a variable, a column or a word in a string that
    /// happens to be called `update` or `create` is not one.
    fn parse_directive(
        &mut self,
        read_only: bool,
        order_by: &mut Vec<(String, bool)>,
        limit: &mut Option<usize>,
        offset: &mut Option<usize>,
    ) -> Result<Option<QueryOption>, String> {
        self.expect(&Tok::Colon)?;
        let Tok::Ident(kw) = self.next() else {
            return Err("expected directive name after ':'".into());
        };
        match kw.as_str() {
            "order" | "sort" => loop {
                let desc = if matches!(self.peek(), Tok::Minus) {
                    self.next();
                    true
                } else if matches!(self.peek(), Tok::Plus) {
                    self.next();
                    false
                } else {
                    false
                };
                let Tok::Ident(mut col) = self.next() else {
                    return Err("expected column name in :order".into());
                };
                if matches!(self.peek(), Tok::LParen) {
                    // An aggregate column is named as its head writes it: `count(x)`.
                    self.next();
                    let Tok::Ident(var) = self.next() else {
                        return Err(format!("expected variable inside {col}(...) in :order"));
                    };
                    self.expect(&Tok::RParen)?;
                    col = format!("{col}({var})");
                }
                order_by.push((col, desc));
                if matches!(self.peek(), Tok::Comma) {
                    self.next();
                } else {
                    break;
                }
            },
            "limit" => {
                let Tok::Int(n) = self.next() else {
                    return Err("expected integer after :limit".into());
                };
                *limit = Some(n.max(0) as usize);
            }
            "offset" => {
                let Tok::Int(n) = self.next() else {
                    return Err("expected integer after :offset".into());
                };
                *offset = Some(n.max(0) as usize);
            }
            // `:timeout seconds`: stop the query with an error after that long.
            "timeout" => {
                let seconds = match self.next() {
                    Tok::Int(n) => n as f64,
                    Tok::Float(f) => f,
                    _ => return Err("expected a number of seconds after :timeout".into()),
                };
                // Zero means no limit, as in CozoScript.
                let limited = seconds > 0.0 && seconds.is_finite() && seconds < 1e9;
                return Ok(Some(QueryOption::Timeout(limited.then_some(seconds))));
            }
            // `:assert none` / `:assert some`: fail unless the result is empty / not empty.
            "assert" => {
                return match self.next() {
                    Tok::Ident(word) if word == "none" => Ok(Some(QueryOption::Assert(false))),
                    Tok::Ident(word) if word == "some" => Ok(Some(QueryOption::Assert(true))),
                    _ => Err("expected `none` or `some` after :assert".into()),
                };
            }
            "put" | "rm" | "replace" | "create" | "remove" | "update" | "insert" | "delete"
            | "ensure" | "ensure_not" => {
                return Err(if read_only {
                    format!("Mutation :{kw} is not allowed in read-only query")
                } else {
                    format!("Direct Datalog mutation :{kw} is not supported; use FactGraph API")
                });
            }
            other => {
                return Err(format!("unsupported Datalog directive :{other}"));
            }
        }
        Ok(None)
    }

    fn parse_head_cols(&mut self) -> Result<Vec<HeadCol>, String> {
        let mut cols = Vec::new();
        if matches!(self.peek(), Tok::RBracket) {
            return Ok(cols);
        }
        loop {
            let Tok::Ident(name) = self.next() else {
                return Err("expected identifier in rule head".into());
            };
            if matches!(self.peek(), Tok::LParen) {
                self.next();
                let Tok::Ident(var) = self.next() else {
                    return Err(format!("expected variable inside aggregate {name}(...)"));
                };
                if is_reserved_var_name(&var) {
                    return Err(format!(
                        "cannot use reserved name {var:?} as variable in aggregate {name}(...)"
                    ));
                }
                if matches!(self.peek(), Tok::Comma) {
                    return Err(format!(
                        "aggregation arguments, as in {name}({var}, ...), are not supported; \
                         write {name}({var})"
                    ));
                }
                self.expect(&Tok::RParen)?;
                cols.push(HeadCol::Agg { func: name, var });
            } else {
                if is_reserved_var_name(&name) {
                    return Err(format!(
                        "cannot use reserved name {name:?} as a rule head variable"
                    ));
                }
                cols.push(HeadCol::Var(name));
            }
            if matches!(self.peek(), Tok::Comma) {
                self.next();
                if matches!(self.peek(), Tok::RBracket) {
                    break; // trailing comma
                }
            } else {
                break;
            }
        }
        Ok(cols)
    }

    fn parse_inline_source(&mut self) -> Result<InlineSource, String> {
        match self.next() {
            Tok::Param(p) => Ok(InlineSource::Param(p)),
            Tok::LBracket => {
                let mut rows = Vec::new();
                while !matches!(self.peek(), Tok::RBracket | Tok::Eof) {
                    self.expect(&Tok::LBracket)?;
                    let mut row = Vec::new();
                    while !matches!(self.peek(), Tok::RBracket | Tok::Eof) {
                        row.push(self.parse_expr()?);
                        if matches!(self.peek(), Tok::Comma) {
                            self.next();
                        } else {
                            break;
                        }
                    }
                    self.expect(&Tok::RBracket)?;
                    rows.push(row);
                    if matches!(self.peek(), Tok::Comma) {
                        self.next();
                    } else {
                        break;
                    }
                }
                self.expect(&Tok::RBracket)?;
                Ok(InlineSource::Rows(rows))
            }
            other => Err(format!("expected '[' or '$param' after '<-', got {other:?}")),
        }
    }

    /// `disjunction, disjunction, ...`
    fn parse_body(&mut self) -> Result<Body, String> {
        let mut items = Vec::new();
        loop {
            items.push(self.parse_disjunction()?);
            if !matches!(self.peek(), Tok::Comma) {
                break;
            }
            self.next();
            // A trailing comma: the body ends at a `)`, a query option, the
            // entry rule, another named rule head, or the end of the query.
            if matches!(
                self.peek(),
                Tok::RParen | Tok::RBrace | Tok::Colon | Tok::Question | Tok::Eof
            ) || self.is_rule_head_start(self.pos)
            {
                break;
            }
        }
        Ok(Body::And(items))
    }

    /// True if `self.toks[offset..]` begins a rule head (`name[...] :=` or `name[...] <-`).
    fn is_rule_head_start(&self, offset: usize) -> bool {
        if !matches!(self.toks.get(offset), Some(Tok::Ident(_))) {
            return false;
        }
        if !matches!(self.toks.get(offset + 1), Some(Tok::LBracket)) {
            return false;
        }
        let mut depth = 0usize;
        let mut i = offset + 1;
        while let Some(tok) = self.toks.get(i) {
            match tok {
                Tok::LBracket => depth += 1,
                Tok::RBracket => {
                    depth = depth.saturating_sub(1);
                    if depth == 0 {
                        return matches!(
                            self.toks.get(i + 1),
                            Some(Tok::Assign | Tok::LeftArrow)
                        );
                    }
                }
                Tok::Eof => return false,
                _ => {}
            }
            i += 1;
        }
        false
    }

    /// `atom or atom or ...`: `or` binds tighter than the comma.
    fn parse_disjunction(&mut self) -> Result<Body, String> {
        let mut alternatives = vec![self.parse_body_atom()?];
        while matches!(self.peek(), Tok::Ident(s) if s == "or") {
            self.next();
            alternatives.push(self.parse_body_atom()?);
        }
        Ok(if alternatives.len() == 1 {
            alternatives.pop().expect("one alternative")
        } else {
            Body::Or(alternatives)
        })
    }

    fn is_atom_start(&self, offset: usize) -> bool {
        match self.toks.get(offset) {
            Some(Tok::Star) => true,
            Some(Tok::Ident(name)) if name != "not" => {
                matches!(self.toks.get(offset + 1), Some(Tok::LBracket | Tok::LBrace))
            }
            _ => false,
        }
    }

    /// One atom of a body: `not atom`, a relation or rule application, a
    /// unification, a condition, or a parenthesised body.
    fn parse_body_atom(&mut self) -> Result<Body, String> {
        // `not` negates the whole atom that follows, so `not a == 1 && b`
        // is `not (a == 1 && b)`; `!` is the operator that negates one operand.
        if matches!(self.peek(), Tok::Ident(s) if s == "not") {
            self.next();
            let inner = self.nested(|parser| parser.parse_body_atom())?;
            return Ok(Body::Not(Box::new(inner)));
        }

        if self.is_atom_start(self.pos) {
            return Ok(Body::Item(self.parse_atom()?));
        }

        // Check `var = expr` (single `=`, not `==`)
        if matches!(self.peek(), Tok::Ident(_))
            && matches!(self.toks.get(self.pos + 1), Some(Tok::SingleEq))
        {
            let Tok::Ident(var) = self.next() else {
                unreachable!();
            };
            if matches!(var.as_str(), "true" | "false" | "null") {
                return Err(format!("cannot bind literal {var:?} with `=`"));
            }
            self.next(); // consume '='
            let expr = self.parse_expr()?;
            return Ok(Body::Item(BodyItem::Bind { var, expr }));
        }

        // `var in list`
        if matches!(self.peek(), Tok::Ident(_))
            && matches!(self.toks.get(self.pos + 1), Some(Tok::Ident(word)) if word == "in")
        {
            let Tok::Ident(var) = self.next() else {
                unreachable!();
            };
            if matches!(var.as_str(), "true" | "false" | "null") {
                return Err(format!("cannot bind literal {var:?} with `in`"));
            }
            self.next(); // consume 'in'
            let expr = self.parse_expr()?;
            return Ok(Body::Item(BodyItem::Each { var, expr }));
        }

        if matches!(self.peek(), Tok::LParen) {
            // `(` opens either a parenthesised expression, `(a || b) && c`,
            // or a parenthesised body, `(p[x], q[x])`.  Try the expression
            // first, as CozoScript does.
            let start = self.pos;
            let (expr_error, expr_stop) = match self.parse_expr() {
                Ok(expr) => return Ok(Body::Item(BodyItem::Filter(expr))),
                Err(error) => (error, self.pos),
            };
            self.pos = start;
            self.next(); // consume '('
            let group = self.nested(|parser| {
                let body = parser.parse_body()?;
                parser.expect(&Tok::RParen)?;
                Ok(body)
            });
            return match group {
                Ok(body) => Ok(body),
                // Report whichever reading got further into the text.
                Err(_) if expr_stop > self.pos => Err(expr_error),
                Err(error) => Err(error),
            };
        }

        let expr = self.parse_expr()?;
        Ok(Body::Item(BodyItem::Filter(expr)))
    }

    fn parse_atom(&mut self) -> Result<BodyItem, String> {
        let stored = if matches!(self.peek(), Tok::Star) {
            self.next();
            true
        } else {
            false
        };
        let Tok::Ident(name) = self.next() else {
            return Err("expected relation name in atom".into());
        };
        let args = match self.next() {
            Tok::LBracket => {
                let mut terms = Vec::new();
                while !matches!(self.peek(), Tok::RBracket | Tok::Eof) {
                    terms.push(self.parse_term()?);
                    if matches!(self.peek(), Tok::Comma) {
                        self.next();
                    } else {
                        break;
                    }
                }
                self.expect(&Tok::RBracket)?;
                AtomArgs::Positional(terms)
            }
            Tok::LBrace => {
                let mut pairs = Vec::new();
                while !matches!(self.peek(), Tok::RBrace | Tok::Eof) {
                    let Tok::Ident(col) = self.next() else {
                        return Err("expected column name in named atom".into());
                    };
                    let term = if matches!(self.peek(), Tok::Colon) {
                        self.next();
                        self.parse_term()?
                    } else {
                        Term::Var(col.clone())
                    };
                    pairs.push((col, term));
                    if matches!(self.peek(), Tok::Comma) {
                        self.next();
                    } else {
                        break;
                    }
                }
                self.expect(&Tok::RBrace)?;
                AtomArgs::Named(pairs)
            }
            other => return Err(format!("expected '[' or '{{' after {name}, got {other:?}")),
        };
        Ok(BodyItem::Atom {
            negated: false,
            stored,
            name,
            args,
        })
    }

    fn parse_term(&mut self) -> Result<Term, String> {
        match self.next() {
            Tok::Ident(s) if s == "_" => Ok(Term::Wildcard),
            Tok::Ident(s) if s == "true" => Ok(Term::Lit(DValue::Bool(true))),
            Tok::Ident(s) if s == "false" => Ok(Term::Lit(DValue::Bool(false))),
            Tok::Ident(s) if s == "null" => Ok(Term::Lit(DValue::Null)),
            Tok::Ident(s) => Ok(Term::Var(s)),
            Tok::Param(p) => Ok(Term::Param(p)),
            Tok::Str(s) => Ok(Term::Lit(DValue::Str(s))),
            Tok::Int(n) => Ok(Term::Lit(DValue::Int(n))),
            Tok::Float(f) => Ok(Term::Lit(DValue::Float(f))),
            Tok::Minus => match self.next() {
                Tok::Int(n) => Ok(Term::Lit(DValue::Int(-n))),
                Tok::Float(f) => Ok(Term::Lit(DValue::Float(-f))),
                other => Err(format!("expected number after '-', got {other:?}")),
            },
            other => Err(format!("unexpected token {other:?} in atom term")),
        }
    }

    fn parse_expr(&mut self) -> Result<Expr, String> {
        let (expr, _) = self.parse_binary(0)?;
        Ok(expr)
    }

    /// The binary operator at the cursor, its binding power (a higher power
    /// binds tighter) and whether it associates to the right.  The order is
    /// CozoScript's: `||`, `&&`, ordering, equality, `%`, `+ - ++`, `* /`, `^`.
    fn peek_binary(&self) -> Option<(BinaryOp, u8, bool)> {
        Some(match self.peek() {
            Tok::OrOr => (BinaryOp::Or, 1, false),
            Tok::AndAnd => (BinaryOp::And, 2, false),
            Tok::Ident(s) if s == "and" => (BinaryOp::And, 2, false),
            Tok::Lt => (BinaryOp::Bin(BinOp::Lt), 3, false),
            Tok::Le => (BinaryOp::Bin(BinOp::Le), 3, false),
            Tok::Gt => (BinaryOp::Bin(BinOp::Gt), 3, false),
            Tok::Ge => (BinaryOp::Bin(BinOp::Ge), 3, false),
            Tok::Eq => (BinaryOp::Bin(BinOp::Eq), 4, false),
            Tok::Ne => (BinaryOp::Bin(BinOp::Ne), 4, false),
            Tok::Percent => (BinaryOp::Bin(BinOp::Mod), 5, false),
            Tok::Plus => (BinaryOp::Bin(BinOp::Add), 6, false),
            Tok::PlusPlus => (BinaryOp::Bin(BinOp::Concat), 6, false),
            Tok::Minus => (BinaryOp::Bin(BinOp::Sub), 6, false),
            Tok::Star => (BinaryOp::Bin(BinOp::Mul), 7, false),
            Tok::Slash => (BinaryOp::Bin(BinOp::Div), 7, false),
            Tok::Caret => (BinaryOp::Bin(BinOp::Pow), 8, true),
            _ => return None,
        })
    }

    /// Precedence climbing.  Returns the expression and the depth of its tree;
    /// a chain of one operator is a loop here, not recursion.
    fn parse_binary(&mut self, min_power: u8) -> Result<(Expr, usize), String> {
        let (mut left, mut depth) = self.parse_prefix()?;
        while let Some((op, power, right_assoc)) = self.peek_binary() {
            if power < min_power {
                break;
            }
            self.next();
            let (right, right_depth) = if right_assoc {
                self.nested(|parser| parser.parse_binary(power))?
            } else {
                self.parse_binary(power + 1)?
            };
            (left, depth) = match (op, left) {
                (BinaryOp::And, Expr::And(mut items)) => {
                    items.push(right);
                    (Expr::And(items), depth.max(deeper(right_depth)?))
                }
                (BinaryOp::Or, Expr::Or(mut items)) => {
                    items.push(right);
                    (Expr::Or(items), depth.max(deeper(right_depth)?))
                }
                (BinaryOp::And, first) => {
                    (Expr::And(vec![first, right]), deeper(depth.max(right_depth))?)
                }
                (BinaryOp::Or, first) => {
                    (Expr::Or(vec![first, right]), deeper(depth.max(right_depth))?)
                }
                (BinaryOp::Bin(op), first) => (
                    Expr::Bin {
                        op,
                        left: Box::new(first),
                        right: Box::new(right),
                    },
                    deeper(depth.max(right_depth))?,
                ),
            };
        }
        Ok((left, depth))
    }

    /// `!x` and `-x` bind tighter than any binary operator.
    fn parse_prefix(&mut self) -> Result<(Expr, usize), String> {
        match self.peek() {
            Tok::Bang => {
                self.next();
                let (inner, depth) = self.nested(|parser| parser.parse_prefix())?;
                Ok((Expr::Not(Box::new(inner)), deeper(depth)?))
            }
            Tok::Minus => {
                self.next();
                let (inner, depth) = self.nested(|parser| parser.parse_prefix())?;
                Ok((Expr::Neg(Box::new(inner)), deeper(depth)?))
            }
            Tok::Ident(s) if s == "not" => Err(
                "`not` negates a whole body atom and cannot be used inside an \
                 expression; use `!` there"
                    .into(),
            ),
            _ => self.parse_primary(),
        }
    }

    fn parse_primary(&mut self) -> Result<(Expr, usize), String> {
        match self.next() {
            Tok::LParen => self.nested(|parser| {
                let inner = parser.parse_binary(0)?;
                parser.expect(&Tok::RParen)?;
                Ok(inner)
            }),
            Tok::LBracket => self.nested(|parser| {
                let mut items = Vec::new();
                let mut depth = 0;
                while !matches!(parser.peek(), Tok::RBracket | Tok::Eof) {
                    let (item, item_depth) = parser.parse_binary(0)?;
                    items.push(item);
                    depth = depth.max(item_depth);
                    if matches!(parser.peek(), Tok::Comma) {
                        parser.next();
                    } else {
                        break;
                    }
                }
                parser.expect(&Tok::RBracket)?;
                Ok((Expr::List(items), deeper(depth)?))
            }),
            Tok::Int(n) => Ok((Expr::Lit(DValue::Int(n)), 1)),
            Tok::Float(f) => Ok((Expr::Lit(DValue::Float(f)), 1)),
            Tok::Str(s) => Ok((Expr::Lit(DValue::Str(s)), 1)),
            Tok::Param(p) => Ok((Expr::Param(p), 1)),
            Tok::Ident(s) => match s.as_str() {
                "true" => Ok((Expr::Lit(DValue::Bool(true)), 1)),
                "false" => Ok((Expr::Lit(DValue::Bool(false)), 1)),
                "null" => Ok((Expr::Lit(DValue::Null), 1)),
                _ => {
                    if !matches!(self.peek(), Tok::LParen) {
                        return Ok((Expr::Var(s), 1));
                    }
                    self.next();
                    self.nested(|parser| {
                        let mut args = Vec::new();
                        let mut depth = 0;
                        while !matches!(parser.peek(), Tok::RParen | Tok::Eof) {
                            let (arg, arg_depth) = parser.parse_binary(0)?;
                            args.push(arg);
                            depth = depth.max(arg_depth);
                            if matches!(parser.peek(), Tok::Comma) {
                                parser.next();
                            } else {
                                break;
                            }
                        }
                        parser.expect(&Tok::RParen)?;
                        Ok((Expr::Call { func: s, args }, deeper(depth)?))
                    })
                }
            },
            other => Err(format!("unexpected token {other:?} in expression")),
        }
    }
}

// ---------------------------------------------------------------------------
// Expression evaluator
// ---------------------------------------------------------------------------

/// What evaluation needs besides the rows: the query's parameters, when it
/// has to stop, and the regular expressions compiled so far.
struct Context<'a> {
    params: &'a FxHashMap<String, DValue>,
    /// When the query times out, and the `:timeout` it was given.
    deadline: Option<(std::time::Instant, f64)>,
    regexes: std::cell::RefCell<FxHashMap<String, regex::Regex>>,
}

/// The most compiled patterns kept; a query that computes its patterns from
/// data compiles the rest each time.
const MAX_CACHED_REGEXES: usize = 256;

impl Context<'_> {
    fn check_deadline(&self) -> Result<(), String> {
        match self.deadline {
            Some((deadline, seconds)) if std::time::Instant::now() >= deadline => Err(format!(
                "the query timed out: it ran longer than its `:timeout {seconds}` seconds"
            )),
            _ => Ok(()),
        }
    }

    fn regex_matches(&self, text: &str, pattern: &str) -> Result<bool, String> {
        if let Some(regex) = self.regexes.borrow().get(pattern) {
            return Ok(regex.is_match(text));
        }
        let regex = regex::RegexBuilder::new(pattern)
            .size_limit(1 << 20)
            .build()
            .map_err(|error| format!("invalid regular expression {pattern:?}: {error}"))?;
        let matched = regex.is_match(text);
        let mut cache = self.regexes.borrow_mut();
        if cache.len() < MAX_CACHED_REGEXES {
            cache.insert(pattern.to_owned(), regex);
        }
        Ok(matched)
    }
}

fn eval_expr(
    expr: &Expr,
    env: &FxHashMap<String, DValue>,
    ctx: &Context<'_>,
) -> Result<DValue, String> {
    match expr {
        Expr::Lit(v) => Ok(v.clone()),
        Expr::Var(name) => env
            .get(name)
            .cloned()
            .ok_or_else(|| format!("unbound variable {name:?} in Datalog expression")),
        Expr::Param(name) => ctx
            .params
            .get(name)
            .cloned()
            .ok_or_else(|| format!("missing parameter ${name} in Datalog query")),
        Expr::List(items) => {
            let vals = items
                .iter()
                .map(|e| eval_expr(e, env, ctx))
                .collect::<Result<Vec<_>, _>>()?;
            checked_list(vals)
        }
        Expr::Not(inner) => {
            let value = eval_expr(inner, env, ctx)?;
            Ok(DValue::Bool(!expect_bool(&value, "'negate' (`!`)")?))
        }
        Expr::Neg(inner) => match eval_expr(inner, env, ctx)? {
            DValue::Int(i) => Ok(DValue::Int(i.wrapping_neg())),
            DValue::Float(f) => Ok(DValue::Float(-f)),
            other => Err(format!(
                "minus can only be applied to numbers, got {}",
                describe(&other)
            )),
        },
        // Every operand is evaluated, as in CozoDB: an error in a later
        // operand is reported even when an earlier one decides the result.
        Expr::And(items) => {
            let mut all = true;
            for item in items {
                all &= expect_bool(&eval_expr(item, env, ctx)?, "'and' (`&&`)")?;
            }
            Ok(DValue::Bool(all))
        }
        Expr::Or(items) => {
            let mut any = false;
            for item in items {
                any |= expect_bool(&eval_expr(item, env, ctx)?, "'or' (`||`)")?;
            }
            Ok(DValue::Bool(any))
        }
        Expr::Bin { op, left, right } => {
            let l = eval_expr(left, env, ctx)?;
            let r = eval_expr(right, env, ctx)?;
            Ok(match op {
                BinOp::Eq => DValue::Bool(values_equal(&l, &r)),
                BinOp::Ne => DValue::Bool(!values_equal(&l, &r)),
                BinOp::Lt => DValue::Bool(compare(&l, &r)? == Ordering::Less),
                BinOp::Le => DValue::Bool(compare(&l, &r)? != Ordering::Greater),
                BinOp::Gt => DValue::Bool(compare(&l, &r)? == Ordering::Greater),
                BinOp::Ge => DValue::Bool(compare(&l, &r)? != Ordering::Less),
                BinOp::Add => arithmetic("addition", &l, &r, i64::wrapping_add, |a, b| a + b)?,
                BinOp::Sub => arithmetic("subtraction", &l, &r, i64::wrapping_sub, |a, b| a - b)?,
                BinOp::Mul => {
                    arithmetic("multiplication", &l, &r, i64::wrapping_mul, |a, b| a * b)?
                }
                // Division is always floating point: 7 / 2 is 3.5, 4 / 2 is 2.0.
                BinOp::Div => {
                    let (a, b) = both_numbers("division", &l, &r)?;
                    DValue::Float(a / b)
                }
                BinOp::Mod => match (&l, &r) {
                    (DValue::Int(_), DValue::Int(0)) => {
                        return Err("'mod' requires a non-zero divisor".into());
                    }
                    (DValue::Int(a), DValue::Int(b)) => DValue::Int(a.wrapping_rem(*b)),
                    _ => {
                        let (a, b) = both_numbers("'mod' (`%`)", &l, &r)?;
                        DValue::Float(a % b)
                    }
                },
                BinOp::Pow => {
                    let (a, b) = both_numbers("exponentiation", &l, &r)?;
                    DValue::Float(a.powf(b))
                }
                BinOp::Concat => concatenate("`++`", vec![l, r])?,
            })
        }
        // `if` evaluates only the branch it takes, so that a guard such as
        // `if(is_string(x), length(x), 0)` works.
        Expr::Call { func, args } if func == "if" => {
            let condition = eval_expr(&args[0], env, ctx)?;
            if expect_bool(&condition, "the condition of 'if'")? {
                eval_expr(&args[1], env, ctx)
            } else {
                eval_expr(&args[2], env, ctx)
            }
        }
        Expr::Call { func, args } => {
            let vals = args
                .iter()
                .map(|a| eval_expr(a, env, ctx))
                .collect::<Result<Vec<_>, _>>()?;
            call_function(func, vals, ctx)
        }
    }
}

/// How a value reads in an error message.
fn describe(value: &DValue) -> String {
    match value {
        DValue::Null => "null".to_owned(),
        DValue::Bool(b) => format!("the boolean {b}"),
        DValue::Int(i) if is_interned_id(*i) => format!(
            "the interned id {i} (a path or qualified name is stored as an id: bind its \
             text with *interned[id, text])"
        ),
        DValue::Int(i) => format!("the integer {i}"),
        DValue::Float(f) => format!("the float {f}"),
        DValue::Str(s) => {
            let shown: String = s.chars().take(40).collect();
            format!("the string {shown:?}")
        }
        DValue::Bytes(_) => "a bytes value".to_owned(),
        DValue::List(_) => "a list".to_owned(),
    }
}

fn expect_bool(value: &DValue, operator: &str) -> Result<bool, String> {
    match value {
        DValue::Bool(b) => Ok(*b),
        other => Err(format!("{operator} requires booleans, got {}", describe(other))),
    }
}

fn expect_str<'a>(value: &'a DValue, function: &str) -> Result<&'a str, String> {
    match value {
        DValue::Str(s) => Ok(s),
        other => Err(format!("'{function}' requires strings, got {}", describe(other))),
    }
}

fn as_number(value: &DValue) -> Option<f64> {
    match value {
        DValue::Int(i) => Some(*i as f64),
        DValue::Float(f) => Some(*f),
        _ => None,
    }
}

fn both_numbers(operation: &str, left: &DValue, right: &DValue) -> Result<(f64, f64), String> {
    match (as_number(left), as_number(right)) {
        (Some(a), Some(b)) => Ok((a, b)),
        (None, _) => Err(format!("{operation} requires numbers, got {}", describe(left))),
        (_, None) => Err(format!("{operation} requires numbers, got {}", describe(right))),
    }
}

/// `+`, `-` and `*`: integers stay integers and wrap, as in CozoDB; a float
/// on either side makes the result a float.
fn arithmetic(
    operation: &str,
    left: &DValue,
    right: &DValue,
    on_ints: fn(i64, i64) -> i64,
    on_floats: fn(f64, f64) -> f64,
) -> Result<DValue, String> {
    if let (DValue::Int(a), DValue::Int(b)) = (left, right) {
        return Ok(DValue::Int(on_ints(*a, *b)));
    }
    let (a, b) = both_numbers(operation, left, right).map_err(|error| {
        if matches!((left, right), (DValue::Str(_), DValue::Str(_))) {
            format!("{error}; strings are joined with `++` or concat()")
        } else {
            error
        }
    })?;
    Ok(DValue::Float(on_floats(a, b)))
}

/// `==`: numbers compare by value, so `1 == 1.0`; anything else has to be
/// the same value.
fn values_equal(left: &DValue, right: &DValue) -> bool {
    match (left, right) {
        (DValue::Int(a), DValue::Float(b)) | (DValue::Float(b), DValue::Int(a)) => {
            (*a as f64) == *b
        }
        (DValue::Float(a), DValue::Float(b)) => a == b,
        _ => left == right,
    }
}

/// `<`, `<=`, `>`, `>=`: only values of one type are ordered.  Comparing a
/// number with a string is a mistake in the query (most often an interned id
/// compared with text), and CozoDB rejects it too.
fn compare(left: &DValue, right: &DValue) -> Result<Ordering, String> {
    if let (Some(a), Some(b)) = (as_number(left), as_number(right)) {
        return Ok(match (left, right) {
            (DValue::Int(x), DValue::Int(y)) => x.cmp(y),
            _ => a.partial_cmp(&b).unwrap_or_else(|| a.total_cmp(&b)),
        });
    }
    if left.type_rank() == right.type_rank() {
        return Ok(left.cmp(right));
    }
    Err(format!(
        "comparison can only be done between the same datatypes, got {} and {}",
        describe(left),
        describe(right)
    ))
}

/// Strings joined into a string, or lists into a list.
fn concatenate(what: &str, values: Vec<DValue>) -> Result<DValue, String> {
    if values.iter().all(|value| matches!(value, DValue::Str(_))) {
        let mut out = String::new();
        for value in &values {
            if let DValue::Str(s) = value {
                out.push_str(s);
            }
        }
        return Ok(DValue::Str(out));
    }
    if values.iter().all(|value| matches!(value, DValue::List(_))) {
        let mut out = Vec::new();
        for value in values {
            if let DValue::List(items) = value {
                out.extend(items);
            }
        }
        return checked_list(out);
    }
    let odd = values
        .iter()
        .find(|value| !matches!(value, DValue::Str(_)))
        .or_else(|| values.iter().find(|value| !matches!(value, DValue::List(_))))
        .map(describe)
        .unwrap_or_default();
    Err(format!(
        "{what} requires strings, or lists, got {odd}; convert with to_string() first"
    ))
}

/// A value as CozoDB's `to_string` writes it: text as it is, anything else as
/// compact JSON.
fn value_text(value: &DValue, nested: bool) -> String {
    match value {
        DValue::Str(s) if !nested => s.clone(),
        DValue::Str(s) => serde_json::Value::String(s.clone()).to_string(),
        DValue::Null => "null".to_owned(),
        DValue::Bool(b) => b.to_string(),
        DValue::Int(i) => i.to_string(),
        DValue::Float(f) => serde_json::Number::from_f64(*f)
            .map_or_else(|| f.to_string(), |number| number.to_string()),
        DValue::Bytes(bytes) => serde_json::json!(bytes).to_string(),
        DValue::List(items) => {
            let parts: Vec<String> = items.iter().map(|item| value_text(item, true)).collect();
            format!("[{}]", parts.join(","))
        }
    }
}

/// Apply a function from [`function_arity`]; the argument count is checked
/// when the query is planned.  Functions are strict about types: applied to
/// the wrong type they are an error, not `false` or an empty string.
fn call_function(func: &str, vals: Vec<DValue>, ctx: &Context<'_>) -> Result<DValue, String> {
    match func {
        // The pattern may match anywhere in the text; anchor it with ^ and $.
        "regex_matches" => Ok(DValue::Bool(ctx.regex_matches(
            expect_str(&vals[0], func)?,
            expect_str(&vals[1], func)?,
        )?)),
        "is_null" => Ok(DValue::Bool(matches!(vals[0], DValue::Null))),
        "is_int" => Ok(DValue::Bool(matches!(vals[0], DValue::Int(_)))),
        "is_float" => Ok(DValue::Bool(matches!(vals[0], DValue::Float(_)))),
        "is_num" => Ok(DValue::Bool(as_number(&vals[0]).is_some())),
        "is_string" => Ok(DValue::Bool(matches!(vals[0], DValue::Str(_)))),
        "is_list" => Ok(DValue::Bool(matches!(vals[0], DValue::List(_)))),
        "is_bytes" => Ok(DValue::Bool(matches!(vals[0], DValue::Bytes(_)))),
        "coalesce" => Ok(vals
            .into_iter()
            .find(|value| !matches!(value, DValue::Null))
            .unwrap_or(DValue::Null)),
        "starts_with" => Ok(DValue::Bool(
            expect_str(&vals[0], func)?.starts_with(expect_str(&vals[1], func)?),
        )),
        "ends_with" => Ok(DValue::Bool(
            expect_str(&vals[0], func)?.ends_with(expect_str(&vals[1], func)?),
        )),
        "str_includes" => Ok(DValue::Bool(
            expect_str(&vals[0], func)?.contains(expect_str(&vals[1], func)?),
        )),
        "lowercase" => Ok(DValue::Str(expect_str(&vals[0], func)?.to_lowercase())),
        "uppercase" => Ok(DValue::Str(expect_str(&vals[0], func)?.to_uppercase())),
        "concat" => concatenate("'concat'", vals),
        "is_in" => match &vals[1] {
            DValue::List(items) => Ok(DValue::Bool(items.contains(&vals[0]))),
            other => Err(format!(
                "right hand side of 'is_in' must be a list, got {}",
                describe(other)
            )),
        },
        "length" => match &vals[0] {
            DValue::Str(s) => Ok(DValue::Int(s.chars().count() as i64)),
            DValue::List(items) => Ok(DValue::Int(items.len() as i64)),
            DValue::Bytes(b) => Ok(DValue::Int(b.len() as i64)),
            other => Err(format!(
                "'length' requires lists, strings or bytes, got {}",
                describe(other)
            )),
        },
        "to_string" => Ok(DValue::Str(value_text(&vals[0], false))),
        "max" | "min" => {
            if let Some(odd) = vals.iter().find(|value| as_number(value).is_none()) {
                return Err(format!(
                    "'{func}' can only be applied to numbers, got {}",
                    describe(odd)
                ));
            }
            let picked = if func == "max" {
                vals.into_iter().max()
            } else {
                vals.into_iter().min()
            };
            Ok(picked.unwrap_or(DValue::Null))
        }
        other => Err(format!("No implementation found for function `{other}`")),
    }
}

// ---------------------------------------------------------------------------
// Stratification & Execution Engine
// ---------------------------------------------------------------------------

pub struct QueryResult {
    pub headers: Vec<String>,
    pub rows: Vec<Vec<DValue>>,
}

/// Run `script` and return its `?` relation.
///
/// Nothing in a query may take the process down: the parser bounds nesting,
/// arithmetic wraps, and a panic that still gets out of the engine is turned
/// into an ordinary error here, before it can unwind through the caller's
/// lock on the database and poison it for every later query.
pub(crate) fn run_datalog(
    db: &mut FactDbInner,
    script: &str,
    params: &FxHashMap<String, DValue>,
    read_only: bool,
    decode: bool,
) -> Result<QueryResult, String> {
    let outcome = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        evaluate(db, script, params, read_only, decode)
    }));
    outcome.unwrap_or_else(|payload| {
        let detail = payload
            .downcast_ref::<&str>()
            .map(|text| (*text).to_owned())
            .or_else(|| payload.downcast_ref::<String>().cloned())
            .unwrap_or_else(|| "no message".to_owned());
        Err(format!(
            "internal error in the Datalog engine ({detail}); please report the query"
        ))
    })
}

/// Every definition of a relation has to have the same shape: a rule may have
/// several `:=` bodies, but their heads agree on the columns and on which of
/// them aggregate, and a `<-` relation is defined exactly once.
fn check_definitions(program: &Program) -> Result<(), String> {
    let mut inline_names: FxHashSet<&str> = FxHashSet::default();
    for inline in &program.inline_rules {
        if !inline_names.insert(inline.name.as_str()) {
            return Err(format!(
                "The rule '{}' cannot have multiple definitions since it is defined with `<-`",
                inline.name
            ));
        }
    }
    let mut shapes: FxHashMap<&str, Vec<Option<&str>>> = FxHashMap::default();
    for rule in &program.rules {
        if inline_names.contains(rule.name.as_str()) {
            return Err(format!(
                "The rule '{}' cannot have multiple definitions since it is defined with `<-`",
                rule.name
            ));
        }
        let shape: Vec<Option<&str>> = rule
            .head
            .iter()
            .map(|col| match col {
                HeadCol::Var(_) => None,
                HeadCol::Agg { func, .. } => Some(func.as_str()),
            })
            .collect();
        match shapes.get(rule.name.as_str()) {
            Some(first) if *first != shape => {
                return Err(format!(
                    "Rule {} has multiple definitions with conflicting heads",
                    rule.name
                ));
            }
            Some(_) => {}
            None => {
                shapes.insert(rule.name.as_str(), shape);
            }
        }
    }
    if !shapes.contains_key("?") && !inline_names.contains("?") {
        return Err("the query has no entry rule: define `?[...] := ...` or `?[...] <- ...`".into());
    }
    Ok(())
}

/// The functions an expression may call: name to (fewest, most) arguments.
fn function_arity(name: &str) -> Option<(usize, usize)> {
    Some(match name {
        "starts_with" | "ends_with" | "str_includes" | "is_in" | "regex_matches" => (2, 2),
        "lowercase" | "uppercase" | "length" | "to_string" => (1, 1),
        "is_null" | "is_int" | "is_float" | "is_num" | "is_string" | "is_list" | "is_bytes" => {
            (1, 1)
        }
        "concat" | "max" | "min" | "coalesce" => (1, usize::MAX),
        "if" => (3, 3),
        _ => return None,
    })
}

/// The aggregations a rule head may apply.
const AGGREGATES: &[&str] = &[
    "count",
    "count_unique",
    "sum",
    "mean",
    "min",
    "max",
    "collect",
    "unique",
];

fn check_param(name: &str, params: &FxHashMap<String, DValue>) -> Result<(), String> {
    if params.contains_key(name) {
        Ok(())
    } else {
        Err(format!("Required parameter ${name} not found"))
    }
}

/// Every function an expression calls exists and takes that many arguments,
/// and every parameter it reads was passed.
fn check_expr(expr: &Expr, params: &FxHashMap<String, DValue>) -> Result<(), String> {
    match expr {
        Expr::Lit(_) | Expr::Var(_) => Ok(()),
        Expr::Param(name) => check_param(name, params),
        Expr::List(items) | Expr::And(items) | Expr::Or(items) => {
            items.iter().try_for_each(|item| check_expr(item, params))
        }
        Expr::Not(inner) | Expr::Neg(inner) => check_expr(inner, params),
        Expr::Bin { left, right, .. } => {
            check_expr(left, params)?;
            check_expr(right, params)
        }
        Expr::Call { func, args } => {
            let Some((fewest, most)) = function_arity(func) else {
                let hint = if AGGREGATES.contains(&func.as_str()) {
                    format!(" (`{func}` is an aggregation: it belongs in a rule head)")
                } else {
                    String::new()
                };
                return Err(format!("No implementation found for function `{func}`{hint}"));
            };
            if args.len() < fewest || args.len() > most {
                return Err(format!(
                    "Wrong number of arguments for function '{func}': got {}",
                    args.len()
                ));
            }
            args.iter().try_for_each(|arg| check_expr(arg, params))
        }
    }
}

fn check_all_bound(
    expr: &Expr,
    bound: &FxHashSet<String>,
    place: &str,
    rule: &str,
) -> Result<(), String> {
    let mut used = FxHashSet::default();
    expr_vars(expr, &mut used);
    let mut unbound: Vec<&String> = used.iter().filter(|var| !bound.contains(*var)).collect();
    unbound.sort();
    match unbound.first() {
        None => Ok(()),
        Some(var) => Err(format!(
            "unbound variable `{var}` in {place} of rule {rule}: no positive atom or \
             unification binds it"
        )),
    }
}

/// Reject, before anything is evaluated and whatever the data holds, a query
/// that names a relation, rule, column, function, aggregation or parameter
/// that does not exist, applies a rule with the wrong number of arguments, or
/// uses a variable that nothing binds.  An unchecked query of that kind
/// returns no rows, which a policy check reads as "no violations".
fn check_program(
    db: &FactDbInner,
    program: &Program,
    params: &FxHashMap<String, DValue>,
) -> Result<(), String> {
    let mut arity: FxHashMap<&str, usize> = FxHashMap::default();
    for inline in &program.inline_rules {
        arity.insert(inline.name.as_str(), inline.cols.len());
        match &inline.source {
            InlineSource::Param(name) => check_param(name, params)?,
            InlineSource::Rows(rows) => {
                // A row is made of constants: there is nothing to bind a variable.
                let nothing_bound = FxHashSet::default();
                for cell in rows.iter().flatten() {
                    check_expr(cell, params)?;
                    check_all_bound(cell, &nothing_bound, "a row", &inline.name)?;
                }
            }
        }
    }
    for rule in &program.rules {
        arity.entry(rule.name.as_str()).or_insert(rule.head.len());
    }

    for rule in &program.rules {
        let bound = bound_variables(&rule.body);
        for item in &rule.body {
            match item {
                BodyItem::Atom { stored, name, args, .. } => {
                    for term in atom_terms(args) {
                        if let Term::Param(param) = term {
                            check_param(param, params)?;
                        }
                    }
                    if *stored {
                        resolve_stored_terms(db, name, args)?;
                        continue;
                    }
                    let AtomArgs::Positional(terms) = args else {
                        return Err(format!(
                            "the rule application {name}{{...}} cannot take named arguments; \
                             write {name}[...] (named arguments are for stored relations, \
                             *relation{{column: value}})"
                        ));
                    };
                    let Some(expected) = arity.get(name.as_str()) else {
                        let hint = if db.relation_columns(name).is_some() {
                            format!("; to read the stored relation write *{name}[...]")
                        } else {
                            String::new()
                        };
                        return Err(format!("Requested rule {name} not found{hint}"));
                    };
                    if terms.len() != *expected {
                        return Err(format!(
                            "Arity mismatch for rule application {name}: the rule has \
                             {expected} columns, got {}",
                            terms.len()
                        ));
                    }
                }
                BodyItem::Bind { var, expr } => {
                    check_expr(expr, params)?;
                    check_all_bound(expr, &bound, &format!("`{var} = ...`"), &rule.name)?;
                }
                BodyItem::Each { var, expr } => {
                    check_expr(expr, params)?;
                    check_all_bound(expr, &bound, &format!("`{var} in ...`"), &rule.name)?;
                }
                BodyItem::Filter(expr) => {
                    check_expr(expr, params)?;
                    check_all_bound(expr, &bound, "a condition", &rule.name)?;
                }
            }
        }
        for col in &rule.head {
            let var = match col {
                HeadCol::Var(var) => var,
                HeadCol::Agg { func, var } => {
                    if !AGGREGATES.contains(&func.as_str()) {
                        return Err(format!("Aggregation '{func}' not found"));
                    }
                    var
                }
            };
            if !bound.contains(var) {
                return Err(format!(
                    "Symbol '{var}' in the head of rule {} is unbound",
                    rule.name
                ));
            }
        }
    }

    let entry_columns: Vec<String> = program
        .inline_rules
        .iter()
        .find(|inline| inline.name == "?")
        .map(|inline| inline.cols.clone())
        .or_else(|| {
            program
                .rules
                .iter()
                .find(|rule| rule.name == "?")
                .map(|rule| rule.head.iter().map(HeadCol::header_name).collect())
        })
        .unwrap_or_default();
    for (col, _) in &program.order_by {
        if !entry_columns.contains(col) {
            return Err(format!("unknown :order column {col:?}"));
        }
    }
    Ok(())
}

/// The columns of a stored relation that hold interned ids: every file path
/// and every qualified name.  (The dictionary relations `intern` and
/// `interned` hold the ids themselves and are not listed.)
fn id_columns(relation: &str) -> &'static [&'static str] {
    match relation {
        "symbol" => &["qualified_name", "file_path", "parent"],
        "search_symbol" => &["file_path", "module_qualified_name", "parent"],
        "call" | "call_by_callee" | "call_by_file" => {
            &["caller_qn", "callee_qn", "file_path", "func_qn"]
        }
        "reference" => &["symbol_qn", "file_path", "func_qn"],
        "ref_by_block" => &["file_path", "func_qn", "symbol_qn"],
        "module_level_ref" | "type_binding" | "decorator_on" => &["symbol_qn", "file_path"],
        "trace_flow" | "cfg_edge" | "def_use" | "method_call" | "cfg_block"
        | "noncall_private_member_ref" | "reachable_block" => &["file_path", "func_qn"],
        "func_summary" => &["func_qn", "file_path"],
        "exported_symbol" => &["file_path", "qualified_name"],
        "flow_blob" | "source_loc" | "file_namespace" => &["file_path"],
        "import" => &["importing_file"],
        _ => &[],
    }
}

/// The id a text is stored under: the empty text is the default id, and a
/// text the database has never seen gets -1, which no row holds.
fn interned_id(db: &mut FactDbInner, text: &str) -> Result<i64, String> {
    if text.is_empty() {
        return Ok(ID_BASE);
    }
    let found = db.scan_relation("intern", &[(0, DValue::Str(text.to_owned()))])?;
    Ok(match found.first().and_then(|row| row.get(1)) {
        Some(DValue::Int(id)) => *id,
        _ => -1,
    })
}

/// Write the id for a string literal that sits in an id column of a stored
/// relation, so that `*call["pkg.mod.func", callee, ...]` and
/// `*symbol{file_path: "src/app.py"}` work as they read.
///
/// This is part of the engine, not of one of its callers: the Python
/// `FactGraph.run_query`, the standalone CLI and the MCP server all go
/// through [`run_datalog`].  Only a literal that is the whole argument is
/// converted; a comparison such as `caller == "pkg.mod.func"` still compares
/// an id with text (bind the id with `*intern["pkg.mod.func", caller]`).
fn literals_as_ids(
    db: &mut FactDbInner,
    program: &mut Program,
    params: &FxHashMap<String, DValue>,
) -> Result<(), String> {
    let mut known: FxHashMap<String, i64> = FxHashMap::default();
    for rule in &mut program.rules {
        for item in &mut rule.body {
            let BodyItem::Atom { stored: true, name, args, .. } = item else {
                continue;
            };
            let interned = id_columns(name);
            if interned.is_empty() {
                continue;
            }
            let Some(columns) = db.relation_columns(name) else {
                continue;
            };
            let targets: Vec<(&str, &mut Term)> = match args {
                AtomArgs::Positional(terms) => columns.iter().copied().zip(terms).collect(),
                AtomArgs::Named(pairs) => pairs
                    .iter_mut()
                    .map(|(column, term)| (column.as_str(), term))
                    .collect(),
            };
            for (column, term) in targets {
                if !interned.contains(&column) {
                    continue;
                }
                let text = match term {
                    Term::Lit(DValue::Str(s)) => s.clone(),
                    Term::Param(p) => match params.get(p) {
                        Some(DValue::Str(s)) => s.clone(),
                        _ => continue,
                    },
                    _ => continue,
                };
                let id = match known.get(text.as_str()) {
                    Some(id) => *id,
                    None => {
                        let id = interned_id(db, &text)?;
                        known.insert(text, id);
                        id
                    }
                };
                *term = Term::Lit(DValue::Int(id));
            }
        }
    }
    Ok(())
}

fn evaluate(
    db: &mut FactDbInner,
    script: &str,
    params: &FxHashMap<String, DValue>,
    read_only: bool,
    decode: bool,
) -> Result<QueryResult, String> {
    let toks = tokenize(script)?;
    let mut parser = Parser::new(toks);
    let mut program = parser.parse_program(read_only)?;

    if program.meta_relations {
        let names = db.relation_names();
        return Ok(QueryResult {
            headers: vec!["name".to_owned()],
            rows: names.into_iter().map(|n| vec![DValue::Str(n)]).collect(),
        });
    }

    check_definitions(&program)?;
    check_program(db, &program, params)?;
    literals_as_ids(db, &mut program, params)?;
    let ctx = Context {
        params,
        deadline: program.timeout.map(|seconds| {
            (std::time::Instant::now() + std::time::Duration::from_secs_f64(seconds), seconds)
        }),
        regexes: std::cell::RefCell::default(),
    };

    // Materialized derived & inline relations
    let mut relations: FxHashMap<String, FxHashSet<Vec<DValue>>> = FxHashMap::default();
    let mut headers_by_pred: FxHashMap<String, Vec<String>> = FxHashMap::default();

    for inline in &program.inline_rules {
        headers_by_pred
            .entry(inline.name.clone())
            .or_insert_with(|| inline.cols.clone());
        let entry = relations.entry(inline.name.clone()).or_default();
        match &inline.source {
            InlineSource::Rows(rows) => {
                let empty_env = FxHashMap::default();
                for row in rows {
                    if row.len() != inline.cols.len() {
                        return Err(format!(
                            "inline relation {} expects {} columns, got {}",
                            inline.name,
                            inline.cols.len(),
                            row.len()
                        ));
                    }
                    let evaluated: Vec<DValue> = row
                        .iter()
                        .map(|expr| eval_expr(expr, &empty_env, &ctx))
                        .collect::<Result<_, _>>()?;
                    entry.insert(evaluated);
                }
            }
            InlineSource::Param(pname) => {
                let val = params
                    .get(pname)
                    .ok_or_else(|| format!("missing parameter ${pname}"))?;
                let DValue::List(rows) = val else {
                    return Err(format!("parameter ${pname} must be a list of rows"));
                };
                for item in rows {
                    let DValue::List(row) = item else {
                        return Err(format!("each row in ${pname} must be a list"));
                    };
                    if row.len() != inline.cols.len() {
                        return Err(format!(
                            "inline relation {} expects {} columns, got a row of {} in ${pname}",
                            inline.name,
                            inline.cols.len(),
                            row.len()
                        ));
                    }
                    entry.insert(row.clone());
                }
            }
        }
    }

    // Group rules by head predicate name
    let mut pred_names: Vec<String> = Vec::new();
    let mut pred_seen: FxHashSet<String> = FxHashSet::default();
    let mut rules_by_pred: FxHashMap<String, Vec<&Rule>> = FxHashMap::default();
    for rule in &program.rules {
        headers_by_pred
            .entry(rule.name.clone())
            .or_insert_with(|| rule.head.iter().map(HeadCol::header_name).collect());
        if pred_seen.insert(rule.name.clone()) {
            pred_names.push(rule.name.clone());
        }
        rules_by_pred.entry(rule.name.clone()).or_default().push(rule);
    }

    // Evaluate the rules one recursive group at a time, dependencies first.
    for group in evaluation_groups(&pred_names, &program.rules)? {
        let preds = group.rules;
        loop {
            let mut any_added = false;
            for pred in &preds {
                ctx.check_deadline()?;
                let Some(pred_rules) = rules_by_pred.get(pred) else {
                    continue;
                };
                let has_agg = pred_rules
                    .iter()
                    .any(|r| r.head.iter().any(|c| matches!(c, HeadCol::Agg { .. })));
                if has_agg {
                    // Collect all raw bindings across all rules for this predicate
                    let mut all_envs: Vec<(&Rule, FxHashMap<String, DValue>)> = Vec::new();
                    for rule in pred_rules {
                        let envs = eval_rule_body(db, &rule.body, &relations, &ctx)?;
                        for env in envs {
                            all_envs.push((rule, env));
                        }
                    }
                    let new_rows = aggregate_rows(pred_rules[0], &all_envs, &ctx)?;
                    let target = relations.entry(pred.clone()).or_default();
                    for row in new_rows {
                        if target.insert(row) {
                            any_added = true;
                        }
                    }
                } else {
                    let mut additions: Vec<Vec<DValue>> = Vec::new();
                    for rule in pred_rules {
                        let envs = eval_rule_body(db, &rule.body, &relations, &ctx)?;
                        for env in envs {
                            let mut row = Vec::with_capacity(rule.head.len());
                            for col in &rule.head {
                                match col {
                                    HeadCol::Var(v) => {
                                        let val = env.get(v).cloned().ok_or_else(|| {
                                            format!("head variable {v:?} unbound in rule {}", rule.name)
                                        })?;
                                        row.push(val);
                                    }
                                    HeadCol::Agg { .. } => unreachable!(),
                                }
                            }
                            additions.push(row);
                        }
                    }
                    let target = relations.entry(pred.clone()).or_default();
                    for row in additions {
                        if target.insert(row) {
                            any_added = true;
                        }
                    }
                }
            }
            // A group that does not depend on itself is complete after one pass.
            if !any_added || !group.recursive {
                break;
            }
        }
    }

    let headers = headers_by_pred.remove("?").unwrap_or_default();
    let mut rows: Vec<Vec<DValue>> = relations
        .remove("?")
        .map(|s| s.into_iter().collect())
        .unwrap_or_default();

    let ordered = !program.order_by.is_empty();
    if ordered {
        let mut specs: Vec<(usize, bool)> = Vec::new();
        for (col, desc) in &program.order_by {
            let idx = headers
                .iter()
                .position(|h| h == col)
                .ok_or_else(|| format!("unknown :order column {col:?}"))?;
            specs.push((idx, *desc));
        }
        rows.sort_by(|a, b| {
            for &(idx, desc) in &specs {
                let ord = a[idx].cmp(&b[idx]);
                if ord != Ordering::Equal {
                    return if desc { ord.reverse() } else { ord };
                }
            }
            a.cmp(b)
        });
        if decode {
            for row in &mut rows {
                for cell in row.iter_mut() {
                    db.decode_dvalue(cell)?;
                }
            }
        }
    } else {
        if decode {
            for row in &mut rows {
                for cell in row.iter_mut() {
                    db.decode_dvalue(cell)?;
                }
            }
        }
        rows.sort_unstable();
    }

    if let Some(off) = program.offset {
        if off >= rows.len() {
            rows.clear();
        } else {
            rows.drain(..off);
        }
    }
    if let Some(lim) = program.limit {
        rows.truncate(lim);
    }

    match program.assertion {
        Some(false) if !rows.is_empty() => {
            return Err(format!(
                "assertion failed: the query is asserted to return no result (:assert none), \
                 but returned {} row(s)",
                rows.len()
            ));
        }
        Some(true) if rows.is_empty() => {
            return Err("assertion failed: the query is asserted to return some results \
                        (:assert some), but returned none"
                .into());
        }
        _ => {}
    }

    Ok(QueryResult {
        headers,
        rows,
    })
}

/// Rules that are evaluated together: one rule, or a set of mutually
/// recursive ones.
struct EvaluationGroup {
    rules: Vec<String>,
    /// Whether a rule of the group depends on a rule of the group.
    recursive: bool,
}

/// The strongly connected components of a graph given as successor lists
/// (Tarjan's algorithm, without recursion: a query can chain any number of
/// rules).  A component comes after every component it can reach.
fn strongly_connected(successors: &[Vec<usize>]) -> Vec<Vec<usize>> {
    const UNSEEN: usize = usize::MAX;
    let count = successors.len();
    let mut index = vec![UNSEEN; count];
    let mut lowest = vec![0usize; count];
    let mut on_stack = vec![false; count];
    let mut stack: Vec<usize> = Vec::new();
    let mut components: Vec<Vec<usize>> = Vec::new();
    let mut next_index = 0usize;

    for root in 0..count {
        if index[root] != UNSEEN {
            continue;
        }
        // (node, position of the next successor to visit)
        let mut work: Vec<(usize, usize)> = vec![(root, 0)];
        while let Some(&(node, position)) = work.last() {
            if position == 0 {
                index[node] = next_index;
                lowest[node] = next_index;
                next_index += 1;
                stack.push(node);
                on_stack[node] = true;
            }
            if let Some(&next) = successors[node].get(position) {
                work.last_mut().expect("frame").1 = position + 1;
                if index[next] == UNSEEN {
                    work.push((next, 0));
                } else if on_stack[next] {
                    lowest[node] = lowest[node].min(index[next]);
                }
                continue;
            }
            work.pop();
            if let Some(&(parent, _)) = work.last() {
                lowest[parent] = lowest[parent].min(lowest[node]);
            }
            if lowest[node] == index[node] {
                let mut component = Vec::new();
                while let Some(member) = stack.pop() {
                    on_stack[member] = false;
                    component.push(member);
                    if member == node {
                        break;
                    }
                }
                components.push(component);
            }
        }
    }
    components
}

/// Order the rules for evaluation and reject a query that is not stratified.
///
/// Rules are grouped into the strongly connected components of their
/// dependency graph, dependencies first.  A rule may not depend on its own
/// group through a negation or an aggregation: the negated or aggregated
/// relation has to be complete before it is read, and inside a recursive
/// group it never is.  Deciding that on the components, not by relaxing
/// stratum numbers a bounded number of times, rejects every such query,
/// in whatever order its rules are written.
fn evaluation_groups(
    pred_names: &[String],
    rules: &[Rule],
) -> Result<Vec<EvaluationGroup>, String> {
    let position: FxHashMap<&str, usize> = pred_names
        .iter()
        .enumerate()
        .map(|(i, name)| (name.as_str(), i))
        .collect();
    // (dependent, dependency, why the dependency must be complete first)
    let mut strict: Vec<(usize, usize, &str)> = Vec::new();
    let mut successors: Vec<Vec<usize>> = vec![Vec::new(); pred_names.len()];
    let mut seen: FxHashSet<(usize, usize)> = FxHashSet::default();
    for rule in rules {
        let head = position[rule.name.as_str()];
        let aggregates = rule.head.iter().any(|c| matches!(c, HeadCol::Agg { .. }));
        for item in &rule.body {
            let BodyItem::Atom { negated, stored: false, name, .. } = item else {
                continue;
            };
            let Some(&dependency) = position.get(name.as_str()) else {
                continue; // an inline relation: a constant
            };
            if seen.insert((head, dependency)) {
                successors[head].push(dependency);
            }
            if *negated {
                strict.push((head, dependency, "negation"));
            } else if aggregates {
                strict.push((head, dependency, "aggregation"));
            }
        }
    }

    let components = strongly_connected(&successors);
    let mut component_of = vec![0usize; pred_names.len()];
    for (number, component) in components.iter().enumerate() {
        for &member in component {
            component_of[member] = number;
        }
    }
    for (head, dependency, why) in strict {
        if component_of[head] == component_of[dependency] {
            let mut members: Vec<&str> = components[component_of[head]]
                .iter()
                .map(|&member| pred_names[member].as_str())
                .collect();
            members.sort_unstable();
            return Err(format!(
                "Query is unstratifiable: rule {} depends on {} through {why}, and both \
                 belong to the recursive group [{}]; recursion through negation or \
                 aggregation is not supported",
                pred_names[head],
                pred_names[dependency],
                members.join(", ")
            ));
        }
    }

    Ok(components
        .into_iter()
        .map(|mut component| {
            component.sort_unstable(); // the order the rules were written in
            let recursive = component.len() > 1
                || component
                    .first()
                    .is_some_and(|&only| successors[only].contains(&only));
            EvaluationGroup {
                rules: component.into_iter().map(|i| pred_names[i].clone()).collect(),
                recursive,
            }
        })
        .collect())
}

fn expr_vars(expr: &Expr, out: &mut FxHashSet<String>) {
    match expr {
        Expr::Var(v) => {
            out.insert(v.clone());
        }
        Expr::List(items) => {
            for e in items {
                expr_vars(e, out);
            }
        }
        Expr::Not(inner) | Expr::Neg(inner) => expr_vars(inner, out),
        Expr::And(items) | Expr::Or(items) => {
            for e in items {
                expr_vars(e, out);
            }
        }
        Expr::Bin { left, right, .. } => {
            expr_vars(left, out);
            expr_vars(right, out);
        }
        Expr::Call { args, .. } => {
            for a in args {
                expr_vars(a, out);
            }
        }
        Expr::Lit(_) | Expr::Param(_) => {}
    }
}

/// The variables that have to be bound before `item` can run: all of a
/// condition's or a unification's inputs, and those variables of a negated
/// atom that the rule binds at all (`bindable`); the rest are existential.
fn item_required_vars(item: &BodyItem, bindable: &FxHashSet<String>) -> FxHashSet<String> {
    let mut vars = FxHashSet::default();
    match item {
        BodyItem::Bind { expr, .. } | BodyItem::Each { expr, .. } => expr_vars(expr, &mut vars),
        BodyItem::Filter(e) => expr_vars(e, &mut vars),
        BodyItem::Atom { negated: true, args, .. } => {
            vars.extend(atom_vars(args).filter(|v| bindable.contains(*v)).cloned());
        }
        BodyItem::Atom { negated: false, .. } => {}
    }
    vars
}

fn eval_rule_body(
    db: &mut FactDbInner,
    body: &[BodyItem],
    relations: &FxHashMap<String, FxHashSet<Vec<DValue>>>,
    ctx: &Context<'_>,
) -> Result<Vec<FxHashMap<String, DValue>>, String> {
    let params = ctx.params;
    // Schedule body items: a positive atom can always run; a condition, a
    // unification, a `var in list` and a negation run once the variables they
    // read are bound.
    let mut remaining: Vec<usize> = (0..body.len()).collect();
    let bindable = bound_variables(body);
    // `x in list` is a membership test, not a generator, when something
    // written before it binds `x`: then it also waits for `x`.  CozoScript
    // evaluates in the written order, and the difference shows in a count.
    let mut written_before: FxHashSet<&str> = FxHashSet::default();
    let required: Vec<FxHashSet<String>> = body
        .iter()
        .map(|item| {
            let mut needs = item_required_vars(item, &bindable);
            match item {
                BodyItem::Atom { negated: false, args, .. } => {
                    written_before.extend(atom_vars(args).map(String::as_str));
                }
                BodyItem::Bind { var, .. } => {
                    if var != "_" && needs.iter().all(|v| written_before.contains(v.as_str())) {
                        written_before.insert(var.as_str());
                    }
                }
                BodyItem::Each { var, .. } => {
                    if var != "_" {
                        if written_before.contains(var.as_str()) {
                            needs.insert(var.clone());
                        } else if needs.iter().all(|v| written_before.contains(v.as_str())) {
                            written_before.insert(var.as_str());
                        }
                    }
                }
                BodyItem::Atom { negated: true, .. } | BodyItem::Filter(_) => {}
            }
            needs
        })
        .collect();
    let mut bound_vars: FxHashSet<String> = FxHashSet::default();
    let mut envs: Vec<FxHashMap<String, DValue>> = vec![FxHashMap::default()];

    while !remaining.is_empty() && !envs.is_empty() {
        // Pick the best ready item:
        // 1. Conditions whose variables are all bound (prune early!)
        // 2. Unifications and generators whose inputs are all bound
        // 3. Negations whose bindable variables are all bound
        // 4. Positive derived/inline atoms (in-memory, fast!)
        // 5. Positive stored atoms with the most bound columns
        let pick_pos = remaining
            .iter()
            .enumerate()
            .filter_map(|(pos, &idx)| {
                let item = &body[idx];
                let ready = required[idx].iter().all(|v| bound_vars.contains(v));
                let prio = match item {
                    BodyItem::Filter(_) => ready.then_some(0usize),
                    BodyItem::Bind { .. } | BodyItem::Each { .. } => ready.then_some(1usize),
                    BodyItem::Atom { negated: true, .. } => ready.then_some(2usize),
                    BodyItem::Atom {
                        negated: false,
                        stored,
                        args,
                        ..
                    } => {
                        let bound_count = count_bound_terms(args, &bound_vars);
                        if !stored {
                            Some(10usize.saturating_sub(bound_count))
                        } else {
                            Some(30usize.saturating_sub(bound_count))
                        }
                    }
                };
                prio.map(|p| (p, pos, idx))
            })
            .min_by_key(|&(p, pos, _)| (p, pos))
            .map(|(_, pos, _)| pos);

        // Nothing is ready only if a variable is never bound, which planning
        // rejects; run the first item so that it reports the variable.
        let pos = pick_pos.unwrap_or(0);
        ctx.check_deadline()?;
        let item_idx = remaining.remove(pos);
        let item = &body[item_idx];

        match item {
            BodyItem::Filter(expr) => {
                let mut next_envs = Vec::new();
                for (i, env) in envs.into_iter().enumerate() {
                    if (i & 1023) == 0 {
                        ctx.check_deadline()?;
                    }
                    match eval_expr(expr, &env, ctx)? {
                        DValue::Bool(true) => next_envs.push(env),
                        DValue::Bool(false) => {}
                        other => {
                            return Err(format!(
                                "Found {} where a boolean value is expected: a condition \
                                 has to be true or false",
                                describe(&other)
                            ));
                        }
                    }
                }
                envs = next_envs;
            }
            BodyItem::Bind { var, expr } => {
                let mut next_envs = Vec::with_capacity(envs.len());
                for (i, mut env) in envs.into_iter().enumerate() {
                    if (i & 1023) == 0 {
                        ctx.check_deadline()?;
                    }
                    let val = eval_expr(expr, &env, ctx)?;
                    if var != "_" {
                        if let Some(existing) = env.get(var) {
                            // A bound variable is compared, as `==` compares.
                            if !values_equal(existing, &val) {
                                continue;
                            }
                        } else {
                            env.insert(var.clone(), val);
                        }
                    }
                    next_envs.push(env);
                }
                if var != "_" {
                    bound_vars.insert(var.clone());
                }
                envs = next_envs;
            }
            BodyItem::Each { var, expr } => {
                let mut next_envs = Vec::with_capacity(envs.len());
                let mut steps = 0usize;
                for env in envs {
                    if (steps & 1023) == 0 {
                        ctx.check_deadline()?;
                    }
                    steps += 1;
                    let DValue::List(items) = eval_expr(expr, &env, ctx)? else {
                        return Err(format!(
                            "Invalid spread unification: the right side of `{var} in ...` \
                             has to be a list"
                        ));
                    };
                    if var == "_" {
                        for _ in items {
                            if (steps & 1023) == 0 {
                                ctx.check_deadline()?;
                            }
                            steps += 1;
                            next_envs.push(env.clone());
                        }
                    } else {
                        match env.get(var) {
                            Some(existing) => {
                                if items.contains(existing) {
                                    next_envs.push(env);
                                }
                            }
                            // One row per element, repeats included: a bag.
                            None => {
                                for item in items {
                                    if (steps & 1023) == 0 {
                                        ctx.check_deadline()?;
                                    }
                                    steps += 1;
                                    let mut bound = env.clone();
                                    bound.insert(var.clone(), item);
                                    next_envs.push(bound);
                                }
                            }
                        }
                    }
                }
                if var != "_" {
                    bound_vars.insert(var.clone());
                }
                envs = next_envs;
            }
            BodyItem::Atom {
                negated: true,
                stored,
                name,
                args,
            } => {
                let mut next_envs = Vec::new();
                for (i, env) in envs.into_iter().enumerate() {
                    if (i & 1023) == 0 {
                        ctx.check_deadline()?;
                    }
                    let matched = atom_matches_any(db, *stored, name, args, &env, relations, params)?;
                    if !matched {
                        next_envs.push(env);
                    }
                }
                envs = next_envs;
            }
            BodyItem::Atom {
                negated: false,
                stored,
                name,
                args,
            } => {
                let mut next_envs = Vec::new();
                if *stored {
                    let col_terms = resolve_stored_terms(db, name, args)?;
                    let mut steps = 0usize;
                    for env in &envs {
                        if (steps & 1023) == 0 {
                            ctx.check_deadline()?;
                        }
                        steps += 1;
                        let mut filters: Vec<(usize, DValue)> = Vec::new();
                        for (col_idx, term) in &col_terms {
                            match term {
                                Term::Lit(v) => filters.push((*col_idx, v.clone())),
                                Term::Param(p) => {
                                    let v = params
                                        .get(p)
                                        .cloned()
                                        .ok_or_else(|| format!("missing parameter ${p}"))?;
                                    filters.push((*col_idx, v));
                                }
                                Term::Var(v) => {
                                    if let Some(val) = env.get(v) {
                                        filters.push((*col_idx, val.clone()));
                                    }
                                }
                                Term::Wildcard => {}
                            }
                        }
                        let rows = db.scan_relation(name, &filters)?;
                        for row in rows {
                            if (steps & 1023) == 0 {
                                ctx.check_deadline()?;
                            }
                            steps += 1;
                            let mut new_env = env.clone();
                            let mut consistent = true;
                            for (col_idx, term) in &col_terms {
                                let cell = &row[*col_idx];
                                match term {
                                    Term::Wildcard => {}
                                    Term::Lit(v) => {
                                        if cell != v {
                                            consistent = false;
                                            break;
                                        }
                                    }
                                    Term::Param(p) => {
                                        if cell != &params[p] {
                                            consistent = false;
                                            break;
                                        }
                                    }
                                    Term::Var(v) => {
                                        if let Some(existing) = new_env.get(v) {
                                            if existing != cell {
                                                consistent = false;
                                                break;
                                            }
                                        } else {
                                            new_env.insert(v.clone(), cell.clone());
                                        }
                                    }
                                }
                            }
                            if consistent {
                                next_envs.push(new_env);
                            }
                        }
                    }
                    for (_, term) in col_terms {
                        if let Term::Var(v) = term {
                            bound_vars.insert(v);
                        }
                    }
                } else {
                    let AtomArgs::Positional(terms) = args else {
                        return Err(format!("derived relation {name} does not support named args"));
                    };
                    let Some(rows) = relations.get(name) else {
                        return Ok(Vec::new());
                    };
                    // Build hash index on shared bound variables for fast join
                    let join_cols: Vec<(usize, String)> = terms
                        .iter()
                        .enumerate()
                        .filter_map(|(i, t)| match t {
                            Term::Var(v) if bound_vars.contains(v) => Some((i, v.clone())),
                            _ => None,
                        })
                        .collect();

                    let mut steps = 0usize;
                    if !join_cols.is_empty() && rows.len() > 16 {
                        let mut index: FxHashMap<Vec<DValue>, Vec<&Vec<DValue>>> = FxHashMap::default();
                        for row in rows {
                            if row.len() != terms.len() {
                                continue;
                            }
                            let key: Vec<DValue> =
                                join_cols.iter().map(|(ci, _)| row[*ci].clone()).collect();
                            index.entry(key).or_default().push(row);
                        }
                        for env in &envs {
                            let key: Vec<DValue> =
                                join_cols.iter().map(|(_, v)| env[v].clone()).collect();
                            let Some(cands) = index.get(&key) else {
                                continue;
                            };
                            for row in cands {
                                if (steps & 1023) == 0 {
                                    ctx.check_deadline()?;
                                }
                                steps += 1;
                                if let Some(ne) = unify_positional(env, terms, row, params)? {
                                    next_envs.push(ne);
                                }
                            }
                        }
                    } else {
                        for env in &envs {
                            for row in rows {
                                if (steps & 1023) == 0 {
                                    ctx.check_deadline()?;
                                }
                                steps += 1;
                                if row.len() != terms.len() {
                                    continue;
                                }
                                if let Some(ne) = unify_positional(env, terms, row, params)? {
                                    next_envs.push(ne);
                                }
                            }
                        }
                    }
                    for term in terms {
                        if let Term::Var(v) = term {
                            bound_vars.insert(v.clone());
                        }
                    }
                }
                envs = next_envs;
            }
        }
    }

    Ok(envs)
}

fn count_bound_terms(args: &AtomArgs, bound: &FxHashSet<String>) -> usize {
    let check = |t: &Term| match t {
        Term::Lit(_) | Term::Param(_) => true,
        Term::Var(v) => bound.contains(v),
        Term::Wildcard => false,
    };
    match args {
        AtomArgs::Positional(ts) => ts.iter().filter(|t| check(t)).count(),
        AtomArgs::Named(ps) => ps.iter().filter(|(_, t)| check(t)).count(),
    }
}

fn resolve_stored_terms(
    db: &FactDbInner,
    name: &str,
    args: &AtomArgs,
) -> Result<Vec<(usize, Term)>, String> {
    let cols = db
        .relation_columns(name)
        .ok_or_else(|| format!("unknown stored relation *{name}"))?;
    match args {
        AtomArgs::Positional(terms) => {
            if terms.len() != cols.len() {
                return Err(format!(
                    "relation *{name} has {} columns, got {}",
                    cols.len(),
                    terms.len()
                ));
            }
            Ok(terms.iter().cloned().enumerate().collect())
        }
        AtomArgs::Named(pairs) => {
            let mut out = Vec::with_capacity(pairs.len());
            for (cname, term) in pairs {
                let idx = cols
                    .iter()
                    .position(|c| c == cname)
                    .ok_or_else(|| format!("relation *{name} has no column {cname:?}"))?;
                out.push((idx, term.clone()));
            }
            Ok(out)
        }
    }
}

fn unify_positional(
    env: &FxHashMap<String, DValue>,
    terms: &[Term],
    row: &[DValue],
    params: &FxHashMap<String, DValue>,
) -> Result<Option<FxHashMap<String, DValue>>, String> {
    let mut new_env = env.clone();
    for (term, cell) in terms.iter().zip(row) {
        match term {
            Term::Wildcard => {}
            Term::Lit(v) => {
                if cell != v {
                    return Ok(None);
                }
            }
            Term::Param(p) => {
                let pv = params
                    .get(p)
                    .ok_or_else(|| format!("missing parameter ${p}"))?;
                if cell != pv {
                    return Ok(None);
                }
            }
            Term::Var(v) => {
                if let Some(existing) = new_env.get(v) {
                    if existing != cell {
                        return Ok(None);
                    }
                } else {
                    new_env.insert(v.clone(), cell.clone());
                }
            }
        }
    }
    Ok(Some(new_env))
}

fn atom_matches_any(
    db: &mut FactDbInner,
    stored: bool,
    name: &str,
    args: &AtomArgs,
    env: &FxHashMap<String, DValue>,
    relations: &FxHashMap<String, FxHashSet<Vec<DValue>>>,
    params: &FxHashMap<String, DValue>,
) -> Result<bool, String> {
    if stored {
        let col_terms = resolve_stored_terms(db, name, args)?;
        let mut filters = Vec::new();
        for (ci, term) in &col_terms {
            match term {
                Term::Lit(v) => filters.push((*ci, v.clone())),
                Term::Param(p) => {
                    let v = params
                        .get(p)
                        .cloned()
                        .ok_or_else(|| format!("missing parameter ${p}"))?;
                    filters.push((*ci, v));
                }
                Term::Var(v) => {
                    if let Some(val) = env.get(v) {
                        filters.push((*ci, val.clone()));
                    }
                }
                Term::Wildcard => {}
            }
        }
        let rows = db.scan_relation(name, &filters)?;
        for row in rows {
            let mut local = env.clone();
            let mut ok = true;
            for (ci, term) in &col_terms {
                let cell = &row[*ci];
                match term {
                    Term::Wildcard => {}
                    Term::Lit(v) => {
                        if cell != v {
                            ok = false;
                            break;
                        }
                    }
                    Term::Param(p) => {
                        if cell != &params[p] {
                            ok = false;
                            break;
                        }
                    }
                    Term::Var(v) => {
                        if let Some(existing) = local.get(v) {
                            if existing != cell {
                                ok = false;
                                break;
                            }
                        } else {
                            local.insert(v.clone(), cell.clone());
                        }
                    }
                }
            }
            if ok {
                return Ok(true);
            }
        }
        Ok(false)
    } else {
        let AtomArgs::Positional(terms) = args else {
            return Err(format!("derived relation {name} does not support named args"));
        };
        let Some(rows) = relations.get(name) else {
            return Ok(false);
        };
        for row in rows {
            if row.len() == terms.len() && unify_positional(env, terms, row, params)?.is_some() {
                return Ok(true);
            }
        }
        Ok(false)
    }
}

fn aggregate_rows(
    template: &Rule,
    envs: &[(&Rule, FxHashMap<String, DValue>)],
    ctx: &Context<'_>,
) -> Result<Vec<Vec<DValue>>, String> {
    let key_indices: Vec<usize> = template
        .head
        .iter()
        .enumerate()
        .filter_map(|(i, c)| matches!(c, HeadCol::Var(_)).then_some(i))
        .collect();
    let agg_indices: Vec<(usize, String)> = template
        .head
        .iter()
        .enumerate()
        .filter_map(|(i, c)| match c {
            HeadCol::Agg { func, .. } => Some((i, func.clone())),
            _ => None,
        })
        .collect();

    let mut groups: BTreeMap<Vec<DValue>, Vec<Vec<DValue>>> = BTreeMap::new();
    for (i, (rule, env)) in envs.iter().enumerate() {
        if (i & 1023) == 0 {
            ctx.check_deadline()?;
        }
        let mut key = Vec::with_capacity(key_indices.len());
        for &ki in &key_indices {
            if let HeadCol::Var(ref v) = rule.head[ki] {
                key.push(
                    env.get(v)
                        .cloned()
                        .ok_or_else(|| format!("unbound group key {v:?}"))?,
                );
            }
        }
        let mut agg_vals = Vec::with_capacity(agg_indices.len());
        for &(ai, _) in &agg_indices {
            if let HeadCol::Agg { ref var, .. } = rule.head[ai] {
                agg_vals.push(
                    env.get(var)
                        .cloned()
                        .ok_or_else(|| format!("unbound aggregate var {var:?}"))?,
                );
            }
        }
        groups.entry(key).or_default().push(agg_vals);
    }

    // Without grouping keys an aggregation over nothing is still one row:
    // a count of 0, an empty list, no minimum.  With keys there is no group.
    if key_indices.is_empty() && groups.is_empty() {
        groups.insert(Vec::new(), Vec::new());
    }

    let mut out = Vec::with_capacity(groups.len());
    for (key, vals_list) in groups {
        let mut row = vec![DValue::Null; template.head.len()];
        for (&ki, kval) in key_indices.iter().zip(key) {
            row[ki] = kval;
        }
        for (pos, (ai, func)) in agg_indices.iter().enumerate() {
            let col_vals: Vec<DValue> = vals_list.iter().map(|v| v[pos].clone()).collect();
            row[*ai] = aggregate(func, col_vals)?;
        }
        out.push(row);
    }
    Ok(out)
}

/// One aggregation over the values a group produced.  The values are a bag:
/// a value bound by two rows counts twice, as in CozoDB.
fn aggregate(func: &str, mut values: Vec<DValue>) -> Result<DValue, String> {
    let numbers = |values: &[DValue]| -> Result<Vec<f64>, String> {
        values
            .iter()
            .map(|value| {
                as_number(value).ok_or_else(|| {
                    format!("cannot compute '{func}': encountered {}", describe(value))
                })
            })
            .collect()
    };
    Ok(match func {
        "count" => DValue::Int(values.len() as i64),
        "count_unique" => {
            let unique: BTreeSet<DValue> = values.into_iter().collect();
            DValue::Int(unique.len() as i64)
        }
        "sum" => DValue::Float(numbers(&values)?.into_iter().sum()),
        "mean" => {
            let numbers = numbers(&values)?;
            DValue::Float(numbers.iter().sum::<f64>() / numbers.len() as f64)
        }
        "min" | "max" => {
            if values.iter().any(|value| as_number(value).is_none()) {
                return Err(format!("'{func}' applied to non-numerical values"));
            }
            let picked = if func == "min" {
                values.into_iter().min()
            } else {
                values.into_iter().max()
            };
            picked.unwrap_or(DValue::Null)
        }
        // Every value, repeats included.  CozoDB lists them in the order its
        // plan produced them; here they are sorted, so the result is stable.
        "collect" => {
            values.sort();
            checked_list(values)?
        }
        "unique" => {
            let unique: BTreeSet<DValue> = values.into_iter().collect();
            checked_list(unique.into_iter().collect())?
        }
        other => return Err(format!("Aggregation '{other}' not found")),
    })
}

/// Helper used by `FactDbInner` to know whether an integer represents an interned ID.
#[inline]
pub(crate) fn is_interned_id(v: i64) -> bool {
    v >= ID_BASE
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fact_db::NativeFactDb;

    fn run(query: &str) -> Result<Vec<Vec<DValue>>, String> {
        let mut db = NativeFactDb::open(None, false).expect("in-memory database");
        db.run_datalog(query, &FxHashMap::default())
            .map(|result| result.rows)
    }

    fn int_rows(values: &[i64]) -> Vec<Vec<DValue>> {
        values.iter().map(|v| vec![DValue::Int(*v)]).collect()
    }

    #[test]
    fn deep_nesting_is_an_error_not_a_stack_overflow() {
        for (open, close) in [("(", ")"), ("[", "]"), ("!", ""), ("-", ""), ("length(", ")")] {
            let query = format!("?[a] := a = {}1{}", open.repeat(100_000), close.repeat(100_000));
            let error = run(&query).expect_err("deep nesting");
            assert!(error.contains("nests more than"), "{open}: {error}");
        }
        let groups = format!(
            "a[x] <- [[1]]\n?[x] := {}a[x]{}",
            "not (".repeat(100_000),
            ")".repeat(100_000)
        );
        assert!(run(&groups).expect_err("deep groups").contains("nests more than"));
        let rows = format!("?[a] <- [[{}{}]]", "[".repeat(100_000), "]".repeat(100_000));
        assert!(run(&rows).expect_err("deep rows").contains("nests more than"));
    }

    #[test]
    fn a_long_chain_of_one_operator_is_bounded_by_depth() {
        let error = run(&format!("?[a] := a = 1{}", " + 1".repeat(100_000))).expect_err("chain");
        assert!(error.contains("nested operations"), "{error}");
        let flat = (0..20_000).map(|i| format!("x == {i}")).collect::<Vec<_>>().join(" || ");
        let query = format!("a[x] <- [[1], [2]]\n?[x] := a[x], {flat}");
        assert_eq!(run(&query).expect("flat condition"), int_rows(&[1, 2]));
    }

    #[test]
    fn integer_arithmetic_wraps() {
        let max = i64::MAX;
        let query = format!("?[a] := a = {max} + 1\n?[a] := a = {max} * 2\n?[a] := a = -{max} - 2");
        assert_eq!(run(&query).expect("wraps"), int_rows(&[i64::MIN, -2, max]));
        let negated = format!("?[a] := a = -(0 - {max} - 1)");
        assert_eq!(run(&negated).expect("wrapping negation"), int_rows(&[i64::MIN]));
        let divided = format!("?[a] := a = (0 - {max} - 1) / (0 - 1)");
        assert_eq!(run(&divided).expect("no division overflow").len(), 1);
    }

    #[test]
    fn definitions_of_one_relation_agree() {
        for query in [
            "v[a] <- [[1]]\n?[a, b] := v[a], b = 1\n?[a] := v[a]\n:order b",
            "v[a] <- [[1]]\np[a, count(b)] := v[a], b = 1\np[a] := v[a]\n?[a] := p[a]",
        ] {
            let error = run(query).expect_err("conflicting heads");
            assert!(error.contains("conflicting heads"), "{error}");
        }
        assert!(run("v[a] <- [[1]]\nw[a] := v[a]").expect_err("no entry").contains("entry rule"));
    }

    #[test]
    fn negative_cycle_is_rejected_in_every_rule_order() {
        let rules = ["p1[x] := p2[x]", "p2[x] := p3[x]", "p3[x] := n[x], not p1[x]"];
        for order in [[0, 1, 2], [0, 2, 1], [1, 0, 2], [1, 2, 0], [2, 0, 1], [2, 1, 0]] {
            let body: Vec<&str> = order.iter().map(|&i| rules[i]).collect();
            let query = format!("n[x] <- [[1], [2]]\n{}\n?[x] := p3[x]", body.join("\n"));
            let error = run(&query).expect_err("unstratifiable");
            assert!(error.contains("unstratifiable"), "{order:?}: {error}");
        }
    }

    #[test]
    fn stratified_negation_and_recursion_are_evaluated() {
        let query = "e[a, b] <- [[1, 2], [2, 3], [3, 4], [5, 6]]\nblocked[a] <- [[3]]\n\
                     open[a, b] := e[a, b], not blocked[a]\n\
                     r[a, b] := open[a, b]\nr[a, c] := r[a, b], open[b, c]\n\
                     ?[b] := r[1, b]";
        assert_eq!(run(query).expect("stratified"), int_rows(&[2, 3]));
    }

    #[test]
    fn id_columns_are_columns_of_their_relations() {
        let relations = run("::relations").expect("relations");
        let mut checked = 0;
        for row in relations {
            let DValue::Str(relation) = &row[0] else { panic!("relation name") };
            for column in id_columns(relation) {
                let query = format!("?[x] := *{relation}{{{column}: x}}");
                run(&query).unwrap_or_else(|error| panic!("{query}: {error}"));
                // A literal there is converted, so an unknown text is no error.
                let literal = format!("?[x] := *{relation}{{{column}: 'no.such.text'}}, x = 1");
                assert_eq!(run(&literal).unwrap_or_else(|e| panic!("{literal}: {e}")), Vec::<Vec<DValue>>::new());
                checked += 1;
            }
        }
        assert!(checked >= 30, "{checked}");
        for hidden in ["ref_by_block", "module_level_ref", "call_by_callee", "call_by_file"] {
            assert!(!id_columns(hidden).is_empty());
            for column in id_columns(hidden) {
                run(&format!("?[x] := *{hidden}{{{column}: x}}")).expect("virtual relation");
            }
        }
    }

    #[test]
    fn components_of_a_long_chain_need_no_recursion() {
        let count = 200_000;
        let mut successors: Vec<Vec<usize>> = (0..count).map(|i| vec![(i + 1) % count]).collect();
        assert_eq!(strongly_connected(&successors).len(), 1);
        successors[count - 1].clear();
        let components = strongly_connected(&successors);
        assert_eq!(components.len(), count);
        // Dependencies first: the end of the chain is emitted before its start.
        assert_eq!(components[0], vec![count - 1]);
        assert_eq!(components[count - 1], vec![0]);
    }
}
