"""Retrieve signatures from the local Lean environment, without any proof text."""
from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path
import subprocess


def signatures(modules: list[str], *, lake: bool = True, cwd=None) -> list[dict]:
    """Read compiled declarations only. Run on trusted Lean projects."""
    tool = Path(__file__).with_name("Premises.lean")
    cmd = (["lake", "env"] if lake else []) + ["lean", "--run", str(tool), *modules]
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, timeout=180)
    if result.returncode:
        raise ValueError((result.stderr or result.stdout).decode(errors="replace")[-1500:])
    return [json.loads(row) for row in result.stdout.split(b"\n") if row.strip()]


def _head(text):
    # Compiler-pretty-printed types only. This is a ranking hint, not unification.
    return text.partition(" ")[0].rsplit(".", 1)[-1]


def _atom(text):
    """An inexpensive key for simple pretty-printed propositions in a goal."""
    negative = text.startswith("¬")
    words = text.removeprefix("¬").split()
    if len(words) != 2 or not words[1].isidentifier():
        return None
    return (_head(words[0]), words[1], negative)


def plan(items: list[dict], goal: dict) -> list[dict]:
    """Find a short chain of single-carrier implications or a contradiction.

    The Lean index marks rules that apply to one arbitrary type. Compute
    reachable predicates for each local type separately. Share common steps
    across prerequisites. This is a retrieval heuristic, not a proof search
    tactic. It does not know about all typeclass instances or definitional
    equalities.
    """
    available = defaultdict(set)
    forbidden = set()
    for ty in goal["hypotheses"].values():
        if atom := _atom(ty):
            head, carrier, negative = atom
            if negative:
                forbidden.add((head, carrier))
            else:
                available[carrier].add(head)
    targets = forbidden
    if target := _atom(goal["goal"]):
        head, carrier, negative = target
        if negative:
            available[carrier].add(head)
        else:
            targets = {(head, carrier)}
    elif goal["goal"] != "False":
        return []

    rules = [r for r in items if r.get("unary") and r["needs"]]

    def score(path):
        return len(path), sum(r.get("explicit", 0) for r in path), sum(len(r["type"]) for r in path)

    choices = []
    for target_head, carrier in sorted(targets):
        paths = {head: [] for head in available[carrier]}
        for _ in range(10):
            changed = False
            for rule in rules:
                head = rule["head"]
                if not all(need in paths for need in rule["needs"]):
                    continue
                via = {r["name"]: r for need in rule["needs"] for r in paths[need]}
                path = [*via.values(), rule]
                if len(path) <= 10 and (head not in paths or score(path) < score(paths[head])):
                    paths[head] = path
                    changed = True
            if not changed:
                break
        if paths.get(target_head):
            choices.append(paths[target_head])
    return min(choices, key=score, default=[])


def relevant(items: list[dict], goals: list[dict], limit=8) -> list[dict]:
    """Rank premises by short paths from hypothesis heads to goal heads.

    Ignore type arguments for recall. Lean checks the actual instantiations.
    Include alternatives since two types with the same head need not unify.
    """
    by_head = defaultdict(list)
    for item in items:
        if item["head"]:
            by_head[item["head"]].append(item)
    result = {}

    for goal in goals:
        known = {_head(t) for t in goal["hypotheses"].values()}
        target = _head(goal["goal"])
        costs = dict.fromkeys(known, 0)

        def cost(item):
            return 1 + 0.25 * item.get("explicit", 0) + sum(costs.get(dep, 10) for dep in item["needs"])

        for _ in range(4):
            updated = costs.copy()
            for head, choices in by_head.items():
                score = min(map(cost, choices))
                if score < costs.get(head, 10):
                    updated[head] = score
            costs = updated

        def expand(head, parents):
            if len(parents) == 4 or head in parents or (parents and head in known):
                return
            choices = sorted(by_head.get(head, ()), key=cost)
            for item in choices[:1 if parents else 3]:
                if item["name"] not in result:
                    result[item["name"]] = item
                    for need in item["needs"]:
                        expand(need, parents | {head})

        expand(target, set())
        for item in sorted(by_head.get(target, ()), key=cost):
            result.setdefault(item["name"], item)
    return list(result.values())[:limit]


def format_signatures(items: list[dict]) -> str:
    return "\n".join(f"{i['name']} : {' '.join(i['type'].split())}" for i in items)
