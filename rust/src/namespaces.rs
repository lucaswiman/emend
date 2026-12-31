//! Declarations scoped by sibling commands (e.g. Lean namespace/section/end).
//! Keep the qualified path on each declaration. Reopened namespaces have no
//! single source span and must never become editable synthetic symbols.
use crate::scope::{LanguageConfig, NamespaceConfig, SymbolsSection};
use crate::symbols::{node_text, RustSymbol};
use tree_sitter::Node;

struct Declaration<'a> {
    outer: Node<'a>,
    inner: Node<'a>,
    kind: &'static str,
    is_public: bool,
    path: Vec<String>,
    ambiguous: bool,
}

fn clean_prefix(parent: Node, child: Node) -> bool {
    parent
        .children(&mut parent.walk())
        .take_while(|n| *n != child)
        .all(|n| !n.has_error())
}

impl Declaration<'_> {
    fn name_at(self, head: Node<'_>) -> Declaration<'_> {
        Declaration {
            outer: head,
            inner: head,
            path: self.path,
            kind: self.kind,
            is_public: self.is_public,
            ambiguous: true,
        }
    }

    // Only recover names when we can identify the entire header. An
    // unsupported tactic after the start of the body is harmless here.
    fn has_header(&self, cfg: &SymbolsSection) -> bool {
        clean_prefix(self.outer, self.inner)
            && field(self.inner, cfg.body_field())
                .is_some_and(|body| !body.is_missing() && clean_prefix(self.inner, body))
    }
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

impl NamespaceConfig {
    fn is_prefix(&self, kind: &str) -> bool {
        self.command_prefixes.iter().any(|k| k == kind)
    }

    fn is_keyword(&self, kind: &str) -> bool {
        self.recovery_commands.iter().any(|k| k == kind)
    }

    fn starts_command(&self, kind: &str) -> bool {
        self.is_prefix(kind) || self.is_keyword(kind)
    }

    fn is_scope(&self, kind: &str) -> bool {
        kind == self.open || kind == self.close || self.unqualified_scopes.iter().any(|k| k == kind)
    }
}

/// Candidate command boundaries in a damaged subtree.
fn command_heads<'a>(
    outer: Node<'a>,
    source: &'a [u8],
    cfg: &'a LanguageConfig,
    ns: &'a NamespaceConfig,
) -> impl Iterator<Item = (usize, Node<'a>)> {
    let mut last_end = outer.start_byte();
    tokens(outer, outer.start_byte(), cfg).filter_map(move |n| {
        let line = n.start_byte() - n.start_position().column;
        // Tree-sitter can discard a scope keyword in an ERROR and leave
        // just its name. Require a full reparse of that line below.
        let first = line >= last_end
            && (line == n.start_byte()
                || std::str::from_utf8(&source[line..n.start_byte()])
                    .is_ok_and(|s| ns.is_scope(s.trim_end())));
        last_end = n.end_byte();
        first.then_some((line, n))
    })
}

#[derive(Clone)]
struct Scope {
    depth: usize,
    named: bool,
    private_by_default: bool,
}

#[derive(Clone, Default)]
struct Scopes {
    path: Vec<String>,
    stack: Vec<Scope>,
    private_by_default: bool,
}

impl Scopes {
    fn enter(&mut self, public: bool, named: bool) {
        self.stack.push(Scope {
            depth: self.path.len(),
            named,
            private_by_default: self.private_by_default,
        });
        if public {
            self.private_by_default = false;
        }
    }

    fn update(&mut self, node: Node, source: &[u8], cfg: &SymbolsSection, ns: &NamespaceConfig) {
        let kind = node.kind();
        // A custom command on the next line can be parsed as the name of
        // a bare "end". It cannot name the scope being closed.
        let name = node.child_by_field_name(cfg.name_field()).filter(|n| {
            kind != ns.close
                || n.start_position().row == node.start_position().row
                || n.start_position().column > node.start_position().column
        });
        if kind == ns.private_header {
            self.private_by_default = true;
            return;
        }
        if kind == ns.open {
            // Each segment opens one scope. A.B can be closed with either
            // end A.B or separate end B and end A.
            if let Some(name) = name {
                for part in segments(node_text(name, source)) {
                    self.enter(false, true);
                    self.path.push(part.to_owned());
                }
            }
            return;
        }
        // Like namespaces, "section A.B" opens one scope per segment.
        let count = || name.map_or(1, |n| segments(node_text(n, source)).count());
        if ns.unqualified_scopes.iter().any(|n| n == kind) {
            let public = child(node, &ns.public).is_some();
            for _ in 0..count() {
                self.enter(public, name.is_some());
            }
        } else if kind == ns.close {
            // Don't close an anonymous section on a named "end" after a
            // missing namespace, or on a broken command like "end $name".
            if node
                .next_named_sibling()
                .is_some_and(|n| n.is_error() && n.start_position().row == node.end_position().row)
            {
                return;
            }
            for _ in 0..count() {
                let Some(frame) = self.stack.pop_if(|s| name.is_none() || s.named) else {
                    break;
                };
                self.path.truncate(frame.depth);
                self.private_by_default = frame.private_by_default;
            }
        }
    }

    /// A malformed tree can swallow a following scope or declaration.
    /// Consider column-zero tokens only, outside comments and strings.
    fn recover<'a>(
        &mut self,
        outer: Node<'a>,
        source: &'a [u8],
        cfg: &'a LanguageConfig,
        ns: &'a NamespaceConfig,
        mut record: impl FnMut(Declaration<'a>),
    ) {
        let in_decl = cfg
            .symbols
            .definition_wrappers
            .iter()
            .any(|k| k == outer.kind());
        // An ERROR can contain several complete commands with no token
        // for a trailing scope. Parse the fragment once on its own.
        if outer.is_error() && outer.start_position().column == 0 {
            let part = &source[outer.byte_range()];
            if let Some(tree) = reparse(outer, part) {
                let root = tree.root_node();
                for cmd in root.named_children(&mut root.walk()) {
                    self.update(cmd, part, &cfg.symbols, ns);
                }
                return;
            }
        }
        let mut margin = command_heads(outer, source, cfg, ns).peekable();
        let mut prefix = None;
        while let Some((start, node)) = margin.next() {
            let token = node_text(node, source);
            if start != node.start_byte() || ns.is_scope(token) || ns.is_prefix(token) {
                self.recover_scope(node, &source[start..], &cfg.symbols, ns);
            }
            let prior = prefix.take();
            // A term inside an ERROR can lex a command keyword as an identifier.
            let mislexed = node.kind() == cfg.pattern_matching.identifier && ns.is_keyword(token);
            if !in_decl
                || start != node.start_byte()
                || start == outer.start_byte()
                || !(ns.starts_command(node.kind()) || mislexed)
            {
                continue;
            }
            // Try consecutive modifiers together, including comments. If
            // that fragment is malformed, still try the current header.
            let mut p = node.parent();
            if mislexed {
                while let Some(n) = p.filter(|n| *n != outer && !n.is_error()) {
                    p = n.parent();
                }
            }
            if p.is_some_and(|n| n.is_error()) {
                let end = margin
                    .peek()
                    .map_or(outer.end_byte(), |(offset, _)| *offset);
                let parse = |head: Node<'a>| {
                    self.recover_name(
                        head,
                        &source[head.start_byte()..end],
                        start - head.start_byte(),
                        &cfg.symbols,
                        ns,
                    )
                };
                if let Some(d) = prior.and_then(parse).or_else(|| parse(node)) {
                    record(d);
                    continue;
                }
            }
            if ns.is_prefix(node.kind()) {
                prefix = Some(prior.unwrap_or(node));
            }
        }
    }

    /// Accept exactly one complete scope command, including its modifiers.
    fn recover_scope(
        &mut self,
        node: Node,
        source: &[u8],
        cfg: &SymbolsSection,
        ns: &NamespaceConfig,
    ) {
        let line = source.split(|&b| b == b'\n').next().unwrap();
        let Some(tree) = reparse(node, line) else {
            return;
        };
        let root = tree.root_node();
        let mut walk = root.walk();
        let mut cmds = root.named_children(&mut walk).filter(|c| !c.is_extra());
        if let (Some(cmd), None) = (cmds.next(), cmds.next()) {
            if ns.is_scope(cmd.kind()) {
                self.update(cmd, line, cfg, ns);
            }
        }
    }

    fn recover_name<'a>(
        &self,
        head: Node<'a>,
        part: &[u8],
        min_keyword: usize,
        cfg: &SymbolsSection,
        ns: &NamespaceConfig,
    ) -> Option<Declaration<'a>> {
        let tree = parse_fragment(head, part)?;
        let cmd = tree.root_node().named_child(0)?;
        let d = self.declaration(cmd, part, cfg, ns)?;
        if cmd.start_byte() != 0
            || d.inner.start_byte() < min_keyword
            || !cfg.definition_wrappers.iter().any(|k| k == cmd.kind())
            || !d.has_header(cfg)
            || (d.inner.start_byte() != 0 && !ns.is_prefix(head.kind()))
        {
            return None;
        }
        // Only the keyword belongs to the original tree. Retain its
        // location and the canonical kind (e.g. a lemma is a theorem).
        // Do not offer a byte range or component edit from a fragment.
        Some(d.name_at(head))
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
        let private = child(outer, &ns.modifiers).is_some_and(|mods| {
            mods.children(&mut mods.walk())
                .any(|m| m.kind() == ns.private)
        });
        let is_public =
            !private && (!self.private_by_default || child(outer, &ns.public).is_some());
        (!path.is_empty()).then_some(Declaration {
            is_public,
            outer,
            inner,
            kind: inner.kind(),
            path,
            ambiguous: false,
        })
    }
}

fn parse_fragment(node: Node, source: &[u8]) -> Option<tree_sitter::Tree> {
    let mut parser = tree_sitter::Parser::new();
    parser.set_language(&node.language()).ok()?;
    parser.parse(source, None)
}

fn reparse(node: Node, source: &[u8]) -> Option<tree_sitter::Tree> {
    parse_fragment(node, source).filter(|t| !t.root_node().has_error())
}

type PathIndex = rustc_hash::FxHashMap<Vec<String>, usize>;

/// Also remember the scope at the last intact command boundary when a
/// parser error swallowed the rest of the module.
fn walk_commands<'a>(
    root: Node<'a>,
    source: &'a [u8],
    config: &'a LanguageConfig,
    ns: &'a NamespaceConfig,
    mut scopes: Scopes,
    mut record: impl FnMut(Declaration<'a>),
) -> Option<(Node<'a>, Scopes)> {
    let cfg = &config.symbols;
    let mut last = None;
    for outer in root.named_children(&mut root.walk()) {
        // "open … in", "set_option … in" and similar commands can wrap
        // a declaration or a scope opener. Its end is still a sibling.
        let mut cmd = outer;
        while ns.command_wrappers.iter().any(|k| k == cmd.kind()) {
            let Some(inner) = field(cmd, cfg.body_field()) else {
                break;
            };
            if !clean_prefix(cmd, inner) {
                break;
            }
            cmd = inner;
        }
        if cfg.definition_wrappers.iter().any(|n| n == cmd.kind()) {
            if root.is_error() && outer.start_byte() > 0 && outer.start_position().column == 0 {
                last = Some((outer, scopes.clone()));
            }
            if let Some(mut d) = scopes.declaration(cmd, source, cfg, ns) {
                // A nested declaration doesn't own its scope modifier.
                d.ambiguous = cmd != outer;
                if !d.ambiguous || d.has_header(cfg) {
                    record(d);
                }
            }
        }
        if cmd.has_error() {
            scopes.recover(cmd, source, config, ns, &mut record);
        } else {
            scopes.update(cmd, source, cfg, ns);
        }
    }
    last
}

fn declarations<'a>(
    root: Node<'a>,
    source: &'a [u8],
    config: &'a LanguageConfig,
    ns: &'a NamespaceConfig,
) -> (Vec<Declaration<'a>>, PathIndex) {
    let mut out: Vec<Declaration> = Vec::new();
    let mut by_path = PathIndex::default();
    let mut record = |mut d: Declaration<'a>| {
        if let Some(i) = by_path.insert(d.path.clone(), out.len()) {
            out[i].ambiguous = true;
            d.ambiguous = true;
        }
        out.push(d);
    };
    let retry = walk_commands(root, source, config, ns, Scopes::default(), &mut record);
    // Reparse once from a known declaration, retaining comments, strings
    // and namespace context. Require agreement at the same byte in the
    // original tree before reporting a name. Do not grant an edit range.
    if let Some((anchor, scopes)) = retry {
        let offset = anchor.start_byte();
        let part = &source[offset..];
        if let Some(tree) = parse_fragment(anchor, part).filter(|t| !t.root_node().is_error()) {
            walk_commands(tree.root_node(), part, config, ns, scopes, |d| {
                let pos = offset + d.outer.start_byte();
                let Some(head) = root.descendant_for_byte_range(pos, pos + 1) else {
                    return;
                };
                if head.start_byte() == pos
                    && head.start_position().column == 0
                    && head.parent() == Some(root)
                    && !head.is_named()
                    && ns.starts_command(head.kind())
                {
                    record(d.name_at(head));
                }
            });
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
    let inner = child(command, d.kind)?;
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
                outer,
                inner,
                path,
                kind,
                is_public,
                ..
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
                kind: kind.to_owned(),
                signature: binders.map(|n| node_text(n, source).to_owned()),
                returns: field(inner, cfg.return_type_field())
                    .map(|n| node_text(n, source).to_owned()),
                type_annotation: None,
                is_public,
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
        "proof" if !ns.proof_nodes.iter().any(|k| k == d.kind) => None,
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
                kind: d.kind.to_owned(),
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
        .find(|n| !n.is_named() && ns.is_keyword(n.kind()))?;
    let mut broken = keyword;
    while let Some(prefix) = broken.prev_sibling().filter(|n| {
        n.kind() == ns.modifiers
            || n.kind() == cfg.symbols.decorator_node()
            || ns.is_prefix(n.kind())
    }) {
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
    if !ns.starts_command(resume_text) && !ns.is_scope(resume_text) {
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
