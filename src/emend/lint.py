"""Lint command with pattern macros for emend."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import yaml

from emend.errors import BUG_EXCEPTIONS
from emend.checks.rule_model import CompiledRuleDocument

logger = logging.getLogger(__name__)

from emend.transform import find_pattern
from emend.transform.patterns import compile_matcher, rewrite_matches
from emend.transform.project_iter import required_pattern_names
from emend.edit_session import EditSession, read_pattern_sources, write_source
from emend.checks.rules_config import (
    DeadCodeConfig,
    compiled_duplicate_to_config,
    deadcode_engine_kwargs,
    load_compiled_rules,
    expand_macros,  # noqa: F401  (part of this module's public surface)
)

# Import shared types from checks/ submodules.
from emend.checks.pattern_rules import (  # noqa: F401
    LintRule,
    FlowWitness,
    load_rules,
    parse_noqa_comments,
    build_statement_line_map as _build_statement_line_map,
    build_noqa_ranges,
    is_noqa_suppressed,
    rule_matches_language as _rule_matches_language,
    detect_file_language as _detect_file_language,
    path_matches_rule_globs as _path_matches_rule_globs,
)
from emend.checks.duplicates import (  # noqa: F401
    DuplicateCodeConfig,
    run_duplicate_code_check as _check_duplicate_code_impl,
    run_duplicate_code_check as _check_duplicate_code,  # back-compat alias
)


@dataclass
class LintViolation:
    """A lint violation found by a rule."""
    rule_name: str
    message: str
    file_path: str
    line: int
    col: int = 0
    match_text: str = ""
    witness: FlowWitness | None = None
    end_line: int | None = None


def load_duplicate_code_config(
    config_path: str | None = None,
    *,
    compiled: "CompiledRuleDocument | None" = None,
) -> DuplicateCodeConfig | None:
    """Load the ``duplicate-code`` section from a YAML rules document.

    ``duplicate-code`` is the canonical key (matching the rule name, the
    violation kind, and ``--kind duplicate-code``); ``duplicate`` is accepted
    as a legacy alias.

    Returns a ``DuplicateCodeConfig`` if the section is present and enabled,
    otherwise ``None``.
    """
    try:
        document = compiled or load_compiled_rules(config_path)
    except (OSError, yaml.YAMLError, ValueError):
        return None
    return compiled_duplicate_to_config(document.duplicate) if document.duplicate else None


def _build_noqa_ranges(
    source: str, language: str, file_path: str | None = None,
) -> list[tuple[int, int, set[str] | None]]:
    comments = parse_noqa_comments(source, language=language)
    if not comments:
        return []
    ext = Path(file_path).suffix.lstrip(".") if file_path else "py"
    return build_noqa_ranges(comments, _build_statement_line_map(source, ext=ext or "py"))


def run_lint(
    rules: list[LintRule],
    paths: list[str],
    fix: bool = False,
    rule_filter: str | None = None,
    deadcode_config: DeadCodeConfig | None = None,
    project_path: str | None = None,
    language: str | None = None,
    duplicate_code_config: DuplicateCodeConfig | None = None,
    compiled_flows=None,
    strict_files: bool = False,
) -> list[LintViolation]:
    """Run lint rules against files and return violations.

    Batches all find-only rules so each file is read and parsed only once,
    regardless of how many rules are checked.

    Args:
        rules: List of LintRule to check
        paths: List of file paths to lint
        fix: If True, apply replace rules to fix violations
        rule_filter: If set, only run the rule with this name
        duplicate_code_config: If set, run duplicate-code detection

    Returns:
        List of LintViolation objects
    """
    if rule_filter is not None:
        rules = [r for r in rules if r.name == rule_filter]

    # Separate flow rules, DSL rules, and pattern rules
    flow_rules = [r for r in rules if r.flows_from and r.flows_to]
    dsl_rules = [r for r in rules if r.dsl and not (r.flows_from and r.flows_to)]
    pattern_rules = [r for r in rules if not (r.flows_from and r.flows_to) and not r.dsl]

    # Split pattern rules into find-only and fix rules
    find_only_rules = [r for r in pattern_rules if not fix or r.replace is None]
    fix_rules = [(r, r.replace) for r in pattern_rules if fix and r.replace is not None]

    violations = []

    # Batch-read all candidate files in parallel via Rust
    from emend import emend_core
    all_file_contents = dict(read_pattern_sources(paths, [], strict=strict_files))

    file_languages = {fp: _detect_file_language(fp, fallback=language or "python")
                      for fp in all_file_contents}

    # Compile and scan together only when the files use the same grammar.
    # In particular TS and TSX can share a rule, but not a parse tree.
    from emend.language_registry import grammar_extension
    from emend.pattern import parse_pattern

    noqa_ranges_cache: dict[str, list[tuple[int, int, set[str] | None]]] = {}
    dialects: dict[tuple[str, str], list[str]] = {}
    if find_only_rules:
        for path, lang in file_languages.items():
            dialects.setdefault((lang, grammar_extension(path, lang)), []).append(path)

    for (lang, extension), files in dialects.items():
        matchers = []
        selected = []
        candidates: set[str] = set()
        for rule in find_only_rules:
            if not _rule_matches_language(rule, lang):
                continue
            scope = {p for p in files if _path_matches_rule_globs(p, rule.files, project_root=project_path)}
            if not scope:
                continue
            try:
                parse_pattern(rule.find).oracle_constraints(None)
                matcher = compile_matcher(rule.find, lang, extension, rule.inside, rule.not_inside)
            except ValueError as error:
                if strict_files:
                    raise ValueError(f"Rule {rule.name!r} failed for .{extension}: {error}") from error
                logger.debug("Cannot compile rule %s for .%s", rule.name, extension, exc_info=True)
                continue
            for name in required_pattern_names(matcher[0]):
                scope = {p for p in scope if name in all_file_contents[p]}
            if scope:
                matchers.append(matcher)
                selected.append((rule, scope))
                candidates.update(scope)
        if not candidates:
            continue

        pairs = [(p, all_file_contents[p]) for p in files if p in candidates]
        hits = emend_core.find_multi_patterns_in_files(pairs, matchers, extension=extension)
        for index, path, line, col, end_line, _, text in hits:
            rule, scope = selected[index]
            if path not in scope:
                continue
            if path not in noqa_ranges_cache:
                noqa_ranges_cache[path] = _build_noqa_ranges(all_file_contents[path], lang, path)
            if not is_noqa_suppressed(line, rule.name, noqa_ranges_cache[path]):
                violations.append(LintViolation(
                    rule_name=rule.name, message=rule.message, file_path=path,
                    line=line, col=col, end_line=end_line, match_text=text.strip(),
                ))

    # --- Flow rules: one occurrence evaluator over the whole snapshot ---
    if flow_rules or compiled_flows:
        from emend.checks.flow import (
            CompiledFlowConfig, FlowSanitizer, FlowSink, FlowSource,
            evaluate_compiled_flow,
        )

        if compiled_flows is None:
            adapter = CompiledFlowConfig(
                sources=[FlowSource(
                    rule.flows_from or "", rule.name, rule_id=f"rule:{rule.name}:flow",
                ) for rule in flow_rules],
                sinks=[FlowSink(
                    rule.flows_to or "", rule.name, rule.message,
                    rule_id=f"rule:{rule.name}:flow", rule_name=rule.name,
                    severity=rule.severity, files=rule.files,
                    languages=([rule.language] if isinstance(rule.language, str)
                               else rule.language),
                ) for rule in flow_rules],
                sanitizers=[FlowSanitizer(
                    pattern, rule.name, rule_id=f"rule:{rule.name}:flow",
                ) for rule in flow_rules for pattern in (
                    [rule.not_through] if isinstance(rule.not_through, str)
                    else rule.not_through or []
                )],
            )
            compiled_flows = adapter.compiled_rules()

        try:
            flow_results = evaluate_compiled_flow(
                compiled_flows, paths, interprocedural=True,
                language=language, project_path=project_path,
            )
        except BUG_EXCEPTIONS:
            raise
        except Exception as error:
            if strict_files:
                raise
            # No flow rule was evaluated: that is not the same as no
            # violations, so say it where the caller will see it.
            logger.warning("Flow rules were not evaluated: %s", error, exc_info=True)
            flow_results = []

        for result in flow_results:
            source_step = next((step for step in result.trace
                                if step.description.startswith("source:")), None)
            sink_step = next((step for step in reversed(result.trace)
                              if step.description.startswith("sink:")), None)
            witness = FlowWitness(
                source_line=source_step.line if source_step else 0,
                source_text=source_step.description.removeprefix("source:").strip()
                if source_step else "",
                sink_line=result.line,
                sink_text=sink_step.description.removeprefix("sink:").strip()
                if sink_step else result.sink_pattern,
                taint_chain=[
                    (step.line, step.variable) for step in result.trace
                    if step.description.startswith("propagation:")
                ],
            )
            violation = LintViolation(
                rule_name=result.rule_name,
                message=result.message,
                file_path=result.file_path,
                line=result.line,
                col=result.col,
                match_text=f"flow: {witness.source_text} -> {witness.sink_text}",
                witness=witness,
            )
            source = all_file_contents.get(result.file_path)
            if source is not None and result.file_path not in noqa_ranges_cache:
                noqa_ranges_cache[result.file_path] = _build_noqa_ranges(
                    source, file_languages[result.file_path], result.file_path,
                )
            if not is_noqa_suppressed(
                violation.line, violation.rule_name,
                noqa_ranges_cache.get(result.file_path, []),
            ):
                violations.append(violation)

    # --- DSL-aware lint rules ---
    if dsl_rules:
        from emend.dsl import (
            detect_dsl_regions,
            _compile_dsl_find_pattern,
        )

        for file_path in paths:
            source = all_file_contents.get(file_path)
            if source is None:
                continue
            file_lang = file_languages[file_path]

            # Build noqa ranges for this file
            if file_path not in noqa_ranges_cache:
                noqa_ranges_cache[file_path] = _build_noqa_ranges(source, file_lang, file_path)

            regions = detect_dsl_regions(file_path, source=source)
            if not regions:
                continue

            for rule in dsl_rules:
                if not _path_matches_rule_globs(file_path, rule.files, project_root=project_path):
                    continue
                rule_dsl = rule.dsl.lower() if rule.dsl else ""
                find_re = _compile_dsl_find_pattern(rule.find)

                for region in regions:
                    if region.dsl.value != rule_dsl:
                        continue
                    for m in find_re.finditer(region.content):
                        # Compute host-file line from region offset + match position
                        match_offset = m.start()
                        lines_before = region.content[:match_offset].count('\n')
                        match_line = region.host_start_line + lines_before
                        match_text = m.group(0).strip()

                        if is_noqa_suppressed(
                            match_line, rule.name,
                            noqa_ranges_cache.get(file_path, []),
                        ):
                            continue

                        violations.append(LintViolation(
                            rule_name=rule.name,
                            message=rule.message,
                            file_path=file_path,
                            line=match_line,
                            match_text=match_text,
                        ))

    # --- Dead code analysis (if configured) ---
    if (deadcode_config is not None
            and deadcode_config.enabled
            and (
                rule_filter is None
                or rule_filter == deadcode_config.rule_name
                or rule_filter in {"deadcode", "dead-code", "dead_code"}
            )):
        from emend.transform import dead_code_result_details, find_dead_code
        dc_project = project_path or "."
        try:
            dead = find_dead_code(
                project_path=dc_project,
                **deadcode_engine_kwargs(deadcode_config),
            )
            for d in dead:
                name, line, match_text, _reason = dead_code_result_details(d)
                violations.append(LintViolation(
                    rule_name=deadcode_config.rule_name,
                    message=f"{deadcode_config.message}: {name}",
                    file_path=d.file_path,
                    line=line,
                    end_line=getattr(d, "end_line", None),
                    match_text=match_text,
                ))
        except BUG_EXCEPTIONS:
            raise
        except Exception:
            if strict_files:
                raise
            logger.debug("Dead code analysis failed", exc_info=True)

    # --- Duplicate code analysis (if configured) ---
    if (duplicate_code_config is not None
            and duplicate_code_config.enabled
            and (
                rule_filter is None
                or rule_filter == duplicate_code_config.rule_name
                or rule_filter in {"duplicate-code", "duplicate_code", "dupes"}
            )):
        dc_project = project_path or "."
        try:
            violations.extend(_check_duplicate_code_impl(paths, duplicate_code_config, dc_project))
        except BUG_EXCEPTIONS:
            raise
        except Exception:
            if strict_files:
                raise
            logger.debug("Duplicate code analysis failed", exc_info=True)

    # Inspect the original snapshot before publishing any migration fixes.
    if fix_rules:
        with EditSession() as edits:
            for file_path in paths:
                if file_path not in all_file_contents:
                    continue
                file_lang = file_languages[file_path]
                source = all_file_contents[file_path]
                noqa_ranges = noqa_ranges_cache.get(file_path)
                for rule, replacement in fix_rules:
                    if not _path_matches_rule_globs(file_path, rule.files, project_root=project_path):
                        continue
                    if not _rule_matches_language(rule, file_lang):
                        continue
                    matches = find_pattern(
                        rule.find, file_path, inside=rule.inside, not_inside=rule.not_inside,
                        language=file_lang, source_override=source,
                    )
                    if not matches:
                        continue
                    if noqa_ranges is None:
                        noqa_ranges = _build_noqa_ranges(source, file_lang, file_path)
                    active = [m for m in matches
                              if not is_noqa_suppressed(m.line or 0, rule.name, noqa_ranges)]
                    updated, count = rewrite_matches(
                        Path(file_path), source, active, replacement, language=file_lang, strict=strict_files,
                    )
                    if updated == source:
                        continue
                    write_source(file_path, updated, validated=True, original=source)
                    violations.append(LintViolation(
                        rule_name=rule.name, message=rule.message, file_path=file_path,
                        line=0, match_text=f"{count} replacement(s) applied",
                    ))
                    # A multiline fix can move the statements suppressed for the next rule.
                    source = updated
                    noqa_ranges = None
            edits.publish(apply=True)

    return violations
