"""Unified rule runner for ``.emend/rules.yaml``."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from emend.lint import LintViolation, LintRule
    from emend.policy import PolicyViolation, Policy
    from emend.checks.rules_config import DeadCodeConfig
    from emend.checks.duplicates import DuplicateCodeConfig


@dataclass
class CheckViolation:
    """Normalized violation shape shared by CLI and MCP."""
    rule_name: str
    kind: str
    severity: str
    message: str
    file_path: str
    line: int
    col: int = 0
    witness: list[str] | None = None
    end_line: int | None = None


def _lint_kind(rule: "LintRule") -> str:
    if rule.flows_from and rule.flows_to:
        return "flow"
    return "match"


def _policy_check_kind(check: Any) -> str:
    from emend.policy import (
        FlowCheck, StructuralCheck, TypeCheck, DeadCodeCheck,
        DatalogCheck, SequenceCheck, CustomCheck,
    )
    if isinstance(check, FlowCheck):
        return "flow"
    if isinstance(check, StructuralCheck):
        return "structural"
    if isinstance(check, TypeCheck):
        return "type"
    if isinstance(check, DeadCodeCheck):
        return "deadcode"
    if isinstance(check, DatalogCheck):
        return "datalog"
    if isinstance(check, SequenceCheck):
        return "sequence"
    if isinstance(check, CustomCheck):
        return "custom"
    return "unknown"


def _filter_policies(
    policies: "list[Policy]",
    *,
    rule_name: str | None,
    kind: str | None,
    allowed_kinds: set[str],
) -> "list[Policy]":
    from emend.policy import Policy

    filtered: list[Policy] = []
    for policy in policies:
        if rule_name is not None and policy.name != rule_name:
            continue
        checks = [check for check in policy.checks if _policy_check_kind(check) in allowed_kinds]
        if kind is not None:
            checks = [check for check in checks if _policy_check_kind(check) == kind]
        if checks:
            filtered.append(Policy(
                name=policy.name,
                description=policy.description,
                severity=policy.severity,
                checks=checks,
            ))
    return filtered


def _lint_violations_to_checks(
    violations: "list[LintViolation]",
    rules_by_name: "dict[str, LintRule]",
    deadcode_config: "DeadCodeConfig | None",
    duplicate_code_config: "DuplicateCodeConfig | None" = None,
) -> list[CheckViolation]:
    normalized: list[CheckViolation] = []
    for violation in violations:
        if deadcode_config is not None and violation.rule_name == deadcode_config.rule_name:
            kind = "deadcode"
            severity = "warning"
        elif duplicate_code_config is not None and violation.rule_name == duplicate_code_config.rule_name:
            kind = "duplicate-code"
            severity = "warning"
        else:
            rule = rules_by_name.get(violation.rule_name)
            kind = _lint_kind(rule) if rule is not None else "match"
            severity = rule.severity if rule is not None else "warning"
        witness = None
        if violation.witness is not None:
            witness = [
                f"source L{violation.witness.source_line}: {violation.witness.source_text}",
                *[f"  -> L{line}: {name}" for line, name in violation.witness.taint_chain],
                f"sink L{violation.witness.sink_line}: {violation.witness.sink_text}",
            ]
        normalized.append(CheckViolation(
            rule_name=violation.rule_name,
            kind=kind,
            severity=severity,
            message=violation.message,
            file_path=violation.file_path,
            line=violation.line,
            end_line=violation.end_line,
            col=violation.col,
            witness=witness,
        ))
    return normalized


def _policy_violations_to_checks(violations: "list[PolicyViolation]") -> list[CheckViolation]:
    return [
        CheckViolation(
            rule_name=v.policy_name,
            kind=v.check_name.split(":", 1)[0],
            severity=v.severity,
            message=v.message,
            file_path=v.file_path,
            line=v.line,
            end_line=v.end_line,
            col=v.col,
            witness=v.witness,
        )
        for v in violations
    ]


# Rule kinds owned by the lint engine (pattern/flow/deadcode/duplicate rules).
LINT_KINDS = frozenset({"match", "flow", "deadcode", "duplicate-code"})
# Rule kinds owned by the policy engine (structural/type/datalog/custom/sequence).
POLICY_KINDS = frozenset({"match", "structural", "type", "flow", "deadcode", "datalog", "custom", "sequence"})


def run_checks(
    paths: list[str],
    *,
    config: str | None = None,
    rule_name: str | None = None,
    kind: str | None = None,
    mode: str | None = None,
    fix: bool = False,
    language: str | None = None,
    project_path: str | None = None,
    strict: bool = False,
) -> list[CheckViolation]:
    """Run unified rules from ``rules.yaml``.

    Args:
        paths: Files to check.
        config: Path to rules.yaml (defaults to .emend/rules.yaml).
        rule_name: Restrict to one rule by name.
        kind: Restrict to one rule kind (match, flow, deadcode, type, …).
        mode: Restrict by engine: ``"lint"`` (pattern/flow/deadcode rules),
            ``"policy"`` (structural/type/datalog/custom/sequence policies),
            or ``None`` / ``"all"`` (both engines).
        fix: Apply auto-fix replacements for pattern rules.
        language: Source language override; omitted detects each file's language.
        project_path: Project root for cross-file analysis.
        strict: Reject unknown or disabled rule filters and unreadable input files.
    """
    from emend.lint import load_rules, load_duplicate_code_config, run_lint
    from emend.policy import load_policies, run_policy_checks
    from emend.checks.rules_config import load_compiled_rules

    if mode not in (None, "lint", "policy", "all"):
        raise ValueError(
            f"Unknown mode {mode!r}; expected one of None, 'lint', 'policy', 'all'"
        )

    normalized: list[CheckViolation] = []
    lint_checks: list[CheckViolation] = []
    compiled = load_compiled_rules(config)
    if strict and rule_name:
        names = {r.name for r in (*compiled.pattern_rules, *compiled.flow_rules, *compiled.policies)
                 if r.enabled}
        names.update(r.rule_name for r in (compiled.deadcode, compiled.duplicate) if r and r.enabled)
        if rule_name not in names:
            available = ", ".join(sorted(names)) or "(none)"
            raise ValueError(f"Unknown or disabled rule {rule_name!r}. Available rules: {available}")

    run_lint_engine = mode in (None, "lint", "all")
    run_policy_engine = mode in (None, "policy", "all")

    if run_lint_engine and (kind is None or kind in LINT_KINDS):
        lint_rules, _macros, deadcode_config = load_rules(compiled=compiled)
        duplicate_code_config = load_duplicate_code_config(compiled=compiled)
        selected_lint_rules = lint_rules
        if rule_name is not None:
            selected_lint_rules = [rule for rule in lint_rules if rule.name == rule_name]
        if kind is not None and kind not in ("deadcode", "duplicate-code"):
            selected_lint_rules = [rule for rule in selected_lint_rules if _lint_kind(rule) == kind]

        run_duplicates = (
            duplicate_code_config is not None
            and (kind is None or kind == "duplicate-code")
            and (rule_name is None or rule_name == duplicate_code_config.rule_name)
        )
        if not run_duplicates:
            duplicate_code_config = None

        lint_rule_filter = None
        if rule_name is not None:
            # Always pass an explicit filter, including for an unknown name.
            # Otherwise run_lint sees ``None`` and may execute configured
            # project-wide checks such as deadcode as a side effect.
            lint_rule_filter = rule_name
        elif kind == "deadcode":
            lint_rule_filter = "deadcode"
        elif kind == "duplicate-code" and duplicate_code_config is not None:
            lint_rule_filter = duplicate_code_config.rule_name
        lint_violations = run_lint(
            selected_lint_rules,
            paths,
            fix=fix,
            rule_filter=lint_rule_filter,
            deadcode_config=deadcode_config if kind in (None, "deadcode") else None,
            duplicate_code_config=duplicate_code_config,
            project_path=project_path,
            language=language,
            strict_files=strict,
            compiled_flows=(
                tuple(rule for rule in compiled.flow_rules
                      if rule_name is None or rule.name == rule_name)
                if kind in (None, "flow") else ()
            ),
        )
        lint_checks = _lint_violations_to_checks(
            lint_violations,
            {rule.name: rule for rule in lint_rules},
            deadcode_config,
            duplicate_code_config,
        )
        normalized.extend(lint_checks)

    if run_policy_engine and (kind is None or kind in POLICY_KINDS):
        # In combined mode the lint engine already processed every ``rules:``
        # entry, so the policy engine only handles ``policies:`` to avoid
        # reporting each rule twice; the ``rules:`` fallback is for a standalone
        # ``mode == "policy"`` run where lint did not run.
        if compiled.has_policies_section:
            policies = load_policies(compiled=compiled)
        elif mode == "policy" and compiled.has_rules_section:
            policies = load_policies(compiled=compiled)
        else:
            policies = []
        selected_policies = _filter_policies(
            policies,
            rule_name=rule_name,
            kind=kind,
            allowed_kinds=POLICY_KINDS,
        )
        if selected_policies:
            available_policy_flows = (
                compiled.flow_rules
                if mode == "policy" and not compiled.has_policies_section
                else compiled.policy_flow_rules
            )
            policy_flows = tuple(
                rule for rule in available_policy_flows
                if (rule_name is None or rule.name == rule_name)
                and kind in (None, "flow")
            )
            policy_violations = run_policy_checks(
                paths,
                selected_policies,
                language=language,
                project_path=project_path,
                compiled_flows=policy_flows,
                strict_files=strict,
            )
            policy_checks = _policy_violations_to_checks(policy_violations)
            normalized.extend(policy_checks)

    normalized.sort(key=lambda violation: (violation.file_path, violation.line, violation.col, violation.rule_name))
    return normalized
