"""MCP additions for a workspace that already provides native file tools."""
import asyncio

import pytest

pytest.importorskip("mcp")


def test_lean_can_save_only_a_verified_ordinary_proof(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from emend.mcp import proof
    from emend.pi_workspace import workspace_server, menu

    monkeypatch.chdir(tmp_path)
    path = tmp_path / "Task.lean"
    before = "theorem trial : True := by sorry\n"
    path.write_text(before)

    def verify(selector, value, **kwargs):
        from pathlib import Path
        assert Path(selector.file_path).read_text() == before
        return SimpleNamespace(verified=True, details={"axioms": [] if value == "by trivial" else ["extra"]})

    async def run():
        result = await app.call_tool("prove", {"proof": "by other"})
        assert "Disallowed" in result.content[0].text
        assert path.read_text() == before
        path.write_text(before.replace("by sorry", "by exact ("))
        await app.call_tool("prove", {"proof": "by trivial"})
        assert path.read_text() == "theorem trial : True := by trivial\n"

        path.write_text(before.replace("True", "False"))
        result = await app.call_tool("prove", {"proof": "by trivial"})
        assert "outside" in result.content[0].text
        assert path.read_text() == before.replace("True", "False")

    monkeypatch.setattr(proof, "verify_component_edit", verify)
    with workspace_server("Task.lean::trial[proof]", [], 40) as app:
        tools = {tool.name: tool for tool in app._tool_manager.list_tools()}
        assert set(tools) == set(menu("lean")[4:])
        for tool in tools.values():
            assert tool.description
            assert all(p.get("description") for p in tool.parameters["properties"].values())
        assert "by" in tools["prove"].parameters["properties"]["proof"]["description"]
        assert "nested" in tools["rewrite"].description
        asyncio.run(run())


def test_prove_explains_tactic_blocks_and_keeps_term_proofs(monkeypatch):
    from types import SimpleNamespace
    from emend.mcp import proof

    submitted = []

    def verify(selector, value, **kwargs):
        submitted.append(value)
        err = dict(severity="error", line=1, column=0, message="Unknown identifier `constructor`")
        return SimpleNamespace(verified=value == "h", details={"axioms": []}, diagnostics=[err])

    monkeypatch.setattr(proof, "verify_component_edit", verify)
    app = proof.proof_server("Task.lean::trial[proof]", [])
    prove = app._tool_manager.get_tool("prove").fn
    result = prove("constructor")
    assert "Unknown identifier" in result and "start the proof with 'by'" in result
    assert "start the proof" not in prove("by exact constructor")
    assert prove("h") == "VERIFIED"
    assert submitted == ["constructor", "by exact constructor", "h"]


def test_rewrite_shows_one_bounded_example_of_a_repeated_change(tmp_path, monkeypatch):
    from emend.mcp.agent import rewrite

    monkeypatch.chdir(tmp_path)
    path = tmp_path / "client.py"
    path.write_text("old(mix(x, 2), 7)\nold(3, 4)\n")
    result = rewrite(path.name, "old($A, $B)", "new($B, $A)", apply=True)
    assert result.splitlines() == ["2 replacement(s) applied.", "One added line: new(7, mix(x, 2))"]
    assert path.read_text() == "new(7, mix(x, 2))\nnew(4, 3)\n"
    result = rewrite(path.name, "new($A, $B)", 'f($A, $B, "' + "x" * 300 + '")', apply=True)
    assert result.endswith("…") and len(result) < 250
    result = rewrite(path.name, "f($...ARGS)", "", apply=True)
    assert result == "2 replacement(s) applied."


def test_rewrite_reports_omitted_inputs_without_blocking_intentional_removal(tmp_path, monkeypatch):
    from emend.mcp.agent import rewrite
    from emend.transform.patterns import unused_captures

    monkeypatch.chdir(tmp_path)
    path = tmp_path / "client.py"
    path.write_text("old(1, mix(x, 2), 3)\n")
    args = (path.name, "old($A, $B, $C)", "new($A + $C)")
    assert "omits $B" in rewrite(*args)
    assert path.read_text() == "old(1, mix(x, 2), 3)\n"
    assert "omits $B" in rewrite(*args, apply=True)
    assert path.read_text() == "new(1 + 3)\n"
    assert unused_captures("old($_, $X, $...ARGS)", 'new("${X.content}", $...ARGS)') == []
    assert unused_captures("old($X, $X, $...Y)", "new($X)") == ["$...Y"]
    assert unused_captures("log($X)", "") == []


def test_agent_profile_leaves_native_tools_to_the_harness():
    from emend.mcp.dispatch import dump_schema
    from emend.pi_workspace import REFACTOR
    import json

    tools = {tool["name"]: tool for tool in json.loads(dump_schema("agent"))["tools"]}
    assert set(tools) == set(REFACTOR)
    assert "text" not in tools["search"]["inputSchema"]["properties"]["mode"]["enum"]
    for name in ("read", "edit", "write", "undo", "bash"):
        with pytest.raises(ValueError, match=name):
            dump_schema("agent", [name])


def test_search_uses_qualified_names_in_the_selected_scope(tmp_path, monkeypatch):
    from emend.mcp.agent import search
    from emend.mcp.find import search as full_search

    monkeypatch.chdir(tmp_path)
    (tmp_path / "Lib.lean").write_text(
        "namespace Container\ntheorem empty : True := by trivial\nend Container\n"
        "theorem Other.empty : True := by trivial\n")
    (tmp_path / "lib.py").write_text("class Box:\n    def empty(self): return True\n")
    for mode in ("auto", "symbol"):
        assert search("Container.empty", mode) == "Lib.lean::Container.empty"
        assert search("Box.empty", mode, path="*.py") == "lib.py::Box.empty"
        assert search("Box.empty", mode, path="Lib.lean") == "No matches."
    hint = search("unknown", mode="code", path="Lib.lean")
    assert "mode=symbol" in hint and "rg" in hint
    assert search("unknown", path="Lib.lean") == "No matches."
    assert search("::Container.empty") == "Lib.lean::Container.empty"
    assert search("Container.*") == "Lib.lean::Container.empty"
    assert len(search("empty").splitlines()) == 3

    for query, scope in (("Container.empty", "."), ("Container.em*", "."), ("Box.empty", "*.py")):
        expected = search(query, path=scope)
        result = full_search(mode="symbol", query=query, files=[scope], output="selector")
        assert result.strip().removeprefix(f"{tmp_path}/") == expected
    assert full_search(mode="symbol", query="/^e.pty$/", files=["."], output="count") == "3\n"
