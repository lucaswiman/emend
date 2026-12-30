"""Small MCP interface for editing one known file with optional validation."""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
from string import ascii_uppercase
from typing import Callable

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

from emend.mcp.edit import transform
from emend.mcp.find import search
from emend.transform import find_pattern


def call_patterns(path: Path) -> list[str]:
    """Suggest patterns for repeated calls, counting nested arguments structurally."""
    counts = Counter()
    for match in find_pattern("$F($...ARGS)", str(path)):
        fn = match.captures["F"]
        arity = len(match.capture_spans.get("ARGS", []))
        if fn.isidentifier() and 1 <= arity <= 8:
            args = ", ".join("$" + c for c in ascii_uppercase[:arity])
            counts[f"{fn}({args})"] += 1
    return [f"{n} × {pattern}" for pattern, n in counts.most_common(6) if n > 1]


def file_server(path: Path, check: Callable[[], str], *, assist=True):
    """Bind the path once. The caller supplies a checker appropriate for this task."""
    app = MCPServer("emend")
    history: list[tuple[str, str]] = []
    readonly = ToolAnnotations(readOnlyHint=True)

    @app.tool(annotations=readonly)
    def read() -> str:
        """Read the current editable source."""
        source = path.read_text()
        if assist and (patterns := call_patterns(path)):
            return (source + "\n--- End of source ---\n"
                    "For repeated calls, use mcp__emend__rewrite with a pattern below and your replacement.\n"
                    + "\n".join(patterns))
        return source

    @app.tool(annotations=readonly)
    def test() -> str:
        """Check the current source. Edits already run this check automatically."""
        return check()

    def change(action):
        before = path.read_text()
        try:
            details = action()
        except (ValueError, OSError) as error:
            return f"Edit failed: {error}"
        after = path.read_text()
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
        source = path.read_text()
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
        if not history or path.read_text() != history[-1][1]:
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


if __name__ == "__main__":
    import sys
    from emend.emend_core import validate_syntax

    target = Path(sys.argv[1])

    def syntax_check():
        if validate_syntax(target.read_text(), target.suffix[1:], fragment=False):
            return "Tree-sitter syntax check passed. No tests run."
        return "Syntax error. Correct the edit or undo."

    file_server(target, syntax_check).run()
