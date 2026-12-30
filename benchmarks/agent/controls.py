"""Check the program fixtures against old clients, broken starts and known solutions."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json

from .programs import programs, SUFFIX
from .run import grade


def validate(task):
    suite = json.loads(task.tests)
    name = suite["file"]

    def expect(case, files, expected, variant):
        result = grade(case, "raw", files, None, None)
        if result["verified"] != expected:
            raise ValueError(f"{case.language} {case.name} ({variant}): {result}")

    if solution := suite.get("solution"):
        expect(task, {**task.files, name: solution}, True, "reference")
    expect(task, task.files, False, "unchanged client or bug")
    if suite.get("old_api"):
        old = dict(suite, endpoint="", prelude=suite["old_api"])
        expect(replace(task, tests=json.dumps(old)), task.files, True, "old SDK")
    return task.id, bool(solution)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--language", nargs="+", default=list(SUFFIX), choices=SUFFIX)
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--dev", action="store_true")
    parser.add_argument("--training", action="store_true")
    args = parser.parse_args()
    from .training import code_training
    generate = code_training if args.training else programs
    tasks = [t for lang in args.language for t in generate(lang) if not args.dev or t.split == "dev"]
    with ThreadPoolExecutor(args.jobs) as pool:
        for task_id, positive in pool.map(validate, tasks):
            print(task_id, "reference and starter" if positive else "starter only", "ok", flush=True)
