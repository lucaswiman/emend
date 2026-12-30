"""Generate positive and negative integration traces, then replay in new MCP workers."""
import argparse
from pathlib import Path

from .curriculum import digest, select
from .public_data import canonical, read_rows
from .rl import EmendEnv, replay


def examples(language):
    """Fixed actions on training tasks. No hosted model, test tasks or private test inputs."""
    if language == "lean":
        row = read_rows("workbook")[0]
        task_id = "lean/workbook/" + row["id"]
        yield task_id, "emend", [
            ("goals", {}),
            ("signatures", {"names": ["sq_nonneg"]}),
            ("prove", {"proof": "by sorry"}),
            ("prove", {"proof": row["proof"]}),
        ], (1, True, False)
        yield task_id, "raw", [("lookup", {"query": "sq_nonneg"}),
                               ("prove", {"proof": "by sorry"})], (0, False, True)
        return

    yield language + "/migration/tag_8", "emend", [
        ("read", {}),
        ("matches", {"pattern": "tag($A)"}),
        ("edit", {"old": "tag(", "new": "missing(", "all_matches": True}),
        ("undo", {}),
        ("rewrite", {"pattern": "tag($A)", "replacement": "tag_with($A, 3)"}),
        ("finish", {}),
    ], (1, True, False)
    broken = {"python": "print(__file__)", "rust": 'fn main() { let _: i32 = "bad"; }',
              "typescript": 'const bad: number = "bad";'}
    task = select(language=language, suite="rlvr")[0]
    yield task.id, "raw", [("rewrite", {}), ("write", {"source": broken[language]})], (0, False, True)


def check(language, directory):
    for task_id, arm, actions, expected in examples(language):
        with EmendEnv(language=language, arm=arm, seed=13, max_calls=len(actions)) as env:
            env.reset(options={"id": task_id})
            for name, args in actions:
                obs, reward, done, cut, _ = env.step({"name": name, "arguments": args})
                if obs["error"] != (arm == "raw" and name == "rewrite"):
                    raise ValueError(f"{task_id} unexpected tool status: {obs}")
            if (reward, done, cut) != expected:
                raise ValueError(f"{task_id} unexpected terminal state: {reward}, {done}, {cut}")
            trace = env.trace()
        path = directory / f"{language}-{arm}.json"
        path.write_text(canonical(trace) + "\n")
        replay(trace)
        print(task_id, arm, reward, digest(trace), flush=True)


def main():
    languages = ("python", "rust", "typescript", "lean")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--language", nargs="+", choices=languages, default=languages)
    args = parser.parse_args()
    args.out.mkdir(mode=0o700, parents=True, exist_ok=False)
    for language in args.language:
        check(language, args.out)


if __name__ == "__main__":
    main()
