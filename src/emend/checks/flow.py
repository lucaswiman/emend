"""The single occurrence-based evaluator for compiled flow rules.

All public flow surfaces end here. Value propagation uses exact events and
edges emitted by ``emend_core.build_flow_facts``. Sanitizer coverage follows
control paths together with the value generations surviving on those paths.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Collection, Iterable, Mapping

from emend.checks.rule_model import CompiledEndpoint, CompiledFlowRule

if TYPE_CHECKING:
    from emend.fact_graph import FactGraph
    from emend.checks.pattern_rules import LintRule
    from emend.policy import FlowCheck

_VALUE_STATE_LIMIT = 10_000


@dataclass(frozen=True)
class FlowSource:
    pattern: str
    label: str
    type_constraint: str = ""
    rule_id: str = ""


@dataclass(frozen=True)
class FlowSink:
    pattern: str
    label: str
    message: str
    effect: str = ""
    type_constraint: str = ""
    rule_id: str = ""
    rule_name: str = ""
    severity: str = "warning"
    files: list[str] | tuple[str, ...] | None = None
    languages: list[str] | tuple[str, ...] | None = None
    audiences: list[str] | tuple[str, ...] = field(default_factory=lambda: ["trace"])


@dataclass(frozen=True)
class FlowSanitizer:
    pattern: str
    label: str
    quantifier: str = "all_paths"
    type_constraint: str = ""
    rule_id: str = ""
    effect: str = ""


@dataclass(frozen=True)
class FlowScopeSanitizer:
    pattern: str
    label: str
    rule_id: str = ""


@dataclass
class CompiledFlowConfig:
    """Legacy collection shape, retained as a construction adapter only."""

    labels: list[str] = field(default_factory=list)
    sources: list[FlowSource] = field(default_factory=list)
    sinks: list[FlowSink] = field(default_factory=list)
    sanitizers: list[FlowSanitizer] = field(default_factory=list)
    scope_sanitizers: list[FlowScopeSanitizer] = field(default_factory=list)
    exclude_paths: list[str] = field(default_factory=list)
    flow_rules: tuple[CompiledFlowRule, ...] = ()

    def select(
        self, *, audience: str | None = None, rule_name: str | None = None,
    ) -> "CompiledFlowConfig":
        sinks = [
            sink for sink in self.sinks
            if (audience is None or audience in sink.audiences)
            and (rule_name is None or sink.rule_name == rule_name)
        ]
        ids = {sink.rule_id for sink in sinks if sink.rule_id}
        labels = {sink.label for sink in sinks}

        def related(endpoint: Any) -> bool:
            return endpoint.rule_id in ids if endpoint.rule_id else endpoint.label in labels

        rules = tuple(
            rule for rule in self.flow_rules
            if (rule_name is None or rule.name == rule_name)
            and (
                audience is None
                or audience in tuple(rule.options.get("audiences", ()))
                or not rule.options.get("audiences")
            )
        )
        return CompiledFlowConfig(
            labels=[label for label in self.labels if label in labels],
            sources=[endpoint for endpoint in self.sources if related(endpoint)],
            sinks=sinks,
            sanitizers=[endpoint for endpoint in self.sanitizers if related(endpoint)],
            scope_sanitizers=[endpoint for endpoint in self.scope_sanitizers if related(endpoint)],
            exclude_paths=list(self.exclude_paths),
            flow_rules=rules,
        )

    def compiled_rules(self) -> tuple[CompiledFlowRule, ...]:
        if self.flow_rules:
            return self.flow_rules
        rules: list[CompiledFlowRule] = []
        for index, sink in enumerate(self.sinks):
            sources = [s for s in self.sources if sink.rule_id and s.rule_id == sink.rule_id]
            if not sources:
                sources = [s for s in self.sources if s.label == sink.label]
            if not sources:
                continue
            sanitizers = [
                s for s in self.sanitizers if sink.rule_id and s.rule_id == sink.rule_id
            ] or [s for s in self.sanitizers if s.label == sink.label and not s.rule_id]
            scope_sanitizers = [
                s for s in self.scope_sanitizers if sink.rule_id and s.rule_id == sink.rule_id
            ] or [s for s in self.scope_sanitizers if s.label == sink.label and not s.rule_id]
            rules.append(CompiledFlowRule(
                rule_id=sink.rule_id or f"compat:{sink.rule_name or sink.label}:{index}",
                name=sink.rule_name or sink.label,
                label=sink.label,
                message=sink.message,
                sources=tuple(CompiledEndpoint(s.pattern, type_constraint=s.type_constraint)
                              for s in sources),
                sinks=(CompiledEndpoint(
                    sink.pattern, effect=sink.effect,
                    type_constraint=sink.type_constraint,
                ),),
                sanitizers=tuple(CompiledEndpoint(
                    s.pattern, effect=s.effect, type_constraint=s.type_constraint,
                ) for s in sanitizers),
                scope_sanitizers=tuple(CompiledEndpoint(s.pattern)
                                       for s in scope_sanitizers),
                quantifier=sanitizers[0].quantifier if sanitizers else "all_paths",
                severity=sink.severity,
                languages=tuple(sink.languages or ()),
                files=tuple(sink.files or ()),
                exclude_paths=tuple(self.exclude_paths),
            ))
        return tuple(rules)


@dataclass(frozen=True)
class FlowSpec:
    name: str
    message: str
    sources: str
    sinks: str
    sanitizers: list[str] | str | None = None
    through: str | None = None
    severity: str = "warning"
    label: str = ""


@dataclass(frozen=True)
class WitnessStep:
    file_path: str
    func_qn: str
    block_id: int
    line: int
    col: int = 0
    var_name: str = ""
    kind: str = ""


@dataclass
class FlowViolation:
    spec_name: str
    message: str
    severity: str
    file_path: str
    line: int
    col: int = 0
    source_line: int = 0
    source_text: str = ""
    sink_text: str = ""
    witness: list[WitnessStep] = field(default_factory=list)


@dataclass
class EvaluatedFlow:
    """Canonical evaluator result; trace/lint/policy only reformat it."""

    file_path: str
    line: int
    col: int
    label: str
    sink_pattern: str
    message: str
    trace: list[Any] = field(default_factory=list)
    engine: str = "occurrence"
    rule_id: str = ""
    rule_name: str = ""
    severity: str = "warning"

    def to_dict(self, *, show_trace: bool = False) -> dict[str, Any]:
        row: dict[str, Any] = {
            "file": self.file_path, "line": self.line, "col": self.col,
            "label": self.label, "sink_pattern": self.sink_pattern,
            "message": self.message,
        }
        if self.engine:
            row["engine"] = self.engine
        if show_trace:
            row["trace"] = [
                {"file": step.file_path, "line": step.line, "col": step.col,
                 "description": step.description, "variable": step.variable}
                for step in self.trace
            ]
        return row


def from_lint_rule(rule: "LintRule") -> FlowSpec:
    return FlowSpec(
        rule.name, rule.message, rule.flows_from or "", rule.flows_to or "",
        rule.not_through, severity=rule.severity, label=rule.name,
    )


def from_flow_check(
    check: "FlowCheck", policy_name: str, policy_desc: str,
    severity: str = "warning",
) -> FlowSpec:
    return FlowSpec(
        policy_name, policy_desc, check.flows_from, check.flows_to,
        check.not_through, severity=severity, label=check.label or policy_name,
    )


def format_witness(steps: list[WitnessStep]) -> list[str]:
    return [f"{s.kind or 'step'} L{s.line}" + (f": {s.var_name}" if s.var_name else "")
            for s in steps]


@dataclass(frozen=True)
class _PatternSpan:
    file_path: str
    start_byte: int
    end_byte: int
    start_line: int
    start_col: int
    end_line: int
    end_col: int
    text: str
    captures: tuple[tuple[str, int, int, int, int, int, int, str], ...] = ()


@dataclass(frozen=True)
class _EndpointMatch:
    node: tuple[str, int]
    span: _PatternSpan
    variable: str
    completion: tuple[str, int] | None = None

    @property
    def control_node(self) -> tuple[str, int]:
        return self.completion or self.node


def _pattern_spans(
    pattern: str,
    file_pairs: list[tuple[str, str]],
    language: str | None = None,
) -> list[_PatternSpan]:
    """Match a single pattern against each file, delegating to `_multi_pattern_spans`."""
    return _multi_pattern_spans([pattern], file_pairs, language=language).get(pattern, [])


def _multi_pattern_spans(
    patterns: list[str],
    file_pairs: list[tuple[str, str]],
    language: str | None,
    pattern_files: Mapping[str, Collection[str]] | None = None,
) -> dict[str, list[_PatternSpan]]:
    """Match all patterns against each file in a single tree-sitter parse.

    ``pattern_files`` names, for each pattern, the files it is looked for in
    (every file when omitted).  A pattern is compiled only for the languages
    of its own files: a rule scoped to one language is written in that
    language's syntax and need not be valid in another.  A pattern that does
    not compile for a language it *is* looked for in is an error.
    """
    from emend import emend_core
    from emend.language_registry import detect_language, get_extensions
    from emend.pattern import compile_pattern_to_rust_ir

    unique_patterns = list(dict.fromkeys(p for p in patterns if p))
    result: dict[str, list[_PatternSpan]] = {p: [] for p in unique_patterns}
    if not unique_patterns or not file_pairs:
        return result

    groups: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
    for path, source in file_pairs:
        lang = language or detect_language(path) or "python"
        suffix = Path(path).suffix.lstrip(".")
        extensions = get_extensions(lang) or [suffix]
        extension = suffix if suffix in extensions else extensions[0]
        groups[(lang, extension)].append((path, source))

    for (lang, extension), pairs in groups.items():
        wanted = unique_patterns if pattern_files is None else [
            pattern for pattern in unique_patterns
            if any(path in pattern_files.get(pattern, ()) for path, _source in pairs)
        ]
        if not wanted:
            continue
        irs = []
        for pattern in wanted:
            ir = compile_pattern_to_rust_ir(pattern, language=lang, extension=extension)
            if ir is None:
                raise ValueError(
                    f"Pattern {pattern!r} could not be compiled for {lang} (.{extension})"
                )
            irs.append(ir)
        grouped_rows = emend_core.find_multi_pattern_spans_in_files(
            pairs, irs, extension=extension,
        )
        for pattern, rows in zip(wanted, grouped_rows):
            bucket = result[pattern]
            files = None if pattern_files is None else pattern_files.get(pattern, ())
            for row in rows:
                if files is not None and row["file"] not in files:
                    continue
                captures = tuple(
                    (
                        str(name), int(position["start_byte"]), int(position["end_byte"]),
                        int(position["start_line"]) - 1, int(position["start_column"]),
                        int(position["end_line"]) - 1, int(position["end_column"]),
                        str(value.get("text", "")),
                    )
                    for name, value in row.get("captures", {}).items()
                    for position in value.get("ranges", ())
                )
                bucket.append(_PatternSpan(
                    str(row["file"]), int(row["start_byte"]), int(row["end_byte"]),
                    int(row["line"]) - 1, int(row["column"]), int(row["end_line"]) - 1,
                    int(row["end_column"]), str(row.get("matched_text", "")), captures,
                ))
    return result


def _rule_applies(rule: CompiledFlowRule, path: str, language: str, root: str) -> bool:
    from emend.checks.rules_config import path_matches_glob
    return (
        rule.enabled
        and (not rule.languages or language in rule.languages)
        and (not rule.files or any(
            path_matches_glob(path, pattern, project_root=root) for pattern in rule.files
        ))
        and not any(path_matches_glob(path, pattern, project_root=root)
                    for pattern in rule.exclude_paths)
    )


def _type_filter(
    matches: list[_EndpointMatch],
    endpoint: CompiledEndpoint,
    graph: "FactGraph",
) -> list[_EndpointMatch]:
    from emend.pattern import is_oracle_type_constraint, parse_oracle_type_constraint, parse_pattern
    from emend.trace import evaluate_type_constraint

    constraints: list[tuple[str | None, str]] = []
    if endpoint.type_constraint:
        constraints.append((None, endpoint.type_constraint))
    try:
        constraints.extend(
            (metavar.name, metavar.type_constraint)
            for metavar in parse_pattern(endpoint.pattern).metavars
            if metavar.type_constraint and is_oracle_type_constraint(metavar.type_constraint)
        )
    except Exception:
        pass
    if not constraints:
        return matches

    kept: list[_EndpointMatch] = []
    for match in matches:
        accepted = True
        captures = {name: (text, line) for name, _sb, _eb, line, _sc, _el, _ec, text
                    in match.span.captures}
        for capture_name, raw_constraint in constraints:
            value, line = (match.variable, match.span.start_line) if capture_name is None \
                else captures.get(capture_name, ("", match.span.start_line))
            variable = value.split(".", 1)[0].split("[", 1)[0].strip()
            if not variable:
                continue
            facts = graph.types_for(variable)
            stored_path = graph.stored_path(match.span.file_path)
            eligible = [fact for fact in facts
                        if fact.file_path == stored_path and fact.line <= line + 1]
            if not eligible:
                continue  # Missing type information is conservative.
            binding = max(eligible, key=lambda fact: fact.line)
            kind, constraint = (
                parse_oracle_type_constraint(raw_constraint)
                if is_oracle_type_constraint(raw_constraint)
                else ("type", raw_constraint)
            )
            type_name = binding.type_str
            if kind == "returns":
                from emend.type_oracle import parse_type_string
                descriptor = parse_type_string(type_name)
                if descriptor.kind == "callable" and descriptor.return_type is not None:
                    type_name = descriptor.return_type.display()
                elif binding.binding_kind not in {"return", "returns"}:
                    continue  # The stored binding does not expose a return type.
            if not evaluate_type_constraint(constraint, type_name):
                accepted = False
                break
        if accepted:
            kept.append(match)
    return kept


def _build_rust_flow_engine(
    graph: "FactGraph",
    interprocedural: bool,
    language: str | None,
    allowed_stored_paths: set[str] | None = None,
) -> Any:
    """Build a native Rust PyFlowEngine directly from the SQLite FactDb."""
    from emend.language_registry import (
        get_all_languages,
        get_extensions,
        load_config,
    )

    ext_to_lang: dict[str, str] = {}
    constructors: dict[str, list[str]] = {}
    parent_receivers: dict[str, str] = {}
    container_mutations: dict[str, list[str]] = {}
    langs_needed = set(get_all_languages())
    if language:
        langs_needed.add(language)
    for lang in langs_needed:
        for ext in get_extensions(lang):
            ext_to_lang[ext] = lang
        try:
            cfg = load_config(lang)
        except Exception:
            continue
        ctors = cfg.get("trace", {}).get("constructor_methods", ())
        if ctors:
            constructors[lang] = list(ctors)
        pr = cfg.get("cfg", {}).get("parent_receiver", "")
        if pr:
            parent_receivers[lang] = str(pr)
        cm = cfg.get("trace", {}).get("container_mutations", {}).get("methods", ())
        if cm:
            container_mutations[lang] = list(cm)

    return graph._client.build_flow_engine(
        ext_to_lang,
        constructors,
        parent_receivers,
        container_mutations,
        interprocedural,
        forced_language=language,
        allowed_stored_paths=sorted(allowed_stored_paths) if allowed_stored_paths is not None else None,
    )


def evaluate_compiled_flow(
    rules: Iterable[CompiledFlowRule],
    paths: list[str],
    *,
    interprocedural: bool,
    label_filter: str | None = None,
    language: str | None = None,
    project_path: str | None = None,
    graph: "FactGraph | None" = None,
    source_overrides: dict[str, str] | None = None,
    max_call_depth: int | None = None,
) -> list[EvaluatedFlow]:
    """Evaluate compiled rules over exact occurrence and control facts."""
    from emend.language_registry import detect_language
    from emend.trace import TraceStep

    all_rules = tuple(rules)
    for rule in all_rules:
        for endpoint in rule.sanitizers:
            if endpoint.effect not in {"", "returns"}:
                raise ValueError(f"Unknown sanitizer effect {endpoint.effect!r}; expected 'returns' or no effect")
    if not paths or not all_rules:
        return []
    overrides = {str(Path(path).resolve()): text
                 for path, text in (source_overrides or {}).items()}
    actual_paths = [str(Path(path).resolve()) for path in paths]
    inferred_root = os.path.commonpath(actual_paths)
    if len(actual_paths) == 1 or Path(inferred_root).is_file():
        inferred_root = str(Path(actual_paths[0]).parent)
    root_path = Path(project_path or inferred_root).resolve()
    if root_path.is_file():
        root_path = root_path.parent
    project_root = str(root_path)
    if graph is None:
        from emend.analysis_store import AnalysisStore
        needs_types = any(
            endpoint.type_constraint or ":type[" in endpoint.pattern
            or ":returns[" in endpoint.pattern
            for rule in all_rules
            for endpoint in (*rule.sources, *rule.sinks, *rule.sanitizers)
        )
        store = (AnalysisStore.existing_for_path(actual_paths[0])
                 if project_path is None else None)
        if store is None:
            if not Path(project_root).is_dir():
                return []
            store = AnalysisStore.open(project_root)
        project_root = str(store.project_root)
        graph = store.query_facts(include_types=needs_types)
        snapshot_paths = {revision.file_path for revision in graph.snapshot.files}
        actual_paths = [path for path in actual_paths
                        if path in snapshot_paths or path in overrides]
        if not actual_paths:
            return []

    actual_to_stored = {path: graph.stored_path(path) for path in actual_paths}
    stored_to_actual = {stored: actual for actual, stored in actual_to_stored.items()}
    contents = {path: overrides[path] if path in overrides else graph.source_text(path)
                for path in actual_paths}
    file_pairs = list(contents.items())
    file_languages = {path: language or detect_language(path) or "python" for path in actual_paths}

    # Filter rules first so we know which rules and files are active.
    active_rules: list[tuple[CompiledFlowRule, list[tuple[str, str]]]] = []
    # The files each pattern is matched in: those of the rules that use it.
    pattern_files: dict[str, set[str]] = {}
    for rule in all_rules:
        if label_filter and label_filter not in {rule.label, rule.rule_id}:
            continue
        rule_pairs = [pair for pair in file_pairs
                      if _rule_applies(rule, pair[0], file_languages[pair[0]], project_root)]
        if not rule_pairs:
            continue
        active_rules.append((rule, rule_pairs))
        for endpoint in (*rule.sources, *rule.sinks, *rule.sanitizers, *rule.scope_sanitizers):
            if endpoint.pattern:
                pattern_files.setdefault(endpoint.pattern, set()).update(
                    path for path, _source in rule_pairs)
    if not active_rules:
        return []

    # Build native Rust flow engine directly from compressed flow blobs.
    engine = _build_rust_flow_engine(
        graph, interprocedural, language,
        allowed_stored_paths=set(actual_to_stored.values()),
    )
    if engine is None or engine.is_empty():
        return []

    # Match the patterns of all rules in one tree-sitter parse per file, each
    # pattern only in the files (and so the languages) of the rules using it.
    needed_files: dict[str, str] = {}
    for _, rule_pairs in active_rules:
        for path, src in rule_pairs:
            needed_files[path] = src
    all_pattern_spans = _multi_pattern_spans(
        list(pattern_files), list(needed_files.items()), language, pattern_files,
    )

    def resolve_via_rust(
        endpoint: CompiledEndpoint,
        purpose: str,
        allowed_actual: set[str],
    ) -> list[tuple[int, _PatternSpan, str, int | None]]:
        if not endpoint.pattern:
            return []
        spans = [s for s in all_pattern_spans.get(endpoint.pattern, ())
                 if s.file_path in allowed_actual]
        if not spans:
            return []
        rust_spans = [
            (
                actual_to_stored.get(s.file_path, s.file_path),
                s.start_byte, s.end_byte, s.text,
                [(c[0], c[1], c[2], c[7]) for c in s.captures],
            )
            for s in spans
        ]
        resolved = engine.resolve_endpoints(purpose, rust_spans)
        matches = [
            _EndpointMatch(
                (actual_to_stored.get(spans[span_idx].file_path, spans[span_idx].file_path), node_id),
                spans[span_idx],
                variable,
                (actual_to_stored.get(spans[span_idx].file_path, spans[span_idx].file_path), comp_id)
                if comp_id is not None else None,
            )
            for span_idx, node_id, variable, comp_id in resolved
        ]
        if endpoint.type_constraint or ":type[" in endpoint.pattern or ":returns[" in endpoint.pattern:
            matches = _type_filter(matches, endpoint, graph)
        return [
            (m.node[1], m.span, m.variable, m.completion[1] if m.completion is not None else None)
            for m in matches
        ]

    results: list[EvaluatedFlow] = []
    seen: set[tuple[Any, ...]] = set()
    for rule, rule_pairs in active_rules:
        allowed_actual = {path for path, _source in rule_pairs}
        allowed_stored = [actual_to_stored[p] for p in allowed_actual if p in actual_to_stored]

        raw_sources: list[tuple[int, _PatternSpan, str]] = []
        for endpoint in rule.sources:
            for node_id, span, variable, _comp in resolve_via_rust(endpoint, "source", allowed_actual):
                raw_sources.append((node_id, span, variable))
        if not raw_sources:
            continue

        has_source_capture = any(endpoint.options.get("source_capture") for endpoint in rule.sources)
        expanded = engine.expand_sources(
            [
                (
                    idx, node_id, variable,
                    actual_to_stored.get(span.file_path, span.file_path),
                    span.start_byte, span.end_byte,
                    [(c[0], c[1], c[2], c[7]) for c in span.captures],
                )
                for idx, (node_id, span, variable) in enumerate(raw_sources)
            ],
            has_source_capture,
        )
        sources: list[tuple[int, _PatternSpan, str]] = [
            (node_id, raw_sources[src_idx][1], variable)
            for src_idx, node_id, variable in expanded
        ]
        if not sources:
            continue

        candidates: list[tuple[CompiledEndpoint, int, _PatternSpan, str]] = []
        for endpoint in rule.sinks:
            if endpoint.pattern:
                for node_id, span, variable, _comp in resolve_via_rust(endpoint, "sink", allowed_actual):
                    candidates.append((endpoint, node_id, span, variable))

        if any(endpoint.effect for endpoint in rule.sinks):
            encoded_sources = {actual: contents[actual].encode() for actual in allowed_actual}
            for endpoint in rule.sinks:
                if not endpoint.effect:
                    continue
                effect = endpoint.effect.strip().split("(", 1)[0]
                for (
                    node_id, stored_fp, sb, eb, sl, sc, el, ec, var,
                ) in engine.resolve_effect_sinks(effect, allowed_stored):
                    actual = stored_to_actual.get(stored_fp)
                    if actual is None or actual not in encoded_sources:
                        continue
                    text = encoded_sources[actual][sb:eb].decode(errors="replace")
                    span = _PatternSpan(actual, sb, eb, sl, sc, el, ec, text)
                    candidates.append((endpoint, node_id, span, var or text))
        if not candidates:
            continue

        sanitizers: list[tuple[int, int, str, int, int]] = []
        return_sanitizers: list[int] = []
        for endpoint in rule.sanitizers:
            if endpoint.effect != "returns":
                for node_id, span, _var, comp_id in resolve_via_rust(endpoint, "sanitizer", allowed_actual):
                    ctrl = comp_id if comp_id is not None else node_id
                    sanitizers.append((
                        node_id, ctrl,
                        actual_to_stored.get(span.file_path, span.file_path),
                        span.start_byte, span.end_byte,
                    ))
            else:
                for node_id, _span, _var, _comp in resolve_via_rust(endpoint, "source", allowed_actual):
                    return_sanitizers.append(node_id)

        scope_sanitizers: list[int] = []
        for endpoint in rule.scope_sanitizers:
            for node_id, _span, _var, comp_id in resolve_via_rust(endpoint, "scope", allowed_actual):
                scope_sanitizers.append(comp_id if comp_id is not None else node_id)

        rust_sources = [
            (node_id, actual_to_stored.get(span.file_path, span.file_path), span.start_byte, span.end_byte)
            for node_id, span, _var in sources
        ]
        rust_sinks = [node_id for _ep, node_id, _span, _var in candidates]

        hits = engine.evaluate_rule(
            rust_sources,
            rust_sinks,
            sanitizers,
            return_sanitizers,
            scope_sanitizers,
            rule.quantifier,
            max_call_depth=max_call_depth,
            value_state_limit=_VALUE_STATE_LIMIT,
        )

        for source_idx, sink_idx, via_call, event_path in hits:
            src_node_id, src_span, src_var = sources[source_idx]
            sink_endpoint, sink_node_id, sink_span, sink_var = candidates[sink_idx]
            key = (
                rule.rule_id, src_span.file_path, src_span.start_byte,
                sink_span.file_path, sink_span.start_byte, sink_span.end_byte,
            )
            if key in seen:
                continue
            seen.add(key)

            trace: list[TraceStep] = []
            for node_id, ev_fp, ev_line, ev_col, ev_role, ev_binding in event_path:
                actual_fp = stored_to_actual.get(ev_fp)
                if actual_fp is None:
                    actual_fp = str((Path(project_root) / ev_fp).resolve())
                    stored_to_actual[ev_fp] = actual_fp
                is_src = node_id == src_node_id
                is_sink = node_id == sink_node_id
                trace.append(TraceStep(
                    file_path=actual_fp,
                    line=(
                        src_span.start_line + 1 if is_src else
                        sink_span.start_line + 1 if is_sink else
                        ev_line + 1
                    ),
                    col=(
                        src_span.start_col if is_src else
                        sink_span.start_col if is_sink else ev_col
                    ),
                    description=(
                        f"source: {src_span.text}" if is_src else
                        f"sink: {sink_span.text}" if is_sink else
                        f"propagation: {ev_binding or ev_role}"
                    ),
                    variable=(
                        src_var if is_src else
                        sink_var if is_sink else
                        (ev_binding or None)
                    ),
                ))
            if event_path and (not trace or (
                trace[0].file_path != src_span.file_path
                or trace[0].line != src_span.start_line + 1
                or trace[0].col != src_span.start_col
            )):
                trace.insert(0, TraceStep(
                    src_span.file_path, src_span.start_line + 1,
                    src_span.start_col, f"source: {src_span.text}", src_var,
                ))
            if trace and not trace[-1].description.startswith("sink:"):
                trace.append(TraceStep(
                    sink_span.file_path, sink_span.start_line + 1,
                    sink_span.start_col, f"sink: {sink_span.text}", sink_var,
                ))
            results.append(EvaluatedFlow(
                sink_span.file_path, sink_span.start_line + 1, sink_span.start_col,
                rule.label, sink_endpoint.pattern or sink_endpoint.effect,
                rule.message
                + (" (via function call)" if via_call else "")
                + (" (control/value correlation limit reached; witness unavailable)" if not event_path else ""),
                trace, engine="occurrence" if event_path else "occurrence-budget",
                rule_id=rule.rule_id,
                rule_name=rule.name, severity=rule.severity,
            ))

    return sorted(results, key=lambda row: (
        row.file_path, row.line, row.col, row.rule_id, row.sink_pattern,
    ))


def evaluate_flow_config(
    config: CompiledFlowConfig,
    paths: list[str],
    *,
    label_filter: str | None = None,
    language: str | None = "python",
    project_path: str | None = None,
    graph: "FactGraph | None" = None,
    source_overrides: dict[str, str] | None = None,
    interprocedural: bool = True,
) -> list[EvaluatedFlow]:
    return evaluate_compiled_flow(
        config.compiled_rules(), paths, interprocedural=interprocedural,
        label_filter=label_filter, language=language, project_path=project_path,
        graph=graph, source_overrides=source_overrides,
    )


def execute_flow_spec(
    spec: FlowSpec,
    file_path: str,
    source: str,
    language: str,
    fact_graph: "FactGraph | None" = None,
) -> list[FlowViolation]:
    sanitizers = ([spec.sanitizers] if isinstance(spec.sanitizers, str)
                  else list(spec.sanitizers or ()))
    if spec.through:
        sanitizers.append(spec.through)
    label = spec.label or spec.name
    rule_id = f"legacy:{spec.name}"
    rows = evaluate_compiled_flow((CompiledFlowRule(
        rule_id=rule_id, name=spec.name, label=label, message=spec.message,
        severity=spec.severity,
        sources=(CompiledEndpoint(spec.sources, options={"source_capture": True}),),
        sinks=(CompiledEndpoint(spec.sinks),),
        sanitizers=tuple(CompiledEndpoint(pattern) for pattern in sanitizers),
    ),), [file_path], language=language, interprocedural=False,
        project_path=str(Path(file_path).resolve().parent), graph=fact_graph,
        source_overrides={str(Path(file_path).resolve()): source},
    )
    result: list[FlowViolation] = []
    for row in rows:
        source_step = next((step for step in row.trace
                            if step.description.startswith("source:")), None)
        witness = [WitnessStep(
            step.file_path, "", 0, step.line, step.col, step.variable,
            "source" if step.description.startswith("source:") else
            "sink" if step.description.startswith("sink:") else "propagation",
        ) for step in row.trace]
        sink_text = next((
            step.description.removeprefix("sink:").strip()
            for step in reversed(row.trace) if step.description.startswith("sink:")
        ), row.sink_pattern)
        result.append(FlowViolation(
            spec.name, row.message, spec.severity, row.file_path, row.line, row.col,
            source_step.line if source_step else 0,
            source_step.description.removeprefix("source:").strip() if source_step else "",
            sink_text, witness,
        ))
    return result
