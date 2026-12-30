"""Check the Lean references and three model-free baselines in fresh sandboxes."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import tempfile

from emend import emend_core
from emend.languages.lean.premises import joint_plan
from .curriculum import index_for, release, select
from .isolate import write_sources
from .public_data import read_rows
from .run import grade, worker, LONG
from .tasks import public_lean, workbook


def script(target, steps):
    """Translate the first suggested path literally. No retries, lookup or repair."""
    if not steps:
        return None
    lines = ["by"]
    if target.startswith("¬"):
        lines.append("  intro step")
    for i, rule in enumerate(steps):
        # A contradiction may already be available on a different type.
        carrier = rule.get("carrier", target.split()[-1])
        application = rule["name"] + " (by assumption)" * rule["explicit"]
        if i < len(steps) - 1:
            lines.append(f"  have : {rule['head']} {carrier} := {application}")
        elif target.startswith("¬"):
            lines.append(f"  exact ‹¬ {rule['head']} {carrier}› ({application})")
        else:
            lines.append("  exact " + application)
    return "\n".join(lines)


def scripted_proof(goals, catalog):
    """Literal rendering of the same plan, with no reference or model input."""
    steps = joint_plan(catalog, goals)
    if not steps or len(goals) > 2:
        return None, 0
    if len(goals) == 1 and not any(r.get("maps") for r in steps):
        return script(goals[0]["goal"], steps), len(steps)
    lines = ["by"]
    negated = goals[0]["goal"].startswith("¬")
    if negated:
        lines.append("  intro step")
    facts = {v.split()[0].rsplit(".", 1)[-1] + " " + " ".join(v.split()[1:]): k
             for k, v in goals[0]["hypotheses"].items()}
    for rule in steps:
        if "maps" in rule:
            args = []
            for name, slots in zip(rule["needs"], rule["transfer"]["needs"]):
                if all(i >= 2 for i in slots):
                    key = " ".join([name, *(rule["maps"][i-2] for i in slots)])
                    args.append(facts.get(key, "(by assumption)"))
        else:
            args = ["(by assumption)"] * rule["explicit"]
        term = " ".join([rule["name"], *args])
        prop = rule["head"] + " " + rule["carrier"]
        lines.append(f"  have : {prop} := {term}")
    if negated:
        lines.append(f"  exact ‹¬ {prop}› this")
    elif len(goals) == 2:
        lines.append("  exact ⟨by assumption, by assumption⟩")
    else:
        lines.append("  exact this")
    return "\n".join(lines), len(steps)


def initial_goals(task, index):
    with tempfile.TemporaryDirectory(prefix="emend-state-") as tmp:
        workspace = Path(tmp) / "trial"
        write_sources(workspace, task.files)
        command = worker(workspace, task, "emend", "state", index, LONG)
        result = subprocess.check_output(command, timeout=90)
        return json.loads(result)["goals"]


def validate(task, index, catalog, reference):
    def check(proof):
        return grade(task, "raw", task.files, proof, index)

    result = check(reference)
    if not result["verified"]:
        raise ValueError(f"Invalid reference {task.name}: {result}")
    if task.suite in {"practice", "standalone", "checkpoints"}:
        return dict(task=task.name, family=task.family, split=task.split, reference=True,
                    exact=check("by exact?")["verified"], grind=check("by grind")["verified"])
    if result.get("warnings"):
        raise ValueError(f"Reference warnings for {task.name}: {result['warnings']}")
    goals = initial_goals(task, index)
    candidate, length = scripted_proof(goals, catalog)
    return dict(task=task.name, family=task.family, split=task.split,
                reference=True, infer=check("by infer_instance")["verified"],
                exact=check("by exact?")["verified"], script=check(candidate)["verified"],
                candidate=candidate, steps=length)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--book", choices=["Topology", "Routes", "Transfers", "Bridges"], default="Routes")
    source.add_argument("--suite", choices=["checkpoints", "practice", "standalone"])
    source.add_argument("--challenge", action="store_true", help="Run the separate challenge proofs")
    parser.add_argument("--jobs", type=int, default=3)
    args = parser.parse_args()
    if args.challenge:
        from .challenge import THEOREMS
        release("challenge")
        tasks = select(split="challenge", language="lean")
        proofs = {r["id"]: r["proof"] for r in map(json.loads, THEOREMS.read_bytes().splitlines())}
    elif args.suite:
        rows = read_rows("tbe" if args.suite == "checkpoints" else args.suite)
        tasks = [public_lean(r, args.suite) for r in rows]
        proofs = {r["id"]: r["proof"] for r in rows}
    else:
        tasks = list(workbook(args.book))
        raw = Path(__file__).with_name(args.book + ".lean").read_bytes()
        proofs = {d["path"][-1]: raw[slice(*d["component"])].decode()
                  for d in emend_core.declaration_ranges(raw.decode(), "proof", "lean")}
    index = args.index or index_for(tasks[0])
    catalog = [json.loads(line) for line in index.read_text().split("\n") if line]
    with args.out.open("x") as dest, ThreadPoolExecutor(args.jobs) as pool:
        futures = [pool.submit(validate, t, index, catalog, proofs[t.name]) for t in tasks]
        for future in futures:
            row = future.result()
            print(json.dumps(row, ensure_ascii=False), file=dest, flush=True)
            print({k: v for k, v in row.items() if k != "candidate"}, flush=True)


if __name__ == "__main__":
    main()
