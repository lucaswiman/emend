"""Run one predeclared block of paired, independent Pi episodes."""
import argparse
import concurrent.futures
import hashlib
import json
from pathlib import Path
import random
import subprocess
import tempfile
from datetime import datetime, timezone

from emend.pi import agent_args, run_agent
from emend.mcp.proof import accepted_proof
from .isolate import connection, offline, python_command, read_sources, write_sources
from .tasks import TASKS


DIR = Path(__file__).resolve().parent
BUDGET = {"timeout": 165, "max_output": 3000, "max_calls": 9}
BASE = """You are the coding agent in a fresh private workspace. Work through the available tools.
You have 9 tool calls total. Submit your solution with the tools, not in chat.
Read errors and correct failed submissions. When done, stop immediately with one sentence."""
LEAN = """Replace just the proof. You have 4 proof submissions. Use only ordinary Lean proofs.
No sorry, admit, native_decide, commands, declarations, external IO or new axioms.
Find public signatures with the available search tools. Prefer goal-based retrieval if available.
Use intermediate facts as local instances with have : Class X := lemmaName.
Do not pass implicit {arguments} positionally. Use (X := X) if needed.
Use prove with the entire proof beginning with by. Stop on VERIFIED."""


def sha(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def worker(folder, task, arm, mode, index):
    cmd = offline(folder, task.language, writable=mode == "serve" and task.language != "lean")
    cmd.extend(["--ro-bind", str(DIR / "worker.py"), "/worker.py"])
    if task.language == "lean":
        cmd.extend(["--ro-bind", str(index), "/signatures"])
    return [*cmd, "--", "prlimit", "--cpu=125", "--fsize=67108864", "--", *python_command(),
            "/worker.py", mode, task.language, arm]


def grade(task, arm, files, proof, index):
    # The independent grader never sees the agent's writable filesystem.
    with tempfile.TemporaryDirectory(prefix="emend-grade-") as tmp:
        workspace = Path(tmp) / "grade"
        write_sources(workspace, files)
        if task.language == "lean" and not proof:
            return {"verified": False, "reason": "no accepted proof"}
        response = subprocess.run(worker(workspace, task, arm, "grade", index),
                                  input=proof or task.tests, text=True,
                                  capture_output=True, timeout=75)
        if response.returncode:
            raise RuntimeError(f"grader error: {response.stderr[-1000:]}")
        return json.loads(response.stdout)


def system(task, arm):
    return BASE + "\n" + LEAN


def episode(task, arm, out, index, model, thinking):
    trial = out / f"{task.name}-{arm}"
    trial.mkdir(mode=0o700)
    prompt = system(task, arm)
    result = {"task": task.name, "arm": arm, "family": task.family, "split": task.split,
              "language": task.language, "budget": BUDGET, "model": model, "thinking": thinking,
              "started": datetime.now(timezone.utc).isoformat(), "start": sha(task.files),
              "system": prompt, "task_hash": sha([task.prompt, task.tests]),
              "status": "error", "verified": False}
    try:
        with tempfile.TemporaryDirectory(prefix="emend-trial-") as tmp:
            workspace = Path(tmp) / "trial"
            write_sources(workspace, task.files)
            flags = agent_args(model, thinking, prompt, task.prompt)
            with connection(worker(workspace, task, arm, "serve", index)) as prefix:
                result.update(run_agent([*prefix, *flags], **BUDGET))
            files = read_sources(workspace, task.files)
            if result.get("model") != model:
                raise ValueError(f"Unexpected model: {result.get('model')}")
            if result["status"] != "error":
                proof = accepted_proof(result["calls"])
                if task.language == "lean":
                    result["proof"] = proof
                    result["first_success"] = next(
                        (j for j, call in enumerate(result["calls"], 1) if accepted_proof([call])), None)
                    if files != task.files:
                        raise ValueError("Source changed during proof search")
                else:
                    result["files"] = files
                result.update(grade(task, arm, files, proof, index))
            result["end"] = sha(files)
    except Exception as error:
        result.update(status="error", error=str(error), verified=False)
    with (trial / "result.json").open("x") as dest:
        json.dump(result, dest, ensure_ascii=False, indent=2)
    print(task.name, arm, result["status"], result["verified"], len(result.get("calls", [])),
          result.get("output"), result.get("seconds"), result.get("error", "")[:240], flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--split", default="dev", choices=["dev", "test"])
    parser.add_argument("--language", default="lean")
    parser.add_argument("--tasks", nargs="+")
    parser.add_argument("--index", type=Path)
    parser.add_argument("--model", default="gpt-6-luna")
    parser.add_argument("--thinking", default="low")
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--seed", type=int, default=301)
    parser.add_argument("--arms", nargs="+", default=["raw", "emend"], choices=["raw", "emend"])
    args = parser.parse_args()
    selected = [t for t in TASKS if t.split == args.split and t.language == args.language
                and (not args.tasks or t.name in args.tasks)]
    if not selected or (args.tasks and len(selected) != len(set(args.tasks))):
        parser.error("No matching task or invalid split")
    if args.language == "lean" and (not args.index or not args.index.is_file()):
        parser.error("Supply the signatures via --index")
    args.out.mkdir(parents=True, exist_ok=False, mode=0o700)
    rng = random.Random(args.seed)
    rng.shuffle(selected)
    schedule = [(task, arm) for task in selected for arm in rng.sample(args.arms, len(args.arms))]
    manifest = {"schedule": [(t.name, a) for t, a in schedule],
                "seed": args.seed, "model": args.model, "budget": BUDGET,
                "thinking": args.thinking, "jobs": args.jobs,
                "code": {p.name: sha(p.read_text()) for p in sorted(DIR.glob("*.py"))},
                "index_sha256": sha(args.index.read_text()) if args.index else None}
    (args.out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        fs = [pool.submit(episode, t, a, args.out, args.index, args.model, args.thinking) for t, a in schedule]
    return int(any(f.result()["status"] == "error" for f in fs))


if __name__ == "__main__":
    raise SystemExit(main())
