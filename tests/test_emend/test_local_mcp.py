"""Local model comparisons use gym observations only, with one independent trace per arm."""
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def repo(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))


def example(language, arm="emend"):
    path = Path(__file__).resolve().parents[2] / "benchmarks/agent/examples"
    return json.loads((path / f"{language}-{arm}.json").read_bytes())


def test_balanced_local_assignment_is_complete_and_stable():
    from benchmarks.agent.curriculum import select
    from benchmarks.local_mcp import ARMS, schedule

    tasks = select(split="test")
    rows = schedule(tasks, 44)
    assert schedule(reversed(tasks), 44) == rows
    assert schedule(tasks, 45) != rows
    assert {r["id"] for r in rows} == {t.id for t in tasks}
    assert len(rows) == 194
    for task in tasks:
        group = [r for r in rows if r["id"].split("/")[:2] == [task.language, task.suite]]
        for slot in range(len(ARMS)):
            counts = Counter(p["order"][slot] for p in group)
            assert max(counts[a] for a in ARMS) - min(counts[a] for a in ARMS) <= 1
        assert all(sorted(p["order"]) == sorted(ARMS) for p in group)


@pytest.mark.parametrize("language,field", [("lean", "proof"), ("python", "source")])
def test_direct_model_sees_just_the_task_and_submission_schema(language, field):
    from benchmarks.local_mcp import Policy

    obs = example(language, "raw")["initial"]
    policy = Policy(obs, "direct", "tiny", 23)
    request = policy.request()
    assert request["messages"][-1]["content"] == obs["prompt"]
    assert obs["system"] not in str(request)
    assert len(request["messages"]) == 2
    assert request["cache_prompt"] is False
    assert request["response_format"]["schema"]["required"] == [field]
    assert "tools" not in request and "lookup" not in str(request) and "rewrite" not in str(request)
    assert policy.action({field: "draft"}) == {
        "name": "prove" if field == "proof" else "write", "arguments": {field: "draft"}}


def test_grammar_uses_only_exposed_tools_and_consumes_previous_output_tokens():
    from jsonschema import validate, ValidationError
    from benchmarks.local_mcp import Policy

    draft = {"name": "rewrite", "arguments": {"pattern": "f($X)", "replacement": "g($X)"}}
    before, after = [Policy(example("python", arm)["initial"], arm, "tiny", 8)
                     for arm in ("raw", "emend")]
    a, b = before.request(), after.request()
    assert a["seed"] == b["seed"]
    assert b["messages"][-1]["content"].startswith(a["messages"][-1]["content"])
    assert "Repeated calls" in b["messages"][-1]["content"]
    assert b["temperature"] == 0
    validate(draft, b["response_format"]["schema"])
    with pytest.raises(ValidationError):
        validate(draft, a["response_format"]["schema"])
    with pytest.raises(ValidationError):
        validate(dict(draft, arguments={}), b["response_format"]["schema"])
    after.advance(draft, {"result": "Applied!", "remaining": {"calls": 39}, "error": False}, 41)
    c = after.request()
    assert c["max_tokens"] == b["max_tokens"] - 41
    assert "Applied!" in c["messages"][-1]["content"]
    assert len(b["messages"]) == 2
    assert len(c["messages"]) == 4
    assert len(before.request()["messages"]) == 2


def test_local_reply_requires_unshared_context_and_consistent_usage():
    from benchmarks.local_mcp import decode

    data = dict(model="tiny", timings={"cache_n": 0},
                choices=[dict(finish_reason="stop", message={"content": '{"proof":"by rfl"}'})],
                usage=dict(prompt_tokens=14, completion_tokens=8, total_tokens=22))
    assert decode(data, "tiny") == ({"proof": "by rfl"}, 14, 8)
    for mismatch in (dict(model="other"), dict(usage=dict(data["usage"], total_tokens=23)),
                     dict(timings={"cache_n": 12}), dict(timings={})):
        with pytest.raises(ValueError):
            decode(data | mismatch, "tiny")
    # A truncated prediction is a model failure. Never redraw it.
    length = deepcopy(data)
    length["choices"][0].update(finish_reason="length", message={"content": "{"})
    assert decode(length, "tiny") == (None, 14, 8)
    # Malformed model content must still be billed and never cause a redraw.
    for content in (None, "[", '{"offset":' + "9" * 10000 + "}"):
        data["choices"][0]["message"]["content"] = content
        assert decode(data, "tiny") == (None, 14, 8)


def test_local_archive_rejects_a_finish_after_a_verified_proof():
    from benchmarks import local_mcp as local

    trace = example("lean", "raw")
    name = trace["info"]["id"]
    header = dict(seed=23, model="tiny", split="train", release=trace["release"])
    policy = local._policy(header, trace["initial"], "direct", name)
    turn = dict(prompt=17, generated=10, request=local.digest(policy.request()))
    step, = trace["steps"]
    assert step["observation"]["result"] == "VERIFIED"
    step.update(terminated=False, reward=0)
    trace["steps"].append(dict(action={"name": "finish"}, reward=0, terminated=True, truncated=False,
                               observation={"name": "finish", "result": "Submitted.", "error": False}))
    with pytest.raises(ValueError):
        local.check(header, "direct", name, dict(status="ok", turns=[turn], trace=trace))


def test_local_archive_rejects_ungraded_writes_and_spurious_verified_proofs():
    from benchmarks import local_mcp as local

    for language in ("python", "lean"):
        trace = example(language, "raw")
        if language == "python":
            trace["steps"] = trace["steps"][-2:]
        name = trace["info"]["id"]
        header = dict(seed=23, model="tiny", split="train", release=trace["release"])
        policy = local._policy(header, trace["initial"], "direct", name)
        turn = dict(prompt=17, generated=10, request=local.digest(policy.request()))
        trial = dict(status="ok", turns=[turn], trace=trace)
        assert local.check(header, "direct", name, trial)["verified"]
        if language == "python":
            trace["steps"].pop()
            trace["steps"][0].update(terminated=True, reward=1)
        else:
            trace["steps"][0]["observation"]["result"] = "Rejected."
        with pytest.raises(ValueError):
            local.check(header, "direct", name, trial)
        trace["steps"][0].update(terminated=False, truncated=True, reward=0)
        with pytest.raises(ValueError):
            local.check(header, "direct", name, dict(trial, status="truncated"))


@pytest.mark.parametrize("outcome", ["reject", "late", "invalid", "budget"])
def test_no_tools_uses_a_single_answer_even_on_rejection(monkeypatch, outcome):
    from benchmarks import local_mcp as local

    seen = []
    elapsed = 0
    monkeypatch.setattr(local, "time", type("Clock", (), {"monotonic": lambda: elapsed}))
    original = example("lean", "raw")
    original["steps"] = []
    original["config"]["seed"] = 23

    class Rejected:
        def __init__(self, **config):
            assert config["arm"] == "raw"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def reset(self, **kw):
            nonlocal elapsed
            if outcome == "budget":
                elapsed = local.LONG["timeout"]
            return original["initial"], {}

        def step(self, action):
            stop = action["name"] == "finish"
            obs = {"result": "Do not disclose this feedback", "error": False}
            original["steps"].append(dict(action=action, observation=obs, reward=0.0,
                                          terminated=stop, truncated=False))
            return obs, 0.0, stop, False, {}

        def trace(self):
            return original

    def fake_call(path, route, request):
        nonlocal elapsed
        seen.append(request)
        if outcome == "late":
            elapsed = local.LONG["timeout"] + 1
        content = '{"proof":42}' if outcome == "invalid" else '{"proof":"by rfl"}'
        return dict(model="tiny", timings={"cache_n": 0},
                    choices=[dict(finish_reason="stop", message={"content": content})],
                    usage=dict(prompt_tokens=14, completion_tokens=8, total_tokens=22))

    monkeypatch.setattr(local, "EmendEnv", Rejected)
    monkeypatch.setattr(local, "api", fake_call)
    header = dict(seed=23, model="tiny", split="train", release=original["release"])
    name = original["info"]["id"]
    trial = local.episode(header, "direct", name, "private.sock")
    if outcome != "reject":
        assert trial["status"] == ("incomplete" if outcome == "invalid" else outcome)
        assert len(seen) == (outcome != "budget")
        assert [s["action"]["name"] for s in trial["trace"]["steps"]] == ["finish"]
        assert local.check(header, "direct", name, trial) == {
            "verified": False, "total_tokens": len(seen) * 22}
        return
    assert len(seen) == 1
    assert "Do not disclose" not in str(seen)
    assert [s["action"]["name"] for s in trial["trace"]["steps"]] == ["prove", "finish"]
    assert local.check(header, "direct", name, trial) == {"verified": False, "total_tokens": 22}
    for key, value in (("request", "changed"), ("generated", -1), ("prompt", 0)):
        altered = deepcopy(trial)
        altered["turns"][0][key] = value
        with pytest.raises(ValueError):
            local.check(header, "direct", name, altered)
    with pytest.raises(ValueError):
        local.check(header, "emend", name, trial)
    with pytest.raises(ValueError):
        local.check(header, "direct", "lean/workbook/unrelated", trial)


def test_local_resume_never_redraws_a_completed_failure(tmp_path):
    from benchmarks.local_mcp import ARMS, run_task

    header = {"seed": 12}
    item = dict(id="python/test/f", order=list(ARMS))
    calls = []

    def play(h, arm, name, sock):
        calls.append(arm)
        return dict(status="ok", trace={"steps": [dict(reward=0)]}, turns=[])

    first = run_task(tmp_path / "trial", header, item, None, play)
    assert run_task(tmp_path / "trial", header, item, None, play) == first
    assert calls == list(ARMS)
    (tmp_path / "partial").mkdir()
    with pytest.raises(ValueError, match="incomplete"):
        run_task(tmp_path / "partial", header, item, None, play)


def test_local_report_counts_model_failures_and_all_tokens():
    from benchmarks.local_mcp import summary

    rows = [
        dict(id="a", direct=dict(verified=False, total_tokens=100), raw=dict(verified=True, total_tokens=150),
             emend=dict(verified=True, total_tokens=90)),
        dict(id="b", direct=dict(verified=False, total_tokens=70), raw=dict(verified=False, total_tokens=90),
             emend=dict(verified=True, total_tokens=130))]
    result = summary(rows, {"a": 1, "b": 2})
    assert result["solved"] == dict(direct=0, raw=1, emend=2)
    assert result["tokens"] == dict(direct=170, raw=240, emend=220)
    assert result["vs_direct"]["wins"] == 2 and result["vs_direct"]["losses"] == 0
    assert result["vs_raw"]["wins"] == 1 and result["vs_raw"]["losses"] == 0
    assert result["vs_raw"]["ci95"]["families"] == 2
    # A first request may exceed the context limit, with no tokens charged.
    for row in rows:
        row["direct"]["total_tokens"] = 0
    result = summary(rows, {"a": 1, "b": 2})
    assert result["vs_direct"]["ci95"]["savings_pct"] is None
    assert result["vs_direct"]["ci95"]["solve_delta_pp"] == [100, 100]


def test_audit_checks_the_grammar_offered_on_that_turn_and_trace_identity():
    from benchmarks.local_mcp import _policy, check, digest

    trace = example("lean")
    assert trace["steps"][0]["action"]["name"] == "prove" and trace["steps"][0]["reward"] == 1
    name = trace["info"]["id"]
    header = dict(seed=23, model="tiny", split="train", release=trace["release"])
    turn = dict(prompt=17, generated=10)
    trial = dict(status="ok", turns=[turn], trace=trace)
    turn["request"] = digest(_policy(header, trace["initial"], "emend", name).request())
    assert check(header, "emend", name, trial)["verified"]
    with pytest.raises(ValueError, match="implementation"):
        check(dict(header, implementation="different"), "emend", name, trial)
    for key in ("format", "release"):
        with pytest.raises(ValueError):
            check(header, "emend", name, dict(trial, trace=dict(trace, **{key: "changed"})))
    for status in ("late", "truncated", "incomplete", "budget"):
        with pytest.raises(ValueError):
            check(header, "emend", name, dict(trial, status=status))
    header["guided"] = True
    turn["request"] = digest(_policy(header, trace["initial"], "emend", name).request())
    # A real winning proof is inadmissible when the first turn only offered goals.
    with pytest.raises(ValueError, match="schema"):
        check(header, "emend", name, trial)


def test_resume_checks_the_entire_schedule_before_any_sampling(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from benchmarks import local_mcp as local

    server = dict(total_slots=1, chat_template="fake", default_generation_settings={"n_ctx": 123})
    args = SimpleNamespace(socket=None, out=tmp_path / "run", sampling="greedy", guided=False, stop_repeats=False,
                           split="dev", seed=11, jobs=1, resume=False, task=None, per_suite=None)
    requests = []
    monkeypatch.setattr(local, "api", lambda path, route: server if route == "/props" else {"data": [{"id": "q"}]})

    def interrupt(folder, *args):
        requests.append(folder)
        raise InterruptedError

    monkeypatch.setattr(local, "run_task", interrupt)
    with pytest.raises(InterruptedError):
        local.run(args)
    assert requests == [args.out / "0"]
    requests.clear()
    args.resume = True
    interrupted = args.out / "3"
    interrupted.mkdir()
    with pytest.raises(ValueError, match="incomplete"):
        local.run(args)
    (interrupted / "complete.json").write_text('{"id":"other"}')
    with pytest.raises(ValueError, match="out-of-order"):
        local.run(args)
    assert requests == []
    header = json.loads((args.out / "protocol.json").read_bytes())
    assert header["implementation"] == local._implementation()
    monkeypatch.setattr(local, "_implementation", lambda: "different")
    with pytest.raises(ValueError, match="protocol"):
        local.run(args)


def test_local_archive_is_published_only_when_complete_and_never_replaced(tmp_path, monkeypatch):
    from benchmarks.local_mcp import publish

    archive = tmp_path / "rollouts.gz"
    with monkeypatch.context() as m:
        def fail(*args, **kwargs):
            raise OSError("interrupted")

        m.setattr("os.link", fail)
        with pytest.raises(OSError, match="interrupted"):
            publish(archive, b"first")
    assert not archive.exists()
    publish(archive, b"first")
    with pytest.raises(FileExistsError):
        publish(archive, b"second")
    assert archive.read_bytes() == b"first"
    assert list(tmp_path.iterdir()) == [archive]


def test_repeat_stop_requires_three_consecutive_identical_blocks_with_arguments():
    from benchmarks.local_mcp import repeat_limit

    def limit(*actions):
        return repeat_limit([dict(action=a, terminated=False, truncated=False) for a in actions])

    a = dict(name="lookup", arguments={"query": "a"})
    b = dict(name="lookup", arguments={"query": "b"})
    c = dict(name="goals", arguments={})
    assert limit(a, b, a, b) is None
    assert limit(a, a, b, a, a) is None
    assert limit(c, a, b, a, b, a, b, c) == 7
    assert limit(a, b, c, a, b, c, a, b, c) == 9
    assert limit(a, dict(reversed(a.items())), a) == 3
    steps = [dict(action=a, terminated=False, truncated=False) for _ in range(3)]
    steps[-1]["truncated"] = True
    assert repeat_limit(steps) is None


def test_local_repeat_stop_is_opt_in_and_uses_the_same_rule_as_replay(monkeypatch):
    from benchmarks import local_mcp as local

    trace = example("lean")
    name = trace["info"]["id"]
    header = dict(seed=23, model="tiny", split="train", release=trace["release"])
    goal = dict(name="goals", arguments={})
    requests = []

    def reply(path, route, request):
        requests.append(request)
        action = goal if len(requests) <= 3 else dict(name="finish", arguments={})
        return dict(model="tiny", timings={"cache_n": 0},
                    choices=[dict(finish_reason="stop", message={"content": json.dumps(action)})],
                    usage=dict(prompt_tokens=12, completion_tokens=8, total_tokens=20))

    class Session:
        def __init__(self, **config):
            self.steps = []
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def reset(self, **kwargs):
            return trace["initial"], trace["info"]
        def step(self, action):
            stop = action["name"] == "finish"
            obs = dict(result="Submitted." if stop else "⊢ True", error=False)
            self.steps.append(dict(action=action, observation=obs, reward=0.0, terminated=stop, truncated=False))
            return obs, 0.0, stop, False, {}
        def trace(self):
            return dict(trace, steps=self.steps)

    monkeypatch.setattr(local, "api", reply)
    monkeypatch.setattr(local, "EmendEnv", Session)
    full = local.episode(header, "emend", name, "private.sock")
    assert full["status"] == "ok" and len(requests) == 4
    original = requests.copy()
    requests.clear()
    guarded = dict(header, stop_repeats=True)
    short = local.episode(guarded, "emend", name, "private.sock")
    assert short["status"] == "repeat" and requests == original[:3]
    assert short["trace"]["steps"][-1]["action"] == {"name": "finish"}
    assert local.check(guarded, "emend", name, short) == {"verified": False, "total_tokens": 60}
    assert local.check(header, "emend", name, full)["total_tokens"] == 80
    with pytest.raises(ValueError, match="repeat"):
        local.check(guarded, "emend", name, full)
    with pytest.raises(ValueError, match="repeat"):
        local.check(header, "emend", name, short)


def test_shorter_budgets_count_both_lost_solutions_and_later_regressions(monkeypatch):
    from benchmarks import local_mcp as local

    def trial(language, reward):
        trace = example(language)
        trace["steps"] = [dict(action=dict(name="write", arguments={"source": x}),
                               reward=0.0, terminated=False, truncated=False) for x in "aaabc"]
        trace["steps"][-1].update(reward=reward, terminated=True)
        return dict(trace=trace, turns=[dict(prompt=10, generated=i) for i in range(1, 6)])

    prefixes = []
    def grade(trace, length):
        prefixes.append((trace["config"]["language"], length))
        return length == 3

    monkeypatch.setattr(local, "grade_prefix", grade)
    row = dict(raw=trial("python", 0.0), emend=trial("lean", 1.0))
    results = local.limit_report([row], jobs=1)
    assert all(type(n) is int for n in results["four"]["emend"].values())
    assert sorted(prefixes) == [("python", 3), ("python", 4)]
    assert results["stop_repeats"]["raw"] == dict(shortened=1, gained=1, lost=0, solved=1, tokens=36)
    assert results["four"]["raw"] == dict(shortened=1, gained=0, lost=0, solved=0, tokens=50)
    assert results["stop_repeats"]["emend"] == dict(shortened=1, gained=0, lost=1, solved=0, tokens=36)
    assert results["four"]["emend"]["lost"] == 1


def test_limit_report_charges_the_unsubmitted_tail_only_for_an_unshortened_episode():
    from benchmarks.local_mcp import _limits

    trace = example("lean")
    action = dict(name="lookup", arguments={"query": "Set"})
    steps = [dict(action=action, reward=0, terminated=False, truncated=False) for _ in range(3)]
    steps.append(dict(action={"name": "finish"}, terminated=True, truncated=False, reward=0))
    turns = [dict(prompt=100, generated=5)] * 3 + [dict(prompt=200, generated=10000)]
    report = _limits(dict(trace=dict(trace, steps=steps), status="incomplete", turns=turns))
    assert report["stop_repeats"]["tokens"] == 315
    assert report["four"]["tokens"] == 10515
    assert report["four"]["shortened"] == 0


def test_seeded_qwen_policy_is_paired_varies_by_turn_and_preserves_the_action_format():
    from benchmarks.local_mcp import Policy

    observation = example("lean")["initial"]
    policies = [Policy(observation, arm, "tiny", 4037, sampling="qwen")
                for arm in ("direct", "raw", "emend")]
    before, raw, after = [p.request() for p in policies]
    assert before["seed"] == raw["seed"] == after["seed"]
    assert {k: after[k] for k in ("temperature", "top_p", "top_k", "min_p", "presence_penalty")} == {
        "temperature": 0.7, "top_p": 0.8, "top_k": 20, "min_p": 0.0, "presence_penalty": 1.5,
    }
    move = {"arguments": {}, "name": "goals"}
    response = {"result": "the statement", "remaining": {"calls": 39}, "error": False}
    for policy in policies[1:]:
        policy.advance(move, response, 16)
    second = policies[-1].request()
    assert second["seed"] != before["seed"]
    assert second["seed"] == policies[1].request()["seed"]
    assert second["messages"][-2]["content"] == '{"name":"goals","arguments":{}}'
    assert policies[0].request() == before


def test_model_cannot_submit_a_malformed_unicode_response():
    from benchmarks.local_mcp import decode

    data = dict(model="tiny", timings={"cache_n": 0},
                choices=[dict(finish_reason="stop", message={"content": '{"proof":"\\ud800"}'})],
                usage=dict(prompt_tokens=14, completion_tokens=8, total_tokens=22))
    assert decode(data, "tiny") == (None, 14, 8)
    data["usage"]["prompt_tokens_details"] = {"cached_tokens": 1}
    with pytest.raises(ValueError):
        decode(data, "tiny")


def _choices(policy):
    request = policy.request()
    names = {s["properties"]["name"]["const"] for s in request["response_format"]["schema"]["oneOf"]}
    assert names and all(name in request["messages"][-1]["content"] for name in names)
    return names


def _move(policy, name, text, **args):
    policy.advance(dict(name=name, arguments=args), dict(name=name, result=text, error=False), 17)


def test_guidance_tracks_actual_undo_depth_and_suppresses_failed_literal_loops():
    from benchmarks.local_mcp import Policy

    policy = Policy(example("python")["initial"], "emend", "tiny", 12, guided=True)
    assert _choices(policy) == {"rewrite"}
    _move(policy, "rewrite", "No matches found.", pattern="f($A)", replacement="g($A)")
    assert _choices(policy) == {"edit", "write"}
    _move(policy, "edit", "No change. Text not found.", old="a", new="b")
    assert _choices(policy) == {"write"}
    _move(policy, "write", "File updated.\nWrong output.", source="bad")
    assert {"undo", "read", "write"} <= _choices(policy)
    _move(policy, "edit", "Edited 1 site.\nWrong output again.")
    _move(policy, "undo", "Reverted the last change.")
    assert "undo" in _choices(policy)
    _move(policy, "undo", "Reverted the last change.")
    assert "undo" not in _choices(policy)
    _move(policy, "write", "File updated.\nPublic checks passed.")
    assert _choices(policy) == {"finish"}


def test_guidance_never_invents_a_tool_or_treats_source_as_checker_feedback():
    from benchmarks.local_mcp import Policy

    obs = example("python", "raw")["initial"]
    raw = Policy(obs, "raw", "tiny", 12, guided=True)
    assert _choices(raw) == {"write", "edit"}
    _move(raw, "edit", "Edited 1 site.\nWrong output")
    _move(raw, "read", "partial source\n… more source, call read with offset=3600 …")
    assert "read" in _choices(raw)
    _move(raw, "read", "File updated.\nPublic checks passed.")
    assert "edit" in _choices(raw)
    assert "rewrite" not in _choices(raw)
    assert "read" not in _choices(raw)
    first = Policy(obs, "direct", "tiny", 12)
    second = Policy(obs, "direct", "tiny", 12, guided=True)
    assert first.request() == second.request()


def test_guidance_for_whole_programs_does_not_advertise_missing_file_tools():
    from benchmarks.local_mcp import Policy

    obs = example("python", "raw")["initial"]
    obs["tools"] = [s for s in obs["tools"] if s["name"] in ("write", "finish")]
    obs["system"] = "Solve a whole program."
    a, b = [Policy(obs, arm, "tiny", 12, guided=True) for arm in ("raw", "emend")]
    assert a.request() == b.request()
    assert _choices(a) == {"write"}
    assert "rewrite" not in a.request()["messages"][0]["content"]
    _move(a, "write", "File updated.\nPublic checks passed.")
    assert _choices(a) == {"finish"}


def test_guided_proofs_alternate_retrieval_and_real_proposal():
    from benchmarks.local_mcp import Policy

    lean = Policy(example("lean")["initial"], "emend", "tiny", 12, guided=True)
    assert _choices(lean) == {"goals"}
    _move(lean, "goals", "⊢ x = y")
    assert _choices(lean) == {"prove"}
    _move(lean, "prove", "Rejected. 15 attempts left.", proof="by rfl")
    assert {"prove", "lookup", "finish"} <= _choices(lean)
    _move(lean, "lookup", "no results")
    assert _choices(lean) == {"prove"}
    raw = Policy(example("lean", "raw")["initial"], "raw", "tiny", 12, guided=True)
    assert "goals" not in _choices(raw) and "prove" in _choices(raw)
    assert "finish" not in _choices(raw)


def test_guidance_uses_actual_edit_results_and_removes_undo_when_empty():
    from benchmarks.local_mcp import Policy

    policy = Policy(example("python")["initial"], "emend", "tiny", 12, guided=True)
    _move(policy, "rewrite", "Rewrote 7 sites.\nExpected 8, found 7.")
    assert "undo" in _choices(policy)
    _move(policy, "undo", "No matching edit to undo.")
    assert "undo" not in _choices(policy)
    _move(policy, "write", "No change.")
    assert "undo" not in _choices(policy)


def test_guided_policy_does_not_change_a_prior_request_after_more_steps():
    from benchmarks.local_mcp import Policy

    policy = Policy(example("lean")["initial"], "emend", "tiny", 17, guided=True)
    first = policy.request()
    previous = deepcopy(first)
    _move(policy, "goals", "⊢ True")
    assert policy.request() != previous
    assert first == previous
    assert first["messages"] == policy.request()["messages"][:2]


def test_local_subsets_are_reconstructed_from_the_seed_and_stay_in_split():
    from benchmarks.agent.curriculum import digest
    from benchmarks.local_mcp import subset

    header = dict(split="train", seed=420283)
    task = "python/migration/load_8"
    assert [t.id for t in subset(header | {"task": task})] == [task]
    cases = subset(header | {"per_suite": 4})
    assert len(cases) == 56
    assert all(t.split == "train" for t in cases)
    assert set(Counter((t.language, t.suite) for t in cases).values()) == {4}
    assert digest(sorted(t.id for t in cases)) == "8b5cf27af640f57b46c36e98df634ec1763b8dbf95dd133f24b1c9962e72f853"
    assert len(subset(dict(split="test", seed=437197))) == 194
    assert len(subset(dict(split="challenge", seed=437453))) == 73
    for bad in (dict(task=task, split="test"), dict(task=task, per_suite=1),
                dict(task="made-up"), dict(per_suite=0), dict(per_suite=True)):
        with pytest.raises(ValueError):
            subset(header | bad)
