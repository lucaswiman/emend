"""Regression tests for the paired agent benchmark, offline by default."""
from pathlib import Path

import pytest

from emend.languages.lean.premises import relevant


@pytest.fixture(autouse=True)
def repo(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))


@pytest.mark.parametrize("namespace,statement,proof,expected", [
    ("open Classical", "(p : Prop) : p ∨ ¬ p", "by exact em p", "Classical.choice"),
    ("axiom Extra.choice : False\nopen Extra", ": False", "by exact choice", "Extra.choice"),
])
def test_plain_lean_grader_uses_qualified_axioms(
    lean, tmp_path, monkeypatch, namespace, statement, proof, expected
):
    from benchmarks.agent.worker import check_proof

    monkeypatch.chdir(tmp_path)
    Path("Task.lean").write_text(f"import Init\n{namespace}\ntheorem trial {statement} := by sorry\n")
    result = check_proof(proof)
    assert expected in result["axioms"]
    assert result["verified"] is (expected == "Classical.choice")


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


@pytest.mark.parametrize("goal,extra", [
    ("Z X", {"p": "P X"}),
    ("¬ P X", {"n": "¬ Z X"}),
    ("¬P X", {"n": "¬Z X"}),
    ("False", {"p": "P X", "n": "¬ Z X"}),
])
def test_compiler_paths_for_implications_and_obstructions(goal, extra):
    from emend.languages.lean.premises import plan

    def rule(head, *needs):
        return dict(name="demo." + head, head=head, type="public", needs=needs, unary=True)

    data = [dict(rule("Z", "P"), name="concrete", unary=False), rule("L", "Z"),
            rule("Z", "L"), rule("Z", "F", "G"), rule("G", "Q"), rule("F", "Q"), rule("Q", "P")]
    g = {"goal": goal, "hypotheses": dict(extra, h="L Y")}
    steps = plan(data, g)
    assert [r["head"] for r in steps] == ["Q", "F", "G", "Z"]
    assert not plan(data, dict(g, hypotheses={"h": "P Y"}))


def test_script_baseline_has_only_one_attempt_and_no_answer_input():
    from benchmarks.agent.lean_controls import script

    steps = [{"head": "Reachable", "name": "Pkg.next", "explicit": 0},
             {"head": "Done", "name": "Pkg.finish", "explicit": 1}]
    assert script("¬Start α", steps) == (
        "by\n  intro step\n  have : Reachable α := Pkg.next\n"
        "  exact ‹¬ Done α› (Pkg.finish (by assumption))")
    assert script("Done α", steps[:1]) == "by\n  exact Pkg.next"
    assert script("Done α", []) is None


def test_transfer_planner_tracks_types_and_actual_maps():
    from emend.languages.lean.premises import plan

    def rule(head, *needs, transfer=None):
        return dict(name="P." + head, head=head, type="public", needs=list(needs),
                    unary=transfer is None, transfer=transfer)

    data = [rule("A", "P"), rule("B", "A", "Continuous", "Injective",
                                transfer={"needs": [[1], [2], [2]], "target": 0}),
            rule("Z", "B", "Q")]
    hyps = {"p": "P Y", "q": "Q X", "e": "X → Y", "h": "Continuous e",
            "i": "Function.Injective e"}
    goal = {"goal": "Z X", "hypotheses": hyps}
    path = plan(data, goal)
    assert [(step["head"], step["carrier"]) for step in path] == [("A", "Y"), ("B", "X"), ("Z", "X")]
    assert path[1]["maps"] == ["e"]
    for change in [dict(h="Continuous f", f="X → Y"), dict(e="Y → X"), dict(q="Q Y"),
                   dict(i="¬ Function.Injective e"), dict(p="P X")]:
        assert plan(data, dict(goal, hypotheses={**hyps, **change})) == []
    assert plan(data, {"goal": "¬P Y", "hypotheses": {**hyps, "p": "¬ Z X"}}) == path


def test_retract_requires_a_matching_pair_of_maps():
    from emend.languages.lean.premises import plan

    rule = dict(name="P.retract", head="P", type="public",
                needs=["P", "Continuous", "Continuous", "LeftInverse"],
                transfer={"needs": [[1], [2], [3], [3, 2]], "target": 0})
    hyps = {"p": "P Y", "e": "X → Y", "r": "Y → X", "he": "Continuous e",
            "hr": "Continuous r", "inv": "Function.LeftInverse r e"}
    goal = {"goal": "P X", "hypotheses": hyps}
    assert plan([rule], goal)[0]["maps"] == ["e", "r"]
    for change in [dict(inv="Function.LeftInverse e r"), dict(r="X → Y"), dict(hr="Continuous e")]:
        assert not plan([rule], dict(goal, hypotheses={**hyps, **change}))


def test_script_handles_map_arguments_and_shared_subgoals():
    from benchmarks.agent.lean_controls import scripted_proof

    catalog = [dict(name="P.trans", head="B", needs=["A", "Continuous"], type="demo", explicit=1,
                    transfer={"needs": [[1], [2]], "target": 0}),
               dict(name="P.finish", head="C", needs=["B"], type="demo", unary=True, explicit=0)]
    context = {"p": "A Y", "f": "X → Y", "hc": "Continuous f"}
    goals = [dict(hypotheses=context, goal=q) for q in ("B X", "C X")]
    proof, length = scripted_proof(goals, catalog)
    assert length == 2
    assert proof == "by\n  have : B X := P.trans hc\n  have : C X := P.finish\n  exact ⟨by assumption, by assumption⟩"
    assert scripted_proof(goals + [dict(hypotheses={}, goal="Unknown X")], catalog) == (None, 0)


def test_negative_control_can_use_a_contradiction_on_another_space():
    from benchmarks.agent.lean_controls import scripted_proof

    data = [dict(name="P.implies", head="B", needs=["A"], type="demo", unary=True, explicit=0)]
    goals = [dict(goal="¬ C X", hypotheses={"p": "A Y", "n": "¬ B Y"})]
    proof, _ = scripted_proof(goals, data)
    assert proof == "by\n  intro step\n  exact ‹¬ B Y› (P.implies)"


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


def test_regrade_also_checks_rejected_proposals_on_unsolved_tasks(monkeypatch):
    from benchmarks.agent import results
    from benchmarks.agent.tasks import DEV

    tested = []

    def grade(task, arm, files, proof, index, budget):
        tested.append(proof)
        return {"verified": proof == "by assumption"}

    monkeypatch.setattr(results, "grade", grade)
    row = dict(arm="emend", submission=None, verified=False, budget={},
               rejected=["by sorry", "by assumption"])
    with pytest.raises(ValueError, match="rejected proof 2"):
        results.regrade(DEV[0], row)
    assert tested == [None, "by sorry", "by assumption"]
    with pytest.raises(ValueError, match="tool error"):
        results.regrade(DEV[0], dict(row, rejected=[], tool_errors=[{"proof": "by assumption"}]))


def test_published_blocks_cover_all_held_out_tasks_with_independent_sessions():
    from collections import Counter
    from benchmarks.agent.curriculum import select
    from benchmarks.agent.results import blocks

    observed = Counter()
    for _, header, tasks, rows in blocks():
        assert len(rows) == 2 * len(tasks)
        for row in rows:
            task = tasks[row["task"]]
            observed[task.id] += 1
            assert row["status"] in {"ok", "call_limit", "timeout", "output_limit"}
            assert sum(row["tools"].values()) <= header["budget"]["max_calls"]
            if task.language == "lean" and not row["verified"]:
                assert row["submission"] is None
                errors = sum(c["tool"] == "prove" for c in row.get("tool_errors", []))
                assert len(row["rejected"]) + errors == row["tools"].get("prove", 0)
            else:
                assert row["submission"]
    # The guided pilot and its follow-up had separate budgets and sessions.
    assert observed == Counter({t.id: 4 if t.suite == "topology" else 2 for t in select(split="test")})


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
    with pytest.raises(ValueError):
        paired([dict(rows[0], system="different prompt")] + rows[1:])


def test_infrastructure_replacements_are_whole_pairs(tmp_path):
    import json
    from benchmarks.agent.score import load_block

    def write(directory, run, *, failure=False, start="same", code="1", arms=("raw", "emend")):
        path = tmp_path / directory
        path.mkdir()
        pairs = [["example", arm] for arm in arms]
        manifest = dict(schedule=pairs, code=code, model="model")
        (path / "manifest.json").write_text(json.dumps(manifest))
        for arm in arms:
            row = dict(task="example", arm=arm, session=f"{run}-{arm}", start=start,
                       model="model", status="error" if failure and arm == "raw" else "ok",
                       split="test", family="example", language="lean", verified=arm == "emend")
            (path / arm).mkdir()
            (path / arm / "result.json").write_text(json.dumps(row))
        return path

    trial = write("one", 1, failure=True)
    fix = write("two", 2)
    with pytest.raises(ValueError):
        load_block([trial])
    clean, excluded = load_block([trial, fix])
    assert {r["session"] for r in clean} == {"2-raw", "2-emend"}
    assert {r["session"] for r in excluded} == {"1-raw", "1-emend"}
    with pytest.raises(ValueError):
        load_block([fix, write("best", 3)])
    with pytest.raises(ValueError):
        load_block([trial, write("partial", 4, arms=["raw"])])
    with pytest.raises(ValueError):
        load_block([trial, write("bad", 5, start="different")])
    with pytest.raises(ValueError):
        load_block([trial, write("leak", 1)])
    with pytest.raises(ValueError):
        load_block([trial, write("changed", 6, code="2")])
    data = json.loads((fix / "manifest.json").read_text())
    (fix / "manifest.json").write_text(json.dumps({**data, "model": "different"}))
    with pytest.raises(ValueError, match="Unexpected model"):
        load_block([fix])


def test_efficiency_does_not_reward_abandoning_a_task():
    from benchmarks.agent.score import efficiency, prefix

    rows = []
    for i, (base, assisted) in enumerate([(9, 2), (None, None), (None, 1), (2, None)]):
        for arm, at in [("raw", base), ("emend", assisted)]:
            rows.append(dict(session=f"{arm}{i}", arm=arm, task=str(i), family=i//2,
                             status="ok", language="lean", budget={"max_calls": 10},
                             first_success=at, verified=at is not None))
    # Equal family weights. A failure consumes 11 units regardless of actual calls.
    stats = efficiency(rows)
    assert stats["family_gain"] == 2.0
    assert stats["family_p"] == 0.5
    assert prefix(rows, 2)["emend"] == 2
    assert prefix(rows, 2)["raw"] == 1
    assert prefix(rows, 10)["raw"] == 2
    with pytest.raises(ValueError):
        prefix(rows, 11)
    rows[-1]["first_success"] = 1
    assert prefix(rows, 2)["emend"] == 2  # Failed independent audit
    rows[-1]["first_success"] = None
    rows[-1].update(verified=True)
    with pytest.raises(ValueError):
        efficiency(rows)
    rows[-1]["first_success"] = 11
    with pytest.raises(ValueError):
        efficiency(rows)


def test_workbook_only_exposes_masked_statement():
    from benchmarks.agent.tasks import workbook
    exercises = list(workbook())
    assert len({t.name for t in exercises}) == len(exercises) == 30
    for t in exercises:
        assert t.prompt.count("theorem ") == 1
        assert t.files["Task.lean"].endswith(":= by sorry\n")
        assert t.prompt.count(":= by") == 1
        assert "exact " not in t.prompt and t.prompt.count("import ") == 12


def test_statement_only_tasks_hide_solution_and_hints():
    from benchmarks.agent.tasks import workbook
    cases = list(workbook("Routes"))
    assert len([t for t in cases if t.split == "dev"]) == 4
    assert len([t for t in cases if t.split == "test"]) == 40
    assert len({t.family for t in cases if t.split == "test"}) == 20
    for t in cases:
        assert t.prompt == "Prove this Lean theorem.\n\n" + t.files["Task.lean"]
        assert t.prompt.count("theorem trial ") == 1
        assert t.prompt.endswith(" := by sorry\n")
        assert "/--" not in t.prompt and "exact " not in t.prompt
        assert t.prompt.count("import ") == 28


def test_transfer_statements_and_topic_clusters():
    from benchmarks.agent.tasks import workbook
    from collections import Counter

    cases = list(workbook("Transfers"))
    assert len([t for t in cases if t.split == "dev"]) == 4
    test = [t for t in cases if t.split == "test"]
    assert len(test) == 44
    assert Counter(Counter(t.family for t in test).values()) == {2: 16, 4: 3}
    for t in cases:
        assert t.prompt.count("import ") == 52
        assert t.prompt.count("theorem trial ") == 1
        assert "have :" not in t.prompt and "obstruction" not in t.prompt
        assert t.prompt.endswith(" := by sorry\n")


@pytest.mark.parametrize("lang", ["python", "rust", "typescript"])
def test_code_tasks_hide_oracle(lang):
    import json
    from benchmarks.agent.programs import programs
    cases = list(programs(lang))
    assert len({task.name for task in cases}) == len(cases)
    assert sum(t.split == "test" for t in cases) == 16
    for t in cases:
        grading = json.loads(t.tests)
        public = json.loads(t.files["public.json"])
        assert len(grading["cases"]) > len(public["cases"])
        assert "solution" not in public and t.tests not in t.prompt
        assert grading["solution"] not in t.prompt
        assert len(t.files) == 2


def test_long_budget_reaches_agent_and_proof_server(monkeypatch):
    from benchmarks.agent import run
    from benchmarks.agent.tasks import DEV

    monkeypatch.setattr(run, "offline", lambda *args, **kwargs: ["bwrap"])
    for settings, attempts in [(run.SHORT, 4), (run.LONG, 16)]:
        system = run.system(DEV[0], settings)
        assert f"{settings['max_calls']} tool calls" in system
        assert f"{attempts} proof submissions" in system
        assert run.worker(".", DEV[0], "raw", "serve", "catalog", settings)[-1] == str(attempts)


def test_program_grader_hides_reference_and_rejects_harness_edits():
    from benchmarks.agent.programs import programs
    from benchmarks.agent.run import grading_input
    import json

    case = next(programs("rust"))
    data = json.loads(grading_input(case, case.files, None))
    assert "solution" not in data and "old_api" not in data
    assert len(data["cases"]) > 2
    with pytest.raises(ValueError, match="public"):
        grading_input(case, dict(case.files, **{"public.json": "{}"}), None)


@pytest.mark.parametrize("lang", ["python", "rust", "typescript"])
def test_only_existing_function_bodies_are_editable(lang):
    import json
    from benchmarks.agent.programs import programs
    from benchmarks.agent.program_worker import outside_bodies

    for task in programs(lang):
        public = json.loads(task.files["public.json"])
        file = Path(public["file"])
        original = task.files[file.name]
        reference = json.loads(task.tests)["solution"]
        expected = outside_bodies(file, original, public)
        assert expected == outside_bodies(file, reference, public)
        assert expected != outside_bodies(file, original + "\nextra\n", public)
        assert expected == public["fixed"]
