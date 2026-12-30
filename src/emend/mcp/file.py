"""Small MCP interface for editing one known file with optional validation."""
from __future__ import annotations

from collections import Counter
from pathlib import Path
from string import ascii_uppercase
from typing import Callable

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

from emend.edit_session import EditSession, publish_verified_source
from emend.transform import find_pattern, replace_pattern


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


def file_server(path: Path, check: Callable[[], str], *, assist=True, max_bytes: int | None = None):
    """Bind the path once. The caller supplies a checker appropriate for this task."""
    app = MCPServer("emend")
    history: list[tuple[bytes, bytes]] = []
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

    def change(before: bytes, source: str, details: str):
        after = source.encode()
        if max_bytes is not None and len(after) > max_bytes:
            return f"Edit exceeds the {max_bytes} byte limit."
        if after == before:
            return "No change."
        publish_verified_source(path, before, after)
        history.append((before, after))
        return f"{details}\n{test()}"

    @app.tool()
    def edit(old: str, new: str, all_matches: bool = False) -> str:
        """Replace exact literal text. Set all_matches for every occurrence. Applies and tests."""
        before = path.read_bytes()
        source = before.decode().replace("\r\n", "\n")
        count = source.count(old)
        if not old or not count or (count != 1 and not all_matches):
            return f"No change. Found {count} occurrences. Use a unique nonempty fragment or all_matches."
        if max_bytes and len(source.encode()) + count * (len(new.encode()) - len(old.encode())) > max_bytes:
            return f"Edit exceeds the {max_bytes} byte limit."
        return change(before, source.replace(old, new), f"Edited {count} sites.")

    @app.tool()
    def write(source: str) -> str:
        """Replace the editable file with this complete source and run the check."""
        return change(path.read_bytes(), source, "File updated.")

    @app.tool()
    def undo() -> str:
        """Undo the last change to this file."""
        if not history or path.read_bytes() != history[-1][1]:
            return "No matching edit to undo."
        before, after = history[-1]
        publish_verified_source(path, after, before)
        history.pop()
        return "Reverted the last change."

    if assist:
        @app.tool(annotations=readonly)
        def matches(pattern: str) -> str:
            """Find structural matches. Example: old($X, $Y) captures nested argument expressions."""
            try:
                found = find_pattern(pattern, str(path))
                return f"{len(found)} matches\n" + "\n".join(
                    f"{m.line} {m.matched_text or m.node_text}" for m in found[:16])
            except ValueError as error:
                return f"Invalid pattern: {error}"

        @app.tool()
        def rewrite(pattern: str, replacement: str) -> str:
            """Apply a structural rewrite everywhere and test. Example: old($X, $Y) to new($Y, ($X) * 2)."""
            before = path.read_bytes()
            try:
                with EditSession() as edits:
                    diff, count = replace_pattern(pattern, replacement, str(path), apply=True)
                    updated = edits.read(path)
            except ValueError as error:
                return f"Edit failed: {error}"
            if not count:
                return "No matches found."
            if len(diff) > 1150:
                diff = diff[:1050] + "\n…\n" + diff[-100:]
            return change(before, updated, f"{diff}\n{count} replacement(s) applied.")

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
