"""Small MCP interface for editing one known file with optional validation."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

from emend.mcp.edit import transform
from emend.mcp.find import search


def file_server(path: Path, check: Callable[[], str], *, assist=True):
    """Bind the path once. The caller supplies a checker appropriate for this task."""
    app = MCPServer("emend")
    history: list[tuple[str, str]] = []
    readonly = ToolAnnotations(readOnlyHint=True)

    @app.tool(annotations=readonly)
    def read() -> str:
        """Read the current editable source."""
        return path.read_text()

    @app.tool(annotations=readonly)
    def test() -> str:
        """Check the current source. Edits already run this check automatically."""
        return check()

    def change(action):
        before = read()
        try:
            details = action()
        except (ValueError, OSError) as error:
            return f"Edit failed: {error}"
        after = read()
        if after == before:
            return "No change. " + (details or "")
        history.append((before, after))
        return f"{details}\n{test()}"

    def replace_content(contents: str, message: str):
        path.write_text(contents)
        return message

    @app.tool()
    def edit(old: str, new: str, all_matches: bool = False) -> str:
        """Replace exact literal text. Set all_matches for every occurrence. Applies and tests."""
        source = read()
        count = source.count(old)
        if not old or not count or (count != 1 and not all_matches):
            return f"No change. Found {count} occurrences. Use a unique nonempty fragment or all_matches."
        return change(lambda: replace_content(source.replace(old, new), f"Edited {count} sites."))

    @app.tool()
    def write(source: str) -> str:
        """Replace the editable file with this complete source and run the check."""
        return change(lambda: replace_content(source, "File updated."))

    @app.tool()
    def undo() -> str:
        """Undo the last change to this file."""
        if not history or read() != history[-1][1]:
            return "No matching edit to undo."
        before, _ = history.pop()
        return replace_content(before, "Reverted the last change.")

    if assist:
        @app.tool(annotations=readonly)
        def matches(pattern: str) -> str:
            """Find structural matches. Example: old($X, $Y) captures nested argument expressions."""
            try:
                data = json.loads(search(mode="code", query=pattern, files=[str(path)], output="json"))
                return f'{data["count"]} matches\n' + "\n".join(
                    f'{m["line"]} {m["code"]}' for m in data["matches"][:16])
            except ValueError as error:
                return f"Invalid pattern: {error}"

        @app.tool()
        def rewrite(pattern: str, replacement: str) -> str:
            """Apply a structural rewrite everywhere and test. Example: old($X, $Y) to new($Y, ($X) * 2)."""
            def do():
                diff = transform(operation="replace", path=str(path), pattern=pattern,
                                 replacement=replacement, apply=True)
                return diff if len(diff) <= 1200 else diff[:1070] + "\n…\n" + diff[-100:]

            return change(do)

    return app
