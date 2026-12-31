"""Small, typed project actions for agents. Execution stays in the standard MCP handlers."""
from collections import defaultdict
from functools import wraps
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field, StrictBool

from emend.component_selector import parse_extended_selector
from emend.file_context import syntax_issue
from emend.language_registry import is_source_file
from emend.mcp.analyze import reference_rows
from emend.mcp.checks import CheckScope
from emend.mcp.dispatch import EmendServer, source_files
from emend.mcp.edit import modify, preview, replace, require_symbol
from emend.mcp.find import code_matches, display_path, search as find, symbol_query
from emend.transform import rename_symbol

Scope = Annotated[str, Field(min_length=1, description="File, directory or glob.")]
Selector = Annotated[str, Field(min_length=1, description="One definition, e.g. file.py::Class.method.")]
Apply = Annotated[StrictBool, Field(description="True saves changes. False previews them.")]


def _bounded(fn):
    """Keep the beginning and the outcome of large previews and reports."""
    @wraps(fn)
    def call(*args, **kwargs):
        try:
            result = fn(*args, **kwargs)
        except (ValueError, OSError) as error:
            raise ToolError(str(error)) from error
        if len(result) <= 4096:
            return result
        return result[:3400] + "\n… truncated, narrow the scope for details …\n" + result[-640:]
    return call


def _check_scope(target, path):
    if path == "." or target == path:
        return
    file, scope = Path(target).resolve(), Path(path).resolve()
    if file == scope or (scope.is_dir() and file.is_relative_to(scope)):
        return
    if "*" in path or "?" in path:
        allowed = {p.resolve() for p in source_files([path])}
        if all(f.resolve() in allowed for f in source_files([target])):
            return
    raise ToolError(f"Query selects {target!r} outside path {path!r}. Give the path once.")


def _lookup_scope(target, path="."):
    _check_scope(target, path)
    if not Path(target).is_dir():
        source_files([target])


def search(
    query: Annotated[str, Field(
        min_length=1, description="Name, file.py::name, syntax like old($A), or a file to outline.")],
    mode: Annotated[Literal["auto", "symbol", "code", "summary"], Field(
        description="symbol finds definitions, code matches syntax, summary outlines a file.")] = "auto",
    path: Scope = ".",
) -> str:
    """Find definitions or syntax. Use rg in bash for text and regular expressions."""
    from emend.cli_base import detect_query_shape

    if mode == "auto" and (Path(query).exists() or is_source_file(query) and "::" not in query):
        mode = "summary"
    if mode == "summary":
        _lookup_scope(query, path)
        return find(mode="summary", query=query).strip() or "No matches."

    # ::name is a project selector. ::pkg::name is an absolute expression.
    # In explicit code mode the leading operator is always part of the pattern.
    bare_name = mode == "auto" and query.isidentifier()
    if mode == "auto" and query.startswith("::") and "::" in query[2:]:
        mode = "code"
    if mode != "code" and query.startswith("::"):
        query = query[2:]
        if not query:
            raise ToolError("Give a name or a pattern after ::.")
    shape = detect_query_shape(query, path if is_source_file(path) else None)
    if mode == "symbol" and shape.is_pattern_mode:
        raise ToolError("Use mode=code for a pattern or give one symbol name.")
    target, sep, expr = query.partition("::")
    scoped = bool(target and sep) and (is_source_file(target) or Path(target).exists() or target == "**")
    if mode == "auto" and not shape.is_line_selector:
        if shape.is_pattern_mode or not (scoped or symbol_query(query)):
            mode = "code"
    if mode == "code":
        if scoped:
            _check_scope(target, path)
            path, query = target, expr
    else:
        if shape.has_selector or shape.is_line_selector:
            _lookup_scope(parse_extended_selector(query).file_path, path)
            return find(mode="symbol", query=query).rstrip("\n") or "No matches."
        _lookup_scope(path)
        selectors = find(mode="symbol", query=query, files=[path], output="selector")
        if selectors or not bare_name:
            return "\n".join(map(display_path, selectors.splitlines())) or "No matches."

    rows = code_matches(query, [path], strict=True)
    if not rows and mode == "code" and query.isidentifier():
        return "No syntax matches. Try mode=symbol for definitions or rg in bash for literal text."
    return "\n".join(f"{display_path(hit.file_path)}:{hit.match.line} "
                     f"{hit.match.matched_text or hit.match.node_text or ''}" for hit in rows) or "No matches."


def references(
    selector: Selector,
    kind: Annotated[Literal["all", "reads", "writes", "calls"], Field(description="Filter uses by operation.")] = "all",
) -> str:
    """List resolved uses of a symbol. Dynamic dispatch may be missed."""
    lines = []
    rows = reference_rows(require_symbol(selector), writes_only=kind == "writes",
                          reads_only=kind == "reads", calls_only=kind == "calls", warn=lines.append)
    for row in rows:
        tags = [tag for tag in ("definition", "import", "write") if row.get(f"is_{tag}")]
        lines.append(f"{display_path(row['file_path'])}:{row['line']}:{row['column']} {' '.join(tags)}".rstrip())
    return "\n".join(lines) or "No references."


def check(path: Scope = ".", rule: Annotated[str, Field(description="Optional rule name.")] = "") -> str:
    """Check project rules, or just syntax if no rules are configured. No fixes or tests."""
    scope = CheckScope([path])
    if not rule and not scope.rules.exists() and not scope.rules.is_symlink():
        issues = [f"{display_path(loc)} syntax error" for f in scope.files
                  if (loc := syntax_issue(f, f.read_text(encoding="utf-8")))]
        note = "No .emend/rules.yaml. Tree-sitter syntax only. No tests run."
        if issues:
            return "\n".join([note, *issues])
        count = len(scope.files)
        return f"{note} Parsed {count} file{'s' if count != 1 else ''}."
    rows = scope.run(rule=rule or None)
    columns = defaultdict(list)
    for r in rows:
        location = f"{display_path(r.file_path)}:{r.line}"
        columns[location, f"{r.severity} {r.rule_name} {r.message}"].append(r.col)
    return "\n".join(
        f"{loc}:{cols[0]} {detail}" if len(cols) == 1 else f"{len(cols)} × {loc} {detail}"
        for (loc, detail), cols in columns.items()
    ) or "No violations."


def rewrite(
    path: Scope,
    pattern: Annotated[str, Field(min_length=1, description="Identifier or code, e.g. old($A, $B).")],
    replacement: Annotated[str, Field(description="Reuse captures, e.g. new($B, ($A) + 1).")],
    apply: Apply = False,
) -> str:
    """Change every match in one operation. $A captures a whole expression, including nested calls and commas."""
    return replace(pattern, replacement, path, apply=apply, include_diff=not apply)


def set_component(
    selector: Annotated[str, Field(min_length=1, description="Component, e.g. file.py::name[body].")],
    value: Annotated[str, Field(description="New contents of just that component.")],
    apply: Apply = False,
) -> str:
    """Replace part of one declaration, keeping the surrounding code."""
    require_symbol(selector, component=True)
    diff = modify(selector, value, apply=apply)
    if not diff:
        return "No change."
    return f"Edit applied to {selector}." if apply else preview(diff)


def rename(
    selector: Selector,
    to: Annotated[str, Field(min_length=1, description="New identifier.")],
    apply: Apply = False,
) -> str:
    """Rename a symbol and its resolved uses. Check dynamic calls separately."""
    parsed = require_symbol(selector)
    if parsed.symbol_path[-1] == to:
        return "No change."
    diffs = rename_symbol(parsed, to, apply=apply)
    if not diffs:
        raise ToolError(f"Could not resolve a rename for {selector}. No change.")
    if apply:
        return f"Rename applied to {len(diffs)} file(s)."
    return preview("".join(diffs.values()))


def project_tools():
    server = EmendServer("emend")
    for fn in (search, references, rewrite, set_component, rename, check):
        server.action(read_only=fn in (search, references, check))(_bounded(fn))
    return server._tool_manager.list_tools()
