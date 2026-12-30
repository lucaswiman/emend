"""AST utilities for traversing and finding symbols in Python code."""

import fnmatch
import logging
from pathlib import Path
from typing import Callable, Optional, Tuple

from emend import emend_core
from emend.component_selector import NestedSymbol, is_wildcard
from emend.edit_session import read_source

logger = logging.getLogger(__name__)

# Re-export tree-sitter node types from emend_core so callers can do:
#   from emend.ast_utils import PyNode, PyTree, parse_source, parse_file
PyNode = emend_core.PyNode
PyTree = emend_core.PyTree
parse_source = emend_core.parse_source
parse_file = emend_core.parse_file


def get_imports(filepath: str) -> list[dict]:
    """Extract all imports from a Python file.

    Returns:
        List of dicts:
        - { 'module': 'foo.bar', 'name': 'Baz', 'asname': 'B', 'level': 0 }
        - { 'module': 'foo.bar', 'name': '*', 'level': 0 }  (for star import)
    """
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            source = f.read()
    except (OSError, UnicodeDecodeError):
        logger.debug("Could not parse imports from %s", filepath, exc_info=True)
        return []

    resolver = emend_core.PyScopeResolver(".", extension="py")
    return [
        {
            "module": name if imp["is_plain"] else imp["module"],
            "name": None if imp["is_plain"] else name,
            "asname": alias,
            "level": imp["level"],
        }
        for imp in resolver.collect_structured_imports_from_source(source, ext="py")
        for name, alias in imp["names"]
    ]


def resolve_through_reexports(
    file_path: str,
    symbol_name: str,
    resolve_module_cb: Callable[[str, int, str], Optional[str]],
    visited: Optional[set] = None,
    depth: int = 0
) -> Optional[Tuple[str, int]]:
    """Follow re-exports (star imports or explicit imports) to find the actual definition.

    Args:
        file_path: Current file to search in.
        symbol_name: Name of the symbol to find.
        resolve_module_cb: Callback (module_name, level, current_file) -> file_path.
        visited: Set of visited file paths to prevent infinite loops.
        depth: Current recursion depth.

    Returns:
        Tuple of (file_path, line_number) or None if not found.
    """
    if visited is None:
        visited = set()

    file_path_abs = str(Path(file_path).resolve())
    if file_path_abs in visited or depth > 10:
        return None
    visited.add(file_path_abs)

    if not Path(file_path).is_file():
        return None

    try:
        definitions = find_nested_definitions(file_path)
    except Exception:
        logger.debug("Could not collect definitions from %s", file_path, exc_info=True)
    else:
        symbol = find_symbol_by_path(definitions, [symbol_name])
        if symbol:
            return file_path, symbol.line_start

    # Not defined here. Check imports.
    imports = get_imports(file_path)
    
    # 1. Check explicit re-exports: from module import symbol [as alias]
    for imp in imports:
        # Match if either the name or the alias matches what we're looking for
        if imp["name"] == symbol_name or (imp["asname"] and imp["asname"] == symbol_name):
            # If it was aliased, we're looking for the original name in the target module
            target_symbol = imp["name"] if imp["asname"] == symbol_name else symbol_name
            # ``import pkg.sub as alias`` aliases a module, so the import
            # record has no ``name``. Resolve the module itself rather than
            # concatenating ``None`` with a filename below.
            aliases_module = target_symbol is None
            if aliases_module:
                target_symbol = imp["module"].rsplit(".", 1)[-1]
            target_file = resolve_module_cb(imp["module"], imp["level"], file_path)
            
            if target_file:
                # If target_file is a directory, check if the target_symbol matches a file or submodule.
                is_module = aliases_module
                if Path(target_file).is_dir():
                    candidate = Path(target_file) / (target_symbol + ".py")
                    if candidate.is_file():
                        target_file = str(candidate)
                        is_module = True
                    else:
                        init_py = Path(target_file) / "__init__.py"
                        if init_py.is_file():
                            target_file = str(init_py)
                elif Path(target_file).suffix == ".py" and Path(target_file).stem == target_symbol:
                    is_module = True
                
                result = resolve_through_reexports(
                    target_file, target_symbol, resolve_module_cb, visited, depth + 1
                )
                if result:
                    return result
                
                # If it didn't find a nested symbol but target_file exists, 
                # and it's a module we were looking for, return it.
                if is_module and Path(target_file).is_file():
                    return target_file, 1

    # 2. Check star imports: from module import *
    for imp in imports:
        if imp["name"] == "*":
            target_file = resolve_module_cb(imp["module"], imp["level"], file_path)
            if target_file:
                if Path(target_file).is_dir():
                    init_py = Path(target_file) / "__init__.py"
                    if init_py.is_file():
                        target_file = str(init_py)

                # Recursively search in the target file.
                result = resolve_through_reexports(
                    target_file, symbol_name, resolve_module_cb, visited, depth + 1
                )
                if result:
                    return result

    return None


def find_nested_definitions(
    filepath: str,
    max_depth: int | None = None,
    *,
    ext: str | None = None,
    source_override: str | None = None,
) -> list[NestedSymbol]:
    """Walk source and find all class/function definitions with nesting info.

    Uses tree-sitter via the Rust extension for parsing.
    """
    if source_override is None:
        source = read_source(filepath)
    else:
        source = source_override

    ext = ext or Path(filepath).suffix.lstrip('.') or 'py'
    from emend.analysis_store import AnalysisStore

    store = AnalysisStore.existing_for_path(filepath) or AnalysisStore.open(Path(filepath).parent)
    return [symbol.nested(max_depth) for symbol in store.symbols(source, ext)
            if symbol.kind not in ("variable", "reference")]


def find_symbol_by_path(symbols: list[NestedSymbol], path: list[str]) -> NestedSymbol | None:
    """Find a symbol by its path (e.g., ['MyClass', '_build', 'nested_func'])."""
    if not path:
        return None

    def lookup(items):
        for sym in items:
            if sym.path == path:
                return sym
            if path[:len(sym.path)] == sym.path and sym.children:
                found = lookup(sym.children)
                if found is not None:
                    return found
        return None

    return lookup(symbols)


def matches_symbol_path(parts: list[str] | tuple[str, ...], path: list[str], *, depth: int = 1) -> bool:
    """A bare * selects top-level declarations, even when namespace-qualified."""
    if path == ["*"]:
        return depth == 1
    return len(parts) == len(path) and all(
        fnmatch.fnmatchcase(part, pattern.replace("?", "[?]")) if is_wildcard(pattern) else part == pattern
        for part, pattern in zip(parts, path)
    )


def expand_wildcard_path(symbols: list[NestedSymbol], path: list[str]) -> list[NestedSymbol]:
    """Expand wildcard paths, including qualified declarations without parent nodes."""
    matches = []
    for sym in symbols:
        if matches_symbol_path(sym.path, path):
            matches.append(sym)
        elif len(sym.path) < len(path):
            matches.extend(expand_wildcard_path(sym.children, path))
    return matches


def find_symbol_by_line(symbols: list[NestedSymbol], line: int, line_end: int | None = None) -> NestedSymbol | None:
    """Find the innermost symbol that contains the given line or line range.

    Args:
        symbols: List of symbols to search
        line: Line number to search for
        line_end: Optional end line for range search (defaults to line)

    Returns:
        The innermost symbol containing the line(s), or None if not found
    """
    if line_end is None:
        line_end = line

    def find_innermost(syms: list[NestedSymbol]) -> NestedSymbol | None:
        best_match = None
        for sym in syms:
            if sym.line_start <= line <= sym.line_end and sym.line_start <= line_end <= sym.line_end:
                best_match = sym
                child_match = find_innermost(sym.children)
                if child_match:
                    best_match = child_match
        return best_match

    return find_innermost(symbols)
