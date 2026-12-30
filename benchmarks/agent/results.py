"""Recompute the published paired results, optionally regrading submissions offline."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from statistics import median

from .curriculum import digest, index_for, select
from .public_data import canonical
from .run import grade, sha, system
from .score import efficiency, load_block, paired, prefix


RESULTS = Path(__file__).with_name("results")
STUDIES = json.loads((RESULTS / "studies.json").read_bytes())


def export(root, output):
    """Keep counts, resource use and submitted code, including proof attempts on unsolved tasks."""
    output.mkdir(exist_ok=False, parents=True)
    for name, (suite, revision, replacements) in STUDIES.items():
        dirs = [root / location for location in [name, *replacements]]
        active, excluded = load_block(dirs)
        manifests = [json.loads((directory / "manifest.json").read_bytes()) for directory in dirs]
        manifest = manifests[0]
        metadata = {k: manifest[k] for k in ("budget", "seed", "model", "thinking", "index_sha256")}
        metadata["budget"].setdefault("attempts", 4)
        metadata.update(suite=suite, revision=revision, language=active[0]["language"],
                        jobs=[m["jobs"] for m in manifests])
        if "runtime" in manifest:
            metadata.update(runtime=manifest["runtime"], release=manifest["release"])
        else:
            metadata["code"] = digest(manifest["code"])
        tasks = {t.name: t for t in select(split="test", language=metadata["language"], suite=suite)}
        index = index_for(next(iter(tasks.values())))
        if index:
            # The early protocols hashed the JSON string of the catalog.
            fingerprint = (sha256(index.read_bytes()).hexdigest() if "runtime" in manifest
                           else sha(index.read_text()))
            if fingerprint != metadata["index_sha256"]:
                raise ValueError(f"Unexpected signature catalog for {name}")
        records = []
        for group, rows in (("scored", active), ("excluded", excluded)):
            for r in rows:
                task = tasks[r["task"]]
                if (sha(task.files) != r["start"] or sha([task.prompt, task.tests]) != r["task_hash"]
                        or system(task, metadata["budget"], presentation="read") != r["system"]):
                    raise ValueError(f"Task or prompt drift for {task.id}")
                tally = Counter(c["tool"].removeprefix("mcp__emend__") for c in r["calls"])
                submission = r.get("proof")
                if task.language == "lean" and group == "scored":
                    accepted = [(i, c["args"]["proof"]) for i, c in enumerate(r["calls"], 1)
                                if c["tool"] == "mcp__emend__prove" and c.get("result") == "VERIFIED"
                                and c.get("error") is False]
                    if next(iter(accepted), (None, None)) != (r.get("first_success"), submission):
                        raise ValueError(f"Unmatched proof record for {task.id}")
                if task.language != "lean" and "files" in r:
                    submission = r["files"][json.loads(task.tests)["file"]]
                record = {k: r[k] for k in ("task", "arm", "verified", "status", "turns", "input",
                                             "cache_read", "output", "seconds")}
                record.update(session=digest(r["session"]), tools=dict(tally),
                              first_success=r.get("first_success"), submission=submission,
                              warnings=len(r.get("warnings", [])), group=group)
                # A schema or execution error is distinct from a Lean rejection.
                # Save any proposed term so its effect on first success is auditable.
                failures = []
                for i, call in enumerate(r["calls"], 1):
                    if call.get("error"):
                        tool = call["tool"].removeprefix("mcp__emend__")
                        failure = dict(call=i, tool=tool, ms=call.get("ms"))
                        if tool == "prove" and "proof" in call["args"]:
                            failure["proof"] = call["args"]["proof"]
                        failures.append(failure)
                if failures:
                    record["tool_errors"] = failures
                if task.language == "lean" and group == "scored" and not r["verified"]:
                    record["rejected"] = [
                        c["args"]["proof"] for c in r["calls"]
                        if c["tool"] == "mcp__emend__prove" and c.get("error") is False
                        and c["result"].startswith("Rejected")
                    ]
                records.append(record)
        metadata.update(rows_sha256=digest(records))
        with (output / (name + ".jsonl")).open("x") as f:
            for obj in [metadata, *records]:
                print(canonical(obj), file=f)


def blocks(directory=RESULTS):
    """Validate the archive, including session uniqueness across blocks and exclusions."""
    seen = set()
    paths = sorted(directory.glob("*.jsonl"))
    if {p.stem for p in paths} != set(STUDIES):
        raise ValueError("Missing or unexpected study in the results archive")
    for path in paths:
        header, *records = map(json.loads, path.read_bytes().splitlines())
        suite, revision, replacements = STUDIES[path.stem]
        if (header["revision"] != revision or header["suite"] != suite
                or len(header["jobs"]) != len(replacements) + 1):
            raise ValueError(f"Study definition changed in {path.name}")
        if digest(records) != header["rows_sha256"]:
            raise ValueError(f"Changed results in {path.name}")
        tasks = {t.name: t for t in select(split="test", language=header["language"], suite=header["suite"])}
        active = []
        for row in records:
            if not row["session"] or row["session"] in seen:
                raise ValueError("Repeated session")
            seen.add(row["session"])
            if row["group"] == "excluded":
                continue
            if row["group"] != "scored":
                raise ValueError("Unknown record group")
            task = tasks[row["task"]]
            active.append(dict(row, budget=header["budget"], family=task.family, language=task.language))
        expected = Counter((task, arm) for task in tasks for arm in ("raw", "emend"))
        if Counter((r["task"], r["arm"]) for r in active) != expected:
            raise ValueError(f"Incomplete coverage for {path.name}")
        yield path.stem, header, tasks, active


def summary(rows):
    lean = rows[0]["language"] == "lean"
    result: dict = {"completion": paired(rows)}
    tokens = {arm: {r["task"]: r["output"] for r in rows if r["verified"] and r["arm"] == arm}
              for arm in ("raw", "emend")}
    both = tokens["raw"].keys() & tokens["emend"].keys()
    if both:
        result["paired_token_saving"] = median(tokens["raw"][k] - tokens["emend"][k] for k in both)
    if lean:
        result["saved"] = efficiency(rows)
        result["rejected_on_unsolved"] = sum(len(r.get("rejected", [])) for r in rows)
        if rows[0]["budget"]["max_calls"] == 9:
            result["pilot"] = prefix(rows, 4)
    for arm in ("raw", "emend"):
        data = [r for r in rows if r["arm"] == arm]
        result[arm] = dict(calls=median(sum(r["tools"].values()) for r in data),
                           tool_errors=sum(len(r.get("tool_errors", [])) for r in data),
                           input=median(r["input"] for r in data),
                           cache_read=median(r["cache_read"] for r in data),
                           tokens=median(r["output"] for r in data),
                           seconds=median(r["seconds"] for r in data),
                           voluntary_failures=sum(r["status"] == "ok" and not r["verified"] for r in data),
                           warned=sum(r["warnings"] > 0 for r in data),
                           assisted=sum(bool(r["tools"].get("goals" if lean else "rewrite")) for r in data))
        if lean:
            result[arm]["lookups"] = sum(r["tools"].get("lookup", 0) for r in data)
            result[arm]["used_lookup"] = sum(bool(r["tools"].get("lookup")) for r in data)
    return result


def regrade(task, row):
    files = task.files.copy()
    proof = row["submission"]
    if task.language != "lean":
        files[json.loads(task.tests)["file"]] = proof
        proof = None
    audit = grade(task, row["arm"], files, proof, index_for(task), row["budget"])
    if audit["verified"] != row["verified"]:
        raise ValueError(f"Grade changed for {task.id} {row['arm']}: {audit}")
    for i, candidate in enumerate(row.get("rejected", []), 1):
        audit = grade(task, row["arm"], files, candidate, index_for(task), row["budget"])
        if audit["verified"]:
            raise ValueError(f"Plain Lean accepted rejected proof {i} for {task.id} {row['arm']}")
    for error in row.get("tool_errors", []):
        if "proof" in error:
            audit = grade(task, row["arm"], files, error["proof"], index_for(task), row["budget"])
            if audit["verified"]:
                raise ValueError(f"Plain Lean accepted a proof after a tool error for {task.id} {row['arm']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", type=Path, help="Original directories, only for regenerating this archive")
    parser.add_argument("--directory", type=Path, default=RESULTS)
    parser.add_argument("--regrade", action="store_true", help="Run offline compilers on every submission")
    parser.add_argument("--jobs", type=int, default=2)
    args = parser.parse_args()
    if args.export:
        export(args.export, args.directory)
    for name, header, tasks, rows in blocks(args.directory):
        print(name, canonical(summary(rows)), flush=True)
        if header["suite"] == "editing":
            for kind in ("migration", "repair"):
                subset = [r for r in rows if bool(json.loads(tasks[r["task"]].tests)["endpoint"])
                          == (kind == "migration")]
                print(kind, canonical(summary(subset)), flush=True)
        if args.regrade:
            with ThreadPoolExecutor(args.jobs) as pool:
                list(pool.map(lambda r: regrade(tasks[r["task"]], r), rows))
            print(name, len(rows), "outcomes checked", flush=True)


if __name__ == "__main__":
    main()
