"""A request-local source snapshot for composing edits before publication."""
from collections.abc import Callable
from contextvars import ContextVar
import difflib
from io import StringIO
from pathlib import Path


_active: ContextVar["EditSession | None"] = ContextVar("edit_session", default=None)


def _generate_diff(file_path: str, old_code: str, new_code: str) -> str:
    # Show the same lines as read, including for CR-only files. splitlines()
    # also treats form feeds and Unicode separators inside literals as EOL.
    lines = difflib.unified_diff(
        StringIO(old_code, newline=None).readlines(), StringIO(new_code, newline=None).readlines(),
        fromfile=file_path, tofile=file_path,
    )
    # difflib leaves unterminated lines adjacent to the next diff record.
    return "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                   for line in lines)


def current_edit_session():
    return _active.get()


def normalize_newlines(text: str) -> str:
    """Use the same text coordinates as a universal-newline read."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def read_source(path: str | Path) -> str:
    session = _active.get()
    return session.read(path) if session else Path(path).read_text()


def read_pattern_sources(paths: list[str], hints: list[str], *, strict: bool) -> list[tuple[str, str]]:
    """Use the same line boundaries for batch matching as for a single-file edit."""
    from emend import emend_core

    # The native reader also serves byte-based indexes and rename operations.
    # Normalize only the text view used for pattern matching and checking.
    files = emend_core.read_and_filter_files(paths, hints, strict=strict)
    for i, (path, text) in enumerate(files):
        if "\r" in text:
            files[i] = (path, normalize_newlines(text))
    return files


def write_source(
    path: str | Path, source: str, *, extension: str | None = None, validated: bool = False,
    original: str | None = None,
) -> None:
    session = _active.get()
    if session:
        path = Path(path).resolve()
        current = session.read(path)
        if original is not None and original != current:
            raise ValueError(f"Source changed during editing: {path}")
        session.staged[path] = (source, extension or path.suffix.lstrip("."))
        if not validated:
            session.needs_validation.add(path)
    elif original is not None:
        path = Path(path)
        before = path.read_bytes()
        if normalize_newlines(before.decode()) != original:
            raise ValueError(f"Source changed during editing: {path}")
        after = encode_like(before, source)
        if before != after:
            publish_verified_source(path, before, after)
    else:
        Path(path).write_text(source)


class EditSession:
    """Compose existing-file edits; publish only after every operation succeeds."""

    def __init__(self):
        self.original: dict[Path, bytes] = {}
        self.staged: dict[Path, tuple[str, str]] = {}
        # A mixed batch still needs whole-file validation if any operation
        # lacked a more precise check of the edited declarations.
        self.needs_validation: set[Path] = set()

    def __enter__(self):
        if _active.get() is not None:
            raise RuntimeError("Cannot nest edit sessions")
        self._token = _active.set(self)
        return self

    def __exit__(self, *exc):
        _active.reset(self._token)

    def read(self, path: str | Path) -> str:
        path = Path(path).resolve()
        if path in self.staged:
            return self.staged[path][0]
        if path not in self.original:
            self.original[path] = path.read_bytes()
        return normalize_newlines(self.original[path].decode())

    def publish(self, apply: bool) -> str:
        from emend import emend_core

        changed = {}
        for path, (source, ext) in self.staged.items():
            before = self.original[path]
            after = encode_like(before, source)
            if before == after:
                continue
            if path in self.needs_validation and not emend_core.validate_syntax(source, ext, fragment=False):
                raise ValueError(f"Planned edit would produce invalid syntax: {path}")
            changed[path] = before, after
        for path, original in self.original.items():
            if path.read_bytes() != original:
                raise ValueError(f"Source changed during batch planning: {path}")
        output = "".join(_generate_diff(str(path), before.decode(), after.decode())
                         for path, (before, after) in changed.items())
        if apply:
            publish_changes(changed)
        return output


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


def encode_like(original: bytes, source: str) -> bytes:
    """Keep original line endings even when tools see normalized text."""
    if b"\r" not in original:
        return source.encode()
    source = normalize_newlines(source)
    if b"\n" not in original:
        return source.replace("\n", "\r").encode()
    if original.count(b"\r") == original.count(b"\n") == original.count(b"\r\n"):
        return source.replace("\n", "\r\n").encode()

    # Only mixed files need line alignment. Keep the original terminators
    # of surviving lines and pair up replaced lines within each hunk.
    before = original.splitlines(keepends=True)
    after = source.encode().split(b"\n")
    endings = [b"\n"] * (len(after) - 1)
    matcher = difflib.SequenceMatcher(None, original.splitlines(), after)
    for _, i, j, k, l in matcher.get_opcodes():
        for old, new in zip(before[i:j], range(k, min(l, len(endings)))):
            if old.endswith((b"\r", b"\n")):
                endings[new] = old[len(old.rstrip(b"\r\n")):]
    # A lone CR followed by an empty LF line would become one CRLF.
    # Continue the CR style across such blank lines so read sees both breaks.
    for i in range(1, len(endings)):
        if not after[i] and endings[i - 1] == b"\r" and endings[i] == b"\n":
            endings[i] = b"\r"
    return b"".join(line + ending for line, ending in zip(after, endings)) + after[-1]


def publish_changes(changes: dict[Path, tuple[bytes, bytes]], *, finalize: Callable[[], None] | None = None) -> None:
    """Roll back earlier saves if a write or the final module relocation fails."""
    from emend.language_plugins import VerificationError

    if len(changes) > 1:
        for path, (before, _) in changes.items():
            with path.open("r+b") as source:
                if source.read() != before:
                    raise VerificationError(f"Source changed during planning: {path}")
    saved = []
    try:
        for path, (before, after) in changes.items():
            publish_verified_source(path, before, after)
            saved.append(path)
        if finalize is not None:
            finalize()
    except (OSError, VerificationError) as failure:
        unrestored = []
        for path in reversed(saved):
            before, after = changes[path]
            try:
                # Never roll back over an intervening edit.
                publish_verified_source(path, after, before)
            except (OSError, VerificationError) as error:
                unrestored.append(f"{path} ({error})")
        if unrestored:
            raise VerificationError(f"{failure}. Could not restore {', '.join(unrestored)}") from failure
        raise


def publish_verified_source(path: Path, original: bytes, candidate: bytes) -> None:
    """Publish one verified file atomically, retaining its permission bits."""
    from contextlib import nullcontext
    import os
    import stat
    import tempfile
    from emend.language_plugins import VerificationError

    temporary = tempfile.NamedTemporaryFile(dir=path.parent, prefix=".emend-", delete=False)
    try:
        with temporary:
            temporary.write(candidate)
            temporary.flush()
            os.fsync(temporary.fileno())
        # Only serialize publication. A racing writer may have opened the
        # old inode, so compare against the path again under the lock.
        with path.open("r+b") if os.name == "posix" else nullcontext() as guard:
            if guard is not None:
                import fcntl
                try:
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise VerificationError(f"Source is locked by another writer: {path}") from error
            current = path.lstat()
            if (not stat.S_ISREG(current.st_mode)
                    or (guard is not None and not os.path.samestat(os.fstat(guard.fileno()), current))
                    or (guard.read() if guard is not None else path.read_bytes()) != original):
                raise VerificationError(f"Source changed during verification: {path}")
            os.chmod(temporary.name, stat.S_IMODE(current.st_mode))
            os.replace(temporary.name, path)
    finally:
        Path(temporary.name).unlink(missing_ok=True)
