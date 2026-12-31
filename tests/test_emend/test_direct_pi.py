"""No tools during sampling. Only a finished answer may reach the grading adapter."""
import json
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def repo(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))


def test_direct_luna_schedule_matches_the_local_model():
    from benchmarks import direct_pi
    from benchmarks.agent.curriculum import digest

    for split, size in (("dev", 17), ("test", 194), ("challenge", 73), ("train", 56)):
        tasks = direct_pi.tasks(split)
        assert len({t.id for t in tasks}) == len(tasks) == size
    assert digest(sorted(t.id for t in tasks)) == "8b5cf27af640f57b46c36e98df634ec1763b8dbf95dd133f24b1c9962e72f853"


@pytest.mark.parametrize("language", ["lean", "python", "rust", "typescript"])
def test_one_pi_answer_no_tool_context_or_extensions_added(language, monkeypatch):
    from benchmarks import direct_pi
    from benchmarks.agent.run import task_prompt

    task = next(t for t in direct_pi.tasks("dev") if t.language == language)
    field = "proof" if language == "lean" else "source"
    reply = json.dumps({field: "by trivial" if field == "proof" else "pass\n"})
    calls = []
    result = dict(status="ok", model=direct_pi.DEFAULT_MODEL, session="example", calls=[], text=reply,
                  input=20, cache_read=3, cache_write=0, output=9, reasoning=6, total_tokens=32,
                  turns=1, reported_turns=1, provider_levels={"low": 1}, seconds=2.5,
                  private="do not export")

    def sample(cmd, **limits):
        calls.append(cmd)
        assert cmd[:2] == ["pi-sandbox", "--"]
        assert "--no-tools" in cmd and "--tools" not in cmd and "--mcp" not in cmd
        assert "--no-context-files" in cmd and "--no-session" in cmd
        assert cmd[-1] == task_prompt(task, "raw")
        assert limits["max_output"] == 12000
        return result

    monkeypatch.setattr(direct_pi, "run_agent", sample)
    row = direct_pi.ask(task)
    assert len(calls) == 1
    assert row["answer"] == json.loads(reply)
    assert "private" not in row and row["session"] != result["session"]
    direct_pi.validate(task, row)
    for change in (dict(turns=2), dict(total_tokens=31), dict(request="bad"), dict(session=None),
                   dict(status="timeout"), dict(answer={"other": "x"})):
        with pytest.raises(ValueError):
            direct_pi.validate(task, dict(row, **change))
    result.update(text="invalid JSON")
    assert direct_pi.ask(task)["answer"] is None and len(calls) == 2
    result.update(text=reply, status="output_limit")
    assert direct_pi.ask(task)["answer"] is None and len(calls) == 3
    # Pi can emit two assistant messages for a single command. Never let
    # the last one through, even when it contains a well-formed answer.
    result.update(status="ok", turns=2, reported_turns=2, provider_levels={"low": 2})
    extra = direct_pi.ask(task)
    assert extra["total_tokens"] == 32 and len(calls) == 4
    assert direct_pi.validate(task, extra) is None
    with pytest.raises(ValueError):
        direct_pi.validate(task, dict(extra, reported_turns=1))
    result.update(status="ok", calls=[{"tool": "read"}])
    with pytest.raises(ValueError, match="tool"):
        direct_pi.ask(task)


def test_failed_launcher_is_not_a_scored_model_answer(monkeypatch, tmp_path):
    from benchmarks import direct_pi

    task = direct_pi.tasks("dev")[0]
    result = dict(calls=[], session="", turns=0, status="error", error="unknown option --no-guardian",
                  input=0, cache_read=0, cache_write=0, output=0, reasoning=0, total_tokens=0,
                  reported_turns=0, provider_levels={}, seconds=0)
    monkeypatch.setattr(direct_pi, "run_agent", lambda *a, **kw: result)
    monkeypatch.setattr(direct_pi, "grade", lambda *a: pytest.fail("No session to grade"))
    with pytest.raises(RuntimeError, match="before starting a session"):
        direct_pi.trial(tmp_path, 0, task, no_guardian=True)
    assert not (tmp_path / "0" / "answer.json").exists()
    result.update(session="started", error="provider disconnected")
    row = direct_pi.ask(task, no_guardian=True)
    assert direct_pi.validate(task, row, no_guardian=True) is None
    with pytest.raises(ValueError, match="session"):
        direct_pi.validate(task, dict(row, session=None), no_guardian=True)


def test_direct_model_is_bound_to_request_and_provider(monkeypatch):
    from benchmarks import direct_pi

    task = direct_pi.tasks("dev")[0]
    model = "gpt-6.1-terra"
    _, flags = direct_pi.request(task, model)
    assert flags[flags.index("--model") + 1] == model
    assert "--no-tools" in flags
    assert flags[-1] == direct_pi.request(task)[1][-1]
    result = dict(calls=[], turns=1, model="gpt-6.1-sol", status="ok")
    monkeypatch.setattr(direct_pi, "run_agent", lambda *a, **kw: result)
    with pytest.raises(ValueError, match="model"):
        direct_pi.ask(task, model)
    del result["model"]
    with pytest.raises(ValueError, match="model"):
        direct_pi.ask(task, model)


def test_direct_selection_preserves_the_original_order():
    from benchmarks import direct_pi

    first, *_, last = direct_pi.tasks("challenge")
    selected = direct_pi.tasks("challenge", [last.id, first.id])
    assert [t.id for t in selected] == [first.id, last.id]
    for bad in ([], [first.id, first.id], ["missing"], first.id, [True]):
        with pytest.raises(ValueError, match="task IDs"):
            direct_pi.tasks("challenge", bad)


def test_direct_comparison_requires_matching_launch_settings_and_coverage(monkeypatch):
    from benchmarks import direct_pi

    header = dict(model=direct_pi.DEFAULT_MODEL, split="dev", seed=direct_pi.SEEDS["dev"],
                  release=direct_pi.release("dev"), budget=direct_pi.LONG, thinking="low",
                  launcher={}, records_hash=direct_pi.digest([]))
    partner = dict(header, splits=["dev"], no_guardian=True)
    monkeypatch.setattr(direct_pi, "load", lambda path: (partner, {}, [], []))
    with pytest.raises(ValueError, match="Incompatible comparison"):
        direct_pi.audit(header, [], against="paired")
    with pytest.raises(ValueError, match="Missing partner"):
        direct_pi.audit(dict(header, no_guardian=True), [], against="paired")


def test_no_redraw_after_grader_interruption(tmp_path, monkeypatch):
    from benchmarks import direct_pi

    task = direct_pi.tasks("dev")[0]
    sampled = []

    def sample(task, model, *, no_guardian):
        sampled.append((task.id, model, no_guardian))
        return {"id": task.id}

    monkeypatch.setattr(direct_pi, "ask", sample)
    monkeypatch.setattr(direct_pi, "validate", lambda *a, **kw: None)
    monkeypatch.setattr(direct_pi, "grade", lambda *_: pytest.fail("interruption"))
    with pytest.raises(pytest.fail.Exception):
        direct_pi.trial(tmp_path, 0, task, "other", no_guardian=True)
    monkeypatch.setattr(direct_pi, "grade", lambda *_: {"ok": True})
    assert direct_pi.trial(tmp_path, 0, task, "other", no_guardian=True)["trace"] == {"ok": True}
    assert sampled == [(task.id, "other", True)]


def test_direct_audit_requires_one_real_submission_and_a_separate_grade(monkeypatch):
    from benchmarks import direct_pi
    from benchmarks.agent.curriculum import digest, release
    from benchmarks.agent.rl import FORMAT

    task = next(t for t in direct_pi.tasks("dev") if t.language == "python")
    monkeypatch.setattr(direct_pi, "tasks", lambda split, task_ids: [task])
    action = {"name": "write", "arguments": {"source": "pass"}}
    trace = dict(info={"id": task.id}, format=FORMAT, runtime={"implementation": "abc"},
                 config=direct_pi.config(task), release=release("dev"),
                 steps=[dict(action=action, terminated=False, truncated=False, reward=0),
                        dict(action={"name": "finish"}, terminated=True, truncated=False, reward=0)])
    row = dict(id=task.id, request=digest(direct_pi.request(task)[1]), status="ok",
               session="id", answer=action["arguments"], input=2, output=3, reasoning=2, cache_read=0, cache_write=0,
               total_tokens=5, reported_turns=1, turns=1, provider_levels={"low": 1}, trace=trace)
    header = dict(split="dev", seed=direct_pi.SEEDS["dev"], model=direct_pi.DEFAULT_MODEL, thinking="low",
                  budget=direct_pi.LONG, release=trace["release"], implementation="abc")

    def audit(**changes):
        rows = [dict(row, trace=dict(trace, **changes))]
        return direct_pi.audit(dict(header, records_hash=digest(rows)), rows)

    assert audit()["groups"]["all"] == dict(tasks=1, solved=0, tokens=5)
    _, retry = direct_pi.request(task, no_guardian=True)
    assert retry[:3] == ["pi-sandbox", "--no-guardian", "--"]
    assert retry[3:] == direct_pi.request(task)[1][2:]
    original = row["request"]
    header.update(no_guardian=True, task_ids=[task.id])
    with pytest.raises(ValueError, match="request"):
        audit()
    row["request"] = digest(retry)
    assert audit()["no_guardian"] is True and audit()["task_ids"] == [task.id]
    assert audit()["groups"]["all"]["tasks"] == 1
    header["no_guardian"] = 1
    with pytest.raises(ValueError, match="sandbox"):
        audit()
    del header["no_guardian"], header["task_ids"]
    row["request"] = original
    header["model"] = "gpt-6.1-sol"
    with pytest.raises(ValueError, match="request"):
        audit()
    row["request"] = digest(direct_pi.request(task, header["model"])[1])
    assert audit()["groups"]["all"] == dict(tasks=1, solved=0, tokens=5)
    multiple = dict(row, turns=2, reported_turns=2, provider_levels={"low": 2})
    previous = row
    row = multiple
    with pytest.raises(ValueError):
        audit()
    summary = audit(steps=[trace["steps"][1]])
    assert summary["multiple_replies"] == 1
    assert summary["groups"]["all"] == dict(tasks=1, solved=0, tokens=5)
    row = previous
    for change in (dict(format="bad"), dict(steps=[dict(trace["steps"][0], terminated=True, reward=1)]),
                   dict(steps=[dict(trace["steps"][0], reward=1), trace["steps"][1]]),
                   dict(runtime={"implementation": "different"})):
        with pytest.raises(ValueError):
            audit(**change)


def test_direct_proof_reward_requires_a_matching_verifier_result(monkeypatch):
    from benchmarks import direct_pi
    from benchmarks.agent.curriculum import digest, select

    sample = Path(__file__).resolve().parents[2] / "benchmarks/agent/examples/lean-raw.json"
    trace = json.loads(sample.read_bytes())
    task = next(t for t in select(split="train") if t.id == trace["info"]["id"])
    monkeypatch.setattr(direct_pi, "tasks", lambda split, task_ids: [task])
    trace["config"] = direct_pi.config(task)
    step, = trace["steps"]
    row = dict(id=task.id, request=digest(direct_pi.request(task)[1]), status="ok",
               session="id", answer=step["action"]["arguments"], input=2, output=3, reasoning=2,
               cache_read=0, cache_write=0, total_tokens=5, reported_turns=1, turns=1,
               provider_levels={"low": 1}, trace=trace)
    header = dict(split="train", seed=direct_pi.SEEDS["train"], model=direct_pi.DEFAULT_MODEL,
                  thinking="low", budget=direct_pi.LONG, release=trace["release"],
                  implementation=trace["runtime"]["implementation"])

    def audit():
        return direct_pi.audit(dict(header, records_hash=digest([row])), [row])

    assert audit()["groups"]["all"]["solved"] == 1
    step["observation"]["result"] = "Rejected."
    with pytest.raises(ValueError):
        audit()


def test_program_fallback_uses_only_the_public_check_and_charges_both_sessions():
    from benchmarks.direct_pi import program_first

    direct = dict(verified=False, total_tokens=60)
    tools = dict(verified=True, total_tokens=200)
    passed = dict(name="write", error=False, result="File updated.\nPublic checks passed.")
    # A public pass concealing a hidden failure must not trigger another attempt.
    assert program_first(passed, direct, tools) == dict(verified=False, total_tokens=60, fallback=False)
    for changes in (dict(name="finish"), dict(error=True), dict(result="Test failed."),
                    dict(result="File updated.\nOutput mismatched\nPublic checks passed.")):
        failed = dict(passed, **changes)
        for verified in (True, False):
            second = dict(tools, verified=verified)
            assert program_first(failed, direct, second) == dict(verified=verified, total_tokens=260, fallback=True)
            assert program_first(failed, dict(direct, verified=True), second)["verified"] == verified
    assert direct == dict(verified=False, total_tokens=60)
