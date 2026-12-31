"""Native Pi tools stay identical as refactoring and Lean tools are added."""
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def repo(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))


def test_workspace_menus_are_strictly_additive():
    from emend.pi_workspace import menu

    stock = ("read", "bash", "edit", "write")
    refactor = ("search", "references", "rewrite", "set_component", "rename", "check")
    lean = ("lookup", "signatures", "goals", "prove")
    assert menu("pi") == stock
    assert menu("refactor") == (*stock, *refactor)
    assert menu("lean") == (*menu("refactor"), *lean)
    with pytest.raises(ValueError):
        menu("other")


def test_pi_tools_run_outside_the_inference_process(tmp_path):
    from emend.pi_sandbox import compiler_box
    from emend.pi_workspace import tool_worker

    box = compiler_box(tmp_path, writable=True, emend=False)
    cmd = tool_worker(box, binary=tmp_path / "pi")
    assert "--unshare-all" in cmd and "--clearenv" in cmd
    assert "--share-net" not in cmd
    assert "--no-mcp" in cmd and "--no-extensions" in cmd and "--no-session" in cmd
    assert not any("site-packages" in s or "auth.json" in s or s.endswith("/src") for s in cmd)
    assert "PYTHONPATH" not in cmd and "PYTHONSAFEPATH" not in cmd
    assert "PYTHONSAFEPATH" in compiler_box(tmp_path)
    assert cmd[cmd.index("--bind") + 1:cmd.index("--bind") + 3] == [str(tmp_path), "/project"]


def test_model_sees_the_tool_workers_directory(tmp_path):
    import shutil
    import subprocess
    from emend.pi_workspace import EXTENSION

    if not (node := shutil.which("node")):
        pytest.skip("Node is required to run the Pi extension")
    # Load the actual extension with the four Pi tool factories stubbed.
    sdk = tmp_path / "node_modules/@earendil-works/pi-coding-agent"
    sdk.mkdir(parents=True)
    (sdk / "package.json").write_text('{"type":"module", "main":"index.js"}')
    (sdk / "index.js").write_text("".join(
        f"export const create{name}Tool = cwd => ({{ cwd }});\n"
        for name in ["Read", "Bash", "Edit", "Write"]
    ))
    shutil.copyfile(EXTENSION, tmp_path / "workspace.mjs")
    subprocess.run([node, "--input-type=module"], cwd=tmp_path, check=True, timeout=10, text=True, input=r"""
        import assert from "node:assert/strict"
        import { createServer } from "node:net"
        import { once } from "node:events"
        import install from "./workspace.mjs"

        const server = createServer().listen("socket")
        await once(server, "listening")
        const hooks = {}, tools = []
        const connected = once(server, "connection")
        await install({ on: (name, fn) => hooks[name] = fn, registerTool: t => tools.push(t) })
        await connected
        const prefix = "Custom instructions\n<cwd>\n"
        const systemPrompt = prefix + process.cwd() + "\n</cwd>"
        const updated = await hooks.before_agent_start({systemPrompt})
        assert.equal(updated.systemPrompt, prefix + "/project\n</cwd>")
        assert.deepEqual(tools.map(t => t.cwd), Array(4).fill("/project"))
        hooks.agent_settled()
        server.close()
    """)


def test_rust_shell_has_the_default_linker(tmp_path, monkeypatch):
    from benchmarks.agent import isolate

    monkeypatch.setattr(isolate.subprocess, "check_output", lambda *a, **k: "/rust")
    native = isolate.offline(tmp_path, "rust", emend=False)
    i = native.index("/opt/tools/cc")
    assert native[i - 2:i] == ["--symlink", "/usr/bin/gcc"]
    assert "/opt/tools/cc" not in isolate.offline(tmp_path, "rust")


def test_native_pi_stream_uses_a_verified_menu_and_no_duplicate_edits(tmp_path):
    from emend.pi_workspace import check_menu, menu

    tools = list(menu("refactor"))
    row = dict(status="ok", calls=[dict(tool="edit")], tools=tools)
    check_menu(row, "refactor")
    # An invented tool that Pi rejected is still a model attempt.
    check_menu(dict(row, calls=[dict(tool="unavailable", error=True)]), "refactor")
    for altered in (None, tools[:-1], [*tools, "mcp__emend__write"], [*tools, "write"]):
        with pytest.raises(ValueError):
            check_menu(dict(row, tools=altered), "refactor")
    with pytest.raises(ValueError):
        check_menu(dict(row, calls=[dict(tool="mcp__emend__read")]), "refactor")


def test_native_pi_only_grades_the_target_and_preserves_the_original_task(tmp_path):
    from benchmarks.agent.pi_study import read_submission, proof_term
    from benchmarks.agent.curriculum import select
    from benchmarks.agent.isolate import write_sources

    task = select(split="challenge", language="lean")[0]
    path = tmp_path / "trial"
    write_sources(path, task.files)
    starter = task.files["Task.lean"]
    (path / "scratch.lean").write_text("discard\n")
    (path / "Task.lean").write_text(starter.removesuffix(" by sorry\n") + "\n  by\n    trivial\n")
    assert proof_term(task, read_submission(task, path)) == "by\n    trivial"
    (path / "Task.lean").write_text("theorem trial : True := by trivial\n")
    invalid = read_submission(task, path)
    assert invalid == "theorem trial : True := by trivial\n"
    assert proof_term(task, invalid) is None
    (path / "Task.lean").unlink()
    (path / "Task.lean").symlink_to(path / "scratch.lean")
    assert read_submission(task, path) is None
    assert task.files["Task.lean"] == starter


def test_workspace_supports_native_file_checks_and_proof_controls():
    from benchmarks.agent.pi_study import conditions, instructions
    from benchmarks.agent.curriculum import select

    for task in select(split="challenge"):
        system, prompt = instructions(task)
        assert "mcp" not in (system + prompt).lower()
        assert "rewrite" not in system and "lookup" not in system
        assert "40" in system
        assert "sorry" not in system or task.language == "lean"
        if task.language == "lean":
            assert conditions(task) == ("pi", "refactor", "lean")
            assert "lean Task.lean" in prompt
        else:
            assert conditions(task) == ("pi", "refactor")
            assert "python3 /test.py" in prompt
            assert "by sorry" not in prompt


def test_balanced_pi_blocks_are_deterministic_across_languages_and_orders():
    from benchmarks.agent.pi_study import schedule, conditions
    from benchmarks.agent.curriculum import select
    from collections import Counter

    tasks = select(split="challenge")
    order = schedule(tasks, 4513)
    assert order == schedule(tasks[::-1], 4513)
    assert order != schedule(tasks, 4514)
    assert len(order) == len(tasks) == 73
    assert set(dict(order)) == {t.id for t in tasks}
    assert sum(len(seq) for _, seq in order) == 183
    for task in tasks:
        assert set(dict(order)[task.id]) == set(conditions(task))
    for language in {t.language for t in tasks}:
        group = [tuple(dict(order)[t.id]) for t in tasks if t.language == language]
        tally = Counter(group)
        assert len(tally) == (6 if language == "lean" else 2)
        assert max(tally.values()) - min(tally.values()) <= 1


def test_migration_menu_keeps_pi_and_balances_the_three_tool_sets(monkeypatch):
    from collections import Counter
    from benchmarks.agent import pi_study as study
    from benchmarks.agent.curriculum import release

    tasks = study.tasks_for("migrations")
    assert len(tasks) == 36 and all(t.language != "lean" for t in tasks)
    monkeypatch.setattr(study, "runtime", lambda _: "test")
    monkeypatch.setattr(study, "launcher", lambda: {})
    h = study.manifest(tasks, "migrations", "test", "low", 121921, 2, 3, True)
    assert h["conditions"] == {k: list(study.menu(k)) for k in ("pi", "rewrite", "refactor")}
    assert h["conditions"]["rewrite"] == [*h["conditions"]["pi"], "rewrite"]
    assert h["release"] == release("challenge")
    assert len(h["schedule"]) == 36
    for language in ("python", "rust", "typescript"):
        orders = Counter(tuple(dict(h["schedule"])[t.id]) for t in tasks if t.language == language)
        assert len(orders) == 6 and set(orders.values()) == {2}
        assert all(set(order) == set(h["conditions"]) for order in orders)
    # Clipping the menu must not change the other programming comparisons.
    assert all(study.conditions(t) == ("pi", "refactor") for t in tasks)


def test_proof_subset_preserves_the_order_and_locks_its_sources(monkeypatch):
    from benchmarks.agent import pi_study as study
    from benchmarks.agent.curriculum import release

    proofs = study.tasks_for("proofs")
    assert len(proofs) == 37 and all(t.language == "lean" for t in proofs)
    monkeypatch.setattr(study, "runtime", lambda _: "lean")
    monkeypatch.setattr(study, "launcher", lambda: {})
    h = study.manifest(proofs, "proofs", "test", "low", 121920, 2, 3, False)
    challenge = study.schedule(study.tasks_for("challenge"), h["seed"])
    assert h["schedule"] == [block for block in challenge if block[0] in h["prompts"]]
    assert h["release"] == release("challenge")
    assert h["mathlib_mount"] == "/mathlib/Mathlib"
    programs = study.tasks_for("functions")
    assert study.manifest(programs, "functions", "test", "low", 1, 2, 3, False)["mathlib_mount"] is None


def test_small_pi_run_locks_task_selection_and_keeps_each_menu(monkeypatch):
    from benchmarks.agent import pi_study as study

    monkeypatch.setattr(study, "runtime", lambda task: "test")
    monkeypatch.setattr(study, "launcher", lambda: {})
    settings = ("challenge", "test", "low", 123, 2, 2, True)
    ids = ["python/editing/timer", "lean/standalone/linear_factor"]
    tasks, h = study.plan(*settings, ids)
    assert sorted(t.id for t in tasks) == h["selected"] == sorted(ids)
    assert h == study.plan(*settings, h["selected"])[1]
    assert set(h["prompts"]) == set(ids)
    assert {k: sorted(v) for k, v in h["schedule"]} == {
        ids[0]: ["pi", "refactor"], ids[1]: ["lean", "pi", "refactor"]
    }
    for invalid in ([], ids[:1] * 2, ids + ["unknown"]):
        with pytest.raises(ValueError):
            study.plan(*settings, invalid)
    assert "selected" not in study.plan(*settings)[1]


def test_pi_guidance_keeps_the_task_and_limits_fixed():
    from benchmarks.agent.pi_study import instructions, tasks_for

    for task in tasks_for("challenge"):
        system, request = instructions(task)
        guided, same = instructions(task, guided=True)
        assert guided.startswith(system) and same == request
        assert ("prove" in guided and "goals" in guided if task.language == "lean"
                else "rewrite" in guided and "apply=true" in guided)


def test_pi_records_validate_the_end_of_the_session_and_the_whole_block(tmp_path):
    import json
    from benchmarks.agent.pi_study import BUDGET, digest, menu, records

    topic = "sample"
    h = dict(schedule=[[topic, ["pi"]]], model="example", thinking="low",
             prompts={topic: "hash"}, retries=1, budget=BUDGET)
    (tmp_path / "manifest.json").write_text(json.dumps(h))
    loc = tmp_path / digest(topic) / "0"
    loc.mkdir(parents=True)
    row = dict(id=topic, condition="pi", status="ok", model="example", session="one",
               prompt="hash", calls=[], tools=list(menu("pi")), turns=1, reported_turns=1,
               provider_levels={"low": 1}, total_tokens=14, input=10, output=4, reasoning=0,
               cache_write=0, cache_read=0, finish="stop", seconds=10, verified=False,
               submission="x")

    def check(**updates):
        data = dict(row, **updates)
        (loc / "pi.json").write_text(json.dumps(dict(data, digest=digest(data))))
        (loc / "status.json").write_text(json.dumps({"pi": data["status"]}))
        return list(records(tmp_path, h))

    assert check() == [(topic, {"pi": row}, 0)]
    assert check(status="timeout", seconds=900)
    assert check(status="output_limit", finish="length")
    for updates in (dict(status="timeout"), dict(status="call_limit", finish="toolUse"),
                    dict(output=12001, total_tokens=12011), dict(status="output_limit"),
                    dict(verified=1), dict(finish="error"), dict(submission=None, verified=True)):
        with pytest.raises(ValueError):
            check(**updates)
    (loc.parent / "2").mkdir()
    with pytest.raises(ValueError):
        check()


def test_verify_regrades_complete_blocks_even_if_a_later_block_exhausts_retries(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from benchmarks.agent import pi_study as study

    calls = []
    tasks = [SimpleNamespace(id="a"), SimpleNamespace(id="b")]

    def blocks(root, manifest, *, include_exhausted):
        assert include_exhausted
        yield "a", {"pi": {"verified": False, "submission": "solution"}}, 0
        yield "b", None, 1

    def assess(task, submission):
        calls.append((task.id, submission))
        return False

    monkeypatch.setattr(study, "records", blocks)
    monkeypatch.setattr(study, "assess", assess)
    with pytest.raises(ValueError, match="Excluded after retries: b"):
        study.verify(tmp_path, {}, tasks, jobs=1)
    assert calls == [("a", "solution")]


def test_pi_stops_scheduling_after_infrastructure_retries(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from benchmarks.agent import pi_study as study

    calls = []
    tasks = [SimpleNamespace(id="a"), SimpleNamespace(id="b")]
    h = dict(schedule=[[t.id, ["pi", "refactor"]] for t in tasks], prompts=dict(a="1", b="2"),
             retries=1, model="example", thinking="low", guided=False)

    def broken(task, condition, *args, **kwargs):
        calls.append((task.id, condition))
        return {"status": "error"}

    monkeypatch.setattr(study, "sample", broken)
    with pytest.raises(RuntimeError, match="retries"):
        study.play(tmp_path, h, tasks, jobs=1)
    assert calls == [("a", "pi"), ("a", "refactor")] * 2
    # Neither a missing task nor unrecorded retries count as an exhausted block.
    (tmp_path / "manifest.json").touch()
    with pytest.raises(ValueError, match="Missing or unexpected"):
        list(study.records(tmp_path, h, include_exhausted=True))
    first = dict(h, schedule=h["schedule"][:1])
    with pytest.raises(ValueError, match="Missing complete"):
        list(study.records(tmp_path, first))
    assert list(study.records(tmp_path, first, include_exhausted=True)) == [("a", None, 1)]
    (tmp_path / study.digest("a") / "2").mkdir()
    with pytest.raises(ValueError, match="Stray"):
        list(study.records(tmp_path, first, include_exhausted=True))


def test_pi_proof_timeouts_are_failed_candidates(monkeypatch):
    import subprocess
    from emend import transform
    from emend.language_plugins import VerificationError
    from benchmarks.agent.worker import grade_proof

    def slow(*args):
        raise VerificationError("timeout") from subprocess.TimeoutExpired("lean", 60)

    def missing(*args):
        raise VerificationError("missing Lean")

    monkeypatch.setattr(transform, "verify_component_edit", slow)
    assert not grade_proof("by trivial", verify_edit=True)["verified"]
    monkeypatch.setattr(transform, "verify_component_edit", missing)
    with pytest.raises(VerificationError, match="missing Lean"):
        grade_proof("by trivial", verify_edit=True)


@pytest.mark.parametrize("layout", ["dependency", "project", "compiled-only", "symlink", "target"])
def test_pi_proof_shares_only_dependency_sources(tmp_path, monkeypatch, layout):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from emend import pi_lean, pi_workspace

    package = tmp_path if layout == "project" else tmp_path / ".lake/packages/mathlib"
    lib = package / ".lake/build/lib/lean"
    (lib / "Mathlib").mkdir(parents=True)
    sources = package / "Mathlib"
    if layout == "symlink":
        sources.symlink_to(tmp_path, target_is_directory=True)
    elif layout != "compiled-only":
        sources.mkdir()
    path = (sources if layout == "target" else tmp_path) / "Task.lean"
    path.write_text("theorem trial : True := by trivial\n")
    args = SimpleNamespace(project=tmp_path, proof=f"{path.relative_to(tmp_path)}::trial[proof]",
                           model="test", thinking="low", attempts=4, timeout=10,
                           max_calls=40, max_output=12000)

    monkeypatch.setattr(pi_lean, "toolchain", lambda project: (tmp_path / "lean/bin/lean", [lib]))
    monkeypatch.setattr(pi_lean, "_checked", lambda cmd, data: b"")
    workers = []

    def workspace(native, server, **kwargs):
        workers.extend((native, server))
        return nullcontext([])

    monkeypatch.setattr(pi_workspace, "workspace", workspace)
    monkeypatch.setattr(pi_lean, "run_agent", lambda flags, **kw: dict(status="timeout", flags=flags))
    result = pi_lean.solve(args, "prove it", None)
    system = result["flags"][result["flags"].index("--system-prompt") + 1]
    assert ("/mathlib/Mathlib/Topology/Basic.lean" in system) == (layout == "dependency")
    assert len(workers) == 2
    for cmd in workers:
        assert "/mathlib" not in cmd
        if layout == "dependency":
            i = cmd.index("/mathlib/Mathlib")
            assert cmd[i - 2:i] == ["--ro-bind", str(sources)]
        else:
            assert "/mathlib/Mathlib" not in cmd


def test_lean_workers_share_one_read_only_library(tmp_path, monkeypatch):
    from benchmarks.agent import pi_study as study

    task = next(t for t in study.tasks_for("challenge") if t.language == "lean")
    lib = tmp_path / "mathlib" / ".lake" / "build" / "lib" / "lean"
    (lib / "Mathlib").mkdir(parents=True)
    sources = tmp_path / "mathlib" / "Mathlib"
    sources.mkdir()
    monkeypatch.setattr(study, "_lean_paths", lambda project: [lib])
    monkeypatch.setattr(study, "offline", lambda *a, **kw: ["bwrap"])
    for condition in study.conditions(task):
        native, server = study.boxes(tmp_path, task, condition)
        assert (server is None) == (condition == "pi")
        for cmd in (native, server) if server else (native,):
            i = cmd.index("/mathlib/Mathlib")
            assert cmd[i - 2:i] == ["--ro-bind", str(sources)]
