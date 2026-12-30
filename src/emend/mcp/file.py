"""Small MCP interface for editing one known file with optional validation."""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from pydantic import StrictBool

from emend.edit_session import EditSession, encode_like, literal_edit, publish_verified_source
from emend.file_context import mixed_match_note, read_page, syntax_issue
from emend.mcp.dispatch import EmendServer, PageOffset
from emend.transform import replace_pattern


def file_server(path: Path, check: Callable[[], str] | None = None, *, assist=True,
                max_bytes: int | None = None, whole_program: bool = False):
    """Use a task checker when provided. Standalone editing reports syntax and mixed matches."""
    app = EmendServer("emend")
    history: list[tuple[bytes, bytes]] = []

    def change(before: bytes, source: str, details: str):
        after = encode_like(before, source)
        if max_bytes is not None and len(after) > max_bytes:
            return f"Edit exceeds the {max_bytes} byte limit."
        if after == before:
            return "No change."
        publish_verified_source(path, before, after)
        if not whole_program:
            history.append((before, after))
        if check is not None:
            return f"{details}\n{check()}"
        if issue := syntax_issue(path, path.read_text()):
            return f"{details}\nSyntax error near {issue}. Correct the edit or undo."
        return f"{details}\nTree-sitter syntax check passed. No tests run."

    @app.action()
    def write(source: str) -> str:
        """Submit the complete file and run the check."""
        return change(path.read_bytes(), source, "File updated.")

    if whole_program:
        return app

    @app.action(read_only=True)
    def read(offset: PageOffset = 0) -> str:
        """Fetch missing source. Continue at the offset shown on long files."""
        return read_page(path, offset, assist=assist)

    @app.action()
    def edit(old: str, new: str, all_matches: StrictBool = False) -> str:
        """Replace unique literal text and check. Set all_matches for every occurrence."""
        before = path.read_bytes()
        try:
            source, count = literal_edit(before, old, new, all_matches=all_matches, max_bytes=max_bytes)
        except ValueError as error:
            return str(error)
        details = f"Edited {count} site{'s' if count != 1 else ''}."
        if check is None and (note := mixed_match_note(path, before, old, count)):
            action = "use rewrite to match code only" if assist else "edit a unique fragment"
            details += f" {note} If unintended, undo and {action}."
        return change(before, source, details)

    @app.action()
    def undo() -> str:
        """Undo the last change to this file."""
        if not history or path.read_bytes() != history[-1][1]:
            return "No matching edit to undo."
        before, after = history[-1]
        publish_verified_source(path, after, before)
        history.pop()
        return "Reverted the last change."

    if assist:
        @app.action()
        def rewrite(pattern: str, replacement: str) -> str:
            """Rewrite all matches and check. E.g. old($X, $Y) to new($Y, ($X) * 2)."""
            before = path.read_bytes()
            try:
                with EditSession() as edits:
                    _, count = replace_pattern(pattern, replacement, str(path), apply=True, strict=True)
                    updated = edits.read(path)
            except ValueError as error:
                return f"Edit failed: {error}"
            if not count:
                return "No matches found."
            return change(before, updated, f"Rewrote {count} site{'s' if count != 1 else ''}.")

    return app


if __name__ == "__main__":
    import sys

    file_server(Path(sys.argv[1])).run()
