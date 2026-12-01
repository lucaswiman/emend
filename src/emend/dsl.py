"""DSL support for embedded languages.

Detects embedded DSL regions (SQL, CSS, HTML, Jinja2, GraphQL) inside
host-language string literals and standalone DSL files, extracts symbols,
and resolves cross-language links to host-language definitions.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from emend import emend_core as _rust

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

class DslKind(str, Enum):
    """Supported embedded DSL types."""
    SQL = "sql"
    CSS = "css"
    HTML = "html"
    GRAPHQL = "graphql"
    JINJA = "jinja"


class DslSymbolKind(str, Enum):
    """Kinds of symbols extracted from DSL regions."""
    TABLE = "table"
    COLUMN = "column"
    CSS_CLASS = "css_class"
    CSS_ID = "css_id"
    COMPONENT = "component"
    TEMPLATE_VAR = "template_var"
    GRAPHQL_TYPE = "graphql_type"
    GRAPHQL_FIELD = "graphql_field"


@dataclass
class DslRegion:
    """A detected embedded DSL region within a host file."""
    dsl: DslKind
    content: str                    # the DSL source text
    host_file: str                  # path to the host file
    host_start_line: int            # 1-based start line in host file
    host_start_col: int             # 0-based start column
    host_end_line: int              # 1-based end line
    host_end_col: int               # 0-based end column
    trigger: str                    # how it was detected: "call", "magic_comment", "file_extension"


@dataclass
class LinkHint:
    """A hint for resolving a DSL symbol to a host-language definition."""
    strategy: str          # "orm_model", "orm_column", "component_export", etc.
    target_pattern: str    # e.g., class name "User", component "UserCard"
    target_kind: str       # "class", "function", "variable"
    module_hint: str = ""  # optional: expected module path pattern


@dataclass
class DslSymbol:
    """A symbol extracted from an embedded DSL region."""
    name: str                       # e.g. "users", "email", "UserCard"
    kind: DslSymbolKind
    dsl: DslKind
    host_file: str
    host_line: int                  # 1-based line in host file
    host_col: int                   # 0-based column
    link_hints: list[LinkHint] = field(default_factory=list)


@dataclass
class DslLink:
    """A resolved link from a DSL symbol to a host-language definition."""
    dsl_symbol: DslSymbol
    target_qualified_name: str      # e.g. "models.User"
    target_file: str
    target_line: int
    strategy: str                   # resolution strategy used
    confidence: float               # 0.0-1.0


# ---------------------------------------------------------------------------
# Injection detection & symbol extraction (Rust-backed)
# ---------------------------------------------------------------------------

# render_template / template inheritance patterns used by resolve_jinja_links
_RENDER_TEMPLATE_RE = re.compile(
    r'render_template\s*\(\s*["\']([^"\']+)["\']\s*(?:,\s*(.+?))?\s*\)',
    re.DOTALL,
)
_KWARG_RE = re.compile(r'(\w+)\s*=')
_JINJA_BLOCK_RE = re.compile(r'\{%[-\s]*block\s+(\w+)')
_JINJA_EXTENDS_RE = re.compile(r'\{%[-\s]*extends\s+["\']([^"\']+)["\']')


def _symbols_from_rust(raw_symbols: list[tuple]) -> list[DslSymbol]:
    return [
        DslSymbol(
            name=name,
            kind=DslSymbolKind(kind),
            dsl=DslKind(dsl),
            host_file=host_file,
            host_line=host_line,
            host_col=host_col,
            link_hints=[
                LinkHint(
                    strategy=strategy,
                    target_pattern=target_pattern,
                    target_kind=target_kind,
                    module_hint=module_hint,
                )
                for strategy, target_pattern, target_kind, module_hint in hints
            ],
        )
        for name, kind, dsl, host_file, host_line, host_col, hints in raw_symbols
    ]


def detect_dsl_regions(
    file_path: str,
    source: str | None = None,
    dsls: list[DslKind] | None = None,
) -> list[DslRegion]:
    """Detect embedded DSL regions in a source file using a single Rust parse."""
    if source is None:
        try:
            source = Path(file_path).read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            logger.warning("Could not read %s: %s", file_path, e)
            return []

    dsl_names = [d.value for d in dsls] if dsls is not None else None
    raw_regions = _rust.detect_dsl_regions(file_path, source, dsl_names)
    return [
        DslRegion(
            dsl=DslKind(dsl),
            content=content,
            host_file=host_file,
            host_start_line=start_line,
            host_start_col=start_col,
            host_end_line=end_line,
            host_end_col=end_col,
            trigger=trigger,
        )
        for dsl, content, host_file, start_line, start_col, end_line, end_col, trigger in raw_regions
    ]


def extract_sql_symbols(region: DslRegion) -> list[DslSymbol]:
    """Extract table and column names from a SQL region in Rust."""
    return _symbols_from_rust(
        _rust.extract_sql_symbols(
            region.content,
            region.dsl.value,
            region.host_file,
            region.host_start_line,
            region.host_start_col,
        )
    )


def extract_jinja_symbols(region: DslRegion) -> list[DslSymbol]:
    """Extract template variables, blocks, and macros from a Jinja2 region in Rust."""
    return _symbols_from_rust(
        _rust.extract_jinja_symbols(
            region.content,
            region.dsl.value,
            region.host_file,
            region.host_start_line,
            region.host_start_col,
        )
    )


def extract_graphql_symbols(region: DslRegion) -> list[DslSymbol]:
    """Extract type and field definitions from a GraphQL region in Rust."""
    return _symbols_from_rust(
        _rust.extract_graphql_symbols(
            region.content,
            region.dsl.value,
            region.host_file,
            region.host_start_line,
            region.host_start_col,
        )
    )


# ---------------------------------------------------------------------------
# ORM Link Resolution
# ---------------------------------------------------------------------------

def _singularize(name: str) -> str:
    """Naive singularization for table-to-class mapping."""
    if name.endswith("ies"):
        return name[:-3] + "y"
    # "sses"/"xes"/"zes" → plural suffix is "es"; strip both chars
    if name.endswith("sses") or name.endswith("xes") or name.endswith("zes"):
        return name[:-2]
    # "ses" (e.g. "buses") → strip "es"
    if name.endswith("ses"):
        return name[:-2]
    # "shes" (e.g. "dishes", "crashes") → strip "es"
    if name.endswith("shes"):
        return name[:-2]
    # "ches" with a consonant before (e.g. "watches", "batches") → strip "es"
    # Vowel + ches (e.g. "caches", "niches") falls through to the generic -s rule
    if name.endswith("ches") and len(name) > 4 and name[-5] not in "aeiou":
        return name[:-2]
    # Words ending in "us" or "is" are almost always already singular in English
    # (e.g. "status", "nexus", "corpus", "analysis") – do not strip the "s".
    if name.endswith("s") and not name.endswith("ss") and not name.endswith("us") and not name.endswith("is"):
        return name[:-1]
    return name


def _to_pascal_case(name: str) -> str:
    """Convert snake_case or plain name to PascalCase."""
    return "".join(word.capitalize() for word in name.split("_"))



def _index_classes_and_tablenames(
    file_path: str,
) -> tuple[list[tuple[str, int]], dict[str, tuple[str, int]]]:
    """Index classes and ``__tablename__`` assignments in a single Rust tree-sitter parse."""
    return _rust.index_classes_and_tablenames(file_path)


def _find_tablename_mapping(file_path: str) -> dict[str, tuple[str, int]]:
    """Return mapping of tablename -> (class_name, line) for __tablename__ in file.

    Thin wrapper over :func:`_index_classes_and_tablenames` kept for backward
    compatibility with callers that only need the tablename mapping.
    """
    _classes, mapping = _index_classes_and_tablenames(file_path)
    return mapping


def _iter_project_files(
    project_root: str,
    languages: tuple[str, ...],
    suffixes: tuple[str, ...],
) -> list[Path]:
    """Collect project files for the given languages via the shared,
    gitignore-aware ``collect_source_files_scandir`` (skips ``.venv`` /
    ``node_modules`` / build dirs), filtered to *suffixes* to preserve the
    original ``rglob`` semantics.
    """
    from emend.file_collection import collect_source_files_scandir

    seen: set[str] = set()
    out: list[Path] = []
    for lang in languages:
        for p in collect_source_files_scandir(project_root, lang):
            if p in seen or (suffixes and not p.endswith(suffixes)):
                continue
            seen.add(p)
            out.append(Path(p))
    return out


def resolve_orm_links(
    dsl_symbols: list[DslSymbol],
    project_root: str,
    orm: str = "sqlalchemy",
) -> list[DslLink]:
    """Resolve DSL symbols to ORM model definitions.

    For table symbols:
    - Singularize + PascalCase the table name
    - Search for class definitions matching that name
    - Also check __tablename__ assignments for exact matches

    For column symbols:
    - Find the resolved table class, then look for attributes with the column name

    Args:
        dsl_symbols: Symbols to resolve.
        project_root: Project root directory for searching.
        orm: ORM framework ("sqlalchemy" or "django").

    Returns:
        List of DslLink objects.
    """
    # Collect all Python files in project
    py_files = _iter_project_files(project_root, ("python",), (".py",))

    # Build index: class_name -> (file_path, line)
    class_index: dict[str, tuple[str, int]] = {}
    # Build tablename index: tablename -> (class_name, file_path, line)
    tablename_index: dict[str, tuple[str, str, int]] = {}

    for py_file in py_files:
        fpath = str(py_file)
        classes, tablename_mapping = _index_classes_and_tablenames(fpath)
        for class_name, line in classes:
            if class_name not in class_index:
                class_index[class_name] = (fpath, line)
        for tablename, (class_name, line) in tablename_mapping.items():
            if tablename not in tablename_index:
                tablename_index[tablename] = (class_name, fpath, line)

    links: list[DslLink] = []

    for symbol in dsl_symbols:
        if symbol.kind != DslSymbolKind.TABLE:
            continue

        for hint in symbol.link_hints:
            if hint.strategy != "orm_model":
                continue

            target_class = hint.target_pattern
            resolved_file: str | None = None
            resolved_line: int = 0
            resolved_qname: str | None = None
            confidence: float = 0.0

            # 1) Try __tablename__ exact match (highest confidence)
            if symbol.name in tablename_index:
                found_class, found_file, found_line = tablename_index[symbol.name]
                resolved_qname = f"{Path(found_file).stem}.{found_class}"
                resolved_file = found_file
                resolved_line = found_line
                confidence = 0.95

            # 2) Try PascalCase class name match
            elif target_class in class_index:
                found_file, found_line = class_index[target_class]
                resolved_qname = f"{Path(found_file).stem}.{target_class}"
                resolved_file = found_file
                resolved_line = found_line
                confidence = 0.8

            if resolved_qname and resolved_file:
                links.append(DslLink(
                    dsl_symbol=symbol,
                    target_qualified_name=resolved_qname,
                    target_file=resolved_file,
                    target_line=resolved_line,
                    strategy=hint.strategy,
                    confidence=confidence,
                ))
                break  # Only first matching hint

    return links


def resolve_jinja_links(
    dsl_symbols: list[DslSymbol],
    project_root: str,
    framework: str = "flask",
) -> list[DslLink]:
    """Resolve Jinja2 template symbols to Python view function context variables.

    For template variables:
    - Find render_template() calls that render the template file
    - Extract keyword arguments to identify context variable sources

    For blocks:
    - Find the parent template ({% extends %}) and locate the same block

    Args:
        dsl_symbols: Jinja2 symbols to resolve.
        project_root: Project root directory for searching.
        framework: Web framework ("flask" or "django").

    Returns:
        List of DslLink objects.
    """
    links: list[DslLink] = []

    # Collect all Python files and scan for render_template calls
    py_files = _iter_project_files(project_root, ("python",), (".py",))

    # Build index: template_name -> [(file_path, line, context_vars)]
    template_contexts: dict[str, list[tuple[str, int, set[str]]]] = {}
    for py_file in py_files:
        try:
            source = py_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in _RENDER_TEMPLATE_RE.finditer(source):
            tpl_name = m.group(1)
            line = source[:m.start()].count('\n') + 1
            # Extract keyword arguments from the call
            context_args = m.group(2) or ""
            context_vars = set(_KWARG_RE.findall(context_args))
            template_contexts.setdefault(tpl_name, []).append(
                (str(py_file), line, context_vars)
            )

    # Build block index: scan template files for matching block definitions
    template_dirs = _iter_project_files(
        project_root, ("html", "jinja2"), (".html", ".jinja2", ".j2")
    )
    block_index: dict[str, list[tuple[str, int]]] = {}  # block_name -> [(file, line)]
    extends_map: dict[str, str] = {}  # child_file -> parent_template
    for tpl_file in template_dirs:
        try:
            tpl_source = tpl_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in _JINJA_EXTENDS_RE.finditer(tpl_source):
            extends_map[str(tpl_file)] = m.group(1)
        for m in _JINJA_BLOCK_RE.finditer(tpl_source):
            block_name = m.group(1)
            line = tpl_source[:m.start()].count('\n') + 1
            block_index.setdefault(block_name, []).append((str(tpl_file), line))

    for symbol in dsl_symbols:
        for hint in symbol.link_hints:
            if hint.strategy == "template_var":
                # Try to find a render_template call that passes this variable
                # Match against the symbol's host file name
                tpl_basename = Path(symbol.host_file).name
                for tpl_name, contexts in template_contexts.items():
                    # Match if template name matches the file name or ends with it
                    if tpl_basename == tpl_name or tpl_name.endswith(tpl_basename):
                        confidence = 0.85
                    # Also check for partial path matches
                    elif tpl_name in str(symbol.host_file):
                        confidence = 0.7
                    else:
                        continue
                    for ctx_file, ctx_line, ctx_vars in contexts:
                        if symbol.name in ctx_vars:
                            links.append(DslLink(
                                dsl_symbol=symbol,
                                target_qualified_name=f"{Path(ctx_file).stem}.render_template",
                                target_file=ctx_file,
                                target_line=ctx_line,
                                strategy="template_var",
                                confidence=confidence,
                            ))
                            break

            elif hint.strategy == "template_block":
                # Find matching blocks in other templates (parent or child)
                block_name = hint.target_pattern
                if block_name in block_index:
                    for blk_file, blk_line in block_index[block_name]:
                        # Skip self-reference
                        if blk_file == symbol.host_file and blk_line == symbol.host_line:
                            continue
                        # Prefer parent template blocks
                        parent_name = extends_map.get(symbol.host_file)
                        is_parent_block = parent_name is not None and (
                            Path(blk_file).name == parent_name
                            or blk_file.endswith(parent_name)
                        )
                        confidence = 0.9 if is_parent_block else 0.7
                        links.append(DslLink(
                            dsl_symbol=symbol,
                            target_qualified_name=f"{Path(blk_file).stem}.block.{block_name}",
                            target_file=blk_file,
                            target_line=blk_line,
                            strategy="template_block",
                            confidence=confidence,
                        ))

    return links


def resolve_graphql_links(
    dsl_symbols: list[DslSymbol],
    project_root: str,
) -> list[DslLink]:
    """Resolve GraphQL type and field symbols to resolver class/method definitions.

    For types:
    - Find classes with matching name or name + "Resolver"
    - Also look for @Resolver-decorated classes

    For fields:
    - Find methods on the resolved type's resolver class

    Args:
        dsl_symbols: GraphQL symbols to resolve.
        project_root: Project root directory.

    Returns:
        List of DslLink objects.
    """
    links: list[DslLink] = []

    # Scan Python and TypeScript files for resolver classes and methods
    code_files = _iter_project_files(
        project_root, ("python", "typescript"), (".py", ".ts")
    )

    # Build class/function index
    class_index: dict[str, tuple[str, int]] = {}  # class_name -> (file, line)
    method_index: dict[str, list[tuple[str, int, str]]] = {}  # method_name -> [(file, line, class)]

    for code_file in code_files:
        try:
            source = code_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        # Index classes, methods, and standalone functions via tree-sitter.
        from emend import emend_core
        ext = code_file.suffix.lstrip('.') or 'py'
        rust_syms = emend_core.collect_symbols_from_str(source, ext=ext)

        def _index_symbols(syms: list, parent_class: str | None = None) -> None:
            for sym in syms:
                kind = sym.get("kind", "")
                name = sym.get("name", "")
                line = sym.get("line", 1)
                if kind == "class":
                    if name not in class_index:
                        class_index[name] = (str(code_file), line)
                    # Recurse into children with this class as parent
                    _index_symbols(sym.get("children", []), parent_class=name)
                elif kind in ("function", "async_function", "method", "async_method"):
                    if parent_class:
                        # Method on a class — add to method_index
                        method_index.setdefault(name, []).append(
                            (str(code_file), line, parent_class)
                        )
                    else:
                        # Standalone function — add to class_index
                        if name not in class_index:
                            class_index[name] = (str(code_file), line)
                    # Recurse for nested defs (no parent_class change for nesting)
                    _index_symbols(sym.get("children", []), parent_class=parent_class)

        _index_symbols(rust_syms)

    for symbol in dsl_symbols:
        if symbol.kind == DslSymbolKind.GRAPHQL_TYPE:
            for hint in symbol.link_hints:
                if hint.strategy != "graphql_type":
                    continue
                target = hint.target_pattern
                if target in class_index:
                    found_file, found_line = class_index[target]
                    # Higher confidence for "Resolver" suffix
                    confidence = 0.9 if target.endswith("Resolver") else 0.8
                    links.append(DslLink(
                        dsl_symbol=symbol,
                        target_qualified_name=f"{Path(found_file).stem}.{target}",
                        target_file=found_file,
                        target_line=found_line,
                        strategy="graphql_type",
                        confidence=confidence,
                    ))
                    break

        elif symbol.kind == DslSymbolKind.GRAPHQL_FIELD:
            field_name = symbol.name
            parent_type = None
            for hint in symbol.link_hints:
                if hint.module_hint:
                    parent_type = hint.module_hint
                    break

            if field_name in method_index:
                for meth_file, meth_line, meth_class in method_index[field_name]:
                    # Prefer methods on the resolver class for the parent type
                    confidence = 0.7
                    if parent_type:
                        if meth_class == parent_type or meth_class == f"{parent_type}Resolver":
                            confidence = 0.9
                    links.append(DslLink(
                        dsl_symbol=symbol,
                        target_qualified_name=f"{Path(meth_file).stem}.{meth_class}.{field_name}",
                        target_file=meth_file,
                        target_line=meth_line,
                        strategy="graphql_field",
                        confidence=confidence,
                    ))
                    if confidence >= 0.9:
                        break  # Found best match

    return links


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def analyze_file(
    file_path: str,
    source: str | None = None,
    project_root: str | None = None,
    orm: str = "sqlalchemy",
) -> tuple[list[DslSymbol], list[DslLink]]:
    """Analyze a file for embedded DSL symbols and resolve links.

    Args:
        file_path: Path to the source file.
        source: Source text (read from file if None).
        project_root: Project root for link resolution.
        orm: ORM framework for link resolution.

    Returns:
        Tuple of (symbols, links).
    """
    regions = detect_dsl_regions(file_path, source=source)

    all_symbols: list[DslSymbol] = []
    for region in regions:
        if region.dsl == DslKind.SQL:
            all_symbols.extend(extract_sql_symbols(region))
        elif region.dsl == DslKind.JINJA:
            all_symbols.extend(extract_jinja_symbols(region))
        elif region.dsl == DslKind.GRAPHQL:
            all_symbols.extend(extract_graphql_symbols(region))

    links: list[DslLink] = []
    if project_root and all_symbols:
        sql_symbols = [s for s in all_symbols if s.dsl == DslKind.SQL]
        jinja_symbols = [s for s in all_symbols if s.dsl == DslKind.JINJA]
        gql_symbols = [s for s in all_symbols if s.dsl == DslKind.GRAPHQL]
        if sql_symbols:
            links.extend(resolve_orm_links(sql_symbols, project_root, orm=orm))
        if jinja_symbols:
            links.extend(resolve_jinja_links(jinja_symbols, project_root))
        if gql_symbols:
            links.extend(resolve_graphql_links(gql_symbols, project_root))

    return all_symbols, links


def format_symbols(
    symbols: list[DslSymbol],
    links: list[DslLink] | None = None,
    json_output: bool = False,
) -> str:
    """Format DSL symbols for display.

    Args:
        symbols: DSL symbols to format.
        links: Optional resolved links to include.
        json_output: If True, return JSON; otherwise human-readable text.

    Returns:
        Formatted string output.
    """
    if json_output:
        items = []
        for sym in symbols:
            item: dict = {
                "name": sym.name,
                "kind": sym.kind.value,
                "dsl": sym.dsl.value,
                "host_file": sym.host_file,
                "host_line": sym.host_line,
                "host_col": sym.host_col,
            }
            if sym.link_hints:
                item["link_hints"] = [
                    {
                        "strategy": h.strategy,
                        "target_pattern": h.target_pattern,
                        "target_kind": h.target_kind,
                        "module_hint": h.module_hint,
                    }
                    for h in sym.link_hints
                ]
            items.append(item)
        # Attach resolved links
        if links:
            link_map: dict[str, list[dict]] = {}
            for lnk in links:
                key = f"{lnk.dsl_symbol.host_file}:{lnk.dsl_symbol.name}"
                link_map.setdefault(key, []).append({
                    "target_qualified_name": lnk.target_qualified_name,
                    "target_file": lnk.target_file,
                    "target_line": lnk.target_line,
                    "strategy": lnk.strategy,
                    "confidence": lnk.confidence,
                })
            for item in items:
                key = f"{item['host_file']}:{item['name']}"
                if key in link_map:
                    item["links"] = link_map[key]
        return json.dumps(items, indent=2)

    # Human-readable text
    if not symbols:
        return ""

    lines: list[str] = []
    # Build link lookup
    link_by_name: dict[str, DslLink] = {}
    if links:
        for lnk in links:
            link_by_name[lnk.dsl_symbol.name] = lnk

    for sym in symbols:
        prefix = f"{sym.host_file}:{sym.host_line}:{sym.host_col}"
        kind_str = sym.kind.value
        dsl_str = sym.dsl.value
        line = f"{prefix}  [{dsl_str}:{kind_str}]  {sym.name}"
        if sym.name in link_by_name:
            lnk = link_by_name[sym.name]
            line += f"  -> {lnk.target_qualified_name} ({lnk.target_file}:{lnk.target_line})"
        lines.append(line)

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Find inside DSL regions
# ---------------------------------------------------------------------------

@dataclass
class DslMatch:
    """A pattern match inside a DSL region."""
    matched_text: str
    host_file: str
    host_line: int
    host_col: int
    dsl: DslKind
    captures: dict[str, str] = field(default_factory=dict)


def _compile_dsl_find_pattern(pattern: str) -> re.Pattern[str]:
    """Compile a find pattern for DSL regions.

    Supports $METAVAR placeholders that match identifiers or expressions.
    Whitespace in the pattern matches any whitespace (including newlines).
    """
    parts = re.split(r'(\$\.\.\.?\w+|\$\w+)', pattern)
    regex_parts: list[str] = []
    group_names: list[str] = []
    for part in parts:
        if part.startswith("$..."):
            name = part[4:]
            if name in group_names:
                regex_parts.append(f"(?P={name})")
                continue
            group_names.append(name)
            regex_parts.append(f'(?P<{name}>.+?)')
        elif part.startswith("$"):
            name = part[1:]
            if name in group_names:
                regex_parts.append(f"(?P={name})")
                continue
            group_names.append(name)
            regex_parts.append(f'(?P<{name}>\\w+(?:\\.\\w+)*(?:\\s*,\\s*\\w+(?:\\.\\w+)*)*)')
        else:
            # Replace runs of whitespace with \s+ so patterns match across newlines
            escaped = re.escape(part)
            escaped = re.sub(r'(\\ )+', r'\\s+', escaped)
            regex_parts.append(escaped)
    return re.compile(''.join(regex_parts), re.IGNORECASE | re.DOTALL)


def find_in_dsl(
    pattern: str,
    file_path: str,
    source: str | None = None,
    dsl_type: str = "sql",
) -> list[DslMatch]:
    """Find pattern matches inside embedded DSL regions.

    Args:
        pattern: Pattern string with optional $METAVAR placeholders.
        file_path: Path to the source file.
        source: Source text (read from file if None).
        dsl_type: DSL type to search in ("sql", "css", "html").

    Returns:
        List of DslMatch objects.
    """
    regions = detect_dsl_regions(file_path, source=source)
    compiled = _compile_dsl_find_pattern(pattern)
    matches: list[DslMatch] = []

    for region in regions:
        if region.dsl.value != dsl_type:
            continue
        for m in compiled.finditer(region.content):
            match_offset = m.start()
            lines_before = region.content[:match_offset].count('\n')
            match_line = region.host_start_line + lines_before

            # Compute column: find last newline before match in region content
            last_nl = region.content.rfind('\n', 0, match_offset)
            if last_nl == -1:
                match_col = region.host_start_col + match_offset
            else:
                match_col = match_offset - last_nl - 1

            captures = {
                k: v for k, v in m.groupdict().items() if v is not None
            }
            matches.append(DslMatch(
                matched_text=m.group(0),
                host_file=file_path,
                host_line=match_line,
                host_col=match_col,
                dsl=region.dsl,
                captures=captures,
            ))

    return matches


# ---------------------------------------------------------------------------
# Regex named group navigation
# ---------------------------------------------------------------------------

@dataclass
class RegexNamedGroup:
    """A named group in a regex pattern and its usage sites."""
    name: str
    definition_file: str
    definition_line: int
    definition_col: int
    usages: list[tuple[str, int, int]] = field(default_factory=list)  # (file, line, col)


def extract_regex_named_groups(
    file_path: str,
    source: str | None = None,
) -> list[RegexNamedGroup]:
    """Extract regex named groups and their .group() call sites from a file in Rust."""
    if source is None:
        try:
            source = Path(file_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []

    return [
        RegexNamedGroup(
            name=name,
            definition_file=def_file,
            definition_line=def_line,
            definition_col=def_col,
            usages=usages,
        )
        for name, def_file, def_line, def_col, usages in _rust.extract_regex_named_groups(
            file_path, source
        )
    ]


def find_regex_group_references(
    group_name: str,
    project_root: str,
) -> list[tuple[str, int, int]]:
    """Find all .group("name") call sites for a named regex group across a project in Rust."""
    root = Path(project_root)
    py_files = [str(p) for p in root.rglob("*.py")]
    return _rust.find_regex_group_references(group_name, py_files)


# ---------------------------------------------------------------------------
# Impact DSL integration
# ---------------------------------------------------------------------------

def find_dsl_impact(
    changed_symbols: list[str],
    project_root: str,
    orm: str = "sqlalchemy",
) -> list[tuple[str, str, str]]:
    """Find DSL regions impacted by changes to host-language symbols.

    When an ORM model class changes, find all SQL queries that reference
    the corresponding table.

    Args:
        changed_symbols: List of changed symbol selectors (e.g. "models.py::User").
        project_root: Project root directory.
        orm: ORM framework.

    Returns:
        List of (dsl_file, dsl_line, reason) tuples describing impacted DSL regions.
    """
    impacted: list[tuple[str, str, str]] = []

    # Extract class names from changed selectors
    changed_classes: set[str] = set()
    for sel in changed_symbols:
        parts = sel.split("::")
        if len(parts) >= 2:
            changed_classes.add(parts[-1].split(".")[-1])

    if not changed_classes:
        return impacted

    py_files = _iter_project_files(project_root, ("python",), (".py",))

    # Build class -> declared __tablename__ index once (single pass over files).
    class_tablenames: dict[str, set[str]] = {}
    for py_file in py_files:
        for _tn_name, (tn_class, _line) in _find_tablename_mapping(str(py_file)).items():
            class_tablenames.setdefault(tn_class, set()).add(_tn_name)

    # Build reverse mapping: class -> possible table names
    class_to_tables: dict[str, set[str]] = {}
    for cls in changed_classes:
        # Convention: PascalCase -> snake_case plural
        snake = re.sub(r'(?<!^)(?=[A-Z])', '_', cls).lower()
        tables = {snake, snake + "s", snake + "es"}
        tables |= class_tablenames.get(cls, set())
        class_to_tables[cls] = tables

    all_tables = set()
    for tables in class_to_tables.values():
        all_tables |= tables

    if not all_tables:
        return impacted

    # Scan all files for SQL regions referencing those tables
    for py_file in py_files:
        try:
            source = py_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        regions = detect_dsl_regions(str(py_file), source=source)
        for region in regions:
            if region.dsl != DslKind.SQL:
                continue
            for sym in extract_sql_symbols(region):
                if sym.kind == DslSymbolKind.TABLE and sym.name in all_tables:
                    # Find which class this table belongs to
                    for cls, tables in class_to_tables.items():
                        if sym.name in tables:
                            impacted.append((
                                str(py_file),
                                str(region.host_start_line),
                                f"SQL query references table '{sym.name}' "
                                f"linked to changed class '{cls}'",
                            ))
                            break

    return impacted
