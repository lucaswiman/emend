"""File actions for standalone RL policies without a coding harness."""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from pydantic import StrictBool

from emend.edit_session import EditSession, encode_like, normalize_newlines, publish_verified_source
from emend.file_context import file_view
from emend.mcp.dispatch import EmendServer, PageOffset
from emend.transform import replace_pattern


PAGE_SIZE = 3600


def read_page(path: Path, offset: int, *, assist=False) -> str:
    """Page by decoded character, using the same newline normalization as edit."""
    if offset < 0 or offset > path.stat().st_size:
        raise ValueError("Offset outside file.")
    with path.open(encoding="utf-8") as stream:
        remaining = offset
        while remaining:
            block = stream.read(min(remaining, 65536))
            if not block:
                raise ValueError("Offset past end of file.")
            remaining -= len(block)
        page = stream.read(PAGE_SIZE + 1)
    if len(page) > PAGE_SIZE:
        return page[:PAGE_SIZE] + f"\n… more source, call read with offset={offset + PAGE_SIZE} …"
    # Only a complete file can be parsed for structural suggestions.
    return file_view(path, page, assist=assist and offset == 0)


def literal_edit(original: bytes, old: str, new: str, *, all_matches: bool,
                 max_bytes: int | None = None) -> tuple[str, int]:
    """Plan a literal edit using the same line endings as the read action."""
    source = normalize_newlines(original.decode())
    old, new = normalize_newlines(old), normalize_newlines(new)
    if not old:
        raise ValueError("No change. Give a nonempty fragment from read.")
    count = source.count(old)
    if count == 0:
        raise ValueError("No change. Text not found. Copy the exact text from read, including whitespace.")
    # str.count and replace skip overlapping matches. A unique edit must
    # identify one possible start, even for e.g. "aba" in "ababa".
    if not all_matches and (count > 1 or source.find(old) != source.rfind(old)):
        matches = str(count) if count > 1 else "overlapping"
        raise ValueError(
            f"No change. Found {matches} occurrences. Include surrounding text to select one. "
            "all_matches replaces literal text even in comments, strings and longer names."
        )
    # Reject huge expansions before allocating them.
    if max_bytes is not None and len(source.encode()) + count * (len(new.encode()) - len(old.encode())) > max_bytes:
        raise ValueError(f"Edit exceeds the {max_bytes} byte limit.")
    return source.replace(old, new), count


def file_server(path: Path, check: Callable[[], str], *, assist=True,
                max_bytes: int | None = None, whole_program: bool = False):
    """Bind a checked editor, or just write for tasks accepting complete programs."""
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
        return f"{details}\n{check()}"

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
        return change(before, source, f"Edited {count} site{'s' if count != 1 else ''}.")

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
