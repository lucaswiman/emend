"""No credentials, network, subprocess runner, or model required for the unit tests."""
import json
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def repo(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))


def test_lake_targets_are_the_union_of_workbook_imports():
    from benchmarks.agent.public_data import project_modules
    from benchmarks.agent.tasks import header

    modules = project_modules()
    assert len(set(modules)) == len(modules) == 52
    assert modules == sorted(modules)
    assert set(modules) == {line.removeprefix("import ") for book in ("Topology", "Routes", "Transfers")
                            for line in header(book).splitlines() if line.startswith("import ")}


def test_missing_typescript_compiler_names_the_required_command(tmp_path, monkeypatch):
    from benchmarks.agent.isolate import offline

    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ValueError, match="tsc"):
        offline(tmp_path, "typescript")


def test_lean_paths_hide_project_and_reject_checkout_mounts(tmp_path, monkeypatch):
    import os
    from benchmarks.agent.isolate import _lean_paths

    mathlib = tmp_path / "deps" / "lib" / "lean"
    tbe = tmp_path / "tbe" / "lib" / "lean"
    (mathlib / "Mathlib").mkdir(parents=True)
    (tbe / "TopologyByExample").mkdir(parents=True)
    monkeypatch.setenv("LEAN_PATH", os.pathsep.join(map(str, (tbe, mathlib))))
    assert _lean_paths(False) == [mathlib]
    assert _lean_paths(True) == [tbe, mathlib]
    monkeypatch.setenv("LEAN_PATH", str(mathlib))
    with pytest.raises(ValueError, match="Topology by Example"):
        _lean_paths(True)
    monkeypatch.setenv("LEAN_PATH", os.pathsep.join((str(mathlib), ".")))
    with pytest.raises(ValueError, match="lib/lean"):
        _lean_paths(False)


def test_public_lean_converter_rejects_unexpected_declaration_or_suffix():
    from benchmarks.agent.public_data import lean_entry

    statement = "theorem lean_workbook_1 (a : Nat) : a = a := by sorry"
    row = dict(split="lean_workbook", tags=["algebra"], proof=["rfl"], formal_statement=statement)
    assert lean_entry(1, row)["statement"] == "theorem trial (a : Nat) : a = a :="
    assert lean_entry(2, row) is None
    assert lean_entry(1, {**row, "formal_statement": statement + "\n#check Nat"}) is None
    assert lean_entry(1, {**row, "proof": []}) is None


def test_public_program_fixtures_are_balanced_and_have_no_eval_rows():
    from benchmarks.agent.public_data import read_rows
    from collections import Counter

    rows = read_rows("oellm")
    assert len(rows) == len({r["id"] for r in rows}) == 120
    assert {r["split"] for r in rows} == {"train"}
    assert set(Counter((r["family"], r["difficulty"]) for r in rows).values()) == {2}
    for r in rows:
        assert len(r["public"]) == 2 and len(r["hidden"]) >= 10
        assert not ({x for x, y in r["public"]} & {x for x, y in r["hidden"]})
        assert r["parameters"] and all(isinstance(k, str) for k in r["parameters"])


def test_each_program_port_has_a_typed_positive_control():
    from benchmarks.agent.training import code_training
    from benchmarks.agent.programs import SUFFIX
    from benchmarks.agent.controls import solution_for
    for lang in SUFFIX:
        for task in code_training(lang):
            solution = solution_for(task)
            assert solution and solution not in task.files.values()
            if task.suite == "rlvr":
                assert {"python": "sys.stdin", "typescript": "readFileSync", "rust": "fn main()"}[lang] in solution
            elif task.suite == "exercism":
                assert {"python": "def run(", "typescript": "function run(", "rust": "fn run("}[lang] in solution


@pytest.mark.parametrize("lang", ["python", "rust", "typescript"])
def test_program_training_suites_keep_private_tests_out_of_the_workspace(lang):
    from benchmarks.agent.training import code_training
    from benchmarks.agent.run import grading_input, system, LONG
    from collections import Counter

    tasks = list(code_training(lang))
    assert len({t.id for t in tasks}) == len(tasks)
    counts = {"exercism": 12, "rlvr": 120, "migration": 24}
    if lang in {"rust", "typescript"}:
        counts["multiswe"] = 6
    assert Counter(t.suite for t in tasks) == counts
    for t in tasks:
        assert t.split == "train" and 1 <= t.level <= 5
        public = json.loads(t.files["public.json"])
        assert set(t.files) == {public["file"], "public.json"}
        assert "solution" not in public
        tests = json.loads(grading_input(t, t.files, None))
        assert "solution" not in tests and "old_api" not in tests
        assert len(tests["cases"]) > len(public["cases"]) == 2
        assert tests["cases"][:2] == public["cases"]
        assert not {str(v) for v, _ in public["cases"]} & {str(v) for v, _ in tests["cases"][2:]}
        if t.suite == "rlvr":
            assert tests["kind"] == "stdio" and "standard input" in t.prompt
            assert "signature" not in system(t, LONG)
            assert ("Python 3" in t.prompt) == (lang == "python")
        if t.suite == "migration":
            assert tests["count"] in {2, 4, 8, 10}


def test_issue_repairs_are_pinned_typed_and_individually_gradable():
    from benchmarks.agent.controls import solution_for
    from benchmarks.agent.program_worker import driver_for, outside_bodies
    from benchmarks.agent.curriculum import select
    from benchmarks.agent.public_data import issue_rows

    rows = issue_rows()
    tasks = select(suite="multiswe")
    assert len(tasks) == len(rows) == len({t.name for t in tasks}) == 12
    for task in tasks:
        row = rows[task.name]
        assert len(bytes.fromhex(row["sha256"])) == 32
        data = json.loads(task.tests)
        path = Path(data["file"])
        assert data["fixed"] == outside_bodies(path, solution_for(task), data)
        assert len(data["cases"]) == len({x for x, y in data["cases"]}) >= 10
        assert all(isinstance(x, str) and isinstance(y, str) and y.strip() == y and y
                   for x, y in data["cases"])
        assert row["solution"].strip() not in task.files[path.name]
        assert task.name not in task.prompt and task.name not in str(task.files)
    assert 'run("å")' in driver_for(".rs", [["å", "ok"]])


def test_exercism_cases_are_traceable_across_ports():
    from benchmarks.agent.public_data import read_rows
    from benchmarks.agent.training import exercise

    rows = read_rows("exercism")
    ids = [k for r in rows for k in r["uuids"]]
    assert len(ids) == len(set(ids)) >= 70
    assert len({r["family"] for r in rows}) == 8
    for row in rows:
        assert len(row["uuids"]) == len(row["cases"])
        assert len({exercise(lang, row).family for lang in ["python", "typescript", "rust"]}) == 1
        suite = json.loads(exercise("python", row).tests)
        assert len(suite["cases"]) >= 10 and suite["solution"]


def test_stdio_commands_reject_bad_output_or_timeout(tmp_path, monkeypatch):
    from benchmarks.agent import program_worker as worker

    path = tmp_path / "client.py"
    monkeypatch.setattr(worker, "BUILD", tmp_path / "compiled")
    path.write_text("pass")
    suite = {"kind": "stdio", "prelude": "", "cases": [["4\n", "16\n"], ["5\n", "25\n"]]}
    replies = iter(["16\n", "25\n", "16\n", "23\n", "16\n" + " " * 6000, "25\n"])

    def fake(cmd, *, cwd, input, stdout, **kw):
        assert cwd == worker.BUILD
        assert input in [b"4\n", b"5\n"]
        stdout.write(next(replies).encode())
        return worker.subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(worker.subprocess, "run", fake)
    assert not worker.check(path, suite)
    assert worker.check(path, suite)
    assert worker.check(path, suite)
    def timeout(*args, **kwargs):
        raise worker.subprocess.TimeoutExpired(args[0], 1)
    monkeypatch.setattr(worker.subprocess, "run", timeout)
    assert "timed out" in worker.check(path, suite)


def test_schedule_is_indexable_and_keeps_training_separate():
    from benchmarks.agent.curriculum import select, schedule, manifest

    train = select()
    dev = select(split="dev")
    test = select(split="test")
    ids = {t.id for t in train + dev + test}
    assert len(ids) == len(train) + len(test) + len(dev)
    assert len(dev) == 17 and len(test) >= 174
    assert {t.language for t in train} == {"lean", "rust", "typescript", "python"}
    assert not {t.suite for t in train} & {t.suite for t in test + dev}
    assert [t.id for t in schedule(train, 12)] == [t.id for t in schedule(train[::-1], 12)]
    assert [t.level for t in schedule(train, 12)] == sorted(t.level for t in train)
    assert schedule(train, 12, 1) != schedule(train, 12)
    assert schedule(train, 11) != schedule(train, 12)
    assert len(select(suite="workbook", level=3)) == 40
    with pytest.raises(ValueError):
        select(suite="checkpoints")
    assert sum(manifest()["counts"].values()) == len(ids)
    train[0].files.clear()
    assert select()[0].files


def test_challenge_has_an_independent_lock_and_preserves_every_original_task():
    from collections import Counter
    from benchmarks.agent.curriculum import digest, index_for, manifest, release, select

    base = [t for s in ("train", "dev", "test") for t in select(split=s)]
    assert len(base) == 855
    assert release() == release("test") == "6fc868f5d01b41a39d6109e52871c2b5309a0e8d1d116da715f0b3b3ad3ced0e"
    challenge = select(split="challenge")
    assert release("challenge") == digest(manifest(challenge=True)) != release()
    assert Counter(t.language for t in challenge) == dict(lean=37, python=12, typescript=12, rust=12)
    assert not {t.id for t in challenge}.intersection(t.id for t in base)
    assert not {t.family for t in challenge}.intersection(t.family for t in base)
    assert all(t.split == "challenge" for t in challenge)
    with pytest.raises(ValueError, match="separate"):
        release("test", "challenge")
    for task in challenge:
        if task.language == "lean":
            assert task.suite == "standalone" and task.mathlib_only
            assert index_for(task).name == "checkpoints.jsonl"
            assert "TopologyByExample" not in task.prompt
            assert task.name not in task.prompt and task.prompt.endswith(" by sorry\n")
        else:
            assert task.suite == "editing" and task.level == 5
            observed = json.loads(task.files["public.json"])
            hidden = json.loads(task.tests)
            assert len(observed["cases"]) == 2 < len(hidden["cases"])
            assert not {"solution", "old_api"}.intersection(observed)
            assert all(k == "cases" or v == hidden[k] for k, v in observed.items())
            assert hidden["solution"] not in task.prompt


def test_new_challenge_statements_cannot_repeat_an_earlier_exercise_with_new_spacing():
    from benchmarks.agent.challenge import theorem_rows
    from benchmarks.agent.challenge.verify import check_statements
    from benchmarks.agent.public_data import read_rows

    rows = theorem_rows()
    check_statements(rows)
    for previous in (rows[0], read_rows("workbook")[0], read_rows("practice")[0]):
        changed = dict(previous, id="another_module", statement=previous["statement"].replace(" ", "\n  "))
        with pytest.raises(ValueError, match="another_module"):
            check_statements([*rows, changed])


def test_challenge_controls_only_use_the_locked_lean_selection(tmp_path, monkeypatch):
    import sys
    from benchmarks.agent import lean_controls
    from benchmarks.agent.curriculum import index_for, select

    tasks = select(split="challenge", language="lean")
    out = tmp_path / "controls.jsonl"
    monkeypatch.setattr(sys, "argv", ["lean_controls", "--challenge", "--out", str(out)])

    def validate(task, index, catalog, reference):
        assert index == index_for(task)
        assert task.split == "challenge" and reference.strip()
        return {"id": task.id}

    monkeypatch.setattr(lean_controls, "validate", validate)
    lean_controls.main()
    assert [json.loads(line)["id"] for line in out.read_text().splitlines()] == [t.id for t in tasks]


def test_challenge_trace_cannot_be_replayed_as_a_regular_episode(simulated):
    from benchmarks.agent.curriculum import release
    from benchmarks.agent.rl import EmendEnv, replay

    with EmendEnv(split="challenge", language="python") as env:
        env.reset()
        env.step(dict(name="finish", arguments={}))
        trace = env.trace()
    assert trace["release"] == release("challenge")
    assert replay(trace) == trace
    with pytest.raises(ValueError, match="curriculum"):
        replay(dict(trace, release=release()))


def test_live_runner_uses_same_train_tasks_limits_and_bundled_index(tmp_path, monkeypatch):
    import sys
    from benchmarks.agent import run
    from benchmarks.agent.curriculum import select, index_for, release
    calls = []

    def fake(task, arm, out, index, model, thinking, budget):
        calls.append((task, index, budget))
        return {"status": "ok"}

    task = select(suite="workbook")[0]
    out = tmp_path / "fresh"
    monkeypatch.setattr(run, "episode", fake)
    monkeypatch.setattr(run, "runtime", lambda t: {"pinned": 1})
    monkeypatch.setattr(sys, "argv", ["run", "--split", "train", "--suite", task.suite,
                                      "--tasks", task.name, "--out", str(out)])
    assert run.main() == 0
    assert calls == [(task, index_for(task), run.LONG)] * 2
    manifest = json.loads((out / "manifest.json").read_bytes())
    assert manifest["runtime"] == {"pinned": 1} and manifest["release"] == release()
    with pytest.raises(FileExistsError):
        run.main()


def test_bridges_to_topology_are_unhinted_mathlib_training_tasks():
    from benchmarks.agent.curriculum import select, index_for
    from collections import Counter

    bridges = select(suite="bridges")
    assert Counter(t.level for t in bridges) == {1: 4, 2: 4, 3: 4, 4: 4, 5: 4}
    assert index_for(bridges[0]).stat().st_size > 0
    for task in bridges:
        assert task.language == "lean" and "TopologyByExample" not in task.prompt
        assert "theorem trial" in task.prompt and "exact " not in task.prompt
        assert task.files["Task.lean"].endswith(":= by sorry\n")


def test_real_topology_proofs_use_disjoint_modules_and_no_compiled_project():
    from benchmarks.agent.curriculum import select, index_for
    from benchmarks.agent.public_data import read_rows

    used = set()
    for suite, name, n in [("practice", "practice", 24), ("standalone", "standalone", 20),
                           ("checkpoints", "tbe", 12)]:
        split = "train" if suite == "practice" else "test"
        tasks = select(suite=suite, split=split)
        rows = {r["id"]: r for r in read_rows(name)}
        assert len(tasks) == len(rows) == n
        modules = {t.family for t in tasks}
        assert modules.isdisjoint(used)
        used.update(modules)
        for t in tasks:
            assert t.mathlib_only
            assert index_for(t).name == "checkpoints.jsonl"
            row = rows[t.name]
            source = t.files["Task.lean"]
            assert "TopologyByExample" not in source
            assert source.count("theorem ") == 1 and "theorem trial" in source
            assert source.endswith(":= by sorry\n")
            assert t.name not in t.prompt and row["proof"] not in t.prompt
    assert not select(suite="transfers", split="test")[0].mathlib_only


def test_rebuild_checks_byte_identity_and_leaves_snapshot_unchanged(tmp_path):
    from benchmarks.agent.public_data import compare_snapshot, read_rows

    compare_snapshot("workbook", read_rows("workbook"), tmp_path)
    assert (tmp_path / "workbook.jsonl").exists()
    with pytest.raises(ValueError, match="drift"):
        compare_snapshot("workbook", [], tmp_path)
    assert len(read_rows("workbook")) == 120


@pytest.fixture
def simulated(monkeypatch):
    from benchmarks.agent import rl
    from contextlib import contextmanager

    history = []

    @contextmanager
    def session(path, task, arm, index, budget):
        from types import SimpleNamespace

        def call(name, args):
            if name == "prove":
                return ("VERIFIED" if args.get("proof") == "by rfl" else "Rejected."), False
            public = json.loads((path / "public.json").read_text())
            target = path / public["file"]
            if name == "write":
                target.write_text(args["source"])
            return target.read_text(), False

        names = ["prove"] if task.language == "lean" else ["read", "write"]
        history.append(path)
        yield SimpleNamespace(call=call, tools=[dict(name=n) for n in names])

    def grade(task, arm, files, proof, index, budget):
        return {"verified": proof == "by rfl" or "answer" in files.values(),
                "reason": "SECRET withheld test"}

    monkeypatch.setattr(rl, "session", session)
    monkeypatch.setattr(rl, "grade", grade)
    monkeypatch.setattr(rl, "runtime", lambda task: {"example": "pinned"})
    return history


def test_env_rollouts_are_reproducible_and_do_not_carry_edits(simulated):
    from benchmarks.agent.rl import EmendEnv, replay

    with EmendEnv(language="python", suite="migration", seed=123) as env:
        obs, info = env.reset()
        assert "answer" not in str(obs) and "solution" not in obs and "public.json" not in str(obs)
        assert {tool["name"] for tool in obs["tools"]} == {"read", "write", "finish"}
        assert "Call finish" in obs["system"] and "one sentence" not in obs["system"]
        assert "proof" not in obs["system"]
        action = {"name": "mcp__emend__write", "arguments": {"source": "answer"}}
        new, r, done, cut, _ = env.step(action)
        assert (r, done, cut) == (0, False, False) and new["result"] == "answer"
        action["arguments"]["source"] = "tamper"
        _, r, done, cut, _ = env.step({"name": "finish"})
        assert (r, done, cut) == (1.0, True, False)
        record = env.trace()
        assert "SECRET" not in str(record) and "tamper" not in str(record)
        assert not simulated[0].exists()
        with pytest.raises(RuntimeError):
            env.step({"name": "read"})
        assert env.reset(seed=123) == (obs, info)
        assert "answer" not in env.step({"name": "read"})[0]["result"]
        assert env.reset()[1]["id"] != info["id"]
        assert env.reset(options={"episode": 0}) == (obs, info)
        with pytest.raises(ValueError):
            env.reset(options={"id": "python/editing/swap"})
    assert replay(record) == record
    record["steps"][0]["observation"]["result"] = "tampered"
    with pytest.raises(ValueError, match="step 1"):
        replay(record)
    assert len(set(simulated)) == len(simulated) and not any(p.exists() for p in simulated)


def test_malformed_action_costs_a_call_and_lean_stops_on_limits(simulated):
    from benchmarks.agent.rl import EmendEnv, replay
    proof = {"name": "prove", "arguments": {"proof": "by rfl"}}
    with EmendEnv(language="lean", suite="workbook", attempts=1, max_calls=2) as env:
        start, _ = env.reset()
        assert "verified proof ends" in start["system"] and "one sentence" not in start["system"]
        assert "2 tool calls" in start["system"]
        obs, reward, terminated, truncated, _ = env.step({"name": "run_shell"})
        assert obs["error"] and not reward and not terminated and not truncated
        assert env.step(proof)[1:4] == (1.0, True, False)
        assert replay(env.trace()) == env.trace()
        env.reset()
        assert env.step({"name": "prove", "arguments": {"proof": "by sorry"}})[1:4] == (0, False, True)
        env.reset()
        env.step(None)
        assert env.step({"arguments": 1})[1:4] == (0, False, True)
        record = env.trace()
        record["runtime"] = {"example": "drift"}
        with pytest.raises(ValueError, match="runtime"):
            replay(record)


def test_graded_only_at_finish_or_cap_and_infrastructure_errors_are_fatal(simulated, monkeypatch):
    from benchmarks.agent import rl

    with rl.EmendEnv(language="typescript", max_calls=1) as env:
        env.reset()
        _, reward, terminated, truncated, _ = env.step({"name": "write", "arguments": {"source": "answer"}})
        assert (reward, terminated, truncated) == (1.0, False, True)
        env.reset()
        def broken(*args):
            raise RuntimeError("compiler missing")
        monkeypatch.setattr(rl, "grade", broken)
        with pytest.raises(RuntimeError, match="compiler missing"):
            env.step({"name": "finish"})
        assert not simulated[-1].exists()
        with pytest.raises(RuntimeError):
            env.trace()


def test_json_lines_protocol_and_drift_check(simulated):
    import io
    from benchmarks.agent.rl import EmendEnv, interact, replay

    commands = [
        {"op": "reset", "seed": 41, "options": {"id": "rust/migration/tag_4"}},
        {"op": "step", "action": {"name": "read"}},
        {"op": "step", "action": {"name": "finish"}},
        {"op": "trace"},
    ]
    replies = io.StringIO()
    with EmendEnv(language="rust") as env:
        interact(env, io.StringIO("".join(json.dumps(v) + "\n" for v in commands)), replies)
    first, read, end, record = map(json.loads, replies.getvalue().splitlines())
    assert first["info"]["id"] == "rust/migration/tag_4"
    assert read["observation"]["name"] == "read"
    assert end["terminated"] and end["reward"] == 0
    assert replay(record) == record
    record["submission"] = "changed"
    with pytest.raises(ValueError, match="submission"):
        replay(record)


def test_core_task_lock_and_trace_validation(simulated):
    from benchmarks.agent.rl import EmendEnv, replay
    from benchmarks.agent.curriculum import manifest, LOCK

    assert json.loads(LOCK.read_bytes()) == manifest()
    with pytest.raises(ValueError):
        EmendEnv(max_calls=0)
    with EmendEnv(language="lean", arm="raw") as env:
        env.reset(options={"episode": 131})
        env.step({"name": "finish"})
        record = env.trace()
    record["release"] = "wrong"
    with pytest.raises(ValueError, match="curriculum"):
        replay(record)


def test_comparison_replay_checks_each_observation_and_the_submission(simulated):
    from benchmarks.agent.curriculum import digest, select
    from benchmarks.agent.run import LONG
    from benchmarks.replay_mcp import play

    task = select(language="python", suite="migration")[0]
    action = dict(name="write", arguments={"source": "answer"}, error=False, feedback=digest("answer"))
    row = dict(verified=True, submission="answer", actions=[action])
    play(task, row, 5, LONG, {"example": "pinned"})
    with pytest.raises(ValueError, match="runtime"):
        play(task, row, 5, LONG, {})
    with pytest.raises(ValueError, match="submission"):
        play(task, dict(row, submission="incorrect"), 5, LONG, {"example": "pinned"})
    action["feedback"] = digest("altered")
    with pytest.raises(ValueError, match="feedback at call 1"):
        play(task, row, 5, LONG, {"example": "pinned"})


@pytest.mark.parametrize("lang", ["rust", "typescript", "python"])
def test_first_observation_contains_only_public_editable_source_and_optional_hints(simulated, lang):
    from benchmarks.agent.curriculum import select
    from benchmarks.agent.rl import EmendEnv
    from benchmarks.agent.run import task_prompt

    task = next(t for t in select(language=lang, suite="migration") if t.name == "tag_4")
    source = task.files[json.loads(task.files["public.json"])["file"]]
    for arm in ("raw", "emend"):
        with EmendEnv(language=lang, arm=arm) as env:
            obs, _ = env.reset(options={"id": task.id})
            assert obs["prompt"] == task_prompt(task, arm)
            assert source in obs["prompt"] and task.prompt in obs["prompt"]
            assert ("4 × tag($A)" in obs["prompt"]) == (arm == "emend")
            assert task.tests not in obs["prompt"] and task.files["public.json"] not in obs["prompt"]
            assert obs["remaining"]["calls"] == 40
            assert "Use read to inspect" not in obs["system"]
    lean = select(language="lean")[0]
    assert task_prompt(lean, "emend") == task_prompt(lean, "raw") == lean.prompt


def test_live_capture_reexecutes_every_public_action_and_checks_matching_environment(simulated, tmp_path):
    from benchmarks.agent.curriculum import release, select
    from benchmarks.agent.rl import capture, replay
    from benchmarks.agent.run import LONG, sha, system, task_prompt

    task = select(language="python", suite="migration")[0]
    manifest = dict(suite=task.suite, release=release(), budget=LONG, seed=11,
                    schedule=[[task.name, "raw"]], runtime={"example": "pinned"}, index_sha256=None)
    run = tmp_path / "trial"
    run.mkdir()
    path = run / "result.json"
    last = {**task.files, "client.py": "answer"}
    write = dict(tool="mcp__emend__write", args={"source": "answer"}, result="answer", error=False)
    result = dict(status="ok", task=task.name, language="python", arm="raw", split="train",
                  start=sha(task.files), task_hash=sha([task.prompt, task.tests]), end=sha(last),
                  files=last, system=system(task, LONG), budget=LONG, verified=True,
                  prompt_hash=sha(task_prompt(task, "raw")),
                  text="extra model response", calls=[write])
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    path.write_text(json.dumps(result))
    record = capture(path)
    assert [step["action"]["name"] for step in record["steps"]] == ["write", "finish"]
    assert "extra model response" not in str(record)
    assert replay(record) == record
    for field, change in [("status", "error"), ("verified", False), ("system", "other prompt"),
                          ("prompt_hash", "other observation"),
                          ("calls", [dict(write, result="changed feedback")])]:
        path.write_text(json.dumps({**result, field: change}))
        with pytest.raises(ValueError):
            capture(path)
    for reason in ("Guardian could not review this call", "Validation failed for tool write"):
        blocked = dict(write, error=True, result=reason)
        # Reject the recording before starting the environment or replaying its prefix.
        path.write_text(json.dumps(dict(result, calls=[write, blocked])))
        with pytest.raises(ValueError, match="did not dispatch call 2"):
            capture(path)
    path.write_text(json.dumps(result))
    (tmp_path / "manifest.json").write_text(json.dumps(dict(manifest, runtime={})))
    with pytest.raises(ValueError, match="runtime"):
        capture(path)


def test_direct_submission_prompt_matches_the_public_checker():
    from benchmarks.agent.curriculum import select
    from benchmarks.agent.run import LONG, system

    program = select(language="python", suite="rlvr")[0]
    prompt = system(program, LONG)
    assert "write" in prompt and "read" not in prompt and "edit" not in prompt
    repair = select(language="rust", suite="multiswe")[0]
    prompt = system(repair, LONG)
    assert "read only after" in prompt and "edit" in prompt
    assert system(program, LONG, presentation="read").startswith("You are")
    assert "Use read to inspect" in system(program, LONG, presentation="read")
    assert "The starter is below" in system(program, LONG, presentation="inline")


def test_rewrite_prompt_preserves_previous_studies_and_whole_program_guidance():
    from benchmarks.agent.curriculum import select
    from benchmarks.agent.run import LONG, system
    from emend.pi import FILE_PROMPT

    for language in ("python", "rust", "typescript"):
        task = select(language=language, suite="migration")[0]
        old = system(task, LONG, presentation="direct")
        assert "Start with an edit." in old
        for prompt in (system(task, LONG), system(task, LONG, gym=True), FILE_PROMPT):
            assert "one rewrite" in prompt
            assert "undo" in prompt
            assert "Start with an edit." not in prompt
        program = select(language=language, suite="rlvr")[0]
        assert system(program, LONG) == system(program, LONG, presentation="direct")


def test_proof_guidance_is_shared_by_pi_and_the_gym_without_changing_old_prompts():
    from benchmarks.agent.curriculum import select
    from benchmarks.agent.run import LONG, sha, system
    from emend.pi_lean import proof_instructions

    example = select(language="lean", suite="practice", split="train")[0]
    original = system(example, LONG, presentation="direct")
    with pytest.raises(ValueError, match="presentation"):
        system(example, LONG, presentation="typo")
    prompt = system(example, LONG, presentation="brief")
    assert "If a direct proof is apparent" in original
    assert system(example, LONG, presentation="repair") == original
    assert sha(system(example, LONG, presentation="guided")) == "559a590032f4c4c2edc06629ffc680aaeccc86db29fba73d889ac3bee05d07d8"
    for text in [system(example, LONG), system(example, LONG, gym=True), proof_instructions(40, 16)]:
        assert "contradict" in text and "coercions" in text
        for phrase in ("goals", "signatures", "refine", "lookup", "entire proof", "VERIFIED",
                       "sorry", "native_decide", "40", "16"):
            assert phrase in text
    for suite in ("checkpoints", "standalone"):
        hard = select(suite=suite, split="test")[0]
        assert system(hard, LONG) == system(example, LONG)
    algebra = select(suite="workbook", split="train")[0]
    assert "nlinarith" in system(algebra, LONG)
    assert system(algebra, LONG, presentation="repair") == system(algebra, LONG, presentation="direct")
    assert len(prompt) < len(original)
    for phrase in ("40 tool calls", "16 proof submissions", "prove", "VERIFIED", "sorry", "native_decide"):
        assert phrase in prompt
    custom = proof_instructions(11, 3, "Use only exact.")
    assert custom.startswith("Use only exact.")
    assert "11 tool calls" in custom and "3 submissions" in custom and "lookup" not in custom
    assert "1 tool call including up to 1 submission." in proof_instructions(1, 1)
    for suite, split in [("rlvr", "train"), ("routes", "test")]:
        task = select(suite=suite, split=split)[0]
        assert system(task, LONG, presentation="brief") == system(task, LONG, presentation="direct")
        assert system(task, LONG) == system(task, LONG, presentation="repair")
