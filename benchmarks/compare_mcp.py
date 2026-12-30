"""Compare two frozen MCP revisions on identical, independently reset gym episodes."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

from benchmarks.agent.curriculum import digest, release, select
from benchmarks.agent.run import LONG

ARMS = ("before", "after")
# Only the external Pi observer is shared. Each worker, prompt, grader, task,
# and native extension comes from its own checkout. No baseline files change.
_OBSERVER = """
import runpy, sys
from benchmarks.agent import run
run.run_agent = runpy.run_path(sys.argv.pop(1))["run_agent"]
sys.exit(run.main())
"""


def choose(splits, seed, languages=None, per_suite=None):
    """Optionally sample a fixed number per split, language and suite before pairing."""
    groups = defaultdict(list)
    for split in splits:
        for task in select(split=split):
            if not languages or task.language in languages:
                groups[split, task.language, task.suite].append(task)
    return [t for values in groups.values()
            for t in sorted(values, key=lambda t: digest([seed, "sample", t.id]))[:per_suite]]


def schedule(tasks, seed):
    """Balanced order in each stratum, stable across input order and Python versions."""
    groups = defaultdict(list)
    seen = set()
    for task in tasks:
        if task.id in seen:
            raise ValueError(f"Duplicate task {task.id}")
        seen.add(task.id)
        groups[task.split, task.language, task.suite].append(task.id)
    pairs = []
    for group, ids in groups.items():
        offset = int(digest([seed, "first", group]), 16) % 2
        for j, name in enumerate(sorted(ids, key=lambda k: digest([seed, "arm", k]))):
            order = ARMS[::-1] if (j + offset) % 2 else ARMS
            pairs.append(dict(id=name, split=group[0], order=list(order)))
    return sorted(pairs, key=lambda p: digest([seed, "order", p["id"]]))


def run_pair(folder, order, run, retries):
    """Only supersede a whole pair with a recorded infrastructure error."""
    for attempt in range(retries + 1):
        location = folder / str(attempt)
        marker = location / "status.json"
        if location.exists():
            if not marker.is_file():
                raise ValueError(f"Inspect incomplete pair at {location}")
            states = json.loads(marker.read_bytes())
        else:
            location.mkdir(parents=True, mode=0o700)
            states = {arm: run(arm, location / arm)["status"] for arm in order}
            with marker.open("x") as stream:
                json.dump(states, stream)
        if list(states) != order:
            raise ValueError(f"Pair order changed in {marker}")
        if "error" not in states.values():
            return True
    return False


def checkout(path, code, *args, **kwargs):
    return subprocess.run(
        [sys.executable, "-c", code, *args], cwd=path, text=True, capture_output=True,
        env={**os.environ, "PYTHONPATH": str(path / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
        **kwargs,
    )


def identity(path):
    result = checkout(path, """
from benchmarks.agent.curriculum import release
from benchmarks.agent.isolate import _implementation
print(release(), _implementation())
""", check=True)
    curriculum, implementation = result.stdout.split()
    if curriculum != release():
        raise ValueError(f"Different curriculum at {path}")
    return implementation


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arm in ARMS:
        parser.add_argument("--" + arm, type=Path, required=True, help="Checkout with built extension in src/emend")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--split", choices=["train", "dev", "test", "all"], default="dev")
    parser.add_argument("--languages", nargs="+", choices=["lean", "python", "rust", "typescript"])
    parser.add_argument("--per-suite", type=int, help="Sample this many tasks per split, language and suite")
    parser.add_argument("--thinking", default="low", choices=["low", "off", "minimal", "medium", "high"])
    parser.add_argument("--model", default="gpt-6-luna")
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--retries", type=int, default=1)
    parser.add_argument("--seed", type=int, default=8817)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--limit", type=int, help="Run only this prefix of the fixed schedule")
    args = parser.parse_args()
    if args.retries < 0 or any(n is not None and n < 1 for n in (args.jobs, args.limit, args.per_suite)):
        parser.error("Jobs and sample sizes must be positive, retries nonnegative")
    versions = {a: getattr(args, a).resolve(strict=True) for a in ARMS}
    observer = versions["after"] / "src/emend/pi.py"
    splits = ("train", "dev", "test") if args.split == "all" else (args.split,)
    plan = schedule(choose(splits, args.seed, args.languages, args.per_suite), args.seed)
    protocol = dict(schedule=plan, seed=args.seed, model=args.model, thinking=args.thinking,
                    jobs=args.jobs, release=release(), budget=LONG,
                    observer=sha256(observer.read_bytes()).hexdigest(),
                    implementations={a: identity(p) for a, p in versions.items()})
    if args.languages or args.per_suite:
        protocol["selection"] = dict(languages=args.languages, per_suite=args.per_suite)
    root = args.out.resolve()
    manifest = root / "protocol.json"
    if args.resume:
        if json.loads(manifest.read_bytes()) != protocol:
            parser.error("Cannot resume with changed inputs")
    else:
        root.mkdir(parents=True, mode=0o700)
        manifest.write_text(json.dumps(protocol, indent=2))

    stopped = threading.Event()

    def play(item):
        i, spec = item
        if stopped.is_set():
            return False
        language, suite, name = spec["id"].split("/")

        def sample(arm, out):
            result = checkout(
                versions[arm], _OBSERVER, str(observer), "--long", "--arms", "emend", "--jobs", "1",
                "--tasks", name, "--suite", suite, "--language", language, "--split", spec["split"],
                "--thinking", args.thinking, "--model", args.model, "--seed", str(args.seed), "--out", str(out),
            )
            out.with_suffix(".log").write_text(result.stdout + result.stderr)
            row = json.loads((out / f"{name}-emend/result.json").read_bytes())
            if bool(result.returncode) != (row["status"] == "error"):
                raise ValueError(f"Runner exit status mismatch at {out}")
            print(i, spec["id"], out.parent.name, arm, row["status"], row["verified"],
                  row.get("total_tokens"), row.get("seconds"), flush=True)
            return row

        try:
            ok = run_pair(root / str(i), spec["order"], sample, args.retries)
        except Exception:
            stopped.set()
            raise
        if not ok:
            stopped.set()
        return ok

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        completed = list(pool.map(play, enumerate(plan[:args.limit])))
    print(f"Completed {sum(completed)} of {len(completed)} pairs")
    return int(not all(completed))


if __name__ == "__main__":
    sys.exit(main())
