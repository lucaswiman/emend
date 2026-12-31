"""Compare two frozen MCP revisions on identical, independently reset gym episodes."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading

from benchmarks.agent.curriculum import BASE_SPLITS, SPLITS, digest, release, select
from benchmarks.agent.run import LONG

ARMS = ("before", "after")
THINKING = ("low", "off", "minimal", "medium", "high")
TOKENS = ("input", "cache_read", "cache_write", "output")
# Only the external Pi observer is shared. Each worker, prompt, grader, task,
# and native extension comes from its own checkout. No baseline files change.
_OBSERVER = """
import runpy, sys
from benchmarks.agent import run
run.run_agent = runpy.run_path(sys.argv.pop(1))["run_agent"]
if policy := sys.argv.pop(1):
    run.run_agent = runpy.run_path(policy)["attach"](run.run_agent)
if sys.argv.pop(1) == "--no-guardian":
    observe = run.run_agent
    def isolated(args, **kwargs):
        if args[0] != "pi-sandbox" or "--rw" in args[:args.index("--")]:
            raise ValueError("Expected the isolated Pi benchmark launcher")
        result = observe([args[0], "--no-guardian", *args[1:]], **kwargs)
        return dict(result, no_guardian=True)
    run.run_agent = isolated
sys.exit(run.main())
"""
REMINDER = Path(__file__).with_name("proof_reminder.py").resolve()


def launcher():
    """Identify the local policy executables without capturing Pi settings."""
    def binary(name):
        path = shutil.which(name)
        if not path:
            raise FileNotFoundError(name)
        hasher = sha256()
        with open(path, "rb") as f:
            while block := f.read(1 << 20):
                hasher.update(block)
        return hasher.hexdigest()

    return {"pi": binary("pi"), "pi-sandbox": binary("pi-sandbox"),
            "version": subprocess.check_output(["pi", "--version"], text=True, timeout=15).strip()}


def effort(thinking, arm):
    """Single-level protocols use the same setting for both arms."""
    if isinstance(thinking, dict):
        if set(thinking) != set(ARMS):
            raise ValueError("Missing or unexpected arm in thinking settings")
        thinking = thinking[arm]
    if thinking not in THINKING:
        raise ValueError(f"Unknown thinking setting {thinking!r}")
    return thinking


def validate_meter(row, thinking):
    level = {"off": "none", "minimal": "low"}.get(thinking, thinking)
    turns = row["turns"]
    requests = row.get("proof_stop_requests", turns)
    if (type(turns) is not int or turns <= 0 or row["reported_turns"] != turns
            or type(requests) is not int or requests != turns
            or row["provider_levels"] != {level: turns}
            or (level == "none" and row["reasoning"] != 0)
            or any(type(row[k]) is not int or row[k] < 0 for k in (*TOKENS, "reasoning", "total_tokens"))
            or row["total_tokens"] != sum(row[k] for k in TOKENS) or row["total_tokens"] == 0
            or row["reasoning"] > row["output"]):
        raise ValueError(f"Unconfirmed token count or provider level for {row['session']}")


def choose(splits, seed, languages=None, per_suite=None, suites=None):
    """Optionally sample a fixed number per split, language and suite before pairing."""
    groups = defaultdict(list)
    for split in splits:
        for task in select(split=split):
            if languages and task.language not in languages:
                continue
            if suites and task.suite not in suites:
                continue
            groups[split, task.language, task.suite].append(task)
    missing = set(suites or ()) - {suite for _, _, suite in groups}
    if missing:
        raise ValueError("No tasks for selected suites: " + ", ".join(sorted(missing)))
    return [t for values in groups.values()
            for t in sorted(values, key=lambda t: digest([seed, "sample", t.id]))[:per_suite]]


def schedule(tasks, seed, *, task_ids=None):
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
    # Filter after balancing. A diagnostic rerun must preserve the original
    # order within each pair, even when the remaining stratum has one task.
    if task_ids is not None:
        if not isinstance(task_ids, list) or not all(isinstance(k, str) for k in task_ids):
            raise ValueError("Expected a list of task IDs")
        wanted = set(task_ids)
        if not wanted or len(wanted) != len(task_ids) or not wanted <= seen:
            raise ValueError("Expected distinct task IDs from the selected schedule")
        pairs = [p for p in pairs if p["id"] in wanted]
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


def identity(path, *splits):
    # Historical checkouts implement release() without any parameters.
    args = ("challenge",) if "challenge" in splits else ()
    result = checkout(path, """
import sys
from benchmarks.agent.curriculum import release
from benchmarks.agent.isolate import _implementation
print(release(*sys.argv[1:]), _implementation())
""", *args, check=True)
    curriculum, implementation = result.stdout.split()
    if curriculum != release(*splits):
        raise ValueError(f"Different curriculum at {path}")
    return implementation


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arm in ARMS:
        parser.add_argument("--" + arm, type=Path, required=True, help="Checkout with built extension in src/emend")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--split", choices=(*SPLITS, "all"), default="dev",
                        help="all covers the original 855 tasks. Select challenge separately.")
    parser.add_argument("--languages", nargs="+", choices=["lean", "python", "rust", "typescript"])
    parser.add_argument("--suites", nargs="+", help="Include only these suites in the selected splits")
    parser.add_argument("--per-suite", type=int, help="Sample this many tasks per split, language and suite")
    parser.add_argument("--task-id", action="append", help="Keep this exact task from the schedule. Repeatable.")
    parser.add_argument("--no-guardian", action="store_true",
                        help="Use pi-sandbox's per-run --no-guardian option for both isolated clients")
    parser.add_argument("--thinking", default="low", choices=THINKING)
    parser.add_argument("--after-thinking", choices=THINKING, help="Override reasoning for the after arm only")
    parser.add_argument("--after-reminder", action="store_true",
                        help="Lean only. Remind the after arm once if it stops after a rejected proof")
    parser.add_argument("--before-env", choices=["emend", "raw"], default="emend",
                        help="Use raw for an active control without goal retrieval or structural edits")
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
    splits = BASE_SPLITS if args.split == "all" else (args.split,)
    selection = {}
    if args.languages or args.per_suite:
        selection.update(languages=args.languages, per_suite=args.per_suite)
    if args.suites:
        selection["suites"] = args.suites
    try:
        plan = schedule(choose(splits, args.seed, **selection), args.seed, task_ids=args.task_id)
    except ValueError as exc:
        parser.error(str(exc))
    if not plan:
        parser.error("No tasks match this selection")
    if args.after_reminder and any(not p["id"].startswith("lean/") for p in plan):
        parser.error("--after-reminder requires a Lean-only task selection")
    thinking = args.thinking if args.after_thinking is None else dict(before=args.thinking, after=args.after_thinking)
    protocol = dict(schedule=plan, seed=args.seed, model=args.model, thinking=thinking,
                    jobs=args.jobs, release=release(*splits), budget=LONG,
                    launcher=launcher(), retries=args.retries,
                    observer=sha256(observer.read_bytes()).hexdigest(),
                    implementations={a: identity(p, *splits) for a, p in versions.items()})
    if selection:
        protocol["selection"] = selection
    if args.task_id:
        # The retained tasks may cover only a subset of the input splits.
        protocol["splits"] = sorted(splits)
        protocol["task_ids"] = sorted(args.task_id)
    if args.no_guardian:
        protocol["no_guardian"] = True
    if args.after_reminder:
        protocol["after_reminder"] = sha256(REMINDER.read_bytes()).hexdigest()
    environments = dict(before=args.before_env, after="emend")
    if args.before_env != "emend":
        protocol["environments"] = environments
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
            level = effort(thinking, arm)
            environment = environments[arm]
            policy = str(REMINDER) if arm == "after" and args.after_reminder else ""
            result = checkout(
                versions[arm], _OBSERVER, str(observer), policy, "--no-guardian" if args.no_guardian else "",
                "--long", "--arms", environment, "--jobs", "1",
                "--tasks", name, "--suite", suite, "--language", language, "--split", spec["split"],
                "--thinking", level, "--model", args.model, "--seed", str(args.seed), "--out", str(out),
            )
            out.with_suffix(".log").write_text(result.stdout + result.stderr)
            row = json.loads((out / f"{name}-{environment}/result.json").read_bytes())
            if bool(result.returncode) != (row["status"] == "error"):
                raise ValueError(f"Runner exit status mismatch at {out}")
            if row["status"] != "error":
                validate_meter(row, level)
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
