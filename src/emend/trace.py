"""Public trace configuration and reporting adapters.

Flow semantics live exclusively in :mod:`emend.checks.flow`.  This module
keeps the established trace API without maintaining another evaluator.
"""

from __future__ import annotations

import functools
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from emend.checks.flow import (
    CompiledFlowConfig as TraceConfig,
    EvaluatedFlow as TraceViolation,
    FlowSanitizer as TraceSanitizer,
    FlowScopeSanitizer as TraceScopeSanitizer,
    FlowSink as TraceSink,
    FlowSource as TraceSource,
    evaluate_compiled_flow,
)
from emend.checks.rule_model import CompiledFlowRule, CompiledTraceConfig

@functools.lru_cache(maxsize=8)
def _get_keywords(language: str = "python") -> frozenset[str]:
    """Return configured language keywords for compatibility callers."""
    from emend.language_registry import load_config
    configured = load_config(language).get("trace", {}).get("keywords", ())
    if configured:
        return frozenset(configured)
    return frozenset({
        "False", "None", "True", "and", "as", "async", "await", "class",
        "def", "else", "for", "from", "if", "import", "in", "is", "lambda",
        "not", "or", "return", "while", "with", "yield",
    })


def _extract_identifiers(expr: str, language: str = "python") -> set[str]:
    """Extract identifier/access occurrences through the Rust syntax walker."""
    from emend import emend_core
    from emend.language_registry import get_extensions
    ext = (get_extensions(language) or ["py"])[0]
    facts = emend_core.build_flow_facts(expr, ext=ext)
    keywords = _get_keywords(language)
    return {
        value
        for event in facts.get("events", ())
        for value in (event.get("access_path") or event.get("var"),)
        if value and value not in keywords
    }


@dataclass
class TraceStep:
    file_path: str
    line: int
    col: int
    description: str
    variable: str


def _config_from_rules(
    rules: tuple[CompiledFlowRule, ...],
    *,
    labels: tuple[str, ...] = (),
    exclude_paths: tuple[str, ...] = (),
) -> TraceConfig:
    """Expose compiled rules through the mutable legacy collection surface."""
    sources: list[TraceSource] = []
    sinks: list[TraceSink] = []
    sanitizers: list[TraceSanitizer] = []
    scope_sanitizers: list[TraceScopeSanitizer] = []
    for rule in rules:
        sources.extend(TraceSource(
            endpoint.pattern, rule.label, endpoint.type_constraint, rule.rule_id,
        ) for endpoint in rule.sources)
        sinks.extend(TraceSink(
            endpoint.pattern, rule.label, rule.message,
            effect=endpoint.effect, type_constraint=endpoint.type_constraint,
            rule_id=rule.rule_id, rule_name=rule.name, severity=rule.severity,
            files=rule.files, languages=rule.languages,
            audiences=("trace",),
        ) for endpoint in rule.sinks)
        sanitizers.extend(TraceSanitizer(
            endpoint.pattern, rule.label, rule.quantifier,
            endpoint.type_constraint, rule.rule_id, effect=endpoint.effect,
        ) for endpoint in rule.sanitizers)
        scope_sanitizers.extend(TraceScopeSanitizer(
            endpoint.pattern, rule.label, rule.rule_id,
        ) for endpoint in rule.scope_sanitizers)
    return TraceConfig(
        labels=list(labels or tuple(dict.fromkeys(rule.label for rule in rules))),
        sources=sources,
        sinks=sinks,
        sanitizers=sanitizers,
        scope_sanitizers=scope_sanitizers,
        exclude_paths=list(exclude_paths),
        flow_rules=rules,
    )


def _config_from_trace_model(
    trace: CompiledTraceConfig,
    extra_rules: tuple[CompiledFlowRule, ...] = (),
) -> TraceConfig:
    """Adapt compiled trace endpoints without dropping unpaired presets."""
    config = _config_from_rules(
        extra_rules, labels=trace.labels, exclude_paths=trace.exclude_paths,
    )
    config.sources.extend(
        TraceSource(item.endpoint.pattern, item.label, item.endpoint.type_constraint)
        for item in trace.sources
    )
    config.sinks.extend(
        TraceSink(
            item.endpoint.pattern, item.label, item.message,
            effect=item.endpoint.effect,
            type_constraint=item.endpoint.type_constraint,
            audiences=("trace",),
        )
        for item in trace.sinks
    )
    config.sanitizers.extend(
        TraceSanitizer(
            item.endpoint.pattern, item.label, item.quantifier,
            item.endpoint.type_constraint, effect=item.endpoint.effect,
        )
        for item in trace.sanitizers
    )
    config.scope_sanitizers.extend(
        TraceScopeSanitizer(item.endpoint.pattern, item.label)
        for item in trace.scope_sanitizers
    )
    # TraceConfig is a mutable compatibility surface (callers may append a
    # sanitizer after loading a preset). Compile its current endpoint lists at
    # execution time so those edits cannot be hidden by a stale stored tuple.
    config.flow_rules = ()
    return config


def _trace_config_from_trace_section(raw: dict[str, Any] | None) -> TraceConfig:
    """Compile the legacy trace-section spelling through the canonical loader."""
    from emend.checks.rules_config import compile_rules_document
    document = compile_rules_document({"trace": raw or {}})
    return _config_from_trace_model(document.trace)


def load_trace_config(config_path: str) -> TraceConfig:
    """Load trace-visible rules from the canonical compiled document."""
    from emend.checks.rules_config import load_compiled_rules
    document = load_compiled_rules(config_path)
    explicit = _config_from_trace_model(document.trace, document.flow_rules)
    if not document.trace.presets:
        return explicit
    from emend.trace_presets import get_preset, merge_configs
    return merge_configs(
        *(get_preset(name) for name in document.trace.presets), explicit,
    )


def run_trace_analysis(
    paths: list[str],
    config: TraceConfig,
    label_filter: str | None = None,
    language: str = "python",
    project_path: str | None = None,
) -> list[TraceViolation]:
    """Run the occurrence evaluator without interprocedural call edges."""
    return evaluate_compiled_flow(
        config.compiled_rules(), paths, interprocedural=False,
        label_filter=label_filter, language=language, project_path=project_path,
    )


def format_violations(
    violations: list[TraceViolation],
    show_trace: bool = False,
    json_output: bool = False,
) -> str:
    if json_output:
        return json.dumps([row.to_dict(show_trace=show_trace) for row in violations], indent=2)
    lines: list[str] = []
    for violation in violations:
        lines.append(
            f"{violation.file_path}:{violation.line}:{violation.col}: "
            f"[trace:{violation.label}] {violation.message}"
        )
        if show_trace:
            lines.extend(
                f"  {step.file_path}:{step.line}:{step.col}: {step.description} "
                f"(variable: {step.variable})"
                for step in violation.trace
            )
    return "\n".join(lines)


@dataclass
class FunctionSummary:
    """Compatibility report shape; summaries are no longer an evaluator.

    ``param_to_return`` and ``param_to_sink`` of a summary made by
    ``run_interprocedural_trace`` are worked out the first time either is
    read.  They take a walk of the value graph from every parameter in the
    project, which can dwarf the trace itself, and most callers only count
    the summaries.
    """
    qualified_name: str
    file_path: str
    param_to_return: dict[str, set[str]] = field(default_factory=dict)
    param_to_sink: dict[str, list[tuple[str, str, int]]] = field(default_factory=dict)

    def __getattr__(self, name: str) -> Any:
        # Ordinary lookup found nothing.  Only a summary whose parameter
        # facts are still pending lacks these two attributes.
        pending = self.__dict__.get("_pending") if name in _PARAMETER_FACTS else None
        if pending is None:
            raise AttributeError(name)
        returns, sinks = pending().get(self.qualified_name, ({}, {}))
        self.__dict__.setdefault(
            "param_to_return", {var: set(labels) for var, labels in returns.items()})
        self.__dict__.setdefault(
            "param_to_sink", {var: list(rows) for var, rows in sinks.items()})
        self.__dict__.pop("_pending", None)
        return self.__dict__[name]


_PARAMETER_FACTS = frozenset({"param_to_return", "param_to_sink"})


@dataclass
class InterproceduralResult:
    violations: list[TraceViolation]
    summaries: dict[str, FunctionSummary]
    iterations: int


def run_interprocedural_trace(
    paths: list[str],
    config: TraceConfig,
    label_filter: str | None = None,
    language: str | None = "python",
    max_chain_depth: int | None = None,
    project_path: str | None = None,
) -> InterproceduralResult:
    """Run the same evaluator with balanced call edges admitted."""
    rules = config.compiled_rules()
    violations = evaluate_compiled_flow(
        rules, paths, interprocedural=True,
        label_filter=label_filter, language=language, project_path=project_path,
        max_call_depth=max_chain_depth,
    )
    summaries = _project_summaries(paths, rules, language, project_path, label_filter=label_filter)
    return InterproceduralResult(violations, summaries, 1 if summaries else 0)


def _project_summaries(
    paths: list[str], rules: tuple[CompiledFlowRule, ...],
    language: str | None, project_path: str | None,
    *, label_filter: str | None = None,
) -> dict[str, FunctionSummary]:
    """Project parameter behavior from the native Rust occurrence graph.

    The summaries are named here; what each parameter reaches is walked when
    a summary's ``param_to_return`` or ``param_to_sink`` is first read.
    """
    if not paths or not rules:
        return {}
    import threading
    from collections import defaultdict
    from emend.analysis_store import AnalysisStore
    from emend.checks.flow import _build_rust_flow_engine, _multi_pattern_spans, _rule_applies
    from emend.language_registry import detect_language

    actual_paths = [str(Path(path).resolve()) for path in paths if Path(path).is_file()]
    if not actual_paths:
        return {}
    root = str(Path(project_path or Path(actual_paths[0]).parent).resolve())
    graph = AnalysisStore.open(root).query_facts()
    actual_to_stored = {path: graph.stored_path(path) for path in actual_paths}
    stored_to_actual = {stored: path for path, stored in actual_to_stored.items()}
    file_languages = {path: language or detect_language(path) or "python" for path in actual_paths}

    active_rules: list[tuple[CompiledFlowRule, set[str]]] = []
    for rule in rules:
        if label_filter and label_filter not in {rule.label, rule.rule_id}:
            continue
        rule_paths = {
            path for path in actual_paths
            if _rule_applies(rule, path, file_languages[path], root)
        }
        if rule_paths:
            active_rules.append((rule, rule_paths))
    if not active_rules:
        return {}

    engine = _build_rust_flow_engine(
        graph, interprocedural=True, language=language,
        allowed_stored_paths=set(actual_to_stored.values()),
    )
    if engine is None or engine.is_empty():
        return {}

    symbols = graph.symbols()
    symbols_by_qn = {(symbol.file_path, symbol.qualified_name): symbol for symbol in symbols}
    symbols_by_file_name: dict[tuple[str, str], list[Any]] = defaultdict(list)
    for symbol in symbols:
        symbols_by_file_name[(symbol.file_path, symbol.name)].append(symbol)

    def summary_name(stored_fp: str, func_id: str, func_name: str, start_line: int) -> str:
        candidates = [
            symbol for symbol in symbols_by_file_name.get((stored_fp, func_name), ())
            if symbol.line <= start_line + 1 <= symbol.end_line
        ]
        if not candidates:
            return func_id.rsplit("@", 1)[0]
        symbol = min(candidates, key=lambda item: item.end_line - item.line)
        names = [symbol.name]
        parent = symbol.parent
        while (stored_fp, parent) in symbols_by_qn:
            owner = symbols_by_qn[stored_fp, parent]
            names.append(owner.name)
            parent = owner.parent
        return "::".join(reversed(names))

    summaries: dict[str, FunctionSummary] = {}
    # One entry per parameter, in the order the engine reports on them.
    parameters: list[tuple[str, str | None]] = []
    for stored_fp, func_id, func_name, start_line, var_name in engine.summary_parameters():
        actual = stored_to_actual.get(stored_fp)
        if actual is None:
            actual = stored_to_actual[stored_fp] = str((Path(root) / stored_fp).resolve())
        qn = f"{actual}::{summary_name(stored_fp, func_id, func_name, start_line)}"
        summaries.setdefault(qn, FunctionSummary(qn, actual))
        parameters.append((qn, var_name))

    def sinks(eng: Any, gr: Any) -> tuple[list[int], list[tuple[str, str, int]]]:
        pattern_files: dict[str, set[str]] = {}
        needed_paths: set[str] = set()
        for rule, rule_paths in active_rules:
            for endpoint in rule.sinks:
                if endpoint.pattern:
                    pattern_files.setdefault(endpoint.pattern, set()).update(rule_paths)
                    needed_paths.update(rule_paths)
        file_pairs = [(path, gr.source_text(path)) for path in actual_paths if path in needed_paths]
        all_pattern_spans = (
            _multi_pattern_spans(list(pattern_files), file_pairs, language, pattern_files)
            if pattern_files else {}
        )
        sink_nodes: list[int] = []
        sink_meta: list[tuple[str, str, int]] = []
        for rule, rule_paths in active_rules:
            for endpoint in rule.sinks:
                if not endpoint.pattern:
                    continue
                spans = [
                    s for s in all_pattern_spans.get(endpoint.pattern, ())
                    if s.file_path in rule_paths
                ]
                if not spans:
                    continue
                rust_spans = [
                    (
                        actual_to_stored.get(s.file_path, s.file_path),
                        s.start_byte, s.end_byte, s.text,
                        [(c[0], c[1], c[2], c[7]) for c in s.captures],
                    )
                    for s in spans
                ]
                for span_idx, node_id, _var, _comp in eng.resolve_endpoints("sink", rust_spans):
                    sink_nodes.append(node_id)
                    sink_meta.append((
                        rule.label,
                        endpoint.pattern or endpoint.effect,
                        spans[span_idx].start_line + 1,
                    ))
        return sink_nodes, sink_meta

    labels = {rule.label for rule, _ in active_rules}
    facts: dict[str, tuple[dict[Any, set[str]], dict[Any, list[tuple[str, str, int]]]]] = {}
    walked = False
    lock = threading.Lock()
    state: dict[str, Any] = {"engine": engine, "graph": graph, "parameters": parameters}
    del engine, graph, parameters

    def parameter_facts() -> dict[str, tuple[dict[Any, set[str]], dict[Any, list[tuple[str, str, int]]]]]:
        """What every parameter reaches, by summary; walked once."""
        nonlocal walked
        with lock:
            if not walked:
                eng = state["engine"]
                gr = state["graph"]
                params = state["parameters"]
                sink_nodes, sink_meta = sinks(eng, gr)
                reached = eng.project_summaries(sink_nodes)
                for (qn, var_name), (reaches_exit, hit_sinks) in zip(params, reached):
                    returns, to_sinks = facts.setdefault(qn, ({}, {}))
                    if reaches_exit:
                        returns.setdefault(var_name, set()).update(labels)
                    for index in hit_sinks:
                        to_sinks.setdefault(var_name, []).append(sink_meta[index])
                # Populate every summary eagerly (before dropping _pending) and
                # release the Rust engine / fact graph references immediately.
                for qn, summary in summaries.items():
                    ret, to_s = facts.get(qn, ({}, {}))
                    summary.__dict__.setdefault(
                        "param_to_return", {var: set(ls) for var, ls in ret.items()})
                    summary.__dict__.setdefault(
                        "param_to_sink", {var: list(rows) for var, rows in to_s.items()})
                    summary.__dict__.pop("_pending", None)
                state.clear()
                walked = True
        return facts

    for summary in summaries.values():
        del summary.param_to_return, summary.param_to_sink
        summary.__dict__["_pending"] = parameter_facts
    return summaries


def evaluate_type_constraint(constraint: str, type_name: str) -> bool:
    parsed = _parse_type_constraint(constraint)
    return parsed is None or any(
        all(_eval_atom(atom, type_name) for atom in group) for group in parsed
    )


@functools.lru_cache(maxsize=256)
def _parse_type_constraint(
    constraint: str,
) -> tuple[tuple[tuple[str, bool], ...], ...] | None:
    if not constraint.strip():
        return None
    return tuple(tuple(
        (clean.removeprefix("!").strip(), clean.startswith("!"))
        for atom in group.split("&") for clean in (atom.strip(),)
    ) for group in constraint.split("|"))


def _eval_atom(atom: tuple[str, bool], type_name: str) -> bool:
    from emend.type_oracle import type_name_matches
    name, negated = atom
    matched = type_name_matches(name, type_name)
    return not matched if negated else matched
