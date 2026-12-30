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
def _core_profile():
    configure_profile(profile="core")
    yield
    configure_profile(profile="core")


def _agent_tools():
    configure_profile("agent")
    return {t.name: t.fn for t in mcp_app._tool_manager.list_tools()}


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
                   dict(tools=["search", "searhc"]), dict(profile="agent", tools=["mappings"]),
                   dict(tools=[])):
        with pytest.raises(ValueError):
            configure_profile(**params)
        assert active() == ["search"]
        with pytest.raises(ValueError):
            dump_schema(**params)


def test_tool_subset_can_identify_a_profile_but_cannot_widen_one():
    def schema(tools, profile=None):
        return {t["name"]: t["inputSchema"] for t in json.loads(dump_schema(profile, tools))["tools"]}

    assert schema(["read", "search"]) == schema(["read", "search"], "agent")
    assert schema(["search"]) == schema(["search"], "core")
    assert schema(["mappings", "search"]) == schema(["mappings", "search"], "expert")
    with pytest.raises(ValueError, match="mappings"):
        schema(["mappings"], "core")
    with pytest.raises(ValueError, match="profile"):
        schema(["read", "transform"])


def test_compact_project_tools_are_typed_and_preserve_general_tools():
    standard = json.loads(dump_schema())
    configure_profile("agent")
    schema = {t["name"]: t["inputSchema"] for t in json.loads(dump_schema("agent"))["tools"]}
    assert set(schema) == {"search", "read", "references", "rewrite", "edit", "set_component", "rename", "check"}
    published = asyncio.run(mcp_app.list_tools())
    assert schema == {t.name: t.input_schema for t in published}
    assert {t.name for t in published if t.annotations.read_only_hint} == {"read", "search", "references", "check"}
    assert sum(len(s["properties"]) for s in schema.values()) <= 24
    assert all(s["additionalProperties"] is False for s in schema.values())
    assert set(schema["rewrite"]["required"]) == {"path", "pattern", "replacement"}
    assert set(schema["edit"]["required"]) == {"path", "old", "new"}
    assert set(schema["set_component"]["required"]) == {"selector", "value"}
    assert schema["rename"]["properties"]["apply"]["default"] is False
    assert "fix" not in schema["check"]["properties"]
    assert json.loads(dump_schema()) == standard
    configure_profile("agent", tools=["search"])
    assert [t.name for t in asyncio.run(mcp_app.list_tools())] == ["search"]
    configure_profile("core")
    assert "where" in mcp_app._tool_manager.get_tool("search").parameters["properties"]


def test_project_agent_inspects_and_edits_via_existing_operations(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".emend").mkdir()
    path = tmp_path / "sample.py"
    original = "def greet(name):\n    return str(name)\n\nprint(greet(1))\n"
    path.write_text(original)
    assert "sample.py::greet" in search(mode="symbol", query="greet")
    tools = _agent_tools()
    selector = "sample.py::greet"
    assert selector in tools["search"](query="greet")
    assert "return str(name)" in tools["search"](query=selector)
    assert "greet(1)" in tools["search"](query="greet($A)", mode="code", path="sample.py")
    assert "greet" in tools["search"](query="sample.py", mode="summary")
    assert "sample.py" in tools["references"](selector)
    fallback = tools["check"]()
    assert "No .emend/rules.yaml" in fallback and "Parsed 1 file." in fallback
    with pytest.raises(ToolError, match="body"):
        tools["set_component"](selector, "return name", apply=True)
    assert "return name" in tools["set_component"](selector + "[body]", "return name")
    assert "welcome(1)" in tools["rename"](selector, "welcome")
    rewrite = dict(path="sample.py", pattern="greet($X)", replacement="welcome($X)")
    assert "welcome(1)" in tools["rewrite"](**rewrite)
    assert path.read_text() == original
    tools["rewrite"](**rewrite, apply=True)
    assert path.read_text() == original.replace("greet(1)", "welcome(1)")


@pytest.mark.parametrize("extension,comment,definition,body,client", [
    ("py", "#", "def plus(x):\n    return x + 1", "return x + 2",
     "from helpers import plus\nresult = plus(3)"),
    ("rs", "//", "pub fn plus(x: i32) -> i32 { x + 1 }", "x + 2",
     "mod helpers;\nuse helpers::plus;\nfn main() { let _ = plus(3); }"),
    ("ts", "//", "export function plus(x: number) { return x + 1; }", "return x + 2;",
     'import { plus } from "./helpers";\nconst result = plus(3);'),
])
def test_agent_symbol_edits_follow_references_across_line_endings(
    tmp_path, monkeypatch, extension, comment, definition, body, client,
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".emend").mkdir()
    tools = _agent_tools()
    helper = Path(f"helpers.{extension}")
    caller = Path(f"client.{extension}")
    # Byte offsets must still address the disk version after a CRLF and a
    # non-ASCII comment. A lone CR must end that comment in both files.
    prefix = f"{comment} note\r\n{comment} plus café\r".encode()
    helper.write_bytes(prefix + definition.replace("\n", "\r").encode() + b"\r")
    caller.write_bytes(prefix + client.replace("\n", "\r").encode() + b"\r")
    selector = f"{helper}::plus"
    assert selector == tools["search"]("plus")
    assert caller.name in tools["references"](selector, kind="calls")
    tools["set_component"](selector + "[body]", body, apply=True)
    updated = definition.replace("x + 1", "x + 2").replace("\n", "\r").encode() + b"\r"
    original = client.replace("\n", "\r").encode() + b"\r"
    preview = tools["rename"](selector, "increment")
    assert "increment(3)" in preview and "No newline" not in preview
    assert helper.read_bytes() == prefix + updated
    assert caller.read_bytes() == prefix + original
    tools["rename"](selector, "increment", apply=True)
    assert helper.read_bytes() == prefix + updated.replace(b"plus", b"increment")
    assert caller.read_bytes() == prefix + original.replace(b"plus", b"increment")
    assert caller.name in tools["references"](f"{helper}::increment", kind="calls")


def test_project_agent_reads_whole_pages_and_rejects_ambiguous_or_invalid_edits(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    tools = _agent_tools()
    path = tmp_path / "long.py"
    source = 'title = "' + ("α" * 4800) + '"\nold(1)\nold(2)\n'
    before = source.replace("\n", "\r\n").encode()
    path.write_bytes(before)
    first, marker = tools["read"](path.name).rsplit("\n", 1)
    assert len(first) < 4000 and f"offset={len(first)}" in marker
    assert first + tools["read"](path.name, offset=len(first)) == source
    with pytest.raises(ToolError, match="supported source"):
        tools["read"]("missing.py")
    with pytest.raises(ToolError, match="2 occurrences"):
        tools["edit"](path.name, "old", "fresh", apply=True)
    with pytest.raises(ToolError, match="syntax"):
        tools["edit"](path.name, "old(1)", "fresh(", apply=True)
    assert path.read_bytes() == before
    tools["edit"](path.name, "old", "fresh", all_matches=True, apply=True)
    assert path.read_bytes() == before.replace(b"old", b"fresh")


def test_project_agent_bounds_large_searches_and_rejects_ignored_scope(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = "print(0)\n" * 550
    path = tmp_path / "large.py"
    path.write_text(source)
    configure_profile("agent")
    output = mcp_app._tool_manager.get_tool("search").fn(
        mode="code", query="print($X)", path="large.py")
    assert "truncated" in output.lower() and len(output) <= 4096
    kwargs = dict(path="large.py", pattern="print($X)", replacement="log($X)", apply=True)
    with pytest.raises(ToolError, match="where"):
        asyncio.run(mcp_app.call_tool("rewrite", {**kwargs, "where": "def f"}))
    assert path.read_text() == source


def test_agent_can_preview_across_files_without_creating_project_metadata(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("EMEND_ANALYSIS_CACHE_DIR", str(tmp_path / "private"))
    (project / "util.py").write_text("def greet(name): return name\n")
    (project / "web.py").write_text("from util import greet\nprint(greet('user'))\n")
    tools = _agent_tools()
    assert "web.py" in tools["references"]("util.py::greet")
    assert "welcome('user')" in tools["rename"]("util.py::greet", "welcome")
    assert "greet('user')" in (project / "web.py").read_text()
    assert not (project / ".emend").exists()


def test_agent_asks_for_a_symbol_selector_before_reference_lookup_or_rename(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "sample.py"
    path.write_text("def foo(): pass\n")
    tools = _agent_tools()
    with pytest.raises(ToolError, match="file.py::name"):
        tools["references"]("foo")
    with pytest.raises(ToolError, match="file.py::name"):
        tools["rename"]("sample.py", "other", apply=True)
    assert path.exists()
    assert "foo" in tools["search"](query="sample.py")


def test_agent_keeps_check_counts_and_confirms_rewrite_without_repeating_preview(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".emend").mkdir()
    (tmp_path / ".emend/rules.yaml").write_text(
        "rules:\n  old-api:\n    find: old($X)\n    message: Upgrade old calls\n")
    path = tmp_path / "client.py"
    path.write_text("def run(n):\n    return old(n) + old(n + 1)\n")
    tools = _agent_tools()
    report = tools["check"]("client.py")
    assert report.count("Upgrade old calls") == 1 and "2 ×" in report
    args = dict(path="client.py", pattern="old($X)", replacement="new($X)")
    assert "new(n) + new(n + 1)" in tools["rewrite"](**args)
    assert tools["rewrite"](**args, apply=True) == "2 replacement(s) applied."
    assert "new(n) + new(n + 1)" in path.read_text()
    assert tools["check"]("client.py") == "No violations."
    assert "No matches" in tools["rewrite"](**args, apply=True)


def test_project_agent_does_not_claim_to_have_checked_an_empty_scope(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    tools = _agent_tools()
    (tmp_path / ".emend").mkdir()
    (tmp_path / ".emend/rules.yaml").write_text(
        "rules:\n  old-api:\n    find: old($X)\n    message: Upgrade old calls\n")
    (tmp_path / "client.py").write_text("def greet(x):\n    return x\n")
    (tmp_path / "data.txt").write_text("old(1)\n")
    for path in ("missing.py", "*.rs", "data.txt"):
        with pytest.raises(ToolError, match="source"):
            tools["check"](path)
        with pytest.raises(ToolError, match="source"):
            tools["search"]("old($X)", path=path)
        with pytest.raises(ToolError, match="source"):
            tools["rewrite"](path, "old($X)", "new_api($X)", apply=True)
    for query in ("data.txt", "data.txt::old", "data.txt::old($X)"):
        with pytest.raises(ToolError, match="source"):
            tools["search"](query)
    assert (tmp_path / "data.txt").read_text() == "old(1)\n"
    with pytest.raises(ToolError, match="old-api"):
        tools["check"]("client.py", "old_api")
    assert tools["check"]("client.py", "old-api") == "No violations."
    with pytest.raises(ToolError, match="missing"):
        tools["references"]("client.py::missing")
    with pytest.raises(ToolError, match="missing"):
        tools["rename"]("client.py::missing", "fresh", apply=True)


def test_agent_checks_syntax_without_rules_and_reports_proposed_edit_location(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    tools = _agent_tools()
    source = "# heading\ndef λ():\n    pass\n"
    (tmp_path / "one.py").write_text(source)
    (tmp_path / "two.ts").write_text("let α = ;\n")
    report = tools["check"](".")
    assert "two.ts:1:7" in report and "one.py" not in report
    assert "Tree-sitter" in report and "rules.yaml" in report
    assert "No tests" in tools["check"]("one.py")
    with pytest.raises(ToolError, match="rules.yaml"):
        tools["check"]("one.py", rule="missing")
    with pytest.raises(ToolError, match="one.py:2:9"):
        tools["edit"]("one.py", "    pass\n", "", apply=True)
    assert (tmp_path / "one.py").read_text() == source


@pytest.mark.parametrize("name,source,reserved", [
    ("client.py", "def greet(x):\n    return x\n", "class"),
    ("client.rs", "fn greet(x: u32) -> u32 { x }\n", "match"),
    ("client.ts", "function greet(x: number) { return x; }\n", "function"),
])
def test_agent_rejects_reserved_rename_before_preview_or_apply(tmp_path, monkeypatch, name, source, reserved):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / name
    path.write_text(source)
    configure_profile("agent")
    rename = mcp_app._tool_manager.get_tool("rename").fn
    for apply in (False, True):
        with pytest.raises(ToolError, match="reserved"):
            rename(name + "::greet", reserved, apply=apply)
        assert path.read_text() == source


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


@pytest.mark.parametrize("extension,definition,client", [
    ("py", "def old(): pass\n", "from pkg.helpers import old\nold()\n"),
    ("ts", "export function old() {}\n", 'import {old} from "./pkg/helpers";\nold();\n'),
    ("rs", "pub fn old() {}\n", "mod pkg;\nuse pkg::helpers::old;\nfn main() { old(); }\n"),
])
def test_agent_nested_selectors_use_the_markerless_workspace(tmp_path, monkeypatch, extension, definition, client):
    from emend.project_config import find_project_root

    monkeypatch.chdir(tmp_path)
    (tmp_path / "pkg").mkdir()
    helper = Path(f"pkg/helpers.{extension}")
    caller = Path(f"main.{extension}")
    helper.write_text(definition)
    caller.write_text(client)
    configure_profile("agent")
    selector = f"{helper}::old"
    assert find_project_root(helper) == helper.resolve().parent

    async def exercise():
        result = await mcp_app.call_tool("references", dict(selector=selector))
        assert caller.name in result.content[0].text
        preview = await mcp_app.call_tool("rename", dict(selector=selector, to="updated"))
        assert caller.name in preview.content[0].text and caller.read_text() == client
        await mcp_app.call_tool("rename", dict(selector=selector, to="updated", apply=True))

    asyncio.run(exercise())
    assert caller.read_text() == client.replace("old", "updated")
    assert helper.read_text() == definition.replace("old", "updated")
    assert find_project_root(helper) == helper.resolve().parent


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


@pytest.mark.parametrize("extension,source,pattern,replacement", [
    ("py", "def use(n): return old(n)\n", "old($X)", "new_api($X)"),
    ("rs", "fn use_it(n: i32) -> i32 { old(n) }\n", "old($X)", "new_api($X)"),
    ("ts", "function use(n: number) { return old(n); }\n", "old($X)", "new_api($X)"),
    ("lean", "def result : Nat := old 0\n", "old $X", "new_api $X"),
])
def test_mcp_pattern_scopes_respect_source_extensions(tmp_path, monkeypatch, extension, source, pattern, replacement):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "src"
    src.mkdir()
    path = src / f"Client.{extension}"
    path.write_text(source)
    tools = _agent_tools()
    for scope in ("src", f"src/*.{extension}"):
        assert path.name in tools["search"](query=pattern, mode="code", path=scope)
        assert "new_api" in tools["rewrite"](scope, pattern, replacement)
        assert path.read_text() == source
    tools["rewrite"]("src", pattern, replacement, apply=True)
    assert path.read_text() == source.replace("old", "new_api")


def test_mixed_language_pattern_rewrites_require_explicit_scope_before_editing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    one, two = tmp_path / "one.py", tmp_path / "two.ts"
    one.write_text("old(1)\n")
    two.write_text("old(1);\n")
    tools = _agent_tools()
    preview = tools["search"]("old($X)", mode="code")
    assert one.name in preview and two.name in preview
    with pytest.raises(ToolError, match="glob"):
        tools["rewrite"](".", "old($X)", "new_api($X)", apply=True)
    assert one.read_text() == "old(1)\n" and two.read_text() == "old(1);\n"
    tools["rewrite"]("*.ts", "old($X)", "new_api($X)", apply=True)
    assert one.read_text() == "old(1)\n" and two.read_text() == "new_api(1);\n"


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


@pytest.mark.parametrize("ext,definition,use", [
    ("py", "def old(): pass", "from helpers import old\nold()"),
    ("rs", "pub fn old() {}", "mod helpers;\nfn main() { helpers::old(); }"),
    ("ts", "export function old() {}", 'import {old} from "./helpers";\nold();'),
])
def test_agent_will_not_rename_with_an_unreadable_caller(tmp_path, monkeypatch, ext, definition, use):
    from emend.analysis_store import AnalysisStore
    from emend.mcp.analyze import graph

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".emend").mkdir()
    tools = _agent_tools()
    helper, caller = Path(f"helpers.{ext}"), Path(f"client.{ext}")
    selector = f"{helper}::old"
    helper.write_text(definition)
    caller.write_text(use)
    assert caller.name in tools["references"](selector)
    broken = use.encode() + b"\n\xff"
    caller.write_bytes(broken)
    # A tolerant scan may already have published a partial index.
    AnalysisStore.open(tmp_path).query_facts()
    with pytest.raises(ToolError, match=caller.name):
        tools["references"](selector)
    with pytest.raises(ValueError, match=caller.name):
        references(selector)
    with pytest.raises(ValueError, match=caller.name):
        graph(symbol=selector)
    with pytest.raises(ValueError, match=caller.name):
        graph(file_path=str(helper))
    for apply in (False, True):
        with pytest.raises(ToolError, match=caller.name):
            tools["rename"](selector, "modern", apply=apply)
    assert helper.read_text() == definition and caller.read_bytes() == broken

    caller.write_text(use)
    Path("unrelated.css").write_bytes(b"\xff")
    assert caller.name in tools["references"](selector)
    tools["rename"](selector, "modern", apply=True)
    assert helper.read_text() == definition.replace("old", "modern")
    assert caller.read_text() == use.replace("old", "modern")


def test_agent_cannot_report_a_partial_directory_rewrite_or_check_as_complete(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".emend").mkdir()
    (tmp_path / ".emend/rules.yaml").write_text("rules:\n  upgrade:\n    find: old($X)\n    message: change\n")
    (tmp_path / "a.py").write_text("old(1)\n")
    (tmp_path / "b.py").write_bytes(b"\xffold(2)\n")
    tools = _agent_tools()
    with pytest.raises(ToolError, match="b.py"):
        tools["search"]("old($X)")
    with pytest.raises(ToolError, match="b.py"):
        tools["check"]()
    with pytest.raises(ToolError, match="b.py"):
        tools["rewrite"](".", "old($X)", "fresh($X)", apply=True)
    assert (tmp_path / "a.py").read_text() == "old(1)\n"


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


@pytest.mark.parametrize("filename,source", [
    ("sample.css", '.greet { content: "greet"; }\n'),
    ("sample.dl", 'greet("greet").\n'),
    ("sample.j2", '{{ greet("greet") }}\n'),
    ("sample.sql", "SELECT greet FROM users WHERE name = 'greet'; -- greet\n"),
])
def test_code_search_and_rewrite_match_embedded_identifiers(tmp_path, monkeypatch, filename, source):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / filename
    path.write_text(source)
    tools = _agent_tools()
    assert tools["search"]("greet", mode="code", path=filename) == f"{filename}:1 greet"
    assert tools["rewrite"](filename, "greet", "hello", apply=True) == "1 replacement(s) applied."
    assert path.read_text() == source.replace("greet", "hello", 1)


def test_literal_search_locates_text_for_edit_without_parsing_it_as_a_pattern(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    tools = _agent_tools()
    needle = "old.py::fetch($X)"
    (tmp_path / "client.py").write_text(f'# before\n# {needle}\n# after\n')
    (tmp_path / "src").mkdir()
    template = tmp_path / "src" / "view.j2"
    template.write_bytes(f"hello 🌐\r\n<a>{needle}</a>\r\n<footer/>".encode())
    assert tools["search"](needle, mode="text") == (
        f"client.py:2 # {needle}\nsrc/view.j2:2 <a>{needle}</a>"
    )
    block = f"<a>{needle}</a>\n<footer/>"
    assert tools["search"](block, mode="text", path="src") == f"src/view.j2:2 {block}"
    tools["edit"]("src/view.j2", block, "<footer/>", apply=True)
    assert tools["search"](needle, mode="text", path="src") == "No matches."
    assert template.read_bytes() == "hello 🌐\r\n<footer/>".encode()
    template.write_text("large " * 5000 + needle + "\n" + needle + "\n" + needle)
    hits = tools["search"](needle, mode="text", path="src")
    assert len(hits) < 300 and hits.count(needle) == 3 and f"view.j2:3 {needle}" in hits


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


@pytest.mark.parametrize("profile", ["agent", "core"])
def test_project_tools_over_stdio_across_registered_extensions(tmp_path, profile):
    from mcp import Client, StdioServerParameters
    from emend.language_registry import get_extensions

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

            count = 0
            for language, (source, pattern, replacement, old, new) in _LANGUAGE_EXAMPLES.items():
                expected = source.replace(old, new)
                rules.write_text(json.dumps({
                    "rules": {"upgrade": {"find": pattern, "replace": replacement, "message": "migrate"}},
                }))
                for ext in get_extensions(language):
                    path = tmp_path / ("example." + ext)
                    path.write_text(source)
                    if profile == "agent":
                        assert await call("read", path=path.name) == source
                        literal = dict(path=path.name, old=old, new=new)
                        assert new in await call("edit", **literal)
                        assert path.read_text() == source
                        assert "applied" in await call("edit", **literal, apply=True)
                        assert path.read_text() == expected
                        path.write_text(source)
                        scope = dict(path=path.name)
                        operation, options = "rewrite", {}
                    else:
                        scope = dict(files=[path.name])
                        operation, options = "transform", {"operation": "replace"}
                    assert path.name in await call("search", query=pattern, mode="code", **scope)
                    checks = scope if profile == "agent" else dict(paths=[path.name])
                    assert "upgrade" in await call("check", **checks)
                    edit = dict(path=path.name, pattern=pattern, replacement=replacement, **options)
                    assert new in await call(operation, **edit)
                    assert path.read_text() == source
                    assert "applied" in await call(operation, **edit, apply=True)
                    assert path.read_text() == expected
                    assert "upgrade" not in await call("check", **checks)
                    if profile == "core":
                        path.write_text(source)
                        assert "upgrade" in await call("check", **checks, fix=True)
                        assert path.read_text() == expected
                    count += 1
            if profile == "agent":
                rules.rename(rules.with_suffix(".disabled"))
                assert f"Parsed {count} files." in await call("check")
                assert (await call("search", query=".")).count("Module:") == count

    asyncio.run(exercise())


@pytest.mark.parametrize("language", _LANGUAGE_EXAMPLES)
def test_focused_file_tools_across_registered_extensions(tmp_path, monkeypatch, language):
    from argparse import Namespace
    from emend import pi
    from emend.language_registry import get_extensions
    from emend.mcp.file import file_server

    monkeypatch.chdir(tmp_path)
    source, pattern, replacement, old, new = _LANGUAGE_EXAMPLES[language]
    expected = source.replace(old, new)

    def propose(args, flags, folder):
        staged = folder / args.file
        app = file_server(staged, lambda: "checked")
        tools = {t.name: t.fn for t in app._tool_manager.list_tools()}
        assert source in tools["read"]()
        assert "checked" in tools["rewrite"](pattern, replacement)
        assert staged.read_text() == expected
        tools["undo"]()
        assert staged.read_text() == source
        tools["edit"](old, new)
        return {"status": "ok", "model": "test"}

    monkeypatch.setattr(pi, "_file_session", propose)
    for ext in get_extensions(language):
        path = tmp_path / ("example." + ext)
        path.write_text(source)
        args = Namespace(project=tmp_path, file=path.relative_to(tmp_path), apply=True,
                         model="test", thinking="low")
        result = pi.edit_file(args, "update", None)
        assert result["syntax_ok"] and result["applied"] and path.read_text() == expected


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
    agent = _agent_tools()["search"]
    assert "Foo.wins" in agent(".") and "send" in agent("one.py")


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
    assert _agent_tools()["check"]() == "No violations."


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
def test_unusable_rule_fails_both_profiles_before_migration(tmp_path, monkeypatch, invalid):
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
    with pytest.raises(ToolError, match="broken"):
        _agent_tools()["check"]()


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
    assert "Audit this file" in _agent_tools()["check"](rule="audit")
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
    assert _agent_tools()["check"]() == "No violations."


def test_agent_preview_delimits_both_sides_without_trailing_newlines(tmp_path):
    path = tmp_path / "sample.py"
    path.write_text("old(1)")
    preview = _agent_tools()["edit"](str(path), "old", "new")
    assert "-old(1)\n\\ No newline at end of file\n+new(1)\n\\ No newline at end of file\n" in preview
    assert path.read_text() == "old(1)"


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


@pytest.mark.parametrize("filename,source,expected", [
    ("page.j2", "{# renderItem(a) #}\n{{ renderItem(a) }} / {{ renderItem(b) }}",
     "{# renderItem(a) #}\n{{ drawItem(a) }} / {{ drawItem(b) }}"),
    ("plan.sql", "SELECT renderItem(x), renderItem(y), 'renderItem';", "SELECT drawItem(x), drawItem(y), 'renderItem';"),
    ("page.css", ".renderItem {} .renderItem:hover {} .renderItemList {}",
     ".drawItem {} .drawItem:hover {} .renderItemList {}"),
])
def test_file_hints_distinguish_structural_names_from_literal_matches(tmp_path, filename, source, expected):
    from emend.file_context import with_source
    from emend.mcp.file import file_server

    target = tmp_path / filename
    target.write_text(source)
    server = file_server(target, lambda: "checked")
    tools = {t.name: t.fn for t in server._tool_manager.list_tools()}
    prompt = with_source("Rename", target, source, assist=True)
    assert prompt.endswith(tools["read"]())
    assert "renderItem" in prompt.split("--- End of source ---")[-1]
    assert "2 identifiers" in prompt and "3 literal" in prompt
    assert with_source("Rename", target, source, assist=False).endswith(source)
    assert tools["rewrite"]("renderItem", "drawItem") == "Rewrote 2 sites.\nchecked"
    assert target.read_text() == expected
    assert tools["read"]() == expected


@pytest.mark.parametrize("filename,source", [
    ("client.py", "def run(n):\n    return old(1, n) + old(n + 1, 2)\n"),
    ("client.ts", "function run(n: number) { return old(1, n) + old(n + 1, 2); }\n"),
    ("client.rs", "fn run(n: i64) -> i64 { old(1, n) + old(n + 1, 2) }\n"),
])
def test_focused_structural_edits_and_undo(tmp_path, filename, source):
    from emend.mcp.file import file_server

    target = tmp_path / filename
    target.write_text(source)
    checks = []
    app = file_server(target, lambda: checks.append(1) or "ok")
    tools = {t.name: t.fn for t in app._tool_manager.list_tools()}
    assert set(tools) == {"read", "edit", "write", "undo", "rewrite"}
    assert "2 × old($A, $B)" in tools["read"]()
    assert source in tools["read"]()
    plain = file_server(target, lambda: "", assist=False)
    raw = {t.name: t.fn for t in plain._tool_manager.list_tools()}
    assert set(raw) == set(tools) - {"rewrite"}
    assert raw["read"]() == source
    assert "No matches" in tools["rewrite"]("missing($X)", "other($X)")
    assert not checks
    assert tools["rewrite"]("old($X, $Y)", "new_api($Y, $X)") == "Rewrote 2 sites.\nok"
    assert "new_api(n, 1) + new_api(2, n + 1)" in target.read_text()
    assert checks == [1]
    tools["undo"]()
    assert target.read_text() == source
    tools["edit"]("old", "other")
    assert "other" not in target.read_text()
    updated = source.replace("old", "newer")
    assert "ok" in tools["write"](updated) and target.read_text() == updated
    assert checks == [1, 1]


def test_focused_servers_reject_stray_fields_and_coerced_flags_before_work(tmp_path):
    from emend.mcp.file import file_server
    from emend.mcp.proof import proof_server
    target = tmp_path / "target.py"
    source = "old(1)\nold(2)\n"
    target.write_text(source)
    files = file_server(target, lambda: "checked")
    proofs = proof_server("Example.lean::test[proof]", [], inspect=True)
    for server in (files, proofs):
        for spec in asyncio.run(server.list_tools()):
            assert spec.input_schema["additionalProperties"] is False
            assert spec.output_schema is None
            with pytest.raises(ToolError, match="unexpected"):
                asyncio.run(server.call_tool(spec.name, {"unexpected": True}))
    with pytest.raises(ToolError):
        asyncio.run(files.call_tool("edit", dict(old="old", new="new_api", all_matches="yes")))
    assert target.read_text() == source


def test_file_edits_preserve_line_endings_and_reject_blank_matches(tmp_path):
    from emend.mcp.file import file_server
    target = tmp_path / "sample.py"
    source = b"def f(x):\r\n    return old(x)\r\n"
    target.write_bytes(source)
    app = file_server(target, lambda: "checked")
    tools = {t.name: t.fn for t in app._tool_manager.list_tools()}
    assert "No change" in tools["edit"]("", "new_api", True)
    assert "checked" in tools["edit"]("old", "new_api")
    assert target.read_bytes() == source.replace(b"old", b"new_api")
    tools["undo"]()
    assert "checked" in tools["rewrite"]("old($X)", "new_api($X)")
    assert target.read_bytes() == source.replace(b"old", b"new_api")
    tools["undo"]()
    assert "No change" in tools["write"](tools["read"]())
    assert target.read_bytes() == source


def test_literal_edits_need_a_unique_start_even_when_matches_overlap(tmp_path, monkeypatch):
    from emend.mcp.file import file_server

    monkeypatch.chdir(tmp_path)
    target = tmp_path / "message.py"
    original = 'message = "ababa"\n'
    target.write_text(original)
    project = _agent_tools()
    focused = file_server(target, lambda: "checked")
    tools = {t.name: t.fn for t in focused._tool_manager.list_tools()}

    for apply in (False, True):
        with pytest.raises(ToolError, match="overlap"):
            project["edit"](target.name, "aba", "x", apply=apply)
    assert "overlap" in tools["edit"]("aba", "x")
    assert "No matching edit" in tools["undo"]()
    assert target.read_text() == original
    # Explicit replace-all follows the usual left-to-right, non-overlapping rule.
    assert "checked" in tools["edit"]("aba", "x", all_matches=True)
    assert target.read_text() == 'message = "xba"\n'


def test_ambiguous_edit_explains_scope_before_overwriting_unrelated_text(tmp_path, monkeypatch):
    from emend.mcp.file import file_server
    from emend.pi import FILE_PROMPT

    monkeypatch.chdir(tmp_path)
    source = "SELECT part(x), part(y), 'part' FROM parts; -- part(z)\n"
    target = tmp_path / "sample.sql"
    target.write_text(source)
    project = _agent_tools()
    focused = file_server(target, lambda: "checked")
    tools = {t.name: t.fn for t in focused._tool_manager.list_tools()}
    with pytest.raises(ToolError) as err:
        project["edit"](target.name, "part", "piece", apply=True)
    message = tools["edit"]("part", "piece")
    assert str(err.value) == message
    for term in ("5 occurrences", "all_matches", "comments", "strings", "longer names"):
        assert term in message
    assert target.read_text() == project["read"](target.name) == source
    assert "final newline" in FILE_PROMPT
    project["rewrite"](target.name, "part", "piece", apply=True)
    assert target.read_text() == source.replace("part", "piece", 2)


@pytest.mark.parametrize("before,old,new", [
    (b"a = 1\rb = 2\n", "a = 1", "a = 1\n\n"),
    (b"a = 1\rskip = 0\n\nb = 2\n", "skip = 0\n", ""),
])
def test_mixed_endings_cannot_swallow_an_empty_line(tmp_path, monkeypatch, before, old, new):
    from emend.mcp.file import file_server

    monkeypatch.chdir(tmp_path)
    target = tmp_path / "lines.py"
    target.write_bytes(before)
    project = _agent_tools()
    focused = file_server(target, lambda: "checked")
    tools = {t.name: t.fn for t in focused._tool_manager.list_tools()}
    expected = target.read_text().replace(old, new)

    assert "checked" in tools["edit"](old, new)
    assert tools["read"]() == expected
    after = target.read_bytes()
    assert after.startswith(b"a = 1\r") and after.endswith(b"b = 2\n")
    tools["undo"]()
    assert target.read_bytes() == before
    assert "Preview only" in project["edit"](target.name, old, new)
    assert target.read_bytes() == before
    project["edit"](target.name, old, new, apply=True)
    assert project["read"](target.name) == expected
    assert target.read_bytes() == after


def test_focused_edits_respect_the_workspace_limit_before_publication(tmp_path):
    from emend.mcp.file import file_server
    target = tmp_path / "file.py"
    source = "old(0)\nold(0)\n"
    target.write_text(source)
    app = file_server(target, lambda: pytest.fail("oversize edit was applied"), max_bytes=20)
    tools = {t.name: t.fn for t in app._tool_manager.list_tools()}
    assert "limit" in tools["write"]("α" * 11)
    assert "limit" in tools["edit"]("old", "a_very_long_name", True)
    assert "limit" in tools["rewrite"]("old($X)", "a_very_long_name($X)")
    assert target.read_text() == source
    assert "No matching edit" in tools["undo"]()


@pytest.mark.parametrize("value", ["def greet(name): return 10", ""])
def test_edit_without_component_returns_actionable_error(tmp_path, value):
    path = tmp_path / "sample.py"
    original = "def greet(name): return name\n"
    path.write_text(original)
    reply = transform(operation="edit", selector=f"{path}::greet",
                      value=value, apply=True)
    assert "[body]" in json.loads(reply)["error"]
    assert path.read_text() == original


def test_paired_goal_retrieval_uses_lean_and_shares_common_premises(monkeypatch):
    from emend.mcp import proof

    context = {"X": "Type", "Y": "Type", "p": "A Y", "f": "X → Y", "h": "Continuous f"}
    def state(*goals):
        return dict(phase="initial", line=1, column=10,
                    goals=[dict(goal=g, hypotheses=context) for g in goals])
    original = state("B X ∧ C X")
    original["goals"][0]["conjuncts"] = ["B X", "C X"]
    monkeypatch.setattr(proof, "initial_proof_state", lambda sel, **kw: original)
    monkeypatch.setattr(proof, "verify_component_edit", lambda *a: pytest.fail("extra compiler call"))
    split = proof.opening_state(None)
    assert [g["case"] for g in split["goals"]] == ["left", "right"]
    catalog = [dict(name="Lib.trans", head="B", needs=["A", "Continuous"], type="demo",
                    transfer={"needs": [[1], [2]], "target": 0}),
               dict(name="Lib.finish", head="C", needs=["B"], type="demo", unary=True)]
    text = proof.recommendations(split, catalog)
    assert "after constructor" in text
    assert text.count("p : A Y") == 1
    assert "⊢ B X" in text and "⊢ C X" in text
    split["goals"][1]["values"] = {"p": "different"}
    assert proof.recommendations(split, catalog).count("p : A Y") == 2
    assert text.count("Lib.trans") == 1 and "Lib.finish" in text
    assert "B X using f" in text and "C X via" in text
    original = state("∃ _ : Unit, B X ∧ C X")
    assert proof.opening_state(None) == original


def test_proof_errors_use_the_submitted_proof_coordinates(monkeypatch):
    from types import SimpleNamespace
    from emend.mcp import proof

    details = dict(proof_start={"line": 71, "column": 12})
    report = SimpleNamespace(verified=False, details=details, diagnostics=[
        dict(severity="error", line=71, column=15, message="first"),
        dict(severity="error", line=72, column=3, message="second"),
        dict(severity="error", line=69, column=2, message="unrelated")])
    monkeypatch.setattr(proof, "verify_component_edit", lambda *a, **kw: report)
    result = proof.proof_server("Task.lean::t[proof]", [])._tool_manager.get_tool("prove").fn(
        "by skip\n   done")
    assert "proof 1:3 first" in result and "proof 2:3 second" in result
    assert "file 69:2 unrelated" in result


def test_lookup_caps_combined_results_and_keeps_local_hits_on_timeout(monkeypatch):
    from emend.mcp import proof

    local = [dict(name=f"Local.match{i}", type="True") for i in range(9)]
    library = {f"Imported.match{i}": f"imported.match{i}" for i in range(12)}
    monkeypatch.setattr(proof, "library_index", lambda p: library)
    monkeypatch.setattr(proof, "check_names", lambda p, names: "\n".join(s + " : False" for s in names))
    app = proof.proof_server("Task.lean::t[proof]", local, inspect=True)
    lookup = app._tool_manager.get_tool("lookup").fn
    result = lookup("match")
    assert result.count(" : ") == 6 and "Imported." in result and "Local." in result
    monkeypatch.setattr(proof, "check_names", Mock(side_effect=subprocess.TimeoutExpired("lean", 45)))
    result = lookup("match")
    assert "Local." in result and "timed out" in result
    assert "timed out" in app._tool_manager.get_tool("signatures").fn(["List.map"])
    assert "timed out" in lookup("Imported.match")


def test_lean_lookup_spelling_ranking_and_labelled_fallback(monkeypatch):
    from emend.mcp import proof

    local = [
        dict(name="IsCompact.preimage", type="IsCompact s → IsCompact (f ⁻¹' s)"),
        dict(name="IsCompact.image", type="IsCompact s → Continuous f → IsCompact (f '' s)"),
    ]
    library = {"Continuous.prodMk": "continuous.prodmk continuous prod.mk",
               "IsCompact.image": "iscompact.image continuous set.image",
               "IsClosed.preimage": "isclosed.preimage continuous set.preimage"}
    monkeypatch.setattr(proof, "library_index", lambda p: library)
    monkeypatch.setattr(proof, "check_names", lambda p, names: "\n".join(names))
    lookup = proof.proof_server("Task.lean::trial[proof]", local, inspect=True)._tool_manager.get_tool("lookup").fn
    assert lookup("iscompact image").startswith("IsCompact.image :")
    assert lookup("continuous_prod_mk") == "Continuous.prodMk"
    result = lookup("Continuous IsCompact image projection")
    assert "3/4" in result and result.count("IsCompact.image") == 1
    assert "signatures" in result and " → " not in result
    assert "IsClosed.preimage" not in result
    assert lookup("Continuous IsCompact image projection projection") == result
    assert "No matching" in lookup("Fake.Name Missing")
    assert "short" in lookup("x" * 201)


def test_lookup_distinguishes_overlapping_concepts_and_offers_partial_hits(monkeypatch):
    from emend.mcp import proof

    library = {"first": "first set.preimage", "second": "second set.image set.preimage",
               "third": "third unusual"}
    monkeypatch.setattr(proof, "library_index", lambda p: library)
    monkeypatch.setattr(proof, "check_names", lambda p, names: " ".join(names))
    app = proof.proof_server("Task.lean::trial[proof]", [], inspect=True)
    lookup = app._tool_manager.get_tool("lookup").fn
    assert lookup("image preimage") == lookup("preimage image") == "second"
    partial = lookup("unusual absent")
    assert "1/2" in partial and "third" in partial and "signatures" in partial


def test_explained_goals_show_predicates_and_reuse_the_import_index(monkeypatch):
    from emend.mcp import proof

    focus = dict(target=["T.Closed", "T.Special"], context=["T.Open"],
                 definitions=["Special s := Open s ∧ Closed s", "Open fields: witness"])
    goal = dict(goal="Special s", hypotheses={"h": "Open s"}, focus=focus)
    state = dict(phase="initial", goals=[goal])
    def inspect_goal(selector, *, explain):
        assert explain
        return state

    monkeypatch.setattr(proof, "initial_proof_state", inspect_goal)
    library = {"unrelated": "unrelated t.specialcase", "direct": "direct t.open t.special",
               "other": "other t.closed"}
    index = Mock(return_value=library)
    monkeypatch.setattr(proof, "library_index", index)
    monkeypatch.setattr(proof, "check_names", lambda p, names: " ".join(names))
    app = proof.proof_server("Task.lean::trial[proof]", [], inspect=True)
    tools = {t.name: t.fn for t in app._tool_manager.list_tools()}
    text = tools["goals"]()
    assert "Special s := Open s ∧ Closed s" in text and "Open fields: witness" in text
    assert "direct" in text and "unrelated" not in text
    assert tools["goals"]() == text
    assert tools["lookup"]("direct") == "direct"
    index.assert_called_once()

    delayed = Mock(side_effect=[subprocess.TimeoutExpired("lean", 40), library])
    monkeypatch.setattr(proof, "library_index", delayed)
    app = proof.proof_server("Task.lean::trial[proof]", [], inspect=True)
    retry = {t.name: t.fn for t in app._tool_manager.list_tools()}
    for _ in range(2):
        text = retry["goals"]()
        assert "Special s := Open" in text and "direct" not in text
    delayed.assert_called_once()
    assert retry["lookup"]("direct") == "direct"
    assert "direct" in retry["goals"]()
    assert delayed.call_count == 2


def test_goal_names_also_cover_non_predicate_constants(monkeypatch):
    from emend.mcp import proof

    focus = dict(target=["Eq", "T.map"], context=[], definitions=[])
    goal = dict(goal="T.map s = s", hypotheses={}, focus=focus)
    monkeypatch.setattr(proof, "initial_proof_state", lambda *a, **kw: dict(phase="initial", goals=[goal]))
    library = {f"eq_{i}": f"eq_{i} eq" for i in range(128)}
    library["map_id"] = "map_id eq t.map"
    monkeypatch.setattr(proof, "library_index", lambda path: library)
    app = proof.proof_server("Task.lean::trial[proof]", [], inspect=True)
    text = app._tool_manager.get_tool("goals").fn()
    assert "map_id" in text and "eq_0" not in text and "Definitions" not in text


def test_related_names_connect_hypotheses_to_target_before_filling_remaining_slots():
    from emend.languages.lean.premises import related_names

    index = {f"generic_{i}": f"generic_{i} eq" for i in range(350)}
    index.update({f"short_{i}": f"short_{i} t.closed" for i in range(7)})
    index["map_closed"] = "map_closed t.map t.closed t.a t.b t.c t.d"
    index["map_image"] = "map_image t.map t.image t.a t.b t.c t.d"
    focus = dict(target=["T.Closed", "T.Image"], context=["T.Map"])
    for catalog in (index, dict(reversed(index.items()))):
        names = related_names(catalog, focus, 4)
        assert set(names[:2]) == {"map_closed", "map_image"}
        assert names[2:] == ["short_0", "short_1"]
    index.update({f"near_{i}": f"near_{i} t.map t.closed" for i in range(3)})
    index.update({f"image_{i}": f"image_{i} t.image t.x t.y" for i in range(10)})
    assert "map_image" in related_names(index, focus, 2)


@pytest.mark.parametrize(("message", "expected"), [
    ("No goals to be solved", "Remove the extra tactic"),
    ("Unknown identifier `isClosed_preimage`", "IsClosed.preimage"),
    ("Invalid field `image_closure_eq`: The environment does not contain "
     "`Space.Embedding.image_closure_eq`, so it is not possible to project the field",
     "Space.Embedding.closure_image_eq"),
])
def test_lean_repair_hints_leave_the_current_attempt_rejected(monkeypatch, message, expected):
    from types import SimpleNamespace
    from emend.mcp import proof

    diag = dict(severity="error", line=4, column=2, message=message)
    report = SimpleNamespace(verified=False, details={}, diagnostics=[diag])
    monkeypatch.setattr(proof, "verify_component_edit", lambda *a, **kw: report)
    names = ["IsClosed.preimage", "Space.Embedding.closure_image_eq", "T.unrelated"]
    index = Mock(return_value={name: name.casefold() for name in names})
    monkeypatch.setattr(proof, "library_index", index)
    for assist in (False, True):
        app = proof.proof_server("Task.lean::trial[proof]", [], assist=assist, attempts=2, inspect=True)
        prove = app._tool_manager.get_tool("prove").fn
        text = prove("by rfl\n  done")
        assert text.startswith("Rejected. 1 attempt left.") and message in text
        assert (expected in text) == assist and "T.unrelated" not in text
        assert prove("by rfl").startswith("Rejected. 0 attempts left.")
        assert prove("by rfl") == "No submissions remaining."
    assert index.call_count == (0 if message == "No goals to be solved" else 1)


def test_repair_hints_do_not_guess_locals_or_mask_import_failures(monkeypatch):
    from types import SimpleNamespace
    from emend.mcp import proof

    diag = dict(severity="error", line=3, column=0, message="Unknown identifier `h`")
    report = SimpleNamespace(verified=False, details={}, diagnostics=[diag])
    monkeypatch.setattr(proof, "verify_component_edit", lambda *a, **kw: report)
    index = Mock(side_effect=subprocess.TimeoutExpired("lean", 40))
    monkeypatch.setattr(proof, "library_index", index)
    app = proof.proof_server("Task.lean::trial[proof]", [], attempts=3, inspect=True)
    prove = app._tool_manager.get_tool("prove").fn
    assert "Unknown identifier `h`" in prove("by exact h")
    index.assert_not_called()
    diag["message"] = "Unknown identifier `type_isClosed`"
    assert diag["message"] in prove("by exact type_isClosed")
    index.assert_called_once()


def test_rejected_proof_keeps_full_context_on_demand(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from emend.mcp import proof

    path = tmp_path / "Test.lean"
    path.write_text("theorem trial : True := by sorry\n")
    state = dict(phase="after", goals=[dict(goal="B X", hypotheses={"p": "A X"})])
    catalog = [dict(name="Lib.finish", head="B", needs=["A"], type="A X → B X", unary=True)]
    error = dict(severity="error", line=3, column=2, message="wrong term")
    report = SimpleNamespace(verified=False, details={"proof_state": state}, diagnostics=[error, error])
    monkeypatch.setattr(proof, "verify_component_edit", lambda *a, **kw: report)
    monkeypatch.setattr(proof, "opening_state", lambda *a: pytest.fail("lost live proof state"))
    app = proof.proof_server(f"{path}::trial[proof]", catalog, attempts=3)
    tools = {t.name: t.fn for t in app._tool_manager.list_tools()}
    result = tools["prove"]("by skip")
    assert "2 attempts left" in result and result.count("3:2 wrong term") == 1
    assert "⊢ B X" in result and "p : A X" not in result and "Lib.finish" not in result
    assert "Lib.finish" in tools["goals"]() and "p : A X" in tools["goals"]()
    error["message"] = "unsolved goals\n⊢ B X"
    assert tools["prove"]("by skip").count("⊢ B X") == 1
    assert "Possible premises" not in proof.recommendations(state, [])
    report.verified = True
    report.details = {"axioms": ["sorryAx"]}
    assert "Rejected" in tools["prove"]("by sorry")
    assert "No submissions" in tools["prove"]("by trivial")


def test_repair_feedback_omits_only_hypotheses_already_shown(monkeypatch):
    from types import SimpleNamespace
    from emend.mcp import proof

    goal = dict(goal="P x", hypotheses={"x": "Nat", "h": "Q x"})
    state = dict(phase="before", goals=[goal])
    error = dict(severity="error", line=1, column=2, message="unsolved goals\nx : Nat\nh : Q x\n⊢ P x")
    report = SimpleNamespace(verified=False, details={"proof_state": state}, diagnostics=[error])
    monkeypatch.setattr(proof, "verify_component_edit", lambda *a, **kw: report)
    app = proof.proof_server("Task.lean::trial[proof]", [])
    tools = {t.name: t.fn for t in app._tool_manager.list_tools()}
    assert "x : Nat" in tools["prove"]("by skip")
    goal["hypotheses"]["h"] = "R x"
    error["message"] = "unsolved goals\nx : Nat\nh : R x\n⊢ P x"
    feedback = tools["prove"]("by intro")
    assert "x : Nat" not in feedback and "h : R x" in feedback and "⊢ P x" in feedback
    assert "x : Nat" in tools["goals"]()


def test_proof_feedback_caps_diagnostics_and_preserves_the_live_goal(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from emend.mcp import proof

    state = dict(phase="before", goals=[dict(goal="False", hypotheses={})])
    error = dict(severity="error", line=4, column=2, message="term has type False" + "x" * 2400)
    report = SimpleNamespace(verified=False, details={"proof_state": state}, diagnostics=[error])
    monkeypatch.setattr(proof, "verify_component_edit", lambda *a, **kw: report)
    app = proof.proof_server(f"{tmp_path}/Test.lean::trial[proof]", [], attempts=1)
    prove = app._tool_manager.get_tool("prove").fn
    assert "nonempty" in prove(" ")
    result = prove("by exact h")
    assert len(result) < 1300 and result.endswith("…\n⊢ False")
    assert "0 attempts left" in result


def test_lean_proof_timeout_charges_one_attempt_but_infrastructure_errors_propagate(tmp_path, monkeypatch):
    from emend.language_plugins import VerificationError
    from emend.mcp import proof

    app = proof.proof_server(f"{tmp_path}/Test.lean::trial[proof]", [], attempts=2)
    prove = app._tool_manager.get_tool("prove").fn
    def timeout(*a, **kw):
        raise VerificationError("timed out") from subprocess.TimeoutExpired("lean", 45)
    monkeypatch.setattr(proof, "verify_component_edit", timeout)
    result = prove("by exact?")
    assert "timed out" in result and "1 attempt" in result and "VERIFIED" not in result
    monkeypatch.setattr(proof, "verify_component_edit", Mock(side_effect=VerificationError("missing Lean")))
    with pytest.raises(VerificationError, match="missing Lean"):
        prove("by trivial")


def test_proof_signature_budget_and_exact_lookup(tmp_path, monkeypatch):
    from emend.mcp import proof

    path = tmp_path / "Test.lean"
    path.write_text("theorem trial : True := by sorry\n")
    catalog = [{"name": f"Lib.name{i}", "type": "True"} for i in range(20)]
    app = proof.proof_server(f"{path}::trial[proof]", catalog, inspect=True)
    inspect = app._tool_manager.get_tool("signatures")
    schema = inspect.parameters["properties"]["names"]
    assert schema["minItems"] == 1 and schema["maxItems"] == 8
    monkeypatch.setattr(proof, "library_index", lambda p: pytest.fail("exact hit needs no library scan"))
    assert app._tool_manager.get_tool("lookup").fn("Lib.name1") == "Lib.name1 : True"
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=AssertionError("unvalidated command")))
    assert "without expressions" in inspect.fn(["Nat.zero\n#eval 42"])
    output = json.dumps({"severity": "information", "pos": {"line": 2}, "data": "Nat.zero : Nat"})
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=output))
    monkeypatch.setattr(subprocess, "run", run)
    assert inspect.fn(["Nat.zero"] * 7) == "Nat.zero : Nat"
    assert run.call_count == 1
    plain = proof.proof_server(f"{path}::trial[proof]", catalog, assist=False)
    assert plain._tool_manager.get_tool("lookup").fn("Lib.name").count(" : True") == 6


def test_proof_inspection_only_returns_requested_identifiers(tmp_path, monkeypatch):
    from emend.mcp.proof import check_names
    (tmp_path / "lakefile.toml").write_text('name = "Demo"\n')
    path = tmp_path / "Demo/Test.lean"
    path.parent.mkdir()
    path.write_text("theorem trial : True := by sorry\n")
    with pytest.raises(ValueError):
        check_names(path, ["Nat.zero\n#eval 42"])
    with pytest.raises(ValueError):
        check_names(path, ["Nat.zero"] * 9)

    def compiler(command, *, input, **kwargs):
        assert kwargs["cwd"] == tmp_path and command[:3] == ["lake", "env", "lean"]
        assert input.endswith("#check Nat.zero\n#check missing\n")
        return subprocess.CompletedProcess(command, 1, stdout="\n".join(
            json.dumps({"pos": {"line": i}, "severity": severity, "data": msg})
            for i, severity, msg in [(1, "warning", "sorry"), (2, "information", "Nat.zero : Nat"),
                                     (3, "error", "Unknown identifier")]))

    monkeypatch.setattr(subprocess, "run", compiler)
    reply = check_names(path, ["Nat.zero", "missing"])
    assert "sorry" not in reply and "Nat.zero : Nat" in reply and "Unknown identifier" in reply


def test_library_is_lazily_indexed_and_validates_compiler_names(tmp_path, monkeypatch):
    from emend.mcp import proof
    (tmp_path / "lakefile.lean").write_text("import Lake\n")
    path = tmp_path / "Demo/Test.lean"
    path.parent.mkdir()
    path.write_text("theorem trial : True := by sorry\n")
    calls = []

    def compiler(command, *, input, **kwargs):
        calls.append(command)
        assert kwargs["cwd"] == tmp_path and command[:3] == ["lake", "env", "lean"]
        assert command[-1] == "--library" and input == path.read_bytes()
        rows = [("Set.push", ["Injective", "Set.image"]), ("Foo.injective_image", ["Embedding"]),
                ("Foo.injective_image\n#eval 0", []), ("Baz.image", [])]
        return subprocess.CompletedProcess(command, 0, stdout=b"\n".join(json.dumps(r).encode() for r in rows))

    monkeypatch.setattr(subprocess, "run", compiler)
    monkeypatch.setattr(proof, "check_names", lambda p, names: " ".join(names))

    def tools(assist):
        app = proof.proof_server(f"{path}::trial[proof]", [], assist=assist, inspect=True)
        return {t.name: t.fn for t in app._tool_manager.list_tools()}

    assert "No matching" in tools(False)["lookup"]("Injective image")
    lookup = tools(True)["lookup"]
    assert "short name" in lookup("")
    assert not calls
    assert lookup("Injective image") == "Foo.injective_image Set.push"
    assert "No matching" in lookup("unrelated")
    assert len(calls) == 1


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


def test_agent_distinguishes_missing_lean_indexes_from_no_references(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "Names.lean").write_text("theorem one : True := by trivial\ntheorem two : True := one\n")
    lookup = _agent_tools()["references"]
    for kind in ("all", "calls"):
        report = lookup("Names.lean::one", kind)
        assert "Partial results" in report and "lake build" in report and "No references." not in report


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


def test_concurrent_edits_check_each_intermediate_state_and_undo_in_order(tmp_path):
    from emend.mcp.file import file_server

    file = tmp_path / "main.py"
    lines = [f"var{i} = 0\n" for i in range(12)]
    file.write_text("".join(lines))
    server = file_server(file, lambda: str(file.read_text().count("= 1")))

    async def batch():
        results = await asyncio.gather(*[
            server.call_tool("edit", {"old": line, "new": line.replace("= 0", "= 1")}) for line in lines
        ])
        assert [r.content[0].text for r in results] == [
            f"Edited 1 site.\n{i}" for i in range(1, len(lines) + 1)
        ]
        for n in reversed(range(len(lines))):
            await server.call_tool("undo", {})
            assert file.read_text() == "".join(lines[:n]).replace("= 0", "= 1") + "".join(lines[n:])

    asyncio.run(batch())


def test_concurrent_proofs_stop_at_first_verification(monkeypatch):
    from types import SimpleNamespace
    from emend.mcp import proof

    checked = []

    def verify(selector, value, **kwargs):
        checked.append(value)
        return SimpleNamespace(verified=True, details={"axioms": []})

    monkeypatch.setattr(proof, "verify_component_edit", verify)
    server = proof.proof_server("Task.lean::t[proof]", [])

    async def batch():
        results = await asyncio.gather(*[
            server.call_tool("prove", {"proof": term}) for term in ("by simp", "by rfl", "rfl")
        ])
        assert [r.content[0].text for r in results] == ["VERIFIED"] + ["No submissions remaining."] * 2
        assert checked == ["by simp"]

    asyncio.run(batch())


def test_complete_program_interface_checks_each_new_submission(tmp_path):
    from emend.mcp.file import file_server

    target = tmp_path / "main.py"
    target.write_text("# starter\n")
    app = file_server(target, lambda: "checked " + target.read_text(), max_bytes=10, whole_program=True)
    tools = {t.name: t.fn for t in app._tool_manager.list_tools()}
    assert set(tools) == {"write"}
    assert "checked print(1)" in tools["write"]("print(1)")
    assert "limit" in tools["write"]("too long for the file")
    assert target.read_text() == "print(1)"
    assert "checked print(2)" in tools["write"]("print(2)")


@pytest.mark.parametrize("filename,source", [
    ("task.py", "old(1)\n"),
    ("task.ts", "old(1);\n"),
    ("task.rs", "fn f() { old(1); }\n"),
])
def test_agents_refuse_unbound_captures_and_invalid_templates(tmp_path, monkeypatch, filename, source):
    from emend.mcp.file import file_server

    monkeypatch.chdir(tmp_path)
    path = tmp_path / filename
    path.write_text(source)
    configure_profile("agent")
    rewrite = mcp_app._tool_manager.get_tool("rewrite").fn
    checked = file_server(path, lambda: pytest.fail("invalid edit was checked"))
    change = checked._tool_manager.get_tool("rewrite").fn
    for replacement, reason in [("next_api($TYPO)", "TYPO"), ("next_api($X", "syntax")]:
        for apply in (False, True):
            with pytest.raises(ToolError, match=reason):
                rewrite(filename, "old($X)", replacement, apply=apply)
        assert reason in change("old($X)", replacement)
        assert path.read_text() == source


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
    configure_profile("agent")
    rewrite = mcp_app._tool_manager.get_tool("rewrite").fn
    with pytest.raises(ToolError, match="content"):
        rewrite("*.py", "old($X)", 'new_api("${X.content}")', True)
    for name, text in sources.items():
        assert (tmp_path / name).read_text() == text


def test_agent_search_returns_usable_relative_paths_and_infers_structural_patterns(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".emend").mkdir()
    (tmp_path / ".emend/rules.yaml").write_text("rules:\n  use_new:\n    find: old($X)\n    message: change\n")
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib/a.py").write_text('def old(x):\n    return x\nold("hi")\n')
    (tmp_path / "b.py").write_text("from lib.a import old\nold(1)\n")
    tools = _agent_tools()
    search = tools["search"]
    symbol = search("old")
    assert symbol.startswith("lib/a.py::old")
    assert 'old("hi")' in search("old($X)")
    assert "b.py" not in search("old($X)", path="lib")
    assert "b.py" not in search("lib/a.py::old($X)")
    assert search("::old") == symbol
    assert search("::old($X)") == search("old($X)")
    for mode in ("auto", "code"):
        assert search("lib/a.py::old($X)", mode=mode) == search("old($X)", path="lib/a.py")
        assert search("lib/*.py::old($X)", mode=mode) == search("old($X)", path="lib/*.py")
        with pytest.raises(ToolError, match="outside"):
            search("lib/a.py::old($X)", mode=mode, path="b.py")
    assert "return x" in search("lib/a.py::old", path="lib/*.py")
    with pytest.raises(ToolError, match="outside"):
        search("b.py::old", path="lib/*.py")
    (tmp_path / "use.rs").write_text("fn f() { crate::old(1); old(2); }\n")
    assert search("crate::old($X)", path="use.rs").endswith("crate::old(1)")
    assert "old" in search("lib/a.py")
    assert "return x" in search("lib/a.py::old", path="lib")
    assert "return x" in search("lib/a.py:2")
    for view in (symbol, search("old($X)"), search("lib"), tools["references"]("lib/a.py::old"), tools["check"]()):
        assert str(tmp_path) not in view
    for query, mode in [("lib/a.py::old", "symbol"), ("lib/a.py", "summary"), ("lib/a.py:2", "symbol"),
                        ("lib/a.py::old($X)", "auto")]:
        with pytest.raises(ToolError, match="path"):
            search(query, mode=mode, path="b.py")


@pytest.mark.parametrize("file, source, expression", [
    ("a.py", "greet(2)", "greet(2)"),
    ("a.tsx", "let x = greet(2);", "greet(2)"),
    ("a.rs", "fn f() { crate::greet(2); }", "crate::greet"),
    ("a.lean", "def y := greet 2", "greet 2"),
    ("a.html", "<main><b>Hello</b></main>", "<b>Hello</b>"),
    ("a.jinja", "Hello {{ user }}", "{{ user }}"),
    ("a.css", "main { color: red; }", "color: red;"),
    ("a.sql", "SELECT name FROM users;", "SELECT name FROM users;"),
    ("a.dl", "old(1).", "old(1)."),
])
def test_agent_auto_recognizes_literal_expressions(tmp_path, monkeypatch, file, source, expression):
    monkeypatch.chdir(tmp_path)
    (tmp_path / file).write_text(source + "\n")
    search = _agent_tools()["search"]
    location = search(expression, mode="code", path=file)
    assert location.startswith(file + ":1 ")
    assert search(expression, path=file) == search(expression) == location


def test_agent_bare_name_finds_external_uses_when_there_is_no_declaration(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    uses = {
        "py": 'legacy("legacy") # legacy',
        "ts": 'legacy("legacy");',
        "rs": 'fn f() { legacy("legacy"); }',
        "lean": 'def f := legacy "legacy"',
        "css": '.legacy { content: "legacy"; }',
        "j2": '{# {{ legacy }} #}<b>{{ legacy(user) }}</b>',
        "html": '<!-- legacy --><b>legacy</b>',
        "sql": "SELECT legacy(n), 'legacy' FROM items;",
        "dl": 'legacy("legacy").',
    }
    for ext, source in uses.items():
        (tmp_path / f"usage.{ext}").write_text(source + "\n")
    search = _agent_tools()["search"]
    expected = {f"usage.{ext}:1 legacy" for ext in uses}
    assert set(search("legacy").splitlines()) == expected
    assert search("legacy", mode="symbol") == "No matches."
    assert search("::legacy") == "No matches."
    assert search("legacy", path="usage.py") == "usage.py:1 legacy"
    (tmp_path / "decl.py").write_text("def legacy(value): pass\n")
    assert search("legacy") == "decl.py::legacy"
    assert search("legacy", path="usage.py") == "usage.py:1 legacy"
    assert search("absent") == "No matches."


def test_agent_search_preserves_leading_scope_operator_in_code(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "demo.rs").write_text("fn f() { ::pkg::run(1); pkg::run(2); ::run(3); run(4); }\n")
    search = _agent_tools()["search"]
    for mode in ("auto", "code"):
        assert search("::pkg::run($X)", mode=mode, path="demo.rs") == "demo.rs:1 ::pkg::run(1)"
        assert search("pkg::run($X)", mode=mode, path="demo.rs") == "demo.rs:1 pkg::run(2)"
    assert search("::run($X)", mode="code", path="demo.rs") == "demo.rs:1 ::run(3)"


def test_named_literals_in_agent_search_and_rewrite(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    file = tmp_path / "a.py"
    file.write_text('emit("hello", 42, x)\nemit("hello", 0x2a, y)\nemit("other", 42, z)\n')
    tools = _agent_tools()
    pattern = 'emit("hello", 42, $X)'
    assert tools["search"](pattern).count("emit(") == 2
    assert "2 replacement" in tools["rewrite"](".", pattern, "record($X)", apply=True)
    assert file.read_text() == 'record(x)\nrecord(y)\nemit("other", 42, z)\n'


def test_agent_uses_paths_only_for_locations_and_keeps_code_verbatim(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "module.py"
    path.write_text(f'def example():\n    return "{path}"\n')
    configure_profile("agent")
    search = mcp_app._tool_manager.get_tool("search").fn
    assert str(path) in search("module.py::example")
    assert str(path) in search("module.py:2")


def test_project_edits_require_one_exact_selector_and_return_small_confirmation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".emend").mkdir()
    path = tmp_path / "test.py"
    initial = "def first(): return 1\ndef second(): return 2\nprint(first())\n"
    path.write_text(initial)
    tools = _agent_tools()
    for s in ["test.py::*[body]", "*.py::first[body]", "first"]:
        with pytest.raises(ToolError, match="file.py::name"):
            tools["set_component"](s, "return 0", apply=True)
        assert path.read_text() == initial
    for s in ["*.py::first", "test.py::*", "test.py::first[body]"]:
        with pytest.raises(ToolError, match="file.py::name"):
            tools["rename"](s, "other", True)
        assert path.read_text() == initial
    reply = tools["set_component"]("test.py::first[body]", "return 3", apply=True)
    assert "applied" in reply.lower() and "---" not in reply and "return 3" in path.read_text()
    reply = tools["rename"]("test.py::first", "other", True)
    assert "applied" in reply.lower() and "---" not in reply and "print(other())" in path.read_text()


@pytest.mark.parametrize("pattern", ["old(0x1)", "old($X:int)", "old($X:!identifier)"])
def test_directory_and_single_file_agree_on_semantic_patterns(tmp_path, monkeypatch, pattern):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".emend").mkdir()
    (tmp_path / ".emend/rules.yaml").write_text(json.dumps({
        "rules": {"upgrade": {"find": pattern, "files": ["src/**"], "message": "migrate"}},
    }))
    (tmp_path / "src").mkdir()
    for name in ("a", "b"):
        (tmp_path / f"src/{name}.py").write_text("old(1)\nold(x)\n")
    tools = _agent_tools()
    search = tools["search"]
    assert "old(1)" in search(pattern, "code", "src/a.py")
    assert search(pattern, "code", "src").count("old(1)") == 2
    assert tools["check"](".").count("upgrade") == 2
    assert tools["check"]("src").count("upgrade") == 2
    assert "2 replacement" in tools["rewrite"]("src", pattern, "new_fn(1)", apply=True)
    for name in ("a", "b"):
        assert (tmp_path / f"src/{name}.py").read_text() == "new_fn(1)\nold(x)\n"


def test_malformed_project_patterns_are_not_empty_matches(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "one.py").write_text("old(1)\n")
    (tmp_path / "two.py").write_text("old(2)\n")
    tools = _agent_tools()
    for invalid in ["old(", "missing(", "old($X)\nold(2)"]:
        with pytest.raises(ToolError, match="(?i)pattern"):
            tools["search"](invalid, mode="code")
        with pytest.raises(ToolError, match="(?i)pattern"):
            tools["rewrite"](".", invalid, "other", apply=True)
    assert (tmp_path / "one.py").read_text() == "old(1)\n"


def test_structural_replacement_allows_literal_dollar_names_and_empty_text(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "use.ts"
    path.write_text("fetch(1);\n")
    configure_profile("agent")
    rewrite = mcp_app._tool_manager.get_tool("rewrite").fn
    rewrite(path.name, "fetch($X)", '$fetch($X, "$status")', apply=True)
    assert path.read_text() == '$fetch(1, "$status");\n'
    path.write_text("log(1);\n")
    assert "minLength" not in mcp_app._tool_manager.get_tool("rewrite").parameters["properties"]["replacement"]
    rewrite(path.name, "log($X)", "", apply=True)
    assert "log" not in path.read_text()


def test_scoped_check_uses_rules_in_the_target_project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    checkout = tmp_path / "repo"
    src = checkout / "src"
    src.mkdir(parents=True)
    for root, name in [(tmp_path, "outer"), (checkout, "inner")]:
        (root / ".emend").mkdir()
        (root / ".emend/rules.yaml").write_text(json.dumps({
            "rules": {name: {"find": "old($X)", "files": ["src/**"], "language": "python", "message": "migrate"}},
        }))
    (src / "a.py").write_text("old(1)\n")
    (src / "b.ts").write_text("old(2)\n")
    (checkout / "other.py").write_text("old(3)\n")
    for mode in ("lint", "policy", "all"):
        hit, = json.loads(check(paths=["repo"], mode=mode))
        assert hit["rule"] == "inner" and hit["file"] == str(src / "a.py")
    agent_check = _agent_tools()["check"]
    assert "inner" in agent_check(str(src))
    assert "inner" in agent_check("repo/src/a.py")


def test_directory_patterns_and_rules_use_the_same_lines_as_read(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    tools = _agent_tools()
    (tmp_path / ".emend").mkdir()
    (tmp_path / ".emend/rules.yaml").write_text(json.dumps({
        "rules": {"upgrade": {"find": "old($X)", "message": "migrate"}},
        "policies": [{"name": "legacy", "checks": [{"type": "structural", "pattern": "old($X)"}]}],
    }))
    sources = {"a.rs": b"// old(0)\rfn f() { old(1) }\r", "b.rs": b"// note\r\nfn g() { old(2) }\n"}
    for name, content in sources.items():
        (tmp_path / name).write_bytes(content)
    hits = tools["search"]("old($X)").splitlines()
    report = tools["check"]()
    for name in sources:
        assert tools["search"]("old($X)", path=name) in hits
        assert report.count(name + ":2:") == 2
    tools["rewrite"](".", "old($X)", "modern($X)", apply=True)
    for name, content in sources.items():
        assert (tmp_path / name).read_bytes() == content.replace(b"{ old", b"{ modern")
    assert tools["check"]() == "No violations."


@pytest.mark.parametrize("endings", [
    (b"\r\n", b"\r\n", b"\r\n"),
    (b"\n", b"\r\n", b"\n"),
    (b"\r", b"\r", b"\r"),
])
def test_project_edits_preserve_line_endings(tmp_path, monkeypatch, endings):
    monkeypatch.chdir(tmp_path)
    tools = _agent_tools()
    file = tmp_path / "a.py"
    a, b, c = endings
    original = b"def f():" + a + b"    return old(1)" + b + b"f()" + c
    file.write_bytes(original)
    fragment = tools["read"](file.name).splitlines()[1]
    tools["edit"](file.name, fragment, "    return old(2)", apply=True)
    assert file.read_bytes() == original.replace(b"1", b"2")
    tools["rewrite"](file.name, "old($X)", "fresh($X)", apply=True)
    assert file.read_bytes() == original.replace(b"old(1)", b"fresh(2)")
    tools["set_component"]("a.py::f[body]", "return old(3)", apply=True)
    assert file.read_bytes() == original.replace(b"1", b"3")
    tools["rename"]("a.py::f", "g", apply=True)
    assert file.read_bytes() == original.replace(b"1", b"3").replace(b"f()", b"g()")


@pytest.mark.parametrize("action", ["rewrite", "rename"])
def test_project_save_failure_rolls_back_earlier_files(tmp_path, monkeypatch, action):
    import os

    monkeypatch.chdir(tmp_path)
    before = {"a.py": b"def old(x):\r\n    return x\r\nold(1)\r\n",
              "b.py": b"from a import old\nold(2)\n"}
    for name, content in before.items():
        (tmp_path / name).write_bytes(content)
    replace = os.replace
    attempts = []

    def fail_second(src, dst):
        if dst.name not in before:
            return replace(src, dst)
        attempts.append(dst)
        if len(attempts) == 2:
            raise PermissionError("simulated save failure")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_second)
    args = (".", "old($X)", "fresh($X)") if action == "rewrite" else ("a.py::old", "fresh")
    with pytest.raises(ToolError, match="simulated save failure"):
        _agent_tools()[action](*args, apply=True)
    assert len(attempts) == 3
    assert {p: (tmp_path / p).read_bytes() for p in before} == before
    assert not list(tmp_path.glob(".emend-*"))


def test_filtering_a_qualified_symbol_never_picks_up_an_unresolved_use(tmp_path, monkeypatch):
    from emend.mcp.analyze import graph
    from emend.transform import find_callers
    from emend.component_selector import parse_extended_selector

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".emend").mkdir()
    (tmp_path / "lib.py").write_text("def quiet(): pass\n")
    (tmp_path / "other.py").write_text("def loud(): return quiet()\n")
    selector = "lib.py::quiet"
    refs = _agent_tools()["references"]
    assert refs(selector) == "lib.py:1:4 definition"
    assert refs(selector, kind="calls") == "No references."
    assert list(find_callers(parse_extended_selector(selector))) == []
    assert json.loads(graph(symbol=selector))["edges"] == []


def test_each_agent_preview_explicitly_distinguishes_preview_and_publication(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".emend").mkdir()
    path = tmp_path / "lib.py"
    before = "def f(n):\n    return old(n)\n"
    path.write_text(before)
    tools = _agent_tools()
    for tool, args in [
        ("edit", ("lib.py", "old(n)", "new(n)")),
        ("rewrite", ("lib.py", "old($N)", "new($N)")),
        ("set_component", ("lib.py::f[body]", "return new(n)")),
        ("rename", ("lib.py::f", "g")),
    ]:
        result = tools[tool](*args)
        assert "Preview only" in result and "apply=true" in result
        assert path.read_text() == before
    assert tools["rename"]("lib.py::f", "f") == "No change."
    assert "Preview" not in tools["edit"]("lib.py", "old(n)", "old(n)")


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


def test_focused_editor_pages_large_unicode_sources_like_project_read(tmp_path, monkeypatch):
    from emend.mcp.file import file_server

    monkeypatch.chdir(tmp_path)
    path = tmp_path / "source.py"
    source = 'print("🌼")\n' * 820
    path.write_bytes(source.replace("\n", "\r\n").encode())
    app = file_server(path, lambda: "ok")
    read = app._tool_manager.get_tool("read").fn
    project = _agent_tools()["read"]
    chunk = ""
    while len(chunk) < len(source):
        page = read(offset=len(chunk))
        assert page == project(path.name, offset=len(chunk))
        assert 0 < len(page) <= 4096
        if len(chunk) + len(page) < len(source) or "\n… more source" in page:
            page, marker = page.rsplit("\n", 1)
            assert f"offset={len(chunk) + len(page)}" in marker
        chunk += page
    assert chunk == source
    for offset in (len(source) + 1, 10**20):
        with pytest.raises(ValueError, match="Offset"):
            read(offset=offset)
    for offset in (-1, False):
        with pytest.raises(ToolError):
            asyncio.run(app.call_tool("read", {"offset": offset}))


@pytest.mark.parametrize("options,expected", [
    ([], ["--profile", "agent"]),
    (["--tools", "read,edit"], ["--profile", "agent", "--tools", "read,edit"]),
    (["--tools", "search"], ["--profile", "agent", "--tools", "search"]),
    (["--profile", "core", "--tools", "search"], ["--profile", "core", "--tools", "search"]),
    (["--tools", "search,transform"], ["--profile", "core", "--tools", "search,transform"]),
    (["--tools", "mappings"], ["--profile", "expert", "--tools", "mappings"]),
    (["--profile", "expert"], ["--profile", "expert"]),
])
def test_pi_wrapper_uses_one_project_profile(tmp_path, monkeypatch, options, expected):
    import shlex
    from emend import pi

    def launch(args, **kwargs):
        worker = shlex.split(args[args.index("--mcp") + 1])
        assert worker[worker.index("mcp") + 1:] == expected
        return {"status": "ok", "text": "done"}

    monkeypatch.setattr(sys, "argv", ["emend-pi", *options, "--project", str(tmp_path), "review"])
    monkeypatch.setattr(pi, "run_agent", launch)
    assert pi.main() == 0


@pytest.mark.parametrize("options", [
    ["--profile", "agent", "--tools", "transform"],
    ["--profile", "core", "--tools", "rewrite"],
    ["--profile", "core", "--tools", "mappings"],
    ["--tools", "read,transform"],
    ["--tools", "unknown"],
    ["--proof", ""],
    ["--profile", ""],
    ["--profile", "expert", "--proof", "a.lean::f[proof]"],
    ["--profile", "agent", "--file", "example.py"],
])
def test_pi_wrapper_rejects_mixed_profiles_before_starting_a_session(monkeypatch, options):
    from emend import pi

    monkeypatch.setattr(sys, "argv", ["emend-pi", *options, "review"])
    monkeypatch.setattr(pi, "run_agent", lambda *a, **kw: pytest.fail("unexpected model call"))
    with pytest.raises(SystemExit) as exc:
        pi.main()
    assert exc.value.code == 2
