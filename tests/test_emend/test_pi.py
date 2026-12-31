"""Offline checks for the optional pi-sandbox launcher."""
import json
import sys
from pathlib import Path

import pytest

from emend.pi import agent_args, command, run_agent


def test_isolated_invocation(tmp_path):
    project = tmp_path / "my work"
    project.mkdir()
    flags = agent_args("gpt-6-luna", "low", "special instructions", "fix this")
    cmd = command(project, ["search", "transform"], flags, apply=False, profile="core",
                  max_calls=5, max_output=700)
    assert cmd[0] == "pi-sandbox"
    assert cmd[1:3] == ["--ro", str(project)]
    assert "--rw" not in cmd
    assert "--no-session" in cmd and "--no-approve" in cmd
    assert "--no-context-files" in cmd and "--no-skills" in cmd
    assert cmd[cmd.index("--system-prompt")+1] == "special instructions"
    assert cmd[cmd.index("--model")+1] == "gpt-6-luna"
    assert set(cmd[cmd.index("--tools")+1].split(",")) == {
        "read", "bash", "edit", "write", "search", "transform"}
    assert "--no-mcp" in cmd and "--no-extensions" in cmd
    assert "mcp__" not in str(cmd)
    assert cmd[-2:] == ["--", "fix this"]
    config = json.loads(cmd[cmd.index("--emend-config")+1])
    assert config["max_calls"] == 5 and config["max_output"] == 700
    assert config["tools"] == cmd[cmd.index("--tools")+1].split(",")
    core = config["server"]
    assert "search,transform" in core
    assert core[core.index("--profile")+1] == "core"
    compact = command(project, None, flags, apply=False)
    agent = json.loads(compact[compact.index("--emend-config")+1])["server"]
    assert agent[agent.index("--profile")+1] == "agent"
    assert "EMEND_ANALYSIS_CACHE_DIR" in str(agent)
    with pytest.raises(ValueError, match="Duplicate"):
        command(project, ["search", "search"], flags, apply=False)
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
            "providerThinkingLevel": "low", "stopReason": "stop",
            "usage": {"output": 3, "input": 8, "cacheRead": 7, "cacheWrite": 2,
                      "reasoning": 1, "totalTokens": 20}}},
        {"type": "agent_settled", "aborted": False}]
    import json
    stream = "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines)
    # Some Pi builds keep the Node event loop alive after the MCP has closed.
    code = f"import time; print({stream!r},end='',flush=True); time.sleep(45)"
    r = run_agent([sys.executable, "-c", code], timeout=3)
    assert r["status"] == "ok" and r["session"] == "test"
    assert r["text"] == "yes" and r["output"] == 3
    assert r["input"] == 8 and r["cache_read"] == 7
    assert r["cache_write"] == 2 and r["reasoning"] == 1
    assert r["total_tokens"] == 20 and r["reported_turns"] == 1
    assert "continuations" not in r
    assert r["provider_levels"] == {"low": 1}
    assert r["calls"][0]["args"] == lines[1]["args"]
    assert r["calls"][0]["result"] == "done"
    assert "private" not in str(r)


def test_meter_preserves_provider_totals_and_handles_partial_usage():
    import json
    events = [{"type": "session", "id": "test"}]
    for usage in ({"input": 5, "output": 2, "totalTokens": 9},
                  {"input": 7, "output": 3, "cacheRead": 4, "reasoning": 2}):
        events.append({"type": "message_end", "message": {
            "role": "assistant", "providerThinkingLevel": "none", "stopReason": "stop",
            "usage": usage}})
    events.append({"type": "agent_settled", "aborted": False})
    stream = "\n".join(map(json.dumps, events))
    row = run_agent([sys.executable, "-c", f"print({stream!r})"], timeout=3)
    assert row["status"] == "ok"
    assert row["reported_turns"] == 1 and row["turns"] == 2
    assert row["total_tokens"] == 9 + 7 + 3 + 4
    assert row["continuations"] == [dict(turns=1, calls=0, total_tokens=9)]
    assert row["provider_levels"] == {"none": 2}


@pytest.mark.parametrize("code", ["pass", "print('bad')", "raise SystemExit(1)"])
def test_incomplete_session_is_not_a_model_loss(code):
    assert run_agent([sys.executable, "-c", code], timeout=10)["status"] == "error"


@pytest.mark.parametrize("result,requests,extra,status", [
    ("VERIFIED", 1, 0, "ok"),
    ("Rejected. 0 attempts left.\nproof 1:3 unsolved", 1, 0, "ok"),
    ("Rejected. 1 attempt left.", 1, 0, "error"),
    ("VERIFIED", 0, 0, "error"),
    ("VERIFIED", 2, 0, "error"),
    ("VERIFIED", 1, 7, "error"),
])
def test_lean_terminal_stop_requires_verifier_and_matching_request_count(result, requests, extra, status):
    import json

    events = [
        {"type": "session", "id": "one"},
        {"type": "message_end", "message": {
            "role": "assistant", "stopReason": "toolUse", "providerThinkingLevel": "none",
            "usage": {"input": 300, "output": 55, "totalTokens": 355}}},
        {"type": "tool_execution_start", "toolCallId": "p", "toolName": "mcp__emend__prove",
         "args": {"proof": "by trivial"}},
        {"type": "tool_execution_end", "toolCallId": "p", "isError": False,
         "result": {"content": [{"type": "text", "text": result}]}},
        {"type": "message_end", "message": {
            "role": "assistant", "stopReason": "aborted", "usage": {"input": extra, "totalTokens": extra}}},
        {"type": "agent_settled", "aborted": True},
    ]
    stream = "\n".join(map(json.dumps, events))
    code = f"import sys; print({stream!r}); print('EMEND_PROOF_REQUESTS={requests}', file=sys.stderr)"
    row = run_agent([sys.executable, "-c", code], timeout=5)
    assert row["status"] == status
    assert row["total_tokens"] == 355 + extra
    if status == "ok":
        assert row["proof_stop_requests"] == row["reported_turns"] == row["turns"] == 1
    else:
        assert "proof_stop_requests" not in row


def test_lean_trial_masks_only_selected_proof(tmp_path):
    from emend.pi_lean import Target

    path = tmp_path / "Pkg/T.lean"
    path.parent.mkdir()
    source = ("namespace N\n/-- λ -/\ntheorem ok : True := by exact True.intro\n"
              "theorem other : True := by trivial\nend N\n")
    path.write_bytes(source.replace("\n", "\r\n").encode())
    target = Target.read(tmp_path, "Pkg/T.lean::N.ok[proof]")
    assert target.relative == Path("Pkg/T.lean")
    assert target.statement.strip() == "theorem ok : True :="
    assert b"True.intro" not in target.masked
    assert b"other : True := by trivial" in target.masked
    assert target.extract(target.splice("by trivial")) == "by trivial"
    assert target.extract(b"new imports\n" + target.masked) is None
    assert target.extract(target.masked + b"new theorem") is None
    assert target.splice("by\n  trivial") == path.read_bytes().replace(
        b"by exact True.intro", b"by\r\n  trivial")
    with pytest.raises(ValueError):
        Target.read(path.parent / "nested", "../T.lean::N.ok[proof]")
    with pytest.raises(ValueError):
        Target.read(tmp_path, "Pkg/T.lean::N.ok[body]")


def test_lean_trial_keeps_edits_in_sandbox(tmp_path):
    from emend.pi_lean import Target
    from emend.language_plugins import VerificationError

    source = tmp_path / "Task.lean"
    source.write_text("theorem selected : True := by sorry\n")
    trial = Target.read(tmp_path, "Task.lean::selected[proof]")
    source.write_text("theorem selected : True := by exact True.intro\n")
    with pytest.raises(VerificationError, match="changed"):
        trial.publish("by trivial")
    assert source.read_text().endswith("by exact True.intro\n")


@pytest.mark.parametrize("cap, field, event", [
    (3, "max_output", {"type": "message_end", "message": {
        "role": "assistant", "usage": {"output": 4}, "content": []}}),
    (1, "max_calls", {"type": "tool_execution_start", "toolCallId": "b",
                       "toolName": "edit", "args": {}})])
def test_closed_session_at_budget(cap, field, event):
    import json
    start = {"type": "tool_execution_start", "toolCallId": "a", "toolName": "read", "args": {}}
    code = "import time; print(%r,flush=True); time.sleep(20)" % (
        json.dumps(start) + "\n" + json.dumps(event))
    r = run_agent([sys.executable, "-c", code], timeout=3, **{field: cap})
    assert r["status"] == {"max_output": "output_limit", "max_calls": "call_limit"}[field]
    assert len(r["calls"]) == 1


@pytest.mark.parametrize("turns,limit,status", [
    ([("luna", "length", 8)], 30, "output_limit"),
    ([("luna", "stop", 8)], 7, "output_limit"),
    ([("luna", "stop", 8)], 8, "ok"),
    ([("other", "toolUse", 2), ("luna", "stop", 5)], 10, "error"),
])
def test_completed_stream_cannot_bypass_budget_or_change_model(monkeypatch, turns, limit, status):
    import io
    import json
    import subprocess
    from contextlib import nullcontext
    from types import SimpleNamespace

    events = [{"type": "session", "id": "done"}]
    for model, reason, count in turns:
        events.append({"type": "message_end", "message": {
            "role": "assistant", "model": model, "stopReason": reason, "usage": {"output": count}}})
    events.append({"type": "agent_settled", "aborted": False})
    proc = SimpleNamespace(stdout=io.StringIO("".join(json.dumps(e) + "\n" for e in events)),
                           wait=lambda **kw: 0, poll=lambda: 0)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: nullcontext(proc))
    assert run_agent(["pi"], timeout=10, max_output=limit)["status"] == status


def test_nested_proof_uses_project_module_path_without_running_lakefile(tmp_path):
    from emend.pi_lean import Target
    from emend.project_config import PROJECT_MARKERS, find_project_root

    root = tmp_path / "source"
    (root / "Pkg").mkdir(parents=True)
    (root / "lakefile.lean").write_text("import Lake")
    (root / "Pkg" / "Main.lean").write_text("theorem ok : True := by trivial\n")
    target = Target.read(root, "Pkg/Main.lean::ok[proof]")
    staged = tmp_path / "work"
    path = target.stage(staged)
    assert path.read_bytes() == target.masked
    assert not (staged / "lakefile.lean").exists()
    assert find_project_root(path, markers=PROJECT_MARKERS["lean"]) == staged


@pytest.mark.parametrize("apply", [False, True])
def test_focused_editor_stages_and_validates_a_copy(tmp_path, monkeypatch, apply):
    from argparse import Namespace
    import emend.pi as pi

    target = tmp_path / "client.ts"
    target.write_bytes(b"const x = before();\r\n")
    args = Namespace(project=tmp_path, file=Path("client.ts"), apply=apply, model="test",
                     max_calls=12, thinking="low", max_output=500, timeout=20)

    def propose(args, flags, folder):
        assert folder != tmp_path
        assert "const x = before();" in flags[-1]
        assert [p.name for p in folder.iterdir()] == ["client.ts"]
        (folder / "client.ts").write_text("const x = after();\n")
        return {"status": "ok", "model": "test"}

    monkeypatch.setattr(pi, "_file_session", propose)
    result = pi.edit_file(args, "update", None)
    assert result["syntax_ok"] and result["applied"] is apply
    assert "+const x = after();" in result["diff"]
    assert target.read_bytes() == (b"const x = after();\r\n" if apply else b"const x = before();\r\n")

    def invalid(args, flags, folder):
        (folder / "client.ts").write_text("const x = )")
        return {"status": "ok", "model": "test"}

    monkeypatch.setattr(pi, "_file_session", invalid)
    before = target.read_bytes()
    rejected = pi.edit_file(args, "update", None)
    assert rejected["status"] == "error" and "client.ts:1:" in rejected["error"]
    assert target.read_bytes() == before
    target = tmp_path / "outside.ts"
    target.write_text("let y = 0;\n")
    args.project = tmp_path / "subdir"
    args.project.mkdir()
    args.file = Path("../outside.ts")
    with pytest.raises(ValueError):
        pi.edit_file(args, "update", None)


@pytest.mark.parametrize("prompt,size", [("custom", 1), (None, 5000), (None, 125_000)])
def test_large_or_custom_file_prompt_leaves_source_on_demand(tmp_path, monkeypatch, prompt, size):
    from argparse import Namespace
    import emend.pi as pi

    source = "value = '" + "x" * size + "'\n"
    target = tmp_path / "input.py"
    target.write_text(source)
    args = Namespace(file=Path("input.py"), project=tmp_path, apply=False, thinking="low", model="test")
    def inspect(args, flags, folder):
        assert flags[-1] == "input.py\nReview"
        assert (folder / "input.py").read_text() == source
        return {"status": "ok", "model": "test"}
    monkeypatch.setattr(pi, "_file_session", inspect)
    result = pi.edit_file(args, "Review", prompt)
    assert result["syntax_ok"] and not result["diff"]


@pytest.mark.parametrize("model,status", [
    ("test", "ok"), (None, "error"), ("other", "error"),
])
def test_focused_editor_requires_the_requested_model_and_preserves_lf(
        tmp_path, monkeypatch, model, status):
    from argparse import Namespace
    from emend import pi

    path = tmp_path / "source.py"
    path.write_bytes(b"x = 1\n")
    args = Namespace(project=tmp_path, file=Path(path.name), apply=True, thinking="low", model="test")

    def session(args, flags, folder):
        (folder / path.name).write_bytes(b"x = 1\r\n" if model == "test" else b"x = 2\n")
        return {"status": "ok", "model": model}

    monkeypatch.setattr(pi, "_file_session", session)
    row = pi.edit_file(args, "review", None)
    assert row["status"] == status
    assert not row["applied"]
    assert path.read_bytes() == b"x = 1\n"


def test_read_staged_limits_growth_and_rejects_indirect_paths(tmp_path):
    from emend.pi_sandbox import read_staged, MAX_TRIAL_BYTES

    path = tmp_path / "staged"
    path.write_bytes(b"x" * (MAX_TRIAL_BYTES + 1))
    with pytest.raises(ValueError):
        read_staged(path, b"")
    assert read_staged(path, b"1") == path.read_bytes()
    link = tmp_path / "indirect"
    link.symlink_to(tmp_path)
    with pytest.raises(ValueError):
        read_staged(link / "staged", b"1")
