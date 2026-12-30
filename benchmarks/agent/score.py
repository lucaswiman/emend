"""Paired exact tests. Never pool retries, prototypes, or mismatched tasks."""
import argparse
import json
from collections import Counter, defaultdict
from fractions import Fraction
from math import comb
from pathlib import Path
import random


MATCH = ("model", "thinking", "family", "start", "budget", "split", "task_hash",
         "language", "system")


def load_block(directories, control="raw", treatment="emend"):
    """Validate the schedule and allow only whole, failed-infrastructure pairs to be superseded."""
    pairs = {}
    sessions = set()
    excluded = []
    protocol = None
    for number, directory in enumerate(directories):
        manifest = json.loads((directory / "manifest.json").read_text())
        fixed = ("model", "thinking", "budget", "code", "index_sha256", "seed",
                 "runtime", "release", "suite")
        settings = {k: manifest.get(k) for k in fixed}
        if "runtime" in manifest:
            settings["jobs"] = manifest["jobs"]
        if protocol is not None and protocol != settings:
            raise ValueError("Replacement changed the evaluation protocol")
        protocol = settings
        records = [json.loads(p.read_text()) for p in sorted(directory.glob("*/result.json"))]
        if (not records or Counter((r["task"], r["arm"]) for r in records)
                != Counter(map(tuple, manifest["schedule"]))):
            raise ValueError(f"Results do not match the schedule in {directory}")
        incoming = defaultdict(dict)
        for row in records:
            for key in ("model", "thinking", "budget"):
                if key in manifest and row.get(key) != manifest[key] and row["status"] != "error":
                    raise ValueError(f"Unexpected {key} in {directory}")
            task, arm = row["task"], row["arm"]
            session = row.get("session")
            if (session and session in sessions) or arm in incoming[task]:
                raise ValueError("Repeated session or task")
            if session:
                sessions.add(session)
            incoming[task][arm] = row
        for name, pair in incoming.items():
            if set(pair) != {control, treatment}:
                raise ValueError(f"Incomplete pair for {name}")
            if number:
                old = pairs.get(name, {})
                if not any(r["status"] == "error" for r in old.values()):
                    raise ValueError(f"No infrastructure failure for {name}")
                if any(row.get(k) != old[arm].get(k)
                       for arm, row in pair.items() for k in MATCH if k != "model"):
                    raise ValueError(f"Replacement changed the task for {name}")
                excluded.extend(old.values())
            pairs[name] = pair
    data = [r for pair in pairs.values() for r in pair.values()]
    if any(r["status"] == "error" for r in data):
        raise ValueError("Unresolved infrastructure failure. Replace the full pair.")
    _matched(data, control, treatment)
    return data, excluded


def _matched(rows, control, treatment):
    sessions = set()
    pairs = defaultdict(dict)
    for r in rows:
        if r["arm"] not in {control, treatment}:
            raise ValueError("Unexpected arm")
        if not r["session"] or r["session"] in sessions or r["arm"] in pairs[r["task"]]:
            raise ValueError("Repeated session or task. Score repetitions separately.")
        if r["status"] not in {"ok", "call_limit", "timeout", "output_limit"}:
            raise ValueError(f"Unresolved infrastructure error: {r['task']}")
        sessions.add(r["session"])
        pairs[r["task"]][r["arm"]] = r
    if not pairs:
        raise ValueError("No results")
    matched = []
    for key, pair in pairs.items():
        if set(pair) != {control, treatment}:
            raise ValueError(f"Missing counterpart for {key}")
        a, b = pair[control], pair[treatment]
        if any(a.get(k) != b.get(k) for k in MATCH):
            raise ValueError(f"Unmatched pair for {key}")
        matched.append((a, b))
    return matched


def _proof_cost(row):
    cap = row["budget"]["max_calls"]
    if not row["verified"]:
        return cap + 1
    first = row["first_success"]
    if type(first) is not int or not 1 <= first <= cap:
        raise ValueError("Missing or out-of-range first success")
    return first


def prefix(rows, calls, control="raw", treatment="emend"):
    """Score independently verified Lean successes within a fixed prefix of each session."""
    if type(calls) is not int or calls < 1 or any(
            r["language"] != "lean" or calls > r["budget"]["max_calls"] for r in rows):
        raise ValueError("Choose a Lean proof cutoff within the original call budget")
    return paired([dict(r, verified=_proof_cost(r) <= calls) for r in rows], control, treatment)


def paired(rows, control="raw", treatment="emend"):
    families = defaultdict(list)
    wins = losses = both = 0
    for a, b in _matched(rows, control, treatment):
        x, y = a["verified"], b["verified"]
        wins += y and not x
        losses += x and not y
        both += x and y
        families[a["family"]].append(int(y) - int(x))
    n = wins + losses
    p = 2 * sum(comb(n, k) for k in range(min(wins, losses) + 1)) / (2**n)
    return {"tasks": sum(map(len, families.values())), "families": len(families),
            control: losses + both, treatment: wins + both, "both": both,
            "wins": wins, "losses": losses, "p": min(1., p), **_clustered(families)}


def efficiency(rows, control="raw", treatment="emend"):
    """Restricted calls saved. Equivalent to summing the success-rate difference over all prefixes."""
    families = defaultdict(list)
    for a, b in _matched(rows, control, treatment):
        families[a["family"]].append(_proof_cost(a) - _proof_cost(b))
    return _clustered(families)


def _clustered(families):
    rng = random.Random(301)
    # Swap the two arms for whole families. A pair of similar theorems is
    # not two independent votes just because they have different task IDs.
    exact = [Fraction(sum(xs), len(xs)) for xs in families.values()]
    counts = Counter({Fraction(0): 1})
    for gain in exact:
        shifted = Counter()
        for value, count in counts.items():
            shifted[value + gain] += count
            shifted[value - gain] += count
        counts = shifted
    extreme = sum(c for value, c in counts.items() if abs(value) >= abs(sum(exact)))
    means = list(map(float, exact))
    draws = sorted(sum(rng.choices(means, k=len(means))) / len(means) for _ in range(10000))
    return {"family_p": extreme / (2**len(exact)),
            "family_gain": round(sum(means) / len(means), 4),
            "family_ci95": [round(draws[i], 4) for i in (249, 9749)]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directories", nargs="+", type=Path, help="Main block followed by replacement pairs")
    parser.add_argument("--control", default="raw")
    parser.add_argument("--treatment", default="emend")
    parser.add_argument("--prefix", type=int, help="Also score a Lean call cutoff, e.g. 4 for the pilot")
    args = parser.parse_args()
    data, excluded = load_block(args.directories, args.control, args.treatment)
    if excluded:
        print("Replaced infrastructure pairs", sorted({r["task"] for r in excluded}))
    for lang in sorted({r["language"] for r in data}):
        rows = [r for r in data if r["language"] == lang]
        print(lang, paired(rows, args.control, args.treatment))
        if lang == "lean":
            if args.prefix is not None:
                print(f"Within {args.prefix} calls", prefix(rows, args.prefix, args.control, args.treatment))
            print("Restricted calls saved", efficiency(rows, args.control, args.treatment))
