//! Scope resolver: builds scope trees from tree-sitter and resolves
//! qualified names.
//!
//! Provides a persistent, incremental scope index built on tree-sitter.
//! The scoping rules are driven by a language config file (TOML), making
//! the resolver language-agnostic in principle.
//!
//! # Architecture
//!
//! 1. **Scope tree**: Each function/class/comprehension/module creates a
//!    [`Scope`] node with a parent pointer.
//! 2. **Binding table**: Maps `(scope_id, name)` → definition site.
//! 3. **Import table**: Maps import statements to resolved module paths.
//! 4. **QN index**: Maps qualified name → list of definition/reference sites.
//!
//! The resolver is incremental: re-indexing a file only updates that file's
//! scope tree and binding table, then patches the QN index.

use serde::{Deserialize, Serialize};
use std::cmp::Reverse;
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

type MethodTargets = HashMap<(String, String), Option<String>>;

const PYTHON_CONFIG_TOML: &str = include_str!("../../src/emend/languages/python/config.toml");
const TS_CONFIG_TOML: &str = include_str!("../../src/emend/languages/typescript/config.toml");
const RUST_CONFIG_TOML: &str = include_str!("../../src/emend/languages/rust/config.toml");
const HTML_CONFIG_TOML: &str = include_str!("../../src/emend/languages/html/config.toml");
const CSS_CONFIG_TOML: &str = include_str!("../../src/emend/languages/css/config.toml");
const SQL_CONFIG_TOML: &str = include_str!("../../src/emend/languages/sql/config.toml");
const JINJA2_CONFIG_TOML: &str = include_str!("../../src/emend/languages/jinja2/config.toml");
const LEAN_CONFIG_TOML: &str = include_str!("../../src/emend/languages/lean/config.toml");
const DATALOG_CONFIG_TOML: &str = include_str!("../../src/emend/languages/datalog/config.toml");

/// Keep raw TOML and its lazily parsed config on the same extension map.
/// The common lowercase path needs no allocation.
fn builtin_config(ext: &str) -> (&'static str, &'static OnceLock<LanguageConfig>) {
    static PY_CONFIG: OnceLock<LanguageConfig> = OnceLock::new();
    static TS_CONFIG: OnceLock<LanguageConfig> = OnceLock::new();
    static RUST_CONFIG: OnceLock<LanguageConfig> = OnceLock::new();
    static HTML_CONFIG: OnceLock<LanguageConfig> = OnceLock::new();
    static CSS_CONFIG: OnceLock<LanguageConfig> = OnceLock::new();
    static SQL_CONFIG: OnceLock<LanguageConfig> = OnceLock::new();
    static JINJA2_CONFIG: OnceLock<LanguageConfig> = OnceLock::new();
    static LEAN_CONFIG: OnceLock<LanguageConfig> = OnceLock::new();
    static DATALOG_CONFIG: OnceLock<LanguageConfig> = OnceLock::new();
    match ext {
        "py" | "pyi" => (PYTHON_CONFIG_TOML, &PY_CONFIG),
        "ts" | "tsx" | "js" | "jsx" | "mjs" | "cjs" => (TS_CONFIG_TOML, &TS_CONFIG),
        "rs" => (RUST_CONFIG_TOML, &RUST_CONFIG),
        "html" | "htm" => (HTML_CONFIG_TOML, &HTML_CONFIG),
        "css" => (CSS_CONFIG_TOML, &CSS_CONFIG),
        "sql" => (SQL_CONFIG_TOML, &SQL_CONFIG),
        "jinja" | "jinja2" | "j2" => (JINJA2_CONFIG_TOML, &JINJA2_CONFIG),
        "lean" => (LEAN_CONFIG_TOML, &LEAN_CONFIG),
        "dl" | "datalog" => (DATALOG_CONFIG_TOML, &DATALOG_CONFIG),
        _ if ext.bytes().any(|b| b.is_ascii_uppercase()) => builtin_config(&ext.to_ascii_lowercase()),
        _ => (PYTHON_CONFIG_TOML, &PY_CONFIG),
    }
}

pub fn config_toml_for_ext(ext: &str) -> &'static str {
    builtin_config(ext).0
}

pub fn config_for_ext(ext: &str) -> &'static LanguageConfig {
    let (toml, cache) = builtin_config(ext);
    cache.get_or_init(|| match LanguageConfig::from_toml(toml) {
        Ok(config) => config,
        Err(_) if toml == PYTHON_CONFIG_TOML => LanguageConfig::python_default(),
        Err(error) => panic!("Invalid bundled config for .{ext}: {error}"),
    })
}

/// Unlike parser fallback, an explicit selector or project lookup needs
/// an extension the chosen language actually declares.
pub fn known_config_for_ext(ext: &str) -> Option<&'static LanguageConfig> {
    let config = config_for_ext(ext);
    config.language.file_extensions.iter()
        .any(|suffix| suffix.eq_ignore_ascii_case(ext))
        .then_some(config)
}

use crate::symbols::node_text;

// ---------------------------------------------------------------------------
// Scope kinds (language-agnostic)
// ---------------------------------------------------------------------------

/// The kind of scope a tree-sitter node creates.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ScopeKind {
    Module,
    Function,
    Class,
    Comprehension,
    Block,
}

impl ScopeKind {
    pub fn as_str(self) -> &'static str {
        match self {
            ScopeKind::Module => "Module",
            ScopeKind::Function => "Function",
            ScopeKind::Class => "Class",
            ScopeKind::Comprehension => "Comprehension",
            ScopeKind::Block => "Block",
        }
    }
}

// ---------------------------------------------------------------------------
// Core data structures
// ---------------------------------------------------------------------------

/// Unique identifier for a scope within a file.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct ScopeId(pub u32);

/// A scope in the scope tree.
#[derive(Debug, Clone)]
pub struct Scope {
    pub id: ScopeId,
    pub kind: ScopeKind,
    pub parent: Option<ScopeId>,
    pub start_byte: usize,
    pub end_byte: usize,
    pub start_line: usize,
    pub end_line: usize,
    pub bindings: HashMap<String, Binding>,
    /// Existing type owning this transparent member scope, if unambiguous.
    pub owner_name: Option<String>,
    pub is_member_container: bool,
    pub opaque_types: std::collections::HashSet<String>,
}

/// A name binding in a specific scope.
#[derive(Debug, Clone)]
pub struct Binding {
    pub name: String,
    pub kind: BindingKind,
    pub line: usize,
    pub column: usize,
    pub byte_offset: usize,
    pub signature: Option<String>,
    pub type_annotation: Option<String>,
    /// Nominal receiver type known directly from source syntax.
    pub receiver_type: Option<String>,
    pub receiver_type_rebindings: Vec<(usize, Option<String>)>,
    pub returns: Option<String>,
    pub is_async: bool,
    pub created_scope: Option<ScopeId>,
}


/// How a name was introduced.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BindingKind {
    Assignment,
    FunctionDef,
    ClassDef,
    Parameter,
    #[allow(dead_code)]
    Import,
    LoopVariable,
    ContextManager,
    ExceptionHandler,
    Walrus,
    Global,
    Nonlocal,
}

impl BindingKind {
    pub fn as_str(self) -> &'static str {
        match self {
            BindingKind::Assignment => "Assignment",
            BindingKind::FunctionDef => "FunctionDef",
            BindingKind::ClassDef => "ClassDef",
            BindingKind::Parameter => "Parameter",
            BindingKind::Import => "Import",
            BindingKind::LoopVariable => "LoopVariable",
            BindingKind::ContextManager => "ContextManager",
            BindingKind::ExceptionHandler => "ExceptionHandler",
            BindingKind::Walrus => "Walrus",
            BindingKind::Global => "Global",
            BindingKind::Nonlocal => "Nonlocal",
        }
    }
}

/// A resolved qualified name.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct QualifiedName {
    pub name: String,
}

/// A reference to a name at a specific location.
#[derive(Debug, Clone)]
pub struct Reference {
    #[allow(dead_code)]
    pub file: PathBuf,
    pub line: usize,
    pub column: usize,
    pub byte_offset: usize,
    pub end_byte: usize,
    pub qn: QualifiedName,
    /// Whether scope analysis found a local, import, or builtin target.
    pub resolved: bool,
    /// Stable identity of the exact lexical import binding, when applicable.
    pub import_binding_id: Option<String>,
    /// Lexical spelling at the reference site, before semantic resolution.
    pub lexical_qn: String,
    pub kind: ReferenceKind,
    /// True when this reference appears in a type-annotation context
    /// (e.g. parameter type, return type, variable annotation).
    pub in_annotation: bool,
}

/// Whether a reference is a read, write, or call.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ReferenceKind {
    Read,
    Write,
    Call,
    Import,
    Reexport,
    WildcardReexport,
    Definition,
}

impl ReferenceKind {
    pub fn as_str(self) -> &'static str {
        match self {
            ReferenceKind::Read => "read",
            ReferenceKind::Write => "write",
            ReferenceKind::Call => "call",
            ReferenceKind::Import => "import",
            ReferenceKind::Reexport => "reexport",
            ReferenceKind::WildcardReexport => "wildcard_reexport",
            ReferenceKind::Definition => "definition",
        }
    }
}

/// A location in the codebase.
#[derive(Debug, Clone)]
pub struct Location {
    pub file: PathBuf,
    pub line: usize,
    pub column: usize,
    pub byte_offset: usize,
}

/// Per-file scope data.
#[derive(Debug, Clone)]
pub struct FileScope {
    pub content_hash: [u8; 16],
    pub module_path: String,
    pub scopes: Vec<Scope>,
    pub imports: HashMap<String, ImportBinding>,
    /// All import bindings with lexical provenance; unlike `imports`, this
    /// retains shadowed bindings in nested scopes.
    pub scoped_imports: Vec<ScopedImportBinding>,
    pub definitions: Vec<(QualifiedName, Location)>,
    /// All references (identifiers/attributes) resolved to QNs.
    pub references: Vec<Reference>,
    /// All QN strings mentioned in this file (for pre-filter index).
    pub all_qnames: Vec<String>,
}

/// An import binding.
#[derive(Debug, Clone)]
pub struct ImportBinding {
    pub local_name: String,
    pub module_path: String,
    pub imported_name: Option<String>,
    pub is_star: bool,
}

/// One import binding at an exact source/scope location.
#[derive(Debug, Clone)]
pub struct ScopedImportBinding {
    pub binding_id: String,
    pub scope_id: ScopeId,
    pub byte_offset: usize,
    pub line: usize,
    pub binding: ImportBinding,
    pub raw_module_path: String,
}

/// A name imported within a single import statement.
#[derive(Debug, Clone)]
pub struct ImportedName {
    pub name: String,
    pub alias: Option<String>,
    pub name_start_byte: usize,
    pub name_end_byte: usize,
    pub alias_range: Option<(usize, usize)>,
}

/// A structured import statement with byte-range information.
///
/// Captures the full statement structure so Python code does not need
/// to re-parse with `ast.parse()` to split or retarget imports.
#[derive(Debug, Clone)]
pub struct StructuredImport {
    /// Module path (e.g. "source_mod" or "pkg.helpers").
    /// Empty for plain `import X` statements.
    pub module: String,
    /// Number of leading dots for relative imports (0 = absolute).
    pub level: usize,
    /// Imported names with optional aliases.
    /// For `from X import a, b`: [("a", None), ("b", None)].
    /// For `import X, Y as Z`: [("X", None), ("Y", Some("Z"))].
    pub names: Vec<ImportedName>,
    /// Byte offset of the start of the import statement node.
    pub start_byte: usize,
    /// Byte offset of the end of the import statement node.
    pub end_byte: usize,
    /// 0-based start line.
    pub start_line: usize,
    /// 0-based end line.
    pub end_line: usize,
    /// True for plain `import X` statements, false for `from X import Y`.
    pub is_plain: bool,
}

// ---------------------------------------------------------------------------
// Language config (loaded from TOML)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LanguageConfig {
    pub language: LanguageSection,
    pub scoping: ScopingSection,
    pub bindings: BindingsSection,
    pub imports: ImportsSection,
    pub qualified_names: QualifiedNamesSection,
    pub exports: ExportsSection,
    #[serde(default)]
    pub builtins: BuiltinsSection,
    #[serde(default)]
    pub symbols: SymbolsSection,
    #[serde(default)]
    pub pattern_matching: PatternMatchingSection,
    #[serde(default)]
    pub cfg: CfgSection,
    #[serde(default)]
    pub duplicates: DuplicatesSection,
    #[serde(default)]
    pub trace: TraceConfigSection,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct DuplicatesSection {
    #[serde(default)]
    pub extra_keywords: Vec<String>,
    #[serde(default)]
    pub extra_candidate_nodes: Vec<String>,
    #[serde(default)]
    pub comment_nodes: Vec<String>,
    #[serde(default)]
    pub ignore_docstrings: bool,
    #[serde(default)]
    pub argument_nodes: Vec<String>,
    #[serde(default)]
    pub extra_label_fields: HashMap<String, String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct TraceConfigSection {
    #[serde(default)]
    pub keywords: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct PatternMatchingSection {
    /// Compare Python literal tokens by value, including adjacent strings.
    #[serde(default)]
    pub python_literals: bool,
    /// Match the concrete tree, including punctuation, in grammars whose
    /// declarations and expressions do not use the shared code IR fields.
    #[serde(default)]
    pub concrete_syntax: bool,
    /// Prefix/suffix pairs for a single named fragment that is not a complete file.
    #[serde(default)]
    pub fragment_contexts: Vec<(String, String)>,
    /// Compare all text when the grammar omits content between children.
    #[serde(default)]
    pub atomic_nodes: Vec<String>,
    /// Statement delimiter parsed as a sibling of the statement.
    #[serde(default)]
    pub external_terminator: String,
    /// Optional command context for grammars that reject bare expressions.
    #[serde(default)]
    pub expression_prefix: String,
    #[serde(default)]
    pub expression_field: String,
    #[serde(default)]
    pub literal_patterns: Vec<String>,
    #[serde(default)]
    pub context_nodes: Vec<String>,
    #[serde(default)]
    pub function_def: String,
    #[serde(default)]
    pub class_def: String,
    #[serde(default)]
    pub decorated_def: String,
    #[serde(default)]
    pub call: String,
    #[serde(default)]
    pub attribute: String,
    /// Path-expression node assembled from `path` and `name` fields.
    #[serde(default)]
    pub scoped_identifier: String,
    #[serde(default)]
    pub path_field: String,
    #[serde(default)]
    pub name_field: String,
    #[serde(default)]
    pub separator: String,
    /// Receiver token accepted as the root of an attribute expression.
    #[serde(default)]
    pub self_receiver_node: String,
    /// Other token node kinds accepted as roots of qualified paths.
    #[serde(default)]
    pub qualified_root_nodes: Vec<String>,
    #[serde(default)]
    pub identifier: String,
    /// Additional node types that should be treated as identifiers for
    /// reference collection (e.g. `type_identifier` in TypeScript).
    #[serde(default)]
    pub extra_identifiers: Vec<String>,
    #[serde(default)]
    pub assignment: String,
    #[serde(default)]
    pub augmented_assignment: String,
    #[serde(default)]
    pub annotated_assignment: String,
    #[serde(default)]
    pub return_stmt: String,
    #[serde(default)]
    pub if_stmt: String,
    #[serde(default)]
    pub while_stmt: String,
    #[serde(default)]
    pub for_stmt: String,
    #[serde(default)]
    pub with_stmt: String,
    #[serde(default)]
    pub try_stmt: String,
    #[serde(default)]
    pub except_handler: String,
    #[serde(default)]
    pub for_in_clause: String,
    #[serde(default)]
    pub if_clause: String,
    #[serde(default)]
    pub pair: String,
    #[serde(default)]
    pub parenthesized_expression: String,
    #[serde(default)]
    pub not_operator: String,
    #[serde(default)]
    pub conditional_expression: String,
    #[serde(default)]
    pub true_literal: String,
    #[serde(default)]
    pub false_literal: String,
    #[serde(default)]
    pub none_literal: String,
    #[serde(default)]
    pub as_pattern: String,
    #[serde(default)]
    pub import_stmt: String,
    #[serde(default)]
    pub import_from_stmt: String,
    #[serde(default)]
    pub assert_stmt: String,
    #[serde(default)]
    pub raise_stmt: String,
    #[serde(default)]
    pub delete_stmt: String,
    #[serde(default)]
    pub global_stmt: String,
    #[serde(default)]
    pub nonlocal_stmt: String,
    #[serde(default)]
    pub await_expr: String,
    #[serde(default)]
    pub yield_expr: String,
    #[serde(default)]
    pub lambda: String,
    #[serde(default)]
    pub named_expr: String,
    #[serde(default)]
    pub dict_comprehension: String,
    #[serde(default)]
    pub integer: String,
    #[serde(default)]
    pub float: String,
    #[serde(default)]
    pub string: String,
    #[serde(default)]
    pub list: String,
    #[serde(default)]
    pub tuple: String,
    #[serde(default)]
    pub set: String,
    #[serde(default)]
    pub dict: String,
    #[serde(default)]
    pub binary_operator: String,
    #[serde(default)]
    pub boolean_operator: String,
    #[serde(default)]
    pub unary_operator: String,
    #[serde(default)]
    pub comparison_operator: String,
    #[serde(default)]
    pub subscript: String,
    #[serde(default)]
    pub keyword_argument: String,
    #[serde(default)]
    pub list_splat: String,
    #[serde(default)]
    pub dictionary_splat: String,
    #[serde(default)]
    pub statement_nodes: Vec<String>,
    // Field names
    #[serde(default)]
    pub func_field: String,
    #[serde(default)]
    pub args_field: String,
    #[serde(default)]
    pub object_field: String,
    #[serde(default)]
    pub attr_field: String,
    #[serde(default)]
    pub left_field: String,
    #[serde(default)]
    pub right_field: String,
    #[serde(default)]
    pub operator_field: String,
    #[serde(default)]
    pub annotation_field: String,
    /// Field names whose subtrees are type-annotation context (e.g.
    /// ``["type", "return_type"]`` for Python's parameter types and
    /// return types).  References within these fields get
    /// ``in_annotation = true``.
    #[serde(default)]
    pub annotation_fields: Vec<String>,
    #[serde(default)]
    pub value_field: String,
    #[serde(default)]
    pub condition_field: String,
    #[serde(default)]
    pub target_field: String,
    #[serde(default)]
    pub iter_field: String,
    #[serde(default)]
    pub elt_field: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct BuiltinsSection {
    #[serde(default)]
    pub names: Vec<String>,
}

/// How to extract a single parameter's name from its tree-sitter node.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ParamTypeConfig {
    pub node: String,
    /// "self" = the node's own text; "field:<name>" = child by field; "child:<idx>" = nth named child
    pub name_source: String,
    #[serde(default)]
    pub prefix: Option<String>,
}

/// A punctuation-only separator node (e.g. positional-only `/` or keyword-only `*`).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ParamSeparatorConfig {
    pub node: String,
    pub display: String,
}

/// Statement node type lists used by `get_statement_ranges`.
#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct StatementsConfig {
    #[serde(default)]
    pub simple: Vec<String>,
    #[serde(default)]
    pub compound: Vec<String>,
    #[serde(default)]
    pub recurse_into: Vec<String>,
}

impl StatementsConfig {
    pub fn effective_simple(&self) -> std::borrow::Cow<'_, [String]> {
        if self.simple.is_empty() {
            std::borrow::Cow::Owned(Self::python_simple_default())
        } else {
            std::borrow::Cow::Borrowed(&self.simple)
        }
    }

    pub fn effective_recurse_into(&self) -> std::borrow::Cow<'_, [String]> {
        if self.recurse_into.is_empty() {
            std::borrow::Cow::Owned(Self::python_recurse_into_default())
        } else {
            std::borrow::Cow::Borrowed(&self.recurse_into)
        }
    }

    fn python_simple_default() -> Vec<String> {
        vec![
            "expression_statement", "return_statement", "delete_statement",
            "raise_statement", "pass_statement", "break_statement",
            "continue_statement", "import_statement", "import_from_statement",
            "future_import_statement", "global_statement", "nonlocal_statement",
            "assert_statement", "type_alias_statement", "print_statement",
        ].into_iter().map(String::from).collect()
    }

    fn python_recurse_into_default() -> Vec<String> {
        vec![
            "if_statement", "for_statement", "while_statement", "try_statement",
            "with_statement", "function_definition", "class_definition",
            "decorated_definition", "match_statement", "block", "module",
            "elif_clause", "else_clause", "except_clause", "finally_clause",
            "case_clause",
        ].into_iter().map(String::from).collect()
    }
}

/// Command-delimited namespaces whose declarations are siblings in the CST.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NamespaceConfig {
    pub open: String,
    pub unqualified_scopes: Vec<String>,
    pub close: String,
    pub root: String,
    pub binders: String,
    pub proof_nodes: Vec<String>,
    pub modifiers: String,
    pub private: String,
    #[serde(default)]
    pub private_header: String,
    #[serde(default)]
    pub public: String,
    #[serde(default)]
    pub command_wrappers: Vec<String>,
    #[serde(default)]
    pub command_prefixes: Vec<String>,
    #[serde(default)]
    pub recovery_commands: Vec<String>,
    #[serde(default)]
    pub continuation_node: String,
    #[serde(default)]
    pub multiline_terms: Vec<String>,
    #[serde(default)]
    pub contextual_keywords: HashMap<String, String>,
    #[serde(default)]
    pub block_placeholders: HashMap<String, String>,
}

/// All symbol-extraction settings for `symbols.rs`.
#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct SymbolsSection {
    #[serde(default)] pub namespaces: Option<NamespaceConfig>,
    #[serde(default)] pub function_node: Option<String>,
    #[serde(default)] pub additional_function_nodes: Vec<String>,
    #[serde(default)] pub definition_wrappers: Vec<String>,
    #[serde(default)] pub class_node: Option<String>,
    /// Wrapper node around decorated defs (Python: "decorated_definition"; empty = no wrapper).
    #[serde(default)] pub decorated_node: Option<String>,
    /// Field name within `decorated_node` that holds the real def.
    #[serde(default)] pub definition_field: Option<String>,
    /// Keyword token kind that marks async functions.
    #[serde(default)] pub async_keyword: Option<String>,
    #[serde(default)] pub name_field: Option<String>,
    #[serde(default)] pub parameters_field: Option<String>,
    #[serde(default)] pub return_type_field: Option<String>,
    #[serde(default)] pub return_type_prefix: Option<String>,
    #[serde(default)] pub untyped_extensions: Vec<String>,
    #[serde(default)] pub body_delimiters: Option<[String; 2]>,
    #[serde(default)] pub body_field: Option<String>,
    #[serde(default)] pub superclasses_field: Option<String>,
    #[serde(default)] pub decorator_node: Option<String>,
    #[serde(default)] pub expression_statement_node: Option<String>,
    #[serde(default)] pub key_field: Option<String>,
    /// Extra function-like node used inside class bodies (TypeScript: "method_definition").
    #[serde(default)] pub method_node: Option<String>,
    /// Transparent container defining members for an existing type (Rust: `impl_item`).
    #[serde(default)] pub member_container_node: Option<String>,
    /// Field on the transparent container containing the existing type's name.
    #[serde(default)] pub member_container_owner_field: Option<String>,
    /// Accepted node kind for an unambiguous existing-type owner.
    #[serde(default)] pub member_container_owner_node: Option<String>,
    /// Simple nominal type syntax accepted for receiver inference.
    #[serde(default)] pub receiver_type_node: Option<String>,
    /// Wrapper around a receiver type (Rust: `reference_type`).
    #[serde(default)] pub receiver_type_wrapper_node: Option<String>,
    #[serde(default)] pub receiver_type_wrapper_field: Option<String>,
    /// Constructor expression and its nominal-name field.
    #[serde(default)] pub receiver_constructor_node: Option<String>,
    #[serde(default)] pub receiver_constructor_name_field: Option<String>,
    /// An expression naming a unit constructor, e.g. Rust's `let x = A`.
    #[serde(default)] pub receiver_unit_constructor_node: Option<String>,
    #[serde(default)] pub receiver_generic_parameters_field: Option<String>,
    #[serde(default)] pub receiver_generic_parameter_node: Option<String>,
    #[serde(default)] pub receiver_type_alias_node: Option<String>,
    #[serde(default)] pub param_types: Vec<ParamTypeConfig>,
    #[serde(default)] pub param_separators: Vec<ParamSeparatorConfig>,
    #[serde(default)] pub statements: StatementsConfig,
}

impl SymbolsSection {
    pub fn function_node(&self) -> &str {
        self.function_node.as_deref().unwrap_or("function_definition")
    }
    pub fn is_function_node(&self, kind: &str) -> bool {
        kind == self.function_node() || self.additional_function_nodes.iter().any(|node| node == kind)
    }
    pub fn class_node(&self) -> &str {
        self.class_node.as_deref().unwrap_or("class_definition")
    }
    pub fn decorated_node(&self) -> &str {
        self.decorated_node.as_deref().unwrap_or("decorated_definition")
    }
    pub fn definition_field(&self) -> &str {
        self.definition_field.as_deref().unwrap_or("definition")
    }
    pub fn async_keyword(&self) -> &str {
        self.async_keyword.as_deref().unwrap_or("async")
    }
    pub fn name_field(&self) -> &str {
        self.name_field.as_deref().unwrap_or("name")
    }
    pub fn parameters_field(&self) -> &str {
        self.parameters_field.as_deref().unwrap_or("parameters")
    }
    pub fn return_type_field(&self) -> &str {
        self.return_type_field.as_deref().unwrap_or("return_type")
    }
    pub fn return_type_prefix(&self) -> &str {
        self.return_type_prefix.as_deref().unwrap_or(" -> ")
    }
    pub fn body_field(&self) -> &str {
        self.body_field.as_deref().unwrap_or("body")
    }
    pub fn superclasses_field(&self) -> &str {
        self.superclasses_field.as_deref().unwrap_or("superclasses")
    }
    pub fn key_field(&self) -> &str {
        self.key_field.as_deref().unwrap_or("key")
    }
    pub fn decorator_node(&self) -> &str {
        self.decorator_node.as_deref().unwrap_or("decorator")
    }
    pub fn expression_statement_node(&self) -> &str {
        self.expression_statement_node.as_deref().unwrap_or("expression_statement")
    }
    pub fn method_node(&self) -> Option<&str> {
        self.method_node.as_deref()
    }
    pub fn member_container_node(&self) -> Option<&str> {
        self.member_container_node.as_deref()
    }
    pub fn member_container_owner_field(&self) -> &str {
        self.member_container_owner_field.as_deref().unwrap_or("type")
    }
    pub fn member_container_owner_node(&self) -> Option<&str> {
        self.member_container_owner_node.as_deref()
    }
    /// Shared owner policy for symbol projection and reference resolution.
    /// Omit trait/generic/qualified owners until their identities can be resolved.
    pub fn member_container_owner<'a>(&self, node: tree_sitter::Node<'a>) -> Option<tree_sitter::Node<'a>> {
        if node.child_by_field_name(self.superclasses_field()).is_some() { return None; }
        node.child_by_field_name(self.member_container_owner_field())
            .filter(|owner| self.member_container_owner_node()
                .map_or(true, |expected| owner.kind() == expected))
    }
    pub fn receiver_type_node(&self) -> Option<&str> { self.receiver_type_node.as_deref() }
    pub fn receiver_type_wrapper_node(&self) -> Option<&str> { self.receiver_type_wrapper_node.as_deref() }
    pub fn receiver_type_wrapper_field(&self) -> &str { self.receiver_type_wrapper_field.as_deref().unwrap_or("type") }
    pub fn receiver_constructor_node(&self) -> Option<&str> { self.receiver_constructor_node.as_deref() }
    pub fn receiver_constructor_name_field(&self) -> &str { self.receiver_constructor_name_field.as_deref().unwrap_or("name") }
    pub fn receiver_generic_parameters_field(&self) -> &str { self.receiver_generic_parameters_field.as_deref().unwrap_or("type_parameters") }
    pub fn receiver_generic_parameter_node(&self) -> Option<&str> { self.receiver_generic_parameter_node.as_deref() }
    pub fn receiver_type_alias_node(&self) -> Option<&str> { self.receiver_type_alias_node.as_deref() }

    /// Returns param type configs; falls back to Python defaults when empty.
    pub fn effective_param_types(&self) -> std::borrow::Cow<'_, [ParamTypeConfig]> {
        if self.param_types.is_empty() {
            std::borrow::Cow::Owned(Self::python_param_types_default())
        } else {
            std::borrow::Cow::Borrowed(&self.param_types)
        }
    }

    /// Returns param separator configs; falls back to Python defaults when empty.
    pub fn effective_param_separators(&self) -> std::borrow::Cow<'_, [ParamSeparatorConfig]> {
        if self.param_separators.is_empty() {
            std::borrow::Cow::Owned(Self::python_param_separators_default())
        } else {
            std::borrow::Cow::Borrowed(&self.param_separators)
        }
    }

    fn python_param_types_default() -> Vec<ParamTypeConfig> {
        vec![
            ParamTypeConfig { node: "identifier".to_string(), name_source: "self".to_string(), prefix: None },
            ParamTypeConfig { node: "typed_parameter".to_string(), name_source: "child:0".to_string(), prefix: None },
            ParamTypeConfig { node: "default_parameter".to_string(), name_source: "field:name".to_string(), prefix: None },
            ParamTypeConfig { node: "typed_default_parameter".to_string(), name_source: "field:name".to_string(), prefix: None },
            ParamTypeConfig { node: "list_splat_pattern".to_string(), name_source: "child:0".to_string(), prefix: Some("*".to_string()) },
            ParamTypeConfig { node: "dictionary_splat_pattern".to_string(), name_source: "child:0".to_string(), prefix: Some("**".to_string()) },
        ]
    }

    fn python_param_separators_default() -> Vec<ParamSeparatorConfig> {
        vec![
            ParamSeparatorConfig { node: "positional_separator".to_string(), display: "/".to_string() },
            ParamSeparatorConfig { node: "keyword_separator".to_string(), display: "*".to_string() },
        ]
    }

    pub fn python_default() -> Self {
        SymbolsSection {
            namespaces: None,
            function_node: Some("function_definition".to_string()),
            additional_function_nodes: Vec::new(),
            definition_wrappers: Vec::new(),
            class_node: Some("class_definition".to_string()),
            decorated_node: Some("decorated_definition".to_string()),
            definition_field: Some("definition".to_string()),
            async_keyword: Some("async".to_string()),
            name_field: Some("name".to_string()),
            parameters_field: Some("parameters".to_string()),
            return_type_field: Some("return_type".to_string()),
            return_type_prefix: None,
            untyped_extensions: Vec::new(),
            body_delimiters: None,
            body_field: Some("body".to_string()),
            superclasses_field: Some("superclasses".to_string()),
            key_field: Some("key".to_string()),
            decorator_node: Some("decorator".to_string()),
            expression_statement_node: Some("expression_statement".to_string()),
            method_node: None,
            member_container_node: None,
            member_container_owner_field: None,
            member_container_owner_node: None,
            receiver_type_node: None,
            receiver_type_wrapper_node: None,
            receiver_type_wrapper_field: None,
            receiver_constructor_node: None,
            receiver_constructor_name_field: None,
            receiver_unit_constructor_node: None,
            receiver_generic_parameters_field: None,
            receiver_generic_parameter_node: None,
            receiver_type_alias_node: None,
            param_types: Self::python_param_types_default(),
            param_separators: Self::python_param_separators_default(),
            statements: StatementsConfig {
                simple: vec![
                    "expression_statement", "return_statement", "delete_statement",
                    "raise_statement", "pass_statement", "break_statement",
                    "continue_statement", "import_statement", "import_from_statement",
                    "future_import_statement", "global_statement", "nonlocal_statement",
                    "assert_statement", "type_alias_statement", "print_statement",
                ].into_iter().map(String::from).collect(),
                compound: vec![
                    "if_statement", "for_statement", "while_statement", "try_statement",
                    "with_statement", "function_definition", "class_definition",
                    "decorated_definition", "match_statement",
                ].into_iter().map(String::from).collect(),
                recurse_into: vec![
                    "block", "module", "elif_clause", "else_clause",
                    "except_clause", "finally_clause", "case_clause",
                ].into_iter().map(String::from).collect(),
            },
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LanguageSection {
    /// Semantic references come from a compiler index, not lexical guesses.
    #[serde(default)]
    pub compiler_references: bool,
    pub name: String,
    pub tree_sitter_grammar: String,
    pub file_extensions: Vec<String>,
    #[serde(default)]
    pub keywords: Vec<String>,
    /// Override the trace keyword list when it includes contextual words
    /// which are legal binding names.
    #[serde(default)]
    pub reserved_bindings: Option<Vec<String>>,
    #[serde(default)]
    pub allow_keyword_members: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ScopingSection {
    pub scope_creators: Vec<ScopeCreator>,
    pub rules: HashMap<ScopeKind, ScopeRule>,
    pub declarations: DeclarationsSection,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ScopeCreator {
    #[serde(rename = "node")]
    pub node_type: String,
    pub kind: ScopeKind,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ScopeRule {
    pub is_closure_boundary: bool,
    pub names_visible_to_inner: bool,
    #[serde(default)]
    pub continue_outer_lookup: bool,
    pub scoped_children: Option<Vec<String>>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DeclarationsSection {
    pub global_keyword: Option<String>,
    pub nonlocal_keyword: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BindingsSection {
    pub assignment: Vec<AssignmentRule>,
    #[serde(rename = "loop", default)]
    pub loop_rules: Vec<AssignmentRule>,
    #[serde(default)]
    pub context_manager: Vec<AssignmentRule>,
    #[serde(default)]
    pub exception: Vec<AssignmentRule>,
    pub parameters: ParametersSection,
    pub definitions: DefinitionsSection,
    #[serde(default)]
    pub walrus: Vec<AssignmentRule>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AssignmentRule {
    pub node: String,
    pub target: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ParametersSection {
    pub param_nodes: Vec<String>,
    pub name_field: String,
    #[serde(default)]
    pub single_parameter_field: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DefinitionsSection {
    pub function_def: String,
    pub class_def: String,
    pub name_field: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ImportsSection {
    pub import_statement: String,
    #[serde(default)]
    pub import_from: String,
    /// Import node kinds whose module is implicit in the grammar.
    #[serde(default)]
    pub fixed_modules: HashMap<String, String>,
    pub module_field: String,
    pub name_field: String,
    #[serde(default)]
    pub alias_field: String,
    #[serde(default)]
    pub star_import: String,
    pub resolution: String,
    /// Child node type for dotted module paths (e.g. "dotted_name" in Python).
    #[serde(default)]
    pub dotted_name: Option<String>,
    /// Child node type for aliased imports (e.g. "aliased_import" in Python).
    #[serde(default)]
    pub aliased_import: Option<String>,
    /// Child node type for plain identifiers in from-imports (e.g. "identifier" in Python).
    #[serde(default)]
    pub identifier: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct QualifiedNamesSection {
    pub module_separator: String,
    pub class_member_prefix: bool,
    pub nested_function_prefix: bool,
    pub locals_marker: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ExportsSection {
    pub all_variable: Option<String>,
    pub public_by_default: bool,
    pub private_prefix: String,
    #[serde(default)]
    pub export_statement: Option<String>,
    #[serde(default)]
    pub visibility_node: Option<String>,
    #[serde(default)]
    pub dunder_is_public: bool,
}

// ---------------------------------------------------------------------------
// CFG config section
// ---------------------------------------------------------------------------

/// A def/use extraction rule: for a given tree-sitter node type,
/// specifies which field holds the assignment target and which holds the value.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DefUseRule {
    pub node: String,
    pub target: String,
    pub value: String,
}

/// Language-specific configuration for the CFG builder.
///
/// All fields are optional with serde defaults so that configs without a
/// `[cfg]` section still parse (the builder falls back to empty sets which
/// effectively disables CFG construction for that language unless explicitly
/// configured).
#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct CfgSection {
    // -- Function collection --------------------------------------------------
    /// Tree-sitter node types that represent function definitions.
    #[serde(default)]
    pub function_nodes: Vec<String>,
    /// Wrapper node for decorated definitions (e.g. Python's "decorated_definition").
    #[serde(default)]
    pub decorated_node: String,
    /// Container nodes to recurse into when collecting functions (e.g. class bodies).
    #[serde(default)]
    pub container_nodes: Vec<String>,
    /// Compound definition nodes whose bodies are skipped in CFG (don't affect flow).
    #[serde(default)]
    pub definition_nodes: Vec<String>,
    /// Block-like nodes that contain statement children (e.g. "block", "statement_block").
    #[serde(default)]
    pub block_nodes: Vec<String>,

    // -- Control flow node types ----------------------------------------------
    #[serde(default)]
    pub if_nodes: Vec<String>,
    #[serde(default)]
    pub for_nodes: Vec<String>,
    /// C-style for loops (TS "for_statement") — separate from for-each.
    #[serde(default)]
    pub c_style_for_nodes: Vec<String>,
    #[serde(default)]
    pub while_nodes: Vec<String>,
    /// Infinite loop nodes (Rust "loop_expression").
    #[serde(default)]
    pub loop_nodes: Vec<String>,
    #[serde(default)]
    pub try_nodes: Vec<String>,
    #[serde(default)]
    pub with_nodes: Vec<String>,
    #[serde(default)]
    pub match_nodes: Vec<String>,
    #[serde(default)]
    pub return_nodes: Vec<String>,
    #[serde(default)]
    pub throw_nodes: Vec<String>,
    #[serde(default)]
    pub break_nodes: Vec<String>,
    #[serde(default)]
    pub continue_nodes: Vec<String>,
    #[serde(default)]
    pub assert_nodes: Vec<String>,

    // -- If handling ----------------------------------------------------------
    /// "children" (Python: elif_clause/else_clause children) or
    /// "alternative" (TS/Rust: nested if in alternative field).
    #[serde(default)]
    pub if_style: String,
    /// Node type for elif clauses (Python only: "elif_clause").
    #[serde(default)]
    pub elif_clause: String,
    /// Node type for else clauses.
    #[serde(default)]
    pub else_clause: String,
    /// Field name for the alternative branch (TS/Rust: "alternative").
    #[serde(default)]
    pub alternative_field: String,
    /// Wrapper node around else body (Rust: "else_clause"; empty = direct).
    #[serde(default)]
    pub else_wrapper: String,

    // -- For handling ---------------------------------------------------------
    /// Field name for the loop variable.
    #[serde(default)]
    pub for_variable_field: String,
    /// Field name for the iterable.
    #[serde(default)]
    pub for_iterable_field: String,
    /// Whether for loops can have else clauses (Python only).
    #[serde(default)]
    pub for_has_else: bool,

    // -- While handling -------------------------------------------------------
    /// Whether while loops can have else clauses (Python only).
    #[serde(default)]
    pub while_has_else: bool,

    // -- Try handling ---------------------------------------------------------
    /// "children" (Python: except_clause children) or
    /// "fields" (TS: handler/finalizer fields).
    #[serde(default)]
    pub try_style: String,
    /// Node type for the try body (Python: "block").
    #[serde(default)]
    pub try_body_node: String,
    /// Node types for except/catch clauses (Python: ["except_clause", ...]).
    #[serde(default)]
    pub except_clauses: Vec<String>,
    #[serde(default)]
    pub exception_type_field: String,
    #[serde(default)]
    pub exhaustive_exception_types: Vec<String>,
    #[serde(default)]
    pub nonthrowing_exception_types: Vec<String>,
    /// Node type for the else clause in try (Python: "else_clause").
    #[serde(default)]
    pub try_else_clause: String,
    /// Node type for the finally clause (Python: "finally_clause").
    #[serde(default)]
    pub try_finally_clause: String,
    /// Field name for the catch handler (TS: "handler").
    #[serde(default)]
    pub catch_field: String,
    /// Field name for the finalizer (TS: "finalizer").
    #[serde(default)]
    pub finalizer_field: String,

    // -- Match/Switch handling ------------------------------------------------
    /// Field name for the match subject expression.
    #[serde(default)]
    pub match_subject_field: String,
    /// Field name for the match body containing arms/cases (empty = direct children).
    #[serde(default)]
    pub match_body_field: String,
    /// Node type for case/arm clauses.
    #[serde(default)]
    pub case_clause: String,
    /// Node type for default case (TS: "switch_default").
    #[serde(default)]
    pub case_default: String,
    /// Node type for case body (Python: "block").
    #[serde(default)]
    pub case_body_node: String,
    /// Field name for case body (Rust: "value").
    #[serde(default)]
    pub case_body_field: String,
    /// Whether cases fall through to the next (true for switch, false for match).
    #[serde(default)]
    pub switch_fallthrough: bool,

    // -- Common field names ---------------------------------------------------
    #[serde(default)]
    pub condition_field: String,
    #[serde(default)]
    pub consequence_field: String,
    #[serde(default)]
    pub body_field: String,

    // -- Def/use extraction ---------------------------------------------------
    /// Rules mapping node types to their target (def) and value (use) fields.
    #[serde(default)]
    pub def_use_rules: Vec<DefUseRule>,
    /// Node type for expression statements.
    #[serde(default)]
    pub expression_statement_node: String,
    /// Node type for identifiers.
    #[serde(default)]
    pub identifier_node: String,
    /// Identifier names to skip (keywords parsed as identifiers).
    #[serde(default)]
    pub skip_identifiers: Vec<String>,
    /// Names of the value a method is called on (`self`, `cls`, `this`).
    /// Flow facts keep them as the root of an access path (`self.raw`).
    #[serde(default)]
    pub receiver_names: Vec<String>,
    /// The receiver every function has without declaring it (`this`).
    #[serde(default)]
    pub implicit_receiver: String,
    /// The name that stands for the receiver seen as its parent class
    /// (`super`): `super().save()` is a call on the receiver itself.
    #[serde(default)]
    pub parent_receiver: String,
    /// Node types for destructuring targets (tuple/list unpacking).
    #[serde(default)]
    pub destructure_nodes: Vec<String>,
    /// Node types for attribute/subscript access (use, not def, on LHS).
    #[serde(default)]
    pub attribute_access_nodes: Vec<String>,
    /// Node types for delete statements (e.g. Python's "delete_statement").
    #[serde(default)]
    pub delete_nodes: Vec<String>,

    // -- Field-level / subscript tracking ------------------------------------
    /// Node type for attribute access (e.g. "attribute" in Python).
    /// When set, attribute access emits qualified defs/uses like "obj.field".
    #[serde(default)]
    pub attribute_node: String,
    /// Tree-sitter field name for the object in attribute access (e.g. "object").
    #[serde(default)]
    pub attribute_object_field: String,
    /// Tree-sitter field name for the attribute name (e.g. "attribute").
    #[serde(default)]
    pub attribute_name_field: String,
    /// Node type for subscript access (e.g. "subscript" in Python).
    /// When set, subscript access with string keys emits qualified defs/uses
    /// like "data['key']".
    #[serde(default)]
    pub subscript_node: String,
    /// Tree-sitter field name for the object in subscript access (e.g. "value").
    #[serde(default)]
    pub subscript_value_field: String,
    /// Tree-sitter field name for the index in subscript access (e.g. "subscript").
    #[serde(default)]
    pub subscript_index_field: String,
    /// Node types for string literals (e.g. ["string"]).
    #[serde(default)]
    pub string_nodes: Vec<String>,
}

// ---------------------------------------------------------------------------
// Import graph
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Default)]
pub struct ImportGraph {
    pub module_to_file: HashMap<String, PathBuf>,
    pub file_to_module: HashMap<PathBuf, String>,
}

/// Resolve an import spelling into the same module identity used for files.
/// Syntax extraction remains language-configured; only path semantics differ
/// by the configured resolution strategy.
fn canonical_import_module(
    raw: &str,
    owner: &str,
    separator: &str,
    strategy: &str,
    crate_root: Option<&str>,
    crate_reference: bool,
) -> String {
    let raw = raw.trim_matches(['\'', '"']);
    let slash = if separator.is_empty() { "." } else { separator };
    let mut parts: Vec<&str> = Vec::new();
    let mut relative = false;

    if strategy == "rust" || separator == "::" {
        let mut incoming = raw.split("::").peekable();
        match incoming.peek().copied() {
            Some("crate") => {
                incoming.next();
                let remaining = incoming.clone().count();
                if remaining <= usize::from(crate_reference) {
                    if let Some(root) = crate_root { parts.extend(root.split(slash)); }
                    else { parts.push("crate"); }
                }
                relative = true;
            }
            Some("self") => {
                incoming.next();
                parts.extend(owner.split(slash));
                relative = true;
            }
            Some("super") => {
                parts.extend(owner.split(slash));
                while incoming.peek() == Some(&"super") {
                    incoming.next();
                    parts.pop();
                }
                relative = true;
            }
            _ => {}
        }
        if relative { parts.extend(incoming); }
    }

    let resolved = if relative { parts.join(slash) } else { raw.to_string() };
    if strategy == "node" {
        format!("<external>{slash}{}", normalize_node_module(resolved, slash))
    } else { resolved }
}

fn normalize_node_module(mut module: String, separator: &str) -> String {
    for extension in [".d.ts", ".tsx", ".jsx", ".ts", ".js", ".mjs", ".cjs"] {
        if module.ends_with(extension) {
            module.truncate(module.len() - extension.len());
            break;
        }
    }
    let index_suffix = format!("{separator}index");
    if module == "index" {
        module.clear();
    } else if module.ends_with(&index_suffix) {
        module.truncate(module.len() - index_suffix.len());
    }
    module
}

fn join_module_name(module: &str, name: &str, separator: &str) -> String {
    if module.is_empty() { name.to_string() }
    else { format!("{module}{separator}{name}") }
}

fn canonical_node_import(
    raw: &str, file_path: &Path, module_root: &Path, project_root: &Path,
    separator: &str,
) -> Option<String> {
    let raw = raw.trim_matches(['\'', '"']);
    if !(raw.starts_with("./") || raw.starts_with("../")) { return None; }
    [module_root, project_root].iter().find_map(|root| {
        let relative = file_path.strip_prefix(root).ok()?;
        let physical = relative.components().filter_map(|part| part.as_os_str().to_str())
            .collect::<Vec<_>>().join("/");
        let target = root.join(resolve_relative_node_path(raw, &physical)?);
        let relative = target.strip_prefix(module_root)
            .or_else(|_| target.strip_prefix(project_root)).ok()?;
        Some(normalize_node_module(
            relative.components().filter_map(|part| part.as_os_str().to_str())
                .collect::<Vec<_>>().join(separator), separator,
        ))
    })
}

/// Resolve a file-local fact import using the same identities as live scope
/// resolution. `module` is the physical source module, including index stems.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn resolve_node_import(raw: &str, module: &str) -> Option<String> {
    let raw = raw.trim_matches(['\'', '"']);
    if !(raw.starts_with("./") || raw.starts_with("../")) {
        return Some(canonical_import_module(raw, module, "/", "node", None, false));
    }
    resolve_relative_node_path(raw, module).map(|path| normalize_node_module(path, "/"))
}

fn resolve_relative_node_path(raw: &str, module: &str) -> Option<String> {
    let parent = module.rsplit_once('/').map_or("", |(parent, _)| parent);
    let mut parts: Vec<&str> = parent.split('/').filter(|part| !part.is_empty()).collect();
    for part in raw.split('/') {
        match part {
            "." | "" => {}
            ".." => { parts.pop()?; }
            _ => parts.push(part),
        }
    }
    Some(parts.join("/"))
}

// ---------------------------------------------------------------------------
// Build context -- collects mutable state during tree walk
// ---------------------------------------------------------------------------

/// Mutable state threaded through the recursive tree walk.
struct BuildContext<'a> {
    source: &'a [u8],
    file_path: &'a Path,
    scopes: Vec<Scope>,
    /// O(1) scope lookup: ScopeId → index in `scopes`.
    scope_index: HashMap<ScopeId, usize>,
    next_scope_id: u32,
    imports: HashMap<String, ImportBinding>,
    scoped_imports: Vec<ScopedImportBinding>,
    definitions: Vec<(QualifiedName, Location)>,
    import_owner: String,
    module_separator: String,
    resolution: String,
    crate_root: Option<String>,
    module_root: PathBuf,
    project_root: PathBuf,
}

impl<'a> BuildContext<'a> {
    fn new(source: &'a str, file_path: &'a Path, import_owner: String,
           module_separator: &str, resolution: &str, crate_root: Option<String>,
           module_root: PathBuf, project_root: PathBuf) -> Self {
        Self {
            source: source.as_bytes(),
            file_path,
            scopes: Vec::new(),
            scope_index: HashMap::new(),
            next_scope_id: 0,
            imports: HashMap::new(),
            scoped_imports: Vec::new(),
            definitions: Vec::new(),
            import_owner,
            module_separator: module_separator.to_string(),
            resolution: resolution.to_string(),
            crate_root,
            module_root,
            project_root,
        }
    }

    /// Get a mutable reference to a scope by ID (O(1)).
    fn scope_mut(&mut self, id: ScopeId) -> Option<&mut Scope> {
        self.scope_index.get(&id).map(|&idx| &mut self.scopes[idx])
    }

    /// Get an immutable reference to a scope by ID (O(1)).
    fn scope(&self, id: ScopeId) -> Option<&Scope> {
        self.scope_index.get(&id).map(|&idx| &self.scopes[idx])
    }

    /// Push a new scope and register it in the index.
    fn push_scope(&mut self, scope: Scope) -> ScopeId {
        let id = scope.id;
        let idx = self.scopes.len();
        self.scopes.push(scope);
        self.scope_index.insert(id, idx);
        id
    }

    /// Allocate the next scope ID.
    fn alloc_scope_id(&mut self) -> ScopeId {
        let id = ScopeId(self.next_scope_id);
        self.next_scope_id += 1;
        id
    }

    /// Extract text from a tree-sitter node.
    fn text(&self, node: tree_sitter::Node) -> &str {
        node_text(node, self.source)
    }

    /// Insert a binding into a scope.
    fn add_binding(&mut self, scope_id: ScopeId, binding: Binding) {
        if let Some(scope) = self.scope_mut(scope_id) {
            scope.bindings.insert(binding.name.clone(), binding);
        }
    }

    /// Insert a binding only if the name is not already bound.
    fn add_binding_if_absent(&mut self, scope_id: ScopeId, binding: Binding) {
        if let Some(scope) = self.scope_mut(scope_id) {
            match scope.bindings.entry(binding.name.clone()) {
                std::collections::hash_map::Entry::Vacant(entry) => { entry.insert(binding); }
                std::collections::hash_map::Entry::Occupied(mut entry) => {
                    if entry.get().receiver_type.is_some()
                        || !entry.get().receiver_type_rebindings.is_empty()
                        || binding.receiver_type.is_some()
                    {
                        entry.get_mut().receiver_type_rebindings
                            .push((binding.byte_offset, binding.receiver_type));
                    }
                }
            }
        }
    }

    /// Insert an import binding.
    fn add_import(
        &mut self,
        scope_id: ScopeId,
        byte_offset: usize,
        line: usize,
        binding: ImportBinding,
    ) -> &mut ScopedImportBinding {
        let raw_binding = binding.clone();
        let raw_module_path = raw_binding.module_path.clone();
        let mut canonical_binding = binding;
        let mut owner = self.import_owner.clone();
        if self.resolution == "rust" {
            let mut nested = Vec::new();
            let mut current = Some(scope_id);
            while let Some(id) = current {
                let Some(scope) = self.scope(id) else { break };
                if scope.kind == ScopeKind::Module {
                    if let Some(name) = &scope.owner_name { nested.push(name.clone()); }
                }
                current = scope.parent;
            }
            nested.reverse();
            for name in nested {
                if !owner.is_empty() { owner.push_str(&self.module_separator); }
                owner.push_str(&name);
            }
        }
        canonical_binding.module_path = canonical_node_import(
            &canonical_binding.module_path, self.file_path,
            &self.module_root, &self.project_root, &self.module_separator,
        ).unwrap_or_else(|| canonical_import_module(
            &canonical_binding.module_path, &owner, &self.module_separator,
            &self.resolution, self.crate_root.as_deref(), false,
        ));
        let binding_id = format!(
            "{}:{}:{}:{}:{}",
            scope_id.0,
            byte_offset,
            canonical_binding.local_name,
            canonical_binding.module_path,
            canonical_binding.imported_name.as_deref().unwrap_or(""),
        );
        if scope_id.0 == 0 {
            self.imports
                .insert(raw_binding.local_name.clone(), raw_binding);
        }
        self.scoped_imports.push(ScopedImportBinding {
            binding_id,
            scope_id,
            byte_offset,
            line,
            raw_module_path,
            binding: canonical_binding,
        });
        self.scoped_imports.last_mut().unwrap()
    }
}

// ---------------------------------------------------------------------------
// Scope Resolver
// ---------------------------------------------------------------------------

/// The main scope resolver.  Maintains a persistent, incremental index
/// of all scopes, bindings, and qualified names in the project.
#[derive(Debug)]
pub struct ScopeResolver {
    pub config: LanguageConfig,
    pub file_scopes: HashMap<PathBuf, FileScope>,
    pub import_graph: ImportGraph,
    pub qn_index: HashMap<String, Vec<Location>>,
    /// Reverse index: file → QN names defined in that file (for O(1) removal).
    file_qns: HashMap<PathBuf, Vec<String>>,
    pub module_root: PathBuf,
    pub project_root: PathBuf,
    pub root_module_file: Option<PathBuf>,
    infer_source_root: bool,
}

impl FileScope {
    pub fn to_rust_symbols(&self, config: &LanguageConfig) -> Vec<crate::symbols::RustSymbol> {
        let mut result = Vec::new();
        let sep = &config.qualified_names.module_separator;
        
        // Map scope IDs to their qualified names for nesting references
        let mut scope_qns: HashMap<ScopeId, String> = HashMap::new();
        if !self.scopes.is_empty() {
            // Find the root scope (usually the first one, Module)
            for scope in &self.scopes {
                if scope.parent.is_none() {
                    scope_qns.insert(scope.id, self.module_path.clone());
                }
            }
            
            // Build QNs for all other scopes
            let mut changed = true;
            while changed {
                changed = false;
                for scope in &self.scopes {
                    if scope_qns.contains_key(&scope.id) { continue; }
                    if let Some(parent_id) = scope.parent {
                        if let Some(parent_qn) = scope_qns.get(&parent_id) {
                            let parent = self.scopes.iter().find(|s| s.id == parent_id).unwrap();
                            if let Some(name) = find_scope_name(parent, scope, BindingKind::FunctionDef)
                                .or_else(|| find_scope_name(parent, scope, BindingKind::ClassDef))
                            {
                                scope_qns.insert(scope.id, format!("{}{}{}", parent_qn, sep, name));
                                changed = true;
                            }
                        }
                    }
                }
            }
        }

        for (qn, loc) in &self.definitions {
            // Find the binding in scopes to get more info (kind, params, etc)
            let mut kind = "variable".to_string();
            let mut line = loc.line + 1;
            let mut end_line = loc.line + 1;
            let mut col_offset = loc.column;
            let mut signature = None;
            let mut type_annotation = None;
            let mut returns = None;

            let parts: Vec<&str> = qn.name.split(sep).collect();
            let last_name = parts.last().unwrap_or(&"");

            // Search for the definition in the scopes
            for scope in &self.scopes {
                if let Some(binding) = scope.bindings.get(*last_name) {
                    if binding.byte_offset == loc.byte_offset {
                        kind = match (binding.kind, binding.is_async, scope.kind) {
                            (BindingKind::FunctionDef, true, ScopeKind::Class) => "async_method".to_string(),
                            (BindingKind::FunctionDef, false, ScopeKind::Class) => "method".to_string(),
                            (BindingKind::FunctionDef, true, _) => "async_function".to_string(),
                            (BindingKind::FunctionDef, false, _) => "function".to_string(),
                            (BindingKind::ClassDef, _, _) => "class".to_string(),
                            (BindingKind::Parameter, _, _) => "parameter".to_string(),
                            _ => "variable".to_string(),
                        };
                        line = binding.line + 1;
                        col_offset = binding.column;
                        signature = binding.signature.clone();
                        type_annotation = binding.type_annotation.clone();
                        returns = binding.returns.clone();
                        
                        // Use the created scope for accurate end line
                        if let Some(sid) = binding.created_scope {
                            if let Some(s) = self.scopes.iter().find(|s| s.id == sid) {
                                end_line = s.end_line + 1;
                                // For functions/classes, line should be the def line
                                line = s.start_line + 1;
                            }
                        }
                        break;
                    }
                }
            }

            let mut is_public = config.exports.public_by_default;
            if last_name.starts_with(&config.exports.private_prefix) {
                is_public = false;
            }
            if config.exports.dunder_is_public && last_name.starts_with("__") && last_name.ends_with("__") {
                is_public = true;
            }

            result.push(crate::symbols::RustSymbol {
                name: qn.name.clone(),
                kind,
                signature,
                type_annotation,
                returns,
                is_public,
                line,
                end_line,
                col_offset,
                start_byte: None,
                end_byte: None,
                children: Vec::new(),
                path: qn.name.split(sep).map(|s| s.to_string()).collect(),
                depth: qn.name.split(sep).count() - 1,
                decorators: Vec::new(),
                decorator_line_start: None,
                param_names: Vec::new(),
                bases: Vec::new(),
            });
        }

        // Add outer-scope references
        for r in &self.references {
            if r.kind == ReferenceKind::Read || r.kind == ReferenceKind::Call {
                // Find enclosing scope to build the path
                let mut enclosing_scope_id = self.scopes[0].id; // Default to Module
                let mut best_size = usize::MAX;
                for scope in &self.scopes {
                    if r.byte_offset >= scope.start_byte && r.byte_offset <= scope.end_byte {
                        let size = scope.end_byte - scope.start_byte;
                        if size < best_size {
                            best_size = size;
                            enclosing_scope_id = scope.id;
                        }
                    }
                }
                
                let enclosing_scope = self.scopes.iter().find(|s| s.id == enclosing_scope_id).unwrap();
                let parts: Vec<&str> = r.qn.name.split(sep).collect();
                let last_name = parts.last().unwrap_or(&"");
                
                // Only include if it's NOT bound in the immediate scope
                if !enclosing_scope.bindings.contains_key(*last_name) {
                     let enclosing_qn = scope_qns.get(&enclosing_scope_id).cloned().unwrap_or(self.module_path.clone());
                     let mut path: Vec<String> = enclosing_qn.split(sep).map(|s| s.to_string()).collect();
                     path.push(last_name.to_string());
                     
                     result.push(crate::symbols::RustSymbol {
                         name: r.qn.name.clone(),
                         kind: "reference".to_string(),
                         signature: None,
                         type_annotation: None,
                         returns: None,
                         is_public: false,
                         line: r.line,
                         end_line: r.line,
                         col_offset: r.column,
                         start_byte: None,
                         end_byte: None,
                         children: Vec::new(),
                         depth: path.len() - 1,
                         path,
                         decorators: Vec::new(),
                         decorator_line_start: None,
                         param_names: Vec::new(),
                         bases: Vec::new(),
                     });
                }
            }
        }

        result
    }
}

impl ScopeResolver {
    pub fn new(config: LanguageConfig, project_root: PathBuf) -> Self {
        let mut resolver = Self::new_with_module_root(config, project_root.clone(), project_root, None);
        resolver.infer_source_root = true;
        resolver
    }

    pub fn new_with_module_root(
        config: LanguageConfig, project_root: PathBuf, module_root: PathBuf,
        root_module_file: Option<PathBuf>,
    ) -> Self {
        Self {
            config,
            file_scopes: HashMap::new(),
            import_graph: ImportGraph::default(),
            qn_index: HashMap::new(),
            file_qns: HashMap::new(),
            module_root,
            project_root,
            root_module_file,
            infer_source_root: false,
        }
    }

    pub(crate) fn derive_module_path(&self, file_path: &Path, separator: &str) -> String {
        derive_module_path(
            file_path,
            if file_path.starts_with(&self.module_root) {
                &self.module_root
            } else {
                &self.project_root
            },
            separator,
            &self.config.imports.resolution,
            &self.config.language.file_extensions,
            self.infer_source_root,
        )
    }

    #[cfg_attr(not(feature = "python"), allow(dead_code))]
    pub(crate) fn module_name_for_file(&self, file_path: &Path) -> String {
        self.derive_module_path(file_path, &self.config.qualified_names.module_separator)
    }

    pub fn get_symbols(&self, path: &Path) -> Vec<crate::symbols::RustSymbol> {
        if let Some(file_scope) = self.file_scopes.get(path) {
            file_scope.to_rust_symbols(&self.config)
        } else {
            Vec::new()
        }
    }

    /// Index a single file.  Incremental: only re-indexes if content hash changed.
    pub fn index_file(&mut self, path: &Path, source: &str, tree: &tree_sitter::Tree) {
        let hash = content_hash(source);

        if let Some(existing) = self.file_scopes.get(path) {
            if existing.content_hash == hash {
                return;
            }
        }

        let module_path = self.derive_module_path(path, &self.config.qualified_names.module_separator);
        let file_scope = self.build_file_scope(path, source, tree, hash, module_path.clone());

        // Update QN index: remove old entries for this file, add new ones
        self.remove_file_from_qn_index(path);
        let mut qns_for_file = Vec::with_capacity(file_scope.definitions.len());
        for (qn, loc) in &file_scope.definitions {
            qns_for_file.push(qn.name.clone());
            self.qn_index
                .entry(qn.name.clone())
                .or_default()
                .push(loc.clone());
        }
        self.file_qns.insert(path.to_path_buf(), qns_for_file);

        // Update import graph
        self.import_graph
            .module_to_file
            .insert(module_path.clone(), path.to_path_buf());
        self.import_graph
            .file_to_module
            .insert(path.to_path_buf(), module_path);

        self.file_scopes.insert(path.to_path_buf(), file_scope);
    }

    /// Build one file scope from a caller-owned parse tree without mutating the
    /// project index.
    pub(crate) fn build_file_scope_for_module(
        &self,
        path: &Path,
        source: &str,
        tree: &tree_sitter::Tree,
        module_path: String,
    ) -> FileScope {
        self.build_file_scope(path, source, tree, content_hash(source), module_path)
    }

    // -----------------------------------------------------------------------
    // Internal methods
    // -----------------------------------------------------------------------

    fn build_file_scope(
        &self,
        path: &Path,
        source: &str,
        tree: &tree_sitter::Tree,
        content_hash: [u8; 16],
        module_path: String,
    ) -> FileScope {
        let separator = &self.config.qualified_names.module_separator;
        let import_owner = if self.config.imports.resolution == "node"
            && path.file_stem().and_then(|value| value.to_str()) == Some("index")
        {
            if module_path.is_empty() { "index".to_string() }
            else { format!("{module_path}{separator}index") }
        } else {
            module_path.clone()
        };
        let crate_root = self.root_module_file.as_ref().map(|root| {
            derive_module_path(
                root, &self.module_root, separator,
                &self.config.imports.resolution,
                &self.config.language.file_extensions,
                self.infer_source_root,
            )
        });
        let mut ctx = BuildContext::new(
            source, path, import_owner, separator,
            &self.config.imports.resolution, crate_root,
            self.module_root.clone(), self.project_root.clone(),
        );

        // Create the module-level scope
        let root_node = tree.root_node();
        let module_id = ctx.alloc_scope_id();
        ctx.push_scope(Scope {
            id: module_id,
            kind: ScopeKind::Module,
            parent: None,
            start_byte: root_node.start_byte(),
            end_byte: root_node.end_byte(),
            start_line: root_node.start_position().row,
            end_line: root_node.end_position().row,
            bindings: HashMap::new(),
            owner_name: None,
            is_member_container: false,
            opaque_types: Default::default(),
        });

        // Walk the tree-sitter CST and build scopes
        let mut cursor = root_node.walk();
        self.walk_node(&mut cursor, module_id, &mut ctx);

        // Rust use-trees are recursive and cannot be represented by the
        // generic single-node import configuration.  Merge their leaves into
        // the same local-name map used by reference resolution.
        if self.config.language.name == "rust" {
            ctx.imports.clear();
            ctx.scoped_imports.clear();
            for (binding, line, byte_offset) in self.collect_rust_imports(tree, source) {
                let scope_id = ctx.scopes.iter()
                    .filter(|scope| {
                        scope.start_byte <= byte_offset && byte_offset < scope.end_byte
                    })
                    .min_by_key(|scope| scope.end_byte.saturating_sub(scope.start_byte))
                    .map_or(module_id, |scope| scope.id);
                ctx.add_import(scope_id, byte_offset, line, binding);
            }
        }

        // Second pass: resolve all identifier/attribute references to QNs.
        let (references, all_qnames) = self.collect_file_references(
            tree, path, source, &module_path, &ctx.scopes, &ctx.scope_index,
            &ctx.scoped_imports,
        );

        FileScope {
            content_hash,
            module_path,
            scopes: ctx.scopes,
            imports: ctx.imports,
            scoped_imports: ctx.scoped_imports,
            definitions: ctx.definitions,
            references,
            all_qnames,
        }
    }

    // -----------------------------------------------------------------------
    // Reference collection (second pass)
    // -----------------------------------------------------------------------

    /// Return whether `node` is the configured root/name/path component of a
    /// qualified expression. Such components are emitted once by their
    /// aggregate parent rather than as independent references.
    fn is_qualified_component(&self, node: &tree_sitter::Node) -> bool {
        let cfg = &self.config.pattern_matching;
        node.parent().is_some_and(|parent| {
            (!cfg.scoped_identifier.is_empty()
                && parent.kind() == cfg.scoped_identifier
                && (parent.child_by_field_name(&cfg.path_field) == Some(*node)
                    || parent.child_by_field_name(&cfg.name_field) == Some(*node)))
                || (!cfg.attribute.is_empty()
                    && parent.kind() == cfg.attribute
                    && parent.child_by_field_name(&cfg.attr_field) == Some(*node))
        })
    }

    /// Collect all identifier/attribute references in a file and resolve
    /// them to qualified names.  Returns (references, all_qnames).
    fn collect_file_references(
        &self,
        tree: &tree_sitter::Tree,
        file_path: &Path,
        source: &str,
        module_path: &str,
        scopes: &[Scope],
        scope_index: &HashMap<ScopeId, usize>,
        imports: &[ScopedImportBinding],
    ) -> (Vec<Reference>, Vec<String>) {
        use std::collections::HashSet;
        let source_bytes = source.as_bytes();

        let mut refs = Vec::new();
        let mut qn_set = HashSet::new();
        let mut method_targets = MethodTargets::new();
        for scope in scopes {
            if let (Some(owner), Some(parent)) = (&scope.owner_name, scope.parent) {
                let owner_qn = self.compute_qn_str(scopes, scope_index, module_path, parent, owner);
                for binding in scope.bindings.values().filter(|b| b.kind == BindingKind::FunctionDef) {
                    let target = self.compute_qn_str(scopes, scope_index, module_path, scope.id, &binding.name);
                    // Multiple candidates are ambiguous, never a first-match guess.
                    method_targets.entry((owner_qn.clone(), binding.name.clone()))
                        .and_modify(|target| *target = None).or_insert(Some(target));
                }
            }
        }

        // Add definition QNs to the set too.
        // (Definitions are already recorded but their QNs should be in all_qnames.)

        let root = tree.root_node();
        self.walk_references(
            &mut root.walk(), file_path, source_bytes,
            module_path, scopes, scope_index, imports, &method_targets,
            ScopeId(0), // Start with Module scope
            false, // not in import
            false, // not in annotation
            &mut refs, &mut qn_set,
        );

        let all_qnames: Vec<String> = qn_set.into_iter().collect();
        (refs, all_qnames)
    }

    /// Recursively walk tree-sitter nodes to collect references.
    fn walk_references(
        &self,
        cursor: &mut tree_sitter::TreeCursor,
        file_path: &Path,
        source: &[u8],
        module_path: &str,
        scopes: &[Scope],
        scope_index: &HashMap<ScopeId, usize>,
        imports: &[ScopedImportBinding],
        method_targets: &MethodTargets,
        current_scope: ScopeId,
        in_import: bool,
        in_annotation: bool,
        refs: &mut Vec<Reference>,
        qn_set: &mut std::collections::HashSet<String>,
    ) {
        let node = cursor.node();
        let node_kind = node.kind();

        // Check if this node created a new scope in Pass 1.
        let is_scope_creator = self.config.scoping.scope_creators.iter().any(|c| c.node_type == node_kind);
        let scope_for_children = if is_scope_creator {
            self.find_scope_at_node(&node, scopes).unwrap_or(current_scope)
        } else {
            current_scope
        };

        let cfg_imports = &self.config.imports;
        let is_plain_import = node_kind == cfg_imports.import_statement
            && (cfg_imports.import_from.is_empty() || node_kind != cfg_imports.import_from);
        let is_from_import = !cfg_imports.import_from.is_empty()
            && node_kind == cfg_imports.import_from
            || cfg_imports.fixed_modules.contains_key(node_kind);

        // Track whether we're inside an import statement.
        let child_in_import = in_import || is_plain_import || is_from_import;

        // A wildcard re-export contains no symbol token to rewrite. Record its
        // canonical source module so mutating clients can fail before making a
        // partial rename that breaks downstream imports.
        if node_kind == "export_statement" {
            fn find_star(node: tree_sitter::Node) -> Option<tree_sitter::Node> {
                if node.kind() == "*" { return Some(node); }
                let mut cursor = node.walk();
                if cursor.goto_first_child() {
                    loop {
                        if let Some(found) = find_star(cursor.node()) { return Some(found); }
                        if !cursor.goto_next_sibling() { break; }
                    }
                }
                None
            }
            if let (Some(source_node), Some(star)) = (
                node.child_by_field_name("source"), find_star(node),
            ) {
                let raw_source = node_text(source_node, source);
                let imported = canonical_node_import(
                    raw_source, file_path, &self.module_root, &self.project_root,
                    &self.config.qualified_names.module_separator,
                ).unwrap_or_else(|| raw_source.trim_matches(['\'', '"']).to_string());
                qn_set.insert(imported.clone());
                refs.push(Reference {
                    file: file_path.to_path_buf(),
                    line: star.start_position().row + 1,
                    column: star.start_position().column,
                    byte_offset: star.start_byte(),
                    end_byte: star.end_byte(),
                    lexical_qn: "*".to_string(),
                    qn: QualifiedName { name: imported },
                    resolved: true,
                    import_binding_id: None,
                    kind: ReferenceKind::WildcardReexport,
                    in_annotation: false,
                });
            }
        }

        // Special handling for imports: record module name references
        if is_plain_import {
            let mut handled = false;
            for_each_child(&node, |child| {
                let ck = child.kind();
                if cfg_imports.dotted_name.as_deref() == Some(ck) {
                    handled = true;
                    let qn = node_text(child, source).to_string();
                    qn_set.insert(qn.clone());
                    refs.push(Reference {
                        file: file_path.to_path_buf(),
                        line: child.start_position().row + 1,
                        column: child.start_position().column,
                        byte_offset: child.start_byte(),
                        end_byte: child.end_byte(),
                        lexical_qn: qn.clone(),
                        qn: QualifiedName { name: qn },
                        resolved: true,
                        import_binding_id: None,
                        kind: ReferenceKind::Import,
                        in_annotation: false,
                    });
                } else if cfg_imports.aliased_import.as_deref() == Some(ck) {
                    handled = true;
                    if let Some(name_node) = child.child_by_field_name("name") {
                        let qn = node_text(name_node, source).to_string();
                        qn_set.insert(qn.clone());
                        refs.push(Reference {
                            file: file_path.to_path_buf(),
                            line: name_node.start_position().row + 1,
                            column: name_node.start_position().column,
                            byte_offset: name_node.start_byte(),
                            end_byte: name_node.end_byte(),
                            lexical_qn: qn.clone(),
                            qn: QualifiedName { name: qn },
                            resolved: true,
                            import_binding_id: None,
                            kind: ReferenceKind::Import,
                            in_annotation: false,
                        });
                    }
                    // Alias part will be processed as a definition in collect_bindings,
                    // and we don't want a reference for the alias name here.
                }
            });
            // Recursive use trees (Rust) need the regular aggregate-path
            // walker below; simple imports have been fully recorded here.
            if handled {
                return;
            }
        }

        if is_from_import {
            let mod_node_id = if let Some(mod_node) = node.child_by_field_name(&cfg_imports.module_field) {
                let qn = node_text(mod_node, source).to_string();
                qn_set.insert(qn.clone());
                refs.push(Reference {
                    file: file_path.to_path_buf(),
                    line: mod_node.start_position().row + 1,
                    column: mod_node.start_position().column,
                    byte_offset: mod_node.start_byte(),
                    end_byte: mod_node.end_byte(),
                    lexical_qn: qn.clone(),
                    qn: QualifiedName { name: qn },
                    resolved: true,
                    import_binding_id: None,
                    kind: ReferenceKind::Import,
                    in_annotation: false,
                });
                Some(mod_node.id())
            } else {
                None
            };

            // For the imported names, we still want to process them
            let mut found_names = false;
            for_each_child(&node, |child| {
                if mod_node_id == Some(child.id()) {
                    return;
                }
                let ck = child.kind();
                let is_name_node = cfg_imports.identifier.as_deref() == Some(ck)
                    || cfg_imports.dotted_name.as_deref() == Some(ck)
                    || cfg_imports.aliased_import.as_deref() == Some(ck);
                if is_name_node {
                    found_names = true;
                    // These resolve to symbols in the module
                    self.walk_references(
                        &mut child.walk(), file_path, source, module_path,
                        scopes, scope_index, imports, method_targets, current_scope, true,
                        false, // imports are not annotations
                        refs, qn_set,
                    );
                }
            });
            // Only return early if we found top-level names (Python-style).
            // For TS-style imports where names are nested inside import_clause >
            // named_imports > import_specifier, fall through to the normal
            // child recursion which will handle them with child_in_import=true.
            if found_names {
                return;
            }
        }

        // Identifier and aggregate-path references differ only in resolution.
        let mut record_reference = |lexical_qn: String, target: Option<(String, Option<String>)>, kind: Option<ReferenceKind>| {
            let resolved = target.is_some();
            let (qn, import_binding_id) = target.unwrap_or_else(|| (lexical_qn.clone(), None));
            if resolved {
                qn_set.insert(qn.clone());
            }
            refs.push(Reference {
                file: file_path.to_path_buf(),
                line: node.start_position().row + 1,
                column: node.start_position().column,
                byte_offset: node.start_byte(),
                end_byte: node.end_byte(),
                lexical_qn,
                qn: QualifiedName { name: qn },
                resolved,
                import_binding_id,
                kind: kind.unwrap_or_else(|| self.classify_reference(&node, in_import)),
                in_annotation,
            });
        };

        // Process identifier nodes (but not those that are the name part of an
        // attribute access — we handle those at the attribute level).
        // A method's name can be a property identifier. Treat only the
        // declaration as a binding, never arbitrary keys in object literals.
        let is_identifier_node = node_kind == self.config.pattern_matching.identifier
            || self.config.pattern_matching.extra_identifiers.iter().any(|ei| ei == node_kind)
            || node.parent().is_some_and(|p| {
                self.config.symbols.method_node() == Some(p.kind())
                    && p.child_by_field_name(self.config.symbols.name_field()) == Some(node)
            });
        if is_identifier_node {
            // Skip if it's the 'attribute' field of an 'attribute' node
            let attr_kind = &self.config.pattern_matching.attribute;
            let attr_field = &self.config.pattern_matching.attr_field;
            let is_attr_name = node.parent().map_or(false, |p| {
                !attr_kind.is_empty() && p.kind() == attr_kind && p.child_by_field_name(attr_field) == Some(node)
            });
            // Skip language keywords that tree-sitter reports as identifiers
            let name = node_text(node, source);
            let is_keyword = self.config.language.keywords.iter().any(|k| k == name);

            if !is_attr_name && !self.is_qualified_component(&node) && !is_keyword {
                let exported_token = if self.config.imports.resolution == "node" {
                    let mut ancestor = node.parent();
                    let mut export = None;
                    while let Some(parent) = ancestor {
                        if parent.kind() == "export_statement" { export = Some(parent); break; }
                        ancestor = parent.parent();
                    }
                    export.and_then(|statement| statement.child_by_field_name("source")).map(|source_node| {
                        let mut owner = module_path.to_string();
                        if file_path.file_stem().and_then(|value| value.to_str()) == Some("index") {
                            if !owner.is_empty() { owner.push_str(&self.config.qualified_names.module_separator); }
                            owner.push_str("index");
                        }
                        let raw_source = node_text(source_node, source);
                        let imported = canonical_node_import(
                            raw_source, file_path, &self.module_root, &self.project_root,
                            &self.config.qualified_names.module_separator,
                        ).unwrap_or_else(|| canonical_import_module(
                            raw_source, &owner,
                            &self.config.qualified_names.module_separator,
                            &self.config.imports.resolution, None, false,
                        ));
                        let unaliased_name = node.parent().is_some_and(|specifier| {
                            specifier.kind() == "export_specifier"
                                && specifier.child_by_field_name("name") == Some(node)
                                && specifier.child_by_field_name("alias").is_none()
                        });
                        ((join_module_name(&imported, name, &self.config.qualified_names.module_separator), None), unaliased_name)
                    })
                } else { None };
                let imported_token = if in_import {
                    node.parent().and_then(|parent| {
                        if self.config.imports.dotted_name.as_deref() == Some(parent.kind()) {
                            parent.parent()
                        } else { Some(parent) }
                    }).filter(|parent| parent.kind() == "import_specifier"
                        || self.config.imports.aliased_import.as_deref() == Some(parent.kind()))
                        .and_then(|specifier| {
                            let local = specifier.child_by_field_name("alias")
                                .map(|alias| node_text(alias, source)).unwrap_or(name);
                            self.visible_import(
                                local, node.start_byte(), current_scope,
                                scopes, scope_index, imports,
                            )
                        })
                        .filter(|scoped| scoped.binding.imported_name.as_deref() == Some(name))
                        .map(|scoped| (
                            join_module_name(
                                &scoped.binding.module_path, name,
                                &self.config.qualified_names.module_separator,
                            ),
                            Some(scoped.binding_id.clone()),
                        ))
                } else { None };
                let preserve_export = exported_token.as_ref().is_some_and(|(_, preserve)| *preserve);
                let resolved = exported_token.map(|(target, _)| target).or(imported_token).or_else(|| self.resolve_identifier_detail(
                    name, node.start_byte(), module_path,
                    scopes, scope_index, imports, current_scope,
                ));
                record_reference(
                    name.to_string(), resolved,
                    preserve_export.then_some(ReferenceKind::Reexport),
                );
            }
        }

        // Process configured aggregate paths (e.g. `obj.attr` or Rust
        // `utils::compute`) exactly once. Receiver-type resolution applies
        // only to attribute expressions.
        let path_cfg = &self.config.pattern_matching;
        let is_attribute = !path_cfg.attribute.is_empty() && node_kind == path_cfg.attribute;
        let is_scoped_path = !path_cfg.scoped_identifier.is_empty()
            && node_kind == path_cfg.scoped_identifier;
        if (is_attribute || is_scoped_path) && !self.is_qualified_component(&node) {
            let receiver_qn = if is_attribute {
                self.resolve_receiver_method(
                    &node, source, module_path, scopes, scope_index, imports, method_targets, current_scope,
                )
            } else {
                None
            };
            let lexical = self.collect_dotted_name(&node, source)
                .or_else(|| receiver_qn.as_ref().map(|_| node_text(node, source).to_string()));
            if let Some(full_name) = lexical {
                let rust_rooted = self.config.imports.resolution == "rust"
                    && (full_name.starts_with("crate::")
                        || full_name.starts_with("self::")
                        || full_name.starts_with("super::"));
                if rust_rooted {
                    let mut owner = module_path.to_string();
                    let mut nested = Vec::new();
                    let mut scope = Some(current_scope);
                    while let Some(id) = scope {
                        let Some(index) = scope_index.get(&id) else { break };
                        let current = &scopes[*index];
                        if current.kind == ScopeKind::Module {
                            if let Some(name) = &current.owner_name { nested.push(name.clone()); }
                        }
                        scope = current.parent;
                    }
                    nested.reverse();
                    for name in nested {
                        if !owner.is_empty() { owner.push_str(&self.config.qualified_names.module_separator); }
                        owner.push_str(&name);
                    }
                    let crate_root = self.root_module_file.as_ref().map(|root| self.derive_module_path(
                        root, &self.config.qualified_names.module_separator,
                    ));
                    let mut target = canonical_import_module(
                        &full_name, &owner,
                        &self.config.qualified_names.module_separator,
                        &self.config.imports.resolution,
                        crate_root.as_deref(),
                        true,
                    );
                    if full_name.starts_with("crate::") {
                        let first = full_name.trim_start_matches("crate::").split("::").next();
                        let inline = first.is_some_and(|name| scopes.iter().any(|scope| {
                            scope.kind == ScopeKind::Module
                                && scope.owner_name.as_deref() == Some(name)
                        }));
                        if inline {
                            if let Some(root) = crate_root.as_deref() {
                                target = join_module_name(
                                    root, &target,
                                    &self.config.qualified_names.module_separator,
                                );
                            }
                        }
                    }
                    record_reference(full_name, Some((target, None)), None);
                    return;
                }
                let resolved = receiver_qn
                    .map(|qn| (qn, None))
                    .or_else(|| self.resolve_dotted_name_detail(
                        &full_name, node.start_byte(), module_path,
                        scopes, scope_index, imports, current_scope,
                    ));
                record_reference(full_name, resolved, None);
            }
        }

        // Recurse into children.
        if cursor.goto_first_child() {
            loop {
                let child = cursor.node();
                let next_scope = if is_scope_creator {
                    // Switch to new scope only for children that are truly "inside" or part of parameters.
                    // Most languages bind parameters in the function scope.
                    // The name itself is bound in the outer scope.
                    let name_field = self.config.symbols.name_field();
                    if node.child_by_field_name(name_field) == Some(child) {
                        current_scope
                    } else {
                        scope_for_children
                    }
                } else {
                    current_scope
                };

                // Check if this child is in an annotation context.
                // A child is an annotation if it is a field listed in
                // config.pattern_matching.annotation_fields on the parent.
                let child_in_annotation = in_annotation || {
                    let ann_fields = &self.config.pattern_matching.annotation_fields;
                    !ann_fields.is_empty() && ann_fields.iter().any(|f| {
                        node.child_by_field_name(f.as_str()) == Some(child)
                    })
                };

                self.walk_references(
                    cursor, file_path, source, module_path,
                    scopes, scope_index, imports, method_targets, next_scope, child_in_import,
                    child_in_annotation,
                    refs, qn_set,
                );
                if !cursor.goto_next_sibling() {
                    break;
                }
            }
            cursor.goto_parent();
        }
    }

    /// Classify a reference's kind based on its parent context.
    ///
    /// Uses config-driven node types so that call and definition detection
    /// works across Python, TypeScript, and Rust (rather than hardcoding
    /// Python-specific tree-sitter node names).
    fn classify_reference(&self, node: &tree_sitter::Node, in_import: bool) -> ReferenceKind {
        if in_import {
            return ReferenceKind::Import;
        }

        let call_node = self.config.pattern_matching.call.as_str();
        if let Some(parent) = node.parent() {
            let pk = parent.kind();

            // ── Call target: direct function call ─────────────────────
            if pk == call_node || pk == "call" || pk == "call_expression" {
                if let Some(func) = parent.child_by_field_name("function") {
                    if func.id() == node.id() {
                        return ReferenceKind::Call;
                    }
                } else {
                    // Grammars without a "function" field: the first named
                    // child that isn't the args list is the callee.
                    if let Some(first) = parent.named_child(0) {
                        if first.id() == node.id() {
                            return ReferenceKind::Call;
                        }
                    }
                }
            }

            // The aggregate attribute node is classified as the call target;
            // its receiver child remains a read, never a second call.
            // ── Definition nodes (config-driven via cfg.definition_nodes) ──
            let def_nodes = &self.config.cfg.definition_nodes;
            if def_nodes.iter().any(|dn| dn == pk) {
                if let Some(name) = parent.child_by_field_name("name") {
                    if name.id() == node.id() {
                        return ReferenceKind::Definition;
                    }
                }
            }
        }
        if self.is_write_context(node) {
            ReferenceKind::Write
        } else {
            ReferenceKind::Read
        }
    }

    /// Check if a node is in a write (assignment) context.
    fn is_write_context(&self, node: &tree_sitter::Node) -> bool {
        let mut current = *node;
        let mut in_parameter = false;
        
        while let Some(parent) = current.parent() {
            let pk = parent.kind();

            if parent.child_by_field_name(&self.config.bindings.parameters.single_parameter_field) == Some(current) {
                in_parameter = true;
                break;
            }

            // Check if we are inside a parameter container
            let params_field = self.config.symbols.parameters_field();
            if pk == params_field || pk == "parameters" || pk == "lambda_parameters" || pk == "formal_parameters" {
                in_parameter = true;
                break;
            }

            // Check if any intermediate node is a parameter node
            if self.config.bindings.parameters.param_nodes.contains(&pk.to_string()) {
                 in_parameter = true;
                 break;
            }

            // Check configured binding rules
            let rules = [
                &self.config.bindings.assignment,
                &self.config.bindings.loop_rules,
                &self.config.bindings.context_manager,
                &self.config.bindings.exception,
                &self.config.bindings.walrus,
            ];

            for rule_list in rules {
                if let Some(rule) = rule_list.iter().find(|r| r.node == pk) {
                    if let Some(target) = parent.child_by_field_name(&rule.target) {
                        if target.byte_range().contains(&node.start_byte()) {
                            return true;
                        }
                    } else {
                        // Fallback: check if node is inside an as_pattern alias
                        // (handles with_clause and except_clause nesting)
                        let as_pattern_kind = &self.config.pattern_matching.as_pattern;
                        let aliases = Self::find_all_as_pattern_aliases(&parent, as_pattern_kind);
                        for alias in aliases {
                            if alias.byte_range().contains(&node.start_byte()) {
                                return true;
                            }
                        }
                    }
                    return false;
                }
            }

            match pk {
                "function_definition" | "class_definition" | "call" | "attribute" => {
                    // These are boundaries where we know it's not a general write context
                    return false;
                }
                _ => {
                    // Continue walking up
                }
            }
            current = parent;
        }

        if in_parameter {
            // In a parameter context, identifiers are usually definitions/writes
            // unless they are part of a type annotation or default value.
            // But for simple cases, returning true here is better than false.
            return true;
        }

        false
    }

    /// Collect a configured aggregate path from an attribute or scoped-name
    /// node (e.g. `os.path.join` or `utils::compute`).
    fn collect_dotted_name(&self, node: &tree_sitter::Node, source: &[u8]) -> Option<String> {
        let cfg = &self.config.pattern_matching;
        let (root_field, leaf_field, separator) = if node.kind() == cfg.attribute {
            (&cfg.object_field, &cfg.attr_field, ".")
        } else if node.kind() == cfg.scoped_identifier {
            (&cfg.path_field, &cfg.name_field, cfg.separator.as_str())
        } else {
            return None;
        };
        let leaf = node.child_by_field_name(leaf_field)?;
        let root = node.child_by_field_name(root_field)?;
        let root_text = if root.kind() == cfg.attribute || root.kind() == cfg.scoped_identifier {
            self.collect_dotted_name(&root, source)?
        } else if root.kind() == cfg.identifier
            || cfg.extra_identifiers.iter().any(|kind| kind == root.kind())
            || (!cfg.self_receiver_node.is_empty() && root.kind() == cfg.self_receiver_node)
            || cfg.qualified_root_nodes.iter().any(|kind| kind == root.kind())
        {
            node_text(root, source).to_string()
        } else {
            return None;
        };
        Some(format!("{root_text}{separator}{}", node_text(leaf, source)))
    }

    fn visible_scope_ids<'a>(
        &'a self, start: ScopeId, scopes: &'a [Scope], scope_index: &'a HashMap<ScopeId, usize>,
    ) -> impl Iterator<Item = ScopeId> + 'a {
        let mut current = Some(start);
        std::iter::from_fn(move || {
            while let Some(id) = current {
                let scope = &scopes[*scope_index.get(&id)?];
                current = scope.parent;
                if id != start {
                    if let Some(rule) = self.config.scoping.rules.get(&scope.kind) {
                        if rule.is_closure_boundary && !rule.names_visible_to_inner {
                            if rule.continue_outer_lookup { continue; }
                            current = None;
                            return None;
                        }
                    }
                }
                return Some(id);
            }
            None
        })
    }

    /// Resolve an import through the same lexical boundaries as local names.
    fn visible_import<'a>(
        &self,
        name: &str,
        byte_offset: usize,
        scope_id: ScopeId,
        scopes: &[Scope],
        scope_index: &HashMap<ScopeId, usize>,
        imports: &'a [ScopedImportBinding],
    ) -> Option<&'a ScopedImportBinding> {
        let ancestors: Vec<_> = self.visible_scope_ids(scope_id, scopes, scope_index).collect();
        imports
            .iter()
            .filter(|import| {
                import.binding.local_name == name
                    && import.byte_offset <= byte_offset
                    && ancestors.contains(&import.scope_id)
            })
            .max_by_key(|import| {
                let distance = ancestors
                    .iter()
                    .position(|scope| *scope == import.scope_id)
                    .unwrap_or(usize::MAX);
                (Reverse(distance), import.byte_offset)
            })
    }

    fn resolve_identifier_detail(
        &self,
        name: &str,
        byte_offset: usize,
        module_path: &str,
        scopes: &[Scope],
        scope_index: &HashMap<ScopeId, usize>,
        imports: &[ScopedImportBinding],
        scope_id: ScopeId,
    ) -> Option<(String, Option<String>)> {
        // 1. Look up in scope tree (innermost first)
        if let Some(qn) = self.resolve_in_scope_chain(
            name, scope_id, module_path, scopes, scope_index,
        ) {
            return Some((qn, None));
        }

        // 2. Check imports
        if let Some(scoped) = self.visible_import(
            name, byte_offset, scope_id, scopes, scope_index, imports,
        ) {
            let imp = &scoped.binding;
            if imp.is_star && imp.local_name == "*" {
                return None; // Can't resolve star imports
            }
            let qn = if imp.is_star {
                imp.module_path.clone()
            } else if let Some(ref imported_name) = imp.imported_name {
                // `from foo import bar` → foo.bar
                join_module_name(
                    &imp.module_path, imported_name,
                    &self.config.qualified_names.module_separator,
                )
            } else {
                // `import foo` → foo
                imp.module_path.clone()
            };
            return Some((qn, Some(scoped.binding_id.clone())));
        }

        // 3. Builtins (common ones)
        if self.config.builtins.names.iter().any(|b| b == name) {
            return Some((format!("builtins.{}", name), None));
        }

        None
    }

    /// Resolve a dotted name (e.g., "os.path.join") to its qualified name.
    fn resolve_dotted_name_detail(
        &self,
        dotted: &str,
        _byte_offset: usize,
        module_path: &str,
        scopes: &[Scope],
        scope_index: &HashMap<ScopeId, usize>,
        imports: &[ScopedImportBinding],
        scope_id: ScopeId,
    ) -> Option<(String, Option<String>)> {
        let configured_separator = self.config.pattern_matching.separator.as_str();
        let separator = if !configured_separator.is_empty() && dotted.contains(configured_separator) {
            configured_separator
        } else {
            "."
        };
        let parts: Vec<&str> = dotted.splitn(2, separator).collect();
        if parts.len() < 2 {
            return self.resolve_identifier_detail(
                dotted, _byte_offset, module_path, scopes, scope_index, imports, scope_id,
            );
        }
        let root = parts[0];
        let rest = parts[1];
        let output_separator = &self.config.qualified_names.module_separator;

        // A local root shadows any outer import of the same spelling.
        if let Some(root_qn) = self.resolve_in_scope_chain(
            root, scope_id, module_path, scopes, scope_index,
        ) {
            return Some((format!("{}{}{}", root_qn, output_separator, rest), None));
        }

        // Check imports for root
        if let Some(scoped) = self.visible_import(
            root, _byte_offset, scope_id, scopes, scope_index, imports,
        ) {
            let imp = &scoped.binding;
            if imp.is_star && imp.local_name == "*" {
                return None;
            }
            let qn = if imp.is_star {
                format!("{}{}{}", imp.module_path, output_separator, rest)
            } else if let Some(ref imported_name) = imp.imported_name {
                // `from foo import bar` + `bar.baz` → `foo.bar.baz`
                format!("{}{}{}{}{}", imp.module_path, output_separator, imported_name, output_separator, rest)
            } else {
                // `import os` + `os.path.join` → `os.path.join`
                format!("{}{}{}", imp.module_path, output_separator, rest)
            };
            return Some((qn, Some(scoped.binding_id.clone())));
        }

        None
    }

    /// Resolve a method call only when the receiver's nominal type is explicit
    /// in syntax. This intentionally does not guess from a method's short name.
    pub(crate) fn resolve_receiver_method(
        &self,
        node: &tree_sitter::Node,
        source: &[u8],
        module_path: &str,
        scopes: &[Scope],
        scope_index: &HashMap<ScopeId, usize>,
        imports: &[ScopedImportBinding],
        method_targets: &MethodTargets,
        scope_id: ScopeId,
    ) -> Option<String> {
        let cfg = &self.config.pattern_matching;
        if method_targets.is_empty() || cfg.attribute.is_empty() || cfg.attr_field.is_empty() { return None; }
        let receiver = node.child_by_field_name(&cfg.object_field)?;
        let method = node.child_by_field_name(&cfg.attr_field)?;
        let method_name = node_text(method, source);

        let owner_qn = if !cfg.self_receiver_node.is_empty()
            && receiver.kind() == cfg.self_receiver_node
        {
            let mut current = Some(scope_id);
            let mut found = None;
            while let Some(sid) = current {
                let candidate = &scopes[*scope_index.get(&sid)?];
                if candidate.kind == ScopeKind::Class {
                    let owner = candidate.owner_name.as_ref()?;
                    let parent = candidate.parent?;
                    found = Some(self.compute_qn_str(scopes, scope_index, module_path, parent, owner));
                    break;
                }
                // A nested function may have a different implicit receiver.
                if !self.config.cfg.implicit_receiver.is_empty()
                    && candidate.kind == ScopeKind::Function
                    && scopes[*scope_index.get(&candidate.parent?)?].kind != ScopeKind::Class
                {
                    return None;
                }
                current = candidate.parent;
            }
            found?
        } else {
            let receiver_name = node_text(receiver, source);
            let mut current = Some(scope_id);
            let mut nominal = None;
            while let Some(sid) = current {
                let scope = &scopes[*scope_index.get(&sid)?];
                if let Some(binding) = scope.bindings.get(receiver_name) {
                    if binding.byte_offset <= node.start_byte() {
                        nominal = binding.receiver_type_rebindings.iter()
                            .filter(|(offset, _)| *offset <= node.start_byte())
                            .max_by_key(|(offset, _)| *offset)
                            .map(|(_, ty)| ty.clone())
                            .unwrap_or_else(|| binding.receiver_type.clone());
                        break;
                    }
                }
                current = scope.parent;
            }
            let nominal = nominal.or_else(|| {
                // A direct constructor call has no intervening local binding.
                if self.config.symbols.receiver_constructor_node() == Some(receiver.kind()) {
                    self.receiver_type_from_constructor(&receiver, source)
                } else {
                    None
                }
            })?;
            // Generic parameters and unexpanded aliases are type bindings,
            // not evidence for a same-named concrete type in an outer scope.
            let mut current = Some(scope_id);
            while let Some(sid) = current {
                let scope = &scopes[*scope_index.get(&sid)?];
                if scope.opaque_types.contains(&nominal) { return None; }
                if let Some(binding) = scope.bindings.get(&nominal) {
                    if binding.kind != BindingKind::ClassDef { return None; }
                    break;
                }
                current = scope.parent;
            }
            self.resolve_identifier_detail(&nominal, node.start_byte(), module_path,
                scopes, scope_index, imports, scope_id)?.0
        };

        method_targets.get(&(owner_qn, method_name.to_string())).cloned().flatten()
    }

    fn receiver_type_from_type_node(&self, node: &tree_sitter::Node, source: &[u8]) -> Option<String> {
        let cfg = &self.config.symbols;
        if cfg.receiver_type_node() == Some(node.kind()) {
            return Some(node_text(*node, source).to_string());
        }
        if cfg.receiver_type_wrapper_node() == Some(node.kind()) {
            let inner = match cfg.receiver_type_wrapper_field() {
                "" if node.named_child_count() == 1 => node.named_child(0)?,
                field => node.child_by_field_name(field)?,
            };
            if cfg.receiver_type_node() == Some(inner.kind()) {
                return Some(node_text(inner, source).to_string());
            }
        }
        None
    }

    fn receiver_type_from_constructor(&self, node: &tree_sitter::Node, source: &[u8]) -> Option<String> {
        let cfg = &self.config.symbols;
        if cfg.receiver_unit_constructor_node.as_deref() == Some(node.kind()) {
            return Some(node_text(*node, source).to_string());
        }
        if cfg.receiver_constructor_node() != Some(node.kind()) { return None; }
        let name = node.child_by_field_name(cfg.receiver_constructor_name_field())?;
        if cfg.receiver_type_node() != Some(name.kind())
            && self.config.pattern_matching.identifier != name.kind() { return None; }
        Some(node_text(name, source).to_string())
    }

    /// Rebindings are ordered by byte offset, not by control flow. A value
    /// assigned on only one path must invalidate the previous type without
    /// asserting the new type on all other paths.
    fn conditional_binding(&self, node: tree_sitter::Node) -> bool {
        let cfg = &self.config.cfg;
        let mut ancestor = node.parent();
        while let Some(parent) = ancestor {
            let kind = parent.kind();
            if self.config.scoping.scope_creators.iter().any(|s| s.node_type == kind) {
                break;
            }
            if [&cfg.if_nodes, &cfg.for_nodes, &cfg.c_style_for_nodes, &cfg.while_nodes,
                &cfg.loop_nodes, &cfg.try_nodes, &cfg.match_nodes]
                .iter().any(|nodes| nodes.iter().any(|n| n == kind))
            {
                return true;
            }
            ancestor = parent.parent();
        }
        false
    }

    /// Walk up the scope chain to resolve a name, respecting closure boundaries.
    fn resolve_in_scope_chain(
        &self,
        name: &str,
        start_scope: ScopeId,
        module_path: &str,
        scopes: &[Scope],
        scope_index: &HashMap<ScopeId, usize>,
    ) -> Option<String> {
        for sid in self.visible_scope_ids(start_scope, scopes, scope_index) {
            let idx = *scope_index.get(&sid)?;
            let scope = &scopes[idx];

            if let Some(binding) = scope.bindings.get(name) {
                // Found the binding. Compute QN based on binding kind.
                match binding.kind {
                    BindingKind::Import => {
                        // Import bindings are handled separately
                        return None;
                    }
                    BindingKind::FunctionDef | BindingKind::ClassDef => {
                        // Compute QN from the scope chain
                        return Some(self.compute_qn_str(
                            scopes, scope_index, module_path, sid, name,
                        ));
                    }
                    _ => {
                        // Local variable — compute QN if at module level
                        if scope.kind == ScopeKind::Module {
                            return Some(join_module_name(
                                module_path, name,
                                &self.config.qualified_names.module_separator,
                            ));
                        }
                        // Local variables in functions get <locals> QN
                        return Some(self.compute_qn_str(
                            scopes, scope_index, module_path, sid, name,
                        ));
                    }
                }
            }

        }
        None
    }

    /// Compute a QN string from a scope chain + name (without creating QualifiedName).
    fn compute_qn_str(
        &self,
        scopes: &[Scope],
        scope_index: &HashMap<ScopeId, usize>,
        module_path: &str,
        scope_id: ScopeId,
        name: &str,
    ) -> String {
        let mut parts = Vec::new();
        parts.push(name.to_string());
        let mut current = Some(scope_id);
        let sep = &self.config.qualified_names.module_separator;

        while let Some(sid) = current {
            let idx = match scope_index.get(&sid) {
                Some(&i) => i,
                None => break,
            };
            let scope = &scopes[idx];

            match scope.kind {
                ScopeKind::Module => {
                    if scope.parent.is_none() {
                        if !module_path.is_empty() {
                            parts.push(module_path.to_string());
                        }
                        break;
                    }
                    if let Some(owner) = &scope.owner_name {
                        parts.push(owner.clone());
                    }
                }
                ScopeKind::Function if self.config.qualified_names.nested_function_prefix => {
                    if let Some(parent_id) = scope.parent {
                        if let Some(&pidx) = scope_index.get(&parent_id) {
                            let parent = &scopes[pidx];
                            parts.push(find_scope_name(parent, scope, BindingKind::FunctionDef)
                                .map(str::to_owned)
                                .unwrap_or_else(|| format!("<anonymous@{}>", scope.start_byte)));
                        }
                    }
                }
                ScopeKind::Class if self.config.qualified_names.class_member_prefix => {
                    if let Some(owner) = &scope.owner_name {
                        parts.push(owner.clone());
                        current = scope.parent;
                        continue;
                    }
                    if let Some(parent_id) = scope.parent {
                        if let Some(&pidx) = scope_index.get(&parent_id) {
                            let parent = &scopes[pidx];
                            if let Some(bname) = find_scope_name(parent, scope, BindingKind::ClassDef) {
                                parts.push(bname.to_string());
                            }
                        }
                    }
                }
                _ => {}
            }
            current = scope.parent;
        }

        parts.reverse();
        parts.join(sep)
    }

    /// Recursively walk tree-sitter nodes to build scope tree and collect
    /// bindings and imports.
    fn walk_node(
        &self,
        cursor: &mut tree_sitter::TreeCursor,
        current_scope: ScopeId,
        ctx: &mut BuildContext,
    ) {
        let node = cursor.node();
        let node_kind = node.kind();

        // Check if this node creates a new scope
        let scope_for_children =
            if let Some(creator) = self.config.scoping.scope_creators.iter().find(|c| c.node_type == node_kind) {
                if creator.kind == ScopeKind::Module && node.parent().is_none() {
                    current_scope
                } else {
                    let scope_id = ctx.alloc_scope_id();
                    let is_member_container = self.config.symbols.member_container_node()
                        .map_or(false, |kind| kind == node_kind);
                    let owner_name = if is_member_container {
                        self.config.symbols.member_container_owner(node)
                            .map(|owner| ctx.text(owner).to_string())
                    } else if matches!(creator.kind, ScopeKind::Module | ScopeKind::Class) {
                        node.child_by_field_name(self.config.symbols.name_field())
                            .map(|owner| ctx.text(owner).to_string())
                    } else {
                        None
                    };
                    ctx.push_scope(Scope {
                        id: scope_id,
                        kind: creator.kind,
                        parent: Some(current_scope),
                        start_byte: node.start_byte(),
                        end_byte: node.end_byte(),
                        start_line: node.start_position().row,
                        end_line: node.end_position().row,
                        bindings: HashMap::new(),
                        owner_name,
                        is_member_container,
                        opaque_types: Default::default(),
                    });

                    // Function/class names are bound in the ENCLOSING scope
                    if (creator.kind == ScopeKind::Function || creator.kind == ScopeKind::Class)
                        && !is_member_container
                        && !ctx.scope(current_scope).map_or(false, |scope|
                            scope.is_member_container && scope.owner_name.is_none())
                    {
                        let name_field = self.config.symbols.name_field();
                        let name_node = node.child_by_field_name(name_field);

                        if let Some(name_node) = name_node {
                            let name = ctx.text(name_node).to_string();
                            let mut signature = None;
                            let mut returns = None;

                            // Detect async: look for "async" keyword
                            let is_async = {
                                let mut c = node.walk();
                                let mut found = false;
                                if c.goto_first_child() {
                                    loop {
                                        if c.node().kind() == "async" {
                                            found = true;
                                            break;
                                        }
                                        if !c.goto_next_sibling() {
                                            break;
                                        }
                                    }
                                }
                                found
                            };

                            if creator.kind == ScopeKind::Function {
                                let params_field = self.config.symbols.parameters_field();
                                let mut params_node = node.child_by_field_name(params_field);
                                // TS fallback
                                if params_node.is_none() {
                                    let mut cursor = node.walk();
                                    params_node = node.children(&mut cursor).find(|c| c.kind() == "formal_parameters");
                                }

                                if let Some(params) = params_node {
                                    signature = Some(ctx.text(params).to_string());
                                }
                                if let Some(ret) = node.child_by_field_name("return_type") {
                                    returns = Some(ctx.text(ret).trim_start_matches("->").trim().to_string());
                                    // Append return type to signature for consistency with old behavior
                                    if let Some(ref mut sig) = signature {
                                        sig.push_str(&format!(" -> {}", returns.as_ref().unwrap()));
                                    }
                                }
                            }

                            let binding = Binding {
                                name: name.clone(),
                                kind: if creator.kind == ScopeKind::Function {
                                    BindingKind::FunctionDef
                                } else {
                                    BindingKind::ClassDef
                                },
                                line: name_node.start_position().row,
                                column: name_node.start_position().column,
                                byte_offset: name_node.start_byte(),
                                signature,
                                type_annotation: None,
                                receiver_type: None,
                                receiver_type_rebindings: Vec::new(),
                                returns,
                                is_async,
                                created_scope: Some(scope_id),
                            };

                            ctx.add_binding(current_scope, binding);

                            let qn = self.compute_qn(&ctx.scopes, &ctx.scope_index, ctx.file_path, current_scope, &name);
                            let loc = Location {
                                file: ctx.file_path.to_path_buf(),
                                line: name_node.start_position().row,
                                column: name_node.start_position().column,
                                byte_offset: name_node.start_byte(),
                            };
                            ctx.definitions.push((qn, loc));
                        }
                    }

                    if creator.kind == ScopeKind::Function {
                        let params_field = self.config.symbols.parameters_field();
                        let mut params_node = node.child_by_field_name(params_field);
                        // TS fallback
                        if params_node.is_none() {
                            let mut cursor = node.walk();
                            params_node = node.children(&mut cursor).find(|c| c.kind() == "formal_parameters");
                        }

                        if let Some(params) = params_node {
                            self.collect_parameters(ctx, &params, scope_id);
                        } else if let Some(param) = node.child_by_field_name(
                            &self.config.bindings.parameters.single_parameter_field,
                        ) {
                            self.collect_binding_targets(ctx, &param, scope_id, BindingKind::Parameter, None, None);
                        }
                    }

                    scope_id
                }
            } else {
                current_scope
            };


        // Record unresolved type declarations once during scope construction.
        let cfg = &self.config.symbols;
        if let (Some(kind), Some(generics)) = (cfg.receiver_generic_parameter_node(),
            node.child_by_field_name(cfg.receiver_generic_parameters_field()))
        {
            let mut cursor = generics.walk();
            for parameter in generics.named_children(&mut cursor).filter(|n| n.kind() == kind) {
                if let Some(name) = parameter.child_by_field_name(cfg.name_field()) {
                    let name = ctx.text(name).to_string();
                    ctx.scope_mut(scope_for_children).unwrap().opaque_types.insert(name);
                }
            }
        }
        if cfg.receiver_type_alias_node() == Some(node_kind) {
            if let Some(name) = node.child_by_field_name(cfg.name_field()) {
                let name = ctx.text(name).to_string();
                ctx.scope_mut(scope_for_children).unwrap().opaque_types.insert(name);
            }
        }

        // Collect imports
        if node_kind == self.config.imports.import_statement
            || (!self.config.imports.import_from.is_empty()
                && node_kind == self.config.imports.import_from)
            || self.config.imports.fixed_modules.contains_key(node_kind)
        {
            self.collect_import(ctx, &node, scope_for_children);
        }

        // Collect assignments and other bindings
        let binding_rules = [
            (&self.config.bindings.assignment, BindingKind::Assignment),
            (&self.config.bindings.loop_rules, BindingKind::LoopVariable),
            (&self.config.bindings.context_manager, BindingKind::ContextManager),
            (&self.config.bindings.exception, BindingKind::ExceptionHandler),
            (&self.config.bindings.walrus, BindingKind::Walrus),
        ];

        for (rule_list, kind) in binding_rules {
            if let Some(rule) = rule_list.iter().find(|r| r.node == node_kind) {
                if let Some(target) = node.child_by_field_name(&rule.target) {
                    let type_annotation = node.child_by_field_name("type").map(|n| ctx.text(n).to_string());
                    let receiver_type = node.child_by_field_name("type")
                        .and_then(|ty| self.receiver_type_from_type_node(&ty, ctx.source))
                        .or_else(|| node.child_by_field_name("value").or_else(|| node.child_by_field_name("right"))
                            .and_then(|value| self.receiver_type_from_constructor(&value, ctx.source)))
                        .filter(|_| !self.conditional_binding(node));
                    self.collect_binding_targets(ctx, &target, scope_for_children, kind, type_annotation, receiver_type);
                } else {
                    // Fallback: collect all as_pattern aliases in nested structures.
                    // In tree-sitter-python, `with_clause` contains multiple `with_item`
                    // children each with an as_pattern, and `except_clause` has an
                    // as_pattern as its `value` field.
                    let as_pattern_kind = &self.config.pattern_matching.as_pattern;
                    let aliases = Self::find_all_as_pattern_aliases(&node, as_pattern_kind);
                    for alias in aliases {
                        self.collect_binding_targets(ctx, &alias, scope_for_children, kind, None, None);
                    }
                }
            }
        }

        // Collect global/nonlocal declarations
        if let Some(ref global_kw) = self.config.scoping.declarations.global_keyword {
            if node_kind == *global_kw {
                for_each_child_of_kind(&node, "identifier", |child| {
                    let name = ctx.text(child);
                    let binding = Binding {
                        name: name.to_string(),
                        kind: BindingKind::Global,
                        line: child.start_position().row,
                        column: child.start_position().column,
                        byte_offset: child.start_byte(),
                        signature: None,
                        type_annotation: None,
                        receiver_type: None,
                        receiver_type_rebindings: Vec::new(),
                        returns: None,
                        is_async: false,
                        created_scope: None,
                    };
                    ctx.add_binding(scope_for_children, binding);
                });
            }
        }
        if let Some(ref nonlocal_kw) = self.config.scoping.declarations.nonlocal_keyword {
            if node_kind == *nonlocal_kw {
                for_each_child_of_kind(&node, "identifier", |child| {
                    let name = ctx.text(child);
                    let binding = Binding {
                        name: name.to_string(),
                        kind: BindingKind::Nonlocal,
                        line: child.start_position().row,
                        column: child.start_position().column,
                        byte_offset: child.start_byte(),
                        signature: None,
                        type_annotation: None,
                        receiver_type: None,
                        receiver_type_rebindings: Vec::new(),
                        returns: None,
                        is_async: false,
                        created_scope: None,
                    };
                    ctx.add_binding(scope_for_children, binding);
                });
            }
        }

        // Recurse into children
        if cursor.goto_first_child() {
            loop {
                self.walk_node(cursor, scope_for_children, ctx);
                if !cursor.goto_next_sibling() {
                    break;
                }
            }
            cursor.goto_parent();
        }
    }

    /// Collect recursive binding targets (e.g., in a = (b, c)).
    fn collect_binding_targets(
        &self,
        ctx: &mut BuildContext,
        node: &tree_sitter::Node,
        scope_id: ScopeId,
        kind: BindingKind,
        type_annotation: Option<String>,
        receiver_type: Option<String>,
    ) {
        match node.kind() {
            "identifier" => {
                let name = ctx.text(*node).to_string();

                let binding = Binding {
                    name: name.clone(),
                    kind,
                    line: node.start_position().row,
                    column: node.start_position().column,
                    byte_offset: node.start_byte(),
                    signature: None,
                    type_annotation,
                    receiver_type,
                    receiver_type_rebindings: Vec::new(),
                    returns: None,
                    is_async: false,
                    created_scope: None,
                };
                
                let is_new = if let Some(scope) = ctx.scope(scope_id) {
                    !scope.bindings.contains_key(&binding.name)
                } else {
                    false
                };
                
                ctx.add_binding_if_absent(scope_id, binding);
                
                if is_new {
                    let qn = self.compute_qn(&ctx.scopes, &ctx.scope_index, ctx.file_path, scope_id, &name);
                    let loc = Location {
                        file: ctx.file_path.to_path_buf(),
                        line: node.start_position().row,
                        column: node.start_position().column,
                        byte_offset: node.start_byte(),
                    };
                    ctx.definitions.push((qn, loc));
                }
            }
            "pattern_list" | "tuple_pattern" | "list_pattern" | "list_splat_pattern"
            | "as_pattern" | "as_pattern_target" => {
                for_each_child(node, |child| {
                    let ck = child.kind();
                    if ck != "," && ck != "(" && ck != ")" && ck != "[" && ck != "]" && ck != "as" {
                        self.collect_binding_targets(ctx, &child, scope_id, kind, None, None);
                    }
                });
            }
            _ => {}
        }
    }

    /// Search a node and its descendants (up to depth 3) for all `as_pattern`
    /// nodes and return their `alias` fields.  This handles `with_clause` →
    /// `with_item` → `as_pattern` (possibly multiple items) and
    /// `except_clause` → `as_pattern` nesting in tree-sitter-python.
    fn find_all_as_pattern_aliases<'t>(
        node: &tree_sitter::Node<'t>,
        as_pattern_kind: &str,
    ) -> Vec<tree_sitter::Node<'t>> {
        let mut results = Vec::new();
        let mut stack: Vec<(tree_sitter::Node<'t>, usize)> = vec![(*node, 0)];
        while let Some((current, depth)) = stack.pop() {
            if current.kind() == as_pattern_kind {
                if let Some(alias) = current.child_by_field_name("alias") {
                    results.push(alias);
                }
                continue; // Don't recurse into as_pattern children
            }
            if depth < 3 {
                let mut cursor = current.walk();
                if cursor.goto_first_child() {
                    loop {
                        stack.push((cursor.node(), depth + 1));
                        if !cursor.goto_next_sibling() {
                            break;
                        }
                    }
                }
            }
        }
        results
    }

    /// Collect function parameters as bindings.
    fn collect_parameters(
        &self,
        ctx: &mut BuildContext,
        params_node: &tree_sitter::Node,
        scope_id: ScopeId,
    ) {
        let mut cursor = params_node.walk();
        if !cursor.goto_first_child() {
            return;
        }
        loop {
            let child = cursor.node();
            let ck = child.kind();

            if self.config.bindings.parameters.param_nodes.contains(&ck.to_string()) {
                let mut name_node = if ck == "identifier" {
                    Some(child)
                } else {
                    child.child_by_field_name(&self.config.bindings.parameters.name_field)
                };
                
                // Fallback for TS: required_parameter often has identifier as first named child without field
                if name_node.is_none() {
                    name_node = child.named_child(0);
                }

                if let Some(n) = name_node {
                    let name = ctx.text(n).to_string();
                    let receiver_type = child.child_by_field_name("type")
                        .and_then(|ty| self.receiver_type_from_type_node(&ty, ctx.source))
                        .or_else(|| {
                            if params_node.named_child(0) != Some(child)
                                || !self.config.cfg.receiver_names.contains(&name)
                                || params_node.parent()?.parent()?.kind() == self.config.symbols.decorated_node()
                            {
                                return None;
                            }
                            let owner = ctx.scope(ctx.scope(scope_id)?.parent?)?;
                            if owner.kind == ScopeKind::Class { owner.owner_name.clone() } else { None }
                        });
                    let binding = Binding {
                        name: name.clone(),
                        kind: BindingKind::Parameter,
                        line: n.start_position().row,
                        column: n.start_position().column,
                        byte_offset: n.start_byte(),
                        signature: None,
                        type_annotation: None,
                        receiver_type,
                        receiver_type_rebindings: Vec::new(),
                        returns: None,
                        is_async: false,
                        created_scope: None,
                    };
                    ctx.add_binding(scope_id, binding);

                    // Add to definitions so it appears in symbol index
                    let qn = self.compute_qn(&ctx.scopes, &ctx.scope_index, ctx.file_path, scope_id, &name);
                    let loc = Location {
                        file: ctx.file_path.to_path_buf(),
                        line: n.start_position().row,
                        column: n.start_position().column,
                        byte_offset: n.start_byte(),
                    };
                    ctx.definitions.push((qn, loc));
                }
            }

            if !cursor.goto_next_sibling() {
                break;
            }
        }
    }

    /// Collect imports from an import statement node.
    fn collect_import(
        &self,
        ctx: &mut BuildContext,
        node: &tree_sitter::Node,
        scope_id: ScopeId,
    ) {
        let imports = &self.config.imports;
        let node_kind = node.kind();
        let byte_offset = node.start_byte();
        let line = node.start_position().row + 1;

        // Is this a bare `import X` style (no "from")?
        let is_plain_import = node_kind == imports.import_statement
            && (imports.import_from.is_empty() || node_kind != imports.import_from);

        // Is this a `from X import Y` style?
        let is_from_import = (!imports.import_from.is_empty()
            && node_kind == imports.import_from)
            || imports.fixed_modules.contains_key(node_kind);

        if is_plain_import {
            for_each_child(node, |child| {
                let ck = child.kind();
                let is_aliased = imports.aliased_import.as_deref() == Some(ck);
                let is_dotted = imports.dotted_name.as_deref() == Some(ck);

                if !is_aliased && !is_dotted {
                    return;
                }

                let (local_name, module_path) = if is_aliased {
                    let name_node = child.child_by_field_name("name");
                    let alias_node = if !imports.alias_field.is_empty() {
                        child.child_by_field_name(&imports.alias_field)
                    } else {
                        None
                    };
                    match (name_node, alias_node) {
                        (Some(n), Some(a)) => (ctx.text(a).to_string(), ctx.text(n).to_string()),
                        (Some(n), None) => {
                            let text = ctx.text(n).to_string();
                            let local = text.split('.').next().unwrap_or(&text).to_string();
                            (local, text)
                        }
                        _ => return,
                    }
                } else {
                    let text = ctx.text(child).to_string();
                    let local = text.split('.').next().unwrap_or(&text).to_string();
                    (local, text)
                };

                let imported = ctx.add_import(scope_id, byte_offset, line, ImportBinding {
                    local_name,
                    module_path,
                    imported_name: None,
                    is_star: false,
                });
                // A plain dotted import loads the full module but binds its
                // root package; an explicit alias binds the full module.
                if !is_aliased {
                    imported.binding.module_path = imported.binding.local_name.clone();
                }
            });
        } else if is_from_import {
            let module_node = node
                .child_by_field_name(&imports.module_field)
                ;
            let module_path = imports.fixed_modules.get(node_kind).cloned()
                .or_else(|| module_node.map(|n| ctx.text(n).to_string()))
                .unwrap_or_default();
            let module_node_id = module_node.map(|node| node.id());

            let mut found_any = false;
            for_each_child(node, |child| {
                if module_node_id == Some(child.id()) {
                    return;
                }
                let ck = child.kind();
                let is_star = !imports.star_import.is_empty() && ck == imports.star_import;
                let is_aliased = imports.aliased_import.as_deref() == Some(ck);
                let is_plain_name = imports.dotted_name.as_deref() == Some(ck)
                    || imports.identifier.as_deref() == Some(ck);

                if is_star {
                    found_any = true;
                    ctx.add_import(scope_id, byte_offset, line, ImportBinding {
                        local_name: "*".to_string(),
                        module_path: module_path.clone(),
                        imported_name: None,
                        is_star: true,
                    });
                } else if is_plain_name {
                    found_any = true;
                    let name = ctx.text(child).to_string();
                    ctx.add_import(scope_id, byte_offset, line, ImportBinding {
                        local_name: name.clone(),
                        module_path: module_path.clone(),
                        imported_name: Some(name),
                        is_star: false,
                    });
                } else if is_aliased {
                    if let Some(name_node) = child.child_by_field_name("name") {
                        found_any = true;
                        let imported = ctx.text(name_node).to_string();
                        let local = if !imports.alias_field.is_empty() {
                            child
                                .child_by_field_name(&imports.alias_field)
                                .map(|a| ctx.text(a).to_string())
                                .unwrap_or_else(|| imported.clone())
                        } else {
                            imported.clone()
                        };
                        ctx.add_import(scope_id, byte_offset, line, ImportBinding {
                            local_name: local,
                            module_path: module_path.clone(),
                            imported_name: Some(imported),
                            is_star: false,
                        });
                    }
                }
            });

            // Fallback: if no imports were found at the top level (e.g.
            // TypeScript where specifiers are nested inside import_clause >
            // named_imports > import_specifier), recursively search for
            // identifier nodes inside the import tree.
            if !found_any && !module_path.is_empty() {
                let ident_kind = imports.identifier.as_deref().unwrap_or("identifier");
                Self::collect_nested_import_names(
                    node, ident_kind, &module_path, scope_id, byte_offset, line, ctx,
                );
            }
        }
    }

    /// Recursively search an import node tree for identifier children and
    /// register them as import bindings.  Used for languages like TypeScript
    /// where import specifiers are deeply nested:
    ///   `import_statement > import_clause > named_imports > import_specifier > identifier`
    fn collect_nested_import_names(
        node: &tree_sitter::Node,
        ident_kind: &str,
        module_path: &str,
        scope_id: ScopeId,
        byte_offset: usize,
        line: usize,
        ctx: &mut BuildContext,
    ) {
        let mut cursor = node.walk();
        if !cursor.goto_first_child() {
            return;
        }
        loop {
            let child = cursor.node();
            if child.kind() == "import_specifier" {
                let imported = child
                    .child_by_field_name("name")
                    .map(|name| ctx.text(name).to_string());
                if let Some(imported) = imported {
                    let local_name = child
                        .child_by_field_name("alias")
                        .map(|alias| ctx.text(alias).to_string())
                        .unwrap_or_else(|| imported.clone());
                    ctx.add_import(scope_id, byte_offset, line, ImportBinding {
                        local_name,
                        module_path: module_path.to_string(),
                        imported_name: Some(imported),
                        is_star: false,
                    });
                }
            } else if child.kind() == "namespace_import" {
                if let Some(name) = child.named_child(0) {
                    ctx.add_import(scope_id, byte_offset, line, ImportBinding {
                        local_name: ctx.text(name).to_string(),
                        module_path: module_path.to_string(),
                        imported_name: Some("*".to_string()),
                        is_star: true,
                    });
                }
            } else if child.kind() == ident_kind && node.kind() == "import_clause" {
                // Skip the source string literal
                let name = ctx.text(child).to_string();
                // Don't register if name looks like a module path string
                if !name.contains('/') && !name.contains('.') {
                    ctx.add_import(scope_id, byte_offset, line, ImportBinding {
                        local_name: name.clone(),
                        module_path: module_path.to_string(),
                        imported_name: Some("default".to_string()),
                        is_star: false,
                    });
                }
            } else {
                // Recurse into child
                Self::collect_nested_import_names(
                    &child, ident_kind, module_path, scope_id, byte_offset, line, ctx,
                );
            }
            if !cursor.goto_next_sibling() {
                break;
            }
        }
    }

    /// Collect structured import statements from a parsed tree.
    ///
    /// Unlike `collect_import` (which populates `ImportBinding`s for scope
    /// resolution), this returns a list of [`StructuredImport`]s that
    /// capture the full statement structure — module, imported names with
    /// aliases, byte ranges — so callers can split or retarget imports
    /// without re-parsing with a language-specific AST library.
    pub fn collect_structured_imports(
        &self,
        tree: &tree_sitter::Tree,
        source: &str,
    ) -> Vec<StructuredImport> {
        let source_bytes = source.as_bytes();
        let imports = &self.config.imports;
        let mut result = Vec::new();

        /// Extract imported names from the children of an import node.
        /// `skip_node_id` is the id of the module_name child to skip (for from-imports).
        fn extract_imported_names(
            node: &tree_sitter::Node,
            source: &[u8],
            imports: &ImportsSection,
            skip_node_id: Option<usize>,
        ) -> Vec<ImportedName> {
            let mut names = Vec::new();
            for_each_child(node, |child| {
                if skip_node_id == Some(child.id()) {
                    return;
                }
                let ck = child.kind();
                if !imports.star_import.is_empty() && ck == imports.star_import {
                    names.push(ImportedName {
                        name: "*".to_string(),
                        alias: None,
                        name_start_byte: child.start_byte(),
                        name_end_byte: child.end_byte(),
                        alias_range: None,
                    });
                } else if imports.identifier.as_deref() == Some(ck)
                    || imports.dotted_name.as_deref() == Some(ck)
                {
                    names.push(ImportedName {
                        name: node_text(child, source).to_string(),
                        alias: None,
                        name_start_byte: child.start_byte(),
                        name_end_byte: child.end_byte(),
                        alias_range: None,
                    });
                } else if imports.aliased_import.as_deref() == Some(ck) {
                    if let Some(name_node) = child.child_by_field_name("name") {
                        let imported = node_text(name_node, source).to_string();
                        let alias_node = if !imports.alias_field.is_empty() {
                            child.child_by_field_name(&imports.alias_field)
                        } else {
                            None
                        };
                        names.push(ImportedName {
                            name: imported,
                            alias: alias_node.map(|a| node_text(a, source).to_string()),
                            name_start_byte: name_node.start_byte(),
                            name_end_byte: name_node.end_byte(),
                            alias_range: alias_node.map(|a| (a.start_byte(), a.end_byte())),
                        });
                    }
                }
            });
            names
        }

        fn walk_for_imports(
            node: tree_sitter::Node,
            source: &[u8],
            imports: &ImportsSection,
            result: &mut Vec<StructuredImport>,
        ) {
            let nk = node.kind();

            if (!imports.import_from.is_empty() && nk == imports.import_from)
                || imports.fixed_modules.contains_key(nk)
            {
                let mod_node = node.child_by_field_name(&imports.module_field);
                let raw_module = imports.fixed_modules.get(nk).cloned()
                    .or_else(|| mod_node.map(|n| node_text(n, source).to_string()))
                    .unwrap_or_default();
                let mod_node_id = mod_node.map(|n| n.id());

                // Count leading dots for relative imports.  In some grammars
                // (e.g. Python) the dots are embedded in the module_name text
                // (e.g. ".helpers"); in others they may be separate child
                // nodes.  We check both.
                let mut level: usize = raw_module.chars().take_while(|ch| *ch == '.').count();
                if level == 0 {
                    let mut c = node.walk();
                    for child in node.children(&mut c) {
                        if child.kind() == "." || child.kind() == "import_prefix" {
                            let dots = node_text(child, source);
                            level += dots.chars().filter(|ch| *ch == '.').count();
                        }
                    }
                }
                let module = raw_module.trim_start_matches('.').to_string();

                let names = extract_imported_names(&node, source, imports, mod_node_id);

                result.push(StructuredImport {
                    module,
                    level,
                    names,
                    start_byte: node.start_byte(),
                    end_byte: node.end_byte(),
                    start_line: node.start_position().row,
                    end_line: node.end_position().row,
                    is_plain: false,
                });
                return;
            }

            if nk == imports.import_statement {
                let names = extract_imported_names(&node, source, imports, None);

                result.push(StructuredImport {
                    module: String::new(),
                    level: 0,
                    names,
                    start_byte: node.start_byte(),
                    end_byte: node.end_byte(),
                    start_line: node.start_position().row,
                    end_line: node.end_position().row,
                    is_plain: true,
                });
                return;
            }

            // Recurse into children to find nested import statements
            // (e.g. inside if TYPE_CHECKING blocks).
            let mut cursor = node.walk();
            if cursor.goto_first_child() {
                loop {
                    walk_for_imports(cursor.node(), source, imports, result);
                    if !cursor.goto_next_sibling() {
                        break;
                    }
                }
            }
        }

        walk_for_imports(tree.root_node(), source_bytes, imports, &mut result);
        result
    }

    /// Collect Rust `use` and `mod` declarations from a parsed tree.
    ///
    /// Returns a flat list of `(ImportBinding, line)` pairs representing every
    /// leaf import in the (possibly nested) use tree, plus `mod name;`
    /// declarations.  This is language-specific because Rust's
    /// `use_declaration` uses a recursive tree structure
    /// (`scoped_use_list`, `use_wildcard`, `use_as_clause`, …) that the
    /// generic `collect_import` path cannot handle.
    pub fn collect_rust_imports(
        &self,
        tree: &tree_sitter::Tree,
        source: &str,
    ) -> Vec<(ImportBinding, usize, usize)> {
        let source_bytes = source.as_bytes();
        let mut result = Vec::new();

        /// Extract the UTF-8 text of a node from the byte slice.
        fn node_text_str<'a>(node: tree_sitter::Node, src: &'a [u8]) -> &'a str {
            node.utf8_text(src).unwrap_or("")
        }

        /// Build a `::` path string from a node that is one of:
        /// - `identifier`
        /// - `scoped_identifier` (path :: name)
        /// - `crate` / `super` / `self` keywords
        fn node_to_path(node: tree_sitter::Node, src: &[u8]) -> String {
            match node.kind() {
                "identifier" | "type_identifier" | "crate" | "super" | "self" => {
                    node_text_str(node, src).to_string()
                }
                "scoped_identifier" => {
                    let path = node.child_by_field_name("path");
                    let name = node.child_by_field_name("name");
                    match (path, name) {
                        (Some(p), Some(n)) => {
                            format!("{}::{}", node_to_path(p, src), node_text_str(n, src))
                        }
                        (Some(p), None) => node_to_path(p, src),
                        (None, Some(n)) => node_text_str(n, src).to_string(),
                        (None, None) => node_text_str(node, src).to_string(),
                    }
                }
                _ => node_text_str(node, src).to_string(),
            }
        }

        /// Recursively expand a use-tree node into flat `ImportBinding`s.
        ///
        /// `prefix` is the accumulated `::` path up to this point.
        /// `line` is the 1-based line of the enclosing `use_declaration`.
        fn expand_use_tree(
            node: tree_sitter::Node,
            prefix: &str,
            src: &[u8],
            line: usize,
            byte_offset: usize,
            result: &mut Vec<(ImportBinding, usize, usize)>,
        ) {
            match node.kind() {
                // `use std::io;`  —  the argument is a scoped_identifier
                "scoped_identifier" => {
                    let full = node_to_path(node, src);
                    let joined = if prefix.is_empty() {
                        full.clone()
                    } else {
                        format!("{}::{}", prefix, full)
                    };
                    if let Some(sep) = joined.rfind("::") {
                        let module_path = joined[..sep].to_string();
                        let imported_name = joined[sep + 2..].to_string();
                        result.push((
                            ImportBinding {
                                local_name: imported_name.clone(),
                                module_path,
                                imported_name: Some(imported_name),
                                is_star: false,
                            },
                            line,
                            byte_offset,
                        ));
                    } else {
                        result.push((
                            ImportBinding {
                                local_name: joined.clone(),
                                module_path: joined.clone(),
                                imported_name: None,
                                is_star: false,
                            },
                            line,
                            byte_offset,
                        ));
                    }
                }

                // `use io;`  —  bare identifier or Rust path keyword
                "identifier" | "type_identifier" | "crate" | "super" => {
                    let name = node_text_str(node, src).to_string();
                    let (module_path, imported_name, local_name) = if prefix.is_empty() {
                        (name.clone(), None, name.clone())
                    } else {
                        (prefix.to_string(), Some(name.clone()), name.clone())
                    };
                    result.push((
                        ImportBinding {
                            local_name,
                            module_path,
                            imported_name,
                            is_star: false,
                        },
                        line,
                        byte_offset,
                    ));
                }

                // `use std::io::*;`  —  wildcard
                // The `use_wildcard` node contains the path prefix as its first
                // named child (no dedicated "path" field in the grammar).
                "use_wildcard" => {
                    // Find the path prefix by looking at named children.
                    let mut cursor = node.walk();
                    let path_prefix = if cursor.goto_first_child() {
                        let mut path_str = String::new();
                        loop {
                            let child = cursor.node();
                            let ck = child.kind();
                            // Skip punctuation
                            if ck != "*" && ck != "::" && child.is_named() {
                                path_str = node_to_path(child, src);
                                break;
                            }
                            if !cursor.goto_next_sibling() {
                                break;
                            }
                        }
                        path_str
                    } else {
                        String::new()
                    };

                    let module_path = if !prefix.is_empty() && !path_prefix.is_empty() {
                        format!("{}::{}", prefix, path_prefix)
                    } else if !prefix.is_empty() {
                        prefix.to_string()
                    } else {
                        path_prefix
                    };

                    result.push((
                        ImportBinding {
                            local_name: "*".to_string(),
                            module_path,
                            imported_name: Some("*".to_string()),
                            is_star: true,
                        },
                        line,
                        byte_offset,
                    ));
                }

                // `use std::io as my_io;`
                "use_as_clause" => {
                    let path_node = node.child_by_field_name("path");
                    let alias_node = node.child_by_field_name("alias");
                    if let Some(path_n) = path_node {
                        let raw_path = node_to_path(path_n, src);
                        let full = if prefix.is_empty() {
                            raw_path.clone()
                        } else {
                            format!("{}::{}", prefix, raw_path)
                        };
                        let alias = alias_node.map(|a| node_text_str(a, src).to_string());
                        if let Some(sep) = full.rfind("::") {
                            let module_path = full[..sep].to_string();
                            let imported_name = full[sep + 2..].to_string();
                            let local_name = alias.clone().unwrap_or_else(|| imported_name.clone());
                            result.push((
                                ImportBinding {
                                    local_name,
                                    module_path,
                                    imported_name: Some(imported_name),
                                    is_star: false,
                                },
                                line,
                                byte_offset,
                            ));
                        } else {
                            let local_name = alias.clone().unwrap_or_else(|| full.clone());
                            result.push((
                                ImportBinding {
                                    local_name,
                                    module_path: full.clone(),
                                    imported_name: None,
                                    is_star: false,
                                },
                                line,
                                byte_offset,
                            ));
                        }
                    }
                }

                // `use std::{io, fmt};`  —  scoped use list
                "scoped_use_list" => {
                    let path_node = node.child_by_field_name("path");
                    let new_prefix = if let Some(p) = path_node {
                        let raw = node_to_path(p, src);
                        if prefix.is_empty() { raw } else { format!("{}::{}", prefix, raw) }
                    } else {
                        prefix.to_string()
                    };
                    if let Some(list_node) = node.child_by_field_name("list") {
                        expand_use_tree(list_node, &new_prefix, src, line, byte_offset, result);
                    }
                }

                // `{io, fmt::Display}`  —  the `use_list` node
                "use_list" => {
                    let mut cursor = node.walk();
                    if cursor.goto_first_child() {
                        loop {
                            let child = cursor.node();
                            let ck = child.kind();
                            // Skip punctuation tokens
                            if ck != "{" && ck != "}" && ck != "," {
                                if ck == "self" {
                                    // `use foo::{self, bar}` — the `self` item imports
                                    // the module itself. The module path is the prefix.
                                    if let Some(sep) = prefix.rfind("::") {
                                        let module_path = prefix[..sep].to_string();
                                        let imported_name = prefix[sep + 2..].to_string();
                                        result.push((
                                            ImportBinding {
                                                local_name: imported_name.clone(),
                                                module_path,
                                                imported_name: Some(imported_name),
                                                is_star: false,
                                            },
                                            line,
                                            byte_offset,
                                        ));
                                    } else if !prefix.is_empty() {
                                        result.push((
                                            ImportBinding {
                                                local_name: prefix.to_string(),
                                                module_path: prefix.to_string(),
                                                imported_name: None,
                                                is_star: false,
                                            },
                                            line,
                                            byte_offset,
                                        ));
                                    }
                                } else {
                                    expand_use_tree(child, prefix, src, line, byte_offset, result);
                                }
                            }
                            if !cursor.goto_next_sibling() {
                                break;
                            }
                        }
                    }
                }

                _ => {}
            }
        }

        // Walk the full tree so block-local bindings retain their lexical scope.
        fn walk_imports(
            node: tree_sitter::Node,
            src: &[u8],
            result: &mut Vec<(ImportBinding, usize, usize)>,
        ) {
            let nk = node.kind();

            if nk == "use_declaration" {
                let line = node.start_position().row + 1;
                // The `argument` field holds the use tree.
                if let Some(arg) = node.child_by_field_name("argument") {
                    expand_use_tree(arg, "", src, line, node.start_byte(), result);
                }
                return;
            }

            if nk == "mod_item" {
                // `mod name;`  —  only semicolon-terminated mod declarations.
                // Inline `mod name { ... }` create a new module scope; we skip those.
                // We detect semicolon-terminated mods by checking that there is no
                // `body` field.
                if node.child_by_field_name("body").is_none() {
                    if let Some(name_node) = node.child_by_field_name("name") {
                        let mod_name = node_text_str(name_node, src).to_string();
                        let line = node.start_position().row + 1;
                        result.push((
                            ImportBinding {
                                local_name: mod_name.clone(),
                                module_path: mod_name.clone(),
                                imported_name: None,
                                is_star: false,
                            },
                            line,
                            node.start_byte(),
                        ));
                    }
                }
                if node.child_by_field_name("body").is_none() {
                    return;
                }
            }

            // Recurse into lexical containers; scope assignment happens after
            // collection from the occurrence's source position.
            let mut cursor = node.walk();
            if cursor.goto_first_child() {
                loop {
                    walk_imports(cursor.node(), src, result);
                    if !cursor.goto_next_sibling() {
                        break;
                    }
                }
            }
        }

        walk_imports(tree.root_node(), source_bytes, &mut result);
        result
    }

    /// Collect all identifiers in a source file with their annotation context.
    ///
    /// Returns `(name, in_annotation)` for every identifier node that is not
    /// the attribute-field of an attribute access (i.e. the `b` in `a.b` is
    /// skipped, but `a` is included) and is not a language keyword.
    ///
    /// This is used to replace Python's `ast.walk()` for collecting all
    /// referenced names and classifying them as runtime vs annotation.
    pub fn collect_identifiers_with_annotation(
        &self,
        tree: &tree_sitter::Tree,
        source: &str,
    ) -> Vec<(String, bool)> {
        let source_bytes = source.as_bytes();
        let config = &self.config;
        let mut result = Vec::new();

        fn walk_idents(
            node: tree_sitter::Node,
            source: &[u8],
            config: &LanguageConfig,
            in_annotation: bool,
            result: &mut Vec<(String, bool)>,
        ) {
            let nk = node.kind();
            let ident_kind = &config.pattern_matching.identifier;
            let attr_kind = &config.pattern_matching.attribute;
            let attr_field = &config.pattern_matching.attr_field;

            if !ident_kind.is_empty() && nk == ident_kind {
                // Skip if this identifier is the attribute-name field of an
                // attribute access (e.g. `b` in `a.b`).
                let is_attr_name = node.parent().map_or(false, |p| {
                    !attr_kind.is_empty()
                        && p.kind() == attr_kind.as_str()
                        && p.child_by_field_name(attr_field)
                            .map_or(false, |f| f.id() == node.id())
                });

                // Skip if this identifier is the `name` field of a definition
                // node (function_definition, class_definition) — these are
                // binding sites, not references to imported names.
                let def_name_field = &config.bindings.definitions.name_field;
                let is_def_name = node.parent().map_or(false, |p| {
                    let pk = p.kind();
                    (pk == config.bindings.definitions.function_def
                        || config.symbols.is_function_node(pk)
                        || pk == config.bindings.definitions.class_def)
                        && p.child_by_field_name(def_name_field)
                            .map_or(false, |f| f.id() == node.id())
                });

                let name = node_text(node, source);
                let is_keyword = config.language.keywords.iter().any(|k| k == name);

                if !is_attr_name && !is_def_name && !is_keyword {
                    result.push((name.to_string(), in_annotation));
                }
            }

            // Recurse into children, updating annotation context.
            let mut cursor = node.walk();
            if cursor.goto_first_child() {
                loop {
                    let child = cursor.node();
                    let child_in_ann = in_annotation || {
                        let ann_fields = &config.pattern_matching.annotation_fields;
                        !ann_fields.is_empty()
                            && ann_fields.iter().any(|f| {
                                node.child_by_field_name(f.as_str())
                                    .map_or(false, |fnode| fnode.id() == child.id())
                            })
                    };
                    walk_idents(child, source, config, child_in_ann, result);
                    if !cursor.goto_next_sibling() {
                        break;
                    }
                }
            }
        }

        walk_idents(tree.root_node(), source_bytes, config, false, &mut result);
        result
    }

    /// Compute a qualified name for a binding in a given scope.
    fn compute_qn(
        &self,
        scopes: &[Scope],
        scope_index: &HashMap<ScopeId, usize>,
        file_path: &Path,
        scope_id: ScopeId,
        name: &str,
    ) -> QualifiedName {
        // Build parts in reverse order, then reverse once (avoids Vec::insert(0))
        let mut parts = Vec::new();
        parts.push(name.to_string());
        let mut current = Some(scope_id);
        let sep = &self.config.qualified_names.module_separator;

        while let Some(sid) = current {
            let idx = match scope_index.get(&sid) {
                Some(&i) => i,
                None => break,
            };
            let scope = &scopes[idx];

            match scope.kind {
                ScopeKind::Module => {
                    let module_path = self
                        .import_graph
                        .file_to_module
                        .get(file_path)
                        .cloned()
                        .unwrap_or_else(|| self.derive_module_path(file_path, sep));
                    parts.push(module_path);
                    break;
                }
                ScopeKind::Function if self.config.qualified_names.nested_function_prefix => {
                    if let Some(parent_id) = scope.parent {
                        if let Some(&pidx) = scope_index.get(&parent_id) {
                            let parent = &scopes[pidx];
                            parts.push(find_scope_name(parent, scope, BindingKind::FunctionDef)
                                .map(str::to_owned)
                                .unwrap_or_else(|| format!("<anonymous@{}>", scope.start_byte)));
                        }
                    }
                }
                ScopeKind::Class if self.config.qualified_names.class_member_prefix => {
                    if let Some(owner) = &scope.owner_name {
                        parts.push(owner.clone());
                        current = scope.parent;
                        continue;
                    }
                    if let Some(parent_id) = scope.parent {
                        if let Some(&pidx) = scope_index.get(&parent_id) {
                            let parent = &scopes[pidx];
                            if let Some(bname) = find_scope_name(parent, scope, BindingKind::ClassDef) {
                                parts.push(bname.to_string());
                            }
                        }
                    }
                }
                _ => {}
            }
            current = scope.parent;
        }

        parts.reverse();
        QualifiedName {
            name: parts.join(sep),
        }
    }

    /// Remove all QN index entries for a file using the reverse index (O(entries) not O(total)).
    fn remove_file_from_qn_index(&mut self, path: &Path) {
        if let Some(qns) = self.file_qns.remove(path) {
            for qn in qns {
                if let Some(locs) = self.qn_index.get_mut(&qn) {
                    locs.retain(|loc| loc.file != path);
                    if locs.is_empty() {
                        self.qn_index.remove(&qn);
                    }
                }
            }
        }
    }

    /// Find the scope created for a specific node in Pass 1.
    fn find_scope_at_node(&self, node: &tree_sitter::Node, scopes: &[Scope]) -> Option<ScopeId> {
        let start = node.start_byte();
        let end = node.end_byte();
        // Innermost scopes are towards the end of the vec
        for scope in scopes.iter().rev() {
            if scope.start_byte == start && scope.end_byte == end {
                return Some(scope.id);
            }
        }
        None
    }
}

// ---------------------------------------------------------------------------
// Tree-sitter traversal helpers
// ---------------------------------------------------------------------------

/// Iterate over direct children of a node, calling `f` for each.
fn for_each_child(node: &tree_sitter::Node, mut f: impl FnMut(tree_sitter::Node)) {
    let mut cursor = node.walk();
    if cursor.goto_first_child() {
        loop {
            f(cursor.node());
            if !cursor.goto_next_sibling() {
                break;
            }
        }
    }
}

/// Iterate over direct children of a node that match a specific kind.
fn for_each_child_of_kind(
    node: &tree_sitter::Node,
    kind: &str,
    mut f: impl FnMut(tree_sitter::Node),
) {
    for_each_child(node, |child| {
        if child.kind() == kind {
            f(child);
        }
    });
}

/// Find the binding name in `parent` that defines `scope` (by byte range overlap).
fn find_scope_name<'a>(parent: &'a Scope, scope: &Scope, expected_kind: BindingKind) -> Option<&'a str> {
    for (bname, binding) in &parent.bindings {
        if binding.kind == expected_kind
            && binding.byte_offset >= scope.start_byte
            && binding.byte_offset <= scope.end_byte
        {
            return Some(bname.as_str());
        }
    }
    None
}

// ---------------------------------------------------------------------------
// Utility functions
// ---------------------------------------------------------------------------



/// Compute a content hash for cache invalidation (single-pass FNV-1a variant).
fn content_hash(source: &str) -> [u8; 16] {
    let bytes = source.as_bytes();
    let mut h1: u64 = 0xcbf29ce484222325;
    let mut h2: u64 = 0x6c62272e07bb0142;
    for &b in bytes {
        h1 ^= b as u64;
        h1 = h1.wrapping_mul(0x100000001b3);
        h2 ^= b as u64;
        h2 = h2.wrapping_mul(0x100000001b3);
    }
    let mut hash = [0u8; 16];
    hash[0..8].copy_from_slice(&h1.to_le_bytes());
    hash[8..16].copy_from_slice(&h2.to_le_bytes());
    hash
}

/// Derive a module path from a file path relative to the project root.
fn derive_module_path(
    file_path: &Path,
    project_root: &Path,
    separator: &str,
    strategy: &str,
    extensions: &[String],
    infer_source_root: bool,
) -> String {
    let relative = file_path
        .strip_prefix(project_root)
        .unwrap_or(file_path);

    let parts: Vec<&str> = relative
        .components()
        .filter_map(|c| c.as_os_str().to_str())
        .collect();
    
    // Strategy-specific pre-processing
    let parts = match strategy {
        "python" if infer_source_root => {
            // Python: skip leading "src"
            parts.into_iter().skip_while(|&c| c == "src").collect()
        }
        _ => parts,
    };

    if strategy == "node" {
        return normalize_node_module(parts.join(separator), separator);
    }

    let mut parts = parts;

    // Strip file extension from last component
    if let Some(last) = parts.last_mut() {
        for ext in extensions {
            if let Some(stem) = last.strip_suffix(&format!(".{}", ext)) {
                *last = stem;
                break;
            }
        }
    }

    // Strategy-specific post-processing
    match strategy {
        "python" => {
             // Strip __init__ from end (package init files)
            if parts.last() == Some(&"__init__") {
                parts.pop();
            }
        }
        _ => {}
    }

    parts.join(separator)
}

// ---------------------------------------------------------------------------
// Language config loading
// ---------------------------------------------------------------------------

impl LanguageConfig {
    pub fn from_toml(toml_str: &str) -> Result<Self, String> {
        toml::from_str(toml_str).map_err(|e| e.to_string())
    }

    pub fn load_for_extension(ext: &str, project_root: &Path) -> Result<Self, String> {
        let builtin = known_config_for_ext(ext)
            .ok_or_else(|| format!("Unsupported extension: {ext}"))?;
        let config_path = project_root.join("languages").join(&builtin.language.name).join("config.toml");
        if config_path.exists() {
            let toml_str = std::fs::read_to_string(config_path).map_err(|e| e.to_string())?;
            return Self::from_toml(&toml_str);
        }
        Ok(builtin.clone())
    }

    pub fn python_default() -> Self {
        LanguageConfig {
            language: LanguageSection {
                compiler_references: false,
                reserved_bindings: None,
                allow_keyword_members: false,
                name: "python".to_string(),
                tree_sitter_grammar: "tree-sitter-python".to_string(),
                file_extensions: vec!["py".to_string(), "pyi".to_string()],
                keywords: vec!["True".to_string(), "False".to_string(), "None".to_string()],
            },
            scoping: ScopingSection {
                scope_creators: vec![
                    ScopeCreator { node_type: "module".to_string(), kind: ScopeKind::Module },
                    ScopeCreator { node_type: "function_definition".to_string(), kind: ScopeKind::Function },
                    ScopeCreator { node_type: "class_definition".to_string(), kind: ScopeKind::Class },
                    ScopeCreator { node_type: "lambda".to_string(), kind: ScopeKind::Function },
                    ScopeCreator { node_type: "list_comprehension".to_string(), kind: ScopeKind::Comprehension },
                    ScopeCreator { node_type: "set_comprehension".to_string(), kind: ScopeKind::Comprehension },
                    ScopeCreator { node_type: "dictionary_comprehension".to_string(), kind: ScopeKind::Comprehension },
                    ScopeCreator { node_type: "generator_expression".to_string(), kind: ScopeKind::Comprehension },
                ],
                rules: HashMap::from([
                    (ScopeKind::Module, ScopeRule { is_closure_boundary: false, names_visible_to_inner: true, continue_outer_lookup: false, scoped_children: None }),
                    (ScopeKind::Function, ScopeRule { is_closure_boundary: false, names_visible_to_inner: true, continue_outer_lookup: false, scoped_children: None }),
                    (ScopeKind::Class, ScopeRule { is_closure_boundary: true, names_visible_to_inner: false, continue_outer_lookup: true, scoped_children: None }),
                    (ScopeKind::Comprehension, ScopeRule { 
                        is_closure_boundary: false, 
                        names_visible_to_inner: true, 
                        continue_outer_lookup: false,
                        scoped_children: Some(vec!["for_in_clause.left".to_string()]) 
                    }),
                ]),
                declarations: DeclarationsSection {
                    global_keyword: Some("global_statement".to_string()),
                    nonlocal_keyword: Some("nonlocal_statement".to_string()),
                },
            },
            bindings: BindingsSection {
                assignment: vec![
                    AssignmentRule { node: "assignment".to_string(), target: "left".to_string() },
                    AssignmentRule { node: "augmented_assignment".to_string(), target: "left".to_string() },
                    AssignmentRule { node: "annotated_assignment".to_string(), target: "left".to_string() },
                ],
                loop_rules: vec![
                    AssignmentRule { node: "for_statement".to_string(), target: "left".to_string() },
                    AssignmentRule { node: "for_in_clause".to_string(), target: "left".to_string() },
                ],
                context_manager: vec![AssignmentRule { node: "with_clause".to_string(), target: "alias".to_string() }],
                exception: vec![AssignmentRule { node: "except_clause".to_string(), target: "name".to_string() }],
                parameters: ParametersSection {
                    single_parameter_field: String::new(),
                    param_nodes: vec![
                        "identifier".to_string(),
                        "default_parameter".to_string(),
                        "typed_parameter".to_string(),
                        "typed_default_parameter".to_string(),
                        "list_splat_pattern".to_string(),
                        "dictionary_splat_pattern".to_string(),
                    ],
                    name_field: "name".to_string(),
                },
                definitions: DefinitionsSection {
                    function_def: "function_definition".to_string(),
                    class_def: "class_definition".to_string(),
                    name_field: "name".to_string(),
                },
                walrus: vec![AssignmentRule { node: "named_expression".to_string(), target: "name".to_string() }],
            },
            imports: ImportsSection {
                import_statement: "import_statement".to_string(),
                import_from: "import_from_statement".to_string(),
                fixed_modules: HashMap::from([("future_import_statement".to_string(), "__future__".to_string())]),
                module_field: "module_name".to_string(),
                name_field: "name".to_string(),
                alias_field: "alias".to_string(),
                star_import: "wildcard_import".to_string(),
                resolution: "python".to_string(),
                dotted_name: Some("dotted_name".to_string()),
                aliased_import: Some("aliased_import".to_string()),
                identifier: Some("identifier".to_string()),
            },
            qualified_names: QualifiedNamesSection {
                module_separator: ".".to_string(),
                class_member_prefix: true,
                nested_function_prefix: true,
                locals_marker: "<locals>".to_string(),
            },
            exports: ExportsSection {
                all_variable: Some("__all__".to_string()),
                public_by_default: true,
                private_prefix: "_".to_string(),
                export_statement: None,
                visibility_node: None,
                dunder_is_public: true,
            },
            builtins: BuiltinsSection {
                names: vec![
                    "print", "len", "range", "int", "str", "float", "bool", "list",
                    "dict", "set", "tuple", "type", "isinstance", "issubclass",
                    "hasattr", "getattr", "setattr", "delattr", "property",
                    "staticmethod", "classmethod", "super", "object", "Exception",
                    "ValueError", "TypeError", "KeyError", "IndexError", "RuntimeError",
                    "AttributeError", "ImportError", "OSError", "IOError", "FileNotFoundError",
                    "NotImplementedError", "StopIteration", "GeneratorExit", "SystemExit",
                    "AssertionError", "NameError", "ZeroDivisionError", "OverflowError",
                    "abs", "all", "any", "bin", "bytes", "callable", "chr", "complex",
                    "dir", "divmod", "enumerate", "eval", "exec", "filter", "format",
                    "frozenset", "globals", "hash", "hex", "id", "input", "iter",
                    "map", "max", "min", "next", "oct", "open", "ord", "pow",
                    "repr", "reversed", "round", "slice", "sorted", "sum", "vars",
                    "zip", "breakpoint", "memoryview", "bytearray",
                    "__name__", "__file__", "__doc__", "__package__", "__spec__",
                    "__import__", "__build_class__",
                ].into_iter().map(String::from).collect(),
            },
            symbols: SymbolsSection::python_default(),
            pattern_matching: PatternMatchingSection {
                python_literals: true,
                concrete_syntax: false,
                fragment_contexts: Vec::new(),
                atomic_nodes: vec!["string_content".into(), "format_specifier".into()],
                external_terminator: String::new(),
                expression_prefix: String::new(),
                expression_field: String::new(),
                literal_patterns: Vec::new(),
                context_nodes: Vec::new(),
                function_def: "function_definition".to_string(),
                class_def: "class_definition".to_string(),
                decorated_def: "decorated_definition".to_string(),
                call: "call".to_string(),
                attribute: "attribute".to_string(),
                scoped_identifier: String::new(),
                path_field: String::new(),
                name_field: String::new(),
                separator: String::new(),
                self_receiver_node: String::new(),
                qualified_root_nodes: vec![],
                identifier: "identifier".to_string(),
                extra_identifiers: vec![],
                assignment: "assignment".to_string(),
                augmented_assignment: "augmented_assignment".to_string(),
                annotated_assignment: "annotated_assignment".to_string(),
                return_stmt: "return_statement".to_string(),
                if_stmt: "if_statement".to_string(),
                while_stmt: "while_statement".to_string(),
                for_stmt: "for_statement".to_string(),
                with_stmt: "with_statement".to_string(),
                try_stmt: "try_statement".to_string(),
                except_handler: "except_clause".to_string(),
                for_in_clause: "for_in_clause".to_string(),
                if_clause: "if_clause".to_string(),
                pair: "pair".to_string(),
                parenthesized_expression: "parenthesized_expression".to_string(),
                not_operator: "not_operator".to_string(),
                conditional_expression: "conditional_expression".to_string(),
                true_literal: "true".to_string(),
                false_literal: "false".to_string(),
                none_literal: "none".to_string(),
                as_pattern: "as_pattern".to_string(),
                import_stmt: "import_statement".to_string(),
                import_from_stmt: "import_from_statement".to_string(),
                assert_stmt: "assert_statement".to_string(),
                raise_stmt: "raise_statement".to_string(),
                delete_stmt: "delete_statement".to_string(),
                global_stmt: "global_statement".to_string(),
                nonlocal_stmt: "nonlocal_statement".to_string(),
                await_expr: "await".to_string(),
                yield_expr: "yield".to_string(),
                lambda: "lambda".to_string(),
                named_expr: "named_expression".to_string(),
                dict_comprehension: "dictionary_comprehension".to_string(),
                integer: "integer".to_string(),

                float: "float".to_string(),
                string: "string".to_string(),
                list: "list".to_string(),
                tuple: "tuple".to_string(),
                set: "set".to_string(),
                dict: "dictionary".to_string(),
                binary_operator: "binary_operator".to_string(),
                boolean_operator: "boolean_operator".to_string(),
                unary_operator: "unary_operator".to_string(),
                comparison_operator: "comparison_operator".to_string(),
                subscript: "subscript".to_string(),
                keyword_argument: "keyword_argument".to_string(),
                list_splat: "list_splat".to_string(),
                dictionary_splat: "dictionary_splat".to_string(),
                statement_nodes: vec![
                    "expression_statement".to_string(),
                    "return_statement".to_string(),
                    "if_statement".to_string(),
                    "for_statement".to_string(),
                    "while_statement".to_string(),
                    "try_statement".to_string(),
                    "with_statement".to_string(),
                    "function_definition".to_string(),
                    "class_definition".to_string(),
                    "decorated_definition".to_string(),
                    "assignment".to_string(),
                    "augmented_assignment".to_string(),
                    "import_statement".to_string(),
                    "import_from_statement".to_string(),
                    "assert_statement".to_string(),
                    "raise_statement".to_string(),
                    "delete_statement".to_string(),
                    "global_statement".to_string(),
                    "nonlocal_statement".to_string(),
                ],
                func_field: "function".to_string(),
                args_field: "arguments".to_string(),
                object_field: "object".to_string(),
                attr_field: "attribute".to_string(),
                left_field: "left".to_string(),
                right_field: "right".to_string(),
                operator_field: "operator".to_string(),
                annotation_field: "type".to_string(),
                annotation_fields: vec!["type".to_string(), "return_type".to_string()],
                value_field: "value".to_string(),
                condition_field: "condition".to_string(),
                target_field: "left".to_string(),
                iter_field: "right".to_string(),
                elt_field: "body".to_string(),
            },
            cfg: CfgSection {
                function_nodes: vec!["function_definition".to_string(), "async_function_definition".to_string()],
                decorated_node: "decorated_definition".to_string(),
                container_nodes: vec!["class_definition".to_string()],
                definition_nodes: vec![
                    "function_definition".to_string(), "async_function_definition".to_string(),
                    "class_definition".to_string(), "decorated_definition".to_string(),
                ],
                block_nodes: vec!["block".to_string(), "module".to_string()],
                if_nodes: vec!["if_statement".to_string()],
                if_style: "children".to_string(),
                elif_clause: "elif_clause".to_string(),
                else_clause: "else_clause".to_string(),
                for_nodes: vec!["for_statement".to_string()],
                for_variable_field: "left".to_string(),
                for_iterable_field: "right".to_string(),
                for_has_else: true,
                while_nodes: vec!["while_statement".to_string()],
                while_has_else: true,
                try_nodes: vec!["try_statement".to_string()],
                try_style: "children".to_string(),
                try_body_node: "block".to_string(),
                except_clauses: vec!["except_clause".to_string(), "except_group_clause".to_string()],
                try_else_clause: "else_clause".to_string(),
                try_finally_clause: "finally_clause".to_string(),
                with_nodes: vec!["with_statement".to_string()],
                match_nodes: vec!["match_statement".to_string()],
                match_subject_field: "subject".to_string(),
                case_clause: "case_clause".to_string(),
                case_body_node: "block".to_string(),
                return_nodes: vec!["return_statement".to_string()],
                throw_nodes: vec!["raise_statement".to_string()],
                break_nodes: vec!["break_statement".to_string()],
                continue_nodes: vec!["continue_statement".to_string()],
                assert_nodes: vec!["assert_statement".to_string()],
                condition_field: "condition".to_string(),
                consequence_field: "consequence".to_string(),
                body_field: "body".to_string(),
                expression_statement_node: "expression_statement".to_string(),
                identifier_node: "identifier".to_string(),
                skip_identifiers: vec!["True".to_string(), "False".to_string(), "None".to_string(), "self".to_string(), "cls".to_string()],
                receiver_names: vec!["self".to_string(), "cls".to_string()],
                parent_receiver: "super".to_string(),
                destructure_nodes: vec!["tuple".to_string(), "list".to_string(), "pattern_list".to_string(), "tuple_pattern".to_string()],
                attribute_access_nodes: vec!["subscript".to_string(), "attribute".to_string()],
                delete_nodes: vec!["delete_statement".to_string()],
                attribute_node: "attribute".to_string(),
                attribute_object_field: "object".to_string(),
                attribute_name_field: "attribute".to_string(),
                subscript_node: "subscript".to_string(),
                subscript_value_field: "value".to_string(),
                subscript_index_field: "subscript".to_string(),
                string_nodes: vec!["string".to_string()],
                def_use_rules: vec![
                    DefUseRule { node: "assignment".to_string(), target: "left".to_string(), value: "right".to_string() },
                    DefUseRule { node: "augmented_assignment".to_string(), target: "left".to_string(), value: "right".to_string() },
                ],
                ..Default::default()
            },
            duplicates: DuplicatesSection {
                extra_keywords: vec!["self".to_string(), "cls".to_string()],
                extra_candidate_nodes: vec!["decorated_definition".to_string()],
                comment_nodes: vec!["comment".to_string()],
                ignore_docstrings: true,
                argument_nodes: vec!["argument_list".to_string()],
                extra_label_fields: HashMap::from([(
                    "keyword_argument".to_string(),
                    "name".to_string(),
                )]),
            },
            trace: TraceConfigSection {
                keywords: vec![
                    "False", "None", "True", "and", "as", "assert", "async", "await",
                    "break", "class", "continue", "def", "del", "elif", "else",
                    "except", "finally", "for", "from", "global", "if", "import",
                    "in", "is", "lambda", "nonlocal", "not", "or", "pass", "raise",
                    "return", "try", "while", "with", "yield",
                ]
                .into_iter()
                .map(String::from)
                .collect(),
            },
        }
    }
}

impl ScopeResolver {
    /// Plan token edits for renaming `target` to `new_name` in `source` (already
    /// indexed at `path`), then verify re-resolving preserves bindings.
    pub fn rename_symbol_content_rs(
        &self,
        path: &Path,
        source: &str,
        target: &str,
        new_name: &str,
    ) -> Result<String, String> {
        let fs = self
            .file_scopes
            .get(path)
            .ok_or_else(|| "File is not indexed".to_string())?;
        let sep = &self.config.qualified_names.module_separator;
        let (owner, old_name) = target.rsplit_once(sep).unwrap_or(("", target));
        let new_target = if owner.is_empty() {
            new_name.to_string()
        } else {
            format!("{owner}{sep}{new_name}")
        };
        let mapped = |name: &str| {
            if name == target {
                new_target.clone()
            } else if let Some(rest) = name.strip_prefix(&format!("{target}{sep}")) {
                format!("{new_target}{sep}{rest}")
            } else {
                name.to_string()
            }
        };
        if target != new_target
            && fs.definitions.iter().any(|(qn, _)| qn.name == new_target)
            && fs.definitions.iter().any(|(qn, _)| qn.name == target)
        {
            return Err(format!("Rename would collide with {new_target}"));
        }
        let ext = path.extension().and_then(|e| e.to_str()).unwrap_or("");
        let tree = crate::pattern::parse_by_extension(source, ext)
            .ok_or_else(|| "Cannot parse rename source".to_string())?;
        let mut edits = Vec::new();
        for reference in &fs.references {
            if reference.qn.name != target {
                continue;
            }
            // Aggregate references end at their final name token. Never infer
            // token boundaries from a textual suffix (aliases can share it).
            let Some(token) = tree.root_node().descendant_for_byte_range(
                reference.end_byte.saturating_sub(1),
                reference.end_byte,
            ) else {
                continue;
            };
            if &source[token.start_byte()..token.end_byte()] != old_name {
                continue;
            }
            let replacement = if reference.kind == ReferenceKind::Reexport {
                format!("{new_name} as {old_name}")
            } else {
                new_name.to_string()
            };
            edits.push((token.start_byte(), token.end_byte(), replacement));
        }
        edits.sort();
        edits.dedup();
        let mut updated = source.to_string();
        for (start, end, replacement) in edits.iter().rev() {
            updated.replace_range(*start..*end, replacement);
        }
        if edits.is_empty() {
            return Ok(updated);
        }
        let mut resolver = ScopeResolver::new_with_module_root(
            self.config.clone(),
            self.project_root.clone(),
            self.module_root.clone(),
            self.root_module_file.clone(),
        );
        let updated_tree = crate::pattern::parse_by_extension(&updated, ext)
            .ok_or_else(|| "Cannot parse renamed source".to_string())?;
        resolver.index_file(path, &updated, &updated_tree);
        let after = &resolver.file_scopes[path];
        let references: std::collections::HashSet<_> = after
            .references
            .iter()
            .map(|r| (r.byte_offset, r.qn.name.as_str()))
            .collect();
        let mut shift = 0_isize;
        let shifts: Vec<_> = edits
            .iter()
            .map(|(start, end, replacement)| {
                shift += replacement.len() as isize - (end - start) as isize;
                (*end, shift)
            })
            .collect();
        for reference in &fs.references {
            let index = shifts.partition_point(|(end, _)| *end <= reference.byte_offset);
            let offset =
                reference.byte_offset as isize + if index == 0 { 0 } else { shifts[index - 1].1 };
            let expected = mapped(&reference.qn.name);
            if !references.contains(&(offset as usize, expected.as_str())) {
                return Err(format!(
                    "Rename would change binding at {}:{} ({})",
                    path.display(),
                    reference.line,
                    reference.lexical_qn,
                ));
            }
        }
        Ok(updated)
    }
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    fn parse(source: &str) -> tree_sitter::Tree {
        crate::pattern::parse_python(source).expect("parse failed")
    }

    #[test]
    fn test_basic_scope_building() {
        let source = r#"
x = 1

def foo(a, b):
    y = a + b
    return y

class Bar:
    z = 10
    def method(self):
        return self.z
"#;
        let tree = parse(source);
        let config = LanguageConfig::python_default();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/test.py");
        resolver.index_file(&path, source, &tree);

        let file_scope = resolver.file_scopes.get(&path).unwrap();

        // Should have scopes: module, foo, Bar, method
        assert!(
            file_scope.scopes.len() >= 4,
            "Expected at least 4 scopes, got {}",
            file_scope.scopes.len()
        );

        // Module scope should have bindings: x, foo, Bar
        let module_scope = &file_scope.scopes[0];
        assert_eq!(module_scope.kind, ScopeKind::Module);
        assert!(module_scope.bindings.contains_key("x"));
        assert!(module_scope.bindings.contains_key("foo"));
        assert!(module_scope.bindings.contains_key("Bar"));
    }

    #[test]
    fn test_function_parameters() {
        let source = "def greet(name, greeting='hello'):\n    return f'{greeting} {name}'\n";
        let tree = parse(source);
        let config = LanguageConfig::python_default();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/test.py");
        resolver.index_file(&path, source, &tree);

        let file_scope = resolver.file_scopes.get(&path).unwrap();
        let func_scope = file_scope
            .scopes
            .iter()
            .find(|s| s.kind == ScopeKind::Function)
            .expect("Should have a function scope");

        assert!(func_scope.bindings.contains_key("name"));
        assert!(func_scope.bindings.contains_key("greeting"));
    }

    #[test]
    fn test_import_collection() {
        let source = r#"
import os
import os.path as osp
from collections import OrderedDict
from typing import Optional, List
from . import sibling
"#;
        let tree = parse(source);
        let config = LanguageConfig::python_default();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/test.py");
        resolver.index_file(&path, source, &tree);

        let file_scope = resolver.file_scopes.get(&path).unwrap();

        assert!(file_scope.imports.contains_key("os"));
        assert!(file_scope.imports.contains_key("OrderedDict"));
        assert!(file_scope.imports.contains_key("Optional"));
        assert!(file_scope.imports.contains_key("List"));
    }

    #[test]
    fn test_class_scope() {
        let source = r#"
class MyClass:
    class_var = 42

    def method(self, x):
        return self.class_var + x
"#;
        let tree = parse(source);
        let config = LanguageConfig::python_default();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/test.py");
        resolver.index_file(&path, source, &tree);

        let file_scope = resolver.file_scopes.get(&path).unwrap();

        let class_scope = file_scope
            .scopes
            .iter()
            .find(|s| s.kind == ScopeKind::Class)
            .expect("Should have a class scope");

        let config = LanguageConfig::python_default();
        let rule = config.scoping.rules.get(&ScopeKind::Class).unwrap();
        assert!(rule.is_closure_boundary);
        assert!(!rule.names_visible_to_inner);
        assert!(rule.continue_outer_lookup);

        assert!(class_scope.bindings.contains_key("class_var"));
        assert!(class_scope.bindings.contains_key("method"));
    }

    #[test]
    fn test_nested_method_closure_sees_module_globals() {
        let source = r#"
def foo():
    return 1

class E:
    def method(self):
        def bar():
            return foo()
        return bar()
"#;
        let tree = parse(source);
        let config = LanguageConfig::python_default();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/test.py");
        resolver.index_file(&path, source, &tree);

        let file_scope = resolver.file_scopes.get(&path).unwrap();
        let call_refs: Vec<_> = file_scope.references.iter()
            .filter(|r| r.kind == super::ReferenceKind::Call)
            .map(|r| r.qn.name.clone())
            .collect();

        assert!(
            call_refs.iter().any(|qn| qn == "test.foo"),
            "nested method closure should resolve foo() to module global, got: {:?}",
            call_refs
        );
    }

    #[test]
    fn test_rust_impl_scope_uses_owner_without_fake_or_ambiguous_qns() {
        let source = r#"
struct Counter;
impl Counter { fn value(&self) -> i32 { 0 } }
trait A { fn reset(&self); }
trait B { fn reset(&self); }
impl A for Counter { fn reset(&self) {} }
impl B for Counter { fn reset(&self) {} }
"#;
        let tree = crate::pattern::parse_by_extension(source, "rs").unwrap();
        let config = config_for_ext("rs").clone();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/counter.rs");
        resolver.index_file(&path, source, &tree);

        let definitions: Vec<_> = resolver.file_scopes[&path]
            .definitions.iter().map(|(qn, _)| qn.name.as_str()).collect();
        assert!(definitions.contains(&"counter::Counter::value"), "{definitions:?}");
        assert_eq!(definitions.iter().filter(|qn| **qn == "counter::Counter").count(), 1);
        assert!(!definitions.iter().any(|qn| qn.ends_with("::reset")), "{definitions:?}");
    }

    #[test]
    fn test_rust_receiver_methods_require_syntax_known_matching_owner() {
        let source = r#"
struct A; struct B;
impl A { fn run(&self) { self.stop(); } fn stop(&self) {} }
impl B { fn run(&self) {} }
struct T; impl T { fn run(&self) {} }
fn entry(typed_a: &A, b: &B, unknown: impl Run, a: &A) {
    typed_a.run(); b.run(); unknown.run();
    let made = A {}; made.run();
    a.run();
    let a = B {};
    a.run();
    let borrowed: &A = typed_a; borrowed.run();
}
trait Run { fn run(&self); }
fn generic<T: Run>(item: T) { item.run(); let local: T = item; local.run(); }
fn aliases() { type T = B; let alias: T = B {}; alias.run(); }
fn sequential() {
    let changing = A {}; changing.run();
    let changing = B {}; changing.run();
}
"#;
        let tree = crate::pattern::parse_by_extension(source, "rs").unwrap();
        let config = config_for_ext("rs").clone();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/lib.rs");
        resolver.index_file(&path, source, &tree);
        let calls: Vec<_> = resolver.file_scopes[&path].references.iter()
            .filter(|r| r.kind == ReferenceKind::Call)
            .map(|r| (r.lexical_qn.as_str(), r.qn.name.as_str(), r.line))
            .collect();

        assert!(calls.iter().any(|(l, q, _)| (*l, *q) == ("self.stop", "lib::A::stop")), "{calls:?}");
        assert!(calls.iter().any(|(l, q, _)| (*l, *q) == ("typed_a.run", "lib::A::run")), "{calls:?}");
        assert!(calls.iter().any(|(l, q, _)| (*l, *q) == ("b.run", "lib::B::run")), "{calls:?}");
        assert!(calls.iter().any(|(l, q, _)| (*l, *q) == ("made.run", "lib::A::run")), "{calls:?}");
        assert!(calls.iter().any(|(l, q, _)| (*l, *q) == ("borrowed.run", "lib::A::run")), "{calls:?}");
        assert!(!calls.iter().any(|(lexical, qn, _)| *lexical == "unknown.run"
            && (*qn == "lib::A::run" || *qn == "lib::B::run")), "{calls:?}");
        assert!(!calls.iter().any(|(lexical, qn, _)| ["item.run", "local.run", "alias.run"].contains(lexical)
            && *qn == "lib::T::run"), "{calls:?}");
        assert!(calls.iter().any(|(l, q, line)| (*l, *q, *line) == ("a.run", "lib::A::run", 9)), "{calls:?}");
        assert!(calls.iter().any(|(l, q, line)| (*l, *q, *line) == ("a.run", "lib::B::run", 11)), "{calls:?}");
        assert_eq!(calls.iter().filter(|(l, _, _)| *l == "changing.run")
            .map(|(_, q, _)| *q).collect::<Vec<_>>(), vec!["lib::A::run", "lib::B::run"]);
    }

    #[test]
    fn test_qn_index() {
        let source = r#"
def top_level():
    pass

class MyClass:
    def method(self):
        pass
"#;
        let tree = parse(source);
        let config = LanguageConfig::python_default();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/src/mymod/example.py");
        resolver.index_file(&path, source, &tree);

        assert!(!resolver.qn_index.is_empty());

        let has_top_level = resolver.qn_index.keys().any(|k| k.contains("top_level"));
        assert!(has_top_level, "QN index missing 'top_level'");

        let has_class = resolver.qn_index.keys().any(|k| k.contains("MyClass"));
        assert!(has_class, "QN index missing 'MyClass'");
    }

    #[test]
    fn test_derive_module_path() {
        let project = PathBuf::from("/project");
        let path = project.join("src/thing.py");
        let explicit = ScopeResolver::new_with_module_root(
            LanguageConfig::python_default(), project.clone(), project.clone(), None,
        );
        assert_eq!(explicit.module_name_for_file(&path), "src.thing");
        assert_eq!(ScopeResolver::new(LanguageConfig::python_default(), project)
            .module_name_for_file(&path), "thing");
        let py_exts = vec!["py".to_string(), "pyi".to_string()];
        assert_eq!(
            derive_module_path(Path::new("/project/src/mypackage/module.py"), Path::new("/project"), ".", "python", &py_exts, true),
            "mypackage.module"
        );
        assert_eq!(
            derive_module_path(Path::new("/project/mypackage/__init__.py"), Path::new("/project"), ".", "python", &py_exts, true),
            "mypackage"
        );
        assert_eq!(
            derive_module_path(Path::new("/project/src/pkg/sub/file.py"), Path::new("/project"), ".", "python", &py_exts, true),
            "pkg.sub.file"
        );

        let ts_exts = vec!["ts".to_string(), "tsx".to_string(), "js".to_string()];
        assert_eq!(
            derive_module_path(Path::new("/project/src/components/Button.tsx"), Path::new("/project"), "/", "node", &ts_exts, true),
            "src/components/Button"
        );
        assert_eq!(
            derive_module_path(Path::new("/project/src/utils/index.ts"), Path::new("/project"), "/", "node", &ts_exts, true),
            "src/utils"
        );
    }

    #[test]
    fn test_incremental_reindex() {
        let source1 = "x = 1\n";
        let source2 = "x = 1\ny = 2\n";
        let tree1 = parse(source1);
        let tree2 = parse(source2);
        let config = LanguageConfig::python_default();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/test.py");

        resolver.index_file(&path, source1, &tree1);
        let hash1 = resolver.file_scopes.get(&path).unwrap().content_hash;

        resolver.index_file(&path, source1, &tree1);

        resolver.index_file(&path, source2, &tree2);
        let hash2 = resolver.file_scopes.get(&path).unwrap().content_hash;
        assert_ne!(hash1, hash2, "Hash should change with different content");
    }

    #[test]
    fn test_reference_collection() {
        let source = r#"
import os
from collections import OrderedDict

def foo(x):
    y = x + 1
    print(y)
    return os.path.join("/tmp", str(y))

class Bar:
    def method(self):
        d = OrderedDict()
        return d
"#;
        let tree = parse(source);
        let config = LanguageConfig::python_default();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/test.py");
        resolver.index_file(&path, source, &tree);

        let file_scope = resolver.file_scopes.get(&path).unwrap();

        // Should have references
        assert!(!file_scope.references.is_empty(), "Should have references");

        // Should have all_qnames
        assert!(!file_scope.all_qnames.is_empty(), "Should have QN strings");

        // Check that import-resolved QNs are present
        let qns: std::collections::HashSet<_> = file_scope.all_qnames.iter().cloned().collect();
        assert!(qns.iter().any(|q| q.contains("os")), "Should have os QN, got: {:?}", qns);
        assert!(qns.iter().any(|q| q.contains("collections.OrderedDict")),
            "Should have OrderedDict QN, got: {:?}", qns);

        // Check reference classification
        let call_refs: Vec<_> = file_scope.references.iter()
            .filter(|r| r.kind == super::ReferenceKind::Call)
            .collect();
        assert!(!call_refs.is_empty(), "Should have call references");

        // `print(y)` should be classified as a call
        let has_print_call = call_refs.iter().any(|r| r.qn.name.contains("print"));
        assert!(has_print_call, "Should have print() call, got: {:?}",
            call_refs.iter().map(|r| &r.qn.name).collect::<Vec<_>>());

        // Import refs should be classified as import
        let import_refs: Vec<_> = file_scope.references.iter()
            .filter(|r| r.kind == super::ReferenceKind::Import)
            .collect();
        assert!(!import_refs.is_empty(), "Should have import references");
    }

    #[test]
    fn test_type_annotation_and_no_locals() {
        let source = r#"
x: int = 1

def foo(a: str) -> bool:
    y: float = 2.0
    return True
"#;
        let tree = parse(source);
        let config = LanguageConfig::python_default();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/test.py");
        resolver.index_file(&path, source, &tree);

        let symbols = resolver.get_symbols(&path);
        
        // x should have type_annotation: int
        let x_sym = symbols.iter().find(|s| s.name.contains("x")).expect("Missing x");
        assert_eq!(x_sym.type_annotation, Some("int".to_string()));

        // y should have type_annotation: float
        let y_sym = symbols.iter().find(|s| s.name.contains("y")).expect("Missing y");
        assert_eq!(y_sym.type_annotation, Some("float".to_string()));
        
        // y's QN should not contain <locals>
        // It should be test.foo.y
        assert_eq!(y_sym.name, "test.foo.y");
        assert!(!y_sym.name.contains("<locals>"));
    }

    #[test]
    fn test_reference_classification() {
        let source = r#"
x = 10
y = x + 1
print(x)
x = 20
"#;
        let tree = parse(source);
        let config = LanguageConfig::python_default();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/test.py");
        resolver.index_file(&path, source, &tree);

        let file_scope = resolver.file_scopes.get(&path).unwrap();

        // Check we have write, read, and call references
        let ref_kinds: Vec<_> = file_scope.references.iter()
            .map(|r| (r.qn.name.clone(), r.kind))
            .collect();

        let has_write = ref_kinds.iter().any(|(_, k)| *k == super::ReferenceKind::Write);
        let has_read = ref_kinds.iter().any(|(_, k)| *k == super::ReferenceKind::Read);
        let has_call = ref_kinds.iter().any(|(_, k)| *k == super::ReferenceKind::Call);

        assert!(has_write, "Should have write references, got: {:?}", ref_kinds);
        assert!(has_read, "Should have read references, got: {:?}", ref_kinds);
        assert!(has_call, "Should have call references (print), got: {:?}", ref_kinds);
    }

    #[test]
    fn test_with_as_binding() {
        let source = r#"
def read_file():
    with open('f') as fh:
        data = fh.read()
    return data
"#;
        let tree = parse(source);
        let config = LanguageConfig::python_default();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/test.py");
        resolver.index_file(&path, source, &tree);

        let file_scope = resolver.file_scopes.get(&path).unwrap();
        let func_scope = file_scope.scopes.iter()
            .find(|s| s.kind == ScopeKind::Function)
            .expect("Should have a function scope");

        assert!(
            func_scope.bindings.contains_key("fh"),
            "Should track 'with ... as fh' binding. Bindings: {:?}",
            func_scope.bindings.keys().collect::<Vec<_>>()
        );
    }

    #[test]
    fn test_with_multiple_as_bindings() {
        let source = r#"
def func():
    with open('a') as fh, open('b') as gh:
        print(fh, gh)
"#;
        let tree = parse(source);
        let config = LanguageConfig::python_default();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/test.py");
        resolver.index_file(&path, source, &tree);

        let file_scope = resolver.file_scopes.get(&path).unwrap();
        let func_scope = file_scope.scopes.iter()
            .find(|s| s.kind == ScopeKind::Function)
            .expect("Should have a function scope");

        assert!(
            func_scope.bindings.contains_key("fh"),
            "Should track first 'with ... as fh' binding. Bindings: {:?}",
            func_scope.bindings.keys().collect::<Vec<_>>()
        );
        assert!(
            func_scope.bindings.contains_key("gh"),
            "Should track second 'with ... as gh' binding. Bindings: {:?}",
            func_scope.bindings.keys().collect::<Vec<_>>()
        );
    }

    #[test]
    fn test_with_as_reference_is_write() {
        let source = r#"
def func():
    with open('f') as fh:
        data = fh.read()
"#;
        let tree = parse(source);
        let config = LanguageConfig::python_default();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/test.py");
        resolver.index_file(&path, source, &tree);

        let file_scope = resolver.file_scopes.get(&path).unwrap();
        // The 'fh' at the binding site should be a write reference
        // Find the 'fh' reference at its binding site (first occurrence)
        let fh_refs: Vec<_> = file_scope.references.iter()
            .filter(|r| r.qn.name == "test.func.fh")
            .collect();
        assert!(!fh_refs.is_empty(), "Should have references for 'fh'");
        let fh_binding_ref = &fh_refs[0];
        assert_eq!(
            fh_binding_ref.kind, ReferenceKind::Write,
            "'fh' at binding site should be Write, got {:?}", fh_binding_ref.kind
        );
    }

    #[test]
    fn test_except_as_reference_is_write() {
        let source = r#"
def handler():
    try:
        pass
    except ValueError as e:
        print(e)
"#;
        let tree = parse(source);
        let config = LanguageConfig::python_default();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/test.py");
        resolver.index_file(&path, source, &tree);

        let file_scope = resolver.file_scopes.get(&path).unwrap();
        // The 'e' at the binding site should be a write reference
        // Find the 'e' reference at its binding site (first occurrence)
        let e_refs: Vec<_> = file_scope.references.iter()
            .filter(|r| r.qn.name == "test.handler.e")
            .collect();
        assert!(!e_refs.is_empty(), "Should have references for 'e'");
        let e_binding_ref = &e_refs[0];
        assert_eq!(
            e_binding_ref.kind, ReferenceKind::Write,
            "'e' at binding site should be Write, got {:?}", e_binding_ref.kind
        );
    }

    #[test]
    fn test_except_as_binding() {
        let source = r#"
def handler():
    try:
        pass
    except ValueError as e:
        print(e)
"#;
        let tree = parse(source);
        let config = LanguageConfig::python_default();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/test.py");
        resolver.index_file(&path, source, &tree);

        let file_scope = resolver.file_scopes.get(&path).unwrap();
        let func_scope = file_scope.scopes.iter()
            .find(|s| s.kind == ScopeKind::Function)
            .expect("Should have a function scope");

        assert!(
            func_scope.bindings.contains_key("e"),
            "Should track 'except ... as e' binding. Bindings: {:?}",
            func_scope.bindings.keys().collect::<Vec<_>>()
        );
    }

    fn parse_rust(source: &str) -> tree_sitter::Tree {
        let mut parser = tree_sitter::Parser::new();
        parser
            .set_language(&tree_sitter_rust::LANGUAGE.into())
            .expect("Rust grammar");
        parser.parse(source, None).expect("Rust parse")
    }

    #[test]
    fn rust_scoped_call_is_one_qualified_reference() {
        let source = "mod utils; fn main() { utils::compute(); }";
        let tree = parse_rust(source);
        let config = LanguageConfig::from_toml(RUST_CONFIG_TOML).unwrap();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/main.rs");
        resolver.index_file(&path, source, &tree);

        let refs = &resolver.file_scopes[&path].references;
        let calls: Vec<_> = refs.iter().filter(|reference| reference.kind == ReferenceKind::Call).collect();
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0].lexical_qn, "utils::compute");
        assert_eq!(calls[0].qn.name, "utils::compute");
    }

    #[test]
    fn rust_use_alias_resolves_without_leaking_block_aliases() {
        let source = "use crate::utils::compute as run; fn a() { use one::work as local; local(); } fn b() { use two::work as local; local(); } fn main() { run(); }";
        let tree = parse_rust(source);
        let config = LanguageConfig::from_toml(RUST_CONFIG_TOML).unwrap();
        let mut resolver = ScopeResolver::new(config, PathBuf::from("/project"));
        let path = PathBuf::from("/project/main.rs");
        resolver.index_file(&path, source, &tree);

        let file = &resolver.file_scopes[&path];
        assert_eq!(file.imports["run"].module_path, "crate::utils");
        assert_eq!(file.imports["run"].imported_name.as_deref(), Some("compute"));
        assert!(!file.imports.contains_key("local"));
        assert!(file.references.iter().any(|reference| {
            reference.lexical_qn == "run" && reference.qn.name == "utils::compute"
        }));
    }

    #[test]
    fn canonical_imports_preserve_module_identity() {
        for (path, expected) in [("library/index.d.ts", "library"), ("library/types.d.ts", "library/types")] {
            assert_eq!(derive_module_path(Path::new(path), Path::new(""), "/", "node", &["ts".into()], true), expected);
            assert_eq!(resolve_node_import(&format!("./{path}"), "consumer").as_deref(), Some(expected));
        }
        assert_eq!(resolve_node_import("react", "consumer").as_deref(), Some("<external>/react"));
        assert_eq!(resolve_node_import("../../tools", "consumer"), None);
        assert_eq!(canonical_node_import("./src/dep", Path::new("/project/consumer.ts"), Path::new("/project/src"), Path::new("/project"), "/").as_deref(), Some("dep"));
        assert_eq!(canonical_node_import("../dep", Path::new("/project/src/consumer.ts"), Path::new("/project/src"), Path::new("/project"), "/").as_deref(), Some("dep"));
        assert_eq!(canonical_node_import("./dep", Path::new("/project/pkg/index.ts"), Path::new("/project"), Path::new("/project"), "/").as_deref(), Some("pkg/dep"));
        assert_eq!(canonical_node_import("../dep.js", Path::new("/project/pkg/sub/file.ts"), Path::new("/project"), Path::new("/project"), "/").as_deref(), Some("pkg/dep"));
        assert_eq!(canonical_import_module("self::child", "container", "::", "rust", None, false), "container::child");
        assert_eq!(canonical_import_module("super::child", "container::caller", "::", "rust", None, false), "container::child");
    }
}
