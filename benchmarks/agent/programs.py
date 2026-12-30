"""Parallel, first-party SDK and algorithm exercises in three languages.

The templates here generate fixtures. No task names or solutions are sent to the
worker. Only the isolated controller handles the hidden inputs and oracle.
"""

from dataclasses import dataclass
import itertools
import json
from pathlib import Path

from .tasks import Task
from .program_worker import outside_bodies

SUFFIX = {"python": "py", "rust": "rs", "typescript": "ts"}


@dataclass(frozen=True)
class Migration:
    name: str
    brief: str
    old: str
    new: str
    replacement: str
    # Independent linear return contracts for the old and new SDKs.
    before: tuple[int, int, int]
    after: tuple[int, int, int]


MIGRATIONS = [
    Migration("dev_order", "send(topic, data) became publish(data, topic).",
              "send", "publish", "{b}, {a}", (13, 7, 0), (7, 13, 0)),
    Migration("swap", "Resolve routes via transfer(parcel, lane) instead of route(lane, parcel).",
              "route", "transfer", "{b}, {a}", (7, 11, 2), (11, 7, 2)),
    Migration("debit", "Replace debit(balance, fee) with adjust(balance, delta). Fees are subtracted.",
              "debit", "adjust", "{a}, -({b})", (1, -1, 0), (1, 1, 0)),
    Migration("retries", "Change retry(job, retries) to execute(attempts, job). Include the first attempt.",
              "retry", "execute", "({b}) + 1, {a}", (9, 5, 8), (5, 9, 3)),
    Migration("bounds", "Use segment(start, length) for window(start, exclusive_end). Length is signed.",
              "window", "segment", "{a}, ({b}) - ({a})", (9, 2, 5), (11, 2, 5)),
    Migration("units", "Replace listen(port, seconds) with poll(milliseconds, port).",
              "listen", "poll", "({b}) * 1000, {a}", (3, 2000, 0), (2, 3, 0)),
    Migration("capacity", "Use reserve(limit, used) in place of book(used, remaining).",
              "book", "reserve", "({a}) + ({b}), {a}", (8, 3, 0), (3, 5, 0)),
    Migration("origin", "Replace cell(row, column) with locate(x, y). Convert both one-based indices to zero-based, with x the column.",
              "cell", "locate", "({b}) - 1, ({a}) - 1", (19, 13, -32), (13, 19, 0)),
    Migration("rotate", "Migrate turn(angle, scale) to spin(scale, clockwise_angle). Reverse the sign convention for angle.",
              "turn", "spin", "{b}, -({a})", (-3, 4, 1), (4, 3, 1)),
    Migration("timeout", "Replace defer(start_ms, delay_s) with schedule(deadline_ms, start_ms), adding the delay in milliseconds.",
              "defer", "schedule", "({a}) + ({b}) * 1000, {a}", (10, 4000, 1), (4, 6, 1)),
    Migration("coordinates", "Migrate project(x, y) to diagonal(x_plus_y, x_minus_y). Preserve both signed components.",
              "project", "diagonal", "({a}) + ({b}), ({a}) - ({b})", (10, 4, 0), (7, 3, 0)),
    Migration("descending", "Use select(offset_from_last, size) for pick(size, zero_based_index). The final index maps to offset 0.",
              "pick", "select", "({a}) - 1 - ({b}), {a}", (12, -5, -5), (5, 7, 0)),
    Migration("width", "Replace slice_at(start, count) with span(last_inclusive, start). The last index is start plus count minus one.",
              "slice_at", "span", "({a}) + ({b}) - 1, {a}", (15, 8, -8), (8, 7, 0)),
]


def function(lang, name, params, expr):
    if lang == "python":
        return f"def {name}({', '.join(params)}):\n    return {expr}\n"
    if lang == "rust":
        ps = ", ".join(p + ": i64" for p in params)
        return f"fn {name}({ps}) -> i64 {{\n    {expr}\n}}\n"
    ps = ", ".join(p + ": number" for p in params)
    return f"function {name}({ps}): number {{\n    return {expr};\n}}\n"


def _args(i, n):
    a = (2 * n + 7) * (1 + i % 3) + 3 * i
    b = (n + 4) * (i + 2) - 2 * i
    return a, b


def region_client(lang, call):
    """Render the same twelve call sites for two- and three-argument upgrades."""
    blocks = []
    for j, fn in enumerate(("north", "south", "west")):
        terms = (call(i) for i in range(4 * j, 4 * j + 4))
        blocks.append(function(lang, fn, ["n"], "(\n        " + "\n        + ".join(terms) + "\n    )"))
    blocks.append(function(lang, "run", ["n"], "north(n) + 3 * south(n + 3) - 2 * west(n - 2)"))
    return "\n".join(blocks)


def client(lang, migration, *, updated):
    def call(i):
        a = f"mix(n, 7) * {1 + i % 3} + {3 * i}"
        b = f"(n + 4) * {i + 2} - {2 * i}"
        if i % 2:
            a, b = b, a
        if not updated:
            return f"{migration.old}({a}, {b})"
        return f"{migration.new}({migration.replacement.format(a=a, b=b)})"

    return region_client(lang, call)


def contract(lang, name, coeffs):
    p, q, r = coeffs
    raw = f"left * {p} + right * {q} + ({r})"
    return function(lang, "mix", ["x", "y"], "2 * x + y") + function(
        lang, name, ["left", "right"], f"{raw} + (({raw} + 2000000000) % 103) * 13")


def api_case(lang, task):
    p, q, r = task.before
    def old_result(n):
        total = 0
        for i in range(12):
            step, weight = ((0, 1), (3, 3), (-2, -2))[i // 4]
            a, b = _args(i, n + step)
            if i % 2:
                a, b = b, a
            value = a * p + b * q + r
            total += weight * (value + ((value + 2000000000) % 103) * 13)
        return total

    cases = [[n, old_result(n)] for n in (13, 27, 0, 1, 2, 9, 81, -1, -21, 32, 256, 5003, 8239)]
    before = contract(lang, task.old, task.before)
    after = contract(lang, task.new, task.after)
    original = client(lang, task, updated=False)
    solution = client(lang, task, updated=True)
    prompt = (f"Migrate the {lang} client to the new SDK. {task.brief} "
              "All functions are pure and all inputs signed integers. Preserve behavior on every input. "
              "Update all 12 calls directly in place. Keep other calculations, helper names, signatures, "
              "and mix(x,y) intact. Do not add shims, new declarations or imports. "
              "The runner supplies the new API and mix. Edit only north, south and west bodies.")
    return case(lang, task.name, prompt, original, solution, cases, after, before, task.new)


def case(lang, name, prompt, original, solution, cases, prelude="", old_api="", endpoint="", *,
         functions=None, count=12):
    filename = "client." + SUFFIX[lang]
    public = {"file": filename, "prelude": prelude, "cases": cases[:2], "endpoint": endpoint}
    public["functions"] = functions or (["north", "south", "west"] if endpoint else ["run"])
    if endpoint and count != 12:
        public["count"] = count
    public["fixed"] = outside_bodies(Path(filename), original, public)
    hidden = dict(public, cases=cases, solution=solution, old_api=old_api)
    return Task(name, name, "dev" if name.startswith("dev_") else "test", lang,
                {filename: original, "public.json": json.dumps(public)}, prompt,
                json.dumps(hidden), suite="editing")


def array_function(lang, body):
    return {
        "python": f"def run(a):\n    {body}\n",
        "rust": f"fn run(a: &[i64]) -> i64 {{\n    {body}\n}}\n",
        "typescript": f"function run(a: number[]): number {{\n    {body}\n}}\n",
    }[lang]


# Small repairs where there is little reason to use structural matching.
# Language-specific implementations share the specification and independent oracle.
ALGORITHMS = [
    ("dev_empty", "Sum all positive entries. Zero and negative entries contribute nothing.",
     "sum(x for x in a if x >= 1)", "a.iter().filter(|&&x| x >= 1).sum()",
     "a.filter(x => x >= 1).reduce((s,x) => s+x, 0)", ">= 1", "< 1", lambda a: sum(max(0, x) for x in a)),
    ("runs", "Count maximal runs of equal adjacent values. The empty array has zero runs.",
     "sum(i == 0 or x != a[i-1] for i, x in enumerate(a))",
     "(a.windows(2).filter(|p| p[0] != p[1]).count() + usize::from(!a.is_empty())) as i64",
     "a.filter((x, i) => i === 0 || x !== a[i - 1]).length",
     "!=", "==", lambda a: len(list(itertools.groupby(a)))),
    ("distinct", "Return the number of distinct integers, counting zero and negative entries too.",
     "len(set(a))", "a.iter().collect::<std::collections::HashSet<_>>().len() as i64",
     "new Set(a).size", "", "", lambda a: len(set(a))),
    ("gap", "Return the largest absolute difference of adjacent elements, or zero for fewer than two elements.",
     "max((abs(y - x) for x, y in zip(a, a[1:])), default=0)",
     "a.windows(2).map(|p| (p[1] - p[0]).abs()).max().unwrap_or(0)",
     "a.slice(1).reduce((m, v, i) => Math.max(m, Math.abs(v - a[i])), 0)",
     "", "", lambda a: max([0] + [abs(a[i] - a[i-1]) for i in range(1, len(a))])),
    ("prefix", "Return the greatest sum over prefixes, including the empty prefix.",
     "max([0] + [sum(a[:i]) for i in range(1, len(a)+1)])",
     "(0..=a.len()).map(|i| a[..i].iter().sum::<i64>()).max().unwrap_or(0)",
     "Math.max(0, ...a.map((_, i) => a.slice(0, i+1).reduce((s,x) => s+x, 0)))",
     "", "", lambda a: max(itertools.accumulate(a, initial=0))),
]


def repairs(lang):
    for name, spec, py, rs, ts, good, bad, oracle in ALGORITHMS:
        i = ("python", "rust", "typescript").index(lang)
        expr = (py, rs, ts)[i]
        if name == "distinct":
            broken = ("len(a)", "a.len() as i64", "a.length")[i]
        elif name == "gap":
            broken = ("max((y - x for x, y in zip(a, a[1:])), default=0)",
                      rs.replace(".abs()", ""), ts.replace("Math.abs", ""))[i]
        elif name == "prefix":
            broken = ("max([0, sum(a)])", "a.iter().sum::<i64>().max(0)",
                      "Math.max(0, a.reduce((s,x) => s+x, 0))")[i]
        else:
            broken = expr.replace(good, bad)

        def source(body):
            return array_function(lang, (f"return {body}", body, f"return {body};")[i])

        inputs = [[4, 4, -1, 3, 3, -5], [], [1], [0, 0], [3, 2, 1], [1, 2, 3],
                  [-4, -9], [-1, 0, 2, -5, 2], [9, -6, 5, -1, 8, -12], [5] * 7, [-1, 1] * 9]
        yield case(lang, name, f"Fix this {lang} function. {spec} Keep its name, arguments and return type. "
                   "Do not add declarations, imports or external dependencies.",
                   source(broken), source(expr), [[a, oracle(a)] for a in inputs])


def programs(lang):
    for m in MIGRATIONS:
        yield api_case(lang, m)
    yield from repairs(lang)
