from __future__ import annotations
from emend.language_plugins import (
    DocCommentHandler,
    LanguagePlugin,
    ModuleChange,
    TreeSitterImportHandler,
    TreeSitterPatternCompiler,
)


def _segments(node):
    """The compiler path tokens in one Tree-sitter path, in source order."""
    parts = []
    while node is not None and node.kind in {"scoped_identifier", "scoped_type_identifier"}:
        parts.append(node.child_by_field_name("name"))
        node = node.child_by_field_name("path")
    if node is not None:
        parts.append(node)
    return list(reversed(parts))


def _imports(node, prefix=()):
    """Expand a grouped use tree, retaining the source nodes shared by its arms."""
    if node.kind == "scoped_use_list":
        parent = _segments(node.child_by_field_name("path"))
        yield from _imports(node.child_by_field_name("list"), (*prefix, *parent))
    elif node.kind == "use_list":
        for item in node.named_children():
            yield from _imports(item, prefix)
    elif node.kind == "use_as_clause":
        yield [*prefix, *_segments(node.child_by_field_name("path"))], node.child_by_field_name("alias")
    elif node.kind == "use_wildcard":
        yield [*prefix, *_segments(node.named_child(0))], None
    else:
        yield [*prefix, *_segments(node)], None


def _macro_paths(node):
    """Macro arguments expose path tokens directly instead of scoped identifiers."""
    parts = []
    for token in node.children():
        if token.kind in {"line_comment", "block_comment"}:
            continue
        if token.kind in {"identifier", "super", "self", "crate"}:
            if not parts or parts[-1].kind == "::":
                parts.append(token)
                continue
        elif token.kind == "::" and parts:
            parts.append(token)
            continue
        if len(parts) > 1:
            yield parts[::2]
        parts = []


class RustImportHandler(TreeSitterImportHandler):
    def prepare_module_change(self, change: ModuleChange) -> str:
        if change.source.name == "mod.rs" or change.destination.name == "mod.rs":
            raise ValueError("A directory module needs a directory relocation for mod.rs")
        if change.source.parent != change.destination.parent:
            raise ValueError("Moving a Rust module between parents requires moving its mod declaration")
        return super().prepare_module_change(change)

    def rewrite_module(self, source, path, resolver, change: ModuleChange) -> str:
        from emend import emend_core
        from emend.project_config import module_name_for_file, module_resolution_context

        old = tuple(change.old_module.split("::"))
        _, root = module_resolution_context(change.project_root, "rust", file_path=path)
        owner = tuple(module_name_for_file(path, change.project_root).split("::"))
        if path == root or path.name in {"lib.rs", "main.rs"}:
            owner = owner[:-1]

        # Keep the owner of each inline module, and resolve use bindings
        # before examining expressions, regardless of declaration order.
        targets = set()
        imports = {}
        uses, paths = [], []
        stack = [(emend_core.parse_source(source, "rs").root, owner)]
        while stack:
            node, scope = stack.pop()
            if node.kind == "mod_item":
                name = node.child_by_field_name("name")
                body = node.child_by_field_name("body")
                if name is not None:
                    nested = (*scope, name.text())
                    if body is not None:
                        stack.append((body, nested))
                    elif nested == old:
                        targets.add(name.byte_range())
            elif node.kind == "use_declaration":
                for parts, alias in _imports(node.child_by_field_name("argument")):
                    uses.append((parts, scope, alias))
            elif node.kind in {"scoped_identifier", "scoped_type_identifier"}:
                paths.append((_segments(node), scope))
            else:
                if node.kind == "token_tree":
                    paths.extend((parts, scope) for parts in _macro_paths(node))
                stack.extend((child, scope) for child in node.named_children())

        def visit(parts, scope, *, importing=False):
            base = () if importing else scope
            for i, part in enumerate(parts):
                name = part.text()
                if part.kind == "crate":
                    base = ()
                elif part.kind == "super":
                    base = (scope if i == 0 else base)[:-1]
                elif part.kind == "self":
                    if i == 0:
                        base = scope
                else:
                    binding = imports.get((scope, name)) if i == 0 and not importing else None
                    base = binding[0] if binding else (*base, name)
                    if base == old and not (binding and binding[1]):
                        targets.add(part.byte_range())
            return base

        for parts, scope, alias in uses:
            target = visit(parts, scope, importing=True)
            if target:
                imports[scope, alias.text() if alias else target[-1]] = target, alias is not None
        for parts, scope in paths:
            visit(parts, scope)
        edits = emend_core.PyFileTransform(source)
        for start, end in sorted(targets):
            edits.replace_range(start, end, change.destination.stem)
        return edits.apply()


def create_plugin() -> LanguagePlugin:
    """Return a LanguagePlugin for Rust."""
    return LanguagePlugin(
        import_handler=RustImportHandler(
            language="rust",
            extensions=["rs"],
            import_keywords=("use",),
        ),
        comment_handler=DocCommentHandler(doc_style="line", language="rust"),
        pattern_compiler=TreeSitterPatternCompiler("rust"),
    )
