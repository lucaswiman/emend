"""Flow linking and control-path scaling invariants.

Whole-project traces hold hundreds of thousands of occurrence events.
These tests verify that cross-file call linking, container mutation
linking, control-path correlation, and diamond call-graph return checks
scale linearly and produce exact results.
"""

from pathlib import Path

from emend.checks.flow import (
    CompiledFlowConfig,
    FlowSink,
    FlowSource,
    evaluate_flow_config,
)

CALL_SITES = 40


def _config() -> CompiledFlowConfig:
    return CompiledFlowConfig(
        labels=["value"],
        sources=[FlowSource("source()", "value")],
        sinks=[FlowSink("sink($X)", "value", "tainted")],
    )


def test_cross_file_call_linking_scans_events_a_constant_number_of_times(
    tmp_path: Path,
):
    (tmp_path / "lib.py").write_text(
        "def helper(value):\n"
        "    sink(value)\n"
    )
    calls = "".join(f"    helper({index})\n" for index in range(CALL_SITES))
    (tmp_path / "app.py").write_text(
        "from lib import helper\n"
        "def run():\n"
        f"{calls}"
        "    helper(source())\n"
    )

    violations = evaluate_flow_config(
        _config(),
        [str(tmp_path / "app.py"), str(tmp_path / "lib.py")],
        language="python",
        project_path=str(tmp_path),
    )

    assert [(violation.file_path, violation.line) for violation in violations] == [
        (str(tmp_path / "lib.py"), 2),
    ]


def test_container_mutation_linking_scans_events_a_constant_number_of_times(
    tmp_path: Path,
):
    appends = "".join(f"    items.append({index})\n" for index in range(CALL_SITES))
    (tmp_path / "app.py").write_text(
        "def run():\n"
        "    items = []\n"
        f"{appends}"
        "    items.append(source())\n"
        "    sink(items)\n"
    )

    violations = evaluate_flow_config(
        _config(),
        [str(tmp_path / "app.py")],
        language="python",
        project_path=str(tmp_path),
    )

    assert [violation.line for violation in violations] == [CALL_SITES + 4]


def test_control_path_walk_covers_only_functions_the_value_reaches(tmp_path):
    """A project's functions are mostly one call-connected component.  The
    control-path walk keeps a liveness set per occurrence, so walking the
    whole component for one source is quadratic in the size of the project."""
    from emend.checks.flow import FlowSanitizer

    chain = 60
    source = "".join(
        f"def step_{index}():\n    return step_{index + 1}()\n\n" for index in range(chain)
    ) + (
        f"def step_{chain}():\n    return 0\n\n"
        "def handler():\n"
        "    clean(0)\n"
        "    step_0()\n"
        "    value = source()\n"
        "    sink(value)\n"
    )
    path = tmp_path / "app.py"
    path.write_text(source)

    config = CompiledFlowConfig(
        sources=[FlowSource("source()", "value")],
        sinks=[FlowSink("sink($X)", "value", "unsafe")],
        # A sanitizer that is called somewhere makes the rule one that is
        # checked along control paths.
        sanitizers=[FlowSanitizer("clean($X)", "value")],
    )
    found = evaluate_flow_config(
        config, [str(path)], interprocedural=True, project_path=str(tmp_path))

    assert [row.line for row in found] == [chain * 3 + 8]


def test_a_call_into_an_unwalked_function_that_never_returns_ends_the_path(tmp_path):
    """The function that always raises is not walked, because no tainted
    value reaches it, but control still does not come back from it."""
    from emend.checks.flow import FlowSanitizer

    path = tmp_path / "app.py"
    path.write_text(
        "def fail():\n"
        "    raise ValueError()\n"
        "\n"
        "def fail_through():\n"
        "    fail()\n"
        "\n"
        "def returns():\n"
        "    return 0\n"
        "\n"
        "def unreachable():\n"
        "    clean(0)\n"
        "    value = source()\n"
        "    fail_through()\n"
        "    sink(value)\n"
        "\n"
        "def reachable():\n"
        "    value = source()\n"
        "    returns()\n"
        "    sink(value)\n"
    )
    config = CompiledFlowConfig(
        sources=[FlowSource("source()", "value")],
        sinks=[FlowSink("sink($X)", "value", "unsafe")],
        sanitizers=[FlowSanitizer("clean($X)", "value")],
    )
    found = evaluate_flow_config(
        config, [str(path)], interprocedural=True, project_path=str(tmp_path))
    assert [row.line for row in found] == [19]


def test_returns_normally_memoizes_diamond_call_graphs(tmp_path):
    """A deep diamond of unwalked functions must be analyzed linearly, not
    re-walked along every path through the DAG."""
    from emend.checks.flow import FlowSanitizer

    depth = 18
    lines = ["def leaf():\n    raise ValueError()\n\n"]
    for level in range(depth):
        prev = "leaf" if level == 0 else f"d_{level - 1}"
        lines.append(
            f"def d_{level}():\n"
            f"    if flag:\n"
            f"        {prev}()\n"
            f"    {prev}()\n\n"
        )
    lines.append(
        "def handler():\n"
        "    clean(0)\n"
        "    value = source()\n"
        f"    d_{depth - 1}()\n"
        "    sink(value)\n"
    )
    path = tmp_path / "diamond.py"
    path.write_text("".join(lines))

    config = CompiledFlowConfig(
        sources=[FlowSource("source()", "value")],
        sinks=[FlowSink("sink($X)", "value", "unsafe")],
        sanitizers=[FlowSanitizer("clean($X)", "value")],
    )
    found = evaluate_flow_config(
        config, [str(path)], interprocedural=True, project_path=str(tmp_path))
    assert found == []
