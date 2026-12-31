"""Pattern matching, find, replace, copy, and symbol source utilities."""
from __future__ import annotations
from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING
import logging
import re

from ..component_selector import ExtendedSelector, SymbolNotFoundError
from ..pattern import (
    parse_pattern,
    compile_pattern_to_rust_ir,
    compile_constraint_to_rust_ir,
)
from emend import emend_core as _rust
from emend.errors import BUG_EXCEPTIONS
from emend.edit_session import read_source, write_source
from .components import _extract_string_content_from_text

if TYPE_CHECKING:
    from ..component_selector import NestedSymbol
    from ..type_oracle import TypeOracle

logger = logging.getLogger(__name__)

# Replacement-template references. Captured text is inserted as an opaque
# value while scanning, so a ``$Y`` occurring inside a ``$X`` capture is never
# interpreted as another template reference.
_TEMPLATE_REF_RE = re.compile(
    r"\$\{(?P<content>[A-Za-z_][A-Za-z0-9_]*)\.content\}"
    r"|\$(?P<ellipsis>\.\.\.)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
)
_EMPTY_ELLIPSIS = "\x00"
_EMPTY_ELLIPSIS_SEPARATOR_RE = re.compile(
    r"([\(\[])\s*\x00\s*,\s*"
    r"|,\s*\x00\s*,"
    r"|,\s*\x00\s*(?=[\)\]])"
)

@dataclass
class PatternMatch:
    """Represents a match of a pattern in code."""
    node_text: str | None
    captures: dict[str, str]
    line: int | None = None
    matched_text: str | None = None
    end_line: int | None = None
    col: int | None = None
    end_col: int | None = None
    capture_spans: dict[str, list[tuple[int, int, int, int]]] = field(default_factory=dict)
    byte_range: tuple[int, int] | None = field(default=None, compare=False, repr=False)



def _filter_matches_by_import(
    matches: list[PatternMatch],
    imported_from: str,
    file_path: str,
    project_root: str,
    content: str,
) -> list[PatternMatch]:
    """Post-filter pattern matches to only include those where the root name
    is imported from the specified module.

    Uses PyScopeResolver to resolve the qualified name of the leftmost
    name in each match and verifies it matches the target module.
    """
    if not matches:
        return []

    # Use a single resolver per file for efficiency
    resolver = _rust.PyScopeResolver(project_root, Path(file_path).suffix.lstrip("."))
    resolver.index_file(file_path, content)

    # Resolve references once and index by (line, col) for O(1) lookup.
    qn_by_position: dict[tuple[int, int], str] = {}
    for qn, line, col, offset, end_offset, kind, _ann in resolver.references_in_file(file_path):
        qn_by_position.setdefault((line, col), qn)

    filtered = []
    for match in matches:
        # Extract the root name from the matched node
        # For simplicity, we use the first identifier in the matched text
        _root_match = re.search(r"[a-zA-Z_]\w*", match.node_text or "")
        root_name = _root_match.group(0) if _root_match else None
        if not root_name:
            continue

        match_qn = qn_by_position.get((match.line, match.col))

        if match_qn and match_qn.startswith(f"{imported_from}."):
            filtered.append(match)
        elif match_qn == imported_from:
            filtered.append(match)

    return filtered


def _filter_matches_by_scope_local(
    matches: list[PatternMatch],
    file_path: str,
    project_root: str,
    content: str,
) -> list[PatternMatch]:
    """Post-filter pattern matches to only include those where the root name
    is locally defined (not imported).

    Uses PyScopeResolver to check the origin of each match.
    """
    if not matches:
        return []

    resolver = _rust.PyScopeResolver(project_root, Path(file_path).suffix.lstrip("."))
    resolver.index_file(file_path, content)

    imported_positions = set(resolver.import_bound_reference_positions(file_path))

    return [
        match for match in matches
        if (match.line, match.col) not in imported_positions
    ]


def _filter_matches_by_type_oracle(
    matches: list[PatternMatch],
    constraints: dict[str, tuple[str, str]],
    type_oracle: TypeOracle,
    file_path: str,
    source: str | None = None,
) -> list[PatternMatch]:
    """Require every actual capture occurrence to satisfy its type constraint."""
    if not matches:
        return []
    from emend.type_oracle import parse_type_string

    if source is not None and source != Path(file_path).read_text():
        raise ValueError("Type-constrained matching requires source matching the file analyzed by the oracle")
    file_types = type_oracle.infer_file(Path(file_path))
    if not file_types.complete:
        raise ValueError("Type-constrained matching requires complete type inference")
    parsed = {name: (kind, parse_type_string(typ)) for name, (kind, typ) in constraints.items()}

    def satisfies(match, name, kind, expected):
        spans = match.capture_spans.get(name, [])
        if not spans:
            return False
        for line, col, end_line, end_col in spans:
            binding = file_types.type_at(line, col)
            if binding is None or end_line != line or binding.col_end != end_col:
                return False
            actual = binding.type_descriptor
            if kind == "returns":
                actual = actual.return_type
            if actual is None or not actual.matches(expected):
                return False
        return True

    return [match for match in matches if all(
        satisfies(match, name, kind, expected)
        for name, (kind, expected) in parsed.items()
    )]


def compile_matcher(pattern: str, language: str, extension: str, inside, not_inside):
    """Use one dialect for the pattern, its constraints and the source."""
    def constraint(value):
        if not value:
            return None
        compiled = compile_constraint_to_rust_ir(value, language=language, extension=extension)
        if compiled is None:
            raise ValueError(f"Unknown inside/not_inside constraint: {value!r}")
        return compiled

    compiled = compile_pattern_to_rust_ir(pattern, language=language, extension=extension)
    if compiled is None:
        raise ValueError(f"Pattern {pattern!r} could not be compiled for {language}. Use one expression or statement.")
    return compiled, constraint(inside), constraint(not_inside)


def find_pattern(
    pattern_str: str,
    file_path: str,
    scope: list[str] | None = None,
    inside: str | None = None,
    not_inside: str | None = None,
    imported_from: str | None = None,
    where: str | None = None,
    scope_local: bool = False,
    source_override: str | None = None,
    type_oracle: "TypeOracle | None" = None,
    language: str | None = None,
) -> list[PatternMatch]:
    """Find all matches of pattern in file.

    Args:
        pattern_str: Pattern string with metavariables like "print($X)"
        file_path: Path to source file to search
        scope: Optional symbol path to limit matches to (e.g., ["MyClass", "method"])
        inside: Optional constraint - only match inside this structure.
        not_inside: Optional constraint - only match outside this structure.
        imported_from: Optional module name - only match when the root name
                       in the pattern is imported from this module
        where: Optional constraint - only match inside a structure matching
               this pattern (e.g., 'class MyClass', 'def test_*').
               Alias for inside with pattern support.
        scope_local: If True, only match names that are locally defined
                     (not imported).
        source_override: If provided, search this source string instead of reading from file_path.
        type_oracle: Optional TypeOracle instance for :type[X] and :returns[X] constraints.

    Returns:
        List of matches with locations and captured values
    """
    # Handle --where as alias for --inside
    if where is not None:
        if inside is not None:
            raise ValueError("Cannot specify both 'where' and 'inside' parameters")
        inside = where

    # Validate inside/not_inside constraints
    if inside and not_inside:
        raise ValueError("Cannot specify both 'inside' and 'not_inside' parameters")

    # Parse pattern
    pattern = parse_pattern(pattern_str)
    oracle_constraints = pattern.oracle_constraints(type_oracle)

    # Read file (or use source_override)
    if source_override is not None:
        source_code = source_override
    else:
        file = Path(file_path)
        if not file.exists():
            raise FileNotFoundError(f"File not found: {file_path}")
        source_code = read_source(file)

    # ``None`` is the auto-detection sentinel.  An explicit language must be
    # honored even when the file extension suggests something else.
    if language is None:
        from emend.language_registry import detect_language
        language = detect_language(file_path) or "python"

    from emend.language_registry import grammar_extension
    ext = grammar_extension(file_path, language)

    rust_ir, inside_ir, not_inside_ir = compile_matcher(pattern_str, language, ext, inside, not_inside)

    # Find matches using Rust engine
    raw_matches = _rust.find_pattern_spans_in_files(
        [(str(file_path), source_code)], rust_ir, inside_ir, not_inside_ir,
        extension=ext
    )
    if scope is not None:
        from emend.ast_utils import find_nested_definitions, find_symbol_by_path

        symbols = find_nested_definitions(file_path, ext=ext, source_override=source_code)
        target = find_symbol_by_path(symbols, scope)
        if target is None:
            return []
        start, end = target.byte_range(file_path)
        raw_matches = [m for m in raw_matches if start <= m["start_byte"] and m["end_byte"] <= end]

    matches = []
    for m in raw_matches:
        captures = {k: v["text"] for k, v in m["captures"].items() if k != "_"}
        matches.append(PatternMatch(
            node_text=m["matched_text"],
            byte_range=(m["start_byte"], m["end_byte"]),
            captures=captures,
            line=m["line"],
            col=m["column"],
            end_line=m["end_line"],
            end_col=m["end_column"],
            matched_text=m["matched_text"],
            capture_spans={
                name: [(r["start_line"], r["start_column"] + 1,
                        r["end_line"], r["end_column"] + 1)
                       for r in capture["ranges"]]
                for name, capture in m["captures"].items() if name != "_"
            },
        ))

    # Post-filter by import origin if requested
    if imported_from is not None:
        from .project_iter import _find_project_root
        project_root = _find_project_root(file_path)
        matches = _filter_matches_by_import(
            matches, imported_from, file_path, project_root, source_code
        )

    # Post-filter by scope locality if requested
    if scope_local:
        from .project_iter import _find_project_root
        project_root = _find_project_root(file_path)
        matches = _filter_matches_by_scope_local(
            matches, file_path, project_root, source_code
        )

    # Post-filter by TypeOracle type constraints
    if oracle_constraints:
        matches = _filter_matches_by_type_oracle(
            matches, oracle_constraints, type_oracle, file_path, source_code
        )

    return matches


def _body_filter(
    pattern: str, file: str, source: str, language: str | None,
) -> Callable[[tuple[int, int] | None], bool]:
    """Test declaration containment without reparsing each declaration."""
    matches = find_pattern(pattern, file, source_override=source, language=language)
    spans = sorted(m.byte_range for m in matches if m.byte_range is not None)
    # Matches can nest. At each start keep the earliest end among all later
    # matches, so one binary search answers whether any one fits entirely.
    for i in range(len(spans) - 2, -1, -1):
        start, end = spans[i]
        spans[i] = (start, min(end, spans[i + 1][1]))

    def contains(span: tuple[int, int] | None) -> bool:
        if span is None:
            raise ValueError(f"No reliable source range for --matching in {file}")
        index = bisect_left(spans, (span[0], 0))
        return index < len(spans) and spans[index][1] <= span[1]

    return contains


def remove_symbol(selector: ExtendedSelector, apply: bool = False) -> str:
    """Return a removal diff and write it when requested."""
    from .components import _generate_diff
    original, updated = _remove_symbol_content(selector)
    if apply:
        write_source(selector.file_path, updated, extension=selector.extension)
    return _generate_diff(selector.file_path, original, updated)


def _named_symbol(source: str, selector: ExtendedSelector) -> NestedSymbol:
    from emend.ast_utils import find_nested_definitions, find_symbol_by_path

    symbols = find_nested_definitions(selector.file_path, ext=selector.extension, source_override=source)
    symbol = find_symbol_by_path(symbols, selector.symbol_path)
    if symbol is None:
        raise SymbolNotFoundError(f"Symbol {'.'.join(selector.symbol_path)} not found in {selector.file_path}")
    return symbol


def _remove_symbol_content(selector: ExtendedSelector) -> tuple[str, str]:
    source = read_source(selector.file_path)
    symbol = _named_symbol(source, selector)
    return source, _remove_symbols_from_source(selector.file_path, source, [symbol])


def _remove_symbols_from_source(file_path: str, source: str, symbols: list[NestedSymbol]) -> str:
    """Remove original-source spans once, preserving same-line neighbors."""
    data = source.encode()
    ranges = []
    for sym in symbols:
        start, end = sym.byte_range(file_path)
        line_start = data.rfind(b'\n', 0, start) + 1
        line_end = data.find(b'\n', end)
        line_end = len(data) if line_end < 0 else line_end + 1
        if not data[line_start:start].strip() and not data[end:line_end].strip():
            start, end = line_start, line_end
        ranges.append((start, end))
    kept = []
    cursor = 0
    for start, end in sorted(ranges):
        if start > cursor:
            kept.append(data[cursor:start])
        cursor = max(cursor, end)
    return b''.join([*kept, data[cursor:]]).decode()


def get_symbol_source(selector: ExtendedSelector, dedent: bool = False, *, source: str | None = None) -> str:
    """Read a dedented symbol, or a line range with optional dedentation."""
    if source is None:
        source = read_source(selector.file_path)
    if selector.line_start is None:
        return _symbol_source(source.encode(), _named_symbol(source, selector), selector)

    lines = StringIO(source).readlines()
    start = selector.line_start
    end = selector.line_end or start
    if start < 1 or end > len(lines):
        raise ValueError(f"Line range {start}-{end} out of bounds")
    code = ''.join(lines[start - 1:end])
    if dedent:
        prefix = next((line[:len(line) - len(line.lstrip(" \t"))]
                       for line in code.splitlines() if line.strip()), "")
        code = _indent_template(code, prefix, selector.language, selector.extension, dedent=True)
    return code


def _symbol_source(data: bytes, symbol: NestedSymbol, selector: ExtendedSelector) -> str:
    """Slice one symbol from the same snapshot that supplied its byte offsets."""
    start, end = symbol.byte_range(selector.file_path)
    prefix = data[data.rfind(b'\n', 0, start) + 1:start]
    if prefix.strip():
        prefix = b""
    code = (prefix + data[start:end]).decode()
    code = _indent_template(code, prefix.decode(), selector.language, selector.extension, dedent=True)
    return code if code.endswith("\n") else code + "\n"


def _collect_name_contexts(source: str) -> tuple[set[str], set[str]]:
    """Return ``(runtime_names, annotation_names)`` used in *source*.

    ``annotation_names`` only includes names that appear in annotation
    positions.  ``runtime_names`` includes names referenced in executable
    positions, including decorators, bases, defaults, and function bodies.

    Uses tree-sitter's annotation_fields config to classify identifiers.
    """
    resolver = _rust.PyScopeResolver("/tmp", "py")
    identifiers = resolver.collect_identifiers_from_source(source)

    runtime_names: set[str] = set()
    annotation_names: set[str] = set()

    for name, in_annotation in identifiers:
        if in_annotation:
            annotation_names.add(name)
        else:
            runtime_names.add(name)

    return runtime_names, annotation_names


def _resolve_relative_module(
    level: int,
    module: str,
    source_file: str,
    project_path: str | None,
) -> str:
    """Convert a relative import into an absolute module path.

    ``level`` is the number of leading dots (``stmt.level`` from AST),
    ``module`` is the dotted name after the dots (may be empty for
    ``from . import X``), and ``source_file`` is the file containing the
    import.

    Returns the fully-qualified module name, or falls back to ``module``
    unchanged if resolution is not possible.
    """
    if project_path is None:
        return module

    from .project_iter import _file_to_module
    src_module = _file_to_module(source_file, project_path)
    # Compute the package that owns source_file.
    if Path(source_file).stem == "__init__":
        # ``_file_to_module`` already maps pkg/__init__.py to pkg.
        package = src_module
    elif "." in src_module:
        package = src_module.rsplit(".", 1)[0]
    else:
        package = ""

    parts = package.split(".") if package else []
    # ``from . import X`` has level=1, meaning current package (0 levels up).
    # ``from .. import X`` has level=2, meaning 1 level up, etc.
    levels_up = level - 1
    if levels_up > len(parts):
        return module  # can't resolve — too many dots
    base_parts = parts[: len(parts) - levels_up] if levels_up else parts

    if module:
        base_parts.append(module)
    return ".".join(base_parts) if base_parts else module


def analyze_imports(
    symbol_source: str,
    source_file: str,
    source_module: str | None = None,
    project_path: str | None = None,
) -> list[str]:
    """Analyze which imports from source_file are needed by symbol_source.

    Args:
        symbol_source: Source code of the symbol being copied
        source_file: Path to file where symbol originated (to read imports from)
        source_module: Dotted module name of source_file.  When provided,
            top-level names that are *defined* in source_file (classes,
            functions, assignments) rather than imported are also pulled in as
            ``from source_module import Name`` statements so the destination
            file remains self-contained after a move (issue #138 Bug 2).
        project_path: Project root for resolving relative imports to absolute.

    Returns:
        List of import statement strings needed for the symbol

    Example:
        >>> source = "def func():\\n    return ast.parse('x = 1')"
        >>> imports = analyze_imports(source, "module.py")
        >>> # Returns ["import ast"] if module.py has that import
    """
    runtime_names, annotation_names = _collect_name_contexts(symbol_source)
    used_names = runtime_names | annotation_names
    if not used_names:
        return []

    source_path = Path(source_file)
    if not source_path.exists():
        return []

    from .project_iter import _find_project_root, _file_to_module
    # Use tree-sitter scope resolver to parse imports from source file.
    proj_root = (
        str(Path(project_path).resolve())
        if project_path is not None
        else _find_project_root(source_file)
    )
    resolver = _rust.PyScopeResolver(proj_root, "py")
    try:
        source_content = source_path.read_text()
        resolver.index_file(str(source_path.resolve()), source_content)
    except Exception:
        logger.debug(
            "could not index %s for import analysis", source_path, exc_info=True,
        )
        return []

    structured_imports = resolver.structured_imports_in_file(
        str(source_path.resolve())
    )

    needed_imports = []
    covered_names: set[str] = set()

    for imp in structured_imports:
        if imp["is_plain"]:
            # Plain `import X` / `import X as A` statements.
            for name, alias in imp["names"]:
                effective_name = alias or name.split('.')[0]
                if effective_name in used_names:
                    covered_names.add(effective_name)
                    if alias:
                        needed_imports.append(f"import {name} as {alias}")
                    else:
                        needed_imports.append(f"import {name}")
        else:
            # `from X import Y` statements.
            names = imp["names"]
            if names and names[0][0] == '*':
                continue

            module_name = imp["module"]

            # Resolve relative imports to absolute so they work from the
            # destination file (which is typically in a different package).
            if imp["level"] > 0:
                module_name = _resolve_relative_module(
                    imp["level"], module_name, source_file, project_path,
                )

            used_import_names = []
            for name, alias in names:
                effective_name = alias or name
                if effective_name in used_names:
                    covered_names.add(effective_name)
                    used_import_names.append((name, alias))

            if used_import_names:
                import_parts = []
                for name, asname in used_import_names:
                    if asname:
                        import_parts.append(f"{name} as {asname}")
                    else:
                        import_parts.append(name)
                needed_imports.append(f"from {module_name} import {', '.join(import_parts)}")

    # When moving a symbol, detect locally-defined top-level names that the
    # moved symbol references.  These need TYPE_CHECKING imports to avoid
    # circular imports at runtime.
    if source_module:
        # Use definitions_in_file to find top-level defined names.
        # Top-level definitions have qn = "module.name" (one component after
        # the module prefix).  Nested definitions like "module.Class.method"
        # have more components and must be excluded.
        file_module = _file_to_module(str(source_path), project_path)
        defs = resolver.definitions_in_file(str(source_path.resolve()))
        locally_defined: set[str] = set()
        prefix = file_module + "."
        for qn, _line, _col in defs:
            if qn.startswith(prefix):
                remainder = qn[len(prefix):]
                if "." not in remainder:
                    locally_defined.add(remainder)

        # Definitions nested in the symbol being moved move with it, so a
        # recursive reference must not become an import from the old module.
        from emend import emend_core
        try:
            moved_names = {
                item["name"]
                for item in emend_core.collect_symbols_from_str(
                    symbol_source,
                    max_depth=1,
                    ext=source_path.suffix.lstrip(".") or "py",
                )
                if item.get("name") and item.get("kind") != "reference"
            }
        except Exception:
            logger.debug("Could not collect moved symbol names", exc_info=True)
            moved_names = set()
        locally_defined -= moved_names

        local_refs_needed_runtime = sorted(
            n for n in locally_defined
            if n in runtime_names and n not in covered_names
        )
        local_refs_needed_annotations = sorted(
            n for n in locally_defined
            if (
                n in annotation_names
                and n not in runtime_names
                and n not in covered_names
            )
        )

        if local_refs_needed_runtime:
            needed_imports.append(
                f"from {source_module} import {', '.join(local_refs_needed_runtime)}"
            )
        if local_refs_needed_annotations:
            needed_imports.append("from __future__ import annotations")
            type_checking_block = (
                "from typing import TYPE_CHECKING\n"
                "if TYPE_CHECKING:\n"
                + "".join(
                    f"    from {source_module} import {n}\n"
                    for n in local_refs_needed_annotations
                )
            )
            needed_imports.append(type_checking_block)

    return needed_imports


def copy_symbol(
    selector: ExtendedSelector,
    dest_file: str,
    position: str = "end",
    dedent: bool = False,
    include_imports: bool = False,
    source_module: str | None = None,
    project_path: str | None = None,
    apply: bool = False,
) -> str:
    """Copy a symbol with optional dependencies; preview unless apply is set."""
    from .components import _generate_diff
    original, updated = _copy_symbol_content(
        selector, dest_file, position, dedent, include_imports,
        source_module, project_path,
    )
    if apply:
        Path(dest_file).parent.mkdir(parents=True, exist_ok=True)
        Path(dest_file).write_text(updated)
    return _generate_diff(dest_file, original, updated)


def _copy_symbol_content(
    selector: ExtendedSelector,
    dest_file: str,
    position: str = "end",
    dedent: bool = False,
    include_imports: bool = False,
    source_module: str | None = None,
    project_path: str | None = None,
) -> tuple[str, str]:
    """Copy a symbol from one location to another.

    Args:
        selector: Extended selector specifying the source symbol
        dest_file: Path to destination file
        position: Where to insert: "start", "end" (default)
        dedent: If True, dedent the source code to remove common indentation
        include_imports: If True, analyze and include necessary imports from source file
        source_module: Dotted module name of the source file.  Passed to
            ``analyze_imports`` when ``include_imports`` is True so that
            locally-defined symbols referenced by the moved symbol also get
            import statements in the destination (issue #138 Bug 2).
        project_path: Project root for resolving relative imports to absolute.
        apply: If True, write changes to file. If False, return diff only.

    Returns:
        Unified diff showing the changes to the destination file

    Raises:
        FileNotFoundError: If source file doesn't exist
        ValueError: If symbol not found
    """
    from emend.language_registry import detect_language
    from emend.language_plugins import load_plugin

    # Get source code of the symbol
    source = get_symbol_source(selector, dedent=dedent)

    # Read destination file (create if doesn't exist)
    dest_path = Path(dest_file)
    if dest_path.exists():
        dest_content = dest_path.read_text()
    else:
        dest_content = ""

    if position == "start":
        if dest_content:
            new_content = source + "\n\n" + dest_content
        else:
            new_content = source
    else:  # "end"
        if dest_content:
            new_content = dest_content.rstrip() + "\n\n\n" + source + "\n"
        else:
            new_content = source

    # Add necessary imports to the import section of the destination file.
    # This is done AFTER appending the symbol so that imports land in the
    # proper location at the top of the file rather than being embedded at
    # the insertion point (which matters especially for "from __future__"
    # imports that must appear before any other statements, issue #138 Bug 2).
    if include_imports:
        lang = detect_language(dest_file) or "python"
        imp_handler = load_plugin(lang).import_handler
        imports = analyze_imports(source, selector.file_path, source_module=source_module, project_path=project_path)
        for imp in imports:
            pos = 0 if imp.startswith("from __future__") else -1
            try:
                new_content = imp_handler.add_import_text(imp.rstrip("\n"), pos, new_content)
            except BUG_EXCEPTIONS:
                raise
            except Exception:
                logger.debug(
                    "add_import_text failed for %r, prepending", imp, exc_info=True,
                )
                new_content = imp + "\n" + new_content

    return dest_content, new_content


def _is_valid_replacement(code: str, language: str = "python", extension: str | None = None, *, fragment: bool = True) -> bool:
    """Check structural validity with tree-sitter, not a language compiler.

    Uses tree-sitter via ``emend_core.validate_syntax``; accepts the
    fragment if no grammar is available; whole-file checks fail closed.
    Passing does not guarantee valid indentation or contextual semantics.
    """
    from emend import emend_core as _rust
    from emend.language_registry import get_extensions
    try:
        exts = get_extensions(language)
    except BUG_EXCEPTIONS:
        raise
    except Exception:
        logger.debug("get_extensions failed for %s", language, exc_info=True)
        exts = []
    ext = extension if extension in exts else exts[0] if exts else None
    if ext is None:
        return fragment
    try:
        return _rust.validate_syntax(code, ext, fragment=fragment)
    except Exception:
        if not fragment:
            raise
        logger.debug("validate_syntax failed for %s", language, exc_info=True)
        return True


def unused_captures(pattern: str, replacement: str) -> list[str]:
    """Named captures omitted by a nonempty replacement, in pattern order."""
    if not replacement:
        return []
    used = {m.group("content") or m.group("name") for m in _TEMPLATE_REF_RE.finditer(replacement)}
    return list(dict.fromkeys(
        ("$..." if mv.ellipsis else "$") + mv.name
        for mv in parse_pattern(pattern).metavars if mv.name != "_" and mv.name not in used
    ))


def _substitute_metavars(
    replacement_str: str,
    captures: dict[str, str],
    *,
    strict: bool = False,
) -> str | None:
    """Substitute metavars in replacement string with captured code.

    Returns substituted string, or None if replacement cannot be resolved
    (e.g. ${NAME.content} on a non-string).
    """
    out: list[str] = []
    pos = 0
    for ref in _TEMPLATE_REF_RE.finditer(replacement_str):
        out.append(replacement_str[pos:ref.start()])
        name = ref.group("content") or ref.group("name")
        captured = captures.get(name)
        if captured is None:
            if strict and (ref.group("content") or ref.group("ellipsis") or name.isupper() or name == "_"):
                raise ValueError(f"Unbound replacement {ref.group(0)}. Use a capture from the pattern.")
            # Unknown regular references are intentionally left untouched.
            # A missing content reference remains invalid, as before.
            if ref.group("content"):
                return None
            out.append(ref.group(0))
        elif ref.group("content"):
            content = _extract_string_content_from_text(captured)
            if content is None:
                return None
            out.append(content)
        elif not captured.strip() and ref.group("ellipsis"):
            # A sentinel confines separator cleanup to this expansion; captured
            # code can contain arbitrary commas and string literals.
            out.append(_EMPTY_ELLIPSIS)
        else:
            out.append(captured)
        pos = ref.end()
    out.append(replacement_str[pos:])
    replacement_code = "".join(out)

    def _clean_separator(match: re.Match[str]) -> str:
        # Preserve an opener for ``(empty,``; preserve one comma for doubled
        # separators; remove a trailing comma before a closing delimiter.
        if match.group(1):
            return match.group(1)
        if match.end() < len(match.string) and match.string[match.end()] in ")]":
            return ""
        return ","

    replacement_code = _EMPTY_ELLIPSIS_SEPARATOR_RE.sub(
        _clean_separator, replacement_code
    )
    return replacement_code.replace(_EMPTY_ELLIPSIS, "")


def _indent_template(template: str, indent: str, language: str, extension: str, *, dedent: bool = False) -> str:
    """Adjust structural indentation, not string contents or opaque captures."""
    if not indent:
        return template
    from emend.language_registry import get_extensions, load_config

    extensions = get_extensions(language)
    tree = _rust.parse_source(template, extension if extension in extensions else extensions[0])
    config = load_config(language)
    string_kinds = config.get("cfg", {}).get("string_nodes", [config["pattern_matching"]["string"]])
    protected = []
    nodes = [tree.root] if tree is not None else []
    while nodes:
        node = nodes.pop()
        if node.kind in string_kinds:
            protected.append((node.start_byte, node.end_byte))
        else:
            nodes.extend(node.children())
    data = template.encode()
    transform = _rust.PyFileTransform(template)
    starts = ([0] if dedent else []) + [offset + 1 for offset, byte in enumerate(data) if byte == 10 and offset + 1 < len(data)]
    for offset in starts:
        if any(start < offset < end for start, end in protected):
            continue
        if dedent:
            if data[offset:].startswith(indent.encode()):
                transform.replace_range(offset, offset + len(indent.encode()), "")
        else:
            transform.replace_range(offset, offset, indent)
    return transform.apply()


def replace_pattern(
    pattern_str: str,
    replacement_str: str,
    file_path: str,
    scope: list[str] | None = None,
    apply: bool = False,
    inside: str | None = None,
    not_inside: str | None = None,
    where: str | None = None,
    type_oracle: TypeOracle | None = None,
    language: str | None = None,
    *,
    strict: bool = False,
) -> tuple[str, int]:
    """Replace pattern matches with replacement template.

    Args:
        pattern_str: Pattern string with metavariables like "print($X)"
        replacement_str: Replacement template like "logger.info($X)"
        file_path: Path to source file to transform
        scope: Optional symbol path to limit replacements to (e.g., ["MyClass", "method"])
        apply: If True, write changes to file. If False, return diff only.
        inside: Optional constraint - only replace inside this structure.
                Keywords: "def", "async def", "class", "for", "while", "try", "with", "if".
                Patterns: "def test_*", "class MyClass", "try:", "except ValueError:".
        not_inside: Optional constraint - only replace outside this structure.
                    Supports same syntax as inside.
        where: Optional constraint - alias for inside with pattern support.
        strict: Fail the entire edit for unbound captures or invalid expansions.
        type_oracle: Optional TypeOracle instance for :type[X] and :returns[X]
                     constraints.  When present, matching is delegated to
                     ``find_pattern`` so that the oracle post-filter is applied
                     and only type-verified positions are replaced.

    Returns:
        Tuple of (diff, count) where diff is a unified diff and count is number of replacements
    """
    # Handle --where as alias for --inside
    if where is not None:
        if inside is not None:
            raise ValueError("Cannot specify both 'where' and 'inside' parameters")
        inside = where

    # Validate inside/not_inside constraints
    if inside and not_inside:
        raise ValueError("Cannot specify both 'inside' and 'not_inside' parameters")

    # Read file
    file = Path(file_path)
    if not file.exists():
        raise FileNotFoundError(f"File not found: {file_path}")

    source_code = read_source(file)

    if language is None:
        from emend.language_registry import detect_language
        language = detect_language(file_path) or "python"

    # Find all matches using find_pattern (already migrated to tree-sitter fast paths)
    matches = find_pattern(
        pattern_str, file_path, scope=scope,
        inside=inside, not_inside=not_inside,
        type_oracle=type_oracle, language=language,
        source_override=source_code,
    )

    new_code, replacement_count = rewrite_matches(
        file, source_code, matches, replacement_str, language=language, strict=strict,
    )
    if not replacement_count:
        return "", 0

    # Generate diff
    from .components import _generate_diff
    diff = _generate_diff(file_path, source_code, new_code)

    # Apply changes if requested
    if apply:
        from emend.language_registry import get_extensions
        extensions = get_extensions(language)
        extension = file.suffix.lstrip(".")
        write_source(file, new_code, original=source_code, validated=True,
                     extension=extension if extension in extensions else extensions[0])

    return diff, replacement_count


def rewrite_matches(
    file: Path,
    source_code: str,
    matches: list[PatternMatch],
    replacement_str: str,
    *,
    language: str,
    strict: bool,
) -> tuple[str, int]:
    """Rewrite preselected matches against the exact source used to find them."""
    if not matches:
        return source_code, 0

    # Build a newline offset table for the source, in BYTES.  ``PyFileTransform``
    # replaces on byte ranges and match columns from the Rust matcher are byte
    # offsets, so line starts and match lengths must be byte-based too —
    # otherwise any earlier line containing multi-byte UTF-8 characters shifts
    # the replacement to the wrong position and corrupts the file.
    source_bytes = source_code.encode("utf-8")
    line_starts = [0]
    for i, b in enumerate(source_bytes):
        if b == 0x0A:  # b'\n'
            line_starts.append(i + 1)

    # Use Rust transformation engine for byte-range replacements
    transform = _rust.PyFileTransform(source_code)
    replacement_count = 0
    accepted_ranges: list[tuple[int, int]] = []

    for match in matches:
        if match.line is None or match.col is None or match.end_line is None or match.end_col is None:
            continue

        # Convert line/col to byte offsets
        start_offset = line_starts[match.line - 1] + match.col

        if match.matched_text is not None:
            # If we have the exact matched text from Rust (potentially adjusted range),
            # use its byte length to determine the end offset.
            end_offset = start_offset + len(match.matched_text.encode("utf-8"))
        else:
            end_offset = line_starts[match.end_line - 1] + match.end_col

        # Filter out matches that are contained within a previously accepted match
        # Since find_pattern returns matches in top-down DFS order, the first match
        # of a nested set is the outermost one.
        is_contained = False
        for a_start, a_end in accepted_ranges:
            if start_offset >= a_start and end_offset <= a_end:
                is_contained = True
                break
        if is_contained:
            continue

        # Build replacement by substituting metavars
        line = source_bytes[line_starts[match.line - 1]:start_offset].decode()
        indent = line[:len(line) - len(line.lstrip())]
        template = _indent_template(replacement_str, indent, language, file.suffix.lstrip("."))
        replacement_code = _substitute_metavars(template, match.captures, strict=strict)
        if replacement_code is None:
            if strict:
                raise ValueError(f"Cannot extract string content at {file}:{match.line}.")
            continue

        # Verify replacement parses as valid syntax
        if not _is_valid_replacement(replacement_code, language=language, extension=file.suffix.lstrip(".")):
            if strict:
                raise ValueError(f"Invalid replacement syntax at {file}:{match.line}.")
            continue

        # Apply replacement to the transform
        transform.replace_match(start_offset, end_offset, replacement_code, file.suffix.lstrip("."))
        accepted_ranges.append((start_offset, end_offset))
        replacement_count += 1

    if replacement_count == 0:
        return source_code, 0

    # Apply all edits
    new_code = transform.apply()
    if new_code is None:
        raise ValueError(f"Overlapping replacements in {file}")

    if not _is_valid_replacement(new_code, language=language, extension=file.suffix.lstrip("."), fragment=False):
        raise ValueError("Replacement produces invalid syntax in the enclosing file")
    return new_code, replacement_count



# Cross-project semantic primitives
