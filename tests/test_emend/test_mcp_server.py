"""Tests for the MCP server mode."""

import json
import subprocess
import sys
from unittest.mock import Mock

import pytest

# Skip the entire module if the mcp package isn't usable (e.g. on Python
# 3.14t where Pydantic has compatibility issues with the mcp SDK).
try:
    from emend.mcp import (
        mcp_app,
        dump_schema,
        configure_profile,
        search,
        transform,
        references,
        analyze,
        trace_analysis,
        check_duplicates,
        check,
        facts_query,
        mappings,
        grammar_and_cookbook,
    )
except Exception:
    pytest.skip("mcp SDK not usable in this environment", allow_module_level=True)


@pytest.fixture(autouse=True)
def _core_profile():
    configure_profile(profile="core")
    yield
    configure_profile(profile="core")


def test_all_tools_registered_core():
    tool_names = {t.name for t in mcp_app._tool_manager.list_tools()}
    assert tool_names == {
        "search",
        "transform",
        "references",
        "analyze",
        "check",
        "facts_query",
        "grammar_and_cookbook",
    }


def test_check_duplicates_preserves_involves_file_scope(monkeypatch):
    import emend.duplicate

    captured = {}

    def fake_query_duplicates(**kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(emend.duplicate, "query_duplicates", fake_query_duplicates)

    assert json.loads(check_duplicates("changed.py", project="repo")) == []
    assert captured["project_path"] == "repo"
    assert captured["involves_file"] == "changed.py"
    assert captured["file_scope"] is None


def test_expert_profile_includes_mappings_and_facts_query():
    configure_profile(profile="expert")
    tool_names = {t.name for t in mcp_app._tool_manager.list_tools()}
    assert "mappings" in tool_names
    assert "facts_query" in tool_names


def test_dump_schema():
    """dump_schema() returns valid JSON with all tools and their inputSchema."""
    result = dump_schema()
    data = json.loads(result)
    assert "tools" in data
    tool_names = {t["name"] for t in data["tools"]}
    assert tool_names == {
        "search",
        "transform",
        "references",
        "analyze",
        "check",
        "facts_query",
        "grammar_and_cookbook",
    }
    for tool in data["tools"]:
        assert "description" in tool
        assert "inputSchema" in tool
        assert tool["inputSchema"]["type"] == "object"


def test_dump_schema_no_anyof_null():
    """Schema compression should collapse anyOf-with-null into plain type."""
    result = dump_schema()
    data = json.loads(result)
    for tool in data["tools"]:
        props = tool["inputSchema"].get("properties", {})
        for param_name, param_schema in props.items():
            if "anyOf" in param_schema:
                entries = param_schema["anyOf"]
                null_entries = [e for e in entries if isinstance(e, dict) and e.get("type") == "null"]
                assert not null_entries, (
                    f"Tool {tool['name']}, param {param_name}: anyOf still has null branch"
                )


def test_dump_schema_no_title_keys():
    """Schema compression should strip all title keys."""
    result = dump_schema()
    data = json.loads(result)

    def _check_no_title(obj, path=""):
        if isinstance(obj, dict):
            assert "title" not in obj, f"Found 'title' key at {path}"
            for k, v in obj.items():
                _check_no_title(v, f"{path}.{k}")
        elif isinstance(obj, list):
            for i, item in enumerate(obj):
                _check_no_title(item, f"{path}[{i}]")

    _check_no_title(data)


def test_search_code_pattern(tmp_path):
    p = tmp_path / "example.py"
    p.write_text("print('hello')\nprint('world')\n")

    result = search(mode="code", query="print($X)", files=[str(p)], output="json")
    data = json.loads(result)
    assert data["count"] == 2
    assert len(data["matches"]) == 2


def test_search_symbol_lookup(tmp_path):
    p = tmp_path / "example.py"
    p.write_text("def greet(name: str) -> str:\n    return f'Hello, {name}'\n")

    result = search(mode="symbol", query=f"{p}::greet", output="code")
    assert "def greet" in result


@pytest.mark.parametrize("output", ["code", "code::dedent", "location", "selector", "count", "json"])
def test_pattern_search_output(tmp_path, output, capsys):
    p = tmp_path / "example.py"
    p.write_text("def greet():\n    print('hello')\n")
    result = search(query="print($X)", files=[str(p)], output=output)
    assert capsys.readouterr().out == ""
    if output.startswith("code"):
        assert "print('hello')" in result
    elif output == "selector":
        assert result.strip() == f"{p}::greet"
    elif output == "location":
        assert result.strip() == f"{p}:2"
    elif output == "count":
        assert result == "1"
    else:
        assert json.loads(result)["count"] == 1


@pytest.mark.parametrize("scope", ["file", "directory", "glob"])
@pytest.mark.parametrize("mode", ["lint", "policy"])
def test_check_discovers_all_languages(tmp_path, scope, mode):
    files = []
    for ext in ("py", "ts", "rs"):
        p = tmp_path / f"example.{ext}"
        p.write_text("fn greet() { bad(1); }" if ext == "rs" else "bad(1)\n")
        files.append(str(p))
    config = tmp_path / "rules.yaml"
    config.write_text("rules:\n  no-bad:\n    find: bad($X)\n    message: bad call\n")
    paths = files if scope == "file" else [str(tmp_path / "*.*") if scope == "glob" else str(tmp_path)]
    assert {v["file"] for v in json.loads(check(paths=paths, config=str(config), mode=mode))} == set(files)
    assert {v["file"] for v in json.loads(check(paths=[str(tmp_path)], config=str(config), mode=mode, language="rust"))} == {files[-1]}


@pytest.mark.parametrize("mode", ["lint", "policy"])
def test_check_mixed_language_flows(tmp_path, mode):
    import yaml

    sources = {
        "py": ("python", "def run():\n    x = source()\n    sink(x)\n"),
        "tsx": ("typescript", "function run() { const tag = <div/>; const x = source(); sink(x); }"),
        "rs": ("rust", "fn run() { let x = source(); sink(x); }"),
    }
    for ext, (_, source) in sources.items():
        (tmp_path / f"example.{ext}").write_text(source)
    config = tmp_path / "rules.yaml"
    config.write_text(yaml.safe_dump({"rules": {
        language: {"language": language, "flows-from": "source()", "flows-to": "sink($X)"}
        for language, _ in sources.values()
    }}))
    violations = json.loads(check(paths=[str(tmp_path)], config=str(config), mode=mode))
    assert {(v["rule"], v["file"]) for v in violations} == {
        (language, str(tmp_path / f"example.{ext}")) for ext, (language, _) in sources.items()
    }


@pytest.mark.parametrize("scope", ["directory", "glob"])
def test_search_summary_preserves_project_hierarchy(tmp_path, scope):
    (tmp_path / "pyproject.toml").touch()
    package = tmp_path / "pkg"
    package.mkdir()
    p = package / "example.py"
    p.write_text("class Greeter:\n    def greet(self):\n        pass\n")
    targets = {
        "directory": tmp_path,
        "glob": tmp_path / "**/*.py",
    }

    result = search(mode="summary", files=[str(targets[scope])], output="summary")

    assert "class Greeter" in result
    assert "  def greet" in result


def test_mcp_impact_routes_output_mode(monkeypatch):
    from importlib import import_module
    from emend.transform.impact import ImpactResult

    analyze_module = import_module("emend.mcp.analyze")
    monkeypatch.setattr(
        analyze_module,
        "find_impact",
        lambda **_kwargs: ImpactResult([], [], ["test_a.py::test_changed"], []),
    )

    assert json.loads(analyze_module.impact(selector="a.py::changed", output="tests")) == {
        "impacted_tests": ["test_a.py::test_changed"]
    }


def test_search_summary_empty_glob_returns_empty(tmp_path):
    assert search(
        mode="summary", files=[str(tmp_path / "*.py")], output="summary",
    ) == ""


def test_transform_replace_dry_run(tmp_path):
    p = tmp_path / "example.py"
    p.write_text("print('hello')\n")

    result = transform(
        operation="replace",
        pattern="print($X)",
        replacement="log($X)",
        path=str(p),
        apply=False,
    )
    assert "dry-run" in result.lower()
    assert "print('hello')" in p.read_text()
    with pytest.raises(ValueError, match="requires a type oracle"):
        transform(operation="replace", pattern="print($X:type[int])",
                  replacement="log($X)", path=str(p), apply=True)
    assert p.read_text() == "print('hello')\n"


@pytest.mark.parametrize("filename,source", [
    ("client.py", "def run(n):\n    return old(1, n) + old(n + 1, 2)\n"),
    ("client.ts", "function run(n: number) { return old(1, n) + old(n + 1, 2); }\n"),
    ("client.rs", "fn run(n: i64) -> i64 { old(1, n) + old(n + 1, 2) }\n"),
])
def test_focused_structural_edits_and_undo(tmp_path, filename, source):
    from emend.mcp.file import file_server

    target = tmp_path / filename
    target.write_text(source)
    checks = []
    app = file_server(target, lambda: checks.append(1) or "ok")
    tools = {t.name: t.fn for t in app._tool_manager.list_tools()}
    assert set(tools) == {"read", "edit", "write", "undo", "rewrite"}
    assert "2 × old($A, $B)" in tools["read"]()
    assert source in tools["read"]()
    plain = file_server(target, lambda: "", assist=False)
    raw = {t.name: t.fn for t in plain._tool_manager.list_tools()}
    assert set(raw) == set(tools) - {"rewrite"}
    assert raw["read"]() == source
    assert "No matches" in tools["rewrite"]("missing($X)", "other($X)")
    assert not checks
    assert tools["rewrite"]("old($X, $Y)", "new_api($Y, $X)") == "Rewrote 2 sites.\nok"
    assert "new_api(n, 1) + new_api(2, n + 1)" in target.read_text()
    assert checks == [1]
    tools["undo"]()
    assert target.read_text() == source
    tools["edit"]("old", "other")
    assert "other" not in target.read_text()
    updated = source.replace("old", "newer")
    assert "ok" in tools["write"](updated) and target.read_text() == updated
    assert checks == [1, 1]


def test_focused_edits_respect_the_workspace_limit_before_publication(tmp_path):
    from emend.mcp.file import file_server
    target = tmp_path / "file.py"
    source = "old(0)\nold(0)\n"
    target.write_text(source)
    app = file_server(target, lambda: pytest.fail("oversize edit was applied"), max_bytes=20)
    tools = {t.name: t.fn for t in app._tool_manager.list_tools()}
    assert "limit" in tools["write"]("α" * 11)
    assert "limit" in tools["edit"]("old", "a_very_long_name", True)
    assert "limit" in tools["rewrite"]("old($X)", "a_very_long_name($X)")
    assert target.read_text() == source
    assert "No matching edit" in tools["undo"]()


@pytest.mark.parametrize("value", ["def greet(name): return 10", ""])
def test_edit_without_component_returns_actionable_error(tmp_path, value):
    path = tmp_path / "sample.py"
    original = "def greet(name): return name\n"
    path.write_text(original)
    reply = transform(operation="edit", selector=f"{path}::greet",
                      value=value, apply=True)
    assert "[body]" in json.loads(reply)["error"]
    assert path.read_text() == original


def test_paired_goal_retrieval_uses_lean_and_shares_common_premises(monkeypatch):
    from types import SimpleNamespace
    from emend.mcp import proof

    context = {"X": "Type", "Y": "Type", "p": "A Y", "f": "X → Y", "h": "Continuous f"}
    def state(*goals):
        return dict(phase="initial", line=1, column=10,
                    goals=[dict(goal=g, hypotheses=context) for g in goals])
    original = state("B X ∧ C X")
    split = state("B X", "C X")
    monkeypatch.setattr(proof, "initial_proof_state", lambda sel: original)
    def verify(sel, script):
        assert script == "by constructor"
        return SimpleNamespace(details={"proof_state": split})
    monkeypatch.setattr(proof, "verify_component_edit", verify)
    assert proof.opening_state(None) == split
    catalog = [dict(name="Lib.trans", head="B", needs=["A", "Continuous"], type="demo",
                    transfer={"needs": [[1], [2]], "target": 0}),
               dict(name="Lib.finish", head="C", needs=["B"], type="demo", unary=True)]
    text = proof.recommendations(split, catalog)
    assert text.count("p : A Y") == 1
    assert "⊢ B X" in text and "⊢ C X" in text
    split["goals"][1]["values"] = {"p": "different"}
    assert proof.recommendations(split, catalog).count("p : A Y") == 2
    assert text.count("Lib.trans") == 1 and "Lib.finish" in text
    assert "B X using f" in text and "C X via" in text
    monkeypatch.setattr(proof, "verify_component_edit", lambda *args: SimpleNamespace(details={}))
    assert proof.opening_state(None) == original


def test_rejected_proof_keeps_full_context_on_demand(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from emend.mcp import proof

    path = tmp_path / "Test.lean"
    path.write_text("theorem trial : True := by sorry\n")
    state = dict(phase="after", goals=[dict(goal="B X", hypotheses={"p": "A X"})])
    catalog = [dict(name="Lib.finish", head="B", needs=["A"], type="A X → B X", unary=True)]
    error = dict(severity="error", line=3, column=2, message="wrong term")
    report = SimpleNamespace(verified=False, details={"proof_state": state}, diagnostics=[error, error])
    monkeypatch.setattr(proof, "verify_component_edit", lambda *a, **kw: report)
    monkeypatch.setattr(proof, "opening_state", lambda *a: pytest.fail("lost live proof state"))
    app = proof.proof_server(f"{path}::trial[proof]", catalog, attempts=3)
    tools = {t.name: t.fn for t in app._tool_manager.list_tools()}
    result = tools["prove"]("by skip")
    assert "2 attempts left" in result and result.count("3:2 wrong term") == 1
    assert "⊢ B X" in result and "p : A X" not in result and "Lib.finish" not in result
    assert "Lib.finish" in tools["goals"]() and "p : A X" in tools["goals"]()
    error["message"] = "unsolved goals\n⊢ B X"
    assert tools["prove"]("by skip").count("⊢ B X") == 1
    assert "Possible premises" not in proof.recommendations(state, [])
    report.verified = True
    report.details = {"axioms": ["sorryAx"]}
    assert "Rejected" in tools["prove"]("by sorry")
    assert "No submissions" in tools["prove"]("by trivial")


def test_proof_feedback_caps_diagnostics_and_preserves_the_live_goal(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from emend.mcp import proof

    state = dict(phase="before", goals=[dict(goal="False", hypotheses={})])
    error = dict(severity="error", line=4, column=2, message="term has type False" + "x" * 2400)
    report = SimpleNamespace(verified=False, details={"proof_state": state}, diagnostics=[error])
    monkeypatch.setattr(proof, "verify_component_edit", lambda *a, **kw: report)
    app = proof.proof_server(f"{tmp_path}/Test.lean::trial[proof]", [], attempts=1)
    prove = app._tool_manager.get_tool("prove").fn
    assert "nonempty" in prove(" ")
    result = prove("by exact h")
    assert len(result) < 1300 and result.endswith("…\n⊢ False")
    assert "0 attempts left" in result


def test_lean_proof_timeout_charges_one_attempt_but_infrastructure_errors_propagate(tmp_path, monkeypatch):
    from emend.language_plugins import VerificationError
    from emend.mcp import proof

    app = proof.proof_server(f"{tmp_path}/Test.lean::trial[proof]", [], attempts=2)
    prove = app._tool_manager.get_tool("prove").fn
    def timeout(*a, **kw):
        raise VerificationError("timed out") from subprocess.TimeoutExpired("lean", 45)
    monkeypatch.setattr(proof, "verify_component_edit", timeout)
    result = prove("by exact?")
    assert "timed out" in result and "1 attempt" in result and "VERIFIED" not in result
    monkeypatch.setattr(proof, "verify_component_edit", Mock(side_effect=VerificationError("missing Lean")))
    with pytest.raises(VerificationError, match="missing Lean"):
        prove("by trivial")


def test_proof_signature_budget_and_exact_lookup(tmp_path, monkeypatch):
    from emend.mcp import proof

    path = tmp_path / "Test.lean"
    path.write_text("theorem trial : True := by sorry\n")
    catalog = [{"name": f"Lib.name{i}", "type": "True"} for i in range(20)]
    app = proof.proof_server(f"{path}::trial[proof]", catalog, inspect=True)
    inspect = app._tool_manager.get_tool("signatures")
    schema = inspect.parameters["properties"]["names"]
    assert schema["minItems"] == 1 and schema["maxItems"] == 8
    monkeypatch.setattr(proof, "library_index", lambda p: pytest.fail("exact hit needs no library scan"))
    assert app._tool_manager.get_tool("lookup").fn("Lib.name1") == "Lib.name1 : True"
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=AssertionError("unvalidated command")))
    assert "without expressions" in inspect.fn(["Nat.zero\n#eval 42"])
    output = json.dumps({"severity": "information", "pos": {"line": 2}, "data": "Nat.zero : Nat"})
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=output))
    monkeypatch.setattr(subprocess, "run", run)
    assert inspect.fn(["Nat.zero"] * 7) == "Nat.zero : Nat"
    assert run.call_count == 1
    plain = proof.proof_server(f"{path}::trial[proof]", catalog, assist=False)
    assert plain._tool_manager.get_tool("lookup").fn("Lib.name").count(" : True") == 6


def test_proof_inspection_only_returns_requested_identifiers(tmp_path, monkeypatch):
    from emend.mcp.proof import check_names
    path = tmp_path / "Test.lean"
    path.write_text("theorem trial : True := by sorry\n")
    with pytest.raises(ValueError):
        check_names(path, ["Nat.zero\n#eval 42"])
    with pytest.raises(ValueError):
        check_names(path, ["Nat.zero"] * 9)

    def compiler(command, *, input, **kwargs):
        assert input.endswith("#check Nat.zero\n#check missing\n")
        return subprocess.CompletedProcess(command, 1, stdout="\n".join(
            json.dumps({"pos": {"line": i}, "severity": severity, "data": msg})
            for i, severity, msg in [(1, "warning", "sorry"), (2, "information", "Nat.zero : Nat"),
                                     (3, "error", "Unknown identifier")]))

    monkeypatch.setattr(subprocess, "run", compiler)
    reply = check_names(path, ["Nat.zero", "missing"])
    assert "sorry" not in reply and "Nat.zero : Nat" in reply and "Unknown identifier" in reply


def test_library_is_lazily_indexed_and_validates_compiler_names(tmp_path, monkeypatch):
    from emend.mcp import proof
    path = tmp_path / "Test.lean"
    path.write_text("theorem trial : True := by sorry\n")
    calls = []

    def compiler(command, *, input, **kwargs):
        calls.append(command)
        assert command[-1] == "--library" and input == path.read_bytes()
        rows = [("Set.push", ["Injective", "Set.image"]), ("Foo.injective_image", ["Embedding"]),
                ("Foo.injective_image\n#eval 0", []), ("Baz.image", [])]
        return subprocess.CompletedProcess(command, 0, stdout=b"\n".join(json.dumps(r).encode() for r in rows))

    monkeypatch.setattr(subprocess, "run", compiler)
    monkeypatch.setattr(proof, "check_names", lambda p, names: " ".join(names))

    def tools(assist):
        app = proof.proof_server(f"{path}::trial[proof]", [], assist=assist, inspect=True)
        return {t.name: t.fn for t in app._tool_manager.list_tools()}

    assert "No matching" in tools(False)["lookup"]("Injective image")
    lookup = tools(True)["lookup"]
    assert "short name" in lookup("")
    assert not calls
    assert lookup("Injective image") == "Foo.injective_image Set.push"
    assert "No matching" in lookup("unrelated")
    assert len(calls) == 1


def test_transform_edit_apply(tmp_path):
    p = tmp_path / "example.py"
    p.write_text("def greet(name: str) -> str:\n    return f'Hello, {name}'\n")

    transform(
        operation="edit",
        selector=f"{p}::greet[returns]",
        value="str | None",
        apply=True,
    )
    assert "str | None" in p.read_text()


@pytest.mark.parametrize(
    ("transport", "expected"),
    [
        ("stdio", {"transport": "stdio"}),
        ("sse", {"transport": "sse", "port": 8765}),
    ],
)
def test_run_server_starts_v2_transport(monkeypatch, transport, expected):
    import emend.mcp.dispatch as dispatch

    run = Mock()
    monkeypatch.setattr(dispatch.mcp_app, "run", run)

    dispatch.run_server(transport=transport, port=8765)

    run.assert_called_once_with(**expected)


def test_references_refs_mode(tmp_path):
    (tmp_path / ".emend").mkdir()
    p = tmp_path / "example.py"
    p.write_text("def greet():\n    pass\n\ngreet()\n")

    result = references(kind="all", selector=f"{p}::greet", project=str(tmp_path))
    data = json.loads(result)
    assert len(data) >= 2


def test_references_calls_mode(tmp_path):
    (tmp_path / ".emend").mkdir()
    p = tmp_path / "example.py"
    p.write_text("def greet():\n    pass\n\ndef caller():\n    greet()\n")

    result = references(kind="calls", selector=f"{p}::greet", project=str(tmp_path))
    data = json.loads(result)
    assert isinstance(data, list)


def test_analyze_graph_mode(tmp_path):
    (tmp_path / ".emend").mkdir()
    p = tmp_path / "example.py"
    p.write_text("def foo():\n    bar()\n\ndef bar():\n    pass\n")

    result = analyze(mode="graph", file_path=str(p), format="json", project=str(tmp_path))
    data = json.loads(result)
    assert isinstance(data, dict)


def test_analyze_deadcode_mode(tmp_path):
    (tmp_path / ".emend").mkdir()
    p = tmp_path / "example.py"
    p.write_text("def used():\n    pass\n")

    result = analyze(
        mode="deadcode",
        path=str(tmp_path),
        no_last_reference=True,
    )
    data = json.loads(result)
    assert isinstance(data, list)


def test_deadcode_config_can_disable_new_defaults(tmp_path):
    from emend.mcp.analyze import deadcode

    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        "[project]\nname = 'sample'\nversion = '0'\n"
    )
    (project / "orphan.py").write_text(
        "def _private_unused():\n    return 1\n"
    )
    config = project / "rules.yaml"
    config.write_text(
        "deadcode:\n"
        "  enabled: true\n"
        "  include-private: false\n"
        "  unused-modules: false\n"
    )

    data = json.loads(deadcode(
        path=str(project),
        config=str(config),
        no_last_reference=True,
    ))
    assert data == []


@pytest.fixture
def trace_target(tmp_path):
    p = tmp_path / "example.py"
    p.write_text(
        "def run_query(cursor, query):\n"
        "    cursor.execute(query)\n"
        "\n"
        "def handle_request(request, cursor):\n"
        "    name = request.args.get('name')\n"
        "    run_query(cursor, name)\n"
    )
    return p


@pytest.mark.parametrize(
    "invoke",
    [
        pytest.param(lambda path, **kwargs: trace_analysis(path=path, **kwargs), id="focused"),
        pytest.param(
            lambda path, **kwargs: analyze(mode="trace", path=path, **kwargs),
            id="unified",
        ),
    ],
)
def test_trace_adapters_interprocedural_include_engine(trace_target, invoke):
    result = invoke(
        str(trace_target),
        from_pattern="request.args.get($X)",
        to_pattern="cursor.execute($Q)",
        interprocedural=True,
    )
    data = json.loads(result)

    assert data["violations"]
    assert all(v["engine"] == "occurrence" for v in data["violations"])


def test_check_unified_rules(tmp_path):
    config_dir = tmp_path / ".emend"
    config_dir.mkdir()
    (config_dir / "rules.yaml").write_text(
        "rules:\n"
        "  no-print:\n"
        "    match: \"print($X)\"\n"
        "    message: \"Use logging\"\n"
    )
    p = tmp_path / "example.py"
    p.write_text("print('x')\n")

    result = check(paths=[str(tmp_path)], config=str(config_dir / "rules.yaml"))
    data = json.loads(result)
    assert data[0]["rule"] == "no-print"


def test_check_missing_rules_returns_json_error(monkeypatch, tmp_path):
    # No .emend/rules.yaml exists: the tool must return a clean JSON error
    # instead of letting FileNotFoundError propagate to the MCP client.
    monkeypatch.chdir(tmp_path)
    p = tmp_path / "example.py"
    p.write_text("print('x')\n")

    result = check(paths=[str(tmp_path)], config=None)
    data = json.loads(result)
    assert isinstance(data, dict)
    assert "error" in data


def test_check_file_scopes_use_common_parent_as_project(monkeypatch, tmp_path):
    import emend.checks

    left = tmp_path / "pkg" / "left.py"
    right = tmp_path / "pkg" / "nested" / "right.py"
    right.parent.mkdir(parents=True)
    left.write_text("x = 1\n")
    right.write_text("y = 2\n")
    captured = {}

    def fake_run_checks(file_paths, **kwargs):
        captured["project_path"] = kwargs["project_path"]
        return []

    monkeypatch.setattr(emend.checks, "run_checks", fake_run_checks)
    assert json.loads(check(paths=[str(left), str(right)])) == []
    assert captured["project_path"] == str(left.parent)


def test_facts_query_guided_symbols(tmp_path):
    configure_profile(profile="expert")
    (tmp_path / ".emend").mkdir()
    p = tmp_path / "example.py"
    p.write_text("def foo():\n    pass\n\ndef bar():\n    foo()\n")

    result = facts_query(
        fact_type="symbols",
        project=str(tmp_path),
    )
    data = json.loads(result)
    assert isinstance(data, list)
    names = {entry["name"] for entry in data}
    assert "foo" in names
    assert "bar" in names


def test_mappings_read_write(monkeypatch, tmp_path):
    configure_profile(profile="expert")
    monkeypatch.chdir(tmp_path)
    entry = {
        "source_project": "svc-a",
        "source_identifier": "UserService",
        "target_project": "svc-b",
        "target_identifier": "AccountService",
    }
    write_result = mappings(operation="write", kind="mapping", op="add", entry=entry)
    write_data = json.loads(write_result)
    assert write_data["source_identifier"] == "UserService"

    read_result = mappings(operation="read", kind="mapping", query="UserService")
    read_data = json.loads(read_result)
    assert len(read_data) >= 1


def test_grammar_and_cookbook_default_returns_toc():
    result = grammar_and_cookbook()
    assert 'section="<name>"' in result
    assert "selectors" in result
    assert "patterns" in result
    assert "commands" in result
    assert "recipes" in result


def test_grammar_and_cookbook_all_returns_full_document():
    result = grammar_and_cookbook(section="all")
    assert "Selector syntax" in result
    assert "Pattern syntax" in result
    assert "Cookbook recipes" in result
    assert "emend find" in result
    assert "emend edit replace" in result


def test_grammar_and_cookbook_facts_section():
    """section='facts' must return the Fact graph section, not 'Unknown section'."""
    result = grammar_and_cookbook(section="facts")
    assert "Unknown section" not in result
    assert "facts_query" in result.lower() or "fact graph" in result.lower()


def test_trace_analysis_unknown_preset_returns_json_error(tmp_path):
    """Unknown preset should return a JSON error, not raise ValueError."""
    p = tmp_path / "example.py"
    p.write_text("x = 1\n")
    result = trace_analysis(path=str(p), preset="nonexistent_preset_xyz")
    data = json.loads(result)
    assert "error" in data
    assert "nonexistent_preset_xyz" in data["error"].lower() or "unknown" in data["error"].lower()


def test_trace_analysis_intraprocedural_reports_exact_violation_contract(tmp_path):
    p = tmp_path / "example.py"
    p.write_text(
        "def handler(request, cursor):\n"
        "    name = request.args.get('name')\n"
        "    cursor.execute(name)\n"
    )
    result = trace_analysis(
        path=str(p),
        from_pattern="request.args.get($X)",
        to_pattern="cursor.execute($Q)",
        interprocedural=False,
    )
    data = json.loads(result)
    assert len(data) == 1
    assert data[0]["label"] == "inline"
    assert data[0]["engine"] == "occurrence"
    assert data[0]["sink_pattern"] == "cursor.execute($Q)"


def test_analyze_duplicates_delegates_explicit_contract(monkeypatch, tmp_path):
    """The unified adapter must not confuse impact depth with duplicate limit."""
    from importlib import import_module

    (tmp_path / "example.py").write_text("def foo():\n    pass\n")
    assert json.loads(analyze(mode="duplicates", path=str(tmp_path))) == []

    analyze_module = import_module("emend.mcp.analyze")
    duplicate_query = Mock(return_value="[]")
    monkeypatch.setattr(analyze_module, "duplicates_analysis", duplicate_query)

    assert json.loads(analyze(mode="duplicates", path=str(tmp_path), max_depth=99)) == []
    duplicate_query.assert_called_once_with(
        path=str(tmp_path),
        mode="all",
        file_path=None,
        min_lines=5,
        min_score=0.0,
        cross_file=True,
    )


def test_mcp_help():
    """The mcp command --help should work."""
    result = subprocess.run(
        [sys.executable, "-m", "emend.cli", "mcp", "--help"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "MCP" in result.stdout or "mcp" in result.stdout.lower()


class TestMapReadWriteTools:
    """``map_read`` / ``map_write`` MCP tools over the mapping store."""

    def test_map_write_add_and_read_mapping(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".emend" / "cache").mkdir(parents=True)

        from emend.mcp import map_read, map_write

        result = map_write(
            kind="mapping", op="add",
            entry={
                "source_project": "user-svc",
                "source_identifier": "UserService.create_user",
                "target_project": "gateway",
                "target_identifier": "POST /users",
                "relationship": "implements",
                "evidence": "The create_user method handles POST /users requests.",
            },
        )
        data = json.loads(result)
        assert data["source_identifier"] == "UserService.create_user"

        search_result = map_read(kind="mapping", query="create_user")
        results = json.loads(search_result)
        assert len(results) >= 1

        # Exact identifier lookup via query (no spaces → exact lookup)
        lookup_result = map_read(kind="mapping", query="UserService.create_user")
        results = json.loads(lookup_result)
        assert len(results) >= 1

    def test_map_write_delete(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".emend" / "cache").mkdir(parents=True)

        from emend.mcp import map_read, map_write

        map_write(
            kind="mapping", op="add",
            entry={
                "source_project": "svc",
                "source_identifier": "Foo.bar",
                "target_project": "gw",
                "target_identifier": "POST /foo",
            },
        )

        result = map_write(
            kind="mapping", op="delete",
            entry={"source_identifier": "Foo.bar"},
        )
        data = json.loads(result)
        assert data["deleted"] is True

        results = json.loads(map_read(kind="mapping", query="Foo"))
        assert len(results) == 0
