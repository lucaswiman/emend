"""Flow rules in a project that mixes languages.

A flow rule is scoped to a language (or to files).  Its patterns are written
in that language's syntax and may not be valid in any other, so they must be
compiled only for the files the rule applies to: a TypeScript ``new $C($X)``
next to a Python rule must not cost the Python rule its findings.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from emend.checks import run_checks
from emend.checks.flow import (
    CompiledFlowConfig,
    FlowSink,
    FlowSource,
    evaluate_flow_config,
)

RULES = """\
rules:
  py-sqli:
    language: python
    flows-from: request.args.get($X)
    flows-to: cursor.execute($Q)
    message: tainted SQL
  ts-eval:
    language: typescript
    flows-from: req.body
    flows-to: new Function($X)
    message: tainted Function
"""


def _project(tmp_path: Path) -> tuple[Path, Path]:
    python = tmp_path / "app.py"
    python.write_text(
        "def handler(request):\n"
        "    name = request.args.get(\"name\")\n"
        "    cursor.execute(name)\n"
    )
    typescript = tmp_path / "web.ts"
    typescript.write_text(
        "function handler(req: any) {\n"
        "    const body = req.body;\n"
        "    const f = new Function(body);\n"
        "    return f;\n"
        "}\n"
    )
    return python, typescript


def _config() -> CompiledFlowConfig:
    return CompiledFlowConfig(
        sources=[
            FlowSource("request.args.get($X)", "py", rule_id="py"),
            FlowSource("req.body", "ts", rule_id="ts"),
        ],
        sinks=[
            FlowSink("cursor.execute($Q)", "py", "tainted SQL", rule_id="py",
                     languages=["python"]),
            # ``new`` is not Python: this pattern compiles for TypeScript only.
            FlowSink("new Function($X)", "ts", "tainted Function", rule_id="ts",
                     languages=["typescript"]),
        ],
    )


def test_language_scoped_flow_rules_each_report_in_a_mixed_project(tmp_path):
    python, typescript = _project(tmp_path)

    found = evaluate_flow_config(
        _config(), [str(python), str(typescript)],
        language=None, project_path=str(tmp_path),
    )

    assert [(Path(row.file_path).name, row.line, row.label) for row in found] == [
        ("app.py", 3, "py"),
        ("web.ts", 3, "ts"),
    ]


def test_run_checks_reports_both_languages_when_no_language_is_forced(tmp_path):
    python, typescript = _project(tmp_path)
    config = tmp_path / ".emend" / "rules.yaml"
    config.parent.mkdir()
    config.write_text(RULES)

    found = run_checks(
        [str(python), str(typescript)], config=str(config),
        language=None, project_path=str(tmp_path),
    )

    assert sorted((Path(row.file_path).name, row.line, row.rule_name) for row in found) == [
        ("app.py", 3, "py-sqli"),
        ("web.ts", 3, "ts-eval"),
    ]


def test_a_pattern_is_matched_only_in_the_files_of_its_own_rule(tmp_path):
    """Two rules share a sink spelling but are scoped to different files."""
    first = tmp_path / "first.py"
    second = tmp_path / "second.py"
    for path in (first, second):
        path.write_text("def f():\n    x = source()\n    sink(x)\n")
    config = CompiledFlowConfig(
        sources=[FlowSource("source()", "a", rule_id="a"),
                 FlowSource("source()", "b", rule_id="b")],
        sinks=[FlowSink("sink($X)", "a", "bad", rule_id="a", files=["first.py"]),
               FlowSink("sink($X)", "b", "bad", rule_id="b", files=["second.py"])],
    )

    found = evaluate_flow_config(
        config, [str(first), str(second)], language=None, project_path=str(tmp_path),
    )

    assert [(Path(row.file_path).name, row.label) for row in found] == [
        ("first.py", "a"), ("second.py", "b"),
    ]


def test_a_pattern_invalid_in_its_own_language_is_an_error(tmp_path):
    python, typescript = _project(tmp_path)
    config = CompiledFlowConfig(
        sources=[FlowSource("request.args.get($X)", "py", rule_id="py")],
        # Scoped to Python, yet not Python syntax.
        sinks=[FlowSink("new Function($X)", "py", "bad", rule_id="py",
                        languages=["python"])],
    )

    with pytest.raises(ValueError, match="could not be compiled"):
        evaluate_flow_config(
            config, [str(python), str(typescript)],
            language=None, project_path=str(tmp_path),
        )


def test_a_failed_flow_evaluation_is_reported_not_passed_off_as_clean(tmp_path, caplog):
    """``run_checks`` degrades when flow rules cannot be evaluated, but says so."""
    python, _typescript = _project(tmp_path)
    config = tmp_path / ".emend" / "rules.yaml"
    config.parent.mkdir()
    config.write_text(
        "rules:\n"
        "  broken:\n"
        "    language: python\n"
        "    flows-from: request.args.get($X)\n"
        "    flows-to: new Function($X)\n"
        "    message: tainted\n"
    )

    with caplog.at_level(logging.WARNING, logger="emend"):
        found = run_checks(
            [str(python)], config=str(config), language=None, project_path=str(tmp_path),
        )

    assert found == []
    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert any("new Function($X)" in record.getMessage() for record in warnings), (
        [record.getMessage() for record in caplog.records]
    )


def test_interprocedural_summaries_work_on_mixed_language_projects(tmp_path):
    """Reading lazy summary attributes on a mixed-language project with
    ``language=None`` compiles each rule's sink patterns only for its language."""
    from emend.trace import TraceConfig, TraceSink, TraceSource, run_interprocedural_trace

    python, typescript = _project(tmp_path)
    config = TraceConfig(
        labels=["py", "ts"],
        sources=[
            TraceSource(pattern="request.args.get($X)", label="py", rule_id="py"),
            TraceSource(pattern="req.query.$X", label="ts", rule_id="ts"),
        ],
        sinks=[
            TraceSink(pattern="cursor.execute($X)", label="py", message="py sqli",
                      rule_id="py", languages=["python"]),
            TraceSink(pattern="new Function($X)", label="ts", message="ts eval",
                      rule_id="ts", languages=["typescript"]),
        ],
    )
    # Scope each rule's sink to its language via CompiledFlowConfig / TraceConfig:
    result = run_interprocedural_trace(
        [str(python), str(typescript)], config, language=None, project_path=str(tmp_path),
    )
    # Accessing param_to_sink must not crash on mixed-language files.
    for summary in result.summaries.values():
        assert isinstance(summary.param_to_sink, dict)
        assert isinstance(summary.param_to_return, dict)
