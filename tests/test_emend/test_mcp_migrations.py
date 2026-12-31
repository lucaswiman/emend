"""Exercise the same selective edits as the Luna probes, without a model."""
import asyncio
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

pytest.importorskip("mcp")
from mcp import Client, StdioServerParameters

from emend.language_registry import detect_language
from emend.transform import find_pattern


CALLS = ("old($X)", "modern($X, 1)")
REWRITES = {
    "python": CALLS, "rust": CALLS, "typescript": CALLS,
    "lean": ("inc $X", "step $X"),
    "sql": ("lower($X)", "upper($X)"),
    "html": ("<p>$...X</p>", "<strong>$...X</strong>"),
    "css": (".old", ".fresh"),
    "jinja2": ("old", "modern"),
    "datalog": ("old($X).", "current($X)."),
}


def variants(text):
    yield text.replace("\n", "\r\n")
    yield text
    yield text.replace("\n", "\r")
    endings = ("\r\n", "\n", "\r")
    yield "".join(line + endings[i % len(endings)] for i, line in enumerate(text.splitlines()))
    yield text.rstrip("\n")


@pytest.mark.parametrize("profile", ["agent", "core"])
def test_selective_migrations_over_stdio(tmp_path, monkeypatch, profile):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from benchmarks.mcp_examples import cases

    root = tmp_path / "project"
    rules = root / ".emend/rules.yaml"
    rules.parent.mkdir(parents=True)
    rules.write_text(json.dumps({"rules": {
        lang: dict(language=lang, find=pattern, replace=replacement, message="upgrade")
        for lang, (pattern, replacement) in REWRITES.items()
    }}))
    before, after, locations = {}, {}, []
    for case in cases("selective"):
        if case.scope != "project":
            continue
        lang = detect_language(case.name)
        assert lang is not None, case.name
        for i, (source, expected) in enumerate(zip(variants(case.source), variants(case.expected), strict=True)):
            path = root / lang / "папка α" / str(i) / case.name
            path.parent.mkdir(parents=True, exist_ok=True)
            before[path], after[path] = source.encode(), expected.encode()
            path.write_bytes(before[path])
            matches = find_pattern(REWRITES[lang][0], str(path))
            assert len(matches) == 2
            locations.extend((str(path), m.line, m.col, lang) for m in matches)

    def check_tree(expected):
        files = (p for p in root.rglob("*") if p.is_file() and p != rules)
        assert {path: path.read_bytes() for path in files} == expected

    async def exercise():
        params = StdioServerParameters(
            command=sys.executable, cwd=str(root),
            args=["-m", "emend.cli", "tool", "mcp", "--profile", profile],
            env={"EMEND_ANALYSIS_CACHE_DIR": str(tmp_path / "cache")},
        )
        async with Client(params, read_timeout_seconds=60) as client:
            async def call(tool, **args):
                reply = await client.call_tool(tool, args)
                text = "\n".join(item.text for item in reply.content if item.type == "text")
                assert not reply.is_error, (tool, args, text)
                return text

            agent = profile == "agent"
            for language, (pattern, replacement) in REWRITES.items():
                target = root / language
                selected = {p: data for p, data in after.items() if p.is_relative_to(target)}
                assert selected
                if agent:
                    report = await call("check", rule=language)
                    for path in selected:
                        assert f"{path.relative_to(root)}:" in report
                for scope in (language, f"{language}/**/*.*"):
                    search = {"path": scope} if agent else {"files": [scope]}
                    hits = await call("search", query=pattern, mode="code", **search)
                    for path in selected:
                        assert hits.count(f"{path.relative_to(root)}:") == 2, path
                    tool = "rewrite" if agent else "transform"
                    args = dict(path=scope, pattern=pattern, replacement=replacement)
                    if not agent:
                        args["operation"] = "replace"
                    assert "Preview only" in await call(tool, **args)
                    check_tree(before)
                    await call(tool, **args, apply=True)
                    check_tree(before | selected)
                    assert await call(tool, **args, apply=True) == "No matches found."
                    check_tree(before | selected)
                    for path in selected:
                        path.write_bytes(before[path])

            if not agent:
                report = json.loads(await call("check"))
                assert sorted((v["file"], v["line"], v["col"], v["rule"]) for v in report) == sorted(locations)
                check_tree(before)
                await call("check", fix=True)
                check_tree(after)
                assert json.loads(await call("check")) == []

    asyncio.run(exercise())


@pytest.mark.parametrize("module,files,commands", [
    ("pkg/models.py", {
        "pkg/__init__.py": 'from . import models\n__all__ = ["models"]\n',
        "pkg/models.py": "VALUE = 42\n",
        "app.py": (
            'from pkg import models\nfrom importlib import import_module\n'
            'assert import_module("pkg.models").VALUE == models.VALUE == 42\n'
            'print("models")\n'
        ),
    }, [[sys.executable, "-B", "app.py"]]),
    ("pkg/models.ts", {
        "pkg/models.ts": "export const value = 42;\n",
        "pkg/export.ts": "export { value } from './models';\n",
        "app.ts": (
            "import { value } from './pkg/export';\n"
            "import { value as v } from './pkg/models.js';\n"
            'if (value !== 42 || value !== v) throw Error();\nconsole.log("models");\n'
        ),
    }, [["tsc", "--strict", "--target", "es2022", "--module", "commonjs", "--outDir", "out", "app.ts"],
        ["node", "out/app.js"]]),
    ("models.rs", {
        "models.rs": "pub fn value() -> i32 { 42 }\n",
        "client.rs": "use crate::models as m;\npub fn load() -> i32 { m::value() }\n",
        "main.rs": (
            "mod models;\nmod client;\nuse crate::models::{value, value as v};\n"
            'fn main() { assert_eq!(models::value() + value() + v() + client::load(), 168); println!("models"); }\n'
        ),
    }, [["rustc", "--edition=2021", "main.rs", "-o", "app"], ["./app"]]),
])
def test_renamed_modules_execute_over_stdio(tmp_path, module, files, commands):
    for command in commands:
        if command[0] != "./app" and not shutil.which(command[0]):
            pytest.skip(f"Missing compiler or runtime: {command[0]}")
    root = tmp_path / "project"
    for path, source in files.items():
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(source.encode())

    def current():
        return {str(p.relative_to(root)): p.read_bytes().decode() for p in root.rglob("*") if p.is_file()}

    async def exercise():
        params = StdioServerParameters(
            command=sys.executable, cwd=str(root),
            args=["-m", "emend.cli", "tool", "mcp", "--profile", "core"],
            env={"EMEND_ANALYSIS_CACHE_DIR": str(tmp_path / "cache")},
        )
        async with Client(params, read_timeout_seconds=60) as client:
            args = dict(operation="rename", selector=module, to="entities")
            preview = await client.call_tool("transform", args)
            assert not preview.is_error and current() == files
            text = "\n".join(c.text for c in preview.content if c.type == "text")
            assert all(path in text for path in files)
            result = await client.call_tool("transform", dict(args, apply=True))
            assert not result.is_error, result.content

    asyncio.run(exercise())
    assert current() == {
        path.replace("models", "entities"): text.replace("models", "entities")
        .replace('print("entities")', 'print("models")')
        .replace('console.log("entities")', 'console.log("models")')
        .replace('println!("entities")', 'println!("models")')
        for path, text in files.items()
    }
    for command in commands:
        completed = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=90)
        assert completed.returncode == 0, completed.stdout + completed.stderr
    assert completed.stdout.strip() == "models"
