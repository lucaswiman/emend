"""Replay compact action archives against a pinned checkout, without model calls."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
import os
from pathlib import Path
import subprocess
import sys

from benchmarks.agent.curriculum import digest, release, select
from benchmarks.agent.rl import EmendEnv


def pi_field_error(event, schema):
    """Reconstruct Pi 1.12's missing/unknown-field rejection before MCP dispatch."""
    args = event["arguments"]
    if not event["error"] or not isinstance(args, dict):
        return False
    problems = [f"  - {k}: missing" for k in schema.get("required", ()) if k not in args]
    if schema.get("additionalProperties") is False:
        problems.extend(f"  - {k}: unknown field" for k in args if k not in schema["properties"])
    if not problems:
        return False
    text = (f'Validation failed for tool "mcp__emend__{event["name"]}":\n'
            + "\n".join(problems) + "\n\nReceived arguments:\n"
            + json.dumps(args, ensure_ascii=False, indent=2))
    return digest(text) == event["feedback"]


def play(task, row, seed, budget, runtime, *, pi_client=False, environment="emend"):
    """No model calls. Pi's final text is the RL finish action."""
    done = cut = False
    preflight = 0
    with EmendEnv(language=task.language, suite=task.suite, split=task.split, arm=environment, seed=seed,
                  max_calls=budget["max_calls"], attempts=budget["attempts"]) as env:
        initial, _ = env.reset(options={"id": task.id})
        schemas = {t["name"]: t["inputSchema"] for t in initial["tools"]} if pi_client else {}
        if env._record["runtime"] != runtime:
            raise ValueError("runtime mismatch")
        for i, event in enumerate(row["actions"], 1):
            if done or cut:
                raise ValueError(f"call {i} after termination")
            obs, reward, done, cut, _ = env.step(dict(name=event["name"], arguments=event["arguments"]))
            if obs["error"] != event["error"] or digest(obs["result"]) != event["feedback"]:
                if obs["error"] and event["name"] in schemas and pi_field_error(event, schemas[event["name"]]):
                    preflight += 1
                    continue
                raise ValueError(f"different feedback at call {i} ({event['name']})")
        if not (done or cut):
            _, reward, *_ = env.step({"name": "finish"})
        files, proof = task.files.copy(), row["submission"]
        if task.language != "lean":
            files[json.loads(task.tests)["file"]] = proof
            proof = None
        if env.trace()["submission"] != digest([files, proof]) or reward != float(row["verified"]):
            raise ValueError("different final submission or reward")
    return preflight


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--arm", choices=["before", "after"], required=True)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--task", action="append", help="Only these task IDs")
    parser.add_argument("--pi-client", action="store_true",
                        help="Also verify Pi pre-dispatch errors, reporting those episodes separately")
    parser.add_argument("--checkout", type=Path, help="Checkout with the matching native extension in src/emend")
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
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(root), str(root / "src")]))
        return subprocess.run(cmd, cwd=root, env=env).returncode
    header, *records = map(json.loads, gzip.decompress(args.archive.read_bytes()).splitlines())
    if header["release"] != release() or header["records_hash"] != digest(records):
        raise ValueError("Changed curriculum or archive")
    tasks = {t.id: t for split in header["splits"] for t in select(split=split)}
    active = [p for p in records if p["before"]["status"] != "error" and p["after"]["status"] != "error"
              and (not args.task or p["id"] in args.task)]
    if not active or (args.task and len(args.task) != len(active)):
        raise ValueError("No tasks or unknown task ID")

    def audit(pair):
        task = tasks[pair["id"]]
        key = "lean-project" if task.language == "lean" and not task.mathlib_only else task.language
        runtime = dict(header["runtimes"][key], implementation=header["implementations"][args.arm])
        try:
            return play(task, pair[args.arm], header["seed"], header["budget"], runtime,
                        pi_client=args.pi_client, environment=header.get("environments", {}).get(args.arm, "emend"))
        except ValueError as exc:
            print(task.id, exc, flush=True)
            return None

    exact = client = errors = 0
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for n, result in enumerate(pool.map(audit, active), 1):
            if result == 0:
                exact += 1
            elif result is not None:
                client += 1
                errors += result
            if n % 50 == 0:
                print(f"{args.arm}: checked {n}/{len(active)}", flush=True)
    print(f"{args.arm}: {exact}/{len(active)} exact RL replays")
    if client:
        print(f"{client} additional episodes reproduced with {errors} verified Pi preflight errors")
    return int(exact + client != len(active))


if __name__ == "__main__":
    raise SystemExit(main())
