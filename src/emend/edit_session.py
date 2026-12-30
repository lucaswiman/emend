"""A request-local source snapshot for composing edits before publication."""
from contextvars import ContextVar
import difflib
from pathlib import Path


_active: ContextVar["EditSession | None"] = ContextVar("edit_session", default=None)


def _generate_diff(file_path: str, old_code: str, new_code: str) -> str:
    return "".join(difflib.unified_diff(
        old_code.splitlines(keepends=True), new_code.splitlines(keepends=True),
        fromfile=file_path, tofile=file_path,
    ))


def current_edit_session():
    return _active.get()


def read_source(path: str | Path) -> str:
    session = _active.get()
    return session.read(path) if session else Path(path).read_text()


def write_source(
    path: str | Path, source: str, *, extension: str | None = None, validated: bool = False,
) -> None:
    session = _active.get()
    if session:
        path = Path(path).resolve()
        session.read(path)
        session.staged[path] = (source, extension or path.suffix.lstrip("."))
        if not validated:
            session.needs_validation.add(path)
    else:
        Path(path).write_text(source)


class EditSession:
    """Compose existing-file edits; publish only after every operation succeeds."""

    def __init__(self):
        self.original: dict[Path, str] = {}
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
        if path not in self.original:
            self.original[path] = path.read_text()
        return self.staged.get(path, (self.original[path], ""))[0]

    def publish(self, apply: bool) -> str:
        from emend import emend_core

        changed = {path: (source, ext) for path, (source, ext) in self.staged.items()
                   if source != self.original[path]}
        for path, (source, ext) in changed.items():
            if path in self.needs_validation and not emend_core.validate_syntax(source, ext, fragment=False):
                raise ValueError(f"Planned edit would produce invalid syntax: {path}")
        for path, original in self.original.items():
            if path.read_text() != original:
                raise ValueError(f"Source changed during batch planning: {path}")
        output = "".join(_generate_diff(str(path), self.original[path], source)
                         for path, (source, _) in changed.items())
        if apply:
            for path, (source, _) in changed.items():
                path.write_text(source)
        return output


def literal_edit(original: bytes, old: str, new: str, *, all_matches: bool,
                 max_bytes: int | None = None) -> tuple[str, int]:
    """Plan a literal edit using the same line endings as the read action."""
    source = original.decode().replace("\r\n", "\n")
    old = old.replace("\r\n", "\n")
    new = new.replace("\r\n", "\n")
    if not old:
        raise ValueError("No change. Give a nonempty fragment from read.")
    count = source.count(old)
    if count == 0:
        raise ValueError("No change. Text not found. Copy the exact text from read, including whitespace.")
    if count > 1 and not all_matches:
        raise ValueError(f"No change. Found {count} occurrences. Use a unique fragment or all_matches.")
    # Reject huge expansions before allocating them.
    if max_bytes is not None and len(source.encode()) + count * (len(new.encode()) - len(old.encode())) > max_bytes:
        raise ValueError(f"Edit exceeds the {max_bytes} byte limit.")
    return source.replace(old, new), count


def encode_like(original: bytes, source: str) -> bytes:
    """Encode replacement text with the original file's CRLF convention."""
    if b"\r\n" in original and original.count(b"\n") == original.count(b"\r\n"):
        source = source.replace("\r\n", "\n").replace("\n", "\r\n")
    return source.encode()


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
        with path.open("rb") if os.name == "posix" else nullcontext() as guard:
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
