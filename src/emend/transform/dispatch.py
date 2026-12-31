"""Unified command dispatch: lookup, edit, add."""
from __future__ import annotations
from collections.abc import Callable, Iterator
from dataclasses import replace
from functools import cache
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING
import json

from ..component_selector import ExtendedSelector, SymbolNotFoundError, parse_extended_selector
from ..edit_session import current_edit_session, read_pattern_sources, read_source
from ..query import QueryFilter, format_query_results, query_symbols
from .patterns import _body_filter

if TYPE_CHECKING:
    from typing import IO

    from ..type_oracle import TypeOracle


def _lookup_sources(
    paths: list[str], target: ExtendedSelector | None, matching: str | None,
    filters: QueryFilter | None = None,
) -> Iterator[tuple[str, str]]:
    """Read each candidate once for both the filter and the selected output."""
    # A selector can span separate namespaces. Every literal fragment must
    # occur somewhere in the file, but the dots need not occur at all.
    hints = []
    if target:
        for segment in target.symbol_path:
            if "[" not in segment and not segment.startswith("«"):
                hints.extend(part for part in segment.split("*") if part.isidentifier())
    # Multiple --name filters are alternatives. A single filter supports
    # both * and ? globs as well as slash-delimited regular expressions.
    if filters and len(filters.names) == 1 and not (filters.case_insensitive or filters.smart_case):
        pattern = filters.names[0]
        if "/" not in pattern:
            hints.extend(part for part in pattern.replace("?", "*").split("*") if part)
    if hints and len(paths) > 1 and not matching and current_edit_session() is None:
        yield from read_pattern_sources(paths, list(dict.fromkeys(hints)), strict=True)
    else:
        for path in paths:
            yield path, read_source(path)


def _cmd_lookup_single_selector(  # noqa: C901
    selector: ExtendedSelector,
    source: str,
    json_output: bool = False,
    metadata: bool = False,
    dedent: bool = False,
    matching: str | None = None,
) -> str:
    """Lookup logic for a single (non-glob) selector."""
    from emend.ast_utils import expand_wildcard_path, find_nested_definitions, find_symbol_by_line
    from .components import get_component
    from .patterns import _named_symbol, _symbol_source, find_pattern, get_symbol_source

    if metadata:
        if selector.line_start is None:
            symbol = _named_symbol(source, selector)
        else:
            symbols = find_nested_definitions(selector.file_path, ext=selector.extension, source_override=source)
            symbol = find_symbol_by_line(symbols, selector.line_start, selector.line_end)
            if symbol is None:
                raise ValueError(f"No symbol found at line {selector.line_start}")

        span = symbol.byte_range(selector.file_path)
        if matching:
            contains = _body_filter(matching, selector.file_path, source, selector.language)
            if not contains(span):
                return ""
        selector_path = f"{selector.file_path}::{'.'.join(symbol.path)}"
        total_lines = symbol.line_end - symbol.line_start + 1
        lines = StringIO(source).readlines()
        offset_start = sum(map(len, lines[:symbol.line_start - 1]))
        offset_end = offset_start + sum(map(len, lines[symbol.line_start - 1:symbol.line_end]))

        output = [
            selector_path,
            "-" * 50,
            f"  Lines: {symbol.line_start}-{symbol.line_end} ({total_lines} lines)",
            f"  Offset: {offset_start}-{offset_end}",
        ]

        if symbol.decorators:
            decs_with_prefix = [f"@{d}" if not d.startswith('@') else d for d in symbol.decorators]
            dec_str = ", ".join(decs_with_prefix)
            output.append(f"  Decorators: {dec_str}")

        if symbol.parameters:
            param_names = ", ".join(symbol.parameters)
            output.append(f"  Parameters: {len(symbol.parameters)} ({param_names})")

        output.append(f"  Kind: {symbol.kind}")

        return "\n".join(output) + "\n"

    if not selector.has_wildcards():
        if matching and selector.component and selector.symbol_path:
            symbol = _named_symbol(source, selector)
            contains = _body_filter(matching, selector.file_path, source, selector.language)
            if not contains(symbol.byte_range(selector.file_path)):
                return ""
            return get_component(selector, source=source)
        value = (get_component(selector, source=source) if selector.component
                 else get_symbol_source(selector, dedent=dedent, source=source))
        if matching and not find_pattern(matching, selector.file_path, source_override=value, language=selector.language):
            return ""
        return value

    symbols = find_nested_definitions(selector.file_path, ext=selector.extension, source_override=source)
    matches = expand_wildcard_path(symbols, selector.symbol_path)
    if not matches:
        raise SymbolNotFoundError(f"No symbols match pattern {'.'.join(selector.symbol_path)}")
    if selector.component:
        # A component lookup by path always resolves the first definition.
        # Filter that definition, even when another overload also matches.
        first = {}
        for sym in matches:
            first.setdefault(tuple(sym.path), sym)
        matches = list(first.values())
    if matching:
        contains = _body_filter(matching, selector.file_path, source, selector.language)
        matches = [sym for sym in matches if contains(sym.byte_range(selector.file_path))]
    if not selector.component:
        data = source.encode()
        return '\n'.join(_symbol_source(data, sym, selector) for sym in matches)

    results = []
    for sym in matches:
        try:
            value = get_component(replace(selector, symbol_path=sym.path), source=source)
        except ValueError:
            continue  # A wildcard can select symbols without this component.
        results.append({"symbol": '.'.join(sym.path), "value": value} if json_output else value)
    return json.dumps(results, indent=2, ensure_ascii=False) if json_output else '\n'.join(results)


def cmd_lookup(
    file_or_pattern: str,
    selector_str: str | None = None,
    kind: list[str] | None = None,
    name: list[str] | None = None,
    has_decorator: list[str] | None = None,
    returns: list[str] | None = None,
    in_class: list[str] | None = None,
    depth: list[str] | None = None,
    has_param: list[str] | None = None,
    case_insensitive: bool = False,
    smart_case: bool = False,
    json_output: bool = False,
    metadata: bool = False,
    paths_only: bool = False,
    count: bool = False,
    dedent: bool = False,
    matching: str | None = None,
    type_oracle: TypeOracle | None = None,
    out: "IO[str] | None" = None,
    language: str | None = None,
) -> str:
    """Unified lookup command combining get, query, and show.

    If selector_str contains component (e.g., [params], [returns]), acts like get.
    If filter flags provided, acts like query.
    Otherwise acts like show (display source code).
    """
    from emend.language_registry import detect_language, load_config
    from emend.ast_utils import matches_symbol_path

    # Namespace commands have no symbol of their own. Query the declarations
    # directly, retaining the full path for both exact and wildcard selectors.
    namespaced = load_config(language or detect_language(file_or_pattern) or "python").get(
        "symbols", {}
    ).get("namespaces")
    target = parse_extended_selector(selector_str).with_language(language) if selector_str else None
    has_filters = any([kind, name, has_decorator, returns, in_class, depth, has_param])
    declaration_component = bool(namespaced and target and target.component)
    structured = (json_output or count or paths_only) and not (target and target.component)
    query_declarations = declaration_component or (structured and (
        namespaced or matching or (target and target.has_wildcards())
    ))
    if metadata or (target and target.line_start is not None):
        query_declarations = False
    if query_declarations or has_filters or (matching and target is None):
        from emend.analysis_store import AnalysisStore
        from emend.project_config import find_project_root, project_workspace

        workspace = None
        if Path(file_or_pattern).is_dir():
            from emend.file_collection import collect_all_source_files
            root = Path(file_or_pattern).resolve()
            workspace = find_project_root(root)
            files_to_query = sorted(collect_all_source_files(str(root), [language] if language else None))
        elif '*' in file_or_pattern or '?' in file_or_pattern:
            files_to_query = ExtendedSelector(file_or_pattern, []).expand_file_glob(language)
        else:
            files_to_query = [file_or_pattern]

        filters = QueryFilter(
            kinds=kind or [], names=name or [], decorators=has_decorator or [],
            returns_patterns=returns or [], in_classes=in_class or [],
            depths=depth or [], params=has_param or [],
            case_insensitive=case_insensitive, smart_case=smart_case,
        )

        @cache
        def store_for(parent: Path) -> AnalysisStore | None:
            # Without a project marker a mounted source tree would otherwise
            # get one SQLite writer per subdirectory. Keep nested projects separate.
            if workspace is None:
                return None
            with project_workspace(workspace):
                return AnalysisStore.open(parent)

        def symbols_in(file, source):
            path = Path(file)
            return query_symbols(path, filters, type_oracle, source=source, language=language,
                                 store=store_for(path.parent))

        sources = _lookup_sources(files_to_query, target, matching, filters)
        if declaration_component and target:
            from .components import declaration_components

            include_file = paths_only or target.has_file_glob() or Path(file_or_pattern).is_dir()
            rows = []
            for file, source in sources:
                allowed = None
                if has_filters:
                    symbols = symbols_in(file, source)
                    allowed = {s.path_parts for s in symbols}
                for symbol, value in declaration_components(target.with_file_path(file), source, allowed, matching):
                    row = {"symbol": symbol, "value": value}
                    if include_file:
                        row["file"] = file
                    rows.append(row)
            if not rows and not (has_filters or matching or target.has_wildcards()):
                raise ValueError(f"No matching component for {selector_str}")
            if count:
                return f"{len(rows)}\n"
            if paths_only:
                return "".join(f"{r['file']}::{r['symbol']}[{target.component}]\n" for r in rows)
            if json_output:
                return json.dumps(rows, indent=2, ensure_ascii=False)
            return "\n".join(row["value"] for row in rows)

        all_output = []
        combined_symbols = []
        total_count = 0
        for fpath, source in sources:
            symbols = symbols_in(fpath, source)
            # A bare "file::*" query lists nested symbols too.
            if target and target.symbol_path and (
                    namespaced or matching or target.symbol_path != ["*"]):
                symbols = [s for s in symbols if matches_symbol_path(s.path_parts, target.symbol_path, depth=s.depth)]
            if matching:
                contains = _body_filter(matching, fpath, source, language)
                symbols = [s for s in symbols if contains(s.span)]
            if json_output:
                combined_symbols.extend(symbols)
                continue
            if count:
                total_count += len(symbols)
                continue
            result = format_query_results(symbols, paths_only=paths_only)
            if out is not None:
                out.write(result)
                out.flush()
            else:
                all_output.append(result)

        if json_output:
            return format_query_results(combined_symbols, output_json=True)
        return f"{total_count}\n" if count else "".join(all_output)

    if target is None:
        raise ValueError("No selector provided")
    multiple = target.has_file_glob()
    if multiple and target.line_start is not None:
        raise ValueError("Line selectors cannot be combined with file globs")

    files = target.expand_file_glob(language) if multiple else [target.file_path]
    results = []
    found = False
    for file, source in _lookup_sources(files, target, matching):
        try:
            result = _cmd_lookup_single_selector(
                target.with_file_path(file), source,
                json_output=json_output, metadata=metadata, dedent=dedent, matching=matching,
            )
        except ValueError as exc:
            # The native component reader signals absent fields with ValueError.
            # Whole-symbol lookups must distinguish absence from unsafe ranges.
            if not multiple or (not target.component and not isinstance(exc, SymbolNotFoundError)):
                raise
            continue
        if not result:
            continue
        found = True
        if multiple and out is not None:
            out.write(result if result.endswith('\n') else result + '\n')
            out.flush()
        else:
            results.append(result)
    if multiple and not found and not matching:
        raise ValueError(f"No symbols found matching {selector_str}")
    return '\n'.join(results)


def _merge_type_filter(
    selector: ExtendedSelector,
    returns_filter: list[str] | None,
) -> list[str] | None:
    """Merge a selector's :returns[X] type_filter into the returns_filter list.

    If the selector has a ``type_filter`` like ``returns[str]``, the type
    string is appended to (or creates) the returns_filter list so the
    existing returns-based filtering logic handles it.
    """
    if selector.type_filter is None:
        return returns_filter
    # Parse "returns[str]" or "type[Connection]"
    tf = selector.type_filter
    bracket = tf.index("[")
    kind = tf[:bracket]
    type_string = tf[bracket + 1:-1]
    if kind == "returns":
        merged = list(returns_filter) if returns_filter else []
        merged.append(type_string)
        return merged
    # For :type[X], pass through as-is (future: filter by inferred type)
    return returns_filter


def _edit_targets(
    selector: ExtendedSelector,
    returns_filter: list[str] | None,
    type_oracle: TypeOracle | None,
) -> Iterator[list[ExtendedSelector]]:
    """Resolve a file glob or return-type filter one source file at a time."""
    from emend.ast_utils import matches_symbol_path
    from emend.query import _collect_symbols, _filter_by_returns_with_oracle

    if returns_filter and not selector.symbol_path:
        raise ValueError("--returns requires a symbol selector")

    files = (selector.expand_file_glob(selector.language_override)
             if selector.has_file_glob() else [selector.file_path])
    for file in files:
        concrete = selector.with_file_path(file)
        if not concrete.symbol_path:
            yield [concrete]
            continue
        path = Path(file)
        symbols = _collect_symbols(path, read_source(path), language=concrete.language_override)
        if not returns_filter:
            if any(s.path_parts == tuple(selector.symbol_path) for s in symbols):
                yield [concrete]
            continue
        file_types = type_oracle.infer_file(path) if type_oracle is not None else None
        # Overloads and property accessors repeat a path, and a selector always
        # resolves to the first of them. Edit that definition once.
        targets = []
        seen = set()
        for symbol in symbols:
            parts = symbol.path_parts
            if parts in seen or not matches_symbol_path(parts, selector.symbol_path, depth=symbol.depth):
                continue
            seen.add(parts)
            if _filter_by_returns_with_oracle(
                symbol, returns_filter, case_insensitive=False, file_types=file_types,
            ):
                targets.append(replace(concrete, symbol_path=list(parts)))
        if targets:
            yield targets


def _dispatch_with_returns_filter(
    selector_str: str,
    selector: ExtendedSelector,
    returns_filter: list[str] | None,
    type_oracle: TypeOracle | None,
    single_fn: Callable[[list[ExtendedSelector], bool], str],
    apply: bool,
) -> str:
    """Plan all matching changes in one snapshot before publishing the diff."""
    from emend.edit_session import EditSession

    if not returns_filter and not selector.has_file_glob():
        return single_fn([selector], apply)

    def plan(stage: bool) -> list[str]:
        diffs = [single_fn(group, stage) for group in _edit_targets(selector, returns_filter, type_oracle)]
        if not diffs:
            suffix = f" with --returns {returns_filter}" if returns_filter else ""
            raise ValueError(f"No symbols found matching {selector_str}{suffix}")
        return diffs

    if current_edit_session() is not None:
        return "\n".join(plan(apply))
    with EditSession() as session:
        plan(True)
        return session.publish(apply)


def cmd_edit(
    selector_str: str,
    value: str | None = None,
    rm: bool = False,
    apply: bool = False,
    returns_filter: list[str] | None = None,
    type_oracle: TypeOracle | None = None,
    language: str | None = None,
) -> str:
    """Edit or replace existing symbol components.

    - If rm=True or value="", remove the component or symbol
    - If accessor present + value, modify specific item (e.g., [params][x])
    - If no accessor + value, replace entire component (e.g., [returns])
    - If returns_filter or selector :returns[X] specified, only edit symbols
      whose return type matches (annotation first, then inferred via oracle)
    """
    selector = parse_extended_selector(selector_str).with_language(language)

    returns_filter = _merge_type_filter(selector, returns_filter)

    def edit_file(targets: list[ExtendedSelector], stage: bool) -> str:
        from .components import remove_component, set_components

        if rm or value == "":
            return "\n".join(remove_component(s, apply=stage) for s in targets)
        if selector.pseudo_class is not None:
            raise ValueError(
                f"Cannot use pseudo-class '{selector.pseudo_class}' with 'edit' command. "
                "Use 'add' command to insert new items."
            )
        if value is None:
            raise ValueError("No operation specified (provide value or --rm)")
        return set_components(targets, value, stage)

    return _dispatch_with_returns_filter(
        selector_str, selector, returns_filter, type_oracle, edit_file, apply
    )


def cmd_add(
    selector_str: str,
    value: str,
    before: str | None = None,
    after: str | None = None,
    at: int | None = None,
    apply: bool = False,
    returns_filter: list[str] | None = None,
    type_oracle: TypeOracle | None = None,
    language: str | None = None,
) -> str:
    """Add new items to symbol components.

    - Position can be specified with --at, --before, or --after
    - Default is to append to end
    - Pseudo-class (e.g., :KEYWORD_ONLY) specifies parameter kind
    - If returns_filter or selector :returns[X] specified, only add to symbols
      whose return type matches (annotation first, then inferred via oracle)
    """
    selector = parse_extended_selector(selector_str).with_language(language)

    returns_filter = _merge_type_filter(selector, returns_filter)

    def add_file(targets: list[ExtendedSelector], stage: bool) -> str:
        from .components import add_to_component

        return "\n".join(
            add_to_component(s, value, position=at if at is not None else -1, before=before,
                             after=after, apply=stage, kind=s.pseudo_class)
            for s in targets
        )

    return _dispatch_with_returns_filter(
        selector_str, selector, returns_filter, type_oracle, add_file, apply
    )
