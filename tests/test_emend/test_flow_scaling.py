"""Flow linking must not rescan every occurrence once per call site.

Whole-project traces hold millions of occurrence events.  A join that walks
all of them for each resolved call (or each container mutation) is quadratic
and never finishes on a real codebase, so these tests read the engine's work
counters (``PyFlowEngine.stats``) rather than timing anything: how often the
linking passes walked the whole event table and how many rows they read, how
many functions a control-path walker covered, and how often "can this
function return?" was asked.
"""

from pathlib import Path

import pytest

from emend.checks import flow
from emend.checks.flow import (
    CompiledFlowConfig,
    FlowSink,
    FlowSource,
    evaluate_flow_config,
)

CALL_SITES = 40


def _engines(monkeypatch: pytest.MonkeyPatch) -> list:
    """Collect the engines the evaluator builds, to read their counters."""
    built: list = []
    build = flow._build_rust_flow_engine

    def capture(*args, **kwargs):
        engine = build(*args, **kwargs)
        built.append(engine)
        return engine

    monkeypatch.setattr(flow, "_build_rust_flow_engine", capture)
    return built


def _config() -> CompiledFlowConfig:
    return CompiledFlowConfig(
        labels=["value"],
        sources=[FlowSource("source()", "value")],
        sinks=[FlowSink("sink($X)", "value", "tainted")],
    )


def test_cross_file_call_linking_scans_events_a_constant_number_of_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    engines = _engines(monkeypatch)
    stats = {}
    for call_sites in (CALL_SITES, 4 * CALL_SITES):
        root = tmp_path / f"sites_{call_sites}"
        root.mkdir()
        (root / "lib.py").write_text(
            "def helper(value):\n"
            "    sink(value)\n"
        )
        calls = "".join(f"    helper({index})\n" for index in range(call_sites))
        (root / "app.py").write_text(
            "from lib import helper\n"
            "def run():\n"
            f"{calls}"
            "    helper(source())\n"
        )

        violations = evaluate_flow_config(
            _config(),
            [str(root / "app.py"), str(root / "lib.py")],
            language="python",
            project_path=str(root),
        )

        assert [(violation.file_path, violation.line) for violation in violations] == [
            (str(root / "lib.py"), 2),
        ]
        stats[call_sites] = engines[-1].stats()

    few, many = stats[CALL_SITES], stats[4 * CALL_SITES]
    assert few["link_event_scans"] <= 4, (
        f"{few['link_event_scans']} full event scans for {CALL_SITES + 1} call sites"
    )
    assert many["link_event_scans"] == few["link_event_scans"], (
        "full event scans grew with the number of call sites"
    )
    # Four times the call sites is about four times the rows: reading sixteen
    # times as many means some step still looks at every row for each call.
    assert many["events"] > 3 * few["events"]
    assert many["link_event_reads"] <= 6 * few["link_event_reads"], (
        f"{few['link_event_reads']} -> {many['link_event_reads']} event rows read "
        f"for {few['events']} -> {many['events']} rows"
    )


def test_container_mutation_linking_scans_events_a_constant_number_of_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """Each append reaches every later read of the list, so the rows *read*
    are inherently quadratic in the appends to one list.  Walks of the whole
    table are not: there is a fixed number however many mutations there are."""
    engines = _engines(monkeypatch)
    stats = {}
    for mutations in (CALL_SITES, 4 * CALL_SITES):
        root = tmp_path / f"mutations_{mutations}"
        root.mkdir()
        appends = "".join(f"    items.append({index})\n" for index in range(mutations))
        (root / "app.py").write_text(
            "def run():\n"
            "    items = []\n"
            f"{appends}"
            "    items.append(source())\n"
            "    sink(items)\n"
        )

        violations = evaluate_flow_config(
            _config(),
            [str(root / "app.py")],
            language="python",
            project_path=str(root),
        )

        assert [violation.line for violation in violations] == [mutations + 4]
        stats[mutations] = engines[-1].stats()

    few, many = stats[CALL_SITES], stats[4 * CALL_SITES]
    assert 1 <= few["container_event_scans"] <= 4, (
        f"{few['container_event_scans']} full event scans for {CALL_SITES + 1} mutations"
    )
    assert many["container_event_scans"] == few["container_event_scans"], (
        "full event scans grew with the number of mutations"
    )


def test_control_path_walk_covers_only_functions_the_value_reaches(tmp_path, monkeypatch):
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

    engines = _engines(monkeypatch)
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
    # The value never leaves ``handler``; the chain it calls is not walked.
    assert engines[-1].stats()["walker_function_counts"] == [1]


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


def test_returns_normally_memoizes_diamond_call_graphs(tmp_path, monkeypatch):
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

    engines = _engines(monkeypatch)
    config = CompiledFlowConfig(
        sources=[FlowSource("source()", "value")],
        sinks=[FlowSink("sink($X)", "value", "unsafe")],
        sanitizers=[FlowSanitizer("clean($X)", "value")],
    )
    found = evaluate_flow_config(
        config, [str(path)], interprocedural=True, project_path=str(tmp_path))
    assert found == []
    # Without memoization on recursive calls, a depth-18 diamond visits 2^19 nodes.
    calls = engines[-1].stats()["returns_normally_calls"]
    assert 0 < calls < depth * 4
