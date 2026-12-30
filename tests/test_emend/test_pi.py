"""Offline checks for the optional pi-sandbox launcher."""
import sys
from pathlib import Path

import pytest

from emend.pi import agent_args, command, run_agent


def test_isolated_invocation(tmp_path):
    project = tmp_path / "my work"
    project.mkdir()
    flags = agent_args("gpt-6-luna", "low", "special instructions", "fix this")
    cmd = command(project, ["search", "transform"], flags, apply=False)
    assert cmd[0] == "pi-sandbox"
    assert cmd[1:3] == ["--ro", str(project)]
    assert "--rw" not in cmd
    assert "--no-session" in cmd and "--no-approve" in cmd
    assert "--no-context-files" in cmd and "--no-skills" in cmd
    assert cmd[cmd.index("--system-prompt")+1] == "special instructions"
    assert cmd[cmd.index("--model")+1] == "gpt-6-luna"
    assert cmd[cmd.index("--tools")+1] == "mcp__emend__*"
    assert cmd[-2:] == ["--", "fix this"]
    assert "search,transform" in cmd[cmd.index("--mcp")+1]
    assert command(project, ["search"], flags, apply=True)[1] == "--rw"


def test_capture_observable_messages_only():
    lines = [
        {"type": "session", "id": "test"},
        {"type": "tool_execution_start", "toolCallId": "a", "toolName": "search",
         "args": {"query": "α\u2028b"}},
        {"type": "tool_execution_end", "toolCallId": "a", "isError": False,
         "result": {"content": [{"type": "text", "text": "done"}]}},
        {"type": "message_end", "message": {
            "role": "assistant", "model": "gpt-6-luna",
            "content": [{"type": "thinking", "thinking": "private"}, {"type": "text", "text": "yes"}],
            "stopReason": "stop", "usage": {"output": 3, "input": 8, "cacheRead": 7}}},
        {"type": "agent_settled", "aborted": False}]
    import json
    stream = "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines)
    # Some Pi builds keep the Node event loop alive after the MCP has closed.
    code = f"import time; print({stream!r},end='',flush=True); time.sleep(45)"
    r = run_agent([sys.executable, "-c", code], timeout=3)
    assert r["status"] == "ok" and r["session"] == "test"
    assert r["text"] == "yes" and r["output"] == 3
    assert r["input"] == 8 and r["cache_read"] == 7
    assert r["calls"][0]["args"] == lines[1]["args"]
    assert r["calls"][0]["result"] == "done"
    assert "private" not in str(r)


@pytest.mark.parametrize("code", ["pass", "print('bad')", "raise SystemExit(1)"])
def test_incomplete_session_is_not_a_model_loss(code):
    assert run_agent([sys.executable, "-c", code], timeout=10)["status"] == "error"
