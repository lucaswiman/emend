"""Lean 4 syntax support and optional offline compiler reference indexes."""
from __future__ import annotations

import hashlib
import logging
from pathlib import Path
import stat
from typing import Annotated, Literal

import msgspec

from emend.analysis_snapshot import FileRevision, ReferenceFact
from emend.language_plugins import (
    LanguagePlugin, RegexCommentHandler, TreeSitterImportHandler, TreeSitterPatternCompiler,
)
from .verification import verify_proof

logger = logging.getLogger(__name__)


def _index(root: Path, source: Path, modified: int) -> tuple[Path, int] | None:
    """Use a fresh Lake artifact or the output of lean -i next to the source."""
    root = root.resolve()
    try:
        relative = source.resolve().relative_to(root)
    except ValueError:
        return None
    for candidate in (root / ".lake/build/lib/lean" / relative, source):
        path = candidate.with_suffix(".ilean")
        try:
            info = path.stat()
            if (not stat.S_ISREG(info.st_mode) or info.st_mtime_ns < modified
                    or not path.resolve().is_relative_to(root)):
                continue
        except (OSError, RuntimeError):
            continue
        identity = (str(path), info.st_dev, info.st_ino, info.st_size,
                    info.st_mtime_ns, info.st_ctime_ns)
        # FileRevision.version is a signed SQLite integer, -1 denotes absence.
        digest = hashlib.sha256(repr(identity).encode()).digest()
        return path, int.from_bytes(digest[:8], "big") >> 1
    return None


# Lean.Data.Lsp.Internal encodes RefInfo.Location as four UTF-16
# coordinates followed by the optional enclosing declaration.
_Nat = Annotated[int, msgspec.Meta(ge=0)]


class _Location(msgspec.Struct, array_like=True, forbid_unknown_fields=True):
    row: _Nat
    col: _Nat
    end: _Nat
    stop: _Nat
    caller: str = ""


class _RefInfo(msgspec.Struct):
    definition: _Location | None
    usages: list[_Location]


class _Index(msgspec.Struct):
    module: str
    version: Literal[5, 6]
    references: dict[str, _RefInfo] | list[tuple[Literal[0, 1], str, str] | _RefInfo]

    def constants(self):
        refs = self.references
        if self.version == 6 and isinstance(refs, list) and len(refs) % 2 == 0:
            pairs = iter(refs)
            for key, record in zip(pairs, pairs):
                if not isinstance(key, tuple) or not isinstance(record, _RefInfo):
                    raise ValueError("invalid .ilean reference pair")
                if key[0] == 0:  # constant, not a local binder
                    yield key[1], key[2], record
        elif self.version == 5 and isinstance(refs, dict):
            for raw, record in refs.items():
                key = msgspec.json.decode(raw, type=dict[str, dict[str, str]])
                if "c" in key:
                    yield key["c"]["m"], key["c"]["n"], record
                elif "f" not in key:
                    raise ValueError("invalid .ilean reference key")
        else:
            raise ValueError("unknown .ilean reference format")


def _source_name(module: str, name: str) -> str:
    """Map Lean's private constant prefix back to the declaration's selector."""
    prefix = f"_private.{module}."
    if name.startswith(prefix):
        number, _, local = name[len(prefix):].partition(".")
        if number.isdecimal() and local:
            return local
    return name


def _references(data: _Index, module: str, stored_path: str, source: str):
    if data.module != module:
        raise ValueError("module does not match source path")
    lines = source.split("\n")
    columns: dict[int, dict[int, int]] = {}

    def offsets(row: int):
        if row not in columns:
            mapping = columns[row] = {0: 0}
            units = size = 0
            for char in lines[row]:
                units += 1 + (ord(char) > 0xffff)
                size += len(char.encode())
                mapping[units] = size
        return columns[row]

    def position(loc: _Location):
        if ((loc.row, loc.col) > (loc.end, loc.stop) or loc.end >= len(lines)
                or loc.stop not in offsets(loc.end) or loc.col not in offsets(loc.row)):
            raise ValueError("invalid .ilean range")
        return loc.row + 1, columns[loc.row][loc.col]

    for owner, name, record in data.constants():
        if not owner or not name:
            raise ValueError("invalid constant name")
        target = f"{owner}.{_source_name(owner, name)}"
        if owner == module and record.definition is not None:
            yield ReferenceFact(target, stored_path, *position(record.definition), "definition")
        for usage in record.usages:
            caller = _source_name(module, usage.caller)
            yield ReferenceFact(target, stored_path, *position(usage),
                                "dependency" if caller else "read", f"{module}.{caller}" if caller else "")


class LeanReferences:
    def version(self, root: Path, source: Path, modified: int) -> int | None:
        index = _index(root, source, modified)
        return index[1] if index else None

    def read(self, revision: FileRevision, stored_path: str, source: str) -> list[ReferenceFact] | None:
        root, path = Path(revision.project_root), Path(revision.file_path)
        modified = path.stat().st_mtime_ns
        index = _index(root, path, modified)
        if not index or index[1] != revision.version:
            raise RuntimeError(f"compiler index changed during analysis of {path}")
        try:
            data = msgspec.json.decode(index[0].read_bytes(), type=_Index)
            refs = list(_references(data, revision.module_name, stored_path, source))
        except (OSError, ValueError, KeyError, RecursionError) as error:
            if _index(root, path, modified) != index:
                raise RuntimeError(f"compiler index changed during analysis of {path}") from error
            logger.warning("Ignoring invalid compiler index %s (%s)", index[0], error)
            refs = None
        if _index(root, path, modified) != index:
            raise RuntimeError(f"compiler index changed during analysis of {path}")
        return refs


def create_plugin() -> LanguagePlugin:
    return LanguagePlugin(
        import_handler=TreeSitterImportHandler("lean", ["lean"]),
        comment_handler=RegexCommentHandler(language="lean"),
        pattern_compiler=TreeSitterPatternCompiler("lean"),
        compiler_references=LeanReferences(),
        edit_verifier=verify_proof,
    )
