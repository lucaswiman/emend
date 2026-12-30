"""Exercise both user-facing Pi editing modes on all bundled extensions."""
import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from emend.emend_core import validate_syntax
from emend.language_registry import get_all_languages, get_extensions
from emend.pi import DEFAULT_MODEL

from benchmarks.agent.curriculum import digest
from benchmarks.agent.isolate import _implementation
from benchmarks.compare_mcp import THINKING, TOKENS, launcher, validate_meter


@dataclass(frozen=True)
class Example:
    scope: str
    name: str
    source: str
    prompt: str
    expected: str


# Each transformation has two sites and a byte-for-byte oracle. These are
# editing checks. The examples intentionally have no build or runtime dependencies.
_CALLS = "Migrate all calls of old(x) to modern(x, 1). Preserve argument expressions."
_MODERN = {"old(n + 1)": "modern(n + 1, 1)", "old(n * 2)": "modern(n * 2, 1)"}
EXAMPLES = {
    "sql": ("SELECT name FROM users;\nSELECT email FROM users;\n",
            "Read from the members table instead of users in both statements.", {"users": "members"}),
    "html": ("<main><p>Hello</p><p>World</p></main>\n",
             "Use strong tags instead of paragraph tags. Keep the text and the outer element.",
             {"<p>": "<strong>", "</p>": "</strong>"}),
    "css": ("main { color: red; }\nnav { color: blue; }\n",
            "Change both color declarations to background-color, preserving values.",
            {"color:": "background-color:"}),
    "jinja2": ("<h1>{{ title }}</h1>\n<p>{{ message }}</p>\n",
               "Apply the Jinja upper filter to both interpolations with spaces around the pipe.",
               {"title": "title | upper", "message": "message | upper"}),
    "datalog": (".decl old(n:number)\n.decl current(n:number)\nold(1).\nold(2).\n",
                "Change both old facts to current facts. Leave declarations alone.",
                {"old(1)": "current(1)", "old(2)": "current(2)"}),
    "lean": ("def inc (x : Nat) := x + 1\ndef step (x : Nat) := x + 2\ndef first := inc 3\ndef second := inc 7\n",
             "Use step in place of inc only in the definitions of first and second.",
             {"inc 3": "step 3", "inc 7": "step 7"}),
    "python": ("def run(n):\n    return old(n + 1) + old(n * 2)\n", _CALLS, _MODERN),
    "rust": ("fn run(n: i64) -> i64 { old(n + 1) + old(n * 2) }\n", _CALLS, _MODERN),
    "typescript": ("function run(n) { return old(n + 1) + old(n * 2); }\n", _CALLS, _MODERN),
}


def cases():
    for scope in ("project", "file"):
        for lang in sorted(get_all_languages()):
            source, task, edits = EXAMPLES[lang]
            expected = source
            for old, new in edits.items():
                expected = expected.replace(old, new)
            for ext in sorted(get_extensions(lang)):
                name = f"sample.{ext}"
                prompt = f"In {name}, {task} Keep formatting and all other code exactly unchanged. Apply the change."
                yield Example(scope, name, source, prompt, expected)


def passed(case, row):
    return (row["status"] == "ok" and row["files"] == [case.name] and row["source"] == case.expected
            and validate_syntax(row["source"], case.name.split(".")[-1], fragment=False))


def run(case, thinking):
    with tempfile.TemporaryDirectory(prefix="emend-example-") as folder:
        path = Path(folder) / case.name
        path.write_bytes(case.source.encode())
        scope = ["--file", case.name] if case.scope == "file" else []
        result = subprocess.run(
            [sys.executable, "-m", "emend.pi", "--project", folder, "--apply", "--json",
             "--model", DEFAULT_MODEL, "--thinking", thinking, "--max-calls", "12", "--timeout", "180",
             *scope, case.prompt], stdout=subprocess.PIPE, timeout=230,
        )
        raw = json.loads(result.stdout)
        if raw["model"] != DEFAULT_MODEL or not raw["session"] or bool(result.returncode) != (raw["status"] != "ok"):
            raise ValueError(f"Unexpected Pi result for {case.name}")
        return dict(scope=case.scope, name=case.name, files=sorted(f.name for f in path.parent.iterdir()),
                    source=path.read_bytes().decode() if path.is_file() and not path.is_symlink() else None,
                    session=digest(raw["session"]),
                    calls=[[c["tool"].removeprefix("mcp__emend__"), c.get("error")] for c in raw["calls"]],
                    **{k: raw[k] for k in (*TOKENS, "turns", "reported_turns", "provider_levels",
                                           "reasoning", "total_tokens", "status")})


def audit(rows, thinking="low"):
    seen = set()
    successes = 0
    for case, row in zip(cases(), rows, strict=True):
        if ((row["scope"], row["name"]) != (case.scope, case.name)
                or not row["session"] or row["session"] in seen):
            raise ValueError("Changed case order or missing or reused session")
        seen.add(row["session"])
        validate_meter(row, thinking)
        if passed(case, row):
            successes += 1
        else:
            print("Failed", case.scope, case.name)
    print(f"{thinking=}, {successes}/{len(rows)} exact edits, {sum(r['total_tokens'] for r in rows)} tokens")
    return successes == len(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--run", action="store_true", help="Sample fresh Pi sessions and save the results")
    parser.add_argument("--thinking", choices=THINKING, help="Use this setting when sampling or require it in an archive")
    args = parser.parse_args()
    plan = digest([asdict(c) for c in cases()])
    if args.run:
        thinking = args.thinking or "low"
        with args.archive.open("x") as stream:
            manifest = dict(implementation=_implementation(), launcher=launcher(), model=DEFAULT_MODEL,
                            thinking=thinking, plan=plan)
            print(json.dumps(manifest), file=stream, flush=True)
            for case in cases():
                row = run(case, thinking)
                print(case.scope, case.name, row["status"], passed(case, row), row["total_tokens"], flush=True)
                print(json.dumps(row), file=stream, flush=True)
    header, *rows = map(json.loads, args.archive.read_bytes().splitlines())
    if header["model"] != DEFAULT_MODEL or header["plan"] != plan:
        parser.error("Unexpected model or changed examples")
    thinking = header.get("thinking", "low")  # Original extension probes always sampled at low.
    if thinking not in THINKING or args.thinking and args.thinking != thinking:
        parser.error("Unexpected thinking setting")
    return int(not audit(rows, thinking))


if __name__ == "__main__":
    raise SystemExit(main())
