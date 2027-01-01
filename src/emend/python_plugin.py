"""Python-specific language plugin implementations.

Provides concrete ``ImportHandler``, ``CommentHandler``, and
``PatternCompiler`` for Python source files.  These extract the logic that
was previously inlined in ``transform.py`` and ``lint.py``.
"""
from __future__ import annotations

import io
import logging
import re
import tokenize

from emend.errors import BUG_EXCEPTIONS
from emend.language_plugins import (
    NOQA_PATTERN,
    CommentHandler,
    ImportHandler,
    LanguagePlugin,
    ModuleChange,
    TreeSitterPatternCompiler,
)

logger = logging.getLogger(__name__)

# Build the Python-specific noqa regex from the canonical NOQA_PATTERN.
# Python's tokenize.COMMENT tokens include the leading '#', so we must
# match it here.  (No circular import: language_plugins does not import
# from python_plugin.)
_NOQA_RE = re.compile(r'#\s*' + NOQA_PATTERN, re.IGNORECASE)


def _get_structured_imports(source: str) -> list[dict]:
    """Return structured import dicts using tree-sitter scope resolver.

    Each dict has keys: module, level, names, start_byte, end_byte,
    start_line, end_line, is_plain.

    Returns an empty list on failure or if there are no imports.
    """
    from emend import emend_core

    try:
        resolver = emend_core.PyScopeResolver(".", "py")
        return resolver.collect_structured_imports_from_source(source, "py")
    except Exception:
        logger.debug("Structured import collection failed", exc_info=True)
        return []

class PythonImportHandler(ImportHandler):
    """Import handler for Python source files."""

    def rewrite_module(self, source, path, resolver, change: ModuleChange) -> str:
        from emend import emend_core
        from emend.transform.rename_move import (
            _replace_module_in_strings, _resolve_relative_import_qn, _split_or_retarget_import,
        )

        old, new = change.old_module, change.new_module
        parent, _, name = old.rpartition(".")
        new_parent, _, renamed = new.rpartition(".")
        filename = str(path)
        if parent != new_parent and parent:
            source = _split_or_retarget_import(
                source, filename, parent, new_parent, name, resolver, change.project_root,
            ) or source
            resolver.index_file(filename, source)

        def absolute(module):
            if module.startswith("."):
                return _resolve_relative_import_qn(module, filename, change.project_root)
            return module

        edits = emend_core.PyFileTransform(source)
        bindings = {}
        # A member of "from pkg import models" uses just the leaf. An
        # "import pkg.models" names the full path. Neither renames aliases.
        for imp in resolver.collect_structured_imports_from_source(source, "py"):
            module = "." * imp["level"] + imp["module"]
            for member, start, end, alias, *_ in imp["name_spans"]:
                if imp["is_plain"] and member == old:
                    edits.replace_range(start, end, new)
                    if not alias:
                        bindings[old] = old, new
                elif not imp["is_plain"] and absolute(module) == parent and member == name:
                    edits.replace_range(start, end, renamed)
                    if not alias:
                        # The resolver joins the literal module and member
                        # with a dot, including "from . import models".
                        bindings[module + "." + member] = name, renamed

        loaders = set()
        raw = source.encode()
        for qn, _, _, start, end, kind, _ in resolver.references_in_file(filename):
            if kind == "call" and qn in {"importlib.import_module", "builtins.__import__"}:
                loaders.add(start)
            if kind in {"read", "call", "write"} and qn in bindings:
                before, after = bindings[qn]
                if raw[start:end] == before.encode():
                    edits.replace_range(start, end, after)

        def update_string(node, before, after):
            if node.kind == "string":
                text = node.text()
                updated = _replace_module_in_strings(text, before, after)
                if updated != text:
                    edits.replace_range(node.start_byte, node.end_byte, updated)

        root = emend_core.parse_source(source, "py").root
        nodes = [root]
        while nodes:
            node = nodes.pop()
            nodes.extend(node.named_children())
            if node.kind == "import_from_statement":
                target = node.child_by_field_name("module_name")
                if target is not None and absolute(target.text()) == old:
                    replacement = target.text().removesuffix(name) + renamed if parent == new_parent else new
                    edits.replace_range(target.start_byte, target.end_byte, replacement)
            elif node.kind == "call" and node.start_byte in loaders:
                args = node.child_by_field_name("arguments")
                if args is not None and args.named_child_count:
                    update_string(args.named_child(0), old, new)
        if (name, renamed) in bindings.values():
            for statement in root.named_children():
                if statement.kind != "expression_statement" or not statement.named_child_count:
                    continue
                node = statement.named_child(0)
                if node.kind not in {"assignment", "augmented_assignment"}:
                    continue
                target = node.child_by_field_name("left")
                value = node.child_by_field_name("right")
                if (target is not None and target.text() == "__all__"
                        and value is not None and value.kind in {"list", "tuple"}):
                    for item in value.named_children():
                        update_string(item, name, renamed)
        return edits.apply()

    def extract_imports(self, source: str) -> str:
        """Return all top-level import statements as a single string."""
        imports = _get_structured_imports(source)
        if not imports:
            return ""
        encoded = source.encode("utf-8")
        parts: list[str] = []
        for imp in imports:
            start_b = imp["start_byte"]
            end_b = imp["end_byte"]
            # Include the trailing newline if present
            if end_b < len(encoded) and encoded[end_b : end_b + 1] == b"\n":
                end_b += 1
            parts.append(encoded[start_b:end_b].decode("utf-8"))
        return "".join(parts)

    def add_import_text(
        self, import_str: str, position: int, source_code: str
    ) -> str:
        """Return *source_code* with *import_str* inserted.

        Uses tree-sitter structured imports for position detection.
        """
        imports = _get_structured_imports(source_code)

        lines = source_code.splitlines(keepends=True)
        import_line = import_str.rstrip("\n") + "\n"

        if position == 0:
            imports = [imp for imp in imports
                       if not imp["is_plain"] and imp.get("module") == "__future__"]
        insert_at = imports[-1]["end_line"] + 1 if imports else 0
        lines.insert(insert_at, import_line)

        return "".join(lines)

    def remove_import(self, source: str, module: str, name: str | None) -> str:
        """Return *source* with the import of *name* from *module* removed.

        If *name* is ``None``, the entire ``import <module>`` or
        ``from <module> import ...`` statement is removed.

        If *name* is given, only that name is removed from a
        ``from <module> import <name1>, <name2>`` statement.  When *name*
        is the only imported name the whole statement is removed.

        Uses tree-sitter structured import data (byte offsets) for all edits —
        no ``ast.parse`` or hand-rolled regex.
        """
        imports = _get_structured_imports(source)
        if not imports:
            return source

        encoded = source.encode("utf-8")

        # Collect replacements as (start_byte, end_byte_excl_newline, replacement)
        # We'll apply them in reverse order to preserve earlier byte offsets.
        replacements: list[tuple[int, int, str]] = []

        for imp in imports:
            # Determine whether this import statement matches the requested module.
            if imp["is_plain"]:
                # ``import foo`` or ``import foo as bar`` — module name is in names
                names: list[tuple[str, str | None]] = imp["names"]
                # For plain imports, ``module`` is the top-level package name.
                matching = [n for n, _a in names if n == module or n.split(".")[0] == module]
                if not matching:
                    continue

                if name is not None:
                    # Plain ``import X`` statements don't have individual names
                    # to remove — only remove the whole line when name matches.
                    if name not in matching:
                        continue
                # Remove the entire statement (whole line including newline).
            else:
                # ``from foo import bar`` — module is imp["module"]
                if imp["module"] != module:
                    continue

                if name is not None:
                    imp_names: list[tuple[str, str | None]] = imp["names"]
                    target_names = [n for n, _a in imp_names if n == name]
                    if not target_names:
                        continue

                    remaining = [(n, a) for n, a in imp_names if n != name]
                    if remaining:
                        # Rebuild the import line with the name removed.
                        def _alias_str(n: str, a: str | None) -> str:
                            return f"{n} as {a}" if a else n

                        # Preserve indentation of the original line.
                        start_line0 = imp["start_line"]  # 0-indexed
                        lines = source.splitlines(keepends=True)
                        orig_line = lines[start_line0] if start_line0 < len(lines) else ""
                        indent = orig_line[: len(orig_line) - len(orig_line.lstrip())]
                        new_stmt = (
                            f"{indent}from {module} import "
                            + ", ".join(_alias_str(n, a) for n, a in remaining)
                        )

                        start_b = imp["start_byte"]
                        end_b = imp["end_byte"]
                        # Include trailing newline in the replaced range.
                        if end_b < len(encoded) and encoded[end_b : end_b + 1] == b"\n":
                            end_b += 1

                        replacements.append((start_b, end_b, new_stmt + "\n"))
                        continue
                    # else: name was the only one — fall through to remove whole line

            # Remove the whole import statement (including trailing newline).
            start_b = imp["start_byte"]
            end_b = imp["end_byte"]
            if end_b < len(encoded) and encoded[end_b : end_b + 1] == b"\n":
                end_b += 1
            replacements.append((start_b, end_b, ""))

        if not replacements:
            return source

        # Apply replacements in reverse byte order to preserve earlier offsets.
        replacements.sort(key=lambda x: x[0], reverse=True)
        for start_b, end_b, repl in replacements:
            encoded = encoded[:start_b] + repl.encode("utf-8") + encoded[end_b:]

        return encoded.decode("utf-8")


def _find_docstring_ranges(source: str) -> list[tuple[int, int]]:
    """Return ``(start_line_0idx, end_line_0idx)`` (0-indexed, inclusive) for each docstring.

    Uses tree-sitter scope resolver to identify function/class/module bodies,
    then ``find_pattern`` to locate string literals at the first statement
    position of each body.
    """
    from emend import emend_core
    from emend.transform import find_pattern

    try:
        resolver = emend_core.PyScopeResolver(".", "py")
        resolver.index_file("__temp__.py", source)
        scopes = resolver.scopes_in_file("__temp__.py")
    except Exception:
        logger.debug("Scope collection failed for docstring detection", exc_info=True)
        return []

    try:
        str_matches = find_pattern("$X:str", "__temp__.py", source_override=source)
    except BUG_EXCEPTIONS:
        raise
    except Exception:
        logger.debug("String-literal pattern match failed for docstring detection", exc_info=True)
        return []

    # Build a dict from (1-indexed line) -> list of PatternMatch for strings
    str_by_line: dict[int, list] = {}
    for m in str_matches:
        if m.line is not None:
            str_by_line.setdefault(m.line, []).append(m)

    results: list[tuple[int, int]] = []
    seen: set[int] = set()

    for scope_kind, scope_start, scope_end, _bindings in scopes:
        # scope_start and scope_end are 0-indexed
        if scope_kind == "Module":
            # Module docstring is at line 0 (0-indexed) = line 1 (1-indexed)
            first_body_line_1idx = 1
        else:
            # Function/Class: body starts one line after the def/class line
            # scope_start is 0-indexed; convert to 1-indexed and add 1 for body
            first_body_line_1idx = scope_start + 2

        matches_on_first = str_by_line.get(first_body_line_1idx, [])
        for m in matches_on_first:
            if m.line in seen:
                continue
            seen.add(m.line)
            # Convert to 0-indexed
            start_0idx = m.line - 1
            end_0idx = (m.end_line or m.line) - 1
            results.append((start_0idx, end_0idx))

    return results


class PythonCommentHandler(CommentHandler):
    """Comment and docstring handler for Python source files."""

    def find_docstrings(
        self, source: str, symbol_byte_range: tuple[int, int]
    ) -> list[tuple[int, int, str]]:
        """Return ``(start_byte, end_byte, text)`` for each docstring."""
        ranges = _find_docstring_ranges(source)
        if not ranges:
            return []

        lines = source.splitlines(keepends=True)
        results: list[tuple[int, int, str]] = []

        for start_0idx, end_0idx in ranges:
            if start_0idx < 0 or start_0idx >= len(lines):
                continue
            text = "".join(lines[start_0idx : end_0idx + 1])
            start_byte = len("".join(lines[:start_0idx]).encode("utf-8"))
            end_byte = start_byte + len(text.encode("utf-8"))
            results.append((start_byte, end_byte, text))

        return results

    def find_noqa_comments(self, source: str) -> dict[int, set[str] | None]:
        """Return ``{line: tags}`` for ``# noqa`` comments via the tokenizer."""
        result: dict[int, set[str] | None] = {}
        try:
            tokens = tokenize.generate_tokens(io.StringIO(source).readline)
            for tok_type, tok_string, (srow, _), _, _ in tokens:
                if tok_type == tokenize.COMMENT:
                    m = _NOQA_RE.search(tok_string)
                    if m:
                        rules_str = m.group(1)
                        if rules_str:
                            rules = set()
                            for r in rules_str.split(","):
                                r = r.strip()
                                if r.startswith("emend:"):
                                    rules.add(r[len("emend:") :])
                            if rules:
                                result[srow] = rules
                            # e.g. "# noqa: E501" with no emend: prefix → no effect
                        else:
                            result[srow] = None  # bare noqa suppresses all
        except (tokenize.TokenError, IndentationError):
            pass
        return result

    def rename_in_docstrings(
        self, content: str, old_name: str, new_name: str
    ) -> str | None:
        """Replace *old_name* with *new_name* in all docstrings.

        Returns new content if changes were made, ``None`` otherwise.
        """
        ranges = _find_docstring_ranges(content)
        if not ranges:
            return None

        lines = content.splitlines(keepends=True)

        changed = False
        for start_0idx, end_0idx in ranges:
            for i in range(start_0idx, end_0idx + 1):
                if i < len(lines) and old_name in lines[i]:
                    lines[i] = lines[i].replace(old_name, new_name)
                    changed = True

        if changed:
            return "".join(lines)
        return None


def create_python_plugin() -> LanguagePlugin:
    """Return a fully-wired ``LanguagePlugin`` for Python."""
    return LanguagePlugin(
        import_handler=PythonImportHandler(),
        comment_handler=PythonCommentHandler(),
        pattern_compiler=TreeSitterPatternCompiler("python"),
    )
