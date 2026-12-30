"""Check the Lean references and three model-free baselines in fresh sandboxes."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import tempfile

from emend import emend_core
from emend.languages.lean.premises import plan
from .isolate import write_sources
from .run import grade, worker, LONG
from .tasks import workbook


def script(target, steps):
    """Translate the first suggested path literally. No retries, lookup or repair."""
    if not steps:
        return None
    carrier = target.split()[-1]
    lines = ["by"]
    if target.startswith("¬"):
        lines.append("  intro step")
    for i, rule in enumerate(steps):
        application = rule["name"] + " (by assumption)" * rule["explicit"]
        if i < len(steps) - 1:
            lines.append(f"  have : {rule['head']} {carrier} := {application}")
        elif target.startswith("¬"):
            lines.append(f"  exact ‹¬ {rule['head']} {carrier}› ({application})")
        else:
            lines.append("  exact " + application)
    return "\n".join(lines)


def initial_goal(task, index):
    with tempfile.TemporaryDirectory(prefix="emend-state-") as tmp:
        workspace = Path(tmp) / "trial"
        write_sources(workspace, task.files)
        command = worker(workspace, task, "emend", "state", index, LONG)
        result = subprocess.check_output(command, timeout=90)
        return json.loads(result)["goals"][0]


def validate(task, index, catalog, reference):
    def check(proof):
        return grade(task, "raw", task.files, proof, index)

    result = check(reference)
    if not result["verified"] or result.get("warnings"):
        raise ValueError(f"Invalid reference {task.name}: {result}")
    goal = initial_goal(task, index)
    steps = plan(catalog, goal)
    candidate = script(goal["goal"], steps)
    return dict(task=task.name, family=task.family, split=task.split,
                reference=True, infer=check("by infer_instance")["verified"],
                exact=check("by exact?")["verified"], script=check(candidate)["verified"],
                candidate=candidate, steps=len(steps))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--book", choices=["Topology", "Routes"], default="Routes")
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
