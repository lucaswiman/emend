"""Replay compact action archives with the exact recorded checkout on PYTHONPATH."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
from pathlib import Path

from benchmarks.agent.curriculum import digest, release, select
from benchmarks.agent.rl import EmendEnv


def play(task, row, seed, budget, runtime):
    """No model calls. Pi's final text is the RL finish action."""
    done = cut = False
    with EmendEnv(language=task.language, suite=task.suite, split=task.split, arm="emend", seed=seed,
                  max_calls=budget["max_calls"], attempts=budget["attempts"]) as env:
        env.reset(options={"id": task.id})
        if env._record["runtime"] != runtime:
            raise ValueError("runtime mismatch")
        for i, event in enumerate(row["actions"], 1):
            if done or cut:
                raise ValueError(f"call {i} after termination")
            obs, reward, done, cut, _ = env.step(dict(name=event["name"], arguments=event["arguments"]))
            if obs["error"] != event["error"] or digest(obs["result"]) != event["feedback"]:
                raise ValueError(f"different feedback at call {i} ({event['name']})")
        if not (done or cut):
            _, reward, *_ = env.step({"name": "finish"})
        files, proof = task.files.copy(), row["submission"]
        if task.language != "lean":
            files[json.loads(task.tests)["file"]] = proof
            proof = None
        if env.trace()["submission"] != digest([files, proof]) or reward != float(row["verified"]):
            raise ValueError("different final submission or reward")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--arm", choices=["before", "after"], required=True)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--task", action="append", help="Only these task IDs")
    args = parser.parse_args()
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
            play(task, pair[args.arm], header["seed"], header["budget"], runtime)
        except ValueError as exc:
            print(task.id, exc, flush=True)
            return False
        return True

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        successes = sum(pool.map(audit, active))
    print(f"{args.arm}: {successes}/{len(active)} exact replays")
    return int(successes != len(active))


if __name__ == "__main__":
    raise SystemExit(main())
