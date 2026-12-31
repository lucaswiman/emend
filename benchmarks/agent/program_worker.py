"""Execute a candidate in an offline, single-use Bubblewrap namespace."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile

# /tmp is a private tmpfs in every worker. A candidate can print its
# filename, so a random directory would make diagnostic feedback drift.
BUILD = Path("/tmp/emend-build")


def outside_bodies(path, source, suite):
    """Pin the existing signatures and any code outside the editable functions."""
    from emend.component_selector import parse_extended_selector
    from emend.emend_core import require_component_range

    chunks = []
    data = source.encode()
    start = 0
    for name in suite["functions"]:
        selector = parse_extended_selector(f"{path.name}::{name}[body]")
        left, right = require_component_range(source, selector, path.suffix[1:])
        if left < start:
            raise ValueError("Functions moved")
        chunks.append(data[start:left])
        start = right
    chunks.append(data[start:])
    return "".join(b"|".join(chunks).decode().split())


def driver_for(lang, tests):
    """Append calls for a function exercise. Never embed the expected answers."""
    calls = []
    for arg, _ in tests:
        value = json.dumps(arg, ensure_ascii=False)
        if lang == ".rs" and isinstance(arg, list):
            value = "&" + value
        if lang == ".rs":
            calls.append('println!("{}", run(' + value + '));')
        elif lang == ".ts":
            calls.append(f"console.log(run({value}));")
        else:
            calls.append(f"print(run({value}))")
    driver = "\n".join(calls)
    if lang == ".rs":
        driver = "fn main() {\n" + driver + "\n}"
    return driver


def execute(cmd, cwd, stdin="", *, compiling=False):
    """Bound both stdout and diagnostics. A failed command cannot earn credit."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            res = subprocess.run(cmd, cwd=cwd, input=stdin.encode(), timeout=15 if compiling else 3,
                                 env={"HOME": "/tmp", "PATH": os.environ["PATH"], "LANG": "C.UTF-8",
                                      "PYTHONHASHSEED": "0", "TZ": "UTC"},
                                 stdout=out, stderr=err)
        except subprocess.TimeoutExpired:
            return "", "Candidate timed out."
        out.seek(0)
        err.seek(0)
        result = out.read(4097)
        if res.returncode:
            errors = (err.read(4096) or result).decode(errors="replace")
            return "", errors.replace(str(cwd), ".").strip()[:1100] or f"Program exited {res.returncode}"
        if len(result) > 4096:
            return "", "Output exceeded 4096 bytes."
        return result.decode(errors="replace").strip(), ""


def compile_and_run(path, suite):
    """Compile once. Compare the candidate's stdout in the controller."""
    lang = path.suffix
    tests = suite["cases"]
    stdio = suite.get("kind") == "stdio"
    driver = "" if stdio else driver_for(lang, tests)
    BUILD.mkdir()
    try:
        main = BUILD / ("main" + lang)
        main.write_text(suite["prelude"] + "\n" + path.read_text() + "\n" + driver + "\n")
        commands = {
            ".rs": [["rustc", "--edition=2021", "-Awarnings", "-C", "linker=gcc", "main.rs"], ["./main"]],
            ".ts": [["tsc", "--target", "ES2022", "--strict", "--skipLibCheck",
                     "--module", "commonjs", "--moduleDetection", "force", "main.ts"], ["node", "main.js"]],
            ".py": [["/usr/bin/python3", "-P", "-B", "-S", "main.py"]],
        }[lang]
        for cmd in commands[:-1]:
            _, failure = execute(cmd, BUILD, compiling=True)
            if failure:
                return failure
        if stdio:
            for stdin, expected in tests:
                text, failure = execute(commands[-1], BUILD, stdin)
                if failure:
                    return failure
                if text != expected.strip():
                    return f"Input {stdin[:200]!r} returned {text[:150]!r}, expected {expected.strip()[:150]!r}."
            return ""
        text, failure = execute(commands[-1], BUILD)
        if failure:
            return failure
        values = text.splitlines()
        if len(values) != len(tests):
            return f"Expected {len(tests)} results, got {len(values)}"
        for value, (arg, expected) in zip(values, tests):
            if value != str(expected):
                return f"run({arg}) returned {value[:100]}, expected {expected}."
        return ""
    finally:
        shutil.rmtree(BUILD)


def check(path, suite):
    if suite.get("kind") == "stdio":
        return compile_and_run(path, suite)
    try:
        if outside_bodies(path, path.read_text(), suite) != suite["fixed"]:
            return "Change only the bodies of " + ", ".join(suite["functions"]) + "."
    except (LookupError, ValueError) as error:
        return f"Check the signatures: {error}"
    if name := suite["endpoint"]:
        from emend.transform import find_pattern

        count = len(find_pattern(f"{name}($X, $Y)", str(path)))
        required = suite.get("count", 12)
        if count != required:
            return f"Expected {required} direct {name} calls, found {count}."
    return compile_and_run(path, suite)


if __name__ == "__main__":
    public = json.loads(Path("public.json").read_text())
    target = Path(public["file"])
    if len(sys.argv) == 1:
        # Plain public test command in a Pi workspace, without emend installed.
        failure = compile_and_run(target, public)
        if failure:
            sys.exit(failure)
        print("Public checks passed.")
        sys.exit(0)

    mode, language, arm = sys.argv[1:]
    if mode == "serve":
        from emend.pi_sandbox import MAX_TRIAL_BYTES

        sys.path.insert(0, "/policy")
        from file_actions import file_server

        def smoke():
            return check(target, public) or "Public checks passed."

        file_server(target, smoke, assist=arm == "emend", max_bytes=MAX_TRIAL_BYTES,
                    whole_program=public.get("kind") == "stdio").run()
    elif mode == "grade":
        data = json.load(sys.stdin)
        failure = check(target, data)
        print(json.dumps({"verified": not failure, "reason": failure}))
