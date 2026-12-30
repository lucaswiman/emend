//! Pure-Rust pattern compilation (zero Python dict roundtrip), parallel
//! pattern search & replace, unified diff generation, and scope-aware
//! cross-file refactoring for the standalone Rust binary and library.

use std::collections::HashMap;
use std::path::Path;

use rayon::prelude::*;
use rustc_hash::FxHashMap;
use serde::{Deserialize, Serialize};
use tree_sitter::Node;

use crate::matcher::{
    find_pattern_spans_in_tree, ArgPattern, DictElementPattern, GlobalName, ImportAlias,
    NameOrMetavar, ParamPattern, PatternNode,
};
use crate::pattern::{parse_by_extension, parser_source};
use crate::scope::{config_for_ext, LanguageConfig, ScopeResolver};
use crate::symbols::{collect_symbols_from_source, get_symbol_component_range_rs, RustSymbol};
use crate::syntax::{replace_pattern_metavars_rs, ParsedMetaVar, ParsedSelector};
use crate::transform::FileTransform;

// ---------------------------------------------------------------------------
// Pure-Rust Pattern Compiler: pattern string -> matcher::PatternNode
// ---------------------------------------------------------------------------

fn node_str<'a>(node: Node, src: &'a [u8]) -> &'a str {
    std::str::from_utf8(&src[node.byte_range()]).unwrap_or("")
}

fn resolve_placeholder_ident(
    name: &str,
    metavars: &FxHashMap<String, ParsedMetaVar>,
) -> PatternNode {
    if name == "__EMEND_SPREAD__" {
        return PatternNode::Ellipsis;
    }
    if let Some(mv) = metavars.get(name) {
        if mv.name == "_" {
            return PatternNode::AnyExpr;
        }
        if let Some(ref tc) = mv.type_constraint {
            let bare = tc.strip_prefix('!').unwrap_or(tc.as_str());
            if matches!(
                bare,
                "int" | "str" | "call" | "float" | "identifier" | "attr" | "stmt"
            ) {
                return PatternNode::TypeConstraint {
                    kind: tc.clone(),
                    name: Some(mv.name.clone()),
                };
            }
        }
        if mv.ellipsis {
            return PatternNode::EllipsisMetavar(mv.name.clone());
        }
        return PatternNode::Metavar(mv.name.clone());
    }
    PatternNode::Name(name.to_string())
}

fn name_or_metavar(raw: &str, metavars: &FxHashMap<String, ParsedMetaVar>) -> NameOrMetavar {
    if let Some(mv) = metavars.get(raw) {
        NameOrMetavar::Metavar(mv.name.clone())
    } else {
        NameOrMetavar::Literal(raw.to_string())
    }
}

fn convert_param(
    node: Node,
    src: &[u8],
    cfg: &LanguageConfig,
    mvs: &FxHashMap<String, ParsedMetaVar>,
) -> ParamPattern {
    let text = node_str(node, src);
    if let Some(default) = node.child_by_field_name("value") {
        return ParamPattern::WithDefault(Box::new(ts_to_pattern(default, src, cfg, mvs)));
    }
    if node.kind().contains("splat") {
        let name = node.named_child(0).map(|n| node_str(n, src));
        let cap = name.and_then(|n| mvs.get(n).map(|mv| mv.name.clone()));
        if text.starts_with("**") {
            return ParamPattern::DoubleStar(cap);
        }
        return ParamPattern::Star(cap);
    }
    let name_node = node
        .child_by_field_name(cfg.symbols.name_field())
        .or_else(|| node.named_child(0))
        .unwrap_or(node);
    if name_node.kind().contains("splat") {
        return convert_param(name_node, src, cfg, mvs);
    }
    let raw = node_str(name_node, src);
    if let Some(mv) = mvs.get(raw) {
        if mv.ellipsis {
            return ParamPattern::Ellipsis;
        }
    }
    ParamPattern::Any
}

fn ts_to_pattern(
    node: Node,
    src: &[u8],
    cfg: &LanguageConfig,
    mvs: &FxHashMap<String, ParsedMetaVar>,
) -> PatternNode {
    let kind = node.kind();
    let pm = &cfg.pattern_matching;
    if pm.concrete_syntax && kind != pm.identifier {
        return syntax_pattern(node, src, cfg, mvs);
    }

    // Unwrap expression_statement / parenthesized_expression
    if kind == "expression_statement" || kind == "parenthesized_expression" {
        if let Some(child) = node.named_child(0) {
            return ts_to_pattern(child, src, cfg, mvs);
        }
    }

    // Decorated definition
    if !pm.decorated_def.is_empty() && kind == pm.decorated_def {
        let mut decorators = Vec::new();
        let mut def_node = None;
        let mut cursor = node.walk();
        for child in node.named_children(&mut cursor) {
            if child.kind() == "decorator" {
                if let Some(inner) = child.named_child(0) {
                    decorators.push(ts_to_pattern(inner, src, cfg, mvs));
                }
            } else {
                def_node = Some(child);
            }
        }
        if let Some(def) = def_node {
            let mut pat = ts_to_pattern(def, src, cfg, mvs);
            match &mut pat {
                PatternNode::FuncDef {
                    decorators: ref mut d,
                    ..
                }
                | PatternNode::ClassDef {
                    decorators: ref mut d,
                    ..
                } => {
                    *d = decorators;
                }
                _ => {}
            }
            return pat;
        }
    }

    // Identifier / type_identifier
    if kind == pm.identifier
        || pm.extra_identifiers.iter().any(|k| k == kind)
        || kind == "identifier"
    {
        return resolve_placeholder_ident(node_str(node, src), mvs);
    }

    // Literals
    if kind == pm.integer || kind == "integer" || kind == "number" || kind == "integer_literal" {
        return PatternNode::Integer(crate::literals::number(node_str(node, src), kind, pm).into_owned());
    }
    if kind == pm.float || kind == "float" || kind == "float_literal" {
        return PatternNode::Float(crate::literals::number(node_str(node, src), kind, pm).into_owned());
    }
    if kind == pm.string || kind == "string" || kind == "string_literal" || kind == "concatenated_string" {
        if pm.python_literals {
            if let Some(value) = crate::literals::string(node, src) {
                return PatternNode::StringValue(value.into_owned());
            }
            return syntax_pattern(node, src, cfg, mvs);
        }
        return PatternNode::StringLiteral(Some(node_str(node, src).to_owned()));
    }
    if !pm.true_literal.is_empty() && kind == pm.true_literal {
        return PatternNode::BoolLiteral(true);
    }
    if !pm.false_literal.is_empty() && kind == pm.false_literal {
        return PatternNode::BoolLiteral(false);
    }
    if !pm.none_literal.is_empty() && kind == pm.none_literal {
        return PatternNode::NoneLiteral;
    }

    // Call
    if !pm.call.is_empty() && kind == pm.call {
        let func_node = node
            .child_by_field_name(&pm.func_field)
            .or_else(|| node.named_child(0));
        let func = func_node
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        let mut args = Vec::new();
        let mut has_ellipsis = false;
        if let Some(args_node) = node
            .child_by_field_name(&pm.args_field)
            .or_else(|| node.named_child(1))
        {
            let mut cursor = args_node.walk();
            for child in args_node.named_children(&mut cursor) {
                let ck = child.kind();
                if ck == pm.list_splat || ck == "list_splat" || ck == "spread_element" {
                    let inner = child
                        .named_child(0)
                        .map(|n| ts_to_pattern(n, src, cfg, mvs))
                        .unwrap_or(PatternNode::AnyExpr);
                    args.push(ArgPattern::Star(inner));
                } else if ck == pm.dictionary_splat || ck == "dictionary_splat" {
                    let inner = child
                        .named_child(0)
                        .map(|n| ts_to_pattern(n, src, cfg, mvs))
                        .unwrap_or(PatternNode::AnyExpr);
                    if matches!(inner, PatternNode::Ellipsis) {
                        has_ellipsis = true;
                        args.push(ArgPattern::Ellipsis);
                    } else {
                        args.push(ArgPattern::DoubleStar(inner));
                    }
                } else {
                    let p = ts_to_pattern(child, src, cfg, mvs);
                    match p {
                        PatternNode::Ellipsis => {
                            has_ellipsis = true;
                            args.push(ArgPattern::Ellipsis);
                        }
                        PatternNode::EllipsisMetavar(name) => {
                            has_ellipsis = true;
                            args.push(ArgPattern::EllipsisMetavar(name));
                        }
                        other => args.push(ArgPattern::Pattern(other)),
                    }
                }
            }
        }
        return PatternNode::Call {
            func: Box::new(func),
            args,
            exact_args: !has_ellipsis,
        };
    }

    // Keyword argument
    if !pm.keyword_argument.is_empty() && kind == pm.keyword_argument {
        let key = node
            .child_by_field_name("name")
            .map(|n| {
                let raw = node_str(n, src);
                mvs.get(raw)
                    .map(|mv| mv.name.clone())
                    .unwrap_or_else(|| raw.to_string())
            })
            .unwrap_or_default();
        let value = node
            .child_by_field_name("value")
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        return PatternNode::KeywordArg {
            key,
            value: Box::new(value),
        };
    }

    // Attribute access (`obj.attr`)
    if !pm.attribute.is_empty() && kind == pm.attribute {
        let value = node
            .child_by_field_name(&pm.object_field)
            .or_else(|| node.named_child(0))
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        let attr = node
            .child_by_field_name(&pm.attr_field)
            .or_else(|| node.named_child(1))
            .map(|n| node_str(n, src).to_string())
            .unwrap_or_default();
        return PatternNode::Attr {
            value: Box::new(value),
            attr,
        };
    }

    // Subscript
    if !pm.subscript.is_empty() && kind == pm.subscript {
        let value = node
            .child_by_field_name(&pm.value_field)
            .or_else(|| node.named_child(0))
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        let mut slices = Vec::new();
        let mut cursor = node.walk();
        for (idx, child) in node.named_children(&mut cursor).enumerate() {
            if idx == 0 {
                continue;
            }
            slices.push(ts_to_pattern(child, src, cfg, mvs));
        }
        return PatternNode::Subscript {
            value: Box::new(value),
            slices,
        };
    }

    // Function definition
    if !pm.function_def.is_empty() && kind == pm.function_def {
        let is_async = node_str(node, src).trim_start().starts_with("async ");
        let name = node
            .child_by_field_name(cfg.symbols.name_field())
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        let mut params = Vec::new();
        if let Some(pnode) = node.child_by_field_name(cfg.symbols.parameters_field()) {
            let mut cursor = pnode.walk();
            for child in pnode.named_children(&mut cursor) {
                params.push(convert_param(child, src, cfg, mvs));
            }
        }
        return PatternNode::FuncDef {
            name: Box::new(name),
            params,
            decorators: Vec::new(),
            is_async: if is_async { Some(true) } else { None },
        };
    }

    // Class definition
    if !pm.class_def.is_empty() && kind == pm.class_def {
        let name = node
            .child_by_field_name(cfg.symbols.name_field())
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        let mut bases = Vec::new();
        if let Some(bnode) = node.child_by_field_name("superclasses") {
            let mut cursor = bnode.walk();
            for child in bnode.named_children(&mut cursor) {
                bases.push(ts_to_pattern(child, src, cfg, mvs));
            }
        }
        return PatternNode::ClassDef {
            name: Box::new(name),
            bases,
            decorators: Vec::new(),
        };
    }

    // Assignments
    if kind == "assignment" || kind == "assignment_expression" {
        let left = node
            .child_by_field_name(&pm.left_field)
            .or_else(|| node.named_child(0))
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        let right = node
            .child_by_field_name(&pm.right_field)
            .or_else(|| node.named_child(1))
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        if let Some(ann) = node.child_by_field_name(&pm.annotation_field) {
            return PatternNode::AnnAssign {
                target: Box::new(left),
                annotation: Box::new(ts_to_pattern(ann, src, cfg, mvs)),
                value: node
                    .child_by_field_name(&pm.right_field)
                    .map(|n| Box::new(ts_to_pattern(n, src, cfg, mvs))),
            };
        }
        return PatternNode::Assign {
            target: Box::new(left),
            value: Box::new(right),
        };
    }
    if kind == "augmented_assignment" {
        let left = node
            .child_by_field_name(&pm.left_field)
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        let op = node
            .child_by_field_name(&pm.operator_field)
            .map(|n| node_str(n, src).to_string())
            .unwrap_or_default();
        let right = node
            .child_by_field_name(&pm.right_field)
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        return PatternNode::AugAssign {
            target: Box::new(left),
            op,
            value: Box::new(right),
        };
    }

    // Binary / boolean / unary / comparison
    if kind == pm.binary_operator || kind == pm.boolean_operator {
        let left = node
            .child_by_field_name(&pm.left_field)
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        let op = node
            .child_by_field_name(&pm.operator_field)
            .map(|n| node_str(n, src).to_string())
            .unwrap_or_default();
        let right = node
            .child_by_field_name(&pm.right_field)
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        return PatternNode::BinaryOp {
            left: Box::new(left),
            op,
            right: Box::new(right),
        };
    }
    if kind == pm.unary_operator || kind == pm.not_operator {
        let op = node
            .child_by_field_name(&pm.operator_field)
            .map(|n| node_str(n, src).to_string())
            .unwrap_or_else(|| {
                if kind == pm.not_operator {
                    "not".to_string()
                } else {
                    String::new()
                }
            });
        let operand = node
            .child_by_field_name("argument")
            .or_else(|| node.named_child(0))
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        return PatternNode::UnaryOp {
            op,
            operand: Box::new(operand),
        };
    }
    if kind == pm.comparison_operator {
        let mut cursor = node.walk();
        let children: Vec<Node> = node.children(&mut cursor).collect();
        if let Some(first) = children.first() {
            let left = ts_to_pattern(*first, src, cfg, mvs);
            let mut ops = Vec::new();
            let mut i = 1;
            while i < children.len() {
                if !children[i].is_named() {
                    let op = node_str(children[i], src).to_string();
                    if i + 1 < children.len() {
                        ops.push((op, ts_to_pattern(children[i + 1], src, cfg, mvs)));
                        i += 2;
                        continue;
                    }
                }
                i += 1;
            }
            return PatternNode::Compare {
                left: Box::new(left),
                ops,
            };
        }
    }

    // List / Tuple / Set / Dict
    if kind == pm.list {
        let mut cursor = node.walk();
        let elems: Vec<PatternNode> = node
            .named_children(&mut cursor)
            .map(|c| ts_to_pattern(c, src, cfg, mvs))
            .collect();
        return if elems.is_empty() {
            PatternNode::EmptyList
        } else {
            PatternNode::List(elems)
        };
    }
    if kind == pm.tuple {
        let mut cursor = node.walk();
        let elems: Vec<PatternNode> = node
            .named_children(&mut cursor)
            .map(|c| ts_to_pattern(c, src, cfg, mvs))
            .collect();
        return PatternNode::Tuple(elems);
    }
    if kind == pm.set {
        let mut cursor = node.walk();
        let elems: Vec<PatternNode> = node
            .named_children(&mut cursor)
            .map(|c| ts_to_pattern(c, src, cfg, mvs))
            .collect();
        return PatternNode::Set(elems);
    }
    if kind == pm.dict {
        let mut elems = Vec::new();
        let mut cursor = node.walk();
        for child in node.named_children(&mut cursor) {
            if child.kind() == "pair" {
                let k = child
                    .child_by_field_name("key")
                    .map(|n| ts_to_pattern(n, src, cfg, mvs))
                    .unwrap_or(PatternNode::AnyExpr);
                let v = child
                    .child_by_field_name("value")
                    .map(|n| ts_to_pattern(n, src, cfg, mvs))
                    .unwrap_or(PatternNode::AnyExpr);
                match k {
                    PatternNode::Ellipsis => elems.push(DictElementPattern::Ellipsis),
                    PatternNode::EllipsisMetavar(name) => {
                        elems.push(DictElementPattern::EllipsisMetavar(name))
                    }
                    _ => elems.push(DictElementPattern::Pair { key: k, value: v }),
                }
            } else if child.kind() == "dictionary_splat" {
                let inner = child
                    .named_child(0)
                    .map(|n| ts_to_pattern(n, src, cfg, mvs))
                    .unwrap_or(PatternNode::AnyExpr);
                match inner {
                    PatternNode::Ellipsis => elems.push(DictElementPattern::Ellipsis),
                    PatternNode::EllipsisMetavar(name) => {
                        elems.push(DictElementPattern::EllipsisMetavar(name))
                    }
                    other => elems.push(DictElementPattern::Spread(other)),
                }
            }
        }
        return PatternNode::Dict(elems);
    }

    // Statements
    if kind == "return_statement" {
        let val = node
            .named_child(0)
            .map(|n| Box::new(ts_to_pattern(n, src, cfg, mvs)));
        return PatternNode::Return { value: val };
    }
    if !pm.raise_stmt.is_empty() && kind == pm.raise_stmt {
        let exc = node
            .named_child(0)
            .map(|n| Box::new(ts_to_pattern(n, src, cfg, mvs)));
        return PatternNode::Raise { exc };
    }
    if !pm.assert_stmt.is_empty() && kind == pm.assert_stmt {
        let test = node
            .named_child(0)
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        let msg = node
            .named_child(1)
            .map(|n| Box::new(ts_to_pattern(n, src, cfg, mvs)));
        return PatternNode::Assert {
            test: Box::new(test),
            msg,
        };
    }
    if !pm.delete_stmt.is_empty() && kind == pm.delete_stmt {
        let target = node
            .named_child(0)
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        return PatternNode::Delete {
            target: Box::new(target),
        };
    }
    if !pm.global_stmt.is_empty() && kind == pm.global_stmt {
        let mut cursor = node.walk();
        let names = node
            .named_children(&mut cursor)
            .map(|c| {
                let raw = node_str(c, src);
                mvs.get(raw)
                    .map(|mv| GlobalName::Metavar(mv.name.clone()))
                    .unwrap_or_else(|| GlobalName::Literal(raw.to_string()))
            })
            .collect();
        return PatternNode::Global { names };
    }
    if !pm.nonlocal_stmt.is_empty() && kind == pm.nonlocal_stmt {
        let mut cursor = node.walk();
        let names = node
            .named_children(&mut cursor)
            .map(|c| {
                let raw = node_str(c, src);
                mvs.get(raw)
                    .map(|mv| GlobalName::Metavar(mv.name.clone()))
                    .unwrap_or_else(|| GlobalName::Literal(raw.to_string()))
            })
            .collect();
        return PatternNode::Nonlocal { names };
    }
    if !pm.await_expr.is_empty() && kind == pm.await_expr {
        let value = node
            .named_child(0)
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        return PatternNode::Await {
            value: Box::new(value),
        };
    }
    if !pm.import_stmt.is_empty() && kind == pm.import_stmt {
        let mut cursor = node.walk();
        let mut names = Vec::new();
        for child in node.named_children(&mut cursor) {
            if child.kind() == "aliased_import" {
                let n = child
                    .child_by_field_name("name")
                    .map(|c| name_or_metavar(node_str(c, src), mvs))
                    .unwrap_or_else(|| NameOrMetavar::Literal(String::new()));
                let a = child
                    .child_by_field_name("alias")
                    .map(|c| name_or_metavar(node_str(c, src), mvs));
                names.push(ImportAlias { name: n, asname: a });
            } else {
                names.push(ImportAlias {
                    name: name_or_metavar(node_str(child, src), mvs),
                    asname: None,
                });
            }
        }
        return PatternNode::Import { names };
    }
    if !pm.import_from_stmt.is_empty() && kind == pm.import_from_stmt {
        let module = node
            .child_by_field_name("module_name")
            .map(|c| name_or_metavar(node_str(c, src), mvs));
        let mut names = Vec::new();
        let mut cursor = node.walk();
        for child in node.named_children(&mut cursor) {
            if Some(child.id()) == node.child_by_field_name("module_name").map(|n| n.id()) {
                continue;
            }
            if child.kind() == "aliased_import" {
                let n = child
                    .child_by_field_name("name")
                    .map(|c| name_or_metavar(node_str(c, src), mvs))
                    .unwrap_or_else(|| NameOrMetavar::Literal(String::new()));
                let a = child
                    .child_by_field_name("alias")
                    .map(|c| name_or_metavar(node_str(c, src), mvs));
                names.push(ImportAlias { name: n, asname: a });
            } else {
                names.push(ImportAlias {
                    name: name_or_metavar(node_str(child, src), mvs),
                    asname: None,
                });
            }
        }
        return PatternNode::ImportFrom { module, names };
    }
    if kind == "if_statement" {
        let test = node
            .child_by_field_name(&pm.condition_field)
            .or_else(|| node.named_child(0))
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        return PatternNode::IfStmt {
            test: Box::new(test),
        };
    }
    if kind == "while_statement" {
        let test = node
            .child_by_field_name(&pm.condition_field)
            .or_else(|| node.named_child(0))
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        return PatternNode::WhileStmt {
            test: Box::new(test),
        };
    }
    if kind == "for_statement" {
        let target = node
            .child_by_field_name(&pm.target_field)
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        let iter = node
            .child_by_field_name(&pm.iter_field)
            .map(|n| ts_to_pattern(n, src, cfg, mvs))
            .unwrap_or(PatternNode::AnyExpr);
        let is_async = node_str(node, src).trim_start().starts_with("async ");
        return PatternNode::ForStmt {
            target: Box::new(target),
            iter: Box::new(iter),
            is_async,
        };
    }
    if kind == "try_statement" {
        return PatternNode::TryStmt;
    }
    if kind == "except_clause" {
        let exc = node
            .named_child(0)
            .map(|n| Box::new(ts_to_pattern(n, src, cfg, mvs)));
        return PatternNode::ExceptHandler {
            exception_type: exc,
            name: None,
        };
    }

    syntax_pattern(node, src, cfg, mvs)
}

// Compare every non-extra child, including punctuation and operators, as
// in the Python binding's syntax_to_ir.
fn syntax_pattern(
    node: Node,
    src: &[u8],
    cfg: &LanguageConfig,
    mvs: &FxHashMap<String, ParsedMetaVar>,
) -> PatternNode {
    let kind = node.kind();
    if crate::literals::atomic(node, &cfg.pattern_matching) {
        let text = node_str(node, src);
        if mvs.contains_key(text) {
            return resolve_placeholder_ident(text, mvs);
        }
        PatternNode::Syntax {
            kind: kind.to_string(),
            text: Some(text.to_string()),
            children: Vec::new(),
        }
    } else {
        let mut cursor = node.walk();
        let children = node
            .children(&mut cursor)
            .filter(|child| !child.is_extra())
            .map(|c| ts_to_pattern(c, src, cfg, mvs))
            .collect();
        PatternNode::Syntax {
            kind: kind.to_string(),
            text: None,
            children,
        }
    }
}

/// Compile an emend pattern string directly into a Rust `PatternNode`.
pub fn compile_pattern_rs(pattern_str: &str, ext: &str) -> Result<PatternNode, String> {
    let cfg = config_for_ext(ext);
    let lang = cfg.language.name.as_str();
    let (mut temp_code, entries) = replace_pattern_metavars_rs(pattern_str, lang)?;
    let mut mvs: FxHashMap<String, ParsedMetaVar> = entries.into_iter().collect();

    // Python glob shielding (`def test_*` / `class My*`)
    let mut glob_name: Option<String> = None;
    if lang == "python" {
        let trimmed = temp_code.trim_start();
        for prefix in ["async def ", "def ", "class "] {
            if let Some(after) = trimmed.strip_prefix(prefix) {
                let ident_end = after
                    .find(|c: char| !(c.is_ascii_alphanumeric() || matches!(c, '_' | '*' | '?')))
                    .unwrap_or(after.len());
                let name = &after[..ident_end];
                let mut rest = after[ident_end..].to_string();
                let mut replacement_name = name.to_string();
                if name.contains('*') || name.contains('?') {
                    glob_name = Some(name.to_string());
                    replacement_name = "__GLOB_NAME__".to_string();
                    if !rest.trim_start().starts_with('(') {
                        rest = format!("(__META__GLOB_ELLIPSIS__){rest}");
                        mvs.insert(
                            "__META__GLOB_ELLIPSIS__".to_string(),
                            ParsedMetaVar {
                                name: "_GLOB_ELLIPSIS".to_string(),
                                ellipsis: true,
                                type_constraint: None,
                            },
                        );
                    }
                }
                let mut rebuilt = format!("{prefix}{replacement_name}{rest}");
                if !rebuilt.trim_end().ends_with(':') && !rest.contains('\n') {
                    rebuilt = format!("{}:", rebuilt.trim_end());
                }
                temp_code = rebuilt;
                break;
            }
        }
    }

    if !cfg.pattern_matching.expression_prefix.is_empty() {
        return crate::pattern::contextual_pattern(&temp_code, ext, cfg,
            |node, bytes| ts_to_pattern(node, bytes, cfg, &mvs))
            .ok_or_else(|| format!("Invalid pattern syntax: {pattern_str:?}"));
    }
    // Wrap standalone Python compound headers with a body so tree-sitter parses cleanly.
    let wrapped;
    let source = if lang == "python"
        && temp_code.trim_start().starts_with("except")
        && temp_code.trim_end().ends_with(':')
    {
        wrapped = format!("try:\n    pass\n{}\n    pass", temp_code.trim());
        wrapped.as_str()
    } else if lang == "python" && temp_code.trim() == "try:" {
        wrapped = "try:\n    pass\nexcept:\n    pass".to_string();
        wrapped.as_str()
    } else if lang == "python" && temp_code.trim_end().ends_with(':') && !temp_code.contains('\n') {
        wrapped = format!("{}\n    pass", temp_code.trim_end());
        wrapped.as_str()
    } else {
        temp_code.as_str()
    };

    let mut ir = crate::matcher::compile_single(source, ext, cfg, |node, bytes| {
        ts_to_pattern(node, bytes, cfg, &mvs)
    })
    .map_err(|error| format!("{error}: {pattern_str:?}"))?;
    if let Some(g) = glob_name {
        match &mut ir {
            PatternNode::FuncDef { name, .. } | PatternNode::ClassDef { name, .. } => {
                *name = Box::new(PatternNode::NameGlob(g));
            }
            _ => {}
        }
    }
    Ok(ir)
}

/// Compile a `--within` / `--not-within` constraint string into a `PatternNode`.
pub fn compile_constraint_rs(constraint: &str, ext: &str) -> Result<PatternNode, String> {
    let trimmed = constraint.trim();
    let contexts = &config_for_ext(ext).pattern_matching.context_nodes;
    if !contexts.is_empty() {
        if contexts.iter().any(|kind| kind == trimmed) {
            return Ok(PatternNode::NodeKindMatch(vec![trimmed.to_owned()]));
        }
        if !trimmed.is_empty()
            && trimmed
                .chars()
                .all(|c| c.is_alphanumeric() || c == '_')
        {
            return Err(format!("Unknown inside/not_inside constraint: {constraint:?}"));
        }
        return compile_pattern_rs(trimmed, ext);
    }
    match trimmed {
        "def" => {
            return Ok(PatternNode::FuncDef {
                name: Box::new(PatternNode::AnyExpr),
                params: vec![ParamPattern::Ellipsis],
                decorators: vec![PatternNode::Ellipsis],
                is_async: None,
            })
        }
        "async def" => {
            return Ok(PatternNode::FuncDef {
                name: Box::new(PatternNode::AnyExpr),
                params: vec![ParamPattern::Ellipsis],
                decorators: vec![PatternNode::Ellipsis],
                is_async: Some(true),
            })
        }
        "class" => {
            return Ok(PatternNode::ClassDef {
                name: Box::new(PatternNode::AnyExpr),
                bases: vec![PatternNode::Ellipsis],
                decorators: vec![PatternNode::Ellipsis],
            })
        }
        "if" => {
            return Ok(PatternNode::NodeKindMatch(vec![
                "if_statement".into(),
                "conditional_expression".into(),
                "if_expression".into(),
            ]))
        }
        "for" => {
            return Ok(PatternNode::NodeKindMatch(vec![
                "for_statement".into(),
                "for_in_statement".into(),
                "for_expression".into(),
                "list_comprehension".into(),
                "set_comprehension".into(),
                "dictionary_comprehension".into(),
                "generator_expression".into(),
            ]))
        }
        "while" => {
            return Ok(PatternNode::NodeKindMatch(vec![
                "while_statement".into(),
                "while_expression".into(),
            ]))
        }
        "try" => return Ok(PatternNode::NodeKindMatch(vec!["try_statement".into()])),
        "with" => return Ok(PatternNode::NodeKindMatch(vec!["with_statement".into()])),
        _ => {}
    }

    for kw in ["async def", "def", "class"] {
        if let Some(rest) = trimmed.strip_prefix(&format!("{kw} ")) {
            let pat = rest.trim().trim_end_matches(':').trim();
            let name_node = if pat.contains('*') || pat.contains('?') {
                PatternNode::NameGlob(pat.to_string())
            } else {
                PatternNode::Name(pat.to_string())
            };
            if kw == "class" {
                return Ok(PatternNode::ClassDef {
                    name: Box::new(name_node),
                    bases: vec![PatternNode::Ellipsis],
                    decorators: vec![PatternNode::Ellipsis],
                });
            }
            return Ok(PatternNode::FuncDef {
                name: Box::new(name_node),
                params: vec![ParamPattern::Ellipsis],
                decorators: vec![PatternNode::Ellipsis],
                is_async: if kw == "async def" { Some(true) } else { None },
            });
        }
    }

    compile_pattern_rs(trimmed, ext)
}

// ---------------------------------------------------------------------------
// Parallel pattern search, replacement, and unified diffs
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PatternMatchRs {
    pub file: String,
    pub line: usize,
    pub column: usize,
    pub end_line: usize,
    pub end_column: usize,
    pub start_byte: usize,
    pub end_byte: usize,
    pub matched_text: String,
    pub captures: HashMap<String, String>,
    #[serde(skip)]
    pub capture_spans: Vec<(String, usize, usize, String)>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FileDiffRs {
    pub file: String,
    pub diff: String,
    pub replacements: usize,
}

/// Convert the exclusive end position to the last source line shown to users.
pub(crate) fn last_match_line(start: usize, end: usize, end_column: usize) -> usize {
    if end_column == 0 && end > start { end - 1 } else { end }
}

/// Find all matches of `pattern_str` across `files` in parallel.
pub fn find_pattern_in_files_rs(
    pattern_str: &str,
    files: &[String],
    inside: Option<&str>,
    not_inside: Option<&str>,
) -> Result<Vec<PatternMatchRs>, String> {
    find_pattern_matches(pattern_str, files, inside, not_inside, MatchOutput::Exact)
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) enum MatchOutput {
    Exact,
    /// Include complete source lines for CLI text output.
    Lines,
    /// MCP clients cannot see CLI warnings. Reject a partial result.
    Checked,
}

pub(crate) fn find_pattern_matches(
    pattern_str: &str,
    files: &[String],
    inside: Option<&str>,
    not_inside: Option<&str>,
    output: MatchOutput,
) -> Result<Vec<PatternMatchRs>, String> {
    // Group files by extension so each grammar compiles once.
    let mut by_ext: FxHashMap<String, Vec<String>> = FxHashMap::default();
    for f in files {
        let ext = Path::new(f)
            .extension()
            .and_then(|e| e.to_str())
            .unwrap_or("py")
            .to_string();
        by_ext.entry(ext).or_default().push(f.clone());
    }

    let mut all_hits = Vec::new();
    for (ext, group_files) in by_ext {
        let pat = compile_pattern_rs(pattern_str, &ext)?;
        let inside_pat = inside.map(|c| compile_constraint_rs(c, &ext)).transpose()?;
        let not_inside_pat = not_inside
            .map(|c| compile_constraint_rs(c, &ext))
            .transpose()?;
        let cfg = config_for_ext(&ext);

        let group_hits: Vec<Result<Vec<PatternMatchRs>, String>> = group_files
            .par_iter()
            .map(|path| {
                let source = std::fs::read_to_string(path).map_err(|e| format!("{path}: {e}"))?;
                let tree = parse_by_extension(&source, &ext)
                    .ok_or_else(|| format!("{path}: could not parse source"))?;
                let spans = find_pattern_spans_in_tree(
                    &tree,
                    source.as_bytes(),
                    path,
                    &pat,
                    inside_pat.as_ref(),
                    not_inside_pat.as_ref(),
                    cfg,
                );
                if spans.is_empty() {
                    return Ok(Vec::new());
                }
                let display = (output == MatchOutput::Lines).then(|| parser_source(&source));
                let lines = display.as_ref().map(|text| text.lines().collect::<Vec<_>>());
                let hits = spans
                    .into_iter()
                    .map(|s| {
                        let mut captures = HashMap::with_capacity(s.captures.len());
                        let mut capture_spans = Vec::with_capacity(s.captures.len());
                        for (k, (text, ranges)) in s.captures {
                            for (sb, eb, _, _, _, _) in ranges {
                                capture_spans.push((k.clone(), sb, eb, text.clone()));
                            }
                            captures.insert(k, text);
                        }
                        PatternMatchRs {
                            file: s.file,
                            line: s.line,
                            column: s.column,
                            end_line: s.end_line,
                            end_column: s.end_column,
                            start_byte: s.start_byte,
                            end_byte: s.end_byte,
                            matched_text: match &lines {
                                Some(lines) => {
                                    let start = s.line.saturating_sub(1).min(lines.len());
                                    let end_line = last_match_line(s.line, s.end_line, s.end_column);
                                    let end = end_line.min(lines.len()).max(start);
                                    lines[start..end].join("\n")
                                }
                                None => s.text,
                            },
                            captures,
                            capture_spans,
                        }
                    })
                    .collect();
                Ok(hits)
            })
            .collect();
        for result in group_hits {
            match result {
                Ok(hits) => all_hits.extend(hits),
                Err(error) if output == MatchOutput::Checked => return Err(error),
                Err(error) => eprintln!("warning: skipping {error}"),
            }
        }
    }

    all_hits.sort_by(|a, b| a.file.cmp(&b.file).then_with(|| a.start_byte.cmp(&b.start_byte)));
    Ok(all_hits)
}

/// Interpolate captured metavariables (`$...NAME` and `$NAME`) into a replacement template.
///
/// The template is scanned once: text that comes from a capture is never
/// scanned for further metavariables, so a captured `"price $B"` stays as
/// written whatever else was captured.
fn interpolate_replacement(
    template: &str,
    captures: &HashMap<String, String>,
    strict: bool,
) -> Result<String, String> {
    let mut out = String::with_capacity(template.len());
    let mut rest = template;
    while let Some(pos) = rest.find('$') {
        out.push_str(&rest[..pos]);
        let after = &rest[pos + 1..];
        let reference = after.strip_prefix("...").unwrap_or(after);
        let name = reference.split(|c: char| !c.is_alphanumeric() && c != '_').next().unwrap_or("");
        if let Some(value) = captures.get(name) {
            out.push_str(value);
            rest = &reference[name.len()..];
            continue;
        }
        if strict {
            if let Some((field, _)) = after.strip_prefix('{').and_then(|s| s.split_once('}')) {
                if field.ends_with(".content") {
                    return Err("native replacement does not support .content expansion".into());
                }
            }
            let uppercase = name.chars().any(char::is_uppercase) && !name.chars().any(char::is_lowercase);
            if !name.is_empty() && (name == "_" || uppercase || after.starts_with("...")) {
                return Err(format!("unbound replacement capture ${name}"));
            }
        }
        out.push('$');
        rest = after;
    }
    out.push_str(rest);
    Ok(out)
}

/// Generate a standard unified diff between `old_text` and `new_text`.
pub fn unified_diff_rs(file_path: &str, old_text: &str, new_text: &str) -> String {
    if old_text == new_text {
        return String::new();
    }
    let old_text = parser_source(old_text);
    let new_text = parser_source(new_text);
    let old_lines: Vec<&str> = old_text.lines().collect();
    let new_lines: Vec<&str> = new_text.lines().collect();

    // Find common prefix & suffix for fast minimal diff hunks
    let mut prefix = 0;
    while prefix < old_lines.len()
        && prefix < new_lines.len()
        && old_lines[prefix] == new_lines[prefix]
    {
        prefix += 1;
    }
    let mut suffix = 0;
    while suffix < old_lines.len() - prefix
        && suffix < new_lines.len() - prefix
        && old_lines[old_lines.len() - 1 - suffix] == new_lines[new_lines.len() - 1 - suffix]
    {
        suffix += 1;
    }

    let ctx = 3usize;
    let hunk_start = prefix.saturating_sub(ctx);
    let old_end = (old_lines.len() - suffix + ctx).min(old_lines.len());
    let new_end = (new_lines.len() - suffix + ctx).min(new_lines.len());

    let mut out = format!("--- a/{file_path}\n+++ b/{file_path}\n");
    out.push_str(&format!(
        "@@ -{},{} +{},{} @@\n",
        hunk_start + 1,
        old_end - hunk_start,
        hunk_start + 1,
        new_end - hunk_start
    ));
    for line in &old_lines[hunk_start..prefix] {
        out.push_str(&format!(" {line}\n"));
    }
    for line in &old_lines[prefix..old_lines.len() - suffix] {
        out.push_str(&format!("-{line}\n"));
    }
    for line in &new_lines[prefix..new_lines.len() - suffix] {
        out.push_str(&format!("+{line}\n"));
    }
    for line in &old_lines[old_lines.len() - suffix..old_end] {
        out.push_str(&format!(" {line}\n"));
    }
    out
}

/// Pattern-based replacement across `files` with optional `--apply`.
///
/// All files are rewritten in memory and checked first; a replacement that
/// leaves a file unparseable is an error and nothing is
/// written. Files that are not valid UTF-8 are skipped with a warning.
pub fn replace_pattern_in_files_rs(
    pattern_str: &str,
    replacement: &str,
    files: &[String],
    inside: Option<&str>,
    not_inside: Option<&str>,
    apply: bool,
) -> Result<Vec<FileDiffRs>, String> {
    let matches = find_pattern_in_files_rs(pattern_str, files, inside, not_inside)?;
    replace_matches(matches, replacement, apply, false)
}

pub(crate) fn replace_matches(
    matches: Vec<PatternMatchRs>,
    replacement: &str,
    apply: bool,
    strict: bool,
) -> Result<Vec<FileDiffRs>, String> {
    let mut by_file: FxHashMap<String, Vec<PatternMatchRs>> = FxHashMap::default();
    for m in matches {
        by_file.entry(m.file.clone()).or_default().push(m);
    }

    let mut file_keys: Vec<String> = by_file.keys().cloned().collect();
    file_keys.sort();

    // Phase 1: plan.
    let mut planned = Vec::new();
    for file in file_keys {
        let mut hits = by_file.remove(&file).unwrap_or_default();
        hits.sort_by_key(|h| (h.start_byte, std::cmp::Reverse(h.end_byte)));

        let old_text = std::fs::read_to_string(&file).map_err(|e| format!("{file}: {e}"))?;
        let mut ft = FileTransform::new(old_text.clone());
        let ext = Path::new(&file).extension().and_then(|e| e.to_str()).unwrap_or("py");
        let mut last_end = 0usize;
        let mut count = 0usize;
        for h in hits {
            if h.start_byte < last_end {
                continue; // skip nested/overlapping match
            }
            if old_text.get(h.start_byte..h.end_byte) != Some(h.matched_text.as_str()) {
                return Err(format!("{file}: source changed during matching; nothing written"));
            }
            let repl = interpolate_replacement(replacement, &h.captures, strict)?;
            ft.replace_match(h.start_byte, h.end_byte, repl, ext);
            last_end = h.end_byte;
            count += 1;
        }
        if count == 0 {
            continue;
        }
        let Some(new_text) = ft.apply() else {
            return Err(format!("{file}: replacements overlap; nothing written"));
        };
        if new_text == old_text {
            continue;
        }
        if !crate::validate_syntax_rs(&new_text, ext, false) {
            return Err(format!(
                "The replacement would leave {file} unparseable; nothing written"
            ));
        }
        planned.push(PlannedEdit { file, original: old_text, updated: new_text, replacements: count });
    }
    finish_edits(planned, apply)
}

struct PlannedEdit {
    file: String,
    original: String,
    updated: String,
    replacements: usize,
}

/// Fail rather than breaking a symlink or overwriting a changed source.
pub(crate) fn save_edit(path: &Path, original: &str, updated: &str) -> Result<(), String> {
    if !path.symlink_metadata().is_ok_and(|meta| meta.is_file())
        || !std::fs::read(path).is_ok_and(|bytes| bytes == original.as_bytes())
    {
        return Err(format!("{}: source changed or not a regular file", path.display()));
    }
    write_file_atomic_rs(path, updated)
}

/// Rename and replace share the same publication and rollback behavior.
fn finish_edits(mut planned: Vec<PlannedEdit>, apply: bool) -> Result<Vec<FileDiffRs>, String> {
    planned.sort_by(|a, b| a.file.cmp(&b.file));
    if apply {
        for (i, edit) in planned.iter().enumerate() {
            if let Err(mut error) = save_edit(Path::new(&edit.file), &edit.original, &edit.updated) {
                for prev in planned[..i].iter().rev() {
                    if let Err(e) = save_edit(Path::new(&prev.file), &prev.updated, &prev.original) {
                        error.push_str(&format!("\nRollback failed: {e}"));
                    }
                }
                return Err(error);
            }
        }
    }
    Ok(planned
        .into_iter()
        .map(|edit| FileDiffRs {
            diff: unified_diff_rs(&edit.file, &edit.original, &edit.updated),
            file: edit.file,
            replacements: edit.replacements,
        })
        .collect())
}

/// Whether a file's text was parseable before an edit and no longer is.
///
/// A file that already had syntax errors cannot be judged, so only a clean
/// file that the edit breaks counts.
pub fn edit_breaks_syntax_rs(before: &str, after: &str, ext: &str) -> bool {
    crate::validate_syntax_rs(before, ext, false) && !crate::validate_syntax_rs(after, ext, false)
}

/// Replace a file's contents through a temporary sibling and a rename, so a
/// reader never observes a truncated file and a failed write leaves the
/// original in place.
pub fn write_file_atomic_rs(path: &Path, contents: &str) -> Result<(), String> {
    use std::io::Write;
    static COUNTER: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let seq = COUNTER.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let tmp = path.with_file_name(format!(".emend-tmp-{}-{seq}", std::process::id()));
    let mut output = std::fs::File::create_new(&tmp)
        .map_err(|e| format!("failed to create temporary file for {}: {e}", path.display()))?;
    let write = || -> std::io::Result<()> {
        if let Ok(meta) = std::fs::metadata(path) {
            output.set_permissions(meta.permissions())?;
        }
        output.write_all(contents.as_bytes())?;
        drop(output);
        std::fs::rename(&tmp, path)
    };
    write().map_err(|e| {
        let _ = std::fs::remove_file(&tmp);
        format!("failed to write {}: {e}", path.display())
    })
}

/// Whether `name` can be written where an identifier is expected.
fn is_identifier_like(name: &str) -> bool {
    let mut chars = name.chars();
    match chars.next() {
        Some(c) if c.is_alphabetic() || c == '_' || c == '$' => {}
        _ => return false,
    }
    chars.all(|c| c.is_alphanumeric() || c == '_' || c == '$')
}

/// Tree-sitter can accept reserved words in declaration slots (for example
/// Python's `def class(x):`). Apply the same guard to both rename frontends.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn is_reserved_binding(ext: &str, name: &str, member: bool) -> bool {
    let cfg = config_for_ext(ext);
    if member && cfg.language.allow_keyword_members {
        return false;
    }
    let reserved = cfg.language.reserved_bindings.as_ref().unwrap_or(&cfg.trace.keywords);
    reserved.iter().any(|kw| kw == name)
}

/// The qualified name of the definition that `symbol_path` names in an
/// indexed file: exactly `<module><sep><path>`, never a same-named member of
/// another scope.
fn definition_qn_for_path(
    resolver: &ScopeResolver,
    file: &Path,
    symbol_path: &[String],
    sep: &str,
) -> Result<String, String> {
    let suffix = symbol_path.join(sep);
    let not_found = || format!("Symbol {} not found in {}", symbol_path.join("."), file.display());
    let scope = resolver.file_scopes.get(file).ok_or_else(not_found)?;
    let module = resolver.module_name_for_file(file);
    let exact = if module.is_empty() {
        suffix.clone()
    } else {
        format!("{module}{sep}{suffix}")
    };
    if scope.definitions.iter().any(|(qn, _)| qn.name == exact) {
        return Ok(exact);
    }
    Err(not_found())
}

/// Scope-aware cross-file symbol rename in pure Rust.
///
/// Every file is planned and checked before any file is written: a name
/// collision, a reference whose binding would change, a file that cannot be
/// read or would stop parsing aborts the whole rename with nothing written.
pub fn rename_symbol_in_project_rs(
    project_root: &Path,
    file_path: &Path,
    symbol_path: &[String],
    new_name: &str,
    apply: bool,
) -> Result<Vec<FileDiffRs>, String> {
    if symbol_path.is_empty() {
        return Err("rename needs a symbol (file.py::Symbol)".to_string());
    }
    if !is_identifier_like(new_name) {
        return Err(format!("Invalid new name {new_name:?}: not an identifier"));
    }
    let project_root_buf =
        std::fs::canonicalize(project_root).unwrap_or_else(|_| project_root.to_path_buf());
    let project_root = project_root_buf.as_path();
    let abs_file = std::fs::canonicalize(file_path)
        .map_err(|e| format!("{}: {e}", file_path.display()))?;
    let ext = abs_file
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("py");
    let cfg = config_for_ext(ext);
    if cfg.language.compiler_references {
        return Err(format!("{} rename is unsupported by the native binary", cfg.language.name));
    }
    if is_reserved_binding(ext, new_name, symbol_path.len() > 1) {
        return Err(format!("Invalid new name {new_name:?}: reserved word"));
    }
    let source = std::fs::read_to_string(&abs_file)
        .map_err(|e| format!("{}: {e}", abs_file.display()))?;
    let tree =
        parse_by_extension(&source, ext).ok_or_else(|| "Failed to parse target file".to_string())?;

    let mut resolver = ScopeResolver::new(cfg.clone(), project_root.to_path_buf());
    resolver.index_file(&abs_file, &source, &tree);
    let target_qn = definition_qn_for_path(
        &resolver,
        &abs_file,
        symbol_path,
        &cfg.qualified_names.module_separator,
    )?;

    // Collect candidate project files of the same language
    let exts: Vec<&str> = cfg.language.file_extensions.iter().map(String::as_str).collect();
    let all_files = crate::scanner::collect_files(project_root, &exts, crate::scanner::SKIP_DIRS);
    let old_leaf = symbol_path.last().map(String::as_str).unwrap_or("");

    // Phase 1: plan every file. Nothing is written until all of them succeed.
    let mut planned = Vec::new();
    for f in all_files {
        let bytes = std::fs::read(&f).map_err(|e| format!("{}: {e}", f.display()))?;
        if memchr::memmem::find(&bytes, old_leaf.as_bytes()).is_none() {
            continue;
        }
        let content = String::from_utf8(bytes).map_err(|_| {
            format!(
                "{}: mentions {old_leaf:?} but is not valid UTF-8; rename aborted, nothing written",
                f.display()
            )
        })?;
        let f_ext = f.extension().and_then(|e| e.to_str()).unwrap_or(ext);
        let ftree = parse_by_extension(&content, f_ext).ok_or_else(|| {
            format!("{}: cannot be parsed; rename aborted, nothing written", f.display())
        })?;
        let mut r = ScopeResolver::new(cfg.clone(), project_root.to_path_buf());
        r.index_file(&f, &content, &ftree);
        let updated = r
            .rename_symbol_content_rs(&f, &content, &target_qn, new_name)
            .map_err(|e| format!("{e}; rename aborted, nothing written"))?;
        if updated == content {
            continue;
        }
        if edit_breaks_syntax_rs(&content, &updated, f_ext) {
            return Err(format!(
                "Renaming to {new_name:?} would leave {} unparseable; nothing written",
                f.display()
            ));
        }
        planned.push(PlannedEdit {
            file: f.to_string_lossy().into_owned(),
            original: content,
            updated,
            replacements: 1,
        });
    }
    finish_edits(planned, apply)
}

// ---------------------------------------------------------------------------
// Exact selector resolution (`file.py::Class.method[component][accessor]`)
// ---------------------------------------------------------------------------

/// Resolve `symbol_path` to exactly the definition it names.
///
/// The path is rooted at module level and every segment must match, so
/// `["K", "p"]` is the `p` defined directly in `K`, never `K` itself and never
/// another `p`. Returns `None` when no such definition exists.
pub fn resolve_symbol_rs(source: &str, symbol_path: &[String], ext: &str) -> Option<RustSymbol> {
    let mut level = collect_symbols_from_source(source, usize::MAX, &None, ext);
    if config_for_ext(ext).symbols.namespaces.is_some() {
        return level.into_iter().find(|sym| sym.path == symbol_path);
    }
    let mut found = None;
    for name in symbol_path {
        let next = level
            .into_iter()
            .find(|s| s.kind != "reference" && s.name == *name)?;
        level = next.children.clone();
        found = Some(next);
    }
    found
}

fn symbol_not_found(symbol_path: &[String], file_path: &str) -> String {
    format!("Symbol {} not found in {file_path}", symbol_path.join("."))
}

/// Resolve a selector's symbol or explain that it does not exist.
pub fn require_symbol_rs(
    source: &str,
    symbol_path: &[String],
    ext: &str,
    file_path: &str,
) -> Result<RustSymbol, String> {
    if config_for_ext(ext).symbols.namespaces.is_some() {
        let mut matches = collect_symbols_from_source(source, usize::MAX, &Some(symbol_path.to_vec()), ext)
            .into_iter()
            .filter(|sym| sym.path == symbol_path);
        let first = matches
            .next()
            .ok_or_else(|| symbol_not_found(symbol_path, file_path))?;
        if matches.next().is_some() {
            return Err(format!(
                "Ambiguous declaration {} in {file_path}",
                symbol_path.join(".")
            ));
        }
        return Ok(first);
    }
    resolve_symbol_rs(source, symbol_path, ext)
        .ok_or_else(|| symbol_not_found(symbol_path, file_path))
}

fn symbol_byte_range(sym: &RustSymbol) -> Result<(usize, usize), String> {
    match (sym.start_byte, sym.end_byte) {
        (Some(s), Some(e)) if s <= e => Ok((s, e)),
        _ => Err(format!("Symbol {} has no source range", sym.name)),
    }
}

/// Byte ranges of string literals in `source`, whose contents must not be re-indented.
fn string_literal_ranges(source: &str, ext: &str) -> Vec<(usize, usize)> {
    let Some(tree) = parse_by_extension(source, ext) else {
        return Vec::new();
    };
    let string_kind = config_for_ext(ext).pattern_matching.string.as_str();
    let mut ranges = Vec::new();
    let mut stack = vec![tree.root_node()];
    while let Some(node) = stack.pop() {
        if node.kind() == string_kind {
            ranges.push((node.start_byte(), node.end_byte()));
            continue;
        }
        let mut cursor = node.walk();
        stack.extend(node.children(&mut cursor));
    }
    ranges
}

/// The source of a symbol (decorators included) with its own indentation
/// removed from every line, as `emend find file.py::Sym --output code` prints
/// it. Lines inside string literals keep their text.
pub fn symbol_source_rs(source: &str, sym: &RustSymbol, ext: &str) -> Result<String, String> {
    let (start, end) = symbol_byte_range(sym)?;
    let bytes = source.as_bytes();
    let line_start = bytes[..start]
        .iter()
        .rposition(|&b| b == b'\n')
        .map_or(0, |i| i + 1);
    let prefix = &source[line_start..start];
    let mut code = String::with_capacity(end - start + 1);
    if prefix.trim().is_empty() && !prefix.is_empty() {
        let protected = string_literal_ranges(source, ext);
        let mut pos = start;
        while pos < end {
            let line_end = bytes[pos..end]
                .iter()
                .position(|&b| b == b'\n')
                .map_or(end, |i| pos + i + 1);
            let inside_string = protected.iter().any(|&(s, e)| s < pos && pos < e);
            let line = &source[pos..line_end];
            if pos != start && !inside_string {
                code.push_str(line.strip_prefix(prefix).unwrap_or(line));
            } else {
                code.push_str(line);
            }
            pos = line_end;
        }
    } else {
        code.push_str(&source[start..end]);
    }
    if !code.ends_with('\n') {
        code.push('\n');
    }
    Ok(code)
}

/// The range to delete when removing a symbol: the symbol itself, widened to
/// whole lines when nothing else shares its first and last line.
pub fn symbol_removal_range_rs(source: &str, sym: &RustSymbol) -> Result<(usize, usize), String> {
    let (start, end) = symbol_byte_range(sym)?;
    let bytes = source.as_bytes();
    let line_start = bytes[..start]
        .iter()
        .rposition(|&b| b == b'\n')
        .map_or(0, |i| i + 1);
    let line_end = bytes[end..]
        .iter()
        .position(|&b| b == b'\n')
        .map_or(bytes.len(), |i| end + i + 1);
    if source[line_start..start].trim().is_empty() && source[end..line_end].trim().is_empty() {
        Ok((line_start, line_end))
    } else {
        Ok((start, end))
    }
}

/// Explain why a component could not be located (mirrors the Python CLI).
fn component_not_found(source: &str, sel: &ParsedSelector, ext: &str) -> String {
    let component = sel.component.as_deref().unwrap_or("");
    let Some(sym) = resolve_symbol_rs(source, &sel.symbol_path, ext) else {
        return symbol_not_found(&sel.symbol_path, &sel.file_path);
    };
    let is_function = matches!(
        sym.kind.as_str(),
        "function" | "async_function" | "method" | "async_method"
    );
    if sym.kind == "class" && matches!(component, "params" | "returns") {
        return format!("Component '{component}' not valid for ClassDef");
    }
    if is_function && component == "bases" {
        return format!("Component '{component}' not valid for FunctionDef");
    }
    format!(
        "Component '{component}' not found or not valid for symbol {}",
        sel.symbol_path.join(".")
    )
}

/// Byte range of the selector's component, or an error naming what is missing.
pub fn require_component_range_rs(
    source: &str,
    sel: &ParsedSelector,
    ext: &str,
) -> Result<(usize, usize), String> {
    let component = sel
        .component
        .as_deref()
        .ok_or_else(|| "selector has no [component]".to_string())?;
    if sel.symbol_path.is_empty() {
        return Err(format!("Component '{component}' requires a symbol path"));
    }
    // The range resolver already checks the exact path. Only collect symbol
    // metadata for a missing field, to explain the failure.
    get_symbol_component_range_rs(source, &sel.symbol_path, component, sel.accessor.as_ref(), ext)?
        .ok_or_else(|| component_not_found(source, sel, ext))
}

/// The text of a selector's component, as `emend find file.py::Sym[comp]` prints it.
pub fn component_text_rs(source: &str, sel: &ParsedSelector, ext: &str) -> Result<String, String> {
    let (start, end) = require_component_range_rs(source, sel, ext)?;
    let component = sel.component.as_deref().unwrap_or("");
    if component == "returns" && start == end {
        return Err(format!(
            "Function {} has no return annotation",
            sel.symbol_path.join(".")
        ));
    }
    let raw = source
        .get(start..end)
        .ok_or_else(|| "component range is not on a character boundary".to_string())?;
    Ok(match component {
        "returns" => {
            let prefix = config_for_ext(ext).symbols.return_type_prefix();
            raw.trim().trim_start_matches(prefix.trim()).trim().to_string()
        }
        "body" => raw.trim_matches('\n').trim_end().to_string(),
        _ => raw.trim().to_string(),
    })
}

// ---------------------------------------------------------------------------
// Selector edits: set / add / remove a component or remove a symbol
// ---------------------------------------------------------------------------

/// An edit addressed by an extended selector.
#[derive(Debug, Clone, Copy)]
pub enum SelectorEdit<'a> {
    /// Replace the component's text.
    Set(&'a str),
    /// Append one item to a list component (`params`, `decorators`, `bases`).
    Add(&'a str),
    /// Remove the component, the addressed item, or (with no component) the symbol.
    Remove,
}

fn is_blank(b: u8) -> bool {
    matches!(b, b' ' | b'\t')
}

fn is_space(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\n' | b'\r')
}

/// The whitespace that starts the line containing `pos`.
fn line_indent(source: &str, pos: usize) -> &str {
    let bytes = source.as_bytes();
    let line_start = bytes[..pos]
        .iter()
        .rposition(|&b| b == b'\n')
        .map_or(0, |i| i + 1);
    let indent_end = bytes[line_start..]
        .iter()
        .position(|&b| !is_blank(b))
        .map_or(bytes.len(), |i| line_start + i);
    &source[line_start..indent_end]
}

/// Byte ranges of the items of a list component, in source order.
///
/// Reuses the accessor lookup of `get_symbol_component_range_rs` (item `0`,
/// `1`, ...) so the notion of an item is the same one `[component][N]` uses.
fn component_item_ranges(
    source: &str,
    sel: &ParsedSelector,
    component: &str,
    ext: &str,
) -> Vec<(usize, usize)> {
    let mut items: Vec<(usize, usize)> = Vec::new();
    for index in 0.. {
        let accessor = crate::syntax::SelectorAccessor::Int(index);
        match get_symbol_component_range_rs(
            source,
            &sel.symbol_path,
            component,
            Some(&accessor),
            ext,
        ) {
            // An empty range is the "where it would go" answer for a class
            // without parentheses, not an item.
            Ok(Some((start, end))) if start < end && items.last() != Some(&(start, end)) => {
                items.push((start, end));
            }
            _ => break,
        }
    }
    items
}

fn set_component_edit(
    source: &str,
    sel: &ParsedSelector,
    component: &str,
    value: &str,
    ext: &str,
    transform: &mut FileTransform,
) -> Result<(), String> {
    let (start, end) = require_component_range_rs(source, sel, ext)?;
    let bytes = source.as_bytes();
    let stripped = value.trim();
    let whole = sel.accessor.is_none();
    let cfg = &config_for_ext(ext).symbols;
    let replacement = match component {
        "returns" if stripped.is_empty() => String::new(),
        "returns" if cfg.untyped_extensions.iter().any(|e| e.eq_ignore_ascii_case(ext)) => {
            return Err(format!("Return type annotations are unsupported in .{ext} files"));
        }
        "returns" if !stripped.starts_with(cfg.return_type_prefix().trim()) => {
            format!("{}{stripped}", cfg.return_type_prefix())
        }
        "decorators" if whole && stripped.is_empty() => {
            return Err("Use `rm` to remove decorators".to_string());
        }
        "decorators" => {
            let indent = line_indent(source, start);
            let decorator = if stripped.contains('\n') {
                stripped.replace('\n', &format!("\n{indent}"))
            } else if stripped.starts_with('@') {
                stripped.to_string()
            } else {
                format!("@{stripped}")
            };
            if whole && start == end {
                // No decorators yet: the range is the start of the definition.
                format!("{decorator}\n{indent}")
            } else {
                decorator
            }
        }
        "body" if stripped.is_empty() => {
            return Err("Cannot set an empty body".to_string());
        }
        "body" if cfg.body_delimiters.is_some() => {
            let [open, close] = cfg.body_delimiters.as_ref().unwrap();
            let old = source[start..end].trim();
            if !old.starts_with(open) || !old.ends_with(close) {
                return Err(format!("Expected a {open}...{close} block"));
            }
            if stripped.starts_with(open) && stripped.ends_with(close) {
                stripped.to_owned()
            } else if old.contains('\n') || stripped.contains('\n') {
                let indent = line_indent(source, start);
                let inner = old.lines().skip(1).find(|l| !l.trim().is_empty())
                    .map(|l| &l[..l.len() - l.trim_start().len()])
                    .filter(|i| i.len() > indent.len())
                    .map_or_else(|| format!("{indent}    "), str::to_owned);
                let lines = stripped.replace('\n', &format!("\n{inner}"));
                format!("{open}\n{inner}{lines}\n{indent}{close}")
            } else {
                format!("{open} {stripped} {close}")
            }
        }
        "body" if start > 0 && bytes[start - 1] != b'\n' && bytes[start - 1] != b'\r' => {
            // The body range of an inline suite begins *after* its header.
            // Only replace that range, without reindenting the declaration.
            if stripped.contains(['\n', '\r']) {
                return Err(format!(
                    "Cannot put a multiline body in the inline declaration {}",
                    sel.symbol_path.join(".")
                ));
            }
            stripped.to_owned()
        }
        "body" if !value.starts_with('\n') => {
            // The range starts at the first body line; keep that line's indentation.
            let indent = line_indent(source, start);
            if indent.is_empty() {
                return Err(format!(
                    "Cannot set the body of {}: it is not an indented block",
                    sel.symbol_path.join(".")
                ));
            }
            let sep = format!("\n{indent}");
            format!("{indent}{}", stripped.replace('\n', &sep))
        }
        "bases" if whole && start == end && (start == 0 || bytes[start - 1] != b'(') => {
            // `class K:` has no parentheses to write between.
            if stripped.is_empty() {
                String::new()
            } else {
                format!("({stripped})")
            }
        }
        _ => value.to_string(),
    };
    transform.replace_range(start, end, replacement);
    Ok(())
}

fn add_component_edit(
    source: &str,
    sel: &ParsedSelector,
    component: &str,
    value: &str,
    ext: &str,
    transform: &mut FileTransform,
) -> Result<(), String> {
    if !matches!(component, "params" | "decorators" | "bases") {
        return Err(if component == "imports" {
            "Adding imports is not supported by the native binary".to_string()
        } else {
            format!("Component '{component}' is not a list component")
        });
    }
    if sel.accessor.is_some() {
        return Err("add takes a list component without an [accessor]".to_string());
    }
    if sel.pseudo_class.is_some() {
        return Err(
            "Parameter kinds (:KEYWORD_ONLY, ...) are not supported by the native binary"
                .to_string(),
        );
    }
    let mut item = value.trim();
    if component == "decorators" {
        item = item.trim_start_matches('@').trim();
    }
    if item.is_empty() {
        return Err("Nothing to add: the value is empty".to_string());
    }
    let (start, end) = require_component_range_rs(source, sel, ext)?;
    let bytes = source.as_bytes();
    let items = component_item_ranges(source, sel, component, ext);

    let Some(&(_, last_end)) = items.last() else {
        if source[start..end].trim().len() > 0 {
            return Err(format!(
                "Cannot add to '{component}' of {}: unrecognised existing content",
                sel.symbol_path.join(".")
            ));
        }
        let text = match component {
            "decorators" => format!("@{item}\n{}", line_indent(source, start)),
            "bases" if start == 0 || bytes[start - 1] != b'(' => format!("({item})"),
            _ => item.to_string(),
        };
        transform.replace_range(start, end, text);
        return Ok(());
    };

    match component {
        "decorators" => {
            let indent = line_indent(source, last_end);
            transform.insert_after(last_end, format!("\n{indent}@{item}"));
        }
        "params" => {
            // `/` and bare `*` separators are not items here; with one after
            // the last parameter the position of a new parameter changes its
            // kind, so leave those signatures to the Python CLI.
            let tail = &source[last_end..end];
            if tail.bytes().any(|b| !is_space(b) && b != b',') {
                return Err(format!(
                    "Cannot add a parameter to {}: its signature ends with a separator \
                     or comment; not supported by the native binary",
                    sel.symbol_path.join(".")
                ));
            }
            // `**kwargs` must stay last.
            match items.iter().find(|&&(s, e)| source[s..e].starts_with("**")) {
                Some(&(kwargs_start, _)) => {
                    transform.insert_before(kwargs_start, format!("{item}, "));
                }
                None => transform.insert_after(last_end, format!(", {item}")),
            }
        }
        _ => transform.insert_after(last_end, format!(", {item}")),
    }
    Ok(())
}

fn remove_component_edit(
    source: &str,
    sel: &ParsedSelector,
    component: &str,
    ext: &str,
    transform: &mut FileTransform,
) -> Result<(), String> {
    if matches!(component, "body" | "proof" | "statement") {
        return Err(format!("Cannot remove {component} component"));
    }
    let (start, end) = require_component_range_rs(source, sel, ext)?;
    let bytes = source.as_bytes();
    let len = bytes.len();

    if sel.accessor.is_none() {
        if component == "bases" {
            // Take the parentheses with the last base.
            let mut i = start;
            while i > 0 && is_blank(bytes[i - 1]) {
                i -= 1;
            }
            let mut j = end;
            while j < len && is_blank(bytes[j]) {
                j += 1;
            }
            if i > 0 && bytes[i - 1] == b'(' && j < len && bytes[j] == b')' {
                transform.remove_range(i - 1, j + 1);
                return Ok(());
            }
        }
        transform.remove_range(start, end);
        return Ok(());
    }

    // One item of a list: take its separating comma with it.
    let mut i = end;
    while i < len && is_space(bytes[i]) {
        i += 1;
    }
    if i < len && bytes[i] == b',' {
        let mut j = i + 1;
        while j < len && is_blank(bytes[j]) {
            j += 1;
        }
        transform.remove_range(start, j);
        return Ok(());
    }
    let mut i = start;
    while i > 0 && is_space(bytes[i - 1]) {
        i -= 1;
    }
    if i > 0 && bytes[i - 1] == b',' {
        let mut j = i - 1;
        while j > 0 && is_blank(bytes[j - 1]) {
            j -= 1;
        }
        transform.remove_range(j, end);
        return Ok(());
    }
    if component == "decorators" {
        // A decorator owns its whole line.
        let mut i = start;
        while i > 0 && !matches!(bytes[i - 1], b'\n' | b'\r') {
            i -= 1;
        }
        let mut j = end;
        while j < len && is_blank(bytes[j]) {
            j += 1;
        }
        if j < len && bytes[j] == b'\r' {
            j += 1;
        }
        if j < len && bytes[j] == b'\n' {
            j += 1;
        }
        transform.remove_range(i, j);
        return Ok(());
    }
    transform.remove_range(start, end);
    Ok(())
}

/// Resolve every selector against a single snapshot. Both frontends use the
/// same delimiters, indentation and return annotation syntax.
pub fn set_components_rs(
    source: &str,
    selectors: &[ParsedSelector],
    value: &str,
    ext: &str,
) -> Result<String, String> {
    let first = selectors.first().ok_or("Expected a component selector")?;
    if config_for_ext(ext).symbols.namespaces.is_some() {
        return crate::namespaces::set_components(source, selectors, value, ext);
    }
    let mut transform = FileTransform::new(source.to_string());
    for sel in selectors {
        let component = sel.component.as_deref().ok_or("Expected a component")?;
        set_component_edit(source, sel, component, value, ext, &mut transform)?;
    }
    let updated = transform.apply().ok_or("Overlapping component edits")?;
    if !crate::validate_syntax_rs(&updated, ext, false) {
        return Err(format!("The edit would leave {} unparseable; nothing written", first.file_path));
    }
    Ok(updated)
}

/// Apply `edit` to the code addressed by `sel` and return the new file text.
///
/// The result is refused when it turns a file that parsed into one that does
/// not, and for selector/operation combinations this implementation does not
/// cover; it never returns a best-effort text.
pub fn edit_selector_rs(
    source: &str,
    sel: &ParsedSelector,
    ext: &str,
    edit: SelectorEdit<'_>,
) -> Result<String, String> {
    if sel.line_start.is_some() {
        return Err("Line selectors (file.py:10-20) cannot be edited by the native binary".to_string());
    }
    if sel.symbol_path.is_empty() {
        return Err(format!(
            "selector for {} must name a symbol (file.py::Symbol)",
            sel.file_path
        ));
    }
    let mut transform = FileTransform::new(source.to_string());
    match (sel.component.as_deref(), edit) {
        (None, SelectorEdit::Remove) => {
            let sym = require_symbol_rs(source, &sel.symbol_path, ext, &sel.file_path)?;
            let (start, end) = symbol_removal_range_rs(source, &sym)?;
            transform.remove_range(start, end);
        }
        (None, _) => {
            require_symbol_rs(source, &sel.symbol_path, ext, &sel.file_path)?;
            return Err(
                "Editing a whole symbol is not supported by the native binary; \
                 name a component such as [body] or [params]"
                    .to_string(),
            );
        }
        (Some(_), SelectorEdit::Set(value)) => {
            return set_components_rs(source, std::slice::from_ref(sel), value, ext);
        }
        (Some(component), SelectorEdit::Add(value)) => {
            add_component_edit(source, sel, component, value, ext, &mut transform)?;
        }
        (Some(component), SelectorEdit::Remove) => {
            remove_component_edit(source, sel, component, ext, &mut transform)?;
        }
    }
    let updated = transform
        .apply()
        .ok_or_else(|| "Failed to apply edit (overlapping ranges)".to_string())?;
    if edit_breaks_syntax_rs(source, &updated, ext) {
        return Err(format!(
            "The edit would leave {} unparseable; nothing written",
            sel.file_path
        ));
    }
    Ok(updated)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pure_rust_pattern_compile_and_replace() {
        let tmp = std::env::temp_dir().join(format!(
            "emend_refactor_test_{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&tmp);
        std::fs::create_dir_all(&tmp).unwrap();
        let sample = tmp.join("app.py");
        std::fs::write(&sample, "def run(x):\n    print(x)\n    print('hi')\n").unwrap();

        let files = vec![sample.to_string_lossy().into_owned()];
        let hits = find_pattern_in_files_rs("print($MSG)", &files, Some("def"), None).unwrap();
        assert_eq!(hits.len(), 2);
        assert_eq!(hits[0].captures.get("MSG").map(String::as_str), Some("x"));

        let diffs = replace_pattern_in_files_rs(
            "print($MSG)",
            "logger.info($MSG)",
            &files,
            Some("def"),
            None,
            true,
        )
        .unwrap();
        assert_eq!(diffs.len(), 1);
        assert_eq!(diffs[0].replacements, 2);
        let after = std::fs::read_to_string(&sample).unwrap();
        assert!(after.contains("logger.info(x)"));
        assert!(after.contains("logger.info('hi')"));

        let _ = std::fs::remove_dir_all(&tmp);
    }
}
