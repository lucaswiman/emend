"""Protocol checks for comparisons of two frozen MCP implementations."""
from collections import Counter
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def repo(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))


def test_order_is_balanced_per_split_language_and_suite():
    from benchmarks.compare_mcp import schedule
    from benchmarks.agent.curriculum import select

    tasks = [t for split in ("train", "dev", "test") for t in select(split=split)]
    planned = schedule(tasks, 8817)
    assert sorted(p["id"] for p in planned) == sorted(t.id for t in tasks)
    assert planned == schedule(tasks[::-1], 8817)
    assert planned != schedule(tasks, 8818)
    imbalance = Counter()
    for p in planned:
        assert sorted(p["order"]) == ["after", "before"]
        imbalance[p["split"], p["id"].rsplit("/", 1)[0]] += 1 if p["order"][0] == "before" else -1
    assert max(map(abs, imbalance.values())) <= 1
    with pytest.raises(ValueError, match="Duplicate"):
        schedule([tasks[0], tasks[0]], 9)


def test_starter_pilot_samples_before_balancing_and_never_crosses_splits():
    from benchmarks.compare_mcp import choose

    kwargs = dict(splits=["train"], languages=["python", "rust", "typescript"], per_suite=3)
    first = choose(seed=38, **kwargs)
    assert first == choose(seed=38, **kwargs)
    assert first != choose(seed=39, **kwargs)
    assert all(t.split == "train" and t.language != "lean" for t in first)
    counts = Counter((t.language, t.suite) for t in first)
    assert len(counts) == 11 and set(counts.values()) == {3}


def test_challenge_comparison_does_not_change_the_original_all_schedule():
    from benchmarks.agent.curriculum import digest, release
    from benchmarks.agent.run import LONG
    from benchmarks.compare_mcp import choose, schedule
    from benchmarks.compare_results import _inputs

    splits, seed = ["challenge"], 912
    tasks = choose(splits, seed)
    normal = choose(["train", "dev", "test"], seed)
    assert len(tasks) == 73 and len(normal) == 855
    plan = schedule(tasks, seed)
    header = dict(release=release("challenge"), splits=splits, seed=seed,
                  schedule_hash=digest(plan), budget=LONG)
    assert _inputs(header) == ({t.id: t for t in tasks}, plan)
    # Rerun these tasks in their original order, including which arm goes first.
    subset = plan[2:9:2]
    ids = [p["id"] for p in reversed(subset)]
    assert schedule(tasks, seed, task_ids=ids) == subset
    partial = dict(header, task_ids=sorted(ids), schedule_hash=digest(subset), no_guardian=True)
    assert _inputs(partial) == ({t.id: t for t in tasks if t.id in ids}, subset)
    for invalid in (["missing"], ids * 2, [], {ids[0]: False}, [True], [[]]):
        with pytest.raises(ValueError):
            schedule(tasks, seed, task_ids=invalid)
    with pytest.raises(ValueError):
        _inputs(dict(partial, no_guardian="false"))
    with pytest.raises(ValueError, match="curriculum"):
        _inputs(dict(header, release=release()))


def test_suite_filter_pins_the_complete_stratum_before_sampling():
    from benchmarks.agent.curriculum import digest, release
    from benchmarks.agent.run import LONG
    from benchmarks.compare_mcp import choose, schedule
    from benchmarks.compare_results import _inputs

    selection = dict(suites=["practice", "migration"])
    tasks = choose(["train"], 813, **selection)
    assert Counter(t.suite for t in tasks) == {"practice": 24, "migration": 72}
    assert len(choose(["train"], 813, languages=["lean"], suites=["practice"], per_suite=7)) == 7
    protocol = dict(splits=["train"], seed=813, release=release(), budget=LONG,
                    schedule_hash=digest(schedule(tasks, 813)), selection=selection)
    assert set(_inputs(protocol)[0]) == {t.id for t in tasks}
    with pytest.raises(ValueError, match="assignment"):
        _inputs(dict(protocol, selection=dict(suites=["practice"])))
    with pytest.raises(ValueError, match="missing"):
        choose(["train"], 813, suites=["practice", "missing"])


def test_retry_only_whole_infrastructure_pairs(tmp_path):
    from benchmarks.compare_mcp import run_pair
    order = ["after", "before"]
    seen = []

    def run(arm, directory):
        seen.append(arm)
        directory.mkdir()
        return {"status": "error" if len(seen) == 1 else "timeout"}

    assert run_pair(tmp_path, order, run, retries=1)
    assert seen == order * 2
    assert run_pair(tmp_path, order, run, retries=1)
    assert seen == order * 2
    # Completion and solution status never trigger another try.
    other = tmp_path / "other"
    assert not run_pair(other, order, lambda *_: {"status": "error"}, retries=0)
    assert run_pair(other, order, run, retries=1)
    assert seen == order * 3


def test_no_silent_resume_from_interrupted_pair(tmp_path):
    from benchmarks.compare_mcp import run_pair
    (tmp_path / "0").mkdir()
    with pytest.raises(ValueError, match="incomplete"):
        run_pair(tmp_path, ["before", "after"], lambda *_: pytest.fail(), retries=1)


def _observed(session, tokens, success, status="ok"):
    return dict(session=session, total_tokens=tokens, output=3, cache_read=4, cache_write=1,
                input=tokens - 8, reasoning=2, turns=1, reported_turns=1, provider_levels={"low": 1},
                verified=success, status=status, actions=[])


def test_audit_enforces_isolation_metering_and_complete_pairs():
    from benchmarks.compare_results import validate

    plan = [{"id": "lean/routes/test", "order": ["after", "before"]}]
    after = _observed("A", 30, False)
    pair = dict(plan[0], attempt=0, before=_observed("B", 20, True), after=after)
    with pytest.raises(ValueError):
        validate([], plan, "low")
    assert validate([pair], plan, "low") == ([pair], [])
    for update in (dict(session="B"), dict(total_tokens=29), dict(reported_turns=0),
                   dict(provider_levels={"medium": 1}), dict(status="error"), dict(input=-1)):
        with pytest.raises(ValueError):
            validate([dict(pair, after=after | update)], plan, "low")
    retry = _observed("C", 15, True)
    replaced = dict(pair, attempt=1, before=retry, after=_observed("D", 20, True))
    with pytest.raises(ValueError):
        validate([pair, replaced], plan, "low")
    after["status"] = "error"
    assert validate([pair, replaced], plan, "low") == ([replaced], [pair])
    retry["session"] = "A"
    with pytest.raises(ValueError):
        validate([pair, replaced], plan, "low")


def test_review_settings_apply_to_failed_sessions_and_saved_interruptions():
    from benchmarks.compare_results import validate

    plan = [dict(id="test", order=["before", "after"])]
    before = dict(_observed("A", 20, False), no_guardian=True)
    pair = dict(plan[0], attempt=0, before=before, after=dict(before, session="B"))
    failed = dict(before, session="C", status="error")
    original = dict(pair, before=failed, after=dict(before, session="D"))
    repeat = dict(pair, attempt=1)
    assert validate([original, repeat], plan, "low", no_guardian=True) == ([repeat], [original])
    del failed["no_guardian"]
    with pytest.raises(ValueError, match="sandbox"):
        validate([original, repeat], plan, "low", no_guardian=True)
    # A failed launch can precede creation of a Pi session.
    failed.update(session=None, turns=0)
    assert validate([original, repeat], plan, "low", no_guardian=True) == ([repeat], [original])
    failed["no_guardian"] = False
    with pytest.raises(ValueError, match="sandbox"):
        validate([original, repeat], plan, "low", no_guardian=True)

    event = dict(name="write", client_interruption="review_unavailable", error=True, feedback="digest")
    before["actions"] = [event]
    with pytest.raises(ValueError, match="interruption"):
        validate([pair], plan, "low", no_guardian=True)
    del before["no_guardian"], pair["after"]["no_guardian"]
    assert validate([pair], plan, "low") == ([pair], [])
    for change in (dict(client_interruption="other"), dict(arguments={}), dict(error=False)):
        with pytest.raises(ValueError, match="interruption"):
            validate([dict(pair, before=dict(before, actions=[event | change]))], plan, "low")


def test_proof_reminder_hook_only_continues_one_nonterminal_stop():
    import json
    import shutil
    import subprocess
    from benchmarks.proof_reminder import HOOK

    if not shutil.which("node"):
        pytest.skip("Node is required to execute Pi hooks")
    script = """
let callback
const hook = (await import("data:text/javascript," + encodeURIComponent(SOURCE))).default
function session() {
  hook({on(name, fn) { if (name === "turn_end") callback = fn }})
  return callback
}
const stop = {message: {stopReason: "stop"}, outcome: "completed", entries: [1], toolResults: []}
function result(text, isError = false, toolName = "mcp__emend__prove") {
  return {...stop, toolResults: [{toolName, isError, content: [{type: "text", text}]}]}
}
const rejected = result("Rejected. 1 attempt left.")
for (const event of [result("VERIFIED"), result("Rejected. 0 attempts left.\\nerror"),
                     result("Rejected.", true), result("Rejected.", false, "search")]) {
  const turn = session()
  if (turn(event) || turn(stop)) throw Error("unjustified reminder")
}
const turn = session()
for (const event of [stop, rejected, {...stop, continue: true}, {...stop, outcome: "aborted"},
                     {...stop, message: {stopReason: "length"}}]) {
  if (turn(event)) throw Error("premature reminder")
}
const next = turn(stop)
if (!next.continue || next.entries[0] !== 1 || next.entries[1].type !== "custom_message"
    || turn(rejected) || turn(stop)) throw Error("missing or repeated reminder")
"""
    subprocess.run(["node", "--input-type=module", "-e", script.replace("SOURCE", json.dumps(HOOK))],
                   check=True)


def test_reminder_is_metered_only_after_a_rejected_proof():
    from benchmarks.agent.curriculum import digest
    from benchmarks.compare_results import reminder_summary, validate

    plan = [{"id": "lean/practice/test", "order": ["after", "before"]}]
    prefix = dict(turns=2, calls=1, total_tokens=22)
    rejected = dict(name="prove", error=False, rejected=True, feedback=digest("Rejected. 1 attempt left."))
    accepted = dict(name="prove", error=False, feedback=digest("VERIFIED"))
    after = dict(_observed("A", 45, True), turns=3, reported_turns=3, provider_levels={"low": 3},
                 actions=[rejected, accepted], reminder=prefix)
    pair = dict(plan[0], attempt=0, before=_observed("B", 20, False), after=after)
    assert validate([pair], plan, "low", reminder=True) == ([pair], [])
    assert reminder_summary([pair]) == dict(continued=1, recovered=1, extra_tokens=23)
    with pytest.raises(ValueError, match="reminder"):
        validate([pair], plan, "low")
    with pytest.raises(ValueError, match="reminder"):
        validate([dict(pair, before=after, after=pair["before"])], plan, "low", reminder=True)
    for update in (dict(calls=0), dict(calls=2), dict(turns=3), dict(total_tokens=45), dict(calls=True)):
        with pytest.raises(ValueError, match="reminder"):
            validate([dict(pair, after=dict(after, reminder=prefix | update))], plan, "low", reminder=True)
    for action in [accepted, dict(rejected, error=True), dict(rejected, name="search")]:
        with pytest.raises(ValueError, match="reminder"):
            validate([dict(pair, after=dict(after, actions=[action]))], plan, "low", reminder=True)
    stopped = dict(after, actions=[rejected], verified=False)
    assert validate([dict(pair, after=stopped)], plan, "low", reminder=True)[1] == []
    missing = stopped.copy()
    del missing["reminder"]
    for invalid in (missing, dict(after, reminder=dict(prefix, turns=1)),
                    dict(after, actions=[rejected, rejected]), dict(after, verified=False)):
        with pytest.raises(ValueError, match="reminder"):
            validate([dict(pair, after=invalid)], plan, "low", reminder=True)
    # A budget interruption can occur before a voluntary stop.
    interrupted = dict(missing, status="timeout")
    assert validate([dict(pair, after=interrupted)], plan, "low", reminder=True)[1] == []


def test_savings_include_failed_episodes_and_distinguish_common_successes():
    from benchmarks.compare_results import summarize, intervals

    solved = _observed("b0", 40, True)
    solved["actions"] = [
        dict(name="signatures", error=True), dict(name="signatures", error=True),
        dict(name="prove", error=False, rejected=True), dict(name="prove", error=False),
    ]
    failed = _observed("b1", 30, False)
    failed["actions"] = [dict(name="prove", error=None)]
    rows = [
        dict(id="0", before=_observed("a0", 50, True), after=solved),
        dict(id="1", before=_observed("a1", 50, True), after=failed),
        dict(id="2", before=_observed("a2", 100, False), after=_observed("b2", 30, True)),
    ]
    result = summarize(rows)
    assert result["after"]["tools"] == {"signatures": 2, "prove": 3}
    assert result["after"]["tool_errors"] == {"signatures": 2}
    assert result["after"]["sessions_with_tool_errors"] == 1
    assert result["after"]["unanswered_calls"] == result["after"]["rejected_proofs"] == 1
    assert result["before"]["total_tokens"] == 200 and result["after"]["total_tokens"] == 100
    assert result["before"]["solved"] == result["after"]["solved"] == 2
    assert result["before"]["tokens_per_solve"] == 100
    assert result["after"]["tokens_per_solve"] == 50
    assert summarize(rows[1:2])["after"]["tokens_per_solve"] is None
    assert result["wins"] == result["losses"] == result["both"] == 1
    assert result["savings_pct"] == 50 and result["common_savings_pct"] == 20
    assert summarize(rows[1:])["common_savings_pct"] is None
    families = {"0": "same", "1": "same", "2": "other"}
    estimates = intervals(rows, families, draws=500)
    assert estimates == intervals(rows[::-1], families, draws=500)
    assert estimates["families"] == 2 and estimates["savings_pct"] == [30, 70]
    assert estimates["common_savings_pct"] == [20, 20]
    assert intervals(rows[1:], families, draws=100)["common_savings_pct"] is None


def test_lean_progress_counts_all_calls_up_to_the_first_verified_submission():
    from types import SimpleNamespace
    from benchmarks.agent.curriculum import digest
    from benchmarks.compare_results import report

    query = dict(name="lookup", error=False, feedback=digest("No matches"))
    accepted = dict(name="prove", error=False, arguments={"proof": "by rfl"}, feedback=digest("VERIFIED"))
    failed = dict(accepted, error=True)
    early = dict(_observed("a", 40, True), submission="by rfl", actions=[query] * 3 + [accepted, query])
    late = dict(_observed("b", 50, True), submission="by rfl", actions=[query] * 3 + [failed, accepted])
    miss = dict(_observed("c", 30, False), submission=None, actions=[failed])
    pairs = [dict(id="i", attempt=0, before=early, after=late),
             dict(id="j", attempt=0, before=miss, after=miss)]
    tasks = {i: SimpleNamespace(id=i, language="lean", suite="routes" if i == "i" else "standalone",
                                mathlib_only=i == "j", family=i, split="test")
             for i in ("i", "j")}
    header = dict(model="m", thinking="low", release="r")
    groups = report(header, tasks, pairs, [])["groups"]
    lean = groups["lean"]
    assert groups["mathlib"]["pairs"] == groups["lean-project"]["pairs"] == 1
    assert groups["mathlib"]["before"]["tokens_per_solve"] is None
    assert groups["lean-project"]["before"]["tokens_per_solve"] == 40
    assert groups["mathlib"]["before"]["verified_by_call"]["4"] == 0
    assert groups["lean-project"]["before"]["verified_by_call"]["4"] == 1
    assert lean["before"]["verified_by_call"]["4"] == 1
    assert lean["after"]["verified_by_call"]["4"] == 0
    for side in ("before", "after"):
        assert lean[side]["verified_by_call"]["8"] == lean[side]["verified_by_call"]["40"] == 1
    interrupted = dict(miss, actions=[
        dict(name="prove", error=True, client_interruption="review_unavailable", feedback=digest("Lost")),
    ])
    revised = report(header, tasks, [pairs[0], dict(pairs[1], after=interrupted)], [])
    assert revised["all"]["pairs"] == 2
    assert revised["groups"]["uninterrupted"]["pairs"] == 1
    assert revised["interrupted_pairs"] == 1
    assert revised["groups"]["uninterrupted"]["before"]["total_tokens"] == 40
    late["submission"] = "by simp"
    with pytest.raises(ValueError, match="proof"):
        report(header, tasks, pairs, [])


def test_reports_keep_retry_costs_and_check_session_isolation_across_studies():
    from types import SimpleNamespace
    from benchmarks.compare_results import report, session_count

    header = dict(model="m", thinking="low", release="r")
    tasks = {"i": SimpleNamespace(id="i", suite="migration", language="rust", family="f",
                                  split="test", files={"public.json": "{}"})}
    active = dict(id="i", attempt=1, before=_observed("a", 40, True), after=_observed("b", 30, True))
    retry = dict(id="i", attempt=0, before=_observed("x", 11, False, "error"), after=_observed("y", 28, False))
    study = header, tasks, [active], [retry]
    opt_out = report(dict(header, no_guardian=True, task_ids=["i"]), tasks, [active], [])
    assert opt_out["no_guardian"] is True and opt_out["task_ids"] == ["i"]
    assert opt_out["interrupted_pairs"] == 0
    result = report(*study)
    assert result["groups"]["test/rust"]["savings_pct"] == 25
    assert result["groups"]["programs"] == result["groups"]["file"] == result["groups"]["rust"]
    tasks["i"].files["public.json"] = '{"kind":"stdio"}'
    second = report(*study)
    assert "file" not in second["groups"]
    assert second["groups"]["stdio"] == result["groups"]["programs"]
    assert result["groups"]["rust"]["ci95"]["common_savings_pct"] == [25, 25]
    assert result["discarded_tokens"] == {"before": 11, "after": 28}
    assert result["retry_sensitivity"] == {
        "replaced_tasks": 1, "first_solved": {"before": 0, "after": 0},
        "all_recorded_tokens": {"before": 51, "after": 58}, "all_recorded_savings_pct": -13.73,
    }
    assert session_count([study]) == 4
    another = dict(id="i", before=_observed("y", 12, True), after=_observed("z", 44, True))
    with pytest.raises(ValueError, match="session"):
        session_count([study, (header, tasks, [another], [])])


def test_retry_cost_counts_every_pair_but_first_solve_uses_only_attempt_zero():
    from benchmarks.compare_results import retry_sensitivity

    def pair(name, attempt, ok_a, ok_b):
        a = _observed("a", 100, ok_a, "ok" if ok_a else "error")
        b = _observed("b", 80, ok_b, "ok" if ok_b else "error")
        return dict(id=name, attempt=attempt, before=a, after=b)

    rows = [pair("i", 2, True, True), pair("j", 0, True, True)]
    excluded = [pair("i", 0, True, False), pair("i", 1, False, True)]
    excluded[0]["after"]["total_tokens"] = None
    result = retry_sensitivity(rows, excluded)
    assert result["replaced_tasks"] == 1
    assert result["first_solved"] == {"before": 2, "after": 1}
    assert result["all_recorded_tokens"] == {"before": 400, "after": 240}
    assert result["all_recorded_savings_pct"] == 40


def test_directory_audit_includes_probes_and_reports_real_model_misses(tmp_path):
    import json
    import shutil
    from benchmarks.compare_results import audit_directory, load

    with pytest.raises(ValueError, match="No archives"):
        audit_directory(tmp_path)
    archive = Path(__file__).resolve().parents[2] / "benchmarks/agent/results/mcp"
    paired, probes, projects = "off-dev.jsonl.gz", "extensions-b274031.jsonl", "projects-06766bf.jsonl"
    for name in (paired, probes, projects):
        shutil.copyfile(archive / name, tmp_path / name)
    result = audit_directory(tmp_path)
    assert result["unique_sessions"] == 34 + 38 + 7
    assert result["archives"][probes]["exact_edits"] == 36
    languages = result["archives"][probes]["by_language"]
    assert languages["jinja2"]["exact_edits"] == 4
    assert languages["jinja2"]["sessions"] == 6
    for metric in ("sessions", "exact_edits", "total_tokens"):
        assert sum(group[metric] for group in languages.values()) == result["archives"][probes][metric]
    assert result["archives"][projects]["sessions"] == 7
    assert result["archives"][paired]["pairs"] == 17

    # Copy a real gym session id into a different kind of archive.
    path = tmp_path / probes
    data = list(map(json.loads, path.read_text().splitlines()))
    data[1]["session"] = load(tmp_path / paired)[2][0]["before"]["session"]
    path.write_text("".join(json.dumps(row) + "\n" for row in data))
    with pytest.raises(ValueError, match="session"):
        audit_directory(tmp_path)


def test_export_checks_fixture_hashes_and_preserves_only_public_actions(tmp_path):
    import json
    from benchmarks.agent.curriculum import select, release
    from benchmarks.agent.run import sha, system, LONG
    from benchmarks.compare_results import read_trial

    task = select(language="python", split="dev")[0]
    settings = dict(seed=123, model="m", thinking="low", budget=LONG, release=release())
    runtime = {"implementation": "v"}
    manifest = dict(settings, jobs=1, schedule=[[task.name, "emend"]], suite=task.suite,
                    runtime=runtime, index_sha256=None)
    header = dict(settings, implementations={"after": "v"}, runtimes={})
    row = dict(_observed("private-session", 30, False), model="m", thinking="low", arm="emend",
               split=task.split, language=task.language, task=task.name, budget=LONG, family=task.family,
               seconds=1.4, start=sha(task.files), end=sha(task.files), system=system(task, LONG, presentation="read"),
               task_hash=sha([task.prompt, task.tests]), files=task.files, text="private-answer",
               calls=[dict(tool="mcp__emend__read", args={}, result="public feedback", error=False)])
    trial = tmp_path / (task.name + "-emend")
    trial.mkdir()
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    (trial / "result.json").write_text(json.dumps(row))
    saved = read_trial(tmp_path, task, "after", header)
    assert "private" not in str(saved)
    assert saved["actions"][0]["name"] == "read"
    with pytest.raises(ValueError, match="sandbox"):
        read_trial(tmp_path, task, "after", dict(header, no_guardian=True))
    (trial / "result.json").write_text(json.dumps(dict(row, no_guardian=True)))
    with pytest.raises(ValueError, match="sandbox"):
        read_trial(tmp_path, task, "after", header)
    opt_in = dict(header, no_guardian=True)
    assert read_trial(tmp_path, task, "after", opt_in)["no_guardian"] is True
    interrupted = dict(tool="mcp__emend__read", args={"offset": 3}, error=True,
                       result="Guardian could not review this mcp__emend__read call, so it was blocked: offline")
    (trial / "result.json").write_text(json.dumps(dict(row, calls=[interrupted])))
    event, = read_trial(tmp_path, task, "after", header)["actions"]
    assert "arguments" not in event and event["client_interruption"] == "review_unavailable"
    (trial / "result.json").write_text(json.dumps(dict(row, no_guardian=True, calls=[interrupted])))
    with pytest.raises(ValueError, match="Guardian"):
        read_trial(tmp_path, task, "after", opt_in)
    for key in ("system", "task_hash", "end", "model", "arm"):
        (trial / "result.json").write_text(json.dumps({**row, key: "wrong"}))
        with pytest.raises(ValueError):
            read_trial(tmp_path, task, "after", header)
    runtime["implementation"] = "stale"
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    (trial / "result.json").write_text(json.dumps(row))
    with pytest.raises(ValueError):
        read_trial(tmp_path, task, "after", header)


def test_lower_effort_requires_confirmation_on_each_turn_of_the_correct_arm():
    from benchmarks.compare_results import validate

    plan = [{"id": "python/code/one", "order": ["after", "before"]}]
    after = _observed("B", 20, True)
    pair = dict(plan[0], attempt=0, before=_observed("A", 21, True), after=after)
    levels = {"before": "low", "after": "off"}
    with pytest.raises(ValueError, match="provider level"):
        validate([pair], plan, levels)
    after["provider_levels"] = {"none": 1}
    with pytest.raises(ValueError, match="provider level"):
        validate([pair], plan, levels)
    after["reasoning"] = 0
    assert validate([pair], plan, levels) == ([pair], [])
    after["proof_stop_requests"] = 2
    with pytest.raises(ValueError, match="provider"):
        validate([pair], plan, levels)
    del after["proof_stop_requests"]
    with pytest.raises(ValueError, match="provider level"):
        validate([pair], plan, {"before": "off", "after": "low"})
    for extra in ({"low": 1}, {"none": 1, "low": 1}, {}):
        after.update(turns=2, reported_turns=2, provider_levels=extra)
        with pytest.raises(ValueError, match="provider level"):
            validate([pair], plan, levels)


@pytest.mark.parametrize("control", ["emend", "raw", "reminder"])
@pytest.mark.parametrize("split", ["dev", "challenge"])
def test_arm_specific_protocol_keeps_original_order_and_pins_launcher(tmp_path, monkeypatch, control, split):
    import json
    import sys
    from benchmarks import compare_mcp
    from benchmarks.agent.curriculum import release

    monkeypatch.setattr(compare_mcp, "launcher", lambda: {"pi": "a", "pi-sandbox": "b"})
    def identity(path, *splits):
        assert splits == (split,)
        return path.name
    monkeypatch.setattr(compare_mcp, "identity", identity)
    for side in compare_mcp.ARMS:
        target = tmp_path / side / "src/emend"
        target.mkdir(parents=True)
        (target / "pi.py").write_text("# observer")
    root = tmp_path / "study"
    args = ["compare", "--before", str(tmp_path / "before"), "--after", str(tmp_path / "after"),
            "--out", str(root), "--limit", "1", "--after-thinking", "off", "--retries", "2",
            "--split", split]
    if control == "raw":
        task_id = compare_mcp.choose([split], 8817)[0].id
        args.extend(["--before-env", control, "--task-id", task_id, "--no-guardian"])
    if control == "reminder":
        args.extend(["--after-reminder", "--languages", "lean"])
    monkeypatch.setattr(sys, "argv", args)
    sent = {}

    def fake_runner(path, code, *flags):
        from subprocess import CompletedProcess
        assert flags[2] == ("--no-guardian" if control == "raw" else "")
        sent[path.name] = flags[flags.index("--thinking") + 1]
        arm = flags[flags.index("--arms") + 1]
        assert arm == ("raw" if path.name == "before" and control == "raw" else "emend")
        if control == "reminder" and path.name == "after":
            assert Path(flags[1]).name == "proof_reminder.py"
        else:
            assert flags[1] == ""
        directory = Path(flags[flags.index("--out") + 1]) / (flags[flags.index("--tasks") + 1] + "-" + arm)
        directory.mkdir(parents=True)
        result = _observed(path.name, 30, True)
        if path.name == "after":
            result.update(provider_levels={"none": 1}, reasoning=0)
        (directory / "result.json").write_text(json.dumps(result))
        return CompletedProcess([], 0, "", "")

    monkeypatch.setattr(compare_mcp, "checkout", fake_runner)
    assert compare_mcp.main() == 0
    header = json.loads((root / "protocol.json").read_bytes())
    assert sent == header["thinking"] == {"before": "low", "after": "off"}
    assert header["release"] == release(split)
    assert {p["split"] for p in header["schedule"]} == {split}
    assert header.get("environments", {}).get("before", "emend") == ("raw" if control == "raw" else "emend")
    assert ("after_reminder" in header) == (control == "reminder")
    assert header["launcher"] == compare_mcp.launcher()
    if control == "raw":
        assert header["no_guardian"] is True and header["task_ids"] == [task_id]
        assert header["splits"] == [split]
        assert len(header["schedule"]) == 1 and header["schedule"][0]["id"] == task_id
        monkeypatch.setattr(sys, "argv", [*args[:-1], "--resume"])
        with pytest.raises(SystemExit):
            compare_mcp.main()
    else:
        assert "no_guardian" not in header
    monkeypatch.setattr(sys, "argv", [*args, "--resume"])
    monkeypatch.setattr(compare_mcp, "launcher", lambda: {"pi": "different"})
    with pytest.raises(SystemExit):
        compare_mcp.main()


def test_targeted_export_rebuilds_selection_before_narrowing_splits(monkeypatch, tmp_path):
    import json
    from benchmarks import compare_mcp, compare_results
    from benchmarks.agent.curriculum import release
    from benchmarks.agent.run import LONG

    splits, seed = ["dev", "test", "train"], 837421
    selected = {"suites": ["topology", "migration"]}
    tasks = compare_mcp.choose(splits, seed, **selected)
    chosen = next(t for t in tasks if t.split == "train")
    plan = compare_mcp.schedule(tasks, seed, task_ids=[chosen.id])
    header = dict(splits=splits, selection=selected, task_ids=[chosen.id], schedule=plan,
                  release=release(), budget=LONG, seed=seed, thinking="low")
    (tmp_path / "protocol.json").write_text(json.dumps(header))
    d = tmp_path / "0/0"
    d.mkdir(parents=True)
    (d / "status.json").write_text(json.dumps(dict.fromkeys(plan[0]["order"], "ok")))
    monkeypatch.setattr(compare_results, "read_trial", lambda p, t, a, h: _observed(a, 10, True))
    output = tmp_path / "targeted.jsonl.gz"
    compare_results.export(tmp_path, output)
    restored, by_id, _, _ = compare_results.load(output)
    assert restored["splits"] == splits and list(by_id) == [chosen.id]


def test_optional_sandbox_flag_reaches_only_the_isolated_pi_client(monkeypatch, tmp_path):
    import sys
    from benchmarks import compare_mcp
    from benchmarks.agent import run

    observer = tmp_path / "observer.py"
    observer.write_text("def run_agent(args, **kwargs): return dict(args=args, **kwargs)\n")
    monkeypatch.setattr(run, "run_agent", None)
    prefix = ["pi-sandbox", "--ro", "ipc", "--mcp", "emend=bridge", "--"]

    def launch():
        assert sys.argv == ["compare", "--long"]
        result = run.run_agent([*prefix, "--print"], timeout=123)
        assert result["args"] == ["pi-sandbox", "--no-guardian", *prefix[1:], "--print"]
        assert result["timeout"] == 123
        assert result["no_guardian"] is True
        for unsafe in (["pi", "--"], ["pi-sandbox", "--rw", "project", "--"]):
            with pytest.raises(ValueError):
                run.run_agent(unsafe)
        return 0

    monkeypatch.setattr(sys, "argv", ["compare", str(observer), "", "--no-guardian", "--long"])
    monkeypatch.setattr(run, "main", launch)
    with pytest.raises(SystemExit) as stopped:
        exec(compare_mcp._OBSERVER, {})
    assert stopped.value.code == 0


def test_pi_preflight_requires_the_exact_client_error_and_matching_schema():
    from benchmarks.agent.curriculum import digest
    from benchmarks.replay_mcp import pi_field_error

    schema = {"type": "object", "properties": {"source": {"type": "string"}},
              "required": ["source"], "additionalProperties": False}
    text = ('Validation failed for tool "mcp__emend__write":\n'
            '  - source: missing\n  - old: unknown field\n\nReceived arguments:\n{\n  "old": "hello"\n}')
    event = dict(name="write", arguments={"old": "hello"}, error=True, feedback=digest(text))
    assert pi_field_error(event, schema)
    assert not pi_field_error(dict(event, error=False), schema)
    assert not pi_field_error(dict(event, feedback=digest(text + "more")), schema)
    assert not pi_field_error(event, dict(schema, additionalProperties=True))
    assert not pi_field_error(dict(event, arguments={"source": "hello"}), schema)


def test_pi_preflight_verifies_the_array_limit_from_the_tool_schema():
    from benchmarks.agent.curriculum import digest
    from benchmarks.replay_mcp import check_feedback

    text = ('Validation failed for tool "mcp__emend__signatures":\n'
            '  - names: expected at most 2 items\n\nReceived arguments:\n'
            '{\n  "names": [\n    "A",\n    "B",\n    "C"\n  ]\n}')
    event = dict(name="signatures", arguments={"names": ["A", "B", "C"]}, error=True, feedback=digest(text))
    schema = {"properties": {"names": {"type": "array", "maxItems": 2}}}
    assert check_feedback(1, event, "rejected", True, {"signatures": schema}) == 1
    with pytest.raises(ValueError, match="different feedback"):
        check_feedback(1, event, "accepted", False, {"signatures": schema})
    schema["properties"]["names"]["maxItems"] = 3
    with pytest.raises(ValueError, match="different feedback"):
        check_feedback(1, event, "rejected", True, {"signatures": schema})


def test_client_preflight_never_skips_later_feedback_or_grading(monkeypatch):
    from types import SimpleNamespace
    from benchmarks.agent.curriculum import digest
    from benchmarks import replay_mcp

    recorded = dict(name="write", arguments={}, error=True, feedback=digest(
        'Validation failed for tool "mcp__emend__write":\n  - source: missing\n\nReceived arguments:\n{}'))
    later = dict(name="write", arguments={"source": "x"}, error=False, feedback=digest("OK"))
    row = dict(actions=[recorded, later], verified=True, submission="x")
    task = SimpleNamespace(language="python", id="i", suite="s", split="test", files={}, tests='{"file": "a.py"}')
    budget = {"max_calls": 40, "attempts": 16}

    class Env:
        def __init__(self, **kwargs):
            self._record = {"runtime": {}}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def reset(self, **kw):
            return {"tools": [dict(name="write", inputSchema={"required": ["source"]})]}, {}

        def step(self, action):
            if action["name"] == "finish":
                return {}, 1, True, False, {}
            valid = bool(action["arguments"])
            return {"error": not valid, "result": "OK" if valid else "Bad arguments."}, 0, False, False, {}

        def trace(self):
            return {"submission": digest([{"a.py": "x"}, None])}

    monkeypatch.setattr(replay_mcp, "EmendEnv", Env)
    with pytest.raises(ValueError, match="call 1"):
        replay_mcp.play(task, row, 1, budget, {})
    assert replay_mcp.play(task, row, 1, budget, {}, pi_client=True) == replay_mcp.Replay(preflight=1)
    with pytest.raises(ValueError, match="submission"):
        replay_mcp.play(task, dict(row, submission="y"), 1, budget, {}, pi_client=True)
    later["feedback"] = digest("Different")
    with pytest.raises(ValueError, match="call 2"):
        replay_mcp.play(task, row, 1, budget, {}, pi_client=True)


@pytest.mark.parametrize("status", ["call_limit", "output_limit", "timeout"])
def test_pi_program_limit_retains_zero_credit_and_checks_the_actual_file(monkeypatch, status):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from benchmarks import replay_mcp
    from benchmarks.agent.curriculum import digest

    task = SimpleNamespace(language="rust", id="i", suite="s", split="test", files={}, tests='{"file":"a.rs"}')
    budget = dict(max_calls=1 if status == "call_limit" else 40, attempts=16)
    event = dict(name="write", arguments={"source": "x"}, error=False, feedback=digest("OK"))
    row = dict(actions=[event], verified=False, submission="x", status=status)
    factory = MagicMock()
    env = factory.return_value.__enter__.return_value
    env._record = {"runtime": {}}
    env.reset.return_value = (dict(tools=[]), {})
    env.trace.return_value = dict(submission=digest([{"a.rs": "x"}, None]))
    result = {"result": "OK", "error": False}

    def step(action):
        if action["name"] == "finish":
            return {}, 1, True, False, {}
        cut = budget["max_calls"] == 1
        return result, float(cut), False, cut, {}

    env.step.side_effect = step
    monkeypatch.setattr(replay_mcp, "EmendEnv", factory)
    with pytest.raises(ValueError, match="reward"):
        replay_mcp.play(task, row, 1, budget, {})
    replay = replay_mcp.play(task, row, 1, budget, {}, pi_client=True)
    assert replay.budget_pass and not row["verified"]
    for changes in (dict(status="ok"), dict(status="other"), dict(verified=True), dict(submission="different")):
        with pytest.raises(ValueError):
            replay_mcp.play(task, dict(row, **changes), 1, budget, {}, pi_client=True)
    # Ordinary failures still reproduce exactly, even at a limit.
    env.step.side_effect = lambda action: (result, 0, action["name"] == "finish", status == "call_limit", {})
    assert replay_mcp.play(task, row, 1, budget, {}, pi_client=True) == replay_mcp.Replay()
    env.step.side_effect = step
    if status == "call_limit":
        budget["max_calls"] = 40
        with pytest.raises(ValueError):
            replay_mcp.play(task, row, 1, budget, {}, pi_client=True)
    event["feedback"] = digest("different")
    with pytest.raises(ValueError, match="call 1"):
        replay_mcp.play(task, row, 1, budget, {}, pi_client=True)


def test_interrupted_proposal_is_never_dispatched_and_only_the_prefix_is_checked(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from benchmarks import replay_mcp
    from benchmarks.agent.curriculum import digest

    task = SimpleNamespace(language="lean", id="i", suite="s", split="test", files={})
    budget = dict(max_calls=40, attempts=16)
    actions = [
        dict(name="goals", arguments={}, error=False, feedback=digest("Goal")),
        dict(name="prove", client_interruption="review_unavailable", error=True, feedback=digest("Outage")),
    ]
    row = dict(actions=actions, verified=False, submission=None)
    env = MagicMock()
    env._record = {"runtime": {}}
    env.reset.return_value = (dict(tools=[]), {})
    env.step.side_effect = [({"result": "Goal", "error": False}, 0, False, False, {}), ({}, 0, True, False, {})]
    env.trace.return_value = dict(submission=digest([{}, None]))
    factory = MagicMock()
    factory.return_value.__enter__.return_value = env
    monkeypatch.setattr(replay_mcp, "EmendEnv", factory)
    with pytest.raises(ValueError, match="interruption"):
        replay_mcp.play(task, row, 1, budget, {})
    assert replay_mcp.play(task, row, 1, budget, {}, pi_client=True) == replay_mcp.Replay(interrupted=True)
    assert [c.args[0]["name"] for c in env.step.call_args_list] == ["goals", "finish"]
    env.step.side_effect = [({"result": "Goal", "error": False}, 0, False, False, {}), ({}, 1, True, False, {})]
    with pytest.raises(ValueError, match="reward"):
        replay_mcp.play(task, dict(row, actions=actions[:1], status="timeout"), 1, budget, {}, pi_client=True)
    actions[-1]["arguments"] = {}
    with pytest.raises(ValueError, match="interruption"):
        replay_mcp.play(task, row, 1, budget, {}, pi_client=True)


@pytest.mark.parametrize("suite", ["basic", "selective"])
def test_live_examples_cover_every_extension_and_require_actual_edits(suite):
    from emend.language_registry import get_all_languages, get_extensions
    from emend.emend_core import validate_syntax
    from benchmarks.mcp_examples import cases, passed

    cases_by_id = list(cases(suite))
    expected = {(scope, "sample." + ext) for scope in ("file", "project")
                for lang in get_all_languages() for ext in get_extensions(lang)}
    assert {(c.scope, c.name) for c in cases_by_id} == expected
    assert len(cases_by_id) == len(expected)
    for case in cases_by_id:
        assert case.source != case.expected
        assert case.name in case.prompt
        ext = case.name.split(".")[-1]
        assert validate_syntax(case.source, ext, fragment=False)
        result = dict(status="ok", source=case.expected, files=[case.name])
        assert passed(case, result)
        assert not passed(case, dict(result, source=case.source))
        assert not passed(case, dict(result, source=case.expected.rstrip()))
        assert not passed(case, dict(result, files=[case.name, "extra.py"]))
        assert not passed(case, dict(result, status="timeout"))


def test_discovery_requires_finding_code_without_a_filename(tmp_path):
    from benchmarks.mcp_examples import cases, passed
    from emend.language_registry import get_all_languages, get_extensions
    from emend.transform import replace_pattern

    tasks = list(cases("discovery"))
    assert {case.name for case in tasks} == {"sample." + ext for lang in get_all_languages()
                                             for ext in get_extensions(lang)}
    for case in tasks:
        assert case.scope == "project" and case.name not in case.prompt
        target = tmp_path / case.name
        target.write_text(case.source)
        _, count = replace_pattern("archive", "catalog", str(target), strict=True, apply=True)
        assert count == 2
        assert "archive" in case.expected
        assert passed(case, dict(status="ok", source=target.read_text(), files=[case.name])), case.name


def test_each_selective_edit_has_a_single_structural_solution(tmp_path):
    from benchmarks.mcp_examples import cases
    from emend.language_registry import detect_language
    from emend.transform import replace_pattern

    rules = {lang: ("old($X)", "modern($X, 1)") for lang in ("python", "typescript", "rust")}
    rules.update(lean=("inc $X", "step $X"), sql=("lower($X)", "upper($X)"),
                 html=("<p>$...X</p>", "<strong>$...X</strong>"), css=(".old", ".fresh"),
                 jinja2=("old", "modern"), datalog=("old($X).", "current($X)."))
    for case in cases("selective"):
        if case.scope == "project":
            path = tmp_path / case.name
            path.write_text(case.source)
            language = detect_language(path)
            assert language is not None, case.name
            _, count = replace_pattern(*rules[language], str(path), strict=True, apply=True)
            assert count == 2 and path.read_text() == case.expected, case.name


def test_example_audit_rejects_duplicate_or_incomplete_sessions():
    from benchmarks.mcp_examples import cases, audit

    rows = [dict(_observed(str(i), 120, True), scope=c.scope, name=c.name, source=c.expected, files=[c.name])
            for i, c in enumerate(cases())]
    assert audit(rows)
    assert not audit(rows, suite="selective")
    with pytest.raises(ValueError, match="provider level"):
        audit(rows, "off")
    assert audit([dict(r, provider_levels={"none": 1}, reasoning=0) for r in rows], "off")
    with pytest.raises(ValueError):
        audit(rows[:-1])
    with pytest.raises(ValueError):
        audit([dict(rows[0], session=rows[1]["session"]), *rows[1:]])
    with pytest.raises(ValueError):
        audit([dict(rows[0], reported_turns=0), *rows[1:]])
    with pytest.raises(ValueError, match="session"):
        audit([dict(rows[0], session=""), *rows[1:]])
    with pytest.raises(ValueError, match="mixed"):
        audit([dict(rows[0], calls=[["read", False]], mixed_edits=1), *rows[1:]])


@pytest.mark.parametrize("presentation", ["direct", "repair", "guided"])
def test_control_export_checks_the_unassisted_prompt(tmp_path, presentation):
    import json
    from benchmarks.agent.curriculum import select, release
    from benchmarks.agent.run import sha, system, task_prompt, LONG
    from benchmarks.compare_results import read_trial

    task = select(language="python", suite="migration", split="train")[0]
    settings = dict(seed=123, model="m", thinking="low", budget=LONG, release=release())
    manifest = dict(settings, jobs=1, schedule=[[task.name, "raw"]], suite=task.suite,
                    runtime={"implementation": "v"}, index_sha256=None)
    header = dict(settings, implementations={"before": "v"}, runtimes={},
                  environments={"before": "raw", "after": "emend"})
    row = dict(_observed("control", 30, False), model="m", thinking="low", arm="raw",
               split=task.split, language=task.language, task=task.name, budget=LONG, family=task.family,
               seconds=1.4, start=sha(task.files), end=sha(task.files),
               system=system(task, LONG, presentation=presentation),
               task_hash=sha([task.prompt, task.tests]), files=task.files, calls=[],
               prompt_hash=sha(task_prompt(task, "raw")), presentation=presentation)
    trial = tmp_path / (task.name + "-raw")
    trial.mkdir()
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    (trial / "result.json").write_text(json.dumps(row))
    assert read_trial(tmp_path, task, "before", header)["verified"] is False
    row["prompt_hash"] = sha(task_prompt(task, "emend"))
    (trial / "result.json").write_text(json.dumps(row))
    with pytest.raises(ValueError, match="prompt"):
        read_trial(tmp_path, task, "before", header)


def test_export_preserves_the_key_order_echoed_by_pi_before_tool_execution(tmp_path, monkeypatch):
    import json
    from benchmarks import compare_results
    from benchmarks.replay_mcp import pi_field_error
    from benchmarks.agent.curriculum import digest

    order = ["before", "after"]
    plan = [{"id": "x", "order": order}]
    archive = tmp_path / "trial.jsonl.gz"
    root = tmp_path / "run"
    folder = root / "0/0"
    folder.mkdir(parents=True)
    (root / "protocol.json").write_text(json.dumps(dict(schedule=[dict(plan[0], split="train")], thinking="low")))
    (folder / "status.json").write_text(json.dumps(dict.fromkeys(order, "ok")))
    monkeypatch.setattr(compare_results, "_inputs", lambda header: ({"x": None}, plan))

    def trial(path, task, arm, header):
        event = dict(name="write", arguments={"old": "a", "new": "b"}, error=True, feedback=digest(
            'Validation failed for tool "mcp__emend__write":\n  - source: missing\n'
            '  - old: unknown field\n  - new: unknown field\n\nReceived arguments:\n'
            '{\n  "old": "a",\n  "new": "b"\n}'))
        return dict(_observed(arm, 30, True), actions=[event])

    monkeypatch.setattr(compare_results, "read_trial", trial)
    compare_results.export(root, archive)
    _, _, [pair], _ = compare_results.load(archive)
    assert pi_field_error(pair["after"]["actions"][0], dict(
        properties={"source": {"type": "string"}}, required=["source"], additionalProperties=False))


def test_pi_can_receive_a_refusal_after_the_last_gym_attempt_but_no_extra_grade(monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from benchmarks.agent.curriculum import digest, select
    from benchmarks import replay_mcp

    task = select(language="lean", suite="workbook", split="train")[0]
    budget = {"max_calls": 2, "attempts": 1}
    rejected = "Rejected. 0 attempts left."
    closed = "No submissions remaining."

    def event(text):
        return dict(name="prove", arguments={"proof": "by skip"}, error=False, feedback=digest(text))

    actions = [event(rejected), event(closed)]
    row = dict(actions=actions, verified=False, submission=None)
    factory = MagicMock()
    env = factory.return_value.__enter__.return_value
    env.reset.return_value = ({"tools": [dict(name="prove", inputSchema={})]}, {})
    env._record = {"runtime": {}}
    env.step.return_value = (dict(result=rejected, error=False), 0, False, True, {})
    env.trace.return_value = {"submission": digest([task.files, None])}
    monkeypatch.setattr(replay_mcp, "EmendEnv", factory)

    answers = [rejected, closed]
    calls = []

    @contextmanager
    def session(folder, selected, arm, index, limits):
        assert selected == task and arm == "raw" and limits == budget
        assert (folder / "Task.lean").is_file()
        response = iter(answers)

        def call(name, arguments):
            calls.append((name, arguments))
            return next(response), False

        yield SimpleNamespace(call=call)

    monkeypatch.setattr(replay_mcp, "session", session)
    with pytest.raises(ValueError, match="after termination"):
        replay_mcp.play(task, row, 3, budget, {})
    env.step.reset_mock()
    replay = replay_mcp.play(task, row, 3, budget, {}, pi_client=True, environment="raw")
    assert replay == replay_mcp.Replay(extra=1)
    env.step.assert_called_once()
    assert calls == [("prove", {"proof": "by skip"})] * 2
    actions[1] = event("VERIFIED")
    with pytest.raises(ValueError, match="call 2"):
        replay_mcp.play(task, row, 3, budget, {}, pi_client=True, environment="raw")
    answers[1] = "VERIFIED"
    with pytest.raises(ValueError, match="after termination"):
        replay_mcp.play(task, row, 3, budget, {}, pi_client=True, environment="raw")
    with pytest.raises(ValueError, match="after termination"):
        replay_mcp.play(task, row, 3, dict(budget, max_calls=1), {}, pi_client=True, environment="raw")


def test_cross_build_replay_pins_the_compared_build_and_keeps_every_other_runtime_field(monkeypatch, capsys):
    import sys
    from benchmarks import replay_mcp
    from benchmarks.agent.isolate import _implementation
    from benchmarks.compare_results import load

    path = Path(replay_mcp.__file__).parent / "agent/results/mcp/direct-train.jsonl.gz"
    header, tasks, rows, _ = load(path)
    task = tasks[rows[0]["id"]]
    args = ["replay", str(path), "--arm", "after", "--task", task.id]
    checked = []

    def play(task, row, seed, budget, runtime, **kwargs):
        checked.append(runtime)
        return replay_mcp.Replay()

    monkeypatch.setattr(replay_mcp, "play", play)
    monkeypatch.setattr(sys, "argv", args)
    assert replay_mcp.main() == 0
    assert "exact RL replays" in capsys.readouterr().out
    args.extend(["--compare-build", "wrong"])
    with pytest.raises(SystemExit):
        replay_mcp.main()
    assert "implementation" in capsys.readouterr().err
    args[-1] = _implementation()
    assert replay_mcp.main() == 0
    assert "comparison build" in capsys.readouterr().out
    assert checked == [dict(header["runtimes"][task.language], implementation=sha)
                       for sha in (header["implementations"]["after"], args[-1])]


def test_project_replay_requires_the_recorded_runtime_and_complete_suite(tmp_path, monkeypatch, capsys):
    import json
    from benchmarks import replay_projects
    from benchmarks.agent.curriculum import digest

    archive = Path(replay_projects.__file__).parent / "agent/results/mcp/projects-3b1552f.jsonl"
    header, *rows = map(json.loads, archive.read_bytes().splitlines())
    monkeypatch.setattr(replay_projects, "_implementation", lambda: "other")
    with pytest.raises(ValueError, match="runtime"):
        replay_projects.load(archive)
    with pytest.raises(ValueError, match="comparison build"):
        replay_projects.load(archive, compare_build="wrong")
    assert replay_projects.load(archive, compare_build="other") == rows
    assert f"Recorded build {header['implementation']}, comparison build other" in capsys.readouterr().out
    monkeypatch.setattr(replay_projects, "_implementation", lambda: header["implementation"])
    assert replay_projects.load(archive) == rows
    assert not capsys.readouterr().out
    bad = tmp_path / "changed.jsonl"

    def changed():
        return "\n".join(map(json.dumps, [header, *rows]))

    rows[0]["actions"][0]["tool"] = "wrong"
    bad.write_text(changed())
    with pytest.raises(ValueError, match="digest"):
        replay_projects.load(bad)
    with pytest.raises(ValueError, match="digest"):
        replay_projects.load(bad, compare_build=header["implementation"])
    rows[-1] = rows[0]
    header["records_hash"] = digest(rows)
    bad.write_text(changed())
    with pytest.raises(ValueError, match="cases"):
        replay_projects.load(bad)


def test_project_replay_preserves_bytes_and_rejects_unexpected_files(tmp_path):
    from benchmarks.replay_projects import stage, check_files

    root = tmp_path / "root"
    root.mkdir()
    files = {"src/client.py": "inc(42)\r\n", ".emend/rules.yaml": "rules: {}\n"}
    for bad in ("../unexpected", "/unexpected", "src/../other.py", "./src/client.py"):
        with pytest.raises(ValueError, match="path"):
            stage(root, {bad: ""})
    stage(root, files)
    check_files(root, files)
    with pytest.raises(ValueError, match="contents"):
        check_files(root, {**files, "src/client.py": "inc(42)\n"})
    for child in ("extra", "link"):
        path = root / child
        if child == "link":
            path.symlink_to("src/client.py")
        else:
            path.touch()
        with pytest.raises(ValueError, match="files"):
            check_files(root, files)
        path.unlink()
