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
    assert "PYTHONPATH" not in cmd
    assert cmd[cmd.index("--bind") + 1:cmd.index("--bind") + 3] == [str(tmp_path), "/project"]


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
    from benchmarks.agent.pi_study import submission
    from benchmarks.agent.curriculum import select
    from benchmarks.agent.isolate import write_sources

    task = select(split="challenge", language="lean")[0]
    path = tmp_path / "trial"
    write_sources(path, task.files)
    starter = task.files["Task.lean"]
    (path / "scratch.lean").write_text("discard\n")
    (path / "Task.lean").write_text(starter.removesuffix(" by sorry\n") + "\n  by\n    trivial\n")
    assert submission(task, path).strip() == "by\n    trivial"
    (path / "Task.lean").write_text("theorem trial : True := by trivial\n")
    assert submission(task, path) is None
    (path / "Task.lean").unlink()
    (path / "Task.lean").symlink_to(path / "scratch.lean")
    assert submission(task, path) is None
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
