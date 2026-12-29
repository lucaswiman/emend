"""Extended selector parsing with component access."""
import glob as glob_mod
from dataclasses import dataclass, field, replace
from pathlib import Path

from emend import emend_core


def parse_selector(selector: str) -> tuple[str, str]:
    """Split ``file::symbol`` into ``(file, symbol)``.

    If no ``::`` is present, returns ``(selector, "")`` so callers can treat
    the absence of a symbol part uniformly. Only the first ``::`` is used as a
    separator; further ``::`` occurrences stay in the symbol part.
    """
    file_part, _sep, sym_part = selector.partition("::")
    return file_part, sym_part


class SymbolNotFoundError(ValueError):
    """A file in a glob can lack a requested symbol without invalidating the lookup."""


@dataclass
class NestedSymbol:
    """Represents a discovered symbol with nesting information."""
    name: str
    kind: str  # 'class', 'function', 'async_function', 'method', 'async_method'
    line_start: int
    line_end: int
    col_offset: int
    path: list[str]  # Full path like ['MyClass', '_build', 'nested_func']
    decorators: list[str] = field(default_factory=list)
    decorator_line_start: int | None = None  # Line number of first decorator
    parameters: list[str] = field(default_factory=list)
    children: list['NestedSymbol'] = field(default_factory=list)
    start_byte: int | None = None
    end_byte: int | None = None

    def byte_range(self, file_path: str) -> tuple[int, int]:
        if self.start_byte is None or self.end_byte is None:
            raise ValueError(f"No reliable source range for {file_path}::{'.'.join(self.path)}")
        return self.start_byte, self.end_byte


def is_wildcard(segment: str) -> bool:
    """Only an unquoted asterisk is a wildcard in a symbol selector."""
    return "*" in segment and not segment.startswith("«")


@dataclass
class ExtendedSelector:
    file_path: str
    symbol_path: list[str]
    component: str | None = None
    accessor: str | int | None = None
    pseudo_class: str | None = None
    line_start: int | None = None
    line_end: int | None = None
    type_filter: str | None = None  # e.g. "returns[str]" or "type[Connection]"
    language_override: str | None = None

    @property
    def language(self) -> str:
        """Return the source language for this selector's file_path.

        Defaults to 'python' if extension is unknown.
        """
        from emend.language_registry import detect_language
        return self.language_override or detect_language(self.file_path) or "python"

    @property
    def extension(self) -> str:
        """Return the grammar extension selected for this file."""
        from emend.language_registry import grammar_extension
        return grammar_extension(self.file_path, self.language_override)

    @property
    def line_range(self) -> tuple[int, int] | None:
        """Return (line_start, line_end) tuple if both are set, else None."""
        if self.line_start is not None and self.line_end is not None:
            return (self.line_start, self.line_end)
        return None

    def has_wildcards(self) -> bool:
        """Check if selector contains wildcard patterns."""
        return any(map(is_wildcard, self.symbol_path))

    def has_file_glob(self) -> bool:
        """Check if file_path contains glob wildcards (* or ?)."""
        return '*' in self.file_path or '?' in self.file_path

    def expand_file_glob(self, language: str | None = None) -> list[str]:
        """Expand file_path glob, returning matching source files.

        Args:
            language: Source language to filter by. ``None`` detects all
                registered source-file extensions.

        Raises FileNotFoundError if no files match.
        """
        from emend.language_registry import is_source_file, matches_language
        accepts = is_source_file if language is None else (
            lambda path: matches_language(path, language)
        )
        matches = [
            path for path in glob_mod.glob(self.file_path, recursive=True)
            if accepts(path)
        ]
        if not matches:
            raise FileNotFoundError(f"No files match: {self.file_path}")
        return sorted(matches)

    def with_file_path(self, new_path: str) -> 'ExtendedSelector':
        """Return a copy with a different file_path."""
        return replace(self, file_path=new_path)

    def with_language(self, language: str | None) -> 'ExtendedSelector':
        """Return a copy carrying an explicit grammar override, when provided."""
        return replace(self, language_override=language) if language else self


def parse_extended_selector(selector_str: str) -> ExtendedSelector:
    """Parse extended selector string.

    Args:
        selector_str: Selector in format file.py::Symbol.path[component][accessor]
                      or path.to.file.SomeSymbol
                      or file.py:4 or file.py:4-10 for line-based selectors

    Returns:
        ExtendedSelector object with parsed components
    """
    (
        file_path,
        symbol_path,
        component,
        accessor,
        pseudo_class,
        line_start,
        line_end,
        type_filter,
    ) = emend_core.parse_extended_selector(selector_str)
    return ExtendedSelector(
        file_path=file_path,
        symbol_path=symbol_path,
        component=component,
        accessor=accessor,
        pseudo_class=pseudo_class,
        line_start=line_start,
        line_end=line_end,
        type_filter=type_filter,
    )
