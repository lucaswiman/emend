"""Tests for the MCP server mode."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

pytest.importorskip("mcp")
from mcp.server.mcpserver.exceptions import ToolError

from emend.mcp import (
    mcp_app,
    dump_schema,
    configure_profile,
    search,
    transform,
    references,
    analyze,
    trace_analysis,
    check_duplicates,
    check,
    facts_query,
    mappings,
    grammar_and_cookbook,
)


@pytest.fixture(autouse=True)
def _core_profile(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    configure_profile(profile="core")
    yield
    configure_profile(profile="core")


def test_all_tools_registered_core():
    tool_names = {t.name for t in mcp_app._tool_manager.list_tools()}
    assert tool_names == {
        "search",
        "transform",
        "references",
        "analyze",
        "check",
        "facts_query",
        "grammar_and_cookbook",
    }


def test_check_duplicates_preserves_involves_file_scope(monkeypatch):
    import emend.duplicate

    captured = {}

    def fake_query_duplicates(**kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(emend.duplicate, "query_duplicates", fake_query_duplicates)

    assert json.loads(check_duplicates("changed.py", project="repo")) == []
    assert captured["project_path"] == "repo"
    assert captured["involves_file"] == "changed.py"
    assert captured["file_scope"] is None


def test_expert_profile_includes_mappings_and_facts_query():
    configure_profile(profile="expert")
    tool_names = {t.name for t in mcp_app._tool_manager.list_tools()}
    assert "mappings" in tool_names
    assert "facts_query" in tool_names


def test_profile_selection_is_independent_of_current_registry_and_atomic():
    configure_profile(tools=["search"])

    def active():
        return [t.name for t in mcp_app._tool_manager.list_tools()]

    for profile in ["expert", "full"]:
        assert "mappings" in {t["name"] for t in json.loads(dump_schema(profile))["tools"]}
    assert json.loads(dump_schema(tools=["mappings"]))["tools"][0]["name"] == "mappings"
    assert active() == ["search"]
    assert "mappings" not in mcp_app.instructions and "grammar_and_cookbook" not in mcp_app.instructions
    for params in (dict(profile="unknown"), dict(profile="unknown", tools=["search"]),
                   dict(tools=["search", "searhc"]), dict(profile="core", tools=["mappings"]),
                   dict(tools=[])):
        with pytest.raises(ValueError):
            configure_profile(**params)
        assert active() == ["search"]
        with pytest.raises(ValueError):
            dump_schema(**params)


def test_tool_subset_can_identify_a_profile_but_cannot_widen_one():
    def schema(tools, profile=None):
        return {t["name"]: t["inputSchema"] for t in json.loads(dump_schema(profile, tools))["tools"]}

    assert schema(["search"]) == schema(["search"], "core")
    assert schema(["mappings", "search"]) == schema(["mappings", "search"], "expert")
    with pytest.raises(ValueError, match="mappings"):
        schema(["mappings"], "core")
    with pytest.raises(ValueError, match="profile"):
        schema(["read", "transform"])


@pytest.mark.parametrize("operation,options", [
    ("move", {"destination": "elsewhere", "copy_only": True}),
    ("move", {"destination": "elsewhere", "no_update_imports": True}),
    ("move", {"destination": "elsewhere", "dedent": True}),
    ("rename", {"to": "data", "docs": True}),
    ("rename", {"to": "data", "no_hierarchy": True}),
    ("rename", {"to": "data", "unsure": True}),
])
def test_standard_module_transform_rejects_unused_flags(tmp_path, monkeypatch, operation, options):
    monkeypatch.chdir(tmp_path)
    module = tmp_path / "models.py"
    module.write_text("VALUE = 42\n")
    args = dict(operation=operation, selector=module.name, apply=True, **options)
    with pytest.raises(ToolError, match="Unsupported arguments"):
        asyncio.run(mcp_app.call_tool("transform", args))
    assert module.read_text() == "VALUE = 42\n"
    assert not (tmp_path / "data.py").exists()
    assert not (tmp_path / "elsewhere").exists()


def test_module_transform_reverts_imports_when_file_rename_fails(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    module = tmp_path / "models.py"
    module.write_text("VALUE = 42\n")
    client = tmp_path / "client.py"
    source = b'import models\r\nkey = "models"\r\nprint(models.VALUE)\r\n'
    client.write_bytes(source)
    args = dict(operation="rename", selector=module.name, to="data")
    preview = transform(**args)
    assert "import data" in preview and client.read_bytes() == source

    def fail_relocation(path, target):
        assert path == module
        assert b"import data" in client.read_bytes()
        raise OSError("Could not rename file")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", fail_relocation)
        with pytest.raises(OSError, match="Could not rename file"):
            transform(**args, apply=True)
    assert module.exists() and not (tmp_path / "data.py").exists()
    assert client.read_bytes() == source
    transform(**args, apply=True)
    assert not module.exists() and (tmp_path / "data.py").read_text() == "VALUE = 42\n"
    assert client.read_bytes() == b'import data\r\nkey = "models"\r\nprint(data.VALUE)\r\n'


def test_unknown_mcp_tool_is_a_cli_usage_error():
    result = subprocess.run(
        [sys.executable, "-m", "emend.cli", "tool", "mcp", "--schema", "--tools", "search,searhc"],
        capture_output=True, text=True,
    )
    assert result.returncode == 2
    assert "searhc" in result.stderr and "Traceback" not in result.stderr


def test_project_rewrite_plans_all_files_before_writing(tmp_path, monkeypatch):
    import emend.mcp.edit as edit_module

    monkeypatch.chdir(tmp_path)
    files = [tmp_path / "one.py", tmp_path / "two.py"]
    for file in files:
        file.write_text("old(1)\n")
    replace = edit_module.replace_pattern
    seen = []

    def fail_on_second(*args, **kwargs):
        seen.append(args[2])
        if len(seen) == 2:
            raise ValueError("invalid second edit")
        return replace(*args, **kwargs)

    monkeypatch.setattr(edit_module, "replace_pattern", fail_on_second)
    with pytest.raises(ValueError, match="second edit"):
        transform("replace", path=".", pattern="old($X)", replacement="new_api($X)", apply=True)
    assert all(file.read_text() == "old(1)\n" for file in files)


def test_project_rewrite_only_stages_matching_files(tmp_path, monkeypatch):
    import emend.mcp.edit as edit_module

    monkeypatch.chdir(tmp_path)
    for name, text in {"hit": "old(f(1))\n", "near": "old(2, 3)\n", "other": "keep()\n"}.items():
        (tmp_path / f"{name}.py").write_text(text)
    matches = json.loads(search(mode="code", query="old($X)", files=["."], output="json"))
    assert matches["count"] == 1 and matches["matches"][0]["captures"]["X"] == "f(1)"
    operation = Mock(wraps=edit_module.replace_pattern)
    monkeypatch.setattr(edit_module, "replace_pattern", operation)
    result = transform("replace", path=".", pattern="old($X)", replacement="new_api($X)", apply=True)
    assert "1 replacement" in result and operation.call_count == 1
    assert (tmp_path / "hit.py").read_text() == "new_api(f(1))\n"
    assert (tmp_path / "near.py").read_text() == "old(2, 3)\n"


_PROGRAM = ("old($X)", "new_api($X)", "old(x)", "new_api(x)")
_LANGUAGE_EXAMPLES = {
    "python": ("def run(x):\n    return old(x)\n", *_PROGRAM),
    "rust": ("fn run(x: u32) -> u32 { old(x) }\n", *_PROGRAM),
    "typescript": ("function run(x) { return old(x); }\n", *_PROGRAM),
    "lean": ("def run (x : Nat) := old x\n", "old $X", "new_api $X", "old x", "new_api x"),
    "css": ("main { color: red; }\n", "color: $X;", "background: $X;", "color:", "background:"),
    "html": ("<main><p>Hello</p></main>\n", "<p>$X</p>", "<b>$X</b>", "<p>Hello</p>", "<b>Hello</b>"),
    "jinja2": ("{% if user %}{{ old }}{% endif %}\n", "{{ $X }}", "{{ $X | upper }}", "old", "old | upper"),
    "sql": ("SELECT name FROM users;\n", "SELECT $X FROM users;", "SELECT $X FROM members;", "users", "members"),
    "datalog": (".decl old(n:number)\nold(1).\n", "old($X).", "old($X, 2).", "old(1)", "old(1, 2)"),
}


def test_one_migration_selects_the_right_rules_in_a_mixed_project(tmp_path, monkeypatch):
    from emend.language_registry import get_all_languages, get_extensions
    from emend.transform import find_pattern

    monkeypatch.chdir(tmp_path)
    config = tmp_path / ".emend/rules.yaml"
    config.parent.mkdir()
    rules, edits, locations = {}, {}, []
    for language in get_all_languages():
        source, pattern, replacement, old, new = _LANGUAGE_EXAMPLES[language]
        rules[language] = dict(language=language, find=pattern, replace=replacement)
        for ext in get_extensions(language):
            path = tmp_path / "папка α" / f"sample.{ext}"
            path.parent.mkdir(exist_ok=True)
            original = source.replace("\n", "\r\n").encode()
            path.write_bytes(original)
            edits[path] = original.replace(old.encode(), new.encode())
            hit, = find_pattern(pattern, str(path))
            locations.append((language, str(path), hit.line, hit.col))
    config.write_text(json.dumps({"rules": rules}))
    report = json.loads(check())
    assert sorted((r["rule"], r["file"], r["line"], r["col"]) for r in report) == sorted(locations)
    assert len(json.loads(check(fix=True))) == len(edits)
    assert {path: path.read_bytes() for path in edits} == edits


def test_project_tools_over_stdio_across_registered_extensions(tmp_path):
    from mcp import Client, StdioServerParameters
    from emend.language_registry import get_extensions

    profile = "core"
    rules = tmp_path / ".emend/rules.yaml"
    rules.parent.mkdir()
    params = StdioServerParameters(
        command=sys.executable, cwd=str(tmp_path),
        args=["-m", "emend.cli", "tool", "mcp", "--profile", profile],
    )

    async def exercise():
        async with Client(params, read_timeout_seconds=30) as client:
            live = (await client.list_tools()).tools
            advertised = json.loads(dump_schema(profile))["tools"]
            assert {t.name: t.input_schema for t in live} == {t["name"]: t["inputSchema"] for t in advertised}

            async def call(name, **args):
                result = await client.call_tool(name, args)
                text = "\n".join(item.text for item in result.content if item.type == "text")
                assert not result.is_error, (name, args, text)
                return text

            for language, (source, pattern, replacement, old, new) in _LANGUAGE_EXAMPLES.items():
                expected = source.replace(old, new)
                rules.write_text(json.dumps({
                    "rules": {"upgrade": {"find": pattern, "replace": replacement, "message": "migrate"}},
                }))
                for ext in get_extensions(language):
                    path = tmp_path / ("example." + ext)
                    path.write_text(source)
                    scope = dict(files=[path.name])
                    operation, options = "transform", {"operation": "replace"}
                    assert path.name in await call("search", query=pattern, mode="code", **scope)
                    checks = dict(paths=[path.name])
                    assert "upgrade" in await call("check", **checks)
                    edit = dict(path=path.name, pattern=pattern, replacement=replacement, **options)
                    assert new in await call(operation, **edit)
                    assert path.read_text() == source
                    assert "applied" in await call(operation, **edit, apply=True)
                    assert path.read_text() == expected
                    assert "upgrade" not in await call("check", **checks)
                    path.write_text(source)
                    assert "upgrade" in await call("check", **checks, fix=True)
                    assert path.read_text() == expected

    asyncio.run(exercise())


def test_dump_schema():
    """dump_schema() returns valid JSON with all tools and their inputSchema."""
    result = dump_schema()
    data = json.loads(result)
    assert "tools" in data
    tool_names = {t["name"] for t in data["tools"]}
    assert tool_names == {
        "search",
        "transform",
        "references",
        "analyze",
        "check",
        "facts_query",
        "grammar_and_cookbook",
    }
    for tool in data["tools"]:
        assert "description" in tool
        assert "inputSchema" in tool
        assert tool["inputSchema"]["type"] == "object"


def test_standard_live_schemas_agree_with_dump_and_allow_their_defaults():
    configure_profile("full")
    live = {t.name: t for t in asyncio.run(mcp_app.list_tools())}
    for tool in json.loads(dump_schema("full"))["tools"]:
        registered = live[tool["name"]]
        assert tool["inputSchema"] == registered.input_schema
        assert registered.input_schema["additionalProperties"] is False
        assert registered.output_schema  # Preserve structured results for existing clients.
        for field in registered.input_schema["properties"].values():
            if "default" in field and field["default"] is None:
                assert "null" in field["type"]


def test_dump_schema_no_anyof_null():
    """Schema compression should collapse anyOf-with-null into plain type."""
    result = dump_schema()
    data = json.loads(result)
    for tool in data["tools"]:
        props = tool["inputSchema"].get("properties", {})
        for param_name, param_schema in props.items():
            if "anyOf" in param_schema:
                entries = param_schema["anyOf"]
                null_entries = [e for e in entries if isinstance(e, dict) and e.get("type") == "null"]
                assert not null_entries, (
                    f"Tool {tool['name']}, param {param_name}: anyOf still has null branch"
                )


def test_dump_schema_no_title_keys():
    """Schema compression should strip all title keys."""
    result = dump_schema()
    data = json.loads(result)

    def _check_no_title(obj, path=""):
        if isinstance(obj, dict):
            assert "title" not in obj, f"Found 'title' key at {path}"
            for k, v in obj.items():
                _check_no_title(v, f"{path}.{k}")
        elif isinstance(obj, list):
            for i, item in enumerate(obj):
                _check_no_title(item, f"{path}[{i}]")

    _check_no_title(data)


def test_search_code_pattern(tmp_path):
    p = tmp_path / "example.py"
    p.write_text("print('hello')\nprint('world')\n")

    result = search(mode="code", query="print($X)", files=[str(p)], output="json")
    data = json.loads(result)
    assert data["count"] == 2
    assert len(data["matches"]) == 2


def test_search_symbol_lookup(tmp_path):
    p = tmp_path / "example.py"
    p.write_text("def greet(name: str) -> str:\n    return f'Hello, {name}'\n")

    result = search(mode="symbol", query=f"{p}::greet", output="code")
    assert "def greet" in result


@pytest.mark.parametrize("output", ["code", "code::dedent", "location", "selector", "count", "json"])
def test_pattern_search_output(tmp_path, output, capsys):
    p = tmp_path / "example.py"
    p.write_text("def greet():\n    print('hello')\n")
    result = search(query="print($X)", files=[str(p)], output=output)
    assert capsys.readouterr().out == ""
    if output.startswith("code"):
        assert "print('hello')" in result
    elif output == "selector":
        assert result.strip() == f"{p}::greet"
    elif output == "location":
        assert result.strip() == f"{p}:2"
    elif output == "count":
        assert result == "1"
    else:
        assert json.loads(result)["count"] == 1


@pytest.mark.parametrize("scope", ["file", "directory", "glob"])
@pytest.mark.parametrize("mode", ["lint", "policy"])
def test_check_discovers_all_languages(tmp_path, scope, mode):
    files = []
    for ext in ("py", "ts", "rs"):
        p = tmp_path / f"example.{ext}"
        p.write_text("fn greet() { bad(1); }" if ext == "rs" else "bad(1)\n")
        files.append(str(p))
    config = tmp_path / "rules.yaml"
    config.write_text("rules:\n  no-bad:\n    find: bad($X)\n    message: bad call\n")
    paths = files if scope == "file" else [str(tmp_path / "*.*") if scope == "glob" else str(tmp_path)]
    assert {v["file"] for v in json.loads(check(paths=paths, config=str(config), mode=mode))} == set(files)
    assert {v["file"] for v in json.loads(check(paths=[str(tmp_path)], config=str(config), mode=mode, language="rust"))} == {files[-1]}


@pytest.mark.parametrize("mode", ["lint", "policy"])
def test_check_mixed_language_flows(tmp_path, mode):
    import yaml

    sources = {
        "py": ("python", "def run():\n    x = source()\n    sink(x)\n"),
        "tsx": ("typescript", "function run() { const tag = <div/>; const x = source(); sink(x); }"),
        "rs": ("rust", "fn run() { let x = source(); sink(x); }"),
    }
    for ext, (_, source) in sources.items():
        (tmp_path / f"example.{ext}").write_text(source)
    config = tmp_path / "rules.yaml"
    config.write_text(yaml.safe_dump({"rules": {
        language: {"language": language, "flows-from": "source()", "flows-to": "sink($X)"}
        for language, _ in sources.values()
    }}))
    violations = json.loads(check(paths=[str(tmp_path)], config=str(config), mode=mode))
    assert {(v["rule"], v["file"]) for v in violations} == {
        (language, str(tmp_path / f"example.{ext}")) for ext, (language, _) in sources.items()
    }


@pytest.mark.parametrize("scope", ["directory", "glob"])
def test_search_summary_preserves_project_hierarchy(tmp_path, scope):
    (tmp_path / "pyproject.toml").touch()
    package = tmp_path / "pkg"
    package.mkdir()
    p = package / "example.py"
    p.write_text("class Greeter:\n    def greet(self):\n        pass\n")
    targets = {
        "directory": tmp_path,
        "glob": tmp_path / "**/*.py",
    }

    result = search(mode="summary", files=[str(targets[scope])], output="summary")

    assert "class Greeter" in result
    assert "  def greet" in result


def test_mcp_impact_routes_output_mode(monkeypatch):
    from importlib import import_module
    from emend.transform.impact import ImpactResult

    analyze_module = import_module("emend.mcp.analyze")
    monkeypatch.setattr(
        analyze_module,
        "find_impact",
        lambda **_kwargs: ImpactResult([], [], ["test_a.py::test_changed"], []),
    )

    assert json.loads(analyze_module.impact(selector="a.py::changed", output="tests")) == {
        "impacted_tests": ["test_a.py::test_changed"]
    }


def test_search_summary_empty_glob_returns_empty(tmp_path):
    assert search(
        mode="summary", files=[str(tmp_path / "*.py")], output="summary",
    ) == ""


def test_auto_pattern_keeps_all_explicit_file_scopes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for i in range(3):
        (tmp_path / f"s{i}.py").write_text(f"run({i})\n")
    result = search(mode="auto", query="run($X)", files=["s0.py", "s1.py"], output="count")
    assert result == "2"
    result = search(query="run($X)", files=["s0.py", ".", "*.py"], output="json")
    assert [m["code"] for m in json.loads(result)["matches"]] == ["run(0)", "run(1)", "run(2)"]


def test_summary_shares_cli_depth_and_selector_for_single_and_mixed_scopes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "one.py").write_text("class Client:\n    def send(self): pass\nclass Ignored: pass\n")
    (tmp_path / "two.lean").write_text("namespace Foo\ntheorem wins : True := trivial\nend Foo\n")
    shallow = search(mode="summary", query="Client", files=["one.py"], depth="1")
    assert "Client" in shallow and "send" not in shallow and "Ignored" not in shallow
    outline = search(mode="summary", files=["one.py", "two.lean", "*.py"], output="summary::flat")
    assert outline.count("def Client.send(") == 1 and "Foo.wins" in outline


@pytest.mark.parametrize("tool,options", [
    ("transform", {"within": "f"}),
    ("transform", {"selector": "sample.py::f"}),
    ("transform", {"apply": "yes"}),
    ("check", {"path": "other.py"}),
    ("check", {"paths": []}),
    ("check", {"paths": [""]}),
    ("check", {"paths": ["sample.py", "missing/*.py"]}),
    ("check", {"paths": ["sample.py"], "language": "rust"}),
    ("check", {"fix": "yes"}),
    ("check", {"kind": "matc"}),
])
def test_standard_tools_reject_ignored_scopes_before_writing(tmp_path, monkeypatch, tool, options):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".emend").mkdir()
    (tmp_path / ".emend/rules.yaml").write_text(
        "rules:\n  migrate:\n    match: old($X)\n    replace: new($X)\n    message: Update\n"
    )
    source = "def f(): old(1)\ndef g(): old(2)\n"
    path = tmp_path / "sample.py"
    path.write_text(source)
    args = (dict(operation="replace", path=path.name, pattern="old($X)", replacement="new($X)", apply=True)
            if tool == "transform" else dict(fix=True))
    with pytest.raises(ToolError):
        asyncio.run(mcp_app.call_tool(tool, args | options))
    assert path.read_text() == source


@pytest.mark.parametrize("kind", ["deadcode", "duplicate-code"])
def test_check_fix_does_not_run_pattern_rules_for_project_kinds(tmp_path, kind):
    config = tmp_path / "rules.yaml"
    config.write_text("rules:\n  migrate:\n    match: old($X)\n    replace: new($X)\n    message: Update\n")
    source = "old(1)\n"
    path = tmp_path / "sample.py"
    path.write_text(source)
    check(paths=[str(path)], config=str(config), kind=kind, fix=True)
    assert path.read_text() == source
    check(paths=[str(path)], config=str(config), kind="match", fix=True)
    assert path.read_text() == "new(1)\n"


def test_checks_skip_disabled_rules_and_policies_even_when_fixing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".emend").mkdir()
    (tmp_path / ".emend/rules.yaml").write_text(json.dumps({
        "rules": {
            "skip": {"find": "old($X)", "replace": "bad($X)", "enabled": False},
            "migrate": {"find": "other($X)", "replace": "new($X)"},
        },
        "policies": [
            {"name": "off", "enabled": False, "checks": [{"type": "structural", "pattern": "old($X)"}]},
            {"name": "notice", "checks": [{"type": "structural", "pattern": "other($X)"}]},
        ],
    }))
    file = tmp_path / "client.py"
    file.write_text("old(1)\nother(2)\n")
    for filters in ({"rule": "skip"}, {"rule": "off"}, {"rule": "notice", "mode": "lint"},
                    {"rule": "migrate", "mode": "policy"}, {"rule": "migrate", "kind": "flow"}):
        with pytest.raises(ToolError, match=filters["rule"]):
            asyncio.run(mcp_app.call_tool("check", dict(filters, fix=True)))
        assert file.read_text() == "old(1)\nother(2)\n"
    assert {r["rule"] for r in json.loads(check(fix=True))} == {"migrate", "notice"}
    assert file.read_text() == "old(1)\nnew(2)\n"
    assert json.loads(check()) == []


@pytest.mark.parametrize("invalid", [
    {"rules": {"broken": {"find": "old($X"}}},
    {"rules": {"broken": {"find": "old($X)", "within": None}}},
    {"rules": {"broken": {"find": "old($X)", "not_inside": []}}},
    {"rules": {"broken": {"find": "old($X)", "within": "def", "not-within": "class"}}},
    {"rules": {"broken": {"find": "old($X)", "where": "def", "inside": "def"}}},
    {"rules": {"broken": {"datalog": "?[x] := *missing_relation[x]"}}},
    {"rules": {"broken": {"datalog": {}}}},
    {"rules": {"broken": {"type-check": {"expected": "bool"}}}},
    {"rules": {"broken": {"find": "old($X)", "enabled": "false"}}},
    {"rules": {"broken": {"find": "old($X)", "files": []}}},
    {"rules": {"broken": {"find": "old($X)", "files": ["*.py", None]}}},
    {"rules": {"broken": {"find": "old($X)", "language": None}}},
    {"rules": {"broken": {"find": "old($X)", "replace": False}}},
    {"rules": {"broken": {"find": "old($X)", "replace": "", "not-where": "def"}}},
    {"policies": [{"name": "broken", "checks": [{"type": "structural", "pattern": "old($X"}]}]},
])
def test_unusable_rule_fails_before_migration(tmp_path, monkeypatch, invalid):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / ".emend/rules.yaml"
    config.parent.mkdir()
    rules = {**invalid.get("rules", {}), "migrate": {"find": "old($X)", "replace": "new($X)"}}
    config.write_text(json.dumps(dict(invalid, rules=rules)))
    path = tmp_path / "client.py"
    path.write_text("old(1)\n")
    with pytest.raises(ToolError, match="broken"):
        asyncio.run(mcp_app.call_tool("check", {"fix": True}))
    assert path.read_text() == "old(1)\n"


@pytest.mark.parametrize("key", ["file", "files"])
def test_constrain_migrations_to_included_files_minus_exclusions(tmp_path, monkeypatch, key):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / ".emend/rules.yaml"
    config.parent.mkdir()
    sources = ["src/app.py", "src/generated.py", "src/skip.py", "other.py"]
    for name in sources:
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("old(1)\n")
    config.write_text(json.dumps({
        "exclude-paths": ["src/generated.py"],
        "rules": {"upgrade": {"find": "old($X)", "replace": "fresh($X)",
                              key: "src/**", "exclude-paths": ["src/skip.py"]}},
    }))
    for mode in ("all", "lint", "policy"):
        hit, = json.loads(check(mode=mode))
        assert Path(hit["file"]).resolve() == tmp_path / "src/app.py"
    check(fix=True)
    assert [(tmp_path / file).read_text() for file in sources] == ["fresh(1)\n"] + ["old(1)\n"] * 3


def test_check_routes_each_rule_to_one_engine(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "demo.py").write_text("old(1)\n")
    config = tmp_path / ".emend/rules.yaml"
    config.parent.mkdir()
    rules = {
        "migration": {"find": "old($X)", "message": "Update the call"},
        "audit": {"datalog": '?[file, line, message] <- [["demo.py", 1, "Audit this file"]]'},
    }
    policy = {"name": "notice", "checks": [{"type": "structural", "pattern": "old($X)"}]}

    def rows(**filters):
        return sorted((r["rule"], r["kind"]) for r in json.loads(check(**filters)))

    config.write_text(json.dumps({"rules": rules}))
    assert rows() == [("audit", "datalog"), ("migration", "match")]
    assert rows(mode="lint") == [("migration", "match")]
    assert rows(mode="policy") == [("audit", "datalog"), ("migration", "structural")]
    assert rows(kind="structural") == [("migration", "structural")]
    assert rows(rule="audit") == rows(kind="datalog") == [("audit", "datalog")]
    config.write_text(json.dumps({"rules": rules, "policies": [policy]}))
    assert rows() == [("audit", "datalog"), ("migration", "match"), ("notice", "structural")]
    assert rows(kind="datalog") == [("audit", "datalog")]


@pytest.mark.parametrize("field", ["within", "inside", "where"])
def test_migration_respects_positive_scope_in_reports_and_fixes(tmp_path, monkeypatch, field):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "client.py"
    source = "def keep():\n    old(1)\n\ndef test_run():\n    old(2)\n"
    path.write_text(source)
    config = tmp_path / ".emend/rules.yaml"
    config.parent.mkdir()
    rule = {"find": "old($X)", "replace": "fresh($X)", field: "{tests}"}
    config.write_text(json.dumps({"macros": {"tests": "def test_*"}, "rules": {"upgrade": rule}}))
    for mode in ("all", "lint", "policy"):
        hit, = json.loads(check(mode=mode))
        assert (hit["line"], hit["col"]) == (5, 4)
    assert path.read_text() == source
    check(fix=True)
    assert path.read_text() == source.replace("old(2)", "fresh(2)")
    assert json.loads(check()) == []


def test_transform_replace_dry_run(tmp_path):
    p = tmp_path / "example.py"
    p.write_text("print('hello')\n")

    result = transform(
        operation="replace",
        pattern="print($X)",
        replacement="log($X)",
        path=str(p),
        apply=False,
    )
    assert "dry-run" in result.lower()
    assert "print('hello')" in p.read_text()
    with pytest.raises(ValueError, match="requires a type oracle"):
        transform(operation="replace", pattern="print($X:type[int])",
                  replacement="log($X)", path=str(p), apply=True)
    assert p.read_text() == "print('hello')\n"


@pytest.mark.parametrize("value", ["def greet(name): return 10", ""])
def test_edit_without_component_returns_actionable_error(tmp_path, value):
    path = tmp_path / "sample.py"
    original = "def greet(name): return name\n"
    path.write_text(original)
    reply = transform(operation="edit", selector=f"{path}::greet",
                      value=value, apply=True)
    assert "[body]" in json.loads(reply)["error"]
    assert path.read_text() == original


def test_transform_edit_apply(tmp_path):
    p = tmp_path / "example.py"
    p.write_text("def greet(name: str) -> str:\n    return f'Hello, {name}'\n")

    transform(
        operation="edit",
        selector=f"{p}::greet[returns]",
        value="str | None",
        apply=True,
    )
    assert "str | None" in p.read_text()


@pytest.mark.parametrize(
    ("transport", "expected"),
    [
        ("stdio", {"transport": "stdio"}),
        ("sse", {"transport": "sse", "port": 8765}),
    ],
)
def test_run_server_starts_v2_transport(monkeypatch, transport, expected):
    import emend.mcp.dispatch as dispatch

    run = Mock()
    monkeypatch.setattr(dispatch.mcp_app, "run", run)

    dispatch.run_server(transport=transport, port=8765)

    run.assert_called_once_with(**expected)


def test_references_refs_mode(tmp_path):
    (tmp_path / ".emend").mkdir()
    p = tmp_path / "example.py"
    p.write_text("def greet():\n    pass\n\ngreet()\n")

    result = references(kind="all", selector=f"{p}::greet", project=str(tmp_path))
    data = json.loads(result)
    assert len(data) >= 2


def test_references_calls_mode(tmp_path):
    (tmp_path / ".emend").mkdir()
    p = tmp_path / "example.py"
    p.write_text("def greet():\n    pass\n\ndef caller():\n    greet()\n")

    result = references(kind="calls", selector=f"{p}::greet", project=str(tmp_path))
    data = json.loads(result)
    assert len(data) == 1 and data[0]["line"] == 5 and data[0]["file_path"] == str(p)


def test_analyze_graph_mode(tmp_path):
    (tmp_path / ".emend").mkdir()
    p = tmp_path / "example.py"
    p.write_text("def foo():\n    bar()\n\ndef bar():\n    pass\n")

    result = analyze(mode="graph", file_path=str(p), format="json", project=str(tmp_path))
    data = json.loads(result)
    assert isinstance(data, dict)


def test_analyze_deadcode_mode(tmp_path):
    (tmp_path / ".emend").mkdir()
    p = tmp_path / "example.py"
    p.write_text("def used():\n    pass\n")

    result = analyze(
        mode="deadcode",
        path=str(tmp_path),
        no_last_reference=True,
    )
    data = json.loads(result)
    assert isinstance(data, list)


def test_deadcode_config_can_disable_new_defaults(tmp_path):
    from emend.mcp.analyze import deadcode

    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        "[project]\nname = 'sample'\nversion = '0'\n"
    )
    (project / "orphan.py").write_text(
        "def _private_unused():\n    return 1\n"
    )
    config = project / "rules.yaml"
    config.write_text(
        "deadcode:\n"
        "  enabled: true\n"
        "  include-private: false\n"
        "  unused-modules: false\n"
    )

    data = json.loads(deadcode(
        path=str(project),
        config=str(config),
        no_last_reference=True,
    ))
    assert data == []


@pytest.fixture
def trace_target(tmp_path):
    p = tmp_path / "example.py"
    p.write_text(
        "def run_query(cursor, query):\n"
        "    cursor.execute(query)\n"
        "\n"
        "def handle_request(request, cursor):\n"
        "    name = request.args.get('name')\n"
        "    run_query(cursor, name)\n"
    )
    return p


@pytest.mark.parametrize(
    "invoke",
    [
        pytest.param(lambda path, **kwargs: trace_analysis(path=path, **kwargs), id="focused"),
        pytest.param(
            lambda path, **kwargs: analyze(mode="trace", path=path, **kwargs),
            id="unified",
        ),
    ],
)
def test_trace_adapters_interprocedural_include_engine(trace_target, invoke):
    result = invoke(
        str(trace_target),
        from_pattern="request.args.get($X)",
        to_pattern="cursor.execute($Q)",
        interprocedural=True,
    )
    data = json.loads(result)

    assert data["violations"]
    assert all(v["engine"] == "occurrence" for v in data["violations"])


def test_check_unified_rules(tmp_path):
    config_dir = tmp_path / ".emend"
    config_dir.mkdir()
    (config_dir / "rules.yaml").write_text(
        "rules:\n"
        "  no-print:\n"
        "    match: \"print($X)\"\n"
        "    message: \"Use logging\"\n"
    )
    p = tmp_path / "example.py"
    p.write_text("print('x')\n")

    result = check(paths=[str(tmp_path)], config=str(config_dir / "rules.yaml"))
    data = json.loads(result)
    assert data[0]["rule"] == "no-print"


def test_check_missing_rules_returns_json_error(monkeypatch, tmp_path):
    # No .emend/rules.yaml exists: the tool must return a clean JSON error
    # instead of letting FileNotFoundError propagate to the MCP client.
    monkeypatch.chdir(tmp_path)
    p = tmp_path / "example.py"
    p.write_text("print('x')\n")

    result = check(paths=[str(tmp_path)], config=None)
    data = json.loads(result)
    assert isinstance(data, dict)
    assert "error" in data


def test_check_file_scopes_use_common_parent_as_project(monkeypatch, tmp_path):
    import emend.checks

    left = tmp_path / "pkg" / "left.py"
    right = tmp_path / "pkg" / "nested" / "right.py"
    right.parent.mkdir(parents=True)
    left.write_text("x = 1\n")
    right.write_text("y = 2\n")
    captured = {}

    def fake_run_checks(file_paths, **kwargs):
        captured["project_path"] = kwargs["project_path"]
        return []

    monkeypatch.setattr(emend.checks, "run_checks", fake_run_checks)
    assert json.loads(check(paths=[str(left), str(right)])) == []
    assert captured["project_path"] == str(left.parent)


def test_facts_query_guided_symbols(tmp_path):
    configure_profile(profile="expert")
    (tmp_path / ".emend").mkdir()
    p = tmp_path / "example.py"
    p.write_text("def foo(): pass\ndef bar(): foo()\ndef baz(): foo()\n")

    result = facts_query(
        fact_type="symbols",
        project=str(tmp_path),
    )
    data = json.loads(result)
    assert isinstance(data, list)
    names = {entry["name"] for entry in data}
    assert "foo" in names
    assert "bar" in names
    results = facts_query(project=str(tmp_path), fact_type="calls", symbol="example.foo",
                          transitive=True, limit=1)
    assert json.loads(results)["transitive_callers"] == ["example.bar"]


def test_mappings_read_write(monkeypatch, tmp_path):
    configure_profile(profile="expert")
    monkeypatch.chdir(tmp_path)
    entry = {
        "source_project": "svc-a",
        "source_identifier": "UserService",
        "target_project": "svc-b",
        "target_identifier": "AccountService",
    }
    write_result = mappings(operation="write", kind="mapping", op="add", entry=entry)
    write_data = json.loads(write_result)
    assert write_data["source_identifier"] == "UserService"

    read_result = mappings(operation="read", kind="mapping", query="UserService")
    read_data = json.loads(read_result)
    assert len(read_data) >= 1


def test_mapping_filters_apply_to_exact_identifiers_and_deletes(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    entry = dict(source_project="src", source_identifier="Client.send", target_identifier="POST /send")
    for target in ("a", "b"):
        mappings("write", op="add", entry={**entry, "target_project": target})

    def read(**options):
        return json.loads(mappings("read", query="Client.send", options=options))

    assert len(read(limit=1)) == 1
    assert [m["target_project"] for m in read(target_project="b")] == ["b"]
    assert read(direction="target") == []
    assert read(relationship="calls") == []
    assert read(project="other") == []
    assert "error" in read(projet="typo")
    for extra in ({"target_projet": "b"}, {"target_project": ""}):
        assert "error" in json.loads(mappings("write", op="delete", entry={**entry, **extra}))
    assert "error" in json.loads(mappings("write", op="delete", entry=entry, options={"target_project": "b"}))
    assert "error" in json.loads(mappings("write", op="add", entry={**entry, "target_project": "c", "confidence": 2}))
    assert len(read()) == 2
    result = mappings("write", op="delete", entry={**entry, "target_project": "b"})
    assert json.loads(result)["deleted"]
    assert [m["target_project"] for m in read()] == ["a"]
    again = {**read()[0], "target_project": "c", "confidence": 0}
    assert json.loads(mappings("write", op="add", entry=again)) == again


def test_module_mapping_rejects_extra_deletion_filters(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    key = {"module_prefix": "app"}
    record = {**key, "local_path": str(tmp_path), "metadata": {"test": 1}}
    assert json.loads(mappings("write", "module", op="add", entry=record))["metadata"] == {"test": 1}
    assert "error" in json.loads(mappings("write", "module", op="delete", entry=record))
    assert json.loads(mappings("write", "module", op="delete", entry=key))["deleted"]


def test_module_read_resolves_local_paths_without_fetching_repositories(tmp_path, monkeypatch):
    from emend import knowledge

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(knowledge, "_ensure_repo_cloned", lambda *a, **kw: pytest.fail("unexpected checkout"))
    mappings("write", "module", op="add", entry={"module_prefix": "net", "repo": "org/name"})
    assert json.loads(mappings("read", "module", query="net.api"))["repo"] == "org/name"
    mappings("write", "module", op="add", entry={"module_prefix": "app", "local_path": str(tmp_path)})
    (tmp_path / "api.py").write_text("")
    assert json.loads(mappings("read", "module", query="app.api"))["resolved_path"] == str(tmp_path / "api.py")


def test_grammar_and_cookbook_default_returns_toc():
    result = grammar_and_cookbook()
    assert 'section="<name>"' in result
    assert "selectors" in result
    assert "patterns" in result
    assert "commands" in result
    assert "recipes" in result


def test_grammar_and_cookbook_all_returns_full_document():
    result = grammar_and_cookbook(section="all")
    assert "Selector syntax" in result
    assert "Pattern syntax" in result
    assert "Cookbook recipes" in result
    assert "emend find" in result
    assert "emend edit replace" in result


def test_grammar_and_cookbook_facts_section():
    """section='facts' must return the Fact graph section, not 'Unknown section'."""
    result = grammar_and_cookbook(section="facts")
    assert "Unknown section" not in result
    assert "facts_query" in result.lower() or "fact graph" in result.lower()


def test_trace_analysis_unknown_preset_returns_json_error(tmp_path):
    """Unknown preset should return a JSON error, not raise ValueError."""
    p = tmp_path / "example.py"
    p.write_text("x = 1\n")
    result = trace_analysis(path=str(p), preset="nonexistent_preset_xyz")
    data = json.loads(result)
    assert "error" in data
    assert "nonexistent_preset_xyz" in data["error"].lower() or "unknown" in data["error"].lower()


def test_trace_analysis_intraprocedural_reports_exact_violation_contract(tmp_path):
    p = tmp_path / "example.py"
    p.write_text(
        "def handler(request, cursor):\n"
        "    name = request.args.get('name')\n"
        "    cursor.execute(name)\n"
    )
    result = trace_analysis(
        path=str(p),
        from_pattern="request.args.get($X)",
        to_pattern="cursor.execute($Q)",
        interprocedural=False,
    )
    data = json.loads(result)
    assert len(data) == 1
    assert data[0]["label"] == "inline"
    assert data[0]["engine"] == "occurrence"
    assert data[0]["sink_pattern"] == "cursor.execute($Q)"


def test_analyze_duplicates_delegates_explicit_contract(monkeypatch, tmp_path):
    """The unified adapter must not confuse impact depth with duplicate limit."""
    from importlib import import_module

    (tmp_path / "example.py").write_text("def foo():\n    pass\n")
    assert json.loads(analyze(mode="duplicates", path=str(tmp_path))) == []

    analyze_module = import_module("emend.mcp.analyze")
    duplicate_query = Mock(return_value="[]")
    monkeypatch.setattr(analyze_module, "duplicates_analysis", duplicate_query)

    assert json.loads(analyze(mode="duplicates", path=str(tmp_path), max_depth=99)) == []
    duplicate_query.assert_called_once_with(
        path=str(tmp_path),
        mode="all",
        file_path=None,
        min_lines=5,
        min_score=0.0,
        cross_file=True,
    )


def test_mcp_help():
    """The mcp command --help should work."""
    result = subprocess.run(
        [sys.executable, "-m", "emend.cli", "mcp", "--help"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "MCP" in result.stdout or "mcp" in result.stdout.lower()


class TestMapReadWriteTools:
    """``map_read`` / ``map_write`` MCP tools over the mapping store."""

    def test_map_write_add_and_read_mapping(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".emend" / "cache").mkdir(parents=True)

        from emend.mcp import map_read, map_write

        result = map_write(
            kind="mapping", op="add",
            entry={
                "source_project": "user-svc",
                "source_identifier": "UserService.create_user",
                "target_project": "gateway",
                "target_identifier": "POST /users",
                "relationship": "implements",
                "evidence": "The create_user method handles POST /users requests.",
            },
        )
        data = json.loads(result)
        assert data["source_identifier"] == "UserService.create_user"

        search_result = map_read(kind="mapping", query="create_user")
        results = json.loads(search_result)
        assert len(results) >= 1

        # Exact identifier lookup via query (no spaces → exact lookup)
        lookup_result = map_read(kind="mapping", query="UserService.create_user")
        results = json.loads(lookup_result)
        assert len(results) >= 1

    def test_map_write_delete(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".emend" / "cache").mkdir(parents=True)

        from emend.mcp import map_read, map_write

        map_write(
            kind="mapping", op="add",
            entry={
                "source_project": "svc",
                "source_identifier": "Foo.bar",
                "target_project": "gw",
                "target_identifier": "POST /foo",
            },
        )

        result = map_write(
            kind="mapping", op="delete",
            entry={"source_identifier": "Foo.bar"},
        )
        data = json.loads(result)
        assert data["deleted"] is True

        results = json.loads(map_read(kind="mapping", query="Foo"))
        assert len(results) == 0


def test_project_rewrites_reject_unhandled_filter_before_any_write(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "example.py"
    source = "def f():\n    old(1)\n\ndef g():\n    old(2)\n"
    path.write_text(source)
    for where in ("@decorator", "wrapper($X)", " "):
        with pytest.raises((ValueError, ToolError), match="where"):
            transform("replace", path=path.name, pattern="old($X)", replacement="new_api($X)",
                      where=where, apply=True)
        assert path.read_text() == source
    transform("replace", path=path.name, pattern="old($X)", replacement="new_api($X)", where="f", apply=True)
    assert path.read_text() == source.replace("old(1)", "new_api(1)")


def test_project_rewrites_do_not_silently_skip_unsupported_replacements(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sources = {"one.py": 'old("a")\n', "two.py": "old(2)\n"}
    for name, text in sources.items():
        (tmp_path / name).write_text(text)
    with pytest.raises((ValueError, ToolError), match="content"):
        transform("replace", path="*.py", pattern="old($X)", replacement='new_api("${X.content}")', apply=True)
    for name, text in sources.items():
        assert (tmp_path / name).read_text() == text


def test_mcp_graph_scopes_transitive_edges_to_the_selected_language(tmp_path, monkeypatch):
    from emend.mcp.analyze import graph

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".emend").mkdir()
    (tmp_path / "lib.py").write_text(
        "def root(): return middle()\ndef middle(): return leaf()\ndef leaf(): return root()\n"
    )
    (tmp_path / "lib.ts").write_text(
        "function root(){ return extra(); }\nfunction extra(){ return root(); }\n"
    )

    def edges(direction, depth=None):
        report = json.loads(graph(symbol="lib.py::root", direction=direction, transitive=True, depth=depth))
        return [(e["caller"], e["callee"]) for e in report["edges"]]

    expected = [("lib.root", "lib.middle"), ("lib.middle", "lib.leaf"), ("lib.leaf", "lib.root")]
    assert edges("callees", 2) == expected[:2]
    assert edges("callers", 2) == expected[::-1][:2]
    assert edges("both") == expected[::-1]
