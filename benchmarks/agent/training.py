"""Training tasks. All translations of a problem share a group and a split."""
from dataclasses import replace
import json
from textwrap import indent

from .programs import SUFFIX, array_function, case, function
from .public_data import issue_rows, read_rows
from .tasks import Task


def stdio(lang, row):
    target, starter = {
        "python": ("Python 3", "import sys\n\ndata = sys.stdin.read().split()\n"),
        "rust": ("Rust 2021", 'fn main() {\n    let input = std::io::read_to_string(std::io::stdin()).unwrap();\n}\n'),
        "typescript": ("strict TypeScript targeting Node", 'const input: string = require("fs").readFileSync(0, "utf8");\n'),
    }[lang]
    suffix = "Write a complete Python 3 program that reads standard input and writes standard output."
    if not row["problem"].endswith(suffix):
        raise ValueError(f"Unrecognized task format for {row['id']}")
    prompt = row["problem"].removesuffix(suffix) + suffix.replace("Python 3", target)
    prompt += " Use only the standard library. Mathematical mod is always nonnegative."
    prelude = ""
    if lang == "typescript":
        prelude = "declare function require(name: string): any;"
        prompt += " The runner declares require. Use require('fs').readFileSync(0, 'utf8') for input."
    file = "client." + SUFFIX[lang]
    public = dict(kind="stdio", file=file, prelude=prelude, cases=row["public"])
    tests = dict(public, cases=row["public"] + row["hidden"])
    if lang == "python":
        tests["solution"] = row["reference"]
    return Task(row["id"], row["family"], "train", lang,
                {file: starter, "public.json": json.dumps(public)}, prompt, json.dumps(tests),
                suite="rlvr", level=row["difficulty"])


# Local specifications, supplemental tests and Python positive controls for
# the Exercism integer subset. No upstream runner is executed on the host.
def _steps(n):
    count = 0
    while n > 1:
        n = n // 2 if n % 2 == 0 else 3 * n + 1
        count += 1
    return count


def _prime(n):
    from math import isqrt

    x = 1
    while n:
        x += 1
        if all(x % p for p in range(2, isqrt(x) + 1)):
            n -= 1
    return x


def _triangle(sides, count):
    return sum(sides) > 2 * max(sides) and len(set(sides)) in count


EXERCISES = {
    "squareOfSum": ("Square the sum of integers 1 through n.", "sum(range(1, a[0]+1)) ** 2"),
    "sumOfSquares": ("Sum the squares of integers 1 through n.", "sum(i*i for i in range(1, a[0]+1))"),
    "differenceOfSquares": (
        "Subtract the sum of squares from the square of the sum for 1 through n.",
        "sum(range(1, a[0]+1)) ** 2 - sum(i*i for i in range(1, a[0]+1))"),
    "eggCount": ("Count the set bits in n.", "a[0].bit_count()"),
    "leapYear": ("Return 1 for a Gregorian leap year and 0 otherwise.",
                 "int(a[0]%4 == 0 and (a[0]%100 != 0 or a[0]%400 == 0))"),
    "isArmstrongNumber": ("Return 1 if n equals the sum of its decimal digits each raised to the "
                          "number of digits, otherwise 0.", "int(sum(int(c)**len(str(a[0])) for c in str(a[0])) == a[0])"),
    "sum": ("Input is [exclusive_limit, ...factors]. Sum the distinct positive integers below the "
            "limit divisible by one or more nonzero factors. Ignore zero factors.",
            "sum(k for k in range(1, a[0]) if any(f and k%f == 0 for f in a[1:]))"),
    "steps": ("Count steps to reach 1. Halve even numbers and replace odd ones by 3n+1.", "_steps(a[0])"),
    "prime": ("Return the nth prime, counting 2 as the first.", "_prime(a[0])"),
    "equilateral": ("Input is three side lengths. Return 1 for a valid equilateral triangle, otherwise 0.",
                    "int(_triangle(a, [1]))"),
    "isosceles": ("Input is three side lengths. Return 1 for a valid triangle with at least two "
                  "equal sides, otherwise 0.", "int(_triangle(a, [1, 2]))"),
    "scalene": ("Input is three side lengths. Return 1 for a valid scalene triangle, otherwise 0.",
                "int(_triangle(a, [3]))"),
}


def exercise(lang, row):
    from inspect import getsource

    name = row["id"]
    family = row["family"]
    rule, expr = EXERCISES[name]
    # Keep the driver and signatures identical for all exercises. Supplemental
    # cases come from simple independent formulas, never candidate execution.
    prompt = f"Implement run(a) in {lang}. Only edit its body. "
    if family == "triangle":
        prompt += "Degenerate triangles are invalid. "
        extra = [[n, m, k] for n in range(5) for m in range(4) for k in range(1, 5)]
    elif family == "sum-of-multiples":
        extra = [[n, n % 4, 6, 6, n % 5] for n in range(1, 32)]
    else:
        prompt += "Input is [n] with " + ("positive" if name in {"steps", "prime"} else "nonnegative") + " n. "
        extra = [[n] for n in (2, 3, 4, 6, 7, 8, 10, 12, 17, 23, 44, 57, 64, 90, 99, 100, 124)]
        if name == "leapYear":
            extra += [[y] for y in [1600, 1700, 1952, 2004, 2024, 2800]]
        elif name == "isArmstrongNumber":
            extra += [[n] for n in [370, 371, 407, 1634, 8208, 92727]]
    cases = {tuple(a): y for a, y in row["cases"]}
    # These are first-party formulas only. No eval/exec of downloaded text.
    for a in extra:
        n = a[0]
        if family == "triangle":
            y = _triangle(a, {"equilateral": [1], "isosceles": [1, 2], "scalene": [3]}[name])
        elif family == "sum-of-multiples":
            y = sum({v for f in a[1:] if f for v in range(f, n, f)})
        else:
            total = n * (n+1) // 2
            squares = total * (2*n+1) // 3
            y = {
                "prime": _prime, "steps": _steps, "leapYear": lambda i: i % 400 == 0 or i % 100 and i % 4 == 0,
                "eggCount": lambda i: bin(i).count("1"),
                "isArmstrongNumber": lambda i: sum(int(c)**len(str(i)) for c in str(i)) == i,
                "squareOfSum": lambda i: total**2, "sumOfSquares": lambda i: squares,
                "differenceOfSquares": lambda i: total**2 - squares,
            }[name](n)
        cases.setdefault(tuple(a), int(y))
    broken = {"python": "return -1", "rust": "-1", "typescript": "return -1;"}[lang]
    helper = {"prime": _prime, "steps": _steps, "triangle": _triangle}.get(
        "triangle" if family == "triangle" else name)
    body = "return " + expr
    if helper:
        body = getsource(helper).rstrip().replace("\n", "\n    ") + "\n    " + body
    reference = array_function("python", body) if lang == "python" else None
    task = case(lang, name, prompt + rule, array_function(lang, broken), reference, list(cases.items()))
    return replace(task, split="train", suite="exercism", family=family,
                   level=2 if name in {"prime", "steps", "sum", "isArmstrongNumber"} else 1)


# Changing arity and attaching a fixed parameter exercise a different client
# shape from the two-to-two argument changes used in the evaluation suite.
def migrations(lang):
    for j, (old, new, value, first) in enumerate([
        ("tag", "tag_with", 3, False), ("load", "load_page", 1, True),
        ("rank", "rank_in", 7, False), ("retry_later", "queue_at", 30, True),
        ("bump", "increment", 2, False), ("assign", "bind_in", 0, True),
    ]):
        spec = f"{value}, x" if first else f"x, {value}"
        before = function(lang, old, ["x"], f"x * 17 + {value} * 11")
        after = function(lang, new, ["a", "b"], "b * 17 + a * 11" if first else "a * 17 + b * 11")
        for level, count in enumerate((2, 4, 8, 10), 1):
            def source(updated):
                terms = []
                for i in range(count):
                    arg = f"(n + {i + j}) * {i + 1}"
                    if level >= 3:
                        arg = f"mix({arg}, n - {j})"
                    terms.append(f"{new}({spec.replace('x', arg)})" if updated else f"{old}({arg})")
                return function(lang, "run", ["n"], "(\n        " + "\n        + ".join(terms) + "\n    )")

            def expected(n):
                args = [(n + i + j) * (i + 1) for i in range(count)]
                if level >= 3:
                    args = [2 * x - (n - j) for x in args]
                return sum(x * 17 + value * 11 for x in args)

            mix = function(lang, "mix", ["x", "y"], "2 * x - y") if level >= 3 else ""
            checks = [[n, expected(n)] for n in (1, -2, 0, 2, 3, 8, -17, 51, 209, -1520)]
            prompt = (f"Update this {lang} client from {old}(x) to {new}({spec}). "
                      f"Change all {count} calls in the run body in place. Keep the original arguments, "
                      "calculations and signature. The SDK supplies all functions called by run.")
            t = case(lang, f"{old}_{count}", prompt, source(False), source(True),
                     checks, mix + after, mix + before, new, functions=["run"], count=count)
            yield replace(t, family=old, split="train", suite="migration", level=level)


def issue_repairs(lang):
    """Small native-language reproductions of individual Multi-SWE-RL behaviors."""
    if lang not in {"rust", "typescript"}:
        return
    signature = ("fn run(input: &str) -> String" if lang == "rust" else
                 "function run(input: string): string")

    def source(body):
        return signature + " {\n" + indent(body.rstrip(), "    ") + "\n}\n"

    for key, row in issue_rows().items():
        if row["language"] != lang:
            continue
        prompt = f"Fix run(input) in {lang}. Change only the body. " + row["prompt"]
        task = case(lang, key, prompt, source(row["starter"]), source(row["solution"]), row["cases"])
        yield replace(task, split="train", suite="multiswe", family=key.rsplit("-", 1)[0], level=row["level"])


def code_training(lang):
    yield from migrations(lang)
    yield from issue_repairs(lang)
    for row in read_rows("exercism"):
        yield exercise(lang, row)
    for row in read_rows("oellm"):
        yield stdio(lang, row)
