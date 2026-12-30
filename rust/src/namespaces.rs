//! Declarations scoped by sibling commands (e.g. Lean namespace/section/end).
//! Keep the qualified path on each declaration. Reopened namespaces have no
//! single source span and must never become editable synthetic symbols.
use crate::scope::{LanguageConfig, NamespaceConfig, SymbolsSection};
use crate::symbols::{node_text, RustSymbol};
use tree_sitter::Node;

struct Declaration<'a> {
    outer: Node<'a>,
    inner: Node<'a>,
    path: Vec<String>,
    ambiguous: bool,
}

pub(crate) fn segments(name: &str) -> impl Iterator<Item = &str> {
    let mut quoted = false;
    name.split(move |c| {
        match c {
            '«' => quoted = true,
            '»' => quoted = false,
            _ => {}
        }
        c == '.' && !quoted
    })
    .filter(|s| !s.is_empty())
}

/// Walk iteratively because a broken command can nest thousands of terms.
/// Treat strings as opaque tokens and skip comments.
fn tokens<'a>(
    root: Node<'a>,
    after: usize,
    cfg: &'a LanguageConfig,
) -> impl Iterator<Item = Node<'a>> {
    let mut cursor = root.walk();
    let mut done = false;
    std::iter::from_fn(move || {
        while !done {
            let node = cursor.node();
            let visit = node.end_byte() > after && (!node.is_extra() || node.is_error());
            if visit
                && !cfg.cfg.string_nodes.iter().any(|k| k == node.kind())
                && cursor.goto_first_child()
            {
                continue;
            }
            while !cursor.goto_next_sibling() {
                if !cursor.goto_parent() {
                    done = true;
                    break;
                }
            }
            if visit && !node.byte_range().is_empty() {
                return Some(node);
            }
        }
        None
    })
}

#[derive(Default)]
struct Scopes {
    path: Vec<String>,
    depths: Vec<usize>,
}

impl Scopes {
    fn update(&mut self, node: Node, source: &[u8], cfg: &SymbolsSection, ns: &NamespaceConfig) {
        let name = node.child_by_field_name(cfg.name_field());
        let kind = node.kind();
        if kind == ns.open {
            // Each segment opens one scope. A.B can be closed with either
            // end A.B or separate end B and end A.
            if let Some(name) = name {
                for part in segments(node_text(name, source)) {
                    self.depths.push(self.path.len());
                    self.path.push(part.to_owned());
                }
            }
            return;
        }
        // Like namespaces, "section A.B" opens one scope per segment.
        let count = || name.map_or(1, |n| segments(node_text(n, source)).count());
        if ns.unqualified_scopes.iter().any(|n| n == kind) {
            self.depths
                .extend(std::iter::repeat_n(self.path.len(), count()));
        } else if kind == ns.close {
            for _ in 0..count() {
                if let Some(depth) = self.depths.pop() {
                    self.path.truncate(depth);
                }
            }
        }
    }

    /// Unsupported syntax can swallow a following scope command. Consider
    /// only column-zero tokens in damaged commands, outside comments and
    /// strings. Reparse the line and require a complete scope command.
    fn recover(&mut self, outer: Node, source: &[u8], cfg: &LanguageConfig, ns: &NamespaceConfig) {
        for node in
            tokens(outer, outer.start_byte(), cfg).filter(|n| n.start_position().column == 0)
        {
            let token = node_text(node, source);
            if token != ns.open
                && token != ns.close
                && !ns.unqualified_scopes.iter().any(|s| s == token)
            {
                continue;
            }
            let line = source[node.start_byte()..]
                .split(|&b| b == b'\n')
                .next()
                .unwrap();
            let Some(tree) = reparse(node, line) else {
                continue;
            };
            let root = tree.root_node();
            let mut walk = root.walk();
            let mut commands = root.named_children(&mut walk).filter(|c| !c.is_extra());
            if let (Some(cmd), None) = (commands.next(), commands.next()) {
                if cmd.kind() == token {
                    self.update(cmd, line, &cfg.symbols, ns);
                }
            }
        }
    }

    fn declaration<'a>(
        &self,
        outer: Node<'a>,
        source: &[u8],
        cfg: &SymbolsSection,
        ns: &NamespaceConfig,
    ) -> Option<Declaration<'a>> {
        let inner = outer
            .named_children(&mut outer.walk())
            .find(|n| cfg.is_function_node(n.kind()) || n.kind() == cfg.class_node())?;
        let name = inner
            .child_by_field_name(cfg.name_field())
            .filter(|n| !n.is_missing() && !n.has_error())?;
        let mut parts = segments(node_text(name, source)).peekable();
        let mut path = if parts.peek().copied() == Some(ns.root.as_str()) {
            parts.next();
            Vec::new()
        } else {
            self.path.clone()
        };
        path.extend(parts.map(str::to_owned));
        (!path.is_empty()).then_some(Declaration {
            outer,
            inner,
            path,
            ambiguous: false,
        })
    }
}

fn reparse(node: Node, source: &[u8]) -> Option<tree_sitter::Tree> {
    let mut parser = tree_sitter::Parser::new();
    parser.set_language(&node.language()).ok()?;
    parser
        .parse(source, None)
        .filter(|t| !t.root_node().has_error())
}

type PathIndex = rustc_hash::FxHashMap<Vec<String>, usize>;

fn declarations<'a>(
    root: Node<'a>,
    source: &[u8],
    config: &LanguageConfig,
    ns: &NamespaceConfig,
) -> (Vec<Declaration<'a>>, PathIndex) {
    let cfg = &config.symbols;
    let mut out: Vec<Declaration> = Vec::new();
    let mut by_path = PathIndex::default();
    let mut scopes = Scopes::default();
    for outer in root.named_children(&mut root.walk()) {
        if cfg.definition_wrappers.iter().any(|n| n == outer.kind()) {
            if let Some(mut d) = scopes.declaration(outer, source, cfg, ns) {
                if let Some(i) = by_path.insert(d.path.clone(), out.len()) {
                    out[i].ambiguous = true;
                    d.ambiguous = true;
                }
                out.push(d);
            }
        }
        if outer.has_error() {
            scopes.recover(outer, source, config, ns);
        } else {
            scopes.update(outer, source, cfg, ns);
        }
    }
    (out, by_path)
}

// A field may include punctuation (e.g. both ":=" and the proof term).
fn field<'a>(node: Node<'a>, name: &str) -> Option<Node<'a>> {
    node.children_by_field_name(name, &mut node.walk())
        .find(|n| n.is_named() && !n.is_extra())
}

fn child<'a>(parent: Node<'a>, kind: &str) -> Option<Node<'a>> {
    parent
        .named_children(&mut parent.walk())
        .find(|n| n.kind() == kind)
}

/// An unindented command can become the first tactic of an empty block.
/// Replace just the block keyword with an equal-width hole in the parser
/// input. All consumers (including pattern rewrites) see the same boundaries,
/// and all byte offsets and captured text still refer to the original file.
fn repair_blocks(
    parser: &mut tree_sitter::Parser,
    root: Node,
    source: &[u8],
    cfg: &LanguageConfig,
    ns: &NamespaceConfig,
) -> Option<(tree_sitter::Tree, Vec<u8>)> {
    let mut repaired = None;
    let mut iter = tokens(root, 0, cfg).peekable();
    while let Some(token) = iter.next() {
        let Some(hole) = ns.block_placeholders.get(token.kind()) else {
            continue;
        };
        if token.byte_range().len() == hole.len()
            && iter
                .peek()
                .is_none_or(|next| next.start_position().column == 0)
        {
            repaired.get_or_insert_with(|| source.to_vec())[token.byte_range()]
                .copy_from_slice(hole.as_bytes());
        }
    }
    let bytes = repaired?;
    let tree = parser.parse(&bytes, None)?;
    Some((tree, bytes))
}

/// The enclosing term must already be open on the previous line. In
/// particular, a new parenthesized argument could be a macro command.
fn continues_term(mut token: Node, ns: &NamespaceConfig) -> bool {
    while let Some(parent) = token.parent() {
        if parent.start_byte() < token.start_byte() {
            return ns.multiline_terms.iter().any(|kind| kind == parent.kind());
        }
        token = parent;
    }
    false
}

/// An unknown command can still parse as an argument of a preceding term.
/// Do not give matchers or editors a range across a command boundary.
pub(crate) fn crosses_boundary(outer: Node, cfg: &LanguageConfig) -> bool {
    let Some(ns) = &cfg.symbols.namespaces else {
        return false;
    };
    if !cfg
        .symbols
        .definition_wrappers
        .iter()
        .any(|k| k == outer.kind())
    {
        return false;
    }
    outer.named_children(&mut outer.walk()).any(|inner| {
        field(inner, cfg.symbols.body_field()).is_some_and(|body| {
            body.start_position().row != body.end_position().row
                && tokens(body, body.start_byte(), cfg)
                    .skip(1)
                    .any(|n| n.start_position().column == 0 && !continues_term(n, ns))
        })
    })
}

/// An indented tactic can be split mid-line into a declaration and several
/// custom commands. Include the tail only if a fresh parse yields one clean
/// declaration with the same body start and consumes each of those nodes.
fn declaration_end<'a>(
    d: &Declaration<'a>,
    source: &[u8],
    config: &LanguageConfig,
    ns: &NamespaceConfig,
) -> Option<Node<'a>> {
    if d.ambiguous || crosses_boundary(d.outer, config) {
        return None;
    }
    let cfg = &config.symbols;
    let outer = d.outer;
    let mut last = outer
        .next_named_sibling()
        .filter(|n| {
            (n.is_error() || n.kind() == ns.continuation_node)
                && n.start_position().row == outer.end_position().row
        })
        .unwrap_or(outer);
    if last == outer && !outer.has_error() {
        return Some(outer);
    }
    while let Some(next) = last.next_named_sibling().filter(|n| {
        last.kind() == ns.continuation_node
            && n.kind() == ns.continuation_node
            && n.start_position().column > outer.start_position().column
    }) {
        last = next;
    }
    let body = field(d.inner, cfg.body_field())?;
    if body.end_byte() != outer.end_byte() {
        return None;
    }
    let mut fragment = std::borrow::Cow::Borrowed(&source[outer.start_byte()..last.end_byte()]);
    if last.is_error() || outer.has_error() {
        // A contextual keyword can be an error within the tactic or the start
        // of a sibling error. Elide only that token for the range check. The
        // grammar must consume its argument and the rest of the declaration.
        let first = body.named_child(0)?;
        let err = if last.is_error() { last } else { first };
        if !err.is_error() || err.start_position().row != err.end_position().row {
            return None;
        }
        let kw = err
            .children(&mut err.walk())
            .find(|n| ns.contextual_keywords.contains_key(n.kind()))?;
        let mut head = first;
        while let Some(child) = head.named_child(0) {
            head = child;
        }
        if node_text(head, source) != ns.contextual_keywords.get(kw.kind())?
            || kw.end_byte() >= last.end_byte()
            || kw.start_byte() < head.end_byte()
        {
            return None;
        }
        let offset = outer.start_byte();
        fragment.to_mut()[kw.start_byte() - offset..kw.end_byte() - offset].fill(b' ');
    }
    let tree = reparse(outer, &fragment)?;
    let command = tree.root_node().named_child(0)?;
    let inner = child(command, d.inner.kind())?;
    let parsed = field(inner, cfg.body_field())?;
    (command.kind() == outer.kind()
        && outer.start_byte() + parsed.start_byte() == body.start_byte()
        && parsed.end_byte() == fragment.len())
    .then_some(last)
}

pub(crate) fn collect(
    root: Node,
    source: &[u8],
    config: &LanguageConfig,
    ns: &NamespaceConfig,
    selector: &Option<Vec<String>>,
) -> Vec<RustSymbol> {
    let cfg = &config.symbols;
    let (items, _) = declarations(root, source, config, ns);
    items
        .into_iter()
        .filter(|d| selector.as_ref().is_none_or(|s| d.path.starts_with(s)))
        .map(|item| {
            // Names and line numbers are still useful for search when the
            // grammar cannot establish a byte range safe for editing.
            let end = declaration_end(&item, source, config, ns);
            let Declaration {
                outer, inner, path, ..
            } = item;
            let binders = child(inner, &ns.binders);
            let mut param_names = Vec::new();
            if let Some(binders) = binders {
                for binder in binders.named_children(&mut binders.walk()) {
                    if binder.kind() == config.pattern_matching.identifier {
                        param_names.push(node_text(binder, source).to_owned());
                    }
                    for name in binder.children_by_field_name(cfg.name_field(), &mut binder.walk())
                    {
                        param_names.push(node_text(name, source).to_owned());
                    }
                }
            }
            let attrs = outer
                .named_children(&mut outer.walk())
                .filter(|n| n.kind() == cfg.decorator_node())
                .map(|n| node_text(n, source).trim_start_matches('@').to_string())
                .collect();
            let start = outer.start_position();
            RustSymbol {
                name: path.last().unwrap().clone(),
                kind: inner.kind().to_string(),
                signature: binders.map(|n| node_text(n, source).to_owned()),
                returns: field(inner, cfg.return_type_field())
                    .map(|n| node_text(n, source).to_owned()),
                type_annotation: None,
                is_public: !child(outer, &ns.modifiers).is_some_and(|mods| {
                    mods.children(&mut mods.walk())
                        .any(|m| m.kind() == ns.private)
                }),
                line: start.row + 1,
                end_line: end.unwrap_or(outer).end_position().row + 1,
                col_offset: start.column,
                start_byte: Some(outer.start_byte()),
                end_byte: end.map(|n| n.end_byte()),
                children: vec![],
                path,
                depth: 0,
                decorators: attrs,
                decorator_line_start: child(outer, cfg.decorator_node())
                    .map(|n| n.start_position().row + 1),
                param_names,
                bases: vec![],
            }
        })
        .collect()
}

pub(crate) fn component(
    root: Node,
    source: &[u8],
    config: &LanguageConfig,
    ns: &NamespaceConfig,
    target: &[String],
    component: &str,
) -> Result<Option<(usize, usize)>, String> {
    let (items, by_path) = declarations(root, source, config, ns);
    let Some(&i) = by_path.get(target) else {
        return Ok(None);
    };
    let d = &items[i];
    let last = require_end(d, source, config, ns)?;
    Ok(component_range(d, last, &config.symbols, ns, component))
}

fn require_end<'a>(
    d: &Declaration<'a>,
    source: &[u8],
    config: &LanguageConfig,
    ns: &NamespaceConfig,
) -> Result<Node<'a>, String> {
    declaration_end(d, source, config, ns)
        .ok_or_else(|| format!("Ambiguous or incomplete declaration {}", d.path.join(".")))
}

/// Trivia around a new term must end inside the inserted bytes. In particular,
/// a line comment must not consume a following command on the same line.
fn only_trivia(root: Node, source: &str, mut start: usize, end: usize) -> bool {
    while start < end {
        start = end - source[start..end].trim_start().len();
        if start == end {
            break;
        }
        let Some(node) = root.named_descendant_for_byte_range(start, start + 1) else {
            return false;
        };
        if !node.is_extra() || node.has_error() || node.start_byte() != start {
            return false;
        }
        if node.end_byte() > end {
            return source[end..node.end_byte()].trim().is_empty();
        }
        start = node.end_byte();
    }
    start == end
}

/// Resolve every affected declaration on one snapshot, then check the same
/// selection on the result. Valid syntax alone can hide an extra command.
pub(crate) fn set_components(
    source: &str,
    selectors: &[crate::syntax::ParsedSelector],
    value: &str,
    ext: &str,
) -> Result<String, String> {
    let cfg = crate::scope::config_for_ext(ext);
    let ns = cfg
        .symbols
        .namespaces
        .as_ref()
        .ok_or("Expected declaration commands")?;
    let ranges = |text: &str, checking: bool| -> Result<Vec<(Span, Span)>, String> {
        let tree =
            crate::pattern::parse_by_extension(text, ext).ok_or("Cannot parse declarations")?;
        let bytes = text.as_bytes();
        let (items, by_path) = declarations(tree.root_node(), bytes, cfg, ns);
        selectors
            .iter()
            .map(|sel| {
                let component = sel.component.as_deref().ok_or("Expected a component")?;
                if sel.accessor.is_some() {
                    return Err("Declaration components do not support accessors".into());
                }
                let &i = by_path.get(&sel.symbol_path).ok_or_else(|| {
                    format!(
                        "Symbol {} not found in {}",
                        sel.symbol_path.join("."),
                        sel.file_path
                    )
                })?;
                let d = &items[i];
                let last = require_end(d, bytes, cfg, ns)?;
                let comp = component_range(d, last, &cfg.symbols, ns, component)
                    .ok_or_else(|| format!("No [{component}] in {}", sel.symbol_path.join(".")))?;
                // Recovery can represent a trailing block keyword as an
                // equal-width hole. It is a valid target, never a completed edit.
                if checking
                    && tree
                        .root_node()
                        .descendant_for_byte_range(comp.1.saturating_sub(1), comp.1)
                        .is_some_and(|n| ns.block_placeholders.contains_key(node_text(n, bytes)))
                {
                    return Err("Incomplete block".into());
                }
                Ok(((d.outer.start_byte(), last.end_byte()), comp))
            })
            .collect()
    };

    let mut before = ranges(source, false)?;
    before.sort_unstable();
    let mut edit = crate::transform::FileTransform::new(source.to_string());
    for &(_, (start, end)) in &before {
        edit.replace_range(start, end, value.to_owned());
    }
    let updated = edit.apply().ok_or("Overlapping declaration edits")?;
    const INVALID: &str = "The edit would not form a complete declaration component";
    let mut after = ranges(&updated, true).map_err(|_| INVALID)?;
    after.sort_unstable();
    let raw = crate::pattern::parse_raw(&updated, ext).ok_or(INVALID)?;
    let root = raw.root_node();

    // Walk in source order so each untouched gap has the same byte length
    // before and after. Each new span must account for exactly one component.
    let (mut old_end, mut new_end) = (0, 0);
    for ((_, (start, end)), &(_, (first, last))) in before.into_iter().zip(&after) {
        let new_start = new_end + (start - old_end);
        new_end = new_start + value.len();
        old_end = end;
        if !only_trivia(root, &updated, new_start, first)
            || !only_trivia(root, &updated, last, new_end)
        {
            return Err(INVALID.into());
        }
    }

    // declaration_end has already validated each changed command, including
    // contextual keywords. No other top-level command may acquire a parse error.
    if root.has_error() && crate::validate_syntax_rs(source, ext, false) {
        let mut commands = after.iter().map(|&(decl, _)| decl).peekable();
        for node in root.children(&mut root.walk()).filter(Node::has_error) {
            while commands
                .next_if(|&(_, end)| end <= node.start_byte())
                .is_some()
            {}
            let covered = commands
                .peek()
                .is_some_and(|&(start, end)| start <= node.start_byte() && node.end_byte() <= end);
            if !covered && crate::first_issue_node(node, &cfg.cfg.block_nodes).is_some() {
                return Err(INVALID.into());
            }
        }
        if root.is_error() {
            return Err(INVALID.into());
        }
    }
    Ok(updated)
}

type Span = (usize, usize);

fn component_range(
    d: &Declaration,
    last: Node,
    cfg: &SymbolsSection,
    ns: &NamespaceConfig,
    component: &str,
) -> Option<Span> {
    let n = match component {
        "proof" if !ns.proof_nodes.iter().any(|k| k == d.inner.kind()) => None,
        "proof" | "body" => field(d.inner, cfg.body_field()),
        "statement" => field(d.inner, cfg.return_type_field()),
        "binders" => child(d.inner, &ns.binders),
        "attributes" => {
            let mut cursor = d.outer.walk();
            let mut attrs = d
                .outer
                .named_children(&mut cursor)
                .filter(|n| n.kind() == cfg.decorator_node());
            let first = attrs.next()?;
            return Some((first.start_byte(), attrs.last().unwrap_or(first).end_byte()));
        }
        _ => None,
    }?;
    let end = if matches!(component, "body" | "proof") && n.end_byte() == d.outer.end_byte() {
        last.end_byte()
    } else {
        n.end_byte()
    };
    Some((n.start_byte(), end))
}

/// Get all declaration and component spans in a single parse. Keep missing
/// components distinct from ambiguous declarations and preserve source order.
#[cfg(feature = "python")]
#[derive(pyo3::IntoPyObject)]
pub struct DeclarationRanges {
    path: Vec<String>,
    kind: String,
    declaration: Option<Span>,
    component: Option<Span>,
}

#[cfg(feature = "python")]
#[pyo3::pyfunction]
pub fn declaration_ranges(
    source: &str,
    component: &str,
    ext: &str,
) -> pyo3::PyResult<Vec<DeclarationRanges>> {
    use pyo3::exceptions::PyValueError;
    let cfg = crate::scope::config_for_ext(ext);
    let ns =
        cfg.symbols.namespaces.as_ref().ok_or_else(|| {
            PyValueError::new_err("Expected a language with declaration commands")
        })?;
    let tree = crate::pattern::parse_by_extension(source, ext)
        .ok_or_else(|| PyValueError::new_err("Cannot parse declarations"))?;
    let bytes = source.as_bytes();
    let (items, _) = declarations(tree.root_node(), bytes, cfg, ns);
    Ok(items
        .into_iter()
        .map(|d| {
            let last = declaration_end(&d, bytes, cfg, ns);
            DeclarationRanges {
                kind: d.inner.kind().to_owned(),
                declaration: last.map(|n| (d.outer.start_byte(), n.end_byte())),
                component: last.and_then(|n| component_range(&d, n, &cfg.symbols, ns, component)),
                path: d.path,
            }
        })
        .collect())
}

/// A single unsupported proof can make the parser return an ERROR *root*
/// and absorb all later commands as terms. Try one additional parse omitting
/// the broken command. Included ranges preserve byte offsets and line numbers.
/// Never resynchronize across another unrecognized column-zero token or edit
/// a declaration spanning the omitted source.
pub(crate) fn recover(
    parser: &mut tree_sitter::Parser,
    tree: &tree_sitter::Tree,
    source: &[u8],
    cfg: &LanguageConfig,
    ns: &NamespaceConfig,
) -> Option<tree_sitter::Tree> {
    if let Some((tree, bytes)) = repair_blocks(parser, tree.root_node(), source, cfg, ns) {
        recover_command(parser, &tree, &bytes, cfg, ns).or(Some(tree))
    } else {
        recover_command(parser, tree, source, cfg, ns)
    }
}

fn recover_command(
    parser: &mut tree_sitter::Parser,
    tree: &tree_sitter::Tree,
    source: &[u8],
    cfg: &LanguageConfig,
    ns: &NamespaceConfig,
) -> Option<tree_sitter::Tree> {
    let root = tree.root_node();
    if !root.is_error() {
        return None;
    }
    // Attributes and modifiers can each have their own line. Omit them with
    // the broken declaration and resume only after its actual keyword.
    let keyword = root
        .children(&mut root.walk())
        .find(|n| !n.is_named() && ns.recovery_commands.iter().any(|kind| kind == n.kind()))?;
    let mut broken = keyword;
    while let Some(prefix) = broken
        .prev_sibling()
        .filter(|n| n.kind() == ns.modifiers || n.kind() == cfg.symbols.decorator_node())
    {
        broken = prefix;
    }
    if broken.start_position().column != 0 {
        return None;
    }
    // Find the next top-level token in the original CST. A command keyword
    // can lex as an identifier in the erroneous term context. Do not inspect
    // the contents of strings or comments.
    let resume = tokens(root, keyword.end_byte(), cfg).find(|n| n.start_position().column == 0)?;
    let resume_text = node_text(resume, source);
    if !ns.recovery_commands.iter().any(|k| k == resume_text)
        && resume_text != ns.open
        && resume_text != ns.close
        && !ns.unqualified_scopes.iter().any(|k| k == resume_text)
    {
        return None;
    }

    let full = tree.included_ranges()[0];
    let prefix = tree_sitter::Range {
        end_byte: broken.start_byte(),
        end_point: broken.start_position(),
        ..full
    };
    let suffix = tree_sitter::Range {
        start_byte: resume.start_byte(),
        start_point: resume.start_position(),
        ..full
    };
    let ranges = [prefix, suffix];
    parser
        .set_included_ranges(&ranges[usize::from(prefix.end_byte == 0)..])
        .ok()?;
    let recovered = parser.parse(source, None)?;
    let new_root = recovered.root_node();
    if new_root.is_error()
        || new_root
            .named_children(&mut new_root.walk())
            .any(|n| n.start_byte() < suffix.start_byte && n.end_byte() > prefix.end_byte)
    {
        return None;
    }
    let declaration_count = |parent: Node| {
        parent
            .named_children(&mut parent.walk())
            .filter(|n| {
                cfg.symbols
                    .definition_wrappers
                    .iter()
                    .any(|k| k == n.kind())
            })
            .count()
    };
    (declaration_count(new_root) > declaration_count(root)).then_some(recovered)
}
