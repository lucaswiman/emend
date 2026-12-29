"""Evaluate proof replacements against a local, built Mathlib checkout.

Default controls restore each masked proof and try an invalid replacement.
--export emits masked declarations, optionally with Lean proof states.
--predictions consumes attempts in order. --compare scores paired predictions.
Only run with trusted projects and candidate code. Lean elaboration can run IO.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from itertools import zip_longest
import json
import math
import os
from pathlib import Path
from statistics import median
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Annotated

import msgspec

import emend.emend_core as _rust
from emend.component_selector import parse_extended_selector
from emend.language_registry import load_config
from emend.transform import initial_proof_state, verify_component_edit


MASK = load_config("lean")["language"]["proof_placeholder"]
MODULES = (
    "Data/Nat/Basic", "Data/List/Basic", "Data/Set/Basic", "Logic/Function/Basic",
    "Algebra/Group/Basic", "Order/Basic", "Data/Bool/Basic", "Data/Int/Basic",
    "Data/Prod/Basic", "Data/Option/Basic", "Order/Defs/PartialOrder", "Data/Fin/Basic",
)


@dataclass(frozen=True)
class Problem:
    id: str
    source: bytes
    declaration_start: int
    start: int
    end: int

    @property
    def proof(self) -> str:
        return self.source[self.start:self.end].decode()

    @property
    def declaration(self) -> str:
        return self.source[self.declaration_start:self.start].decode() + MASK


def problems(root: Path, count: int) -> list[Problem]:
    """Round-robin across modules, sorting by stable selector hash within each."""
    groups = []
    for module in MODULES:
        path = Path(f"Mathlib/{module}.lean")
        if not (root / path).is_file():
            continue
        raw = (root / path).read_bytes()
        ranges = _rust.declaration_ranges(raw.decode(), "proof", "lean")
        counts = Counter(tuple(r["path"]) for r in ranges)
        items = [r for r in ranges if r["kind"] == "theorem" and counts[tuple(r["path"])] == 1]
        items.sort(key=lambda r: sha256(".".join(r["path"]).encode()).digest())
        groups.append((path, raw, items))
    selected = []
    for row in zip_longest(*(items for _, _, items in groups)):
        for (path, raw, _), item in zip(groups, row):
            if item is None or not item["component"]:
                continue
            start, end = item["component"]
            decl_start, decl_end = item["declaration"]
            # A trailing where block can contain the entire proof.
            if not decl_start < start < end == decl_end:
                continue
            key = f"{path.as_posix()}::{'.'.join(item['path'])}[proof]"
            try:
                selector = parse_extended_selector(key)
            except ValueError:
                continue
            if selector.symbol_path != item["path"] or selector.has_wildcards():
                continue
            selected.append(Problem(key, raw, decl_start, start, end))
            if len(selected) == count:
                return selected
    raise ValueError(f"Requested {count} tasks, only {len(selected)} selectable proofs in {root}")


Cost = Annotated[int, msgspec.Meta(ge=0)]


class Prediction(msgspec.Struct):
    id: str
    proof: str
    tokens: Cost | msgspec.UnsetType = msgspec.UNSET
    tool_calls: Cost | msgspec.UnsetType = msgspec.UNSET


def predictions(path: Path, tasks: list[Problem]) -> dict[str, list[dict]]:
    attempts: dict[str, list[dict]] = {task.id: [] for task in tasks}
    decoder = msgspec.json.Decoder(Prediction)
    with path.open("rb") as stream:
        for n, line in enumerate(stream, 1):
            try:
                record = decoder.decode(line)
            except msgspec.DecodeError as error:
                raise ValueError(f"{path}:{n}: {error}") from error
            if record.id not in attempts or not record.proof.strip():
                raise ValueError(f"Invalid prediction or unknown task at {path}:{n}")
            attempts[record.id].append(msgspec.to_builtins(record))
    return attempts


@contextmanager
def masked_target(task: Problem, toolchain: str):
    """Reproduce the module path while keeping the reference solution out of the prompt."""
    with TemporaryDirectory(prefix="emend-proof-") as folder:
        root = Path(folder)
        if toolchain:
            (root / "lean-toolchain").write_text(toolchain)
        else:
            # Keep find_project_root inside the temporary module root even without a toolchain file.
            (root / ".git").touch()
        selector = parse_extended_selector(task.id)
        path = root / selector.file_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(task.source[:task.start] + MASK.encode() + task.source[task.end:])
        yield selector.with_file_path(str(path))


def evaluate(task: Problem, attempts: list[dict], toolchain: str, timeout: float) -> list[dict]:
    results = []
    for item in attempts:
        started = perf_counter()
        row = {k: item[k] for k in ("tokens", "tool_calls", "control") if k in item}
        try:
            with masked_target(task, toolchain) as target:
                result = verify_component_edit(target, item["proof"], timeout=timeout)
            row["verified"] = result.verified
            if "proof_state" in result.details:
                row["proof_state"] = result.details["proof_state"]
            errors = [d for d in result.diagnostics if d["severity"] == "error"]
            row["errors"] = [d["kind"] for d in errors]
            if errors:
                row["message"] = errors[0]["message"][:500]
        except (OSError, ValueError) as error:
            row.update(verified=False, failure=str(error)[:500])
        row["seconds"] = round(perf_counter() - started, 4)
        results.append(row)
        if row["verified"] and "control" not in row:
            break
    return results


def configure_lean(root: Path) -> str:
    # Each candidate has its original module path under a fresh temp root.
    # Reuse already-built imports without running Lake in the checkout.
    libs = [root / ".lake/build/lib/lean"]
    package_dir = root.parent if root.parent.name == "packages" else root / ".lake/packages"
    libs.extend(sorted(package_dir.glob("*/.lake/build/lib/lean")))
    libs.extend(Path(p).resolve() for p in os.environ.get("LEAN_PATH", "").split(os.pathsep) if p)
    lean_path = os.pathsep.join(dict.fromkeys(str(p) for p in libs if p.is_dir()))
    if lean_path:
        os.environ["LEAN_PATH"] = lean_path
    toolchain_file = root / "lean-toolchain"
    return toolchain_file.read_text().strip() if toolchain_file.is_file() else ""


def export_prompts(tasks: list[Problem], args: argparse.Namespace, toolchain: str):
    def prompt(task: Problem) -> str:
        row: dict = {"id": task.id, "declaration": task.declaration}
        if args.with_goals:
            with masked_target(task, toolchain) as target:
                try:
                    row["proof_state"] = initial_proof_state(target, timeout=args.timeout)
                except (OSError, ValueError) as error:
                    raise ValueError(f"{task.id}: {error}") from error
        return json.dumps(row, ensure_ascii=False)

    # Check the entire set before publishing so a failed elaboration cannot
    # silently change the paired sample or leave a truncated prompts file.
    if args.export.exists():
        raise ValueError(f"Output already exists: {args.export}")
    if not args.export.parent.is_dir():
        raise ValueError(f"Output directory does not exist: {args.export.parent}")
    pool = ThreadPoolExecutor(max_workers=args.jobs)
    try:
        futures = {pool.submit(prompt, task): i for i, task in enumerate(tasks)}
        lines = [""] * len(tasks)
        for future in as_completed(futures):
            lines[futures[future]] = future.result()
    except BaseException:
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        pool.shutdown(wait=True)
    with args.export.open("x", encoding="utf-8") as out:
        for line in lines:
            print(line, file=out)


def metrics(groups: list[list[dict]], *, controls: bool = False) -> dict:
    attempts = [a for group in groups for a in group]
    summary = {
        "attempts": len(attempts), "failures": sum("failure" in a for a in attempts),
        "median_seconds": round(median(a["seconds"] for a in attempts), 4) if attempts else None,
        "rejections_with_goals": sum("proof_state" in a for a in attempts if not a["verified"]),
    }
    if controls:
        summary["restored"] = sum(group[0]["verified"] for group in groups)
        summary["false_accepts"] = sum(group[1]["verified"] for group in groups)
        summary["missed_sorry"] = sum(
            "sorryAx" not in a.get("errors", ())
            for a in attempts
            if a["control"] == "sorry" and "failure" not in a
        )
    else:
        attempted = [group for group in groups if group]
        summary["solved_first_try"] = sum(group[0]["verified"] for group in attempted)
        summary["retries"] = len(attempts) - len(attempted)
        summary["solved"] = sum(group[-1]["verified"] for group in attempted)
        for k in ("tokens", "tool_calls"):
            summary[k] = sum(a[k] for a in attempts) if attempts and all(k in a for a in attempts) else None
    return summary


def paired_scores(rows: list[dict], index: int) -> dict:
    outcomes = {"gained": 0, "lost": 0, "both": 0, "neither": 0}
    for row in rows:
        plain = row["without_goals"][index]["verified"]
        rich = row["with_goals"][index]["verified"]
        if plain == rich:
            outcomes["both" if plain else "neither"] += 1
        else:
            outcomes["gained" if rich else "lost"] += 1
    delta = (outcomes["gained"] - outcomes["lost"]) * 100 / len(rows)
    return {**outcomes, "delta_percentage_points": round(delta, 2)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mathlib", type=Path)
    parser.add_argument("--limit", type=int, default=120)
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--with-goals", action="store_true",
                        help="Include Lean's initial proof state in each exported prompt")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--export", type=Path, help="Write JSONL prompts, offline by default")
    mode.add_argument("--predictions", type=Path, help="JSONL attempts containing id and proof")
    mode.add_argument("--compare", type=Path, nargs=2, metavar=("PLAIN", "WITH_GOALS"),
                      help="Compare two prediction files with the same task IDs")
    mode.add_argument("--proof", help="Try this same baseline on each task")
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or min(args.jobs, args.limit, args.timeout) <= 0:
        parser.error("Expected positive --limit, --jobs and --timeout")
    if args.with_goals and not args.export:
        parser.error("--with-goals requires --export")
    if args.proof is not None and not args.proof.strip():
        parser.error("Expected non-empty --proof")
    root = args.mathlib.resolve()
    try:
        tasks = problems(root, args.limit)
        if args.export:
            export_prompts(tasks, args, configure_lean(root) if args.with_goals else "")
            return 0
        toolchain = configure_lean(root)
        supplied = predictions(args.predictions, tasks) if args.predictions else None
        paired = [predictions(p, tasks) for p in args.compare] if args.compare else None
        if paired:
            plain, rich = paired
            if any(bool(plain[t.id]) != bool(rich[t.id]) for t in tasks):
                parser.error("Both predictions must cover the same task IDs")
            tasks = [t for t in tasks if plain[t.id]]
            if not tasks:
                parser.error("Expected at least one paired task")
    except (ValueError, OSError) as error:
        parser.error(str(error))

    revision = None
    if (root / ".git").exists():
        try:
            rev = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "HEAD"],
                text=True, capture_output=True, timeout=10,
            )
            revision = rev.stdout.strip() if rev.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            revision = None  # Scoring an unpacked checkout does not require Git.
    controls = supplied is None and args.proof is None and not paired

    def run(pair):
        i, task = pair
        if paired:
            plain, rich = paired
            return {
                "id": task.id,
                "without_goals": evaluate(task, plain[task.id], toolchain, args.timeout),
                "with_goals": evaluate(task, rich[task.id], toolchain, args.timeout),
            }
        if controls:
            negative = ({"control": "sorry", "proof": MASK} if i % 2 else
                        {"control": "unknown", "proof": "by exact emendMissingProof"})
            attempts = [{"control": "restore", "proof": task.proof}, negative]
        else:
            attempts = supplied[task.id] if supplied is not None else [{"proof": args.proof}]
        return {"id": task.id, "attempts": evaluate(task, attempts, toolchain, args.timeout)}

    start = perf_counter()
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        rows = list(pool.map(run, enumerate(tasks)))
    summary = {
        "revision": revision, "toolchain": toolchain, "tasks": len(tasks),
        "wall_seconds": round(perf_counter() - start, 3),
    }
    if paired:
        summary["without_goals"] = metrics([r["without_goals"] for r in rows])
        summary["with_goals"] = metrics([r["with_goals"] for r in rows])
        summary["failures"] = summary["without_goals"]["failures"] + summary["with_goals"]["failures"]
        # Infrastructure failures must not masquerade as model losses.
        if not summary["failures"]:
            summary["first_try"] = paired_scores(rows, 0)
            summary["eventual"] = paired_scores(rows, -1)
    else:
        summary.update(metrics([r["attempts"] for r in rows], controls=controls))
    print(json.dumps({"summary": summary, "results": rows}, indent=2, ensure_ascii=False))
    failed_controls = controls and (
        summary["restored"] != len(tasks) or summary["false_accepts"] or summary["missed_sorry"]
    )
    return int(bool(summary["failures"] or failed_controls))


if __name__ == "__main__":
    raise SystemExit(main())
