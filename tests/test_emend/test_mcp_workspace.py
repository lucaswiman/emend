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
