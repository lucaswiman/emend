"""MCP edit/transform tools."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field, StrictBool, StrictInt

from emend.component_selector import parse_extended_selector
from emend.transform import (
    find_pattern_in_project,
    get_symbol_source,
    replace_pattern,
    rename_symbol,
    move_symbol,
    move_module,
    rename_module,
    cmd_edit,
    cmd_add,
)
from emend import ast_commands

from emend.mcp.dispatch import mcp_app, source_file, source_files


def preview(diff: str) -> str:
    return diff.rstrip("\n") + "\nPreview only. Nothing saved. Repeat with apply=true to write."


def replace(
    pattern: Annotated[str, Field(description="Pattern to find (e.g. 'print($X)').")],
    replacement: Annotated[str, Field(description="Replacement pattern using same $X captures (e.g. 'logger.info($X)').")],
    path: Annotated[str, Field(description="File, glob, or single-language directory to modify.")],
    apply: Annotated[bool, Field(description="Write changes to disk. Default is dry-run.")] = False,
    where: Annotated[str | None, Field(description="Scope constraint: 'def test_*', 'not class', 'MyClass.method'.")] = None,
    *,
    include_diff: bool = True,
) -> str:
    """Replace pattern matches in one language at a time.

    Supports $X metavariables in both pattern and replacement.
    By default shows a diff (dry-run). Set apply=True to write changes.
    """
    from emend.cli_base import parse_where_clause
    from emend.edit_session import EditSession
    from emend.language_registry import detect_language
    from emend.transform.patterns import unused_captures

    where_params = parse_where_clause([where] if where is not None else [])
    if "matching" in where_params:
        raise ToolError("Unsupported where filter. Use a scope like MyClass.method or a condition like def test_*.")
    scope = where_params.get("scope")
    inside = where_params.get("inside")
    not_inside = where_params.get("not_inside")

    files = source_files([path])
    if len({detect_language(f) for f in files}) > 1:
        raise ToolError("Mixed languages. Set path to one file or a single-language glob like src/**/*.ts.")

    paths = [str(f) for f in files]
    if len(paths) > 1:
        # Match in a single native batch before allocating per-file edit buffers.
        candidates = {hit.file_path for hit in find_pattern_in_project(
            pattern, paths, language=None, scope=scope, inside=inside, not_inside=not_inside, strict_files=True,
        )}
        paths = [p for p in paths if p in candidates]
    total_count = 0
    # Stage every match so the preview and write validate the same set of
    # files. A bad replacement in a later file must not publish earlier edits.
    with EditSession() as edits:
        for file_path in paths:
            _, count = replace_pattern(
                pattern, replacement, file_path, scope=scope, apply=True,
                inside=inside, not_inside=not_inside, strict=True,
            )
            total_count += count
        omitted = unused_captures(pattern, replacement) if total_count else []
        diff = edits.publish(apply)

    if not total_count:
        return "No matches found."
    if not diff:
        return "No change."
    status = f"{total_count} replacement(s) {'applied' if apply else 'found (dry-run)'}."
    if omitted:
        status += f"\nReplacement omits {', '.join(omitted)}. Check that dropping these inputs is intentional."
    if include_diff:
        status = diff + "\n" + status
    elif total_count > 1:
        # Show how the template expanded without repeating the whole preview.
        for line in io.StringIO(diff):
            if line.startswith("+") and not line.startswith("+++ ") and (added := line[1:].strip()):
                status += "\nOne added line: " + (added if len(added) <= 200 else added[:199] + "…")
                break
    return status if apply else preview(status)


def modify(
    selector: Annotated[str, Field(description="Symbol selector with component (e.g. 'file.py::func[returns]', 'file.py::func[params]', 'file.py::Class[bases]').")],
    value: Annotated[str | None, Field(description="New value. Required for 'set' and 'add' modes. Omit for 'remove'.")] = None,
    mode: Annotated[str, Field(description="Operation: 'set' replaces a component value, 'add' inserts into a list component (params/bases/decorators), 'remove' deletes the component or symbol.")] = "set",
    before: Annotated[str | None, Field(description="Insert before this named item (add mode only).")] = None,
    after: Annotated[str | None, Field(description="Insert after this named item (add mode only).")] = None,
    at: Annotated[int | None, Field(description="Insert at position, 0-indexed (add mode only).")] = None,
    apply: Annotated[bool, Field(description="Write changes to disk. Default is dry-run.")] = False,
) -> str:
    """Modify a symbol component: set its value, add to a list, or remove it."""
    if mode == "set":
        return cmd_edit(selector_str=selector, value=value, rm=False, apply=apply)
    elif mode == "add":
        if value is None:
            return "Error: value is required for 'add' mode."
        return cmd_add(
            selector_str=selector,
            value=value,
            before=before,
            after=after,
            at=at,
            apply=apply,
        )
    elif mode == "remove":
        return cmd_edit(selector_str=selector, rm=True, apply=apply)
    else:
        return f"Error: unknown mode '{mode}'. Use 'set', 'add', or 'remove'."


def require_symbol(selector: str, *, component=False):
    parsed = parse_extended_selector(selector)
    if (not parsed.file_path or not parsed.symbol_path or bool(parsed.component) != component
            or parsed.has_file_glob() or parsed.has_wildcards() or parsed.pseudo_class
            or parsed.type_filter or parsed.line_start is not None):
        example = "file.py::name[body]" if component else "file.py::name"
        raise ToolError(f"Give one exact selector such as {example}.")
    source_file(parsed.file_path)
    if not component:
        get_symbol_source(parsed)
    return parsed


def rename(
    selector: Annotated[str, Field(description="Symbol selector (file.py::name) or module path (file.py). Uses :: for symbols, bare path for modules.")],
    to: Annotated[str, Field(description="New name for the symbol or module.")],
    apply: Annotated[bool, Field(description="Write changes to disk. Default is dry-run.")] = False,
    docs: Annotated[bool, Field(description="Also rename in docstrings (symbol mode only).")] = False,
    project: Annotated[str | None, Field(description="Project root directory.")] = None,
) -> str:
    """Rename a symbol or module across the project, updating all references."""
    from emend.cli_base import format_module_rename_move, format_symbol_rename_move

    if "::" in selector:
        parsed = require_symbol(selector)
        diffs = rename_symbol(
            parsed,
            to,
            project,
            docs=docs,
            apply=apply,
        )
        return format_symbol_rename_move(diffs, apply=apply)
    else:
        diffs = rename_module(selector, to, project, apply)
        return format_module_rename_move(
            diffs, apply=apply, success_msg="Module renamed successfully."
        )


def move(
    selector: Annotated[str, Field(description="Symbol selector (file.py::name) or module path (file.py). Uses :: for symbols, bare path for modules.")],
    destination: Annotated[str, Field(description="Destination file or package.")],
    copy_only: Annotated[bool, Field(description="Copy without removing from source (symbol mode only). The body is copied exactly from the AST.")] = False,
    dedent: Annotated[bool, Field(description="Dedent nested symbols (symbol mode only).")] = False,
    no_update_imports: Annotated[bool, Field(description="Don't update imports across the project (symbol mode only).")] = False,
    apply: Annotated[bool, Field(description="Write changes to disk. Default is dry-run.")] = False,
    project: Annotated[str | None, Field(description="Project root directory.")] = None,
) -> str:
    """Move (or copy) a symbol or module to another file, updating all imports."""
    if copy_only:
        buf = io.StringIO()
        with redirect_stdout(buf):
            ast_commands.cmd_copy_to(selector, destination, append=True, dedent=dedent, apply=apply, project_path=project)
        return buf.getvalue()
    from emend.cli_base import format_module_rename_move, format_symbol_rename_move

    if "::" in selector:
        parsed = require_symbol(selector)
        diffs = move_symbol(
            parsed,
            destination,
            dedent=dedent,
            update_imports=not no_update_imports,
            project_path=project,
            apply=apply,
        )
        return format_symbol_rename_move(diffs, apply=apply)
    else:
        diffs = move_module(selector, destination, project, apply)
        return format_module_rename_move(
            diffs, apply=apply, success_msg="Module moved successfully."
        )


@mcp_app.action(structured_output=True)
def transform(
    operation: Annotated[str, Field(description="Operation: replace, edit, add, remove, rename, move.")],
    apply: Annotated[StrictBool, Field(description="Write changes to disk. Default is dry-run.")] = False,
    selector: Annotated[str | None, Field(description="For edit, specify a component such as file.py::func[body] and supply only its new contents. For rename/move, use file.py::func or a module path file.py.")] = None,
    value: Annotated[str | None, Field(description="New component value for edit/add operations.")] = None,
    before: Annotated[str | None, Field(description="Insert before this name (add operation).")] = None,
    after: Annotated[str | None, Field(description="Insert after this name (add operation).")] = None,
    at: Annotated[StrictInt | None, Field(description="Insert at index (add operation).")] = None,
    pattern: Annotated[str | None, Field(description="Code pattern for replace operation.")] = None,
    replacement: Annotated[str | None, Field(description="Replacement code pattern for replace operation.")] = None,
    path: Annotated[str | None, Field(description="File or single-language glob/directory for replace.")] = None,
    destination: Annotated[str | None, Field(description="Destination for move operation.")] = None,
    to: Annotated[str | None, Field(description="Target name for rename operation.")] = None,
    where: Annotated[str | None, Field(description="Compatibility scope constraint for replace.")] = None,
    docs: Annotated[StrictBool, Field(description="Rename docs in rename operation.")] = False,
    copy_only: Annotated[StrictBool, Field(description="Copy instead of move for move operation.")] = False,
    dedent: Annotated[StrictBool, Field(description="Dedent moved/copied symbol body.")] = False,
    no_update_imports: Annotated[StrictBool, Field(description="Skip import updates for move operation.")] = False,
    project: Annotated[str | None, Field(description="Project root for rename/move operations.")] = None,
) -> str:
    """Apply write-style refactoring operations through one discriminated endpoint."""
    # The standard profile has a flat schema for all six operations. An
    # ignored selector or filter can make a requested change much broader.
    options = {key: val for key, val in locals().items()
               if key not in {"operation", "apply"} and val is not None and val is not False}
    op = (operation or "").lower()
    allowed = {
        "replace": {"pattern", "replacement", "path", "where"},
        "edit": {"selector", "value"},
        "add": {"selector", "value", "before", "after", "at"},
        "remove": {"selector"},
        "rename": {"selector", "to", "docs", "project"},
        "move": {"selector", "destination", "copy_only", "dedent", "no_update_imports", "project"},
    }
    if op not in allowed:
        return json.dumps({"error": f"Unknown operation {operation!r}. Use: {', '.join(allowed)}."})
    if selector and "::" not in selector:
        allowed["rename"] = {"selector", "to", "project"}
        allowed["move"] = {"selector", "destination", "project"}
    if unused := options.keys() - allowed[op]:
        raise ToolError(f"Unsupported arguments for {op}: {', '.join(sorted(unused))}")
    if op == "replace":
        if not pattern or replacement is None or not path:
            return json.dumps({"error": "replace requires pattern, replacement, and path"})
        return replace(**options, apply=apply)
    if not selector:
        return json.dumps({"error": f"{op} requires selector"})
    if op == "rename":
        if not to:
            return json.dumps({"error": "rename requires selector and to"})
        return rename(**options, apply=apply)
    if op == "move":
        if not destination:
            return json.dumps({"error": "move requires selector and destination"})
        return move(**options, apply=apply)
    if op == "edit" and not parse_extended_selector(selector).component:
        return json.dumps({"error": "edit needs a component such as [body], [returns] or "
                           "[proof]. Supply only its contents. Use replace for patterns."})
    if op == "add" and sum(x is not None for x in (before, after, at)) > 1:
        raise ToolError("Choose only one insertion position: before, after or at.")
    return modify(**options, mode="set" if op == "edit" else op, apply=apply)
