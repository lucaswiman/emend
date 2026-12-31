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
        assert {tool.name for tool in app._tool_manager.list_tools()} == set(menu("lean")[4:])
        asyncio.run(run())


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
    assert search("::Container.empty") == "Lib.lean::Container.empty"
    assert search("Container.*") == "Lib.lean::Container.empty"
    assert len(search("empty").splitlines()) == 3

    for query, scope in (("Container.empty", "."), ("Container.em*", "."), ("Box.empty", "*.py")):
        expected = search(query, path=scope)
        result = full_search(mode="symbol", query=query, files=[scope], output="selector")
        assert result.strip().removeprefix(f"{tmp_path}/") == expected
    assert full_search(mode="symbol", query="/^e.pty$/", files=["."], output="count") == "3\n"
