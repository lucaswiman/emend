"""Exercise the same selective edits as the Luna probes, without a model."""
import asyncio
import json
from pathlib import Path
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
