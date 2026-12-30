"""Regression tests for the paired agent benchmark, offline by default."""
from pathlib import Path

import pytest

from emend.languages.lean.premises import relevant

@pytest.fixture(autouse=True)
def repo(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))


def test_goal_path_and_duplicate_namespaces():
    def premise(name, head, needs):
        return dict(name=name, head=head, type="public type", needs=needs)
    data = [
        premise("unrelated", "Z", ["Y"]),
        premise("A.loop", "Z", ["Z"]),
        premise("A.toZ", "Z", ["P", "Q"]),
        premise("A.toQ", "Q", ["R"]),
        premise("B.toQ", "Q", ["Impossible"]),
    ]
    goals = [{"goal": "A.Z X", "hypotheses": {"x": "A.P X", "r": "R X"}}]
    choices = relevant(data, goals)
    assert {r["name"] for r in choices[:2]} == {"A.toZ", "A.toQ"}


def test_no_reusing_workspace_or_traversal(tmp_path):
    from benchmarks.agent.isolate import write_sources
    folder = tmp_path / "case"
    write_sources(folder, {"a.py": "x = 1"})
    (folder / "a.py").write_text("x = 3")
    with pytest.raises(FileExistsError):
        write_sources(folder, {"a.py": "x = 1"})
    assert (folder / "a.py").read_text() == "x = 3"
    with pytest.raises(ValueError):
        write_sources(tmp_path / "case2", {"../escape": "no"})
    assert not (tmp_path / "escape").exists()


def test_score_pairs_tasks_not_retries():
    from benchmarks.agent.score import paired
    rows = [
        dict(task=str(i), family=str(i), arm=arm, verified=arm == "emend",
             status="ok", session=f"{arm}-{i}", start=str(i), model="test")
        for i in range(6) for arm in ["raw", "emend"]]
    report = paired(rows)
    assert report["p"] == pytest.approx(2/64)
    assert report["wins"] == 6 and report["losses"] == 0
    assert paired([dict(r, family=str(int(r["task"]) // 2)) for r in rows])["family_p"] == 2/8
    with pytest.raises(ValueError):
        paired(rows[1:])
    with pytest.raises(ValueError):
        paired(rows + rows)
    with pytest.raises(ValueError):
        paired([dict(rows[0], start="different")] + rows[1:])
    with pytest.raises(ValueError):
        paired([dict(rows[0], status="error")] + rows[1:])
    with pytest.raises(ValueError):
        paired([dict(rows[0], session=rows[1]["session"])] + rows[1:])


def test_workbook_only_exposes_masked_statement():
    from benchmarks.agent.tasks import workbook
    exercises = list(workbook())
    assert len({t.name for t in exercises}) == len(exercises) == 30
    for t in exercises:
        assert t.prompt.count("theorem ") == 1
        assert t.files["Task.lean"].endswith(":= by sorry\n")
        assert t.prompt.count(":= by") == 1
        assert "exact " not in t.prompt and t.prompt.count("import ") == 12
