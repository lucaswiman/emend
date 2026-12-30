"""Execute a candidate in an offline, single-use Bubblewrap namespace."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile

from emend.component_selector import parse_extended_selector
from emend.emend_core import require_component_range
from emend.transform import find_pattern


def outside_bodies(path, source, suite):
    """Pin the existing signatures and any code outside the editable functions."""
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


def compile_and_run(path, suite):
    """Compare integer outputs to fixed examples outside the candidate process."""
    lang = path.suffix
    tests = suite["cases"]
    calls = []
    for arg, _ in tests:
        value = json.dumps(arg)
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
    with tempfile.TemporaryDirectory() as tmp:
        main = Path(tmp) / ("main" + lang)
        main.write_text(suite["prelude"] + "\n" + path.read_text() + "\n" + driver + "\n")
        commands = {
            ".rs": [["rustc", "--edition=2021", "-Awarnings", "-C", "linker=gcc", "main.rs"], ["./main"]],
            ".ts": [["tsc", "--target", "ES2022", "--strict", "--skipLibCheck",
                     "--module", "commonjs", "--moduleDetection", "force", "main.ts"], ["node", "main.js"]],
            ".py": [["/usr/bin/python3", "-I", "-B", "main.py"]],
        }[lang]
        for cmd in commands:
            with tempfile.TemporaryFile() as output:
                try:
                    res = subprocess.run(cmd, cwd=tmp, stdin=subprocess.DEVNULL, timeout=15,
                                         stdout=output, stderr=subprocess.STDOUT)
                except subprocess.TimeoutExpired:
                    return "Candidate timed out."
                output.seek(0)
                text = output.read(4000).decode(errors="replace").strip()
                if res.returncode:
                    return text[:1100] or f"Program exited {res.returncode}"
        values = text.splitlines()
        if len(values) != len(tests):
            return f"Expected {len(tests)} results, got {len(values)}"
        for value, (arg, expected) in zip(values, tests):
            if value != str(expected):
                return f"run({arg}) returned {value[:100]}, expected {expected}."
    return ""


def check(path, suite):
    try:
        if outside_bodies(path, path.read_text(), suite) != suite["fixed"]:
            return "Change only the bodies of " + ", ".join(suite["functions"]) + "."
    except (LookupError, ValueError) as error:
        return f"Check the signatures: {error}"
    if name := suite["endpoint"]:
        count = len(find_pattern(f"{name}($X, $Y)", str(path)))
        if count != 12:
            return f"Expected 12 direct {name} calls, found {count}."
    return compile_and_run(path, suite)


if __name__ == "__main__":
    mode, language, arm = sys.argv[1:]
    public = json.loads(Path("public.json").read_text())
    target = Path(public["file"])
    if mode == "serve":
        from emend.mcp.file import file_server

        def smoke():
            return check(target, public) or "Public checks passed."

        file_server(target, smoke, assist=arm == "emend").run()
    elif mode == "grade":
        data = json.load(sys.stdin)
        failure = check(target, data)
        print(json.dumps({"verified": not failure, "reason": failure}))
