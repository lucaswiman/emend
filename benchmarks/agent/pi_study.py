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
from threading import Event

from emend.pi import DEFAULT_MODEL, agent_args, run_agent
from emend.pi_lean import MATHLIB_MOUNT, mathlib_sources
from emend.pi_workspace import check_menu, extra_tools, menu, project_server, tool_worker, workspace
from benchmarks.compare_mcp import THINKING, launcher, run_pair, validate_meter

from .curriculum import BASE_SPLITS, digest, index_for, release, select
from .isolate import _lean_paths, offline, read_sources, runtime, write_sources
from .run import DIR, LONG, grade

BUDGET = {k: LONG[k] for k in ("max_calls", "max_output", "timeout")}
SEED = 121917
FORMAT = "pi-workspace-v3"
GROUPS = ("challenge", "functions", "proofs", "migrations")


def conditions(task, *, include_rewrite_only=False):
    if task.language == "lean":
        return ("pi", "refactor", "lean")
    return ("pi", "rewrite", "refactor") if include_rewrite_only else ("pi", "refactor")


def tasks_for(group):
    if group == "challenge":
        return select(split="challenge")
    if group == "proofs":
        return select(split="challenge", language="lean")
    if group == "migrations":
        return select(split="challenge", suite="editing")
    if group == "functions":
        return [t for split in BASE_SPLITS for t in select(split=split)
                if t.language != "lean" and not json.loads(t.tests).get("old_api")
                and json.loads(t.files["public.json"]).get("kind") != "stdio"]
    raise ValueError(f"Unknown group {group!r}")


def schedule(tasks, seed, *, include_rewrite_only=False):
    """Balance complete permutations per language. No dependence on input order."""
    groups = defaultdict(list)
    for task in tasks:
        groups[task.language].append(task)
    if len({t.id for t in tasks}) != len(tasks):
        raise ValueError("Duplicate task")
    blocks = []
    for language, group in groups.items():
        names = conditions(group[0], include_rewrite_only=include_rewrite_only)
        orders = sorted(permutations(names),
                        key=lambda order: digest([seed, "order", language, order]))
        for i, t in enumerate(sorted(group, key=lambda t: digest([seed, "task", t.id]))):
            blocks.append((t.id, list(orders[i % len(orders)])))
    return sorted(blocks, key=lambda pair: digest([seed, "block", pair[0]]))


def filename(task):
    return "Task.lean" if task.language == "lean" else json.loads(task.files["public.json"])["file"]


# The same optional text goes to every condition, including Pi on its own.
CODE_GUIDE = """Use rewrite for a repeated API change when available. Read the source.
Derive the new arguments once. Check signs, units and grouping. Apply the formula
directly to the original file in one call. The tool saves the edits itself with apply=true.
For example, rewrite(path="client.py", pattern="old($A, $B)", replacement="new($B, ($A) + 1)", apply=true).
Use the actual filename and APIs. Each capture includes nested calls and commas.
Without rewrite use a short script in bash or a batch of exact edits.
Test the result. If the numbers differ, recheck the formula against the API contract and correct it."""
LEAN_GUIDE = r"""Work backwards from the conclusion. If goals is available, start there.
Look up one theorem at a time with one or two fragments, e.g. lookup(query="IsCompact image").
Check exact names, including definitions, with signatures(names=["IsCompact.image"]).
A source match in Mathlib can be outside the imports. Submit the whole proof using
prove(proof="by\n  ..."). Include by and indent tactics. A success saves the proof.
Without proof tools, read Task.lean, use rg in /mathlib, check names with #check and use edit.
If an error repeats, inspect the relevant definition before trying again. Mathlib.Topology.Basic
is at /mathlib/Mathlib/Topology/Basic.lean. Check the final file with lean Task.lean."""


def instructions(task, *, guided=False):
    """Hold instructions fixed across tool menus within each experiment."""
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
    if guided:
        system += "\n" + (LEAN_GUIDE if task.language == "lean" else CODE_GUIDE)
    return system, prompt


def boxes(folder, task, condition):
    if condition not in conditions(task, include_rewrite_only=True):
        raise ValueError("Unsupported condition")

    shared = []
    if task.language == "lean":
        source = mathlib_sources(_lean_paths(False))
        if source is None:
            raise ValueError("Use the pinned Mathlib checkout with sources and compiled libraries")
        shared = ["--ro-bind", str(source), MATHLIB_MOUNT]

    def box(emend):
        args = offline(folder, task.language, writable=True, mathlib_only=task.mathlib_only, emend=emend)
        return [*args, *shared]

    native = box(False)
    if task.language != "lean":
        native.extend(["--ro-bind", str(DIR / "program_worker.py"), "/test.py"])
    if condition == "pi":
        return native, None
    if condition == "lean":
        return native, project_server(box(True), target="Task.lean::trial[proof]",
                                      catalog=index_for(task), attempts=BUDGET["max_calls"])
    return native, project_server(box(True), tools=extra_tools(condition))


def read_submission(task, folder):
    """Keep the entire final target privately, including out-of-scope changes."""
    name = filename(task)
    try:
        return read_sources(folder, [name])[name]
    except (ValueError, OSError):
        return None


def proof_term(task, content):
    starter = task.files[filename(task)]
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
    proof = proof_term(task, value)
    if not proof or proof == "by sorry":
        return False
    return grade(task, "raw", task.files, proof, index_for(task), verify_edit=True)["verified"]


def preflight(tasks, jobs):
    """Require positive and negative controls before spending any model calls."""
    from .challenge import theorem_rows
    from .controls import solution_for

    proofs = {row["id"]: row["proof"] for row in theorem_rows()}

    def check(task):
        name = filename(task)
        starter = task.files[name]
        if task.language == "lean":
            source = starter.removesuffix("by sorry\n") + proofs[task.name] + "\n"
            command = "lean Task.lean"
        else:
            source = solution_for(task)
            command = "python3 /test.py"
        if assess(task, starter) or not assess(task, source):
            raise ValueError(f"Incorrect starter or reference grade for {task.id}")
        with TemporaryDirectory(prefix="pi-control-") as tmp:
            path = Path(tmp) / "project"
            write_sources(path, {**task.files, name: source})
            request = dict(id="control", name="bash", params=dict(command=command))
            result = subprocess.run(tool_worker(boxes(path, task, "pi")[0]),
                                    input=json.dumps(request) + "\n", text=True,
                                    capture_output=True, check=True, timeout=90)
            reply = json.loads(result.stdout)
            if "error" in reply or reply["value"]["structuredContent"]["exit_code"] != 0:
                raise ValueError(f"Public command failed on the reference for {task.id}")

    with ThreadPoolExecutor(jobs) as pool:
        list(pool.map(check, tasks))
    print(f"Checked {len(tasks)} reference solutions, public commands and starters.", flush=True)


def validate_run(row, model, thinking, budget):
    """Accept real budget stops, never arbitrary truncated sessions."""
    check_menu(row, row["condition"])
    validate_meter(row, thinking)
    if not row.get("session") or row.get("model") != model:
        raise ValueError("Missing session or unexpected Pi model")
    status, count = row["status"], len(row["calls"])
    at_output = row["output"] > budget["max_output"] or row.get("finish") == "length"
    if count > budget["max_calls"] or at_output != (status == "output_limit"):
        raise ValueError("Pi usage inconsistent with the budget")
    if status == "ok" and row.get("finish") == "stop" and all("error" in c for c in row["calls"]):
        return
    if status == "timeout" and row["seconds"] >= budget["timeout"]:
        return
    if status == "call_limit" and count == budget["max_calls"] and row["finish"] == "toolUse":
        return
    if status == "output_limit":
        return
    raise ValueError(f"Inconsistent Pi session ending: {status}")


def sample(task, condition, model, thinking, *, guided=False):
    system, prompt = instructions(task, guided=guided)
    row = {}
    try:
        with TemporaryDirectory(prefix="pi-sample-") as tmp:
            path = Path(tmp) / "project"
            write_sources(path, task.files)
            flags = agent_args(model, thinking, system, prompt)
            with workspace(*boxes(path, task, condition), condition=condition,
                           max_calls=BUDGET["max_calls"], max_output=BUDGET["max_output"]) as prefix:
                row = run_agent([*prefix, *flags], **BUDGET)
            if row["status"] != "error":
                row["condition"] = condition
                validate_run(row, model, thinking, BUDGET)
                row["submission"] = read_submission(task, path)
                row["verified"] = assess(task, row["submission"])
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
        row.update(status="error", error=str(exc)[:600])
    return row


def manifest(tasks, group, model, thinking, seed, retries, jobs, guided):
    versions = {lang: runtime(next(t for t in tasks if t.language == lang))
                for lang in sorted({t.language for t in tasks})}
    order = schedule(tasks, seed, include_rewrite_only=group == "migrations")
    menus = sorted({name for _, names in order for name in names})
    return dict(format=FORMAT, group=group, model=model, thinking=thinking,
                mathlib_mount=MATHLIB_MOUNT if "lean" in versions else None,
                jobs=jobs, guided=guided, observer=digest((DIR.parent / "compare_mcp.py").read_text()),
                runtimes=versions, launcher=launcher(), seed=seed, retries=retries,
                budget=BUDGET, no_guardian=True, release=release("test" if group == "functions" else "challenge"),
                prompts={t.id: digest([t.files, *instructions(t, guided=guided)]) for t in tasks},
                conditions={k: list(menu(k)) for k in menus}, schedule=order)


def plan(group, model, thinking, seed, retries, jobs, guided, selected=None):
    """Keep complete tool comparisons even for a small debugging sample."""
    tasks = tasks_for(group)
    if selected is not None:
        if not selected or len(set(selected)) != len(selected):
            raise ValueError("Select one or more distinct task IDs")
        unknown = set(selected) - {t.id for t in tasks}
        if unknown:
            raise ValueError(f"Tasks outside {group}: {', '.join(sorted(unknown))}")
        tasks = [t for t in tasks if t.id in selected]
    h = manifest(tasks, group, model, thinking, seed, retries, jobs, guided)
    if selected is not None:
        h["selected"] = sorted(selected)
    return tasks, h


def play(root, h, tasks, jobs):
    by_id = {t.id: t for t in tasks}

    stopped = Event()

    def block(item):
        if stopped.is_set():
            return False
        tid, order = item
        task = by_id[tid]

        def run(condition, output):
            row = dict(id=tid, condition=condition, prompt=h["prompts"][tid],
                       started=datetime.now(timezone.utc).isoformat())
            row.update(sample(task, condition, h["model"], h["thinking"], guided=h["guided"]))
            row["digest"] = digest(row)
            with output.with_suffix(".json").open("x") as stream:
                json.dump(row, stream, ensure_ascii=False)
            print(tid, output.parent.name, condition, row["status"], row.get("verified"),
                  row.get("total_tokens"), flush=True)
            return row

        # Retry the complete task block, in the same order, on infrastructure errors only.
        if run_pair(root / digest(tid), order, run, h["retries"]):
            return True
        stopped.set()
        return False

    with ThreadPoolExecutor(jobs) as pool:
        try:
            if not all(pool.map(block, h["schedule"])):
                raise RuntimeError("Exhausted infrastructure retries. Inspect the affected blocks.")
        finally:
            stopped.set()


def records(root, h, *, include_exhausted=False):
    """Validate all attempts. An exhausted block has no retainable sessions."""
    expected_paths = {"manifest.json", *(digest(tid) for tid, _ in h["schedule"])}
    if {p.name for p in root.iterdir()} != expected_paths:
        raise ValueError("Missing or unexpected task records")
    used = set()
    for tid, order in h["schedule"]:
        path = root / digest(tid)
        for attempt in range(h["retries"] + 1):
            loc = path / str(attempt)
            files = {"status.json", *(c + ".json" for c in order)}
            if {p.name for p in loc.iterdir()} != files:
                raise ValueError(f"Unexpected records at {loc}")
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
                validate_run(row, h["model"], h["thinking"], h["budget"])
                if type(row["verified"]) is not bool or (row["verified"] and not row["submission"]):
                    raise ValueError(f"Invalid grade for {tid}")
                block[condition] = row
            if "error" not in states.values():
                if {p.name for p in path.iterdir()} != {str(i) for i in range(attempt + 1)}:
                    raise ValueError("A complete block was retried or has stray records")
                yield tid, block, attempt
                break
        else:
            if {p.name for p in path.iterdir()} != {str(i) for i in range(h["retries"] + 1)}:
                raise ValueError("Stray records after exhausted retries")
            if not include_exhausted:
                raise ValueError(f"Missing complete comparison for {tid}")
            yield tid, None, h["retries"]


def verify(root, h, tasks, jobs):
    by_id = {t.id: t for t in tasks}
    entries = list(records(root, h, include_exhausted=True))
    exhausted = [tid for tid, block, _ in entries if block is None]

    def regrade(item):
        tid, row = item
        if assess(by_id[tid], row["submission"]) != row["verified"]:
            raise ValueError(f"Grading drift in {tid} {row['condition']}")

    trials = [(tid, row) for tid, block, _ in entries if block is not None for row in block.values()]
    with ThreadPoolExecutor(jobs) as pool:
        list(pool.map(regrade, trials))
    print(f"Regraded {len(trials)} sessions from {len(entries) - len(exhausted)} complete blocks.")
    if exhausted:
        raise ValueError(f"Incomplete comparison. Excluded after retries: {', '.join(exhausted)}")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("run", "verify"))
    p.add_argument("directory", type=Path)
    p.add_argument("--group", choices=GROUPS, default="challenge")
    p.add_argument("--task", action="append", help="Run all conditions for this task ID. Repeat for a small sample.")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--thinking", choices=THINKING, default="low")
    p.add_argument("--guided", action="store_true", help="Append the same tool guidance to all conditions")
    p.add_argument("--jobs", type=int, default=3)
    p.add_argument("--seed", type=int, default=SEED)
    p.add_argument("--retries", type=int, default=2)
    args = p.parse_args()
    if args.jobs < 1 or args.retries < 0:
        p.error("Use positive jobs and nonnegative retries")
    os.umask(0o077)
    path = args.directory / "manifest.json"
    if args.action == "run":
        try:
            tasks, h = plan(args.group, args.model, args.thinking, args.seed, args.retries,
                            args.jobs, args.guided, args.task)
        except ValueError as exc:
            p.error(str(exc))
        if not path.exists():
            preflight(tasks, args.jobs)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=False)
            with path.open("x") as stream:
                json.dump(h, stream)
        if digest(h) != digest(json.loads(path.read_bytes())):
            p.error("Run settings changed. Use a new directory")
        play(path.parent, h, tasks, args.jobs)
    else:
        if args.task:
            p.error("verify uses the task selection stored in the manifest")
        h = json.loads(path.read_bytes())
        if h.get("format") != FORMAT:
            p.error("Use the original revision to verify this archive")
        tasks, expected = plan(h["group"], h["model"], h["thinking"], h["seed"], h["retries"],
                               h["jobs"], h["guided"], h.get("selected"))
        if digest(h) != digest(expected):
            p.error("Reconstruct the original build and toolchain to verify")
        verify(path.parent, h, tasks, args.jobs)


if __name__ == "__main__":
    main()
