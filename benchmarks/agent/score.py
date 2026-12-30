"""Paired exact tests. Never pool retries, prototypes, or mismatched tasks."""
import argparse
import json
from collections import Counter, defaultdict
from fractions import Fraction
from math import comb
from pathlib import Path
import random


def paired(rows, control="raw", treatment="emend"):
    sessions = set()
    pairs = defaultdict(dict)
    families = defaultdict(list)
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
    wins = losses = both = 0
    for key, pair in pairs.items():
        if set(pair) != {control, treatment}:
            raise ValueError(f"Missing counterpart for {key}")
        a, b = pair[control], pair[treatment]
        if any(a.get(k) != b.get(k) for k in ("model", "thinking", "family", "start", "budget", "split", "task_hash")):
            raise ValueError(f"Unmatched pair for {key}")
        x, y = a["verified"], b["verified"]
        wins += y and not x
        losses += x and not y
        both += x and y
        families[a["family"]].append(int(y) - int(x))
    n = wins + losses
    p = 2 * sum(comb(n, k) for k in range(min(wins, losses) + 1)) / (2**n)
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
    return {"tasks": len(pairs), "families": len(families),
            control: losses + both, treatment: wins + both, "both": both,
            "wins": wins, "losses": losses, "p": min(1., p),
            "family_p": extreme / (2**len(exact)),
            "family_gain": round(sum(means) / len(means), 4),
            "family_ci95": [round(draws[i], 4) for i in (249, 9749)]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--control", default="raw")
    parser.add_argument("--treatment", default="emend")
    args = parser.parse_args()
    data = [json.loads(p.read_text()) for p in sorted(args.directory.glob("*/result.json"))]
    for lang in sorted({r["language"] for r in data}):
        print(lang, paired([r for r in data if r["language"] == lang], args.control, args.treatment))
