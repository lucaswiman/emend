"""Smoke test the proof benchmark without downloading Mathlib."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "benchmarks" / "bench_lean.py"


@pytest.fixture
def sample(tmp_path):
    module = tmp_path / "Mathlib/Data/Nat/Basic.lean"
    module.parent.mkdir(parents=True)
    module.write_text("namespace Demo\ntheorem same (x : Nat) : x = x := by rfl\nend Demo\n")
    return module


def invoke(root, *args, limit=1):
    return subprocess.run([sys.executable, str(SCRIPT), str(root), "--limit", str(limit), *args],
                          cwd=root, capture_output=True, text=True, timeout=90)


def test_export_masks_proofs_without_changing_original(sample, tmp_path):
    out = tmp_path / "problems.jsonl"
    result = invoke(tmp_path, "--export", str(out))
    assert result.returncode == 0, result.stderr
    problem = json.loads(out.read_text())
    assert problem["id"] == "Mathlib/Data/Nat/Basic.lean::Demo.same[proof]"
    assert "by sorry" in problem["declaration"] and "rfl" not in out.read_text()
    assert "by rfl" in sample.read_text()


def test_score_ordered_proof_attempts(sample, tmp_path, lean):
    answers = tmp_path / "answers.jsonl"
    answers.write_text("".join(json.dumps({
        "id": "Mathlib/Data/Nat/Basic.lean::Demo.same[proof]", "proof": proof, "tokens": 4, "tool_calls": 1,
    }) + "\n" for proof in ["by sorry", "by rfl", "by rfl"]))
    result = invoke(tmp_path, "--predictions", str(answers))
    assert result.returncode == 0, result.stderr
    summary = json.loads(result.stdout)["summary"]
    assert (summary["solved"], summary["attempts"], summary["tokens"]) == (1, 2, 8)
    assert "by rfl" in sample.read_text()
    assert summary["tool_calls"] == 2
    assert summary["retries"] == 1 and summary["solved_first_try"] == 0


def test_controls_check_an_invalid_term_and_sorry(sample, tmp_path, lean):
    source = sample.read_text() + "theorem second : True := trivial\n"
    sample.write_text(source)
    result = invoke(tmp_path, "--jobs", "2", limit=2)
    assert result.returncode == 0, result.stderr
    summary = json.loads(result.stdout)["summary"]
    assert (summary["restored"], summary["false_accepts"]) == (2, 0)
    assert summary["missed_sorry"] == 0
    assert sample.read_text() == source


@pytest.mark.parametrize("bad", [
    '{"id":"unknown","proof":"by rfl"}',
    '{"id":',
    '{"id":"Mathlib/Data/Nat/Basic.lean::Demo.same[proof]","proof":"by rfl","tokens":true}',
    '{"id":"Mathlib/Data/Nat/Basic.lean::Demo.same[proof]","proof":"by rfl","tool_calls":-1}',
])
def test_invalid_prediction_reports_location(sample, tmp_path, bad):
    answers = tmp_path / "answers.jsonl"
    answers.write_text(bad)
    result = invoke(tmp_path, "--predictions", str(answers))
    assert result.returncode == 2
    assert "answers.jsonl:1" in result.stderr


def test_with_goals_changes_only_the_extra_prompt_field(sample, tmp_path, lean):
    sample.write_text("""section
variable {α : Type} (p : α → Bool)
theorem same (a : α) (ha : p a) : p a := by exact ha
end
""")
    plain, rich = tmp_path / "plain.jsonl", tmp_path / "rich.jsonl"
    assert invoke(tmp_path, "--export", str(plain)).returncode == 0
    result = invoke(tmp_path, "--export", str(rich), "--with-goals")
    assert result.returncode == 0, result.stderr
    prompt = json.loads(rich.read_text())
    state = prompt.pop("proof_state")
    assert prompt == json.loads(plain.read_text())
    goal, = state["goals"]
    assert goal["goal"] == "p a = true"
    assert goal["hypotheses"]["p"] == "α → Bool"
    assert "exact ha" not in rich.read_text() and "exact ha" in sample.read_text()


def test_export_with_goals_does_not_publish_partial_output(sample, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "")
    rich = tmp_path / "rich.jsonl"
    result = invoke(tmp_path, "--export", str(rich), "--with-goals")
    assert result.returncode == 2
    assert "toolchain" in result.stderr and not rich.exists()


def test_compare_scores_on_the_same_tasks(sample, tmp_path, lean):
    original = sample.read_text() + "theorem other : True := trivial\n"
    sample.write_text(original)
    without = tmp_path / "without.jsonl"
    with_goals = tmp_path / "with.jsonl"

    def line(sym, proof):
        return json.dumps({"id": f"Mathlib/Data/Nat/Basic.lean::{sym}[proof]", "proof": proof}) + "\n"

    without.write_text(line("Demo.same", "by sorry") + line("other", "trivial"))
    with_goals.write_text(line("other", "by sorry") + line("Demo.same", "by rfl") + line("other", "trivial"))
    result = invoke(tmp_path, "--compare", str(without), str(with_goals), "--jobs", "2", limit=2)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    summary = report["summary"]
    assert (summary["without_goals"]["solved"], summary["with_goals"]["solved"]) == (1, 2)
    assert summary["with_goals"]["retries"] == 1
    assert summary["first_try"]["gained"] == summary["first_try"]["lost"] == 1
    assert summary["eventual"] == {
        "gained": 1, "lost": 0, "both": 1, "neither": 0, "delta_percentage_points": 50.0,
    }
    row = next(row for row in report["results"] if "Demo.same" in row["id"])
    assert row["without_goals"][0]["proof_state"]["goals"][0]["goal"] == "x = x"
    assert sample.read_text() == original


def test_comparison_rejects_mismatched_tasks(sample, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_text('{"id":"Mathlib/Data/Nat/Basic.lean::Demo.same[proof]", "proof":"by rfl"}\n')
    b.touch()
    result = invoke(tmp_path, "--compare", str(a), str(b))
    assert result.returncode == 2 and "same task" in result.stderr


@pytest.mark.parametrize("broken", ["toolchain", "import"])
def test_comparison_excludes_infrastructure_failures(sample, tmp_path, monkeypatch, broken, request):
    if broken == "import":
        request.getfixturevalue("lean")
        sample.write_text("import MissingImport\n" + sample.read_text())
    else:
        monkeypatch.setenv("PATH", "")
    attempts = tmp_path / "attempts.jsonl"
    attempts.write_text('{"id":"Mathlib/Data/Nat/Basic.lean::Demo.same[proof]", "proof":"by rfl"}\n')
    result = invoke(tmp_path, "--compare", str(attempts), str(attempts))
    assert result.returncode == 1
    report = json.loads(result.stdout)
    summary = report["summary"]
    assert summary["failures"] == 2
    assert "first_try" not in summary and "eventual" not in summary
    assert broken in report["results"][0]["with_goals"][0]["failure"].lower()


def test_export_excludes_proofs_whose_helper_would_leak(sample, tmp_path):
    sample.write_text("theorem t : True := helper\nwhere helper : True := by trivial\n")
    out = tmp_path / "problems.jsonl"
    result = invoke(tmp_path, "--export", str(out))
    assert result.returncode == 2 and "0 selectable" in result.stderr
    assert not out.exists()


def test_empty_proof_baseline_is_rejected_and_duplicate_theorems_skipped(sample, tmp_path):
    result = invoke(tmp_path, "--proof", "   ")
    assert result.returncode == 2 and "non-empty --proof" in result.stderr
    sample.write_text(
        "theorem dup : True := by trivial\n"
        "theorem dup : True := by exact True.intro\n"
        "theorem unique : True := by trivial\n"
    )
    out = tmp_path / "problems.jsonl"
    exported = invoke(tmp_path, "--export", str(out))
    assert exported.returncode == 0, exported.stderr
    assert json.loads(out.read_text())["id"] == "Mathlib/Data/Nat/Basic.lean::unique[proof]"
