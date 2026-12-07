"""Pure project linking for file-local extracted analysis facts.

Thin Python facade over the native Rust linker (`rust/src/fact_linker.rs`) so
all linking logic lives in a single source of truth.
"""

from __future__ import annotations

from collections.abc import Iterable

from emend import emend_core
from emend.analysis_snapshot import ExtractedFile, FileRevision

LINKER_VERSION = "1"


def _normalize_qn(value: str) -> str:
    return emend_core.normalize_qn(value)


class ModuleCatalog:
    """Known module identities in one project snapshot, backed by Rust."""

    def __init__(
        self,
        modules: Iterable[str],
        *,
        _native: emend_core.PyModuleCatalog | None = None,
    ) -> None:
        self._native = (
            _native
            if _native is not None
            else emend_core.PyModuleCatalog([str(m) for m in modules])
        )

    @classmethod
    def from_revisions(cls, revisions: Iterable[FileRevision]) -> "ModuleCatalog":
        inventory = [
            (revision.file_path, revision.language, revision.module_name)
            for revision in revisions
        ]
        return cls((), _native=emend_core.PyModuleCatalog.from_inventory(inventory))

    def resolve(self, candidate: str, language: str = "python") -> str:
        return self._native.resolve(candidate, language)


def link_extracted_files(
    files: Iterable[ExtractedFile], catalog: ModuleCatalog
) -> list[ExtractedFile]:
    """Link cached local facts without mutating inputs or reading project state."""
    linked: list[ExtractedFile] = []
    for extracted in files:
        rows = {
            key: list(value)
            for key, value in extracted.rows.items()
            if key
            not in (
                "local_refs",
                "local_imports",
                "fg_refs",
                "ref_by_block",
                "module_level_refs",
                "noncall_private_member_refs",
                "calls",
                "calls_by_callee",
                "calls_by_file",
                "method_calls",
            )
        }
        rows.update(
            catalog._native.link_file_rows(
                extracted.rows, extracted.revision.module_name
            )
        )
        linked.append(
            ExtractedFile(
                revision=extracted.revision,
                qnames=extracted.qnames,
                rows=rows,
            )
        )
    return linked
