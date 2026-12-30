"""Small, typed project actions for agents. Execution stays in the standard MCP handlers."""
from collections import Counter
from functools import wraps
import json
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field, StrictBool, StrictInt

from emend import emend_core
from emend.component_selector import parse_extended_selector
from emend.edit_session import _generate_diff, encode_like, literal_edit, publish_verified_source
from emend.language_registry import is_source_file
from emend.mcp.analyze import references as find_references
from emend.mcp.checks import collect_checks
from emend.mcp.dispatch import EmendServer
from emend.mcp.edit import replace, transform
from emend.mcp.find import search as find
from emend.transform import get_symbol_source

Nonempty = Annotated[str, Field(min_length=1)]
PAGE_SIZE = 3600


def _bounded(fn):
    """Keep the beginning and the outcome of large previews and reports."""
    @wraps(fn)
    def call(*args, **kwargs):
        try:
            result = fn(*args, **kwargs)
        except (ValueError, FileNotFoundError, PermissionError) as error:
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


def read(path: Nonempty, offset: Annotated[StrictInt, Field(ge=0)] = 0) -> str:
    """Read source verbatim. Use the character offset shown to fetch the next page."""
    file = _source(path)
    with file.open(encoding="utf-8") as stream:
        if offset:
            if offset > file.stat().st_size or len(stream.read(offset)) < offset:
                raise ToolError("Offset past end of file.")
        page = stream.read(PAGE_SIZE + 1)
    if len(page) <= PAGE_SIZE:
        return page
    return page[:PAGE_SIZE] + f"\n… more source, call read with offset={offset + PAGE_SIZE} …"


def search(query: Nonempty, mode: Literal["symbol", "code", "summary"] = "symbol",
           path: Nonempty = ".") -> str:
    """Locate a symbol or inspect file.py::name. For code use a structural pattern like old($X). For summary query a path."""
    if mode == "symbol" and path == "." and Path(query).exists():
        mode = "summary"
    files = None if mode == "summary" else [path]
    return find(mode=mode, query=query, files=files).rstrip("\n") or "No matches."


def _require_symbol(selector: str) -> None:
    parsed = parse_extended_selector(selector)
    if not parsed.file_path or not parsed.symbol_path or parsed.component:
        raise ToolError("Use the file.py::name selector from search, including the file path.")
    get_symbol_source(parsed)


def references(selector: Nonempty, kind: Literal["all", "reads", "writes", "calls"] = "all") -> str:
    """List project uses of file.py::name."""
    _require_symbol(selector)
    rows = json.loads(find_references(selector, kind=kind))
    lines = []
    for row in rows:
        tags = [tag for tag in ("definition", "import", "write") if row.get(f"is_{tag}")]
        lines.append(f"{row['file_path']}:{row['line']}:{row['column']} {' '.join(tags)}".rstrip())
    return "\n".join(lines) or "No references."


def check(path: Nonempty = ".", rule: str = "") -> str:
    """Check project rules without fixing. Optionally select one rule."""
    rows = collect_checks([path], rule=rule or None, strict=True)
    counts = Counter(
        f"{r.file_path}:{r.line}:{r.col} {r.severity} {r.rule_name} {r.message}"
        for r in rows
    )
    return "\n".join(f"{n} × {line}" if n > 1 else line for line, n in counts.items()) or "No violations."


def rewrite(path: Nonempty, pattern: Nonempty, replacement: Nonempty, apply: StrictBool = False) -> str:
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
    if not emend_core.validate_syntax(after.decode(), file.suffix[1:], fragment=False):
        raise ToolError(f"Edit would produce invalid syntax in {path}. No change.")
    if not apply:
        return _generate_diff(path, before.decode(), after.decode())
    publish_verified_source(file, before, after)
    return f"{count} replacement(s) applied."


def set_component(selector: Nonempty, value: str, apply: StrictBool = False) -> str:
    """Preview replacing a component like file.py::name[body] with just its contents. Set apply to write."""
    return transform("edit", selector=selector, value=value, apply=apply)


def rename(selector: Nonempty, to: Nonempty, apply: StrictBool = False) -> str:
    """Preview renaming file.py::name and its references. Set apply to write."""
    _require_symbol(selector)
    return transform("rename", selector=selector, to=to, apply=apply)


def project_tools():
    server = EmendServer("emend")
    for fn in (read, search, references, check, edit, rewrite, set_component, rename):
        server.action(read_only=fn in (read, search, references, check))(_bounded(fn))
    return server._tool_manager.list_tools()
