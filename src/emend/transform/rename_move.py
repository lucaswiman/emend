"""Symbol and module rename/move operations."""
from __future__ import annotations
from pathlib import Path
from typing import TYPE_CHECKING
import logging
import re

if TYPE_CHECKING:
    from ..component_selector import ExtendedSelector

from emend.errors import BUG_EXCEPTIONS
from emend.language_registry import require_semantic_edits
from emend.edit_session import current_edit_session, normalize_newlines, publish_changes, write_source

logger = logging.getLogger(__name__)


def _publish_edits(edits: dict[str, tuple[str, str]], apply: bool, *, existing=False) -> dict[str, str]:
    """Render and optionally publish a fully computed set of file edits."""
    from .components import _generate_diff
    diffs = {path: _generate_diff(path, before, after)
             for path, (before, after) in edits.items() if before != after}
    for path in diffs:
        _validate_parent_directory(Path(path))
        from emend import emend_core
        if not emend_core.validate_syntax(normalize_newlines(edits[path][1]), Path(path).suffix.lstrip("."), fragment=False):
            raise ValueError(f"Planned edit would produce invalid syntax: {path}")
    if apply and existing and current_edit_session() is None:
        # The native resolver works on the exact UTF-8 bytes it read.
        publish_changes({Path(p): (edits[p][0].encode(), edits[p][1].encode()) for p in diffs})
    elif apply:
        for path in diffs:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            write_source(path, edits[path][1])
    return diffs


def _validate_module_destination(source: str, destination: Path) -> None:
    from emend.language_registry import detect_language, load_config
    init_file = load_config(detect_language(source)).get("imports", {}).get("python_options", {}).get("init_file")
    if init_file and Path(source).stem == Path(init_file).stem:
        raise ValueError("Relocate the package, not its __init__ module")
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"Destination already exists: {destination}")
    if not Path(source).is_file():
        raise FileNotFoundError(source)
    _validate_parent_directory(destination)


def _validate_parent_directory(destination: Path) -> None:
    ancestor = next(parent for parent in destination.absolute().parents if parent.exists())
    if not ancestor.is_dir():
        raise ValueError(f"Destination parent is not a directory: {ancestor}")

def rename_symbol(
    selector: ExtendedSelector,
    new_name: str,
    project_path: str | None = None,
    in_hierarchy: bool = True,
    docs: bool = False,
    unsure: bool = False,
    apply: bool = False,
) -> dict[str, str]:
    """Rename a symbol across the entire project.

    Uses Tree-sitter and PyScopeResolver for scope-aware renaming:
    only renames references that actually refer to the target symbol,
    not coincidental same-named symbols in other scopes or files.

    Args:
        selector: Symbol to rename
        new_name: New name for the symbol
        project_path: Project root (auto-detected if None)
        in_hierarchy: Also rename in class hierarchies
        docs: Also rename in docstrings
        unsure: Rename uncertain occurrences
        apply: If True, write changes. If False, return diffs only.

    Returns:
        Dict mapping file_path -> unified diff of changes

    Raises:
        ValueError: If symbol not found
    """
    from .project_iter import _find_project_root, _files_importing_module, visit_project_ts
    from .refs import _rename_in_docstrings
    symbol_name = selector.symbol_path[-1] if selector.symbol_path else None
    if not symbol_name:
        raise ValueError("Symbol path is required for rename_symbol")

    require_semantic_edits(selector.language)
    from emend import emend_core
    if emend_core.is_reserved_binding(selector.extension, new_name, len(selector.symbol_path) > 1):
        raise ValueError(f"Invalid new name {new_name!r}: reserved word")

    # scan_root: where to collect files (respects --project for scope limiting)
    # module_root: project root for computing dotted module names (always git root)
    scan_root = project_path if project_path else _find_project_root(selector.file_path)
    module_root = _find_project_root(selector.file_path)
    resolved_target = str(Path(selector.file_path).resolve())
    from emend.project_config import resolver_module_name_for_file
    target_module = resolver_module_name_for_file(selector.file_path, module_root)

    # Use fully qualified name for matching
    from emend.language_registry import get_module_separator
    separator = get_module_separator(selector.language)
    target_path = separator.join(selector.symbol_path)
    target_qn = f"{target_module}{separator}{target_path}" if target_module else target_path

    # Use import graph to pre-filter files
    language = selector.language
    candidates = _files_importing_module(scan_root, target_module, language=language)

    edits = {}
    wildcard_reexport = None

    for py_file, content, resolver in visit_project_ts(
        # Export-star contains no symbol token, so Node rename traverses the
        # exact semantic dependency candidates without the leaf-name filter.
        name_hint="" if language in {"typescript", "javascript"} else symbol_name,
        project_path=scan_root,
        target_file=resolved_target,
        candidate_files=candidates,
        target_qnames={target_qn, target_module},
        language=language,
    ):
        references = resolver.references_in_file(py_file)
        for qn, line, col, offset, end_offset, kind, _ann in references:
            if kind == "wildcard_reexport" and qn == target_module:
                wildcard_reexport = py_file
        new_content = resolver.rename_symbol_content(py_file, content, target_qn, new_name)
        if new_content == content:
            continue

        # Apply docstring renaming if requested -- but only in files where
        # the scope-aware code rename found changes.
        if docs:
            docs_result = _rename_in_docstrings(new_content, symbol_name, new_name, language=language)
            if docs_result is not None:
                new_content = docs_result

        edits[py_file] = (content, new_content)

    if wildcard_reexport is not None:
        raise ValueError(
            f"Cannot safely rename {target_qn}: wildcard re-export in "
            f"{wildcard_reexport} has no symbol token to update"
        )
    return _publish_edits(edits, apply, existing=True)


def move_symbol(
    selector: ExtendedSelector,
    dest_file: str,
    position: str = "end",
    dedent: bool = False,
    update_imports: bool = True,
    project_path: str | None = None,
    apply: bool = False,
) -> dict[str, str]:
    """Move a symbol to another file with import updates.

    1. Copies the symbol to the destination file
    2. Removes the symbol from the source file
    3. Updates all import statements that reference the symbol

    Args:
        selector: Symbol to move
        dest_file: Destination file path
        position: Where to insert ("start" or "end")
        dedent: If True, dedent the source code to remove common indentation
        update_imports: If True, update imports across project
        project_path: Project root (auto-detected if None)
        apply: If True, write changes. If False, return diffs only.

    Returns:
        Dict mapping file_path -> unified diff of changes

    Raises:
        ValueError: If symbol not found
    """
    from .project_iter import _file_to_module, _find_project_root
    from .patterns import _copy_symbol_content, _remove_symbol_content
    require_semantic_edits(selector.language)
    edits = {}
    symbol_name = selector.symbol_path[-1] if selector.symbol_path else None
    if not symbol_name:
        raise ValueError("Symbol path is required for move_symbol")
    if Path(selector.file_path).resolve() == Path(dest_file).resolve():
        raise ValueError("Source and destination must be different files")
    project_path = project_path or _find_project_root(selector.file_path)
    _validate_parent_directory(Path(dest_file).absolute())

    # Compute source module name so that locally-defined symbols referenced by
    # the moved symbol get ``from source_module import Name`` statements added
    # to the destination file (issue #138 Bug 2).
    source_module = _file_to_module(selector.file_path, project_path)

    from emend.ast_utils import find_nested_definitions, find_symbol_by_path
    source_symbols = find_nested_definitions(selector.file_path, ext=selector.extension)
    source_symbol = find_symbol_by_path(source_symbols, selector.symbol_path)
    moved_definition_range = (
        (source_symbol.line_start, source_symbol.line_end)
        if source_symbol is not None else None
    )

    # Before removing the symbol, use the tree-sitter scope resolver to check
    # whether the source file has non-definition/non-import references to the
    # moved symbol (e.g. calls, type annotations).  After removal the name
    # becomes unresolved and the resolver can no longer see it.
    source_has_other_refs = _source_has_remaining_refs(
        selector.file_path, ".".join(selector.symbol_path), project_path, moved_definition_range,
    )
    if len(selector.symbol_path) > 1 and source_has_other_refs and find_symbol_by_path(source_symbols, [symbol_name]):
        raise ValueError(f"Moving nested symbol would shadow existing binding: {symbol_name}")

    # Step 1: Copy symbol to destination (include_imports=True so the moved
    # symbol carries its own import dependencies into the destination file,
    # fixing issue #138 Bug 2).
    edits[dest_file] = _copy_symbol_content(
        selector, dest_file, position=position, dedent=dedent,
        include_imports=True, source_module=source_module,
        project_path=project_path,
    )

    # Step 2: Remove from source
    edits[selector.file_path] = _remove_symbol_content(selector)

    # Step 3: Update imports if requested
    if update_imports:
        _update_imports_for_move(
            selector.file_path,
            dest_file,
            symbol_name,
            project_path,
            edits=edits,
            symbol_path=".".join(selector.symbol_path),
            source_has_other_refs=source_has_other_refs,
        )
    return _publish_edits(edits, apply)


def _source_has_remaining_refs(
    source_file: str,
    symbol_name: str,
    project_path: str | None,
    moved_definition_range: tuple[int, int] | None = None,
) -> bool:
    """Check whether *source_file* references *symbol_name* outside its definition.

    Uses the tree-sitter scope resolver on the **current** (pre-removal) content
    so that all references are still resolvable.  Returns True when there are
    read/write/call references to the symbol beyond its own definition and
    import sites — meaning the source file will need an import after the symbol
    is removed.
    """
    from emend import emend_core as _rust
    from .project_iter import _find_project_root
    source_path = Path(source_file)
    try:
        content = source_path.read_text()
    except FileNotFoundError:
        return False

    proj_root = str(
        Path(project_path or _find_project_root(source_file)).resolve()
    )
    ext = source_path.suffix.lstrip(".")
    resolver = _rust.PyScopeResolver(proj_root, ext)
    resolved = str(source_path.resolve())
    resolver.index_file(resolved, content)

    target_module = resolver.module_name_for_file(resolved)
    target_qn = f"{target_module}.{symbol_name}" if target_module else symbol_name
    references = [
        (start, end) for qn, line, _col, start, end, kind, _ann
        in resolver.references_in_file(resolved)
        if qn == target_qn and kind in ("read", "write", "call")
        and not (
            moved_definition_range is not None
            and moved_definition_range[0] <= line <= moved_definition_range[1]
        )
    ]
    if "." in symbol_name and any(b"." in content.encode()[start:end] for start, end in references):
        raise ValueError("Cannot safely move a referenced class member")
    return bool(references)


def _split_or_retarget_import(
    content: str,
    py_file: str,
    source_module: str,
    dest_module: str,
    symbol_name: str,
    resolver: object = None,
    project_root: str | None = None,
) -> str | None:
    """Rewrite ``from source_module import ...`` statements for a symbol move.

    For each ``from source_module import A, B, C`` where ``symbol_name`` is one
    of the names:

    * If ``symbol_name`` is the *only* name, simply change the module:
      ``from dest_module import symbol_name``.
    * If there are *other* names in the statement, split it into two separate
      import lines so that sibling names are not inadvertently retargeted to
      ``dest_module`` (issue #138 Bug 1).

    Returns the rewritten file content string, or ``None`` if no change was
    needed.
    """
    structured_imports = resolver.structured_imports_in_file(py_file)

    from emend import emend_core as _rust
    transform = _rust.PyFileTransform(content)

    # Retain node spans: whole-line replacement would remove sibling statements.
    replacements: list[tuple[int, int, str]] = []

    for imp in structured_imports:
        if imp["is_plain"]:
            continue
        module = imp["module"]
        if imp["level"]:
            from .project_iter import _find_project_root
            module = _resolve_relative_import_qn(
                "." * imp["level"] + module, py_file,
                project_root or _find_project_root(py_file), ".",
            )
        if module != source_module:
            continue

        names = imp["names"]
        moved_aliases = [(n, a) for n, a in names if n == symbol_name]
        if not moved_aliases:
            continue

        remaining_aliases = [(n, a) for n, a in names if n != symbol_name]

        def _alias_str(name: str, alias: str | None) -> str:
            if alias:
                return f"{name} as {alias}"
            return name

        moved_line = (
            (f"from {dest_module} import " if dest_module else "import ")
            + ", ".join(_alias_str(n, a) for n, a in moved_aliases)
        )

        if remaining_aliases:
            remaining_line = (
                f"from {source_module} import "
                + ", ".join(_alias_str(n, a) for n, a in remaining_aliases)
            )
            replacement = moved_line + "; " + remaining_line
        else:
            replacement = moved_line

        replacements.append((imp["start_byte"], imp["end_byte"], replacement))

    if not replacements:
        return None

    for start, end, repl in replacements:
        transform.replace_range(start, end, repl)
    return transform.apply()


def _update_imports_for_move(
    source_file: str,
    dest_file: str,
    symbol_name: str,
    project_path: str | None,
    edits: dict[str, tuple[str, str]],
    source_has_other_refs: bool = False,
    symbol_path: str | None = None,
) -> None:
    """Update imports across project when a symbol moves."""
    from emend import emend_core as _rust
    from .project_iter import _file_to_module, _find_project_root, visit_project_ts

    # Get module names
    source_module = _file_to_module(source_file, project_path)
    dest_module = _file_to_module(dest_file, project_path)

    # Resolve skip paths
    resolved_source = str(Path(source_file).resolve())
    resolved_dest = str(Path(dest_file).resolve())
    proj_root = _find_project_root(project_path or source_file)

    symbol_path = symbol_path or symbol_name
    target_qn = f"{source_module}.{symbol_path}"
    from emend.language_registry import detect_language
    language = detect_language(source_file) or "python"

    if Path(dest_file).exists():
        from emend.project_config import module_resolution_context
        module_root, crate_root = module_resolution_context(proj_root, language, file_path=dest_file)
        resolver = _rust.PyScopeResolver(
            proj_root, Path(dest_file).suffix.lstrip("."), str(module_root),
            str(crate_root) if crate_root else None,
        )
        resolver.index_file(resolved_dest, Path(dest_file).read_text())
        collisions = any(name == symbol_name
                         for scope, _start, _end, bindings in resolver.scopes_in_file(resolved_dest)
                         if scope == "Module" for name, *_ in bindings)
        depends_on_source = any(
            (qn if not qn.startswith(".") else _resolve_relative_import_qn(qn, dest_file, proj_root)) == target_qn
            for qn, *_ in resolver.references_in_file(resolved_dest)
        )
        if collisions or depends_on_source:
            raise ValueError(f"Destination already binds or references moved symbol: {symbol_name}")

    for py_file, content, resolver in visit_project_ts(
        name_hint="",  # Wildcard consumers contain no token for the moved name.
        project_path=proj_root,
        language=language,
    ):
        resolved_py = str(Path(py_file).resolve())
        if resolved_py == resolved_source or resolved_py == resolved_dest:
            continue
        for _name, module, _imported, star in resolver.imports_in_file(py_file):
            resolved_module = (_resolve_relative_import_qn(module, py_file, proj_root)
                               if module.startswith(".") else module)
            if star and resolved_module == source_module:
                raise ValueError(f"Cannot safely move through wildcard import: {py_file}")

        # Use tree-sitter to handle multi-name imports correctly.
        # When the consumer has 'from source_mod import A, B' and only A is
        # moved, we must split the statement instead of rewriting just the
        # module name (which would drag B to dest_mod — issue #138 Bug 1).
        new_content = _split_or_retarget_import(
            content, py_file, source_module, dest_module, symbol_name,
            resolver=resolver,
            project_root=proj_root,
        ) if symbol_path == symbol_name else None
        new_content = new_content or content
        resolver.index_file(py_file, new_content)
        transform = _rust.PyFileTransform(new_content)
        # Use a fresh binding, in the same import scopes as the original.
        # A global destination import can shadow locals or make lazy imports eager.
        identifiers = {name for name, *_ in _rust.collect_identifier_positions(new_content)}
        alias = Path(dest_file).stem
        while alias in identifiers:
            alias += "_"
        qualified = False
        for qn, _line, _col, start, end, kind, _ann in resolver.references_in_file(py_file):
            if qn == target_qn and kind != "import":
                text = new_content.encode("utf-8")[start:end].decode("utf-8")
                if "." in text:
                    if symbol_path != symbol_name:
                        raise ValueError("Cannot safely move a referenced class member")
                    transform.replace_range(start, end, f"{alias}.{symbol_name}")
                    qualified = True
        if qualified:
            imports = resolver.structured_imports_in_file(py_file)
            import_sites = [imp["end_byte"] for imp in imports if imp["is_plain"]
                            and any(name == source_module or source_module.startswith(name + ".")
                                    for name, _ in imp["names"])]
            if not import_sites:
                raise ValueError(f"Cannot safely move qualified references in {py_file}")
            for end in import_sites:
                transform.replace_range(end, end, f"; import {dest_module} as {alias}")
            new_content = transform.apply()
        if new_content == content:
            continue

        edits[py_file] = content, new_content

    # If the source file has read/write/call references to the moved symbol
    # (detected by the caller via tree-sitter scope resolver on pre-removal
    # content), add an import so the source file doesn't break at runtime.
    if source_has_other_refs and dest_module:
        try:
            source_content = edits[source_file][1]
        except FileNotFoundError:
            source_content = None

        if source_content is not None:
            import_stmt = f"from {dest_module} import {symbol_name}"
            from emend.language_plugins import load_plugin
            try:
                new_source_content = load_plugin(language).import_handler.add_import_text(
                    import_stmt, 0, source_content
                )
            except BUG_EXCEPTIONS:
                raise
            except Exception:
                logger.debug(
                    "add_import_text failed for %s, skipping source import",
                    source_file, exc_info=True,
                )
                new_source_content = None

            if new_source_content and new_source_content != source_content:
                edits[source_file] = edits[source_file][0], new_source_content


def _resolve_relative_import_qn(
    qn: str,
    file_path: str,
    project_root: str,
    sep: str = ".",
    src_text: str | None = None,
) -> str | None:
    """Resolve a relative-import QN like ``.models`` to an absolute QN like ``pkg.models``.

    The Rust resolver emits QNs such as ``.models`` for ``from .models import X``
    and ``..util`` for ``from ..util import Y``.  We resolve these by computing the
    containing package from the file path.

    For ``from . import X`` style imports (bare name after dot-only relative), the
    Rust resolver adds an extra separator dot to the QN (e.g. ``..models`` instead
    of ``.models``).  When *src_text* is provided and does not start with a dot,
    we compensate by reducing the dot count.

    Returns the absolute module QN, or ``None`` if resolution fails.
    """
    from .project_iter import _file_to_module
    if not qn.startswith("."):
        return None

    dot_count = len(qn) - len(qn.lstrip("."))
    relative_part = qn[dot_count:]

    # For ``from . import X`` the source text is just the bare name (no dots),
    # but the Rust resolver produces QN ``..X`` with an extra separator dot.
    # Compensate so that the dot count reflects the actual import level.
    if src_text is not None and not src_text.startswith("."):
        dot_count = max(1, dot_count - 1)

    module = _file_to_module(file_path, project_root)
    # For __init__.py files, the module IS the package (e.g. "pkg"),
    # so relative imports resolve against it directly, not its parent.
    if Path(file_path).stem == "__init__":
        package = module
    else:
        package = module.rsplit(".", 1)[0] if "." in module else None
    parts = package.split(sep) if package else []

    levels_up = dot_count - 1
    if levels_up > len(parts):
        return None

    base_parts = parts[: len(parts) - levels_up] if levels_up else parts
    if relative_part:
        return sep.join(base_parts + [relative_part]) if base_parts else relative_part
    else:
        return sep.join(base_parts) if base_parts else None


def _replace_module_in_strings(
    content: str,
    old_module: str,
    new_module: str,
    full_name_only: bool = False,
    file_path: str = "_.py",
    language: str = "python",
) -> str:
    """Replace occurrences of old_module inside string literals in *content*.

    Uses tree-sitter to identify string literal nodes (via the
    ``{type: string, value: null}`` any-string pattern), so comments and
    non-string contexts are correctly ignored regardless of language.

    Handles:
    - Full dotted module path inside strings (for ``importlib.import_module("pkg.models")``).
    - Bare module name when it is the entire string content (for ``__all__``
      entries like ``"models"``) — only when *full_name_only* is False.

    When *full_name_only* is True, only the full dotted module path is replaced.
    This avoids false positives when scanning files that have no import
    relationship with the module (e.g. an unrelated ``TABLE = "models"``).
    """
    from emend import emend_core as _rust
    from emend.language_registry import get_extensions

    exts = get_extensions(language)
    ext = exts[0] if exts else Path(file_path).suffix.lstrip(".")
    any_string_ir: dict = {"type": "string", "value": None}
    matches = _rust.find_pattern_in_files(
        [(file_path, content)], any_string_ir, extension=ext,
    )

    old_bare = old_module.rsplit(".", 1)[-1]
    new_bare = new_module.rsplit(".", 1)[-1]

    # Work in bytes: match columns from ``find_pattern_in_files`` are byte
    # offsets, so line-prefix lengths and the final slicing must be byte-based
    # too.  Mixing character-length line prefixes with byte columns (and then
    # slicing the str) mis-positions the edit whenever a line contains
    # multi-byte UTF-8 characters before the target literal.
    content_bytes = content.encode("utf-8")
    line_byte_starts = [0]
    for i, b in enumerate(content_bytes):
        if b == 0x0A:  # b'\n'
            line_byte_starts.append(i + 1)

    # Collect (byte_start, byte_end, replacement_bytes) tuples.
    replacements: list[tuple[int, int, bytes]] = []

    for _file, start_line, start_col, end_line, end_col, text, _caps in matches:
        byte_start = line_byte_starts[start_line - 1] + start_col
        byte_end = line_byte_starts[end_line - 1] + end_col

        # Determine the string's inner content (without surrounding quotes).
        if text[:3] in ('"""', "'''"):
            inner = text[3:-3]
        else:
            inner = text[1:-1]

        new_text = text
        # Replace full dotted module path (most specific).
        if old_module in text:
            new_text = re.sub(
                r'(?<![.\w])' + re.escape(old_module) + r'(?![.\w])',
                new_module,
                text,
            )
        # Replace bare module name only when it is the entire string content.
        elif not full_name_only and inner == old_bare:
            if text[:3] in ('"""', "'''"):
                new_text = text[:3] + new_bare + text[-3:]
            else:
                new_text = text[0] + new_bare + text[-1]

        if new_text != text:
            replacements.append((byte_start, byte_end, new_text.encode("utf-8")))

    if not replacements:
        return content

    # Apply in reverse order to preserve earlier offsets.
    replacements.sort(key=lambda x: x[0], reverse=True)
    for start, end, repl in replacements:
        content_bytes = content_bytes[:start] + repl + content_bytes[end:]

    return content_bytes.decode("utf-8")


def _rename_module_references(
    project_root: str,
    old_module: str,
    new_module: str,
    apply: bool,
    language: str = "python",
    edits: dict[str, tuple[str, str]] | None = None,
) -> dict[str, str]:
    """Update all imports from old_module to new_module across the project."""
    from emend import emend_core as _rust
    from emend.language_registry import get_module_separator
    from .project_iter import visit_project_ts
    from .components import _generate_diff
    diffs = {}
    pending = {} if edits is None else edits

    sep = get_module_separator(language)

    # hint for structural filter
    name_hint = old_module.rsplit(sep, 1)[-1]

    for py_file, content, resolver in visit_project_ts(
        name_hint=name_hint,
        project_path=project_root,
        language=language,
    ):
        original = content
        old_parent, _, old_leaf = old_module.rpartition(sep)
        new_parent = new_module.rpartition(sep)[0]
        if language == "python" and old_parent != new_parent:
            content = _split_or_retarget_import(
                content, py_file, old_parent, new_parent, old_leaf, resolver, project_root,
            ) or content
            resolver.index_file(py_file, content)
        transform = _rust.PyFileTransform(content)
        changed = content != original

        old_bare_mod = old_module.rsplit(sep, 1)[-1]
        new_bare_mod = new_module.rsplit(sep, 1)[-1]

        # offset/end_offset are BYTE offsets; slice/index the encoded bytes so
        # that non-ASCII text earlier in the file does not shift positions.
        content_bytes = content.encode('utf-8')
        old_module_bytes = old_module.encode('utf-8')
        old_bare_mod_bytes = old_bare_mod.encode('utf-8')

        structured_imports = resolver.structured_imports_in_file(py_file)
        alias_ranges = {
            (alias_start, alias_end)
            for imp in structured_imports
            for _name, _start, _end, _alias, alias_start, alias_end in imp["name_spans"]
            if alias_start is not None
        }
        relative_member_ranges = set()
        for imp in structured_imports:
            if imp["is_plain"] or not imp["level"]:
                continue
            relative_qn = "." * imp["level"] + imp["module"]
            for imported_name, start, end, _alias, _alias_start, _alias_end in imp["name_spans"]:
                member_qn = relative_qn + (sep if imp["module"] else "") + imported_name
                if _resolve_relative_import_qn(
                    member_qn, py_file, project_root, sep, src_text=imported_name,
                ) == old_module:
                    relative_member_ranges.add((start, end))

        for qn, line, col, offset, end_offset, kind, _ann in resolver.references_in_file(py_file):
            # Resolve relative QNs (e.g. ".models" -> "pkg.models") so that
            # the comparison against old_module works correctly.
            resolved_qn = qn
            src_text = content_bytes[offset:end_offset].decode('utf-8')
            if qn.startswith("."):
                resolved = _resolve_relative_import_qn(qn, py_file, project_root, sep, src_text=src_text)
                if resolved is not None:
                    resolved_qn = resolved

            if kind == "import":
                # Alias identifiers are local bindings, not module syntax.
                if (offset, end_offset) in alias_ranges:
                    continue
                if (offset, end_offset) in relative_member_ranges:
                    transform.replace_range(offset, end_offset, new_bare_mod)
                    changed = True
                    continue
                # Exact match: import old_module or from old_module import ...
                if resolved_qn == old_module:
                    if qn.startswith(".") and resolved_qn != qn:
                        # Relative import: preserve leading dots, replace only the module name.
                        if old_parent != new_parent:
                            new_relative = new_module
                        elif src_text.startswith("."):
                            # Text includes dots (e.g. ``from .models import VALUE``).
                            dot_count = len(qn) - len(qn.lstrip("."))
                            new_relative = "." * dot_count + new_bare_mod
                        else:
                            # Bare name (e.g. ``from . import models``); dots are in
                            # the ``from .`` part, not in the captured text span.
                            new_relative = new_bare_mod
                        transform.replace_range(offset, end_offset, new_relative)
                    else:
                        transform.replace_range(offset, end_offset, new_module)
                    changed = True
                # Prefix match: import old_module.sub or from old_module.sub import ...
                elif resolved_qn.startswith(old_module + sep):
                    prefix_len = len(old_module_bytes)
                    if content_bytes[offset : offset + prefix_len] == old_module_bytes:
                        transform.replace_range(offset, offset + prefix_len, new_module)
                        changed = True
                    elif qn.startswith(".") and resolved_qn != qn:
                        # Relative sub-module import: replace old bare name at offset.
                        dot_count = len(qn) - len(qn.lstrip("."))
                        relative_module_part = qn[dot_count:]
                        if relative_module_part == old_bare_mod or relative_module_part.startswith(old_bare_mod + sep):
                            if content_bytes[offset : offset + len(old_bare_mod_bytes)] == old_bare_mod_bytes:
                                transform.replace_range(offset, offset + len(old_bare_mod_bytes), new_bare_mod)
                                changed = True

            elif kind in ("read", "write", "call"):
                # Attribute access through a module binding, e.g. ``models.VALUE``
                # after ``from . import models``.  The bare module name in the
                # source text must be updated to match the new module name.
                if resolved_qn == old_module and src_text == old_bare_mod:
                    transform.replace_range(offset, end_offset, new_bare_mod)
                    changed = True
                elif resolved_qn.startswith(old_module + sep) and src_text.startswith(old_module + sep):
                    transform.replace_range(offset, offset + len(old_module_bytes), new_module)
                    changed = True

        # Check if string literals might contain the old module name.
        old_bare_name = old_module.rsplit(sep, 1)[-1]
        strings_may_need_update = old_module in content or old_bare_name in content

        if changed:
            final_content = transform.apply() or content
            if strings_may_need_update:
                final_content = _replace_module_in_strings(
                    final_content, old_module, new_module,
                    file_path=py_file, language=language,
                )
        elif strings_may_need_update:
            final_content = _replace_module_in_strings(
                content, old_module, new_module,
                file_path=py_file, language=language,
            )
        else:
            continue

        if final_content == original:
            continue

        diff = _generate_diff(py_file, original, final_content)
        diffs[py_file] = diff

        pending[py_file] = original, final_content

    # Third pass: string-literal replacements in files that the structural pre-filter
    # may have excluded (e.g. files with importlib.import_module("pkg.models") but no
    # import statement mentioning "models" as an identifier that tree-sitter picks up).
    #
    # Only match the full dotted module name here — NOT the bare name.  Files
    # processed in the first/second pass already get bare-name string updates
    # (for __all__ entries etc.), but files with no import relationship should
    # not have coincidental bare-name strings like TABLE = "models" rewritten.
    from .project_iter import _collect_source_files
    already_processed = set(diffs.keys())
    all_source_files = _collect_source_files(project_root, language=language)
    for py_file in all_source_files:
        if py_file in already_processed:
            continue
        try:
            content = Path(py_file).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # Quick substring check before the heavier tree-sitter scan.
        if old_module not in content:
            continue
        final_content = _replace_module_in_strings(
            content, old_module, new_module, full_name_only=True,
            file_path=py_file, language=language,
        )
        if final_content == content:
            continue
        diff = _generate_diff(py_file, content, final_content)
        diffs[py_file] = diff
        pending[py_file] = content, final_content

    if apply:
        _publish_edits(pending, True)
    return diffs


def move_module(
    source_path: str,
    destination: str,
    project_path: str | None = None,
    apply: bool = False
) -> dict[str, str]:
    """Move a module to another package, updating imports.

    Args:
        source_path: Path to module file to move
        destination: Destination package path like 'pkg.subpkg' or folder path
        project_path: Project root (auto-detected if None)
        apply: If True, write changes. If False, return diffs only.

    Returns:
        Dict mapping file_path -> unified diff of changes
    """
    import shutil
    import os
    from .project_iter import _find_project_root, _file_to_module

    if Path(source_path).is_symlink():
        raise ValueError("Cannot relocate a symbolic-link module")
    source_path = str(Path(source_path).resolve())
    project_root = _find_project_root(project_path or source_path)
    old_module = _file_to_module(source_path, project_root)

    # Resolve destination to a directory path
    if '.' in destination and not os.path.isdir(destination):
        # Dotted module path like "pkg.subpkg"
        dest_dir = Path(project_root) / Path(destination.replace('.', '/'))
    else:
        # Could be a relative path or absolute path
        dest_dir_candidate = Path(destination)
        if not dest_dir_candidate.is_absolute():
            dest_dir = Path(project_root) / dest_dir_candidate
        else:
            dest_dir = dest_dir_candidate

    # New file location
    new_path = dest_dir / Path(source_path).name
    _validate_module_destination(source_path, new_path)
    new_module = _file_to_module(str(new_path), project_root)

    # Update all imports across project
    from emend.language_registry import detect_language
    language = detect_language(source_path) or "python"
    require_semantic_edits(language)
    edits = {}
    _rename_module_references(project_root, old_module, new_module, False, language=language, edits=edits)
    from emend.language_plugins import relocate_relative_imports
    from emend.edit_session import read_source
    original = read_source(source_path)
    original, updated = edits.get(source_path, (original, original))
    edits[source_path] = original, relocate_relative_imports(updated, source_path, str(new_path), project_root)
    diffs = _publish_edits(edits, apply)

    if apply:
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source_path), str(new_path))
        return {}

    # For dry-run, describe the file move
    description = f"Move {source_path} -> {new_path}"
    diffs["__description__"] = description
    return diffs


def rename_module(
    file_path: str,
    new_name: str,
    project_path: str | None = None,
    apply: bool = False
) -> dict[str, str]:
    """Rename a module file, updating imports across the project.

    Args:
        file_path: Path to module file to rename
        new_name: New name for the module (without .py extension)
        project_path: Project root (auto-detected if None)
        apply: If True, write changes. If False, return diffs only.

    Returns:
        Dict mapping file_path -> unified diff of changes
    """
    from .project_iter import _find_project_root, _file_to_module
    from emend.language_registry import detect_language, get_module_separator
    project_root = _find_project_root(project_path or file_path)
    old_module = _file_to_module(file_path, project_root)
    language = detect_language(file_path) or "python"
    require_semantic_edits(language)
    sep = get_module_separator(language)

    parts = old_module.rsplit(sep, 1)
    new_module = f"{parts[0]}{sep}{new_name}" if len(parts) > 1 else new_name
    ext = Path(file_path).suffix
    new_path = Path(file_path).parent / f"{new_name}{ext}"
    _validate_module_destination(file_path, new_path)
    edits = {}
    diffs = _rename_module_references(project_root, old_module, new_module, False, language=language, edits=edits)
    _publish_edits(edits, apply)
    if apply:
        Path(file_path).rename(new_path)
        return {}

    # For dry-run, describe the file rename
    new_path = Path(file_path).parent / f"{new_name}{ext}"
    description = f"Rename {file_path} -> {new_path}"
    diffs["__description__"] = description
    return diffs


# ============================================================================
# Unified Commands (lookup, edit) - simplified interface combining multiple
# commands with convenient aliases
# ============================================================================
