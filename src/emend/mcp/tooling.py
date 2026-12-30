"""MCP tooling tools: facts_query, mappings, grammar_and_cookbook."""

from __future__ import annotations

import json
from typing import Annotated

from pydantic import Field

from emend.mcp.dispatch import mcp_app


@mcp_app.action(read_only=True, structured_output=True)
def facts_query(
    project: Annotated[str, Field(description="Project root directory.")] = ".",
    limit: Annotated[int, Field(ge=0, description="Maximum rows per result list.")] = 200,
    fact_type: Annotated[str | None, Field(description="Fact type (symbols, calls, references, trace_flows, types, imports).")] = None,
    name: Annotated[str | None, Field(description="Filter by name.")] = None,
    kind: Annotated[str | None, Field(description="Filter by kind.")] = None,
    file_path: Annotated[str | None, Field(description="Filter by file path.")] = None,
    symbol: Annotated[str | None, Field(description="Symbol qualified name.")] = None,
    label: Annotated[str | None, Field(description="Trace label filter.")] = None,
    transitive: Annotated[bool, Field(description="Compute transitive closure.")] = False,
    max_depth: Annotated[int, Field(ge=0, description="Max depth for transitive queries.")] = 10,
) -> str:
    """Query the project fact graph via structured parameters."""
    from emend.analysis_store import AnalysisStore
    import dataclasses

    _fact_type = fact_type or "symbols"
    graph = AnalysisStore.open(project).query_facts(
        include_types=_fact_type == "types"
    )

    if _fact_type == "symbols":
        results = graph.symbols(name=name, kind=kind, file_path=file_path)
        return json.dumps([dataclasses.asdict(f) for f in results[:limit]], indent=2)

    elif _fact_type == "calls":
        if not symbol:
            return json.dumps({"error": "Provide 'symbol' parameter for call queries."})
        if transitive:
            callers = graph.transitive_callers(symbol, max_depth=max_depth)
            return json.dumps({"symbol": symbol, "transitive_callers": sorted(callers)[:limit]}, indent=2)
        from_calls = graph.calls_from(symbol)
        to_calls = graph.calls_to(symbol)
        return json.dumps({
            "calls_from": [dataclasses.asdict(c) for c in from_calls[:limit]],
            "calls_to": [dataclasses.asdict(c) for c in to_calls[:limit]],
        }, indent=2)

    elif _fact_type == "references":
        if not symbol:
            return json.dumps({"error": "Provide 'symbol' parameter for reference queries."})
        refs = graph.references_to(symbol)
        return json.dumps([dataclasses.asdict(r) for r in refs[:limit]], indent=2)

    elif _fact_type == "trace_flows":
        flows = graph.trace_flows(label=label, file_path=file_path)
        return json.dumps([dataclasses.asdict(f) for f in flows[:limit]], indent=2)

    elif _fact_type == "types":
        if not symbol:
            return json.dumps({"error": "Provide 'symbol' parameter for type queries."})
        types = graph.types_for(symbol)
        return json.dumps([dataclasses.asdict(t) for t in types[:limit]], indent=2)

    elif _fact_type == "imports":
        if not file_path:
            return json.dumps({"error": "Provide 'file_path' parameter for import queries."})
        imports = graph.imports_in(file_path)
        return json.dumps([dataclasses.asdict(i) for i in imports[:limit]], indent=2)

    return json.dumps({"error": f"Unknown fact_type: {_fact_type}"})


def map_read(kind: str = "mapping", query: str = "", options: dict | None = None) -> str:
    """Read from the mapping store."""
    from emend.knowledge import MappingStore, mapping_to_dict, module_mapping_to_dict

    store = MappingStore(".")
    opts = dict(options or {})
    if kind == "mapping":
        limit = opts.pop("limit", 50)
        direction = opts.pop("direction", "both")
        project = opts.pop("project", None)
        if type(limit) is not int or limit < 0:
            return json.dumps({"error": "limit must be a nonnegative integer."})
        if direction not in ("source", "target", "both"):
            return json.dumps({"error": "direction must be source, target or both."})
        if project is not None and (not isinstance(project, str) or not project.strip()):
            return json.dumps({"error": "Provide a nonempty project name."})
        for key, value in opts.items():
            if key not in {"source_project", "target_project", "relationship"}:
                return json.dumps({"error": f"Unknown mapping filter {key!r}."})
            if not isinstance(value, str) or not value.strip():
                return json.dumps({"error": f"Provide a nonempty {key}."})

        exact_only = project is not None or direction != "both"
        if exact_only and not query:
            return json.dumps({"error": "project and direction require an identifier query."})
        matches = []
        if query:
            matches = [
                m for m in store.find_mappings_for(query, project=project, direction=direction)
                if all(getattr(m, key) == value for key, value in opts.items())
            ]
        if not matches and not exact_only:
            matches = store.search_mappings(query, limit=limit, **opts)
        return json.dumps([mapping_to_dict(m) for m in matches[:limit]], indent=2)

    if kind == "module":
        if opts:
            return json.dumps({"error": "Module lookups do not accept options."})
        if query:
            mm = store.resolve_module(query)
            if mm is not None:
                result = module_mapping_to_dict(mm)
                resolved = store.resolve_module_to_path(query, checkout=False)
                if resolved:
                    result["resolved_path"] = resolved
                return json.dumps(result, indent=2)
            return json.dumps({"error": f"No module mapping found for '{query}'."})
        results = store.list_module_mappings()
        return json.dumps([module_mapping_to_dict(m) for m in results], indent=2)

    return json.dumps({"error": f"Unknown kind '{kind}'. Use: mapping, module."})


def map_write(kind: str, op: str, entry: dict) -> str:
    """Write to the mapping store: add or delete entries."""
    from dataclasses import fields
    from emend.knowledge import (
        MappingStore, IdentifierMapping, ModuleMapping,
        mapping_to_dict, module_mapping_to_dict,
    )

    if kind not in ("mapping", "module") or op not in ("add", "delete"):
        return json.dumps({"error": "Use kind mapping or module and op add or delete."})
    identifier = kind == "mapping"
    key = "source_identifier" if identifier else "module_prefix"
    match_fields = {"source_project", "source_identifier", "target_project", "target_identifier"}
    if op == "delete":
        allowed = match_fields if identifier else {key}
    else:
        allowed = {f.name for f in fields(IdentifierMapping if identifier else ModuleMapping)}
    if extra := entry.keys() - allowed:
        return json.dumps({"error": f"Unsupported fields for {kind} {op}: {', '.join(sorted(extra))}"})

    if op == "add":
        # Use dataclass defaults for omitted optional fields, including empty
        # strings in a previous read result. Zero confidence is meaningful.
        entry = {k: v for k, v in entry.items() if v is not None and v != ""}
        entry.setdefault("provenance", "llm")
    # Never let a misspelled or blank filter broaden a deletion.
    for name, value in entry.items():
        if name == "confidence":
            if type(value) not in (int, float) or not 0 <= value <= 1:
                return json.dumps({"error": "confidence must be a number from 0 to 1."})
        elif name == "metadata":
            if not isinstance(value, dict):
                return json.dumps({"error": "metadata must be an object."})
        elif not isinstance(value, str) or not value.strip():
            return json.dumps({"error": f"Provide a nonempty {name}."})

    required = match_fields if identifier and op == "add" else {key}
    if missing := required - entry.keys():
        return json.dumps({"error": f"Missing required fields: {', '.join(sorted(missing))}"})
    store = MappingStore(".")
    if op == "delete":
        ok = (store.delete_mapping(**entry) if identifier
              else store.delete_module_mapping_by_prefix(entry[key]))
        return json.dumps({"deleted": ok, key: entry[key]})

    if identifier:
        mapping = IdentifierMapping(**entry)
        store.add_mapping(mapping)
        return json.dumps(mapping_to_dict(mapping), indent=2)
    if not entry.get("repo") and not entry.get("local_path"):
        return json.dumps({"error": "Either repo or local_path is required."})
    module = ModuleMapping(**entry)
    store.add_module_mapping(module)
    return json.dumps(module_mapping_to_dict(module), indent=2)


@mcp_app.action(structured_output=True)
def mappings(
    operation: Annotated[str, Field(description="Mappings operation: read or write.")],
    kind: Annotated[str, Field(description="Mapping kind: mapping or module.")] = "mapping",
    query: Annotated[str, Field(description="Read query string for read operation.")] = "",
    options: Annotated[dict | None, Field(description=(
        "Read filters: source_project, target_project, relationship, limit. "
        "For exact lookup: project, direction (source, target or both)."
    ))] = None,
    op: Annotated[str | None, Field(description="Write operation: add or delete (write operation only).")] = None,
    entry: Annotated[dict | None, Field(description=(
        "Mapping add requires source_project, source_identifier, target_project, target_identifier. "
        "Delete requires source_identifier and uses any of the other three to narrow the match. "
        "For modules use module_prefix and add repo or local_path when creating."
    ))] = None,
) -> str:
    """Read mappings without fetching repositories. Writes add or delete matching entries immediately."""
    normalized = (operation or "").lower()
    if normalized == "read":
        if op is not None or entry is not None:
            return json.dumps({"error": "op and entry are write fields."})
        return map_read(kind=kind, query=query, options=options)
    if normalized == "write":
        if query or options:
            return json.dumps({"error": "Put all write criteria in entry, without query or options."})
        if not op or entry is None:
            return json.dumps({"error": "write operation requires op and entry"})
        return map_write(kind=kind, op=op, entry=entry)
    return json.dumps({"error": f"Unknown operation {operation!r}. Use: read, write."})


def _parse_rst_sections(text: str) -> dict[str, str]:
    """Parse RST text into a dict mapping section keys to their content."""
    import re as _re

    key_map = {
        "selector_syntax": "selectors",
        "pattern_syntax": "patterns",
        "commands": "commands",
        "cookbook_recipes": "recipes",
        "fact_graph_(``facts_query``)": "facts",
    }

    lines = text.split("\n")
    section_starts: list[tuple[int, str]] = []
    for i, line in enumerate(lines):
        stripped = line.strip()
        if (
            i > 0
            and stripped
            and all(c == "-" for c in stripped)
            and len(stripped) >= 3
        ):
            heading = lines[i - 1].strip()
            if heading:
                section_starts.append((i - 1, heading))

    sections: dict[str, str] = {}
    for idx, (start, heading) in enumerate(section_starts):
        end = section_starts[idx + 1][0] if idx + 1 < len(section_starts) else len(lines)
        content = "\n".join(lines[start:end]).strip()
        raw_key = _re.sub(r"\s+", "_", heading.lower())
        key = key_map.get(raw_key, raw_key)
        sections[key] = content

    return sections


_SECTION_SUMMARIES: dict[str, str] = {
    "selectors": "addressing symbols, components, wildcards, file globs",
    "patterns": "metavariables, expressions, statements, replacements",
    "commands": "grep, replace, edit, add, rm, refs, rename, mv, cp, graph, deadcode, lint, batch",
    "recipes": "common refactoring patterns and examples",
    "facts": "FactGraph stored relations and example Datalog queries",
}


@mcp_app.action(read_only=True, structured_output=True)
def grammar_and_cookbook(
    section: Annotated[
        str | None,
        Field(
            description=(
                'Section to retrieve. Pass None (default) to get a table of contents. '
                'Pass "all" for the full document. '
                'Other values: selectors, patterns, commands, recipes, facts.'
            ),
            default=None,
        ),
    ] = None,
) -> str:
    """Return the emend grammar reference and cookbook, or a specific section of it.

    Call this tool when you need detailed syntax help for constructing
    selectors, patterns, or command invocations.  The response covers
    selector syntax, pattern metavariables, every command with examples,
    and common refactoring recipes.

    When called without arguments, returns a table of contents listing the
    available sections.  Pass ``section="<name>"`` to retrieve a specific
    section, or ``section="all"`` for the complete document.

    Available section names: selectors, patterns, commands, recipes, facts, all.
    """
    import importlib.resources
    import re as _re

    text = importlib.resources.read_text("emend", "grammar_and_cookbook.rst")

    _grammars = {
        "selector.lark": importlib.resources.read_text("emend.grammars", "selector.lark"),
        "pattern.lark": importlib.resources.read_text("emend.grammars", "pattern.lark"),
    }

    def _inline(m: "_re.Match[str]") -> str:
        path = m.group(1).strip()
        for name, content in _grammars.items():
            if name in path:
                indented = "\n".join("    " + line for line in content.splitlines())
                return f"::\n\n{indented}\n"
        return m.group(0)

    text = _re.sub(
        r"\.\. literalinclude:: ([^\n]+)\n(?:   :[^\n]+\n)*",
        _inline,
        text,
    )

    if section == "all":
        return text

    sections = _parse_rst_sections(text)

    if section is not None:
        if section in sections:
            return sections[section]
        available = ", ".join(sorted(sections.keys()))
        return f"Unknown section {section!r}. Available sections: {available}, all"

    toc_lines = [
        'Available sections (pass section="<name>" to retrieve):\n',
    ]
    ordered_keys = ["selectors", "patterns", "commands", "recipes", "facts"]
    seen: set[str] = set()
    for key in ordered_keys:
        if key in sections:
            summary = _SECTION_SUMMARIES.get(key, "")
            heading_line = sections[key].split("\n")[0]
            entry = f"- {key}: {heading_line} — {summary}" if summary else f"- {key}: {heading_line}"
            toc_lines.append(entry)
            seen.add(key)
    for key, content in sections.items():
        if key not in seen:
            heading_line = content.split("\n")[0]
            summary = _SECTION_SUMMARIES.get(key, "")
            entry = f"- {key}: {heading_line} — {summary}" if summary else f"- {key}: {heading_line}"
            toc_lines.append(entry)
    toc_lines.append("- all: Return the complete reference document")
    return "\n".join(toc_lines)
