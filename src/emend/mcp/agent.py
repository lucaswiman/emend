"""Small, typed project actions for agents. Execution stays in the standard MCP handlers."""
from collections import Counter
from functools import wraps
import json
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools import Tool
from mcp.types import ToolAnnotations
from pydantic import Field, StrictBool

from emend.component_selector import parse_extended_selector
from emend.mcp.analyze import references as find_references
from emend.mcp.checks import check as run_checks
from emend.mcp.edit import replace, transform
from emend.mcp.find import search as find

Nonempty = Annotated[str, Field(min_length=1)]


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


def search(query: Nonempty, mode: Literal["symbol", "code", "summary"] = "symbol",
           path: Nonempty = ".") -> str:
    """Locate a name or read file.py::name. For code use old($X). For summary query a path."""
    if mode == "symbol" and path == "." and Path(query).exists():
        mode = "summary"
    files = None if mode == "summary" else [path]
    return find(mode=mode, query=query, files=files).rstrip("\n") or "No matches."


def _require_symbol(selector: str) -> None:
    parsed = parse_extended_selector(selector)
    if not parsed.file_path or not parsed.symbol_path or parsed.component:
        raise ToolError("Use the file.py::name selector from search, including the file path.")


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
    rows = json.loads(run_checks(paths=[path], rule=rule or None))
    if isinstance(rows, dict):
        return rows["error"]
    counts = Counter(
        f"{r['file']}:{r['line']}:{r['col']} {r['severity']} {r['rule']} {r['message']}"
        for r in rows
    )
    return "\n".join(f"{n} × {line}" if n > 1 else line for line, n in counts.items()) or "No violations."


def rewrite(path: Nonempty, pattern: Nonempty, replacement: Nonempty, apply: StrictBool = False) -> str:
    """Preview all structural replacements, e.g. old($A, $B) to new($B, $A). Set apply to write."""
    return replace(pattern, replacement, path, apply=apply, include_diff=not apply)


def edit(selector: Nonempty, value: str, apply: StrictBool = False) -> str:
    """Preview replacing a component like file.py::name[body] with just its contents. Set apply to write."""
    return transform("edit", selector=selector, value=value, apply=apply)


def rename(selector: Nonempty, to: Nonempty, apply: StrictBool = False) -> str:
    """Preview renaming file.py::name and its references. Set apply to write."""
    _require_symbol(selector)
    return transform("rename", selector=selector, to=to, apply=apply)


def project_tools():
    for fn in (search, references, check, rewrite, edit, rename):
        yield Tool.from_function(
            _bounded(fn), structured_output=False,
            annotations=ToolAnnotations(readOnlyHint=fn in (search, references, check)),
        )
