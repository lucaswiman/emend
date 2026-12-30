"""Retrieve signatures from the local Lean environment, without any proof text."""
from __future__ import annotations

from collections import Counter, defaultdict
from heapq import nsmallest
import json
from math import log, sqrt
from pathlib import Path
import subprocess

import msgspec

from .verification import lean_command


def simple_name(name: str) -> bool:
    """A qualified identifier suitable for the restricted #check interface."""
    return len(name) < 200 and all(part.replace("'", "_").isidentifier() for part in name.split("."))


def library_index(source: Path) -> dict[str, str]:
    """Lazily index the names and type constants of transitively imported theorems."""
    tool = Path(__file__).with_name("Premises.lean")
    command, root = lean_command(source, "--run", str(tool), "--library")
    # A lookup may still need a second compiler invocation for exact types.
    result = subprocess.run(command, cwd=root, input=source.read_bytes(), capture_output=True, timeout=40)
    if result.returncode:
        raise ValueError((result.stderr or result.stdout).decode(errors="replace")[-800:])
    index = {}
    for row in result.stdout.split(b"\n"):
        if row:
            name, constants = msgspec.json.decode(row)
            if simple_name(name):
                index[name] = " ".join([name, *constants]).casefold()
    return index


def related_names(index: dict[str, str], focus: dict, limit: int) -> list[str]:
    """Suggest theorems whose types share distinctive constants with this goal.

    Match on the compiler's qualified names, never the text of a proof. Weight
    by inverse document frequency so that shared logical connectives carry
    little weight. Prefer lemmas that connect hypotheses to the target. Give
    different combinations of concepts a chance before repeating one.
    """
    target = {name.casefold() for name in focus["target"]}
    keys = target | {name.casefold() for name in focus["context"]}
    counts: Counter[str] = Counter()
    matches = []
    for name, text in index.items():
        # The first word is the declaration's own name.
        constants = text.split()[1:]
        shared = keys.intersection(constants)
        if shared:
            counts.update(shared)
            matches.append((name, sorted(shared), len(constants)))

    # A ubiquitous constant such as Eq should never qualify a theorem by
    # itself. Allow singletons even in a very small import closure.
    weights = {k: (1 + log(len(index) / count)) ** 2
               for k, count in counts.items() if count <= max(1, len(index) // 20)}
    buckets = defaultdict(list)
    for name, shared, size in matches:
        terms = tuple(k for k in shared if k in weights)
        if terms:
            buckets[terms].append((size, len(name), name))

    def candidates():
        for terms, rows in buckets.items():
            overlap = target.intersection(terms)
            boost = 2 if 0 < len(overlap) < len(terms) else 1
            score = boost * sum(weights[k] for k in terms)
            for i, (size, length, name) in enumerate(nsmallest(limit, rows)):
                yield -score / ((1 + i) * sqrt(3 + size)), length, name

    return [name for _, _, name in nsmallest(limit, candidates())]


def nearby_names(index: dict[str, str], missing: str, limit=3) -> list[str]:
    """Check common namespace, separator and word-order mistakes against real imports."""
    def parts(name):
        return tuple(filter(None, name.casefold().replace(".", "_").split("_")))

    words = parts(missing)
    wanted = set(words)
    compact = "".join(words)

    def matches():
        for name in index:
            if name == missing:
                continue
            terms = parts(name)
            exact = "".join(terms) == compact
            shared = len(wanted.intersection(terms))
            if exact or (shared >= 2 and shared * 2 >= len(wanted)):
                yield not exact, -shared, len(terms), len(name), name

    return [row[-1] for row in nsmallest(limit, matches())]


def search_library(index: dict[str, str], words: tuple[str, ...], limit=6) -> tuple[list[str], int]:
    """Best-covered terms first, then prefer whole name segments to substrings.

    Index values include the case-folded name and signature or type constants.
    Only multi-concept queries can fall back to fewer than all the terms.
    """
    def compact(text):
        return text.replace("_", "").replace(".", "")

    phrase = compact("".join(words))
    alternative = len(words) == 1 and phrase and phrase != words[0]
    best = (len(words) + 1) // 2
    # "preimage" alone is not a match for both "image" and "preimage".
    nested = {word: [other for other in words if word != other and word in other]
              for word in words}

    def matches(word, text):
        for other in nested[word]:
            text = text.replace(other, " ")
        return word in text

    hits = []
    for name, text in index.items():
        score = sum(matches(word, text) for word in words)
        if alternative and score == 0 and phrase in compact(name.casefold()):
            score = 1
        if score < best:
            continue
        if score > best:
            best = score
            hits.clear()
        hits.append(name)

    def rank(name):
        folded = name.casefold()
        segments = folded.replace(".", "_").split("_")
        return (compact(folded) != phrase, -sum(word in segments for word in words),
                -sum(matches(word, folded) for word in words), len(index[name]), len(name), name)

    return nsmallest(limit, hits, key=rank), best if hits else 0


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


def _instances(items, carriers, arrows):
    """Ground indexed predicates on the local types and maps in the goal."""
    for rule in items:
        if rule.get("unary") and rule["needs"]:
            for carrier in sorted(carriers):
                needs = [(name, carrier) for name in rule["needs"]]
                yield (rule["head"], carrier), needs, dict(rule, carrier=carrier)
        elif transfer := rule.get("transfer"):
            slots = transfer["needs"]
            if len(slots) != len(rule["needs"]):
                continue
            reverse = any(3 in positions for positions in slots)
            for f, (x, y) in arrows.items():
                others = [g for g, ends in arrows.items() if ends == (y, x)] if reverse else [None]
                for g in others:
                    bindings = [x, y, f, g]
                    target = bindings[transfer["target"]]
                    needs = [(name, *(bindings[i] for i in args))
                             for name, args in zip(rule["needs"], slots)]
                    step = dict(rule, carrier=target, maps=[f, g] if reverse else [f])
                    yield (rule["head"], target), needs, step


def plan(items: list[dict], goal: dict) -> list[dict]:
    """Find a short chain of implications or a contradiction.

    Distinguish P X from P Y and match relation arguments in order. Only
    the compiler can confirm unification, coercions and instance synthesis.
    """
    paths = {}
    forbidden = set()
    arrows = {}
    for name, ty in goal["hypotheses"].items():
        words = ty.split()
        if len(words) == 3 and words[1] == "→" and words[0].isidentifier() and words[2].isidentifier():
            arrows[name] = (words[0], words[2])
        elif len(words) == 3 and not ty.startswith("¬") and all(w.isidentifier() for w in words[1:]):
            paths[(_head(ty), *words[1:])] = []
        if atom := _atom(ty):
            head, carrier, negative = atom
            if negative:
                forbidden.add((head, carrier))
            else:
                paths[head, carrier] = []
    targets = forbidden
    if target := _atom(goal["goal"]):
        head, carrier, negative = target
        if negative:
            paths[head, carrier] = []
        else:
            targets = {(head, carrier)}
    elif goal["goal"] != "False":
        return []

    carriers = {subject for _, subject in targets}
    carriers.update(subject for ends in arrows.values() for subject in ends)
    rules = list(_instances(items, carriers, arrows))

    def score(path):
        return len(path), sum(r.get("explicit", 0) for r in path), sum(len(r["type"]) for r in path)

    for _ in range(10):
        changed = False
        for conclusion, needs, rule in rules:
            if not all(need in paths for need in needs):
                continue
            via = {(r["head"], r["carrier"]): r for need in needs for r in paths[need]}
            path = [*via.values(), rule]
            if len(path) <= 10 and (conclusion not in paths or score(path) < score(paths[conclusion])):
                paths[conclusion] = path
                changed = True
        if not changed:
            break
    choices = [paths[k] for k in sorted(targets) if paths.get(k)]
    return min(choices, key=score, default=[])


def joint_plan(items: list[dict], goals: list[dict]) -> list[dict]:
    """Share derivations between goals in the same local context."""
    if not goals or any(g["hypotheses"] != goals[0]["hypotheses"] for g in goals[1:]):
        return []
    steps = {}
    for goal in goals:
        path = plan(items, goal)
        if not path:
            return []
        for item in path:
            steps.setdefault((item["head"], item["carrier"]), item)
    return list(steps.values())


def relevant(items: list[dict], goals: list[dict], limit=8) -> list[dict]:
    """Rank premises by short paths from hypothesis heads to goal heads.

    Ignore type arguments for recall. Lean checks the actual instantiations.
    Include alternatives since two types with the same head need not unify.
    """
    by_head: defaultdict[str, list[dict]] = defaultdict(list)
    for item in items:
        if item["head"]:
            by_head[item["head"]].append(item)
    result: dict[str, dict] = {}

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
