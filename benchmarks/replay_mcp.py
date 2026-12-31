"""Replay compact action archives against a pinned checkout, without model calls."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import gzip
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from benchmarks.agent.curriculum import digest, index_for, release, select
from benchmarks.agent.isolate import _implementation, read_sources, write_sources
from benchmarks.agent.rl import EmendEnv, session


def pi_field_error(event, schema):
    """Reconstruct Pi 1.12's field validation before MCP dispatch."""
    args = event["arguments"]
    if not event["error"] or not isinstance(args, dict):
        return False
    problems = [f"  - {k}: missing" for k in schema.get("required", ()) if k not in args]
    if schema.get("additionalProperties") is False:
        problems.extend(f"  - {k}: unknown field" for k in args if k not in schema["properties"])
    for key, field in schema.get("properties", {}).items():
        value = args.get(key)
        limit = field.get("maxItems")
        if isinstance(value, list) and limit is not None and len(value) > limit:
            problems.append(f"  - {key}: expected at most {limit} items")
    if not problems:
        return False
    text = (f'Validation failed for tool "mcp__emend__{event["name"]}":\n'
            + "\n".join(problems) + "\n\nReceived arguments:\n"
            + json.dumps(args, ensure_ascii=False, indent=2))
    return digest(text) == event["feedback"]


def check_feedback(i, event, result, error, schemas):
    if error == event["error"] and digest(result) == event["feedback"]:
        return 0
    if error and event["name"] in schemas and pi_field_error(event, schemas[event["name"]]):
        return 1
    raise ValueError(f"different feedback at call {i} ({event['name']})")


def verify_pi_session(task, environment, budget, events, end, schemas):
    """A Pi process can still be alive after the gym terminates at the proof limit.

    Replay the full conversation on a second isolated MCP server. This cannot
    extend the gym budget or change the graded submission.
    """
    with tempfile.TemporaryDirectory(prefix="emend-transport-") as folder:
        workspace = Path(folder) / "trial"
        write_sources(workspace, task.files)
        preflight = 0
        with session(workspace, task, environment, index_for(task), budget) as client:
            for i, event in enumerate(events, 1):
                name = event["name"]
                if name not in schemas or name == "finish":
                    raise ValueError(f"invalid MCP action at call {i}")
                result, error = client.call(name, event["arguments"])
                preflight += check_feedback(i, event, result, error, schemas)
                if i > end and name == "prove" and not error and result != "No submissions remaining.":
                    raise ValueError(f"proof evaluated after termination at call {i}")
        if read_sources(workspace, task.files) != task.files:
            raise ValueError("changed Lean source during Pi replay")
        return preflight


@dataclass(frozen=True)
class Replay:
    preflight: int = 0
    extra: int = 0
    interrupted: bool = False
    budget_pass: bool = False


def play(task, row, seed, budget, runtime, *, pi_client=False, environment="emend"):
    """No model calls. Pi's final text is the RL finish action."""
    done = cut = False
    preflight = extra = 0
    events = row["actions"]
    interrupted = False
    for i, event in enumerate(events, 1):
        if "client_interruption" in event:
            if (not pi_client or event["client_interruption"] != "review_unavailable"
                    or event["error"] is not True or "arguments" in event or not event["feedback"]
                    or i != len(events) or row["verified"]):
                raise ValueError(f"unreplayable client interruption at call {i}")
            interrupted = True
            events = events[:-1]
            break
    with EmendEnv(language=task.language, suite=task.suite, split=task.split, arm=environment, seed=seed,
                  max_calls=budget["max_calls"], attempts=budget["attempts"]) as env:
        initial, _ = env.reset(options={"id": task.id})
        schemas = {t["name"]: t["inputSchema"] for t in initial["tools"]} if pi_client else {}
        if env._record["runtime"] != runtime:
            raise ValueError("runtime mismatch")
        for i, event in enumerate(events, 1):
            if done or cut:
                if not pi_client or task.language != "lean" or len(events) > budget["max_calls"]:
                    raise ValueError(f"call {i} after termination")
                extra = len(events) - i + 1
                preflight = verify_pi_session(task, environment, budget, events, i - 1, schemas)
                break
            obs, reward, done, cut, _ = env.step(dict(name=event["name"], arguments=event["arguments"]))
            preflight += check_feedback(i, event, obs["result"], obs["error"], schemas)
        if not (done or cut):
            _, reward, *_ = env.step({"name": "finish"})
        files, proof = task.files.copy(), row["submission"]
        if task.language != "lean":
            files[json.loads(task.tests)["file"]] = proof
            proof = None
        if env.trace()["submission"] != digest([files, proof]):
            raise ValueError("different final submission")
        # Pi assigns zero to unfinished programming sessions. The gym still
        # grades the last file. Account for this discrepancy without crediting it.
        status = row.get("status")
        limited = task.language != "lean" and status in {"call_limit", "output_limit", "timeout"}
        if limited:
            if row["verified"] is not False or interrupted or done:
                raise ValueError("invalid budget-limited program")
            if status == "call_limit" and (not cut or len(events) != budget["max_calls"]):
                raise ValueError("call limit without the last permitted call")
        budget_pass = pi_client and limited and reward == 1
        if not budget_pass and reward != float(row["verified"]):
            raise ValueError("different final reward")
    return Replay(preflight, extra, interrupted, budget_pass)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--arm", choices=["before", "after"], required=True)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--task", action="append", help="Only these task IDs")
    parser.add_argument("--pi-client", action="store_true",
                        help="Audit Pi field errors, late replies, interruptions and budget scoring separately")
    parser.add_argument("--checkout", type=Path, help="Checkout with the matching native extension in src/emend")
    parser.add_argument("--compare-build", metavar="SHA256",
                        help="Compare behavior on this other pinned implementation. Keep all other checks.")
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    if args.checkout:
        # Earlier checkouts have the environment but no study loader. Audit here
        # before re-executing this file with only the pinned runtime on the path.
        from benchmarks.compare_results import load
        load(args.archive)
        root = args.checkout.resolve()
        cmd = [sys.executable, "-B", str(Path(__file__).resolve()), str(args.archive.resolve()),
               "--arm", args.arm, "--jobs", str(args.jobs)]
        for name in args.task or ():
            cmd.extend(["--task", name])
        if args.pi_client:
            cmd.append("--pi-client")
        if args.compare_build is not None:
            cmd.extend(["--compare-build", args.compare_build])
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(root), str(root / "src")]))
        return subprocess.run(cmd, cwd=root, env=env).returncode
    header, *records = map(json.loads, gzip.decompress(args.archive.read_bytes()).splitlines())
    # The original replay checkouts predate named releases.
    splits = header["splits"] if "challenge" in header["splits"] else ()
    if header["release"] != release(*splits) or header["records_hash"] != digest(records):
        raise ValueError("Changed curriculum or archive")
    implementation = header["implementations"][args.arm]
    label = "exact RL replays"
    if args.compare_build is not None:
        if args.compare_build != _implementation():
            parser.error("The implementation in this checkout does not match --compare-build")
        print(f"Recorded build {implementation}, comparison build {args.compare_build}", flush=True)
        implementation = args.compare_build
        label = "matching RL replays on comparison build"
    tasks = {t.id: t for split in header["splits"] for t in select(split=split)}
    active = [p for p in records if p["before"]["status"] != "error" and p["after"]["status"] != "error"
              and (not args.task or p["id"] in args.task)]
    if not active or (args.task and len(args.task) != len(active)):
        raise ValueError("No tasks or unknown task ID")

    def audit(pair):
        task = tasks[pair["id"]]
        key = "lean-project" if task.language == "lean" and not task.mathlib_only else task.language
        runtime = dict(header["runtimes"][key], implementation=implementation)
        try:
            return play(task, pair[args.arm], header["seed"], header["budget"], runtime,
                        pi_client=args.pi_client, environment=header.get("environments", {}).get(args.arm, "emend"))
        except ValueError as exc:
            print(task.id, exc, flush=True)
            return None

    exact = client = errors = extra = interrupted = budget_passes = 0
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for n, result in enumerate(pool.map(audit, active), 1):
            if result == Replay():
                exact += 1
            elif result is not None and result.interrupted:
                interrupted += 1
                print(active[n-1]["id"], "review unavailable before dispatch, checked preceding calls and grade")
            elif result is not None and result.budget_pass:
                budget_passes += 1
                print(active[n-1]["id"], active[n-1][args.arm]["status"], "passing final file, zero Pi credit")
            elif result is not None:
                client += 1
                errors += result.preflight
                extra += result.extra
            if n % 50 == 0:
                print(f"{args.arm}: checked {n}/{len(active)}", flush=True)
    print(f"{args.arm}: {exact}/{len(active)} {label}")
    if client:
        print(f"{client} additional episodes reproduced with {errors} verified Pi preflight errors "
              f"and {extra} post-terminal MCP replies")
    if interrupted:
        print(f"{interrupted} interrupted episodes checked only through the last dispatched action")
    if budget_passes:
        print(f"Excluded {budget_passes} passing file(s) at Pi budget limits from exact replays")
    return int(exact + client + interrupted + budget_passes != len(active))


if __name__ == "__main__":
    raise SystemExit(main())
