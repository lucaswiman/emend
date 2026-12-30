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


# Lookalikes make a global text replacement give a wrong but parseable result.
_NESTED = "old(inc(n)) + old(n * 2)"
_MIGRATE = (_CALLS + " Leave comments and strings alone.",
            {_NESTED: "modern(inc(n), 1) + modern(n * 2, 1)"})
SELECTIVE = {
    "python": (f'def run(n):\n    """Example: old(n * 2)"""\n    return {_NESTED}\n', *_MIGRATE),
    "rust": (f'// old(inc(n))\nfn run(n: i64) -> i64 {{ {_NESTED} }}\n', *_MIGRATE),
    "typescript": (f'const hint = "old(n * 2)";\nfunction run(n) {{ return {_NESTED}; }}\n', *_MIGRATE),
    "lean": ("def inc (x : Nat) := x + 1\ndef step (x : Nat) := x + 2\n"
             "-- inc 3 is an example\ndef pair := (inc 3, inc (2 + 5))\n",
             "Use step instead of inc in both parts of pair. Preserve the comment and other definitions.",
             {"(inc 3, inc (2 + 5))": "(step 3, step (2 + 5))"}),
    "sql": ("SELECT lower(name), lower(trim(email)), 'lower(name)' FROM users;\n",
            "Replace the two calls to lower with upper, preserving the string literal.",
            {"lower(name), lower(trim(email))": "upper(name), upper(trim(email))"}),
    "html": ('<main><p>Hi <em>A</em></p><p>B</p><p class="note">C</p></main>\n',
             "Change the two paragraphs with no attributes to strong tags. Retain their nested markup.",
             {"<p>Hi <em>A</em></p><p>B</p>": "<strong>Hi <em>A</em></strong><strong>B</strong>"}),
    "css": ('/* .old */\n.old { color: red; }\n.old:hover { color: blue; }\n.older { content: ".old"; }\n',
            "Rename class old to fresh in both selectors. Preserve the comment, string and older.",
            {".old {": ".fresh {", ".old:hover": ".fresh:hover"}),
    "jinja2": ("{# {{ old(user.name) }} #}\n<b>{{ old(user.name) }}</b>\n{{ old(user.city) }}\n",
               "Call modern instead of old in both rendered expressions. Preserve the Jinja comment.",
               {"<b>{{ old": "<b>{{ modern", "old(user.city)": "modern(user.city)"}),
    "datalog": (".decl old(n:number)\n.decl current(n:number)\n.decl seen(n:number)\n"
                "old(1).\nold(2).\nseen(X) :- old(X).\n",
                "Move the two old facts to current. Preserve all declarations and the rule.",
                {"old(1)": "current(1)", "old(2)": "current(2)"}),
}
# This time the agent has no file path and no declaration for the target.
# Preserve at least one literal occurrence in every language.
_USE = ("Rename both calls from archive to catalog.", {"archive(": "catalog("})
DISCOVERY = {
    "python": ('def forward(value):\n    return archive(value), archive("archive")\n', *_USE),
    "typescript": ('function forward(x) { return [archive(x), archive("archive")]; }\n', *_USE),
    "rust": ('fn forward(x: &str) { archive(x); archive("archive"); }\n', *_USE),
    "lean": ('-- archive\ndef forward := (archive 4, archive 5)\n',
             "Use catalog in place of archive for both calls.", {"archive ": "catalog "}),
    "css": ('.archive { display: grid; }\n.archive:hover { content: "archive"; }\n',
            "Rename both archive class selectors to catalog.", {".archive": ".catalog"}),
    "html": ('<!-- archive --><h2>archive</h2><footer>archive</footer>\n',
             "Replace both visible occurrences of archive with catalog.", {">archive<": ">catalog<"}),
    "sql": ("SELECT 'archive' FROM archive;\nSELECT id FROM archive;\n",
            "Switch both queries from the archive table to catalog.", {"FROM archive": "FROM catalog"}),
    "jinja2": ("{# archive #}\n{{ archive(a) }} / {{ archive(b) }}\n", *_USE),
    "datalog": ('archive("archive").\narchive("reports").\n',
                "Move both archive facts to catalog.", {"archive(": "catalog("}),
}
SUITES = {"basic": EXAMPLES, "selective": SELECTIVE, "discovery": DISCOVERY}


def cases(suite="basic"):
    scopes = ("project",) if suite == "discovery" else ("project", "file")
    for scope in scopes:
        for lang in sorted(get_all_languages()):
            source, task, edits = SUITES[suite][lang]
            expected = source
            for old, new in edits.items():
                expected = expected.replace(old, new)
            for ext in sorted(get_extensions(lang)):
                name = f"sample.{ext}"
                context = ("Locate the file in this project. Preserve strings and comments."
                           if suite == "discovery" else f"In {name},")
                prompt = f"{context} {task} Keep formatting and all other code exactly unchanged. Apply the change."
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
                    mixed_edits=sum("Mixed matches (" in c.get("result", "") for c in raw["calls"]
                                    if c["tool"] == "mcp__emend__edit"),
                    calls=[[c["tool"].removeprefix("mcp__emend__"), c.get("error")] for c in raw["calls"]],
                    **{k: raw[k] for k in (*TOKENS, "turns", "reported_turns", "provider_levels",
                                           "reasoning", "total_tokens", "status")})


def check_cases(rows, thinking="low", *, suite="basic"):
    """Validate the sessions separately from the model's success on each edit."""
    seen = set()
    misses = []
    for case, row in zip(cases(suite), rows, strict=True):
        if ((row["scope"], row["name"]) != (case.scope, case.name)
                or not row["session"] or row["session"] in seen):
            raise ValueError("Changed case order or missing or reused session")
        seen.add(row["session"])
        validate_meter(row, thinking)
        if "mixed_edits" in row:
            count = row["mixed_edits"]
            edits = sum(name == "edit" for name, _ in row["calls"])
            if type(count) is not int or not 0 <= count <= edits:
                raise ValueError("Invalid count of mixed edits")
        if not passed(case, row):
            misses.append((case.scope, case.name))
    return misses


def audit(rows, thinking="low", *, suite="basic"):
    misses = check_cases(rows, thinking, suite=suite)
    for scope, name in misses:
        print("Failed", scope, name)
    successes = len(rows) - len(misses)
    print(f"{suite} {thinking=}, {successes}/{len(rows)} exact edits, {sum(r['total_tokens'] for r in rows)} tokens")
    return successes == len(rows)


def settings(header):
    """Require the same prompt, contents and solution for every case in the suite."""
    suite = header.get("suite", "basic")
    thinking = header.get("thinking", "low")  # Original extension probes always sampled at low.
    if suite not in SUITES or thinking not in THINKING:
        raise ValueError("Unexpected editing suite or thinking setting")
    plan = digest([asdict(c) for c in cases(suite)])
    if header["model"] != DEFAULT_MODEL or header["plan"] != plan:
        raise ValueError("Unexpected model or changed examples")
    return suite, thinking


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--run", action="store_true", help="Sample fresh Pi sessions and save the results")
    parser.add_argument("--suite", choices=SUITES, help="Selective has lookalikes. Discovery omits the filename.")
    parser.add_argument("--thinking", choices=THINKING, help="Use this setting when sampling or require it in an archive")
    args = parser.parse_args()
    if args.run:
        thinking = args.thinking or "low"
        suite = args.suite or "basic"
        plan = digest([asdict(c) for c in cases(suite)])
        with args.archive.open("x") as stream:
            manifest = dict(implementation=_implementation(), launcher=launcher(), model=DEFAULT_MODEL,
                            thinking=thinking, suite=suite, plan=plan)
            print(json.dumps(manifest), file=stream, flush=True)
            for case in cases(suite):
                row = run(case, thinking)
                print(case.scope, case.name, row["status"], passed(case, row), row["total_tokens"], flush=True)
                print(json.dumps(row), file=stream, flush=True)
    header, *rows = map(json.loads, args.archive.read_bytes().splitlines())
    try:
        suite, thinking = settings(header)
    except ValueError as error:
        parser.error(str(error))
    if args.suite and args.suite != suite:
        parser.error("Unexpected editing suite")
    if args.thinking and args.thinking != thinking:
        parser.error("Unexpected thinking setting")
    return int(not audit(rows, thinking, suite=suite))


if __name__ == "__main__":
    raise SystemExit(main())
