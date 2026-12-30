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
