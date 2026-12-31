"""Compare native Pi with strictly additive tools on fresh, independently graded tasks."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from itertools import permutations
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from emend.pi import DEFAULT_MODEL, agent_args, run_agent
from emend.pi_workspace import check_menu, menu, project_server, workspace
from benchmarks.compare_mcp import launcher, run_pair, validate_meter

from .curriculum import BASE_SPLITS, digest, index_for, release, select
from .isolate import _lean_paths, offline, read_sources, runtime, write_sources
from .run import DIR, LONG, grade, worker

BUDGET = {k: LONG[k] for k in ("max_calls", "max_output", "timeout")}
SEED = 121917
GROUPS = ("challenge", "functions")


def conditions(task):
    return ("pi", "refactor", "lean") if task.language == "lean" else ("pi", "refactor")


def tasks_for(group):
    if group == "challenge":
        return select(split="challenge")
    if group == "functions":
        return [t for split in BASE_SPLITS for t in select(split=split)
                if t.language != "lean" and not json.loads(t.tests).get("old_api")
                and json.loads(t.files["public.json"]).get("kind") != "stdio"]
    raise ValueError(f"Unknown group {group!r}")


def schedule(tasks, seed):
    """Balance complete permutations per language. No dependence on input order."""
    groups = defaultdict(list)
    for task in tasks:
        groups[task.language].append(task)
    if len({t.id for t in tasks}) != len(tasks):
        raise ValueError("Duplicate task")
    blocks = []
    for language, group in groups.items():
        orders = sorted(permutations(conditions(group[0])),
                        key=lambda order: digest([seed, "order", language, order]))
        for i, t in enumerate(sorted(group, key=lambda t: digest([seed, "task", t.id]))):
            blocks.append((t.id, list(orders[i % len(orders)])))
    return sorted(blocks, key=lambda pair: digest([seed, "block", pair[0]]))


def filename(task):
    return "Task.lean" if task.language == "lean" else json.loads(task.files["public.json"])["file"]


def instructions(task):
    """No tool-specific hints, inline source transformations or automatic feedback."""
    system = (
        "You are a coding agent working in /project, an isolated offline workspace. "
        f"Use up to {BUDGET['max_calls']} tool calls. Save your solution in the requested file. "
        "Check your work, fix errors and finish with a brief summary. "
        "Only the final file is graded. Do not change the tests."
    )
    if task.language == "lean":
        prompt = (
            "Replace only the proof of trial in Task.lean, keeping the statement and imports unchanged. "
            "Use ordinary Lean proofs without sorry, admit, native_decide, commands, IO or new axioms. "
            "Run lean Task.lean to check your work. Mathlib sources are searchable in /mathlib. "
            "The compiler can accept sorry with a warning, but the grader rejects it."
        )
    else:
        prompt = (task.prompt + f"\nEdit {filename(task)}. "
                  "Run python3 /test.py for the public tests. The test runner supplies the prelude "
                  "in public.json. Further tests run after the session.")
    return system, prompt


def boxes(folder, task, condition):
    if condition not in conditions(task):
        raise ValueError("Unsupported condition")

    def box(emend):
        return offline(folder, task.language, writable=True, mathlib_only=task.mathlib_only, emend=emend)

    native = box(False)
    if task.language == "lean":
        root = next(p for p in _lean_paths(False) if (p / "Mathlib").is_dir())
        source = root.parents[3] / "Mathlib"
        if not source.is_dir():
            raise ValueError("Use the pinned Mathlib checkout with sources and compiled libraries")
        native.extend(["--ro-bind", str(source), "/mathlib"])
    else:
        native.extend(["--ro-bind", str(DIR / "program_worker.py"), "/test.py"])
    if condition == "pi":
        return native, None
    opts = (dict(target="Task.lean::trial[proof]", catalog=index_for(task),
                 attempts=BUDGET["max_calls"]) if condition == "lean" else {})
    return native, project_server(box(True), **opts)


def submission(task, folder):
    """Discard scratch files. The evaluator supplies every fixture besides the target."""
    name = filename(task)
    try:
        content = read_sources(folder, [name])[name]
    except (ValueError, OSError):
        return None
    if task.language != "lean":
        return content
    starter = task.files[name]
    if not starter.endswith("by sorry\n"):
        raise ValueError("Unexpected Lean starter")
    prefix = starter.removesuffix("by sorry\n").rstrip()
    if not content.startswith(prefix):
        return None
    return content[len(prefix):].strip()


def assess(task, value):
    """Restore the original tests and theorem in a clean, offline verifier."""
    if value is None:
        return False
    if task.language != "lean":
        files = {**task.files, filename(task): value}
        return grade(task, "raw", files, None, None)["verified"]
    if not value or value == "by sorry":
        return False
    # 'control' requires both a verified proof-only edit and an independent
    # elaboration and axiom audit of the original theorem with that proof.
    with TemporaryDirectory(prefix="pi-proof-grade-") as tmp:
        folder = Path(tmp) / "grade"
        write_sources(folder, task.files)
        result = subprocess.run(worker(folder, task, "raw", "control", index_for(task), LONG),
                                input=value, text=True, capture_output=True, timeout=130, check=True)
        return json.loads(result.stdout)["verified"]


def sample(task, condition, model, thinking):
    system, prompt = instructions(task)
    with TemporaryDirectory(prefix="pi-sample-") as tmp:
        path = Path(tmp) / "project"
        write_sources(path, task.files)
        flags = agent_args(model, thinking, system, prompt)
        with workspace(*boxes(path, task, condition), condition=condition,
                       max_calls=BUDGET["max_calls"], max_output=BUDGET["max_output"]) as prefix:
            row = run_agent([*prefix, *flags], **BUDGET)
        if row["status"] == "error":
            return row
        try:
            check_menu(row, condition)
            if row.get("model") != model:
                raise ValueError("Unexpected Pi model")
            validate_meter(row, thinking)
            row["submission"] = submission(task, path)
            row["verified"] = assess(task, row["submission"])
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
            row.update(status="error", error=str(exc)[:600])
        return row


def manifest(tasks, group, model, thinking, seed, retries):
    versions = {lang: runtime(next(t for t in tasks if t.language == lang))
                for lang in sorted({t.language for t in tasks})}
    return dict(format="pi-workspace-v1", group=group, model=model, thinking=thinking,
                runtimes=versions, launcher=launcher(), seed=seed, retries=retries,
                budget=BUDGET, no_guardian=True, release=release("challenge" if group == "challenge" else "test"),
                prompts={t.id: digest([t.files, *instructions(t)]) for t in tasks},
                conditions={k: list(menu(k)) for k in ("pi", "refactor", "lean")},
                schedule=schedule(tasks, seed))


def play(root, h, tasks, jobs):
    by_id = {t.id: t for t in tasks}

    def block(item):
        tid, order = item
        task = by_id[tid]

        def run(condition, output):
            row = dict(id=tid, condition=condition, prompt=h["prompts"][tid],
                       started=datetime.now(timezone.utc).isoformat())
            try:
                row.update(sample(task, condition, h["model"], h["thinking"]))
            except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
                row.update(status="error", error=str(exc)[:600])
            row["digest"] = digest(row)
            with output.with_suffix(".json").open("x") as stream:
                json.dump(row, stream, ensure_ascii=False)
            print(tid, output.parent.name, condition, row["status"], row.get("verified"),
                  row.get("total_tokens"), flush=True)
            return row

        # Retry the complete task block, in the same order, on infrastructure errors only.
        return run_pair(root / digest(tid), order, run, h["retries"])

    with ThreadPoolExecutor(jobs) as pool:
        completed = list(pool.map(block, h["schedule"]))
        if not all(completed):
            raise RuntimeError("Exhausted infrastructure retries. Inspect the affected blocks.")


def records(root, h):
    """Validate every attempt, including superseded ones. Yield the retained blocks."""
    used = set()
    for tid, order in h["schedule"]:
        path = root / digest(tid)
        for attempt in range(h["retries"] + 1):
            loc = path / str(attempt)
            states = json.loads((loc / "status.json").read_bytes())
            if list(states) != order:
                raise ValueError(f"Unexpected conditions or attempt order for {tid}")
            block = {}
            for condition, status in states.items():
                row = json.loads((loc / (condition + ".json")).read_bytes())
                expected = row.pop("digest")
                if (digest(row) != expected or row["id"] != tid or row["condition"] != condition
                        or row["prompt"] != h["prompts"][tid] or row["status"] != status):
                    raise ValueError(f"Changed record at {loc}")
                if session := row.get("session"):
                    if session in used:
                        raise ValueError("Reused Pi session")
                    used.add(session)
                if status == "error":
                    continue
                if (status not in {"ok", "output_limit", "timeout", "call_limit"} or not session
                        or len(row["calls"]) > h["budget"]["max_calls"] or row["model"] != h["model"]):
                    raise ValueError(f"Invalid run for {tid}")
                check_menu(row, condition)
                validate_meter(row, h["thinking"])
                block[condition] = row
            if "error" not in states.values():
                if (path / str(attempt + 1)).exists():
                    raise ValueError("A complete block was retried")
                yield tid, block, attempt
                break
        else:
            raise ValueError(f"Missing complete comparison for {tid}")


def verify(root, h, tasks, jobs):
    by_id = {t.id: t for t in tasks}
    entries = list(records(root, h))

    def regrade(item):
        tid, row = item
        if assess(by_id[tid], row["submission"]) != row["verified"]:
            raise ValueError(f"Grading drift in {tid} {row['condition']}")

    trials = [(tid, row) for tid, block, _ in entries for row in block.values()]
    with ThreadPoolExecutor(jobs) as pool:
        list(pool.map(regrade, trials))
    print(f"Regraded {len(trials)} sessions from {len(entries)} complete blocks.")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("run", "verify"))
    p.add_argument("directory", type=Path)
    p.add_argument("--group", choices=GROUPS, default="challenge")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--thinking", default="low")
    p.add_argument("--jobs", type=int, default=3)
    p.add_argument("--seed", type=int, default=SEED)
    p.add_argument("--retries", type=int, default=2)
    args = p.parse_args()
    if args.jobs < 1 or args.retries < 0:
        p.error("Use positive jobs and nonnegative retries")
    os.umask(0o077)
    path = args.directory / "manifest.json"
    if args.action == "run":
        tasks = tasks_for(args.group)
        h = manifest(tasks, args.group, args.model, args.thinking, args.seed, args.retries)
        if not path.exists():
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=False)
            with path.open("x") as stream:
                json.dump(h, stream)
        if digest(h) != digest(json.loads(path.read_bytes())):
            p.error("Run settings changed. Use a new directory")
        play(path.parent, h, tasks, args.jobs)
    else:
        h = json.loads(path.read_bytes())
        tasks = tasks_for(h["group"])
        expected = manifest(tasks, h["group"], h["model"], h["thinking"], h["seed"], h["retries"])
        if digest(h) != digest(expected):
            p.error("Reconstruct the original build and toolchain to verify")
        verify(path.parent, h, tasks, args.jobs)


if __name__ == "__main__":
    main()
