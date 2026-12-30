"""Project file iteration, pattern search, and module utilities."""
from __future__ import annotations
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
import hashlib
import logging
import time

from emend import emend_core as _rust
from emend.edit_session import current_edit_session, read_pattern_sources, read_source, write_source

if TYPE_CHECKING:
    from ..type_oracle import TypeOracle
    from .patterns import PatternMatch

logger = logging.getLogger(__name__)


def required_pattern_names(node: dict | None) -> list[str]:
    """Only exact callee and attribute names are safe textual prefilters.

    Literal spellings can differ after parsing. A capture constraint like
    $X:int describes the node, and need never appear in the source.
    """
    if not node:
        return []
    kind = node["type"]
    if kind == "call":
        return required_pattern_names(node["func"])
    if kind == "attr" and isinstance(node["attr"], str):
        return [*required_pattern_names(node["value"]), node["attr"]]
    if kind == "name" and isinstance(node["value"], str):
        return [node["value"]]
    return []


def extract_pattern_literals(pattern_str: str, language: str = "python", *, extension=None) -> list[str]:
    from emend.pattern import compile_pattern_to_rust_ir
    return required_pattern_names(compile_pattern_to_rust_ir(pattern_str, language, extension=extension))


@dataclass
class ProjectPatternMatch:
    """A pattern match paired with its originating file path."""
    file_path: str
    match: "PatternMatch"


def find_pattern_in_project(
    pattern_str: str,
    file_paths: list[str],
    *,
    scope: list[str] | None = None,
    inside: str | None = None,
    not_inside: str | None = None,
    imported_from: str | None = None,
    scope_local: bool = False,
    type_oracle: TypeOracle | None = None,
    limit: int | None = None,
    language: str | None = "python",
    strict_files: bool = False,
) -> list[ProjectPatternMatch]:
    """Compile once per dialect, then batch the candidate files in Rust."""
    from concurrent.futures import ThreadPoolExecutor
    from emend.language_registry import detect_language, grammar_extension
    from emend.pattern import parse_pattern
    from .patterns import compile_matcher, find_pattern, PatternMatch

    parse_pattern(pattern_str).oracle_constraints(type_oracle)
    if inside and not_inside:
        raise ValueError("Cannot specify both 'inside' and 'not_inside' parameters")

    groups: dict[tuple[str, str], list[str]] = {}
    for path in file_paths:
        lang = language or detect_language(path) or "python"
        groups.setdefault((lang, grammar_extension(path, lang)), []).append(path)

    def constrained(item):
        fp, content = item
        matches = find_pattern(
            pattern_str, fp, scope=scope, inside=inside, not_inside=not_inside,
            imported_from=imported_from, scope_local=scope_local, source_override=content,
            type_oracle=type_oracle, language=language,
        )
        return [ProjectPatternMatch(fp, m) for m in matches]

    results = []
    errors = []
    for (lang, extension), paths in groups.items():
        try:
            pattern, positive, negative = compile_matcher(pattern_str, lang, extension, inside, not_inside)
        except ValueError as error:
            # In a mixed project a pattern may be legal in only one language.
            errors.append(error)
            continue
        if len(paths) == 1 or current_edit_session() is not None:
            contents = [(p, read_source(p)) for p in paths]
        else:
            contents = read_pattern_sources(paths, required_pattern_names(pattern), strict=strict_files)
        if not contents:
            continue
        if scope is not None or imported_from is not None or scope_local or type_oracle is not None:
            if len(contents) == 1:
                results.extend(constrained(contents[0]))
            else:
                with ThreadPoolExecutor() as pool:
                    for batch in pool.map(constrained, contents):
                        results.extend(batch)
            continue

        matches = _rust.find_pattern_in_files(contents, pattern, positive, negative, extension=extension)
        for fp, line, col, end_line, end_col, text, captures in matches:
            captures.pop("_", None)
            results.append(ProjectPatternMatch(fp, PatternMatch(
                node_text=text, captures=captures, line=line, col=col,
                end_line=end_line, end_col=end_col, matched_text=text,
            )))

    if errors and len(errors) == len(groups):
        raise errors[0]
    if len(groups) > 1:
        order = {fp: i for i, fp in enumerate(file_paths)}
        results.sort(key=lambda r: order[r.file_path])
    return results[:limit]


# Helper functions for cross-project operations

def _find_project_root(start_path: str) -> str:
    """Find project root by looking for markers.

    Checks for a valid Git marker or an emend config file first, then
    language-specific project files for Python, TypeScript/JS, and Rust.
    """
    from emend.project_config import find_project_root

    return str(find_project_root(start_path))


def _find_source_root(project_root: str, language: str = "python") -> str:
    """Compatibility wrapper for the canonical source-root resolver."""
    from emend.project_config import find_source_root

    return str(find_source_root(project_root, language))


def _normalize_module_qn(module: str) -> str:
    """Normalize a module name to use dots for fact-graph QN construction.

    Delegates to ``_normalize_qn`` from ``fact_graph`` which handles
    language-specific separators (``::`` for Rust, ``/`` for TypeScript),
    quotes, and relative path segments.
    """
    from emend.fact_graph import _normalize_qn
    return _normalize_qn(module)


def _file_to_module(file_path: str, project_path: str | None) -> str:
    """Compatibility wrapper for the dependency-neutral module resolver."""
    from emend.project_config import module_name_for_file

    return module_name_for_file(file_path, project_path)


from emend.file_collection import (
    collect_source_files as _collect_source_files,
    detect_project_languages,  # noqa: F401  (re-exported via emend.transform)
)



def _files_importing_module(project_root: str, module_dotted: str, language: str = "python") -> set[str] | None:
    """Return the set of files that import from *module_dotted*, or None if unknown.

    First tries the cached import_graph (instant).  Falls back to the Rust
    targeted import filter which text-prefilters then tree-sitter-parses
    only candidate files.

    Returns None if the filter cannot be applied (caller should fall back
    to scanning all files).
    """
    if current_edit_session() is not None:
        return None
    from .index import query_import_graph
    # The legacy graph stores dotted module names, which are lossy for TS/Rust.
    # Their native scan below retains exact identities; QN caching stays enabled.
    cached = query_import_graph(project_root, module_dotted) if language == "python" else None
    if cached is not None:
        return set(cached)

    source_files = _collect_source_files(project_root, language=language)
    try:
        from emend.project_config import module_resolution_context

        module_root, root_module = module_resolution_context(project_root, language)
        matching = _rust.files_importing_module(
            source_files, module_dotted, project_root, str(module_root),
            str(root_module) if root_module else None,
        )
        return set(matching)
    except Exception:
        logger.debug("Rust files_importing_module failed", exc_info=True)
        return None


def visit_project_ts(
    name_hint: str,
    project_path: str,
    target_file: str | None = None,
    candidate_files: set[str] | None = None,
    target_qnames: set[str] | None = None,
    language: str = "python",
) -> Iterator[tuple[str, str, _rust.PyScopeResolver]]:
    """Iterate over source files using tree-sitter + PyScopeResolver.

    Yields (file_path, content, resolver).
    """
    t_start = time.monotonic()
    project_root = str(Path(project_path).resolve())
    from emend.project_config import module_resolution_context
    source_files = _collect_source_files(project_root, language=language)

    # Disk-derived prefilters cannot describe an uncommitted edit snapshot.
    session = current_edit_session()
    if session is not None:
        candidate_files = target_qnames = None

    if candidate_files is not None:
        source_files = [f for f in source_files
                        if f in candidate_files
                        or (target_file and str(Path(f).resolve()) == target_file)]

    # Structural pre-filter: use tree-sitter to find files containing
    # an actual identifier matching name_hint (not just substring matches
    # in strings/comments).
    if name_hint and session is None:
        _name_matches = _rust.find_name_in_files(source_files, name_hint)
        source_files = list({m.file for m in _name_matches})
        if target_file and target_file not in source_files:
            source_files.append(target_file)

    # Read and filter files
    file_contents = ([(path, read_source(path)) for path in source_files] if session
                     else _rust.read_and_filter_files(source_files, [name_hint] if name_hint else []))
    if session and name_hint:
        file_contents = [(path, content) for path, content in file_contents if name_hint in content]

    # QN-index pre-filter
    if target_qnames:
        filtered_contents = []
        for py_file, content in file_contents:
            if target_file and str(Path(py_file).resolve()) == target_file:
                filtered_contents.append((py_file, content))
                continue

            from .index import _get_cached_qnames
            content_hash = hashlib.md5(content.encode(), usedforsecurity=False).digest()
            cached_qns = _get_cached_qnames(
                content_hash,
                file_path=str(py_file),
                project_root=project_root,
            )
            if cached_qns is not None:
                if not target_qnames.intersection(cached_qns):
                    continue
            filtered_contents.append((py_file, content))
        file_contents = filtered_contents

    # Index and yield
    for py_file, content in file_contents:
        ext = Path(py_file).suffix.lstrip('.')
        try:
            module_root, root_module = module_resolution_context(
                project_root, language, file_path=py_file,
            )
            resolver = _rust.PyScopeResolver(
                project_root, ext, str(module_root),
                str(root_module) if root_module else None,
            )
            resolver.index_file(py_file, content)
        except Exception:
            logger.debug("scope resolver failed for %s, skipping", py_file, exc_info=True)
            continue
        yield py_file, content, resolver

    logger.info("visit_project_ts: finished in %.3fs", time.monotonic() - t_start)


def _get_imports(source_code: str, language: str = "python") -> str:
    """Extract all top-level import statements as a single string."""
    from emend.language_plugins import load_plugin
    return load_plugin(language).import_handler.extract_imports(source_code)


def _add_import_text(
    import_str: str,
    position: int,
    file_path: Path,
    apply: bool,
    source_code: str,
    language: str = "python",
    extension: str | None = None,
) -> str:
    """Add an import statement to a file using text manipulation.

    Args:
        import_str: Import statement to add (e.g., "import os")
        position: 0 for prepend, -1 for append
        file_path: Path to the file
        apply: Whether to apply changes
        source_code: Original source code
        language: Source language for import handling

    Returns:
        Unified diff showing changes
    """
    from emend.language_plugins import load_plugin
    try:
        new_code = load_plugin(language).import_handler.add_import_text(
            import_str, position, source_code
        )
    except SyntaxError:
        raise ValueError(f"Cannot parse {file_path}")

    from .components import _generate_diff
    diff = _generate_diff(str(file_path), source_code, new_code)

    if apply:
        write_source(file_path, new_code, extension=extension)

    return diff
