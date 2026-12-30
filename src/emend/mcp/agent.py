"""Small, typed project actions for agents. Execution stays in the standard MCP handlers."""
from collections import Counter
from functools import wraps
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field, StrictBool

from emend.component_selector import parse_extended_selector
from emend.edit_session import _generate_diff, encode_like, literal_edit, normalize_newlines, publish_verified_source
from emend.file_context import PAGE_SIZE, mixed_match_note, read_page, syntax_issue
from emend.language_registry import is_source_file
from emend.mcp.analyze import reference_rows
from emend.mcp.checks import CheckScope
from emend.mcp.dispatch import EmendServer, PageOffset, source_files
from emend.mcp.edit import modify, preview, replace
from emend.mcp.find import code_matches, display_path, search as find
from emend.transform import get_symbol_source, rename_symbol

Nonempty = Annotated[str, Field(min_length=1)]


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


def _source(path: str) -> Path:
    file = Path(path)
    if not file.is_file() or not is_source_file(file):
        raise ToolError(f"Expected one existing supported source file, got {path!r}.")
    return file


def read(path: Nonempty, offset: PageOffset = 0) -> str:
    """Read source verbatim. Use the character offset shown to fetch the next page."""
    return read_page(_source(path), offset)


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


def _is_symbol_query(query):
    # A bare name must obey the same grammar as the part after a file selector.
    # This also distinguishes Rust paths like crate::run from file.rs::run.
    try:
        parse_extended_selector("**::" + query)
    except ValueError:
        return False
    return True


def _text_search(query: str, path: str) -> str:
    """One excerpt per matching line, including comments, strings and mixed markup."""
    needle = normalize_newlines(query)
    rows = []
    size = 0
    for file in source_files([path]):
        text = file.read_text(encoding="utf-8")
        line, start = 1, 0
        while (pos := text.find(needle, start)) >= 0:
            line += text.count("\n", start, pos)
            end = pos + len(needle)
            left = max(pos - 100, text.rfind("\n", 0, pos) + 1)
            right = text.find("\n", end, end + 100)
            excerpt = text[left:right if right >= 0 else end + 100]
            row = f"{display_path(file)}:{line} {excerpt}"
            rows.append(row)
            size += len(row) + 1
            if size >= PAGE_SIZE:
                return "\n".join(rows)[:PAGE_SIZE] + "\n… result limit, narrow the path or query …"
            start = text.find("\n", pos) + 1
            if start == 0:
                break
            line += 1
    return "\n".join(rows) or "No matches."


def search(query: Nonempty, mode: Literal["auto", "symbol", "code", "text", "summary"] = "auto",
           path: Nonempty = ".") -> str:
    """Find a name (definitions first), file.py::name, path or pattern like old($X). Use mode=code for uses, text for literals."""
    from emend.cli_base import detect_query_shape

    if mode == "text":
        return _text_search(query, path)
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
        if shape.is_pattern_mode or not (scoped or _is_symbol_query(query)):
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
    return "\n".join(f"{display_path(hit.file_path)}:{hit.match.line} "
                     f"{hit.match.matched_text or hit.match.node_text or ''}" for hit in rows) or "No matches."


def _require_symbol(selector: str, *, component=False):
    parsed = parse_extended_selector(selector)
    if (not parsed.file_path or not parsed.symbol_path or bool(parsed.component) != component
            or parsed.has_file_glob() or parsed.has_wildcards() or parsed.pseudo_class
            or parsed.type_filter or parsed.line_start is not None):
        example = "file.py::name[body]" if component else "file.py::name"
        raise ToolError(f"Give one exact selector such as {example}.")
    _source(parsed.file_path)
    if not component:
        get_symbol_source(parsed)
    return parsed


def references(selector: Nonempty, kind: Literal["all", "reads", "writes", "calls"] = "all") -> str:
    """List resolved uses of file.py::name. Dynamic dispatch may be missed."""
    lines = []
    rows = reference_rows(_require_symbol(selector), writes_only=kind == "writes",
                          reads_only=kind == "reads", calls_only=kind == "calls", warn=lines.append)
    for row in rows:
        tags = [tag for tag in ("definition", "import", "write") if row.get(f"is_{tag}")]
        lines.append(f"{display_path(row['file_path'])}:{row['line']}:{row['column']} {' '.join(tags)}".rstrip())
    return "\n".join(lines) or "No references."


def check(path: Nonempty = ".", rule: str = "") -> str:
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
    counts = Counter(
        f"{display_path(r.file_path)}:{r.line}:{r.col} {r.severity} {r.rule_name} {r.message}"
        for r in rows
    )
    return "\n".join(f"{n} × {line}" if n > 1 else line for line, n in counts.items()) or "No violations."


def rewrite(path: Nonempty, pattern: Nonempty, replacement: str, apply: StrictBool = False) -> str:
    """Preview all structural replacements, e.g. old($A, $B) to new($B, $A). Set apply to write."""
    return replace(pattern, replacement, path, apply=apply, include_diff=not apply)


def edit(path: Nonempty, old: Nonempty, new: str, all_matches: StrictBool = False,
         apply: StrictBool = False) -> str:
    """Replace exact text from read. Require one occurrence unless all_matches. Preview unless apply."""
    file = _source(path)
    before = file.read_bytes()
    source, count = literal_edit(before, old, new, all_matches=all_matches)
    after = encode_like(before, source)
    if before == after:
        return "No change."
    if issue := syntax_issue(file, source):
        raise ToolError(f"Edit would produce invalid syntax near {issue}. No change.")
    note = mixed_match_note(file, before, old, count)
    if not apply:
        diff = _generate_diff(path, before.decode(), after.decode())
        return preview(f"{note}\n{diff}" if note else diff)
    publish_verified_source(file, before, after)
    return f"{count} replacement(s) applied. {note}".rstrip()


def set_component(selector: Nonempty, value: str, apply: StrictBool = False) -> str:
    """Preview replacing a component like file.py::name[body] with just its contents. Set apply to write."""
    _require_symbol(selector, component=True)
    diff = modify(selector, value, apply=apply)
    if not diff:
        return "No change."
    return f"Edit applied to {selector}." if apply else preview(diff)


def rename(selector: Nonempty, to: Nonempty, apply: StrictBool = False) -> str:
    """Rename file.py::name and resolved uses. Check dynamic calls in the preview. Set apply to write."""
    parsed = _require_symbol(selector)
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
    for fn in (read, search, references, check, edit, rewrite, set_component, rename):
        server.action(read_only=fn in (read, search, references, check))(_bounded(fn))
    return server._tool_manager.list_tools()
