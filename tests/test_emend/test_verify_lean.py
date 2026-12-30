"""Transactional proof edits with optional Lean integration tests."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest
from typer.testing import CliRunner

from emend.cli import app
from emend.component_selector import parse_extended_selector


@pytest.fixture
def demo(tmp_path):
    path = tmp_path / "Demo.lean"
    path.write_text("""namespace Demo
theorem later : True := by sorry
theorem eq₁ (x : Nat) : x = x := by sorry
end Demo
""")
    return path


def run_set(path, value, *args, symbol="Demo.eq₁[proof]"):
    return CliRunner().invoke(app, [
        "edit", "set", f"{path}::{symbol}", value, "--verify", "--json", *args,
    ])


def test_premise_search_respects_implicit_init_and_explicit_prelude(demo, lean):
    from emend.languages.lean.premises import library_index, nearby_names

    index = library_index(demo)
    assert nearby_names(index, "Nat.comm_add")[0] == "Nat.add_comm"
    demo.write_text("prelude\n")
    assert library_index(demo) == {}


def test_batch_rejects_unsupported_verification(demo):
    before = demo.read_bytes()
    ops = demo.with_suffix(".json")
    ops.write_text(json.dumps({"operations": [{"edit": {
        "selector": f"{demo}::Demo.eq₁[proof]", "value": "by exact 123", "verify": True,
    }}]}))
    result = CliRunner().invoke(app, ["edit", "batch", str(ops), "--apply"])
    assert result.exit_code == 2 and "verify" in result.output
    assert demo.read_bytes() == before


def test_compiler_accepts_preview_then_atomic_apply(demo, lean):
    demo.chmod(0o640)
    before = demo.read_bytes()
    preview = run_set(demo, "by rfl")
    assert preview.exit_code == 0, preview.output
    row = json.loads(preview.stdout)
    assert row["verified"] and not row["applied"]
    assert row["details"]["axioms"] == []
    assert "by rfl" in row["diff"]
    assert demo.read_bytes() == before
    applied = run_set(demo, "by rfl", "--apply")
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.stdout)["applied"]
    assert demo.read_bytes() == before.replace(b"x = x := by sorry", b"x = x := by rfl")
    assert demo.stat().st_mode & 0o777 == 0o640
    assert set(demo.parent.iterdir()) == {demo}


@pytest.mark.parametrize("proof", ["by sorry", "by admit", "by exact unfinished x"])
def test_proof_cannot_depend_on_sorry_even_with_warnings_disabled(demo, lean, proof):
    demo.write_text("""namespace Demo
set_option warn.sorry false
theorem unfinished (x : Nat) : x = x := by sorry
theorem eq₁ (x : Nat) : x = x := by rfl
end Demo
""")
    before = demo.read_bytes()
    result = run_set(demo, proof, "--apply")
    assert result.exit_code == 1, result.output
    details = json.loads(result.stdout)["details"]
    assert "sorryAx" in details["axioms"]
    assert details["proof_state"]["phase"] == "initial"
    assert details["proof_state"]["goals"] == [{"hypotheses": {"x": "Nat"}, "goal": "x = x"}]
    assert demo.read_bytes() == before


@pytest.mark.parametrize("extra", ["theorem extra : True := trivial", "where extra : True := by sorry"])
def test_verification_is_confined_to_the_proof_term(demo, lean, extra):
    before = demo.read_bytes()
    result = run_set(demo, f"by rfl\n{extra}", "--apply")
    assert result.exit_code == 1, result.output
    assert not json.loads(result.stdout)["verified"]
    assert demo.read_bytes() == before


@pytest.mark.parametrize("proof", [
    "by rfl -- done", "by rfl -- done \t ", "by\n  rfl\n  -- done", "by rfl /- a /- b -/ -/",
])
def test_proof_may_end_in_a_comment(demo, lean, proof):
    before = demo.read_text()
    result = run_set(demo, proof, "--apply")
    assert result.exit_code == 0, result.output
    assert demo.read_text() == before.replace("x = x := by sorry", f"x = x := {proof}")


def test_trailing_comment_cannot_hide_the_next_declaration(demo, lean):
    demo.write_text("theorem a : True := by sorry theorem b : True := trivial\n")
    before = demo.read_bytes()
    result = run_set(demo, "by trivial -- done", "--apply", symbol="a[proof]")
    assert result.exit_code == 1, result.output
    assert demo.read_bytes() == before
    result = run_set(demo, "by trivial /- done -/", "--apply", symbol="a[proof]")
    assert result.exit_code == 0, result.output


def test_missing_toolchain_allows_only_syntax_operations(demo, monkeypatch):
    monkeypatch.setenv("PATH", "")
    before = demo.read_bytes()
    result = run_set(demo, "by rfl", "--apply")
    assert result.exit_code == 2, result.output
    row = json.loads(result.stdout)
    assert not row["verified"] and not row["applied"]
    assert "lean" in row["diagnostics"][0]["message"].lower()
    target = f"{demo}::Demo.eq₁"
    goals = CliRunner().invoke(app, ["analyze", "goals", target, "--json"])
    assert goals.exit_code == 2 and "lean" in json.loads(goals.stdout)["error"].lower()
    syntax = CliRunner().invoke(app, ["edit", "set", target + "[proof]", "by rfl"])
    assert syntax.exit_code == 0 and "by rfl" in syntax.stdout
    assert demo.read_bytes() == before


def test_timed_out_check_does_not_replace_source(demo, monkeypatch, tmp_path):
    import os
    import shlex
    import sys

    if os.name != "posix":
        pytest.skip("POSIX shell wrapper required")
    binary = tmp_path / "lean"
    binary.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -c 'import time; time.sleep(10)'\n")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    before = demo.read_bytes()
    result = run_set(demo, "by rfl", "--apply", "--verify-timeout", "0.2")
    assert result.exit_code == 2
    assert "timed out" in json.loads(result.stdout)["diagnostics"][0]["message"]
    assert demo.read_bytes() == before


def test_verified_publish_respects_concurrent_writers(demo):
    fcntl = pytest.importorskip("fcntl")
    from emend.edit_session import publish_verified_source

    before = demo.read_bytes()
    with demo.open("rb") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX)
        with pytest.raises(ValueError):
            publish_verified_source(demo, before, b"other")
    assert demo.read_bytes() == before
    assert not list(demo.parent.glob(".emend-*"))


def test_concurrent_source_change_wins_over_verified_edit(demo, monkeypatch):
    from emend.languages.lean import verification

    def concurrent(command, cwd, source, timeout):
        assert b"by rfl" in source
        assert b"by rfl" not in demo.read_bytes()
        demo.write_bytes(b"-- other editor\n")
        return 0, json.dumps({"emendVerification": 1, "version": "4", "status": "checked",
                              "nameEnd": 2, "end": len(source), "theorem": "Demo.eq₁",
                              "axioms": []}).encode(), b""

    monkeypatch.setattr(verification, "_run", concurrent)
    result = run_set(demo, "by rfl", "--apply")
    assert result.exit_code == 2
    assert "changed" in json.loads(result.stdout)["diagnostics"][0]["message"]
    assert demo.read_bytes() == b"-- other editor\n"


@pytest.mark.parametrize(("code", "patch", "diagnostic"), [
    (0, None, None),
    (1, {}, None),
    (-9, {}, None),
    (0, {"version": ""}, None),
    (0, {"emendVerification": True}, None),
    (0, {"axioms": None}, None),
    (0, {"proof_state": {"phase": "before", "goals": [None]}}, None),
    (0, {}, {"severity": "warning", "pos": {"line": "a", "column": 0}, "data": "invalid"}),
])
def test_invalid_verifier_output_does_not_authorize_edits(demo, monkeypatch, code, patch, diagnostic):
    from emend.languages.lean import verification

    def malformed(command, cwd, source, timeout):
        receipt = {"emendVerification": 1, "status": "checked", "version": "4",
                   "nameEnd": 2, "end": len(source), "theorem": "Demo.eq₁", "axioms": []}
        records = [] if patch is None else [receipt | patch]
        if diagnostic:
            records.insert(0, diagnostic)
        return code, "\n".join(map(json.dumps, records)).encode(), b""

    before = demo.read_bytes()
    monkeypatch.setattr(verification, "_run", malformed)
    result = run_set(demo, "by rfl", "--apply")
    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout)["diagnostics"][0]["kind"] == "VerificationError"
    assert demo.read_bytes() == before


def test_private_theorem_unicode_crlf_and_quoted_names(tmp_path, lean):
    from emend.transform import verify_component_edit

    path = tmp_path / "Test.lean"
    path.write_bytes("namespace Ω\r\nprivate theorem «eq.f» (α : Type) (a : α) : a = a := by sorry\r\nend Ω\r\n".encode())
    before = path.read_bytes()
    target = parse_extended_selector(f"{path}::Ω.«eq.f»[proof]")
    result = verify_component_edit(target, "by\n  rfl", apply=True)
    assert result.verified and result.applied
    assert path.read_bytes() == before.replace(b"by sorry", b"by\r\n  rfl")


def test_uses_lake_environment_for_imports(tmp_path, lean):
    if not shutil.which("lake"):
        pytest.skip("Lake not installed")
    (tmp_path / "lakefile.toml").write_text('name = "demo"\n[[lean_lib]]\nname = "Demo"\n')
    package = tmp_path / "Demo"
    package.mkdir()
    (package / "pyproject.toml").touch()  # A nested project must not hide Lake.
    (package / "Base.lean").write_text(
        "namespace Demo\ntheorem prior : True := by trivial\ntheorem hole : True := by sorry\nend Demo\n"
    )
    subprocess.run(["lake", "build", "Demo.Base"], cwd=tmp_path, check=True, timeout=60)
    path = package / "Main.lean"
    path.write_text("import Demo.Base\nnamespace Demo\ntheorem eq₁ : True := sorry\nend Demo\n")
    before = path.read_bytes()
    admitted = run_set(path, "by exact hole", "--apply")
    assert admitted.exit_code == 1, admitted.output
    assert "sorryAx" in json.loads(admitted.stdout)["details"]["axioms"]
    assert path.read_bytes() == before
    result = run_set(path, "by exact prior", "--apply")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["verified"]
    assert "by exact prior" in path.read_text()
    assert not (tmp_path / ".lake/build/lib/lean/Demo/Main.olean").exists()


def test_verify_noop_exposes_custom_axioms(demo, lean):
    demo.write_text("axiom given : False\ntheorem t : False := given\n")
    before = demo.stat()
    result = run_set(demo, "given", "--apply", symbol="t[proof]")
    assert result.exit_code == 0, result.output
    row = json.loads(result.stdout)
    assert row["verified"] and not row["applied"] and not row["diff"]
    assert row["details"]["axioms"] == ["given"]
    assert demo.stat().st_ino == before.st_ino


@pytest.mark.parametrize(("symbol", "options"), [
    ("Demo.*[proof]", []), ("Demo.eq₁[body]", []), ("Demo.eq₁", []), ("Demo.eq₁[statement]", []),
    ("Demo.eq₁[proof]", ["--verify-timeout", "0"]),
    ("Demo.eq₁[proof]", ["--verify-timeout", "nan"]),
    ("Demo.eq₁[proof]", ["--returns", "True"]), ("Demo.eq₁[proof]", ["--rm"]),
])
def test_invalid_verify_options_do_not_start_lean(demo, monkeypatch, symbol, options):
    from emend.languages.lean import verification

    monkeypatch.setattr(verification, "_run", lambda *args: pytest.fail("unexpected compiler launch"))
    before = demo.read_bytes()
    result = run_set(demo, "by rfl", "--apply", *options, symbol=symbol)
    assert result.exit_code == 2, result.output
    assert not json.loads(result.stdout)["verified"]
    assert demo.read_bytes() == before


@pytest.fixture
def compiler_inputs(lean, monkeypatch):
    from emend.languages.lean import verification

    calls = []
    run = verification._run

    def capture(command, cwd, source, timeout):
        calls.append((source, timeout))
        return run(command, cwd, source, timeout)

    monkeypatch.setattr(verification, "_run", capture)
    return calls


def test_failed_tactic_reports_its_local_context_in_one_check(demo, compiler_inputs):
    demo.write_text("namespace Demo\ntheorem eq₁ (α : Prop) : α → α := by sorry\nend Demo\n")
    before = demo.read_bytes()
    proof = "by\n  intro h\n  exact True.intro"
    result = run_set(demo, proof, "--apply")
    assert result.exit_code == 1, result.output
    row = json.loads(result.stdout)
    assert not row["verified"] and not row["applied"]
    assert any(d["severity"] == "error" and d["line"] == 4 and d["message"] for d in row["diagnostics"])
    assert [source for source, _ in compiler_inputs] == [before.replace(b"by sorry", proof.encode())]
    assert demo.read_bytes() == before
    state = row["details"]["proof_state"]
    assert (state["phase"], state["line"], state["column"]) == ("before", 4, 2)
    goal, = state["goals"]
    assert goal["hypotheses"] == {"α": "Prop", "h": "α"}
    assert goal["goal"] == "α"


def test_verifier_failure_shows_compiler_output_despite_toolchain_warning():
    from emend.language_plugins import VerificationError
    from emend.languages.lean.verification import _result

    with pytest.raises(VerificationError, match="compile failure"):
        _result(1, b"compile failure", b"unrelated warning", "Task.lean")


def test_explained_goal_uses_declaration_types_and_keeps_proofs_masked(demo, lean):
    from emend.transform import initial_proof_state, verify_component_edit

    demo.write_text("""def Unchanged (n : Nat) : Prop := n + 0 = n
structure Accepted (n : Nat) : Prop where
  ok : Unchanged n
structure Certified (n : Nat) : Prop extends Accepted n where
  nonnegative : 0 ≤ n
theorem trial (n : Nat) (h : Certified n) : Unchanged n := by exact h.ok
""")
    target = parse_extended_selector(f"{demo}::trial[proof]")
    plain = initial_proof_state(target)
    assert "focus" not in plain["goals"][0]
    explained = initial_proof_state(target, explain=True)
    focus = explained["goals"][0].pop("focus")
    assert plain == explained
    assert "Unchanged" in focus["target"] and {"Accepted", "Certified"} <= set(focus["context"])
    assert any("n + 0 = n" in item for item in focus["definitions"])
    assert any("Accepted" in item and "ok" in item for item in focus["definitions"])
    assert "h.ok" not in str(focus)
    attempt = verify_component_edit(target, "by skip", explain=True)
    assert not attempt.verified
    assert attempt.details["proof_state"]["goals"][0]["focus"] == focus


def test_explained_goal_uses_one_definition_layer_without_bare_type_matches(demo, lean):
    from emend.transform import initial_proof_state

    demo.write_text("""def Original (n : Nat) : Prop := n = 0
def Alias (n : Nat) : Prop := Original n
def Wrapped (n : Nat) : Prop := Alias n
theorem trial (n : Nat) (h : Alias n) : Wrapped n := by exact h
""")
    target = parse_extended_selector(f"{demo}::trial[proof]")
    focus = initial_proof_state(target, explain=True)["goals"][0]["focus"]
    assert {"Wrapped", "Alias"} <= set(focus["target"])
    assert {"Alias", "Original"} <= set(focus["context"])
    assert "Original" not in focus["target"]
    assert "Nat" not in focus["target"] + focus["context"]


def test_explanations_omit_definitions_with_inline_proof_values(demo, lean):
    from emend.transform import initial_proof_state

    demo.write_text("""def Flag : Prop := let witness : True := True.intro; witness = witness
def EvenZero (n : Nat) : Prop := n + 0 = n
theorem trial (n : Nat) (h : Flag) : EvenZero n := by simp [EvenZero]
""")
    target = parse_extended_selector(f"{demo}::trial[proof]")
    focus = initial_proof_state(target, explain=True)["goals"][0]["focus"]
    assert "Flag" in focus["context"]
    assert "True.intro" not in str(focus)
    assert any("EvenZero" in s for s in focus["definitions"])
    assert all("witness" not in s and "True.intro" not in s for s in focus["definitions"])


def test_initial_state_exposes_only_outer_conjuncts_in_the_local_context(demo, lean):
    from emend.transform import initial_proof_state
    selector = parse_extended_selector(f"{demo}::t[proof]")
    prefix = "theorem t (P Q : Prop) (α : Type) : "
    demo.write_text(prefix + "(P ∨ Q) ∧ (P → Q) := by sorry\n")
    goal, = initial_proof_state(selector)["goals"]
    assert goal["conjuncts"] == ["P ∨ Q", "P → Q"]
    demo.write_text(prefix + "∃ _ : α, P ∧ Q := by sorry\n")
    goal, = initial_proof_state(selector)["goals"]
    assert "conjuncts" not in goal
    result = run_set(demo, "by exact False", symbol="t[proof]")
    row = json.loads(result.stdout)
    assert row["details"]["proof_start"] == {"line": 1, "column": len(prefix + "∃ _ : α, P ∧ Q := ")}


def test_unsolved_tactic_reports_multiple_remaining_goals(demo, lean):
    demo.write_text("theorem t (P Q : Prop) : P ∧ Q := by sorry\n")
    result = run_set(demo, "by constructor", symbol="t[proof]")
    assert result.exit_code == 1, result.output
    state = json.loads(result.stdout)["details"]["proof_state"]
    assert state["phase"] == "after"
    assert [g["goal"] for g in state["goals"]] == ["P", "Q"]
    assert [g["case"] for g in state["goals"]] == ["left", "right"]


def test_no_progress_tactic_exposes_section_binders(demo, lean):
    demo.write_text("""section
variable {α : Type} (p : α → Bool)
theorem t (a : α) (ha : p a) : p a := by sorry
end
""")
    result = run_set(demo, "by simp", symbol="t[proof]")
    assert result.exit_code == 1, result.output
    row = json.loads(result.stdout)
    assert any("made no progress" in d["message"] for d in row["diagnostics"])
    goal, = row["details"]["proof_state"]["goals"]
    assert goal["hypotheses"]["p"] == "α → Bool"
    assert goal["hypotheses"]["ha"] == goal["goal"] == "p a = true"


def test_analyze_goals_masks_an_existing_proof(demo, compiler_inputs):
    original = "theorem same (α : Type) (a : α) : a = a := by exact Eq.refl a\n"
    demo.write_text(original)
    selector = f"{demo}::same"
    result = CliRunner().invoke(app, ["analyze", "goals", selector, "--json", "--timeout", "30"])
    assert result.exit_code == 0, result.output
    row = json.loads(result.stdout)
    assert row["selector"] == selector
    assert row["proof_state"]["goals"] == [{
        "goal": "a = a", "hypotheses": {"α": "Type", "a": "α"},
    }]
    assert "Eq.refl" not in result.stdout and "diff" not in row
    assert compiler_inputs == [(original.replace("by exact Eq.refl a", "by sorry").encode(), 30)]
    assert demo.read_text() == original


def test_analyze_goals_text_and_failed_edit(demo, lean):
    selector = f"{demo}::Demo.eq₁[proof]"
    result = CliRunner().invoke(app, ["analyze", "goals", selector])
    assert result.exit_code == 0, result.output
    assert "x : Nat" in result.stdout and "⊢ x = x" in result.stdout
    result = CliRunner().invoke(app, ["edit", "set", selector, "by exact True.intro", "--verify"])
    assert result.exit_code == 1
    assert "⊢ x = x" in result.stderr and "x : Nat" in result.stderr


@pytest.mark.parametrize("selector", ["X.py::foo", "X.lean::*", "X.lean::t[statement]"])
def test_goals_requires_an_exact_proof(tmp_path, selector, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["analyze", "goals", selector, "--json"])
    assert result.exit_code == 2, result.output
    row = json.loads(result.stdout)
    assert row["selector"] == selector and row["error"] and "proof_state" not in row


def test_non_tactic_proof_gets_expected_type(demo, lean):
    result = run_set(demo, "True.intro")
    assert result.exit_code == 1, result.output
    goal, = json.loads(result.stdout)["details"]["proof_state"]["goals"]
    assert goal == {"hypotheses": {"x": "Nat"}, "goal": "x = x"}


def test_goals_in_projects_with_warnings_as_errors(demo, lean):
    demo.write_text("set_option warningAsError true\ntheorem t (x : Nat) : x = x := rfl\n")
    before = demo.read_bytes()
    result = CliRunner().invoke(app, ["analyze", "goals", f"{demo}::t", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["proof_state"]["goals"][0]["goal"] == "x = x"
    rejected = run_set(demo, "by sorry", "--apply", symbol="t[proof]")
    assert rejected.exit_code == 1, rejected.output
    assert not json.loads(rejected.stdout)["verified"]
    assert demo.read_bytes() == before


def test_nested_failed_tactic_preserves_case_and_local_values(demo, lean):
    demo.write_text("theorem t (P : Prop) (x : Nat) : True ∧ P := by sorry\n")
    proof = "by\n  constructor\n  · trivial\n  · let y := x + 1\n    exact True.intro"
    result = run_set(demo, proof, symbol="t[proof]")
    assert result.exit_code == 1
    state = json.loads(result.stdout)["details"]["proof_state"]
    goal, = state["goals"]
    assert (goal["case"], goal["goal"]) == ("right", "P")
    assert goal["hypotheses"]["y"] == "Nat" and goal["values"]["y"] == "x + 1"


@pytest.mark.parametrize("proof", ["by intro h; sorry", "by intro h; admit", "fun h => sorry"])
def test_admission_after_a_partial_proof_reports_the_hole(demo, lean, proof):
    demo.write_text("theorem t (P : Prop) : P → P := by sorry\n")
    result = run_set(demo, proof, symbol="t[proof]")
    assert result.exit_code == 1, result.output
    row = json.loads(result.stdout)
    assert "sorryAx" in row["details"]["axioms"]
    state = row["details"]["proof_state"]
    assert state["phase"] == "before"
    goal, = state["goals"]
    assert goal["goal"] == "P" and goal["hypotheses"]["h"] == "P"


def test_shadowed_hypotheses_are_not_overwritten(demo, lean):
    demo.write_text("theorem t (x : Nat) : True → True := by sorry\n")
    result = run_set(demo, "by intro x; exact False", symbol="t[proof]")
    assert result.exit_code == 1
    goal, = json.loads(result.stdout)["details"]["proof_state"]["goals"]
    assert list(goal["hypotheses"].values()) == ["Nat", "True"]
    assert goal["hypotheses"]["x"] == "True"


def test_lake_invocation_and_goal_protocol_without_local_lean(demo, monkeypatch):
    from emend.languages.lean import verification

    root = demo.parent
    (root / "lakefile.lean").touch()
    (root / "Lib").mkdir()
    (root / "Lib/pyproject.toml").touch()
    demo = demo.rename(root / "Lib/Demo.lean")

    def simulated(command, cwd, source, timeout):
        assert cwd == root and timeout == 20
        assert command[:4] == ["lake", "env", "lean", "--run"]
        assert command[-3:] == [str(demo.relative_to(root)), "Demo", "eq₁"]
        # Both offsets exclude whitespace and count bytes even after Unicode.
        start, end = map(int, command[command.index("--run") + 2:][:2])
        assert source[start:end] == "by exact ρ".encode()
        assert b"\r" not in source
        error = {"severity": "error", "kind": "example", "data": "unknown ρ",
                 "pos": {"line": 3, "column": 42}}
        receipt = {
            "emendVerification": 1, "version": "4", "status": "rejected",
            "proof_state": {
                "phase": "before", "line": 3, "column": 36,
                "goals": [{"case": None, "goal": "x = x", "locals": [
                    ["β", "Type", None], ["x", "β", None], ["y", "β", "x"],
                ]}],
            },
        }
        return 1, "\n".join(map(json.dumps, [error, receipt])).encode(), b""

    demo.write_bytes(demo.read_bytes().replace(b"\n", b"\r\n"))
    before = demo.read_bytes()
    monkeypatch.setattr(verification, "_run", simulated)
    result = run_set(demo, "  by exact ρ\n", "--apply", "--verify-timeout", "20")
    assert result.exit_code == 1, result.output
    row = json.loads(result.stdout)
    goal, = row["details"]["proof_state"]["goals"]
    assert list(goal["hypotheses"]) == ["β", "x", "y"]
    assert goal["values"] == {"y": "x"}
    assert "β" in result.stdout and "ρ" in result.stdout
    assert not row["applied"] and demo.read_bytes() == before


@pytest.mark.parametrize("other_first", [True, False])
def test_goals_can_inspect_one_declaration_in_an_unfinished_module(demo, lean, other_first):
    other = "theorem other : True := by exact missingProof\n"
    target = "theorem t (P : Prop) : P → P := by sorry\n"
    demo.write_text("set_option warn.sorry false\n" + (other + target if other_first else target + other))
    before = demo.read_bytes()
    result = CliRunner().invoke(app, ["analyze", "goals", f"{demo}::t", "--json"])
    assert result.exit_code == 0, result.output
    state = json.loads(result.stdout)["proof_state"]
    assert state["goals"] == [{"hypotheses": {"P": "Prop"}, "goal": "P → P"}]

    # A goal is useful even though a different declaration prevents publication.
    rejected = run_set(demo, "by intro h; exact h", "--apply", symbol="t[proof]")
    assert rejected.exit_code == 1
    row = json.loads(rejected.stdout)
    assert not row["applied"] and "proof_state" not in row["details"]
    diagnostic = row["diagnostics"][0]
    assert diagnostic["line"] == (2 if other_first else 3)
    assert diagnostic["severity"] == "error" and "missingProof" in diagnostic["message"]
    assert demo.read_bytes() == before


def test_goals_do_not_publish_a_synthetic_target_for_a_broken_statement(demo, lean):
    demo.write_text("theorem t : List Unknown = [] := sorry\n")
    result = CliRunner().invoke(app, ["analyze", "goals", f"{demo}::t", "--json"])
    assert result.exit_code == 2, result.output
    assert "proof_state" not in json.loads(result.stdout)


def test_inspect_and_complete_an_empty_tactic_block(demo, lean):
    demo.write_text("theorem t (P : Prop) : P → P := by\n")
    result = CliRunner().invoke(app, ["analyze", "goals", f"{demo}::t", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["proof_state"]["goals"][0]["goal"] == "P → P"
    accepted = run_set(demo, "by intro h; exact h", "--apply", symbol="t[proof]")
    assert accepted.exit_code == 0, accepted.output
    assert demo.read_text() == "theorem t (P : Prop) : P → P := by intro h; exact h\n"


@pytest.mark.parametrize(("status", "kind", "exit_code"), [
    ("checked", None, 0),
    ("checked", "sorryAx", 1),
    ("checked", "proofRange", 1),
    ("importFailed", "VerificationError", 2),
    ("notFound", "notFound", 1),
    ("noRange", "noRange", 1),
])
def test_verification_receipts_without_a_toolchain(demo, monkeypatch, status, kind, exit_code):
    from emend.languages.lean import verification

    def run(command, cwd, source, timeout):
        report = {"emendVerification": 1, "version": "4.20.0", "status": status}
        if status == "checked":
            name = "eq₁".encode()
            end = source.index(b"\nend Demo")
            report.update(
                theorem="Demo.eq₁", nameEnd=source.index(name) + len(name),
                end=end - 1 if kind == "proofRange" else end,
                axioms=["sorryAx"] if kind == "sorryAx" else [],
            )
        return int(status != "checked"), json.dumps(report).encode(), b""

    monkeypatch.setattr(verification, "_run", run)
    before = demo.read_text()
    result = run_set(demo, "by rfl", "--apply")
    assert result.exit_code == exit_code, result.output
    payload = json.loads(result.stdout)
    if kind:
        assert payload["diagnostics"][0]["kind"] == kind
        assert not payload["applied"] and demo.read_text() == before
    else:
        assert payload["verified"] and payload["applied"]
        assert demo.read_text() == before.replace("x = x := by sorry", "x = x := by rfl")


def test_goals_receipt_without_a_toolchain(demo, monkeypatch):
    from emend.languages.lean import verification

    def run(command, cwd, source, timeout):
        name = "eq₁".encode()
        return 0, json.dumps({
            "emendVerification": 1, "version": "4.20.0", "status": "checked",
            "theorem": "Demo.eq₁", "axioms": ["sorryAx"],
            "nameEnd": source.index(name) + len(name), "end": source.index(b"\nend Demo"),
            "proof_state": {"phase": "initial", "line": 3, "column": 34,
                            "goals": [{"goal": "x = x", "locals": [["x", "Nat", None]], "case": None}]},
        }).encode(), b""

    monkeypatch.setattr(verification, "_run", run)
    args = ["analyze", "goals", f"{demo}::Demo.eq₁"]
    result = CliRunner().invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["proof_state"]["goals"][0]["goal"] == "x = x"
    assert "⊢ x = x" in CliRunner().invoke(app, args).stdout


def test_missing_file_and_unpaired_timeout(demo):
    missing = demo.parent / "Missing.lean"
    assert run_set(missing, "by rfl").exit_code == 3
    assert CliRunner().invoke(app, ["analyze", "goals", f"{missing}::t"]).exit_code == 3
    bad_timeout = CliRunner().invoke(app, [
        "edit", "set", f"{demo}::Demo.eq₁[proof]", "by rfl", "--verify-timeout", "5", "--json",
    ])
    assert bad_timeout.exit_code == 2
    assert "requires --verify" in json.loads(bad_timeout.stdout)["diagnostics"][0]["message"]
