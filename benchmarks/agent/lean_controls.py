"""Check the Lean references and three model-free baselines in fresh sandboxes."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import tempfile

from emend import emend_core
from emend.languages.lean.premises import joint_plan
from .isolate import write_sources
from .run import grade, worker, LONG
from .tasks import workbook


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
    if not result["verified"] or result.get("warnings"):
        raise ValueError(f"Invalid reference {task.name}: {result}")
    goals = initial_goals(task, index)
    candidate, length = scripted_proof(goals, catalog)
    return dict(task=task.name, family=task.family, split=task.split,
                reference=True, infer=check("by infer_instance")["verified"],
                exact=check("by exact?")["verified"], script=check(candidate)["verified"],
                candidate=candidate, steps=length)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--book", choices=["Topology", "Routes", "Transfers", "Bridges"], default="Routes")
    parser.add_argument("--jobs", type=int, default=3)
    args = parser.parse_args()
    catalog = [json.loads(line) for line in args.index.read_text().split("\n") if line]
    raw = Path(__file__).with_name(args.book + ".lean").read_bytes()
    proofs = {d["path"][-1]: raw[slice(*d["component"])].decode()
              for d in emend_core.declaration_ranges(raw.decode(), "proof", "lean")}
    with args.out.open("x") as dest, ThreadPoolExecutor(args.jobs) as pool:
        futures = [pool.submit(validate, t, args.index, catalog, proofs[t.name]) for t in workbook(args.book)]
        for future in futures:
            row = future.result()
            print(json.dumps(row, ensure_ascii=False), file=dest, flush=True)
            print(row["task"], row["infer"], row["exact"], row["script"], row["steps"], flush=True)


if __name__ == "__main__":
    main()
