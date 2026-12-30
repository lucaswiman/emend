"""MCP checks tool."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated

from pydantic import Field

from emend.mcp.dispatch import mcp_app


def collect_checks(paths, *, config=None, rule=None, kind=None, mode=None, fix=False,
                   language=None, strict=False):
    """Resolve the source scope once and return typed violations to both frontends."""
    from emend.checks import run_checks
    from emend.checks.rules_config import DEFAULT_RULES_PATH
    from emend.cli_base import resolve_file_scopes
    from emend.language_registry import is_source_file
    from emend.project_config import find_project_root

    paths = paths or ["."]
    resolved, _ = resolve_file_scopes(paths, language=language)
    if strict and (not resolved or any(not f.is_file() or not is_source_file(f) for f in resolved)):
        raise ValueError("Choose an existing source file or a scope containing supported source files.")
    # Rule globs are relative to the checkout, independent of how narrowly
    # this invocation selects files within it.
    base = os.path.commonpath([f.resolve().parent for f in resolved]) if resolved else Path.cwd()
    project = find_project_root(base, markers=(str(DEFAULT_RULES_PATH),))
    if config is None:
        config = project / DEFAULT_RULES_PATH
    return run_checks(
        [str(f) for f in resolved], config=config, rule_name=rule, kind=kind, mode=mode, fix=fix,
        language=language, project_path=str(project), require_rule=strict,
    )


@mcp_app.tool()
def check(
    paths: Annotated[list[str] | None, Field(description="File or directory scope(s) to check.")] = None,
    config: Annotated[str | None, Field(description="Rules config path. Defaults to .emend/rules.yaml.")] = None,
    rule: Annotated[str | None, Field(description="Run only one named rule.")] = None,
    kind: Annotated[str | None, Field(description="Restrict to one rule kind: match, flow, deadcode, type.")] = None,
    mode: Annotated[str | None, Field(description="Engine mode: 'lint' (pattern/flow/deadcode), 'policy' (structural/type/datalog/custom/sequence), or None for all.")] = None,
    fix: Annotated[bool, Field(description="Apply auto-fixes for match rules when available.")] = False,
    language: Annotated[str | None, Field(description="Restrict source language; omitted searches all supported languages.")] = None,
) -> str:
    """Run unified project rules from ``rules.yaml``.

    Routes through the single checks engine. Use mode='lint' to restrict to
    pattern/flow/deadcode rules, mode='policy' for structural/type/datalog/
    custom/sequence policies, or omit mode for all rules.
    """
    try:
        violations = collect_checks(
            paths, config=config, rule=rule, kind=kind, mode=mode, fix=fix, language=language,
        )
    except FileNotFoundError as e:
        return json.dumps({"error": str(e)})
    return json.dumps([
        {
            "rule": violation.rule_name,
            "kind": violation.kind,
            "severity": violation.severity,
            "message": violation.message,
            "file": violation.file_path,
            "line": violation.line,
            "col": violation.col,
            "witness": violation.witness or [],
        }
        for violation in violations
    ], indent=2)
