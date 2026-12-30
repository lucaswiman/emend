"""MCP checks tool."""

from __future__ import annotations

import json
import os
from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field, StrictBool

from emend.mcp.dispatch import mcp_app, source_files


class CheckScope:
    """Resolve input files and the project once, including for a syntax-only check."""

    def __init__(self, paths, language=None):
        from emend.checks.rules_config import DEFAULT_RULES_PATH
        from emend.project_config import find_project_root

        self.language = language
        self.files = source_files(paths, language=language)
        # Rule globs are relative to the checkout even for one explicit file.
        base = os.path.commonpath([f.resolve().parent for f in self.files])
        self.project = find_project_root(base, markers=(str(DEFAULT_RULES_PATH),))
        self.rules = self.project / DEFAULT_RULES_PATH

    def run(self, *, config=None, rule=None, kind=None, mode=None, fix=False):
        from emend.checks import run_checks

        return run_checks(
            [str(f) for f in self.files], config=str(self.rules) if config is None else config,
            rule_name=rule, kind=kind, mode=mode, fix=fix, language=self.language,
            project_path=str(self.project), strict=True,
        )


@mcp_app.action(structured_output=True)
def check(
    paths: Annotated[list[str] | None, Field(description="File or directory scope(s) to check.")] = None,
    config: Annotated[str | None, Field(description="Rules config path. Defaults to .emend/rules.yaml.")] = None,
    rule: Annotated[str | None, Field(description="One enabled rule or policy matching the selected filters.")] = None,
    kind: Annotated[str | None, Field(description="One of match, flow, deadcode, duplicate-code, structural, type, datalog, custom, sequence.")] = None,
    mode: Annotated[str | None, Field(description="Use lint for match or duplicate-code, policy for structural, type, datalog, custom or sequence. Both support flow and deadcode. Omit for all.")] = None,
    fix: Annotated[StrictBool, Field(description="Apply auto-fixes for match rules when available.")] = False,
    language: Annotated[str | None, Field(description="Restrict source language; omitted searches all supported languages.")] = None,
) -> str:
    """Run unified project rules from ``rules.yaml``.

    Routes through the single checks engine. Use mode='lint' to restrict to
    pattern/flow/deadcode rules, mode='policy' for structural/type/datalog/
    custom/sequence policies, or omit mode for all rules.
    """
    try:
        violations = CheckScope(paths, language).run(
            config=config, rule=rule, kind=kind, mode=mode, fix=fix,
        )
    except FileNotFoundError as e:
        return json.dumps({"error": str(e)})
    except (OSError, ValueError) as error:
        raise ToolError(str(error)) from error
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
