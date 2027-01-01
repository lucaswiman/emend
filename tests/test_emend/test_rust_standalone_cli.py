"""End-to-end integration tests for the standalone zero-Python Rust `emend` binary."""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
# `make test` / `make test-ci` build this binary (`make rust-bin`) before pytest.
RUST_BIN = Path(os.environ.get("EMEND_RUST_BIN") or REPO_ROOT / "rust" / "target" / "release" / "emend")
SKIP_ENV = "EMEND_SKIP_RUST_CLI_TESTS"

# A missing binary is a failure, not a skip: a skip here once hid every test in
# this file from CI. Opt out explicitly (e.g. on a machine without cargo).
pytestmark = pytest.mark.skipif(
    bool(os.environ.get(SKIP_ENV)),
    reason=f"{SKIP_ENV} is set",
)


@pytest.fixture(autouse=True, scope="module")
def _require_rust_binary() -> None:
    if not RUST_BIN.is_file():
        pytest.fail(
            f"Standalone Rust binary not found at {RUST_BIN}. Build it with `make rust-bin` "
            f"(or set {SKIP_ENV}=1 to skip these tests).",
            pytrace=False,
        )


def _run(args: list[str], cwd: Path, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(RUST_BIN), *args],
        cwd=str(cwd),
        input=input_text,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _py(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run the Python CLI (the reference implementation) with the same arguments."""
    return subprocess.run(
        [sys.executable, "-c", "from emend.cli import main; main()", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize("file,source,pattern", [
    ("style.css", "main { color: red; }\n", "color: $X;"),
    ("page.html", "<main><p>Hello</p></main>\n", "<p>$X</p>"),
    ("template.j2", "{% if user %}{{ username }}{% endif %}\n", "{{ $X }}"),
    ("users.sql", "SELECT name FROM users;\n", "SELECT $X FROM users;"),
    ("facts.dl", ".decl old(n:number)\nold(1).\n", "old($X)."),
])
def test_concrete_language_pattern_matches_python_cli(tmp_path, file, source, pattern):
    (tmp_path / file).write_text(source)
    args = ["find", pattern, file, "--output=count"]
    actual, expected = _run(args, tmp_path), _py(args, tmp_path)
    assert actual.returncode == expected.returncode == 0, (actual.stderr, expected.stderr)
    assert actual.stdout.strip() == expected.stdout.strip() == "1"


def test_literal_pattern_matches_python_cli(tmp_path):
    (tmp_path / "sample.py").write_text(
        'emit("hello", 42, name)\nemit("he" "llo", 0x2a, name)\n'
        "emit('hello', 4_2, name)\nemit('hello', 0x2b, name)\n"
    )
    args = ["find", 'emit("hello", 42, $X)', "sample.py", "--output=count"]
    native, python = _run(args, tmp_path), _py(args, tmp_path)
    assert native.returncode == python.returncode == 0, (native.stderr, python.stderr)
    assert native.stdout.strip() == python.stdout.strip() == "3"


@pytest.mark.parametrize("pattern", ['f"{$X}"', 'f"{$X!r}"', 'f"{$X:.2f}"'])
def test_fstring_pattern_matches_python_cli(tmp_path, pattern):
    (tmp_path / "prices.py").write_text("a = f'{x}'\nb = f'{x!r}'\nc = f'{x:.2f}'\nd = f'{x:.3f}'\n")
    args = ["find", pattern, "prices.py", "--output=count"]
    native, python = _run(args, tmp_path), _py(args, tmp_path)
    assert native.returncode == python.returncode == 0, (native.stderr, python.stderr)
    assert native.stdout.strip() == python.stdout.strip() == "1"


@pytest.mark.parametrize("file,source,pattern,replacement,expected", [
    ("a.sql", "SELECT greet FROM users WHERE name = 'greet';\n", "greet", "hello",
     "SELECT hello FROM users WHERE name = 'greet';\n"),
    ("a.sql", "SELECT lower(name), lower(city) FROM users;\n", "lower($X)", "upper($X)",
     "SELECT upper(name), upper(city) FROM users;\n"),
    ("page.j2", '{{ greet(name) }} {{ "greet" }}', "greet", "hello", '{{ hello(name) }} {{ "greet" }}'),
    ("page.j2", "{# keep #} {# old #}", "{# old #}", "{# new #}", "{# keep #} {# new #}"),
    ("style.css", '.greet { content: "greet"; }\n', "greet", "hello", '.hello { content: "greet"; }\n'),
    ("style.css", '.greet { color: red; }\n', ".greet", ".welcome", '.welcome { color: red; }\n'),
    ("facts.dl", '.decl greet(x:symbol)\ngreet("greet").\n', "greet", "hello",
     '.decl hello(x:symbol)\nhello("greet").\n'),
    ("facts.dl", "old(1).\nold(2).\n", "old($X).", "fresh($X).", "fresh(1).\nfresh(2).\n"),
    ("a.sql", "SELECT name FROM users;\nSELECT age FROM users ;\n", "SELECT $X FROM users;",
     "SELECT $X FROM members;", "SELECT name FROM members;\nSELECT age FROM members ;\n"),
    ("a.sql", "SELECT age FROM users;\n", "SELECT $X FROM users",
     "SELECT $X FROM members", "SELECT age FROM members;\n"),
    ("a.sql", "SELECT a FROM users /* keep */;\nSELECT b FROM users -- note\n;\n",
     "SELECT $X FROM users;", "SELECT $X FROM members;",
     "SELECT a FROM members /* keep */;\nSELECT b FROM members -- note\n;\n"),
    ("page.html", "<div>Hello <em>world</em></div>", "<div>$...X</div>",
     "<section>$...X</section>", "<section>Hello <em>world</em></section>"),
    ("page.j2", "{{ user.name }}", "{{ $...X }}", "{{ $...X | upper }}", "{{ user.name | upper }}"),
    ("users.sql", "SELECT name,  age FROM users;\n", "SELECT $...X FROM users;",
     "SELECT $...X FROM members;", "SELECT name,  age FROM members;\n"),
    ("facts.dl", "old(2,3).\n", "old($...X).", "fresh($...X).", "fresh(2,3).\n"),
])
def test_concrete_language_pattern_edits(tmp_path, file, source, pattern, replacement, expected):
    args = ["edit", "replace", pattern, replacement, file, "--apply"]
    rust_root, py_root, rust, py = _apply_both(tmp_path, {file: source}, args)
    assert rust.returncode == py.returncode == 0, (rust.stderr, py.stderr)
    for root in (rust_root, py_root):
        assert (root / file).read_text() == expected


@pytest.mark.parametrize("file,source,pattern,replacement", [
    ("page.j2", "<a>{{ x }}</a><b>{{ y }}</b>", "<a>{{ $X }}</a>", "<strong>{{ $X }}</strong>"),
    ("a.sql", "SELECT x FROM old;\n", "SELECT $X FROM old; SELECT $X FROM other;", "SELECT $X FROM fresh"),
    ("a.py", "f(1)\n", "f($X)\ng($X)", "fresh($X)"),
    ("a.ts", "f(1);\n", "f($X); g($X);", "fresh($X)"),
    ("a.rs", "fn test(){ f(1); }\n", "f($X); g($X);", "fresh($X)"),
])
def test_concrete_language_pattern_rejects_multiple_roots(tmp_path, file, source, pattern, replacement):
    args = ["edit", "replace", pattern, replacement, file, "--apply"]
    rust_root, py_root, rust, py = _apply_both(tmp_path, {file: source}, args)
    assert rust.returncode == py.returncode == 2
    for root in (rust_root, py_root):
        assert (root / file).read_text() == source


def _project(root: Path, files: dict[str, str]) -> Path:
    """Create a project with a real project marker (pyproject.toml) and `files`."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text('[project]\nname = "fixture"\n', encoding="utf-8")
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _apply_both(
    tmp_path: Path,
    files: dict[str, str],
    rust_args: list[str],
    py_args: list[str] | None = None,
) -> tuple[Path, Path, subprocess.CompletedProcess[str], subprocess.CompletedProcess[str]]:
    """Run one command through both CLIs on identical copies of a project."""
    rust_root = _project(tmp_path / "rust" / "proj", files)
    py_root = _project(tmp_path / "python" / "proj", files)
    rust = _run(rust_args, rust_root)
    py = _py(py_args if py_args is not None else rust_args, py_root)
    return rust_root, py_root, rust, py


NESTED = '''import functools


@functools.lru_cache(maxsize=None)
def cached(a, b=2):
    """Doc."""
    return a + b


class K(Base):
    @property
    def p(self):
        return 1

    def q(self, x):
        y = x
        return y


def tail():
    return 0
'''


@pytest.fixture
def sample_project(tmp_path: Path) -> Path:
    (tmp_path / ".emend").mkdir()
    (tmp_path / "app.py").write_text(
        '''def helper(x: int) -> int:
    return x + 1

def compute(a: int) -> int:
    val = helper(a)
    print(val)
    return val

def unused_func() -> None:
    return
    dead_var = 42

def dup_one(items, scale, offset):
    total = 0
    count = 0
    for item in items:
        adjusted = item * scale + offset
        if adjusted > 10:
            total += adjusted * 2
            count += 1
        elif adjusted > 0:
            total += adjusted
            count += 1
        else:
            total -= adjusted
    if count == 0:
        return 0
    return total // count

def dup_two(values, factor, bias):
    total = 0
    count = 0
    for item in values:
        adjusted = item * factor + bias
        if adjusted > 10:
            total += adjusted * 2
            count += 1
        elif adjusted > 0:
            total += adjusted
            count += 1
        else:
            total -= adjusted
    if count == 0:
        return 0
    return total // count

def run_query(user_input):
    sql = "SELECT id, name FROM users WHERE active = 1"
    q = get_user_input(user_input)
    execute_sql(q)
    return sql
''',
        encoding="utf-8",
    )
    (tmp_path / "caller.py").write_text(
        '''from app import compute, helper

def main():
    return compute(helper(5))
''',
        encoding="utf-8",
    )
    (tmp_path / ".emend" / "rules.yaml").write_text(
        '''rules:
  no-print:
    find: "print($X)"
    message: "Avoid bare print calls"
    replace: "logger.info($X)"
    severity: warning
  sql-taint:
    flows-from: "get_user_input($X)"
    flows-to: "execute_sql($Y)"
    message: "Untrusted input flows into execute_sql"
''',
        encoding="utf-8",
    )
    return tmp_path


def test_version_and_help(sample_project: Path) -> None:
    import emend

    res = _run(["--version"], sample_project)
    assert res.returncode == 0
    assert f"emend {emend.__version__}" in res.stdout


def test_find_pattern_selector_and_summary(sample_project: Path) -> None:
    # Pattern search
    res = _run(["find", "print($X)", str(sample_project), "--json"], sample_project)
    assert res.returncode == 0, res.stderr
    matches = json.loads(res.stdout)
    assert len(matches) == 1
    assert matches[0]["captures"]["X"] == "val"

    # Count output
    res = _run(["find", "helper($X)", str(sample_project), "--output=count"], sample_project)
    assert res.returncode == 0, res.stderr
    assert int(res.stdout.strip()) >= 2

    # Selector lookup
    res = _run(["find", f"{sample_project / 'app.py'}::helper[returns]"], sample_project)
    assert res.returncode == 0, res.stderr
    assert "int" in res.stdout

    # Summary mode
    res = _run(["find", str(sample_project / "app.py"), "--json"], sample_project)
    assert res.returncode == 0, res.stderr
    summary = json.loads(res.stdout)
    sym_names = [s["name"] for s in summary[0]["symbols"]]
    assert "helper" in sym_names
    assert "compute" in sym_names


def test_summary_skips_undecodable_files_only_in_multi_file_results(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("def first(): pass\n")
    (tmp_path / "b.py").write_bytes(b'x = "\xe9"\n')
    (tmp_path / "c.py").write_text("def last(): pass\n")
    for run in (_py, _run):
        result = run(["find", ".", "--output=summary"], tmp_path)
        assert result.returncode == 0, result.stderr
        assert "first" in result.stdout and "last" in result.stdout
        assert "b.py" in result.stderr
        assert run(["find", "b.py", "--output=summary"], tmp_path).returncode == 2


def test_code_output_excludes_the_line_after_a_final_newline(tmp_path: Path) -> None:
    source = "-- whole file\ndef one : Nat := 1\n"
    (tmp_path / "Demo.lean").write_text(source)
    # The file node ends at line 3, column 0 (exclusive).
    for run in (_py, _run):
        result = run(["find", "$X", "Demo.lean", "--output=code"], tmp_path)
        assert result.returncode == 0, result.stderr
        assert result.stdout.startswith(f"Demo.lean:1-2\n{source}")


def test_index_and_editor_search(sample_project: Path) -> None:
    res = _run(["tool", "index", str(sample_project), "--json"], sample_project)
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["files_indexed"] == 2
    assert data["symbols_indexed"] >= 6
    assert data["facts_files"] == 2

    res = _run(["tool", "editor-search", "helper", "--project", str(sample_project), "--mode", "symbol"], sample_project)
    assert res.returncode == 0, res.stderr
    hits = json.loads(res.stdout)
    assert hits["count"] >= 1
    assert any(it["name"] == "helper" for it in hits["items"])


def test_analyze_refs_graph_deadcode_impact_cfg_dsl_dupes_facts_trace(sample_project: Path) -> None:
    _run(["tool", "index", str(sample_project)], sample_project)

    # refs
    res = _run(["analyze", "refs", "helper", "--project", str(sample_project), "--json"], sample_project)
    assert res.returncode == 0, res.stderr
    refs = json.loads(res.stdout)
    assert len(refs) >= 2

    # callers
    res = _run(["analyze", "refs", "helper", "--callers", "--project", str(sample_project), "--json"], sample_project)
    assert res.returncode == 0, res.stderr
    callers = json.loads(res.stdout)
    assert any("compute" in c for c in callers)

    # graph
    res = _run(["analyze", "graph", "--project", str(sample_project), "--json"], sample_project)
    assert res.returncode == 0, res.stderr
    edges = json.loads(res.stdout)
    assert len(edges) >= 1

    # deadcode
    res = _run(["analyze", "deadcode", str(sample_project), "--json"], sample_project)
    assert res.returncode == 0, res.stderr
    dead = json.loads(res.stdout)
    dead_names = [s["name"] for s in dead["dead_symbols"]]
    assert "unused_func" in dead_names

    # impact
    res = _run(["analyze", "impact", "helper", "--project", str(sample_project), "--json"], sample_project)
    assert res.returncode == 0, res.stderr
    imp = json.loads(res.stdout)
    assert len(imp["edges"]) >= 1

    # cfg
    res = _run(["analyze", "cfg", str(sample_project / "app.py"), "--function", "unused_func", "--json"], sample_project)
    assert res.returncode == 0, res.stderr
    cfgs = json.loads(res.stdout)
    assert len(cfgs) == 1
    assert len(cfgs[0]["unreachable"]) >= 1

    # dsl-debug
    res = _run(["analyze", "dsl-debug", str(sample_project / "app.py"), "--json"], sample_project)
    assert res.returncode == 0, res.stderr
    dsl = json.loads(res.stdout)
    assert any(r["dsl"] == "sql" for r in dsl)

    # dupes
    res = _run(["analyze", "dupes", str(sample_project / "app.py"), "--min-lines", "4", "--json"], sample_project)
    assert res.returncode == 0, res.stderr
    clusters = json.loads(res.stdout)
    assert len(clusters) >= 1

    # facts Datalog query
    res = _run(
        ["analyze", "facts", "--project", str(sample_project), "--query", "?[name, kind] := *symbol[_, _, name, kind, _, _, _]", "--json"],
        sample_project,
    )
    assert res.returncode == 0, res.stderr
    dl = json.loads(res.stdout)
    assert dl["headers"] == ["name", "kind"]
    assert any(r[0] == "helper" for r in dl["rows"])

    # trace flow analysis
    res = _run(["analyze", "trace", str(sample_project), "--json"], sample_project)
    assert res.returncode == 0, res.stderr
    flows = json.loads(res.stdout)
    assert any(f["rule"] == "sql-taint" for f in flows)


def test_edit_replace_set_rename_check_and_map(sample_project: Path) -> None:
    # check detects print($X)
    res = _run(["check", str(sample_project), "--json"], sample_project)
    assert res.returncode == 1
    violations = json.loads(res.stdout)
    assert any(v["rule"] == "no-print" for v in violations)

    # edit replace dry-run + apply
    res = _run(["edit", "replace", "print($X)", "log($X)", str(sample_project / "app.py")], sample_project)
    assert res.returncode == 0, res.stderr
    assert "-    print(val)" in res.stdout
    assert "+    log(val)" in res.stdout

    res = _run(["edit", "replace", "print($X)", "log($X)", str(sample_project / "app.py"), "--apply"], sample_project)
    assert res.returncode == 0, res.stderr
    assert "log(val)" in (sample_project / "app.py").read_text(encoding="utf-8")

    # edit set component
    res = _run(["edit", "set", f"{sample_project / 'app.py'}::helper[returns]", " -> float", "--apply"], sample_project)
    assert res.returncode == 0, res.stderr
    assert "def helper(x: int) -> float:" in (sample_project / "app.py").read_text(encoding="utf-8")

    # edit rename across files
    res = _run(
        ["edit", "rename", f"{sample_project / 'app.py'}::helper", "assist", "--project", str(sample_project), "--apply"],
        sample_project,
    )
    assert res.returncode == 0, res.stderr
    assert "def assist(" in (sample_project / "app.py").read_text(encoding="utf-8")
    assert "assist(5)" in (sample_project / "caller.py").read_text(encoding="utf-8")

    # map add / lookup / search / list-modules
    res = _run(["map", "add", "app.assist", "other.assist_v2", "--project", str(sample_project)], sample_project)
    assert res.returncode == 0, res.stderr
    res = _run(["map", "lookup", "app.assist", "--project", str(sample_project), "--json"], sample_project)
    assert res.returncode == 0, res.stderr
    hits = json.loads(res.stdout)
    assert len(hits) == 1
    assert hits[0]["target_identifier"] == "other.assist_v2"


def test_editor_server_and_mcp_stdio(sample_project: Path) -> None:
    _run(["tool", "index", str(sample_project)], sample_project)

    # Editor JSON-RPC server session
    rpc_in = "\n".join([
        json.dumps({"id": 1, "method": "status", "params": {}}),
        json.dumps({"id": 2, "method": "search", "params": {"query": "helper", "mode": "symbol"}}),
        json.dumps({"id": 3, "method": "pattern", "params": {"pattern": "print($X)"}}),
        json.dumps({"id": 4, "method": "shutdown", "params": {}}),
    ]) + "\n"
    res = _run(["tool", "editor-server", "--project", str(sample_project)], sample_project, input_text=rpc_in)
    assert res.returncode == 0, res.stderr
    lines = [json.loads(l) for l in res.stdout.strip().splitlines()]
    assert len(lines) == 4
    assert lines[0]["result"]["backend"] == "rust"
    assert lines[1]["result"]["count"] >= 1
    assert lines[2]["result"]["count"] == 1
    assert lines[3]["result"]["ok"] is True

    # MCP JSON-RPC 2.0 server session
    mcp_in = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
        json.dumps({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "search", "arguments": {"query": "print($X)", "mode": "pattern"}},
        }),
        json.dumps({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "facts_query",
                "arguments": {"query": "?[name] := *symbol[_, _, name, 'function', _, _, _]"},
            },
        }),
    ]) + "\n"
    res = _run(["tool", "mcp", "--project", str(sample_project)], sample_project, input_text=mcp_in)
    assert res.returncode == 0, res.stderr
    mcp_lines = [json.loads(l) for l in res.stdout.strip().splitlines()]
    assert len(mcp_lines) == 4  # notification has no response
    assert mcp_lines[0]["result"]["serverInfo"]["name"] == "emend"
    tool_names = [t["name"] for t in mcp_lines[1]["result"]["tools"]]
    assert {"search", "transform", "references", "analyze", "check", "facts_query", "mappings"} <= set(tool_names)
    search_payload = json.loads(mcp_lines[2]["result"]["content"][0]["text"])
    assert search_payload["count"] == 1
    facts_payload = json.loads(mcp_lines[3]["result"]["content"][0]["text"])
    assert any(r[0] == "helper" for r in facts_payload["rows"])


# ---------------------------------------------------------------------------
# Selector resolution: a nested selector names exactly that symbol
# ---------------------------------------------------------------------------


def test_edit_rm_nested_symbol_removes_only_that_symbol(tmp_path: Path) -> None:
    rust_root, py_root, rust, py = _apply_both(
        tmp_path, {"m.py": NESTED}, ["edit", "rm", "m.py::K.p", "--apply"],
    )
    assert rust.returncode == 0, rust.stderr
    assert py.returncode == 0, py.stderr
    after = (rust_root / "m.py").read_text(encoding="utf-8")
    assert "class K(Base):" in after
    assert "def q(self, x):" in after
    assert "def p(self):" not in after
    assert after == (py_root / "m.py").read_text(encoding="utf-8")


def test_find_nested_symbol_prints_that_symbol(tmp_path: Path) -> None:
    rust_root, _py_root, rust, py = _apply_both(
        tmp_path,
        {"m.py": NESTED},
        ["find", "m.py::K.q", "--output", "code"],
    )
    assert rust.returncode == 0, rust.stderr
    assert rust.stdout == py.stdout == "def q(self, x):\n    y = x\n    return y\n"

    res = _run(["find", "m.py::K.q", "--json"], rust_root)
    assert res.returncode == 0, res.stderr
    assert [s["name"] for s in json.loads(res.stdout)] == ["q"]


@pytest.mark.parametrize(
    "args",
    [
        ["find", "m.py::nosuch"],
        ["find", "m.py::K.nosuch"],
        ["find", "m.py::nosuch[body]"],
        ["find", "m.py::tail[returns]"],
        ["edit", "rm", "m.py::nosuch", "--apply"],
        ["edit", "rm", "m.py::K.nosuch", "--apply"],
        ["edit", "set", "m.py::nosuch[body]", "pass", "--apply"],
        ["edit", "add", "m.py::nosuch[params]", "z", "--apply"],
    ],
)
def test_unknown_symbol_is_an_error_not_an_empty_success(tmp_path: Path, args: list[str]) -> None:
    root = _project(tmp_path, {"m.py": NESTED})
    res = _run(args, root)
    assert res.returncode != 0, res.stdout
    assert res.stdout == ""
    assert "error" in res.stderr.lower()
    assert (root / "m.py").read_text(encoding="utf-8") == NESTED


# ---------------------------------------------------------------------------
# rename / refs / impact act on the selected definition
# ---------------------------------------------------------------------------

RENAME_A = '''class Other:
    def foo(self):
        return 1


def foo(x):
    return x + 1


def existing():
    return foo(1)
'''

RENAME_B = '''from pkg.a import foo

zap = 5


def run():
    return foo(1) + zap
'''

RENAME_C = '''def foo():
    return "unrelated function with the same name"


def call():
    return foo()
'''

RENAME_FILES = {
    "pkg/__init__.py": "",
    "pkg/a.py": RENAME_A,
    "pkg/b.py": RENAME_B,
    "pkg/c.py": RENAME_C,
}


def test_rename_targets_the_selected_definition(tmp_path: Path) -> None:
    """`a.py::foo` is the module-level function even though `Other.foo` comes first."""
    rust_root, py_root, rust, py = _apply_both(
        tmp_path,
        RENAME_FILES,
        ["edit", "rename", "pkg/a.py::foo", "renamed", "--apply"],
        ["edit", "rename", "pkg/a.py::foo", "--to", "renamed", "--apply"],
    )
    assert rust.returncode == 0, rust.stderr
    assert py.returncode == 0, py.stderr
    for rel in RENAME_FILES:
        assert (rust_root / rel).read_text(encoding="utf-8") == (py_root / rel).read_text(encoding="utf-8"), rel
    a = (rust_root / "pkg/a.py").read_text(encoding="utf-8")
    assert "    def foo(self):" in a
    assert "def renamed(x):" in a and "return renamed(1)" in a
    assert "from pkg.a import renamed" in (rust_root / "pkg/b.py").read_text(encoding="utf-8")
    assert (rust_root / "pkg/c.py").read_text(encoding="utf-8") == RENAME_C


@pytest.mark.parametrize(("file", "source"), [
    ("app.ts", "class A { run() {} }\nconst a = new A(); a.run();\n"),
    ("app.py", "class A:\n    def run(self): pass\nA().run()\n"),
    ("app.rs", "struct A;\nimpl A { fn run(&self) {} }\nfn f() { let a = A; a.run(); }\n"),
])
def test_rename_local_method_uses_owner_at_the_call(tmp_path, file, source):
    command = ["edit", "rename", file + "::A.run"]
    rust_root, py_root, rust, py = _apply_both(
        tmp_path, {file: source}, command + ["start", "--apply"], command + ["--to", "start", "--apply"])
    assert rust.returncode == py.returncode == 0, (rust.stderr, py.stderr)
    for root in (rust_root, py_root):
        assert (root / file).read_text() == source.replace("run(", "start(")


@pytest.mark.parametrize(("file", "source", "call"), [
    ("sample.py", "# note\r\n# old(3) café\rdef old(x): return x\rresult = old(3)\r", "result = old(3)"),
    ("sample.rs", "// note\r\n// old(3) café\rfn old(x: i32) -> i32 { x }\rfn f() { old(3); }\r",
     "fn f() { old(3); }"),
])
def test_find_and_rename_use_the_same_cr_boundaries(tmp_path, file, source, call):
    root = _project(tmp_path, {file: source})
    for run in (_py, _run):
        result = run(["find", "old($X)", file, "--output=code"], root)
        assert result.returncode == 0, result.stderr
        assert call in result.stdout and "café" not in result.stdout
    command = ["edit", "rename", file + "::old"]
    rust_root, py_root, rust, py = _apply_both(
        tmp_path, {file: source}, command + ["next_name", "--apply"],
        command + ["--to", "next_name", "--apply"],
    )
    assert rust.returncode == py.returncode == 0, (rust.stderr, py.stderr)
    expected = source.replace("old(", "next_name(").replace("next_name(3) café", "old(3) café")
    for project in (rust_root, py_root):
        assert (project / file).read_bytes() == expected.encode()


def test_rename_method_selector_targets_the_method(tmp_path: Path) -> None:
    rust_root, py_root, rust, py = _apply_both(
        tmp_path,
        RENAME_FILES,
        ["edit", "rename", "pkg/a.py::Other.foo", "zip", "--apply"],
        ["edit", "rename", "pkg/a.py::Other.foo", "--to", "zip", "--apply"],
    )
    assert rust.returncode == 0, rust.stderr
    for rel in RENAME_FILES:
        assert (rust_root / rel).read_text(encoding="utf-8") == (py_root / rel).read_text(encoding="utf-8"), rel
    a = (rust_root / "pkg/a.py").read_text(encoding="utf-8")
    assert "    def zip(self):" in a and "def foo(x):" in a


@pytest.mark.parametrize(
    "new_name",
    [
        "existing",  # already defined in the defining file
        "zap",  # already bound in an importing file
        "class",  # would not parse
        "a b",  # not an identifier
        "",
    ],
)
def test_rename_conflict_aborts_before_writing_anything(tmp_path: Path, new_name: str) -> None:
    root = _project(tmp_path, RENAME_FILES)
    for apply in ([], ["--apply"]):
        res = _run(["edit", "rename", "pkg/a.py::foo", new_name, *apply], root)
        assert res.returncode != 0, res.stdout
        assert res.stdout == ""
        assert "error" in res.stderr.lower()
        for rel, text in RENAME_FILES.items():
            assert (root / rel).read_text(encoding="utf-8") == text, rel


def test_rename_conflicts_match_the_python_cli(tmp_path: Path) -> None:
    for new_name in ("existing", "zap", "class"):
        _rust_root, py_root, rust, py = _apply_both(
            tmp_path / new_name,
            RENAME_FILES,
            ["edit", "rename", "pkg/a.py::foo", new_name, "--apply"],
            ["edit", "rename", "pkg/a.py::foo", "--to", new_name, "--apply"],
        )
        assert py.returncode != 0 and rust.returncode != 0
        for rel, text in RENAME_FILES.items():
            assert (py_root / rel).read_text(encoding="utf-8") == text, rel


@pytest.mark.parametrize("replacement", ["get", "value", "type"])
def test_contextual_typescript_names_are_valid_bindings(tmp_path, replacement):
    source = "export function greet(x: number) { return x; }\n"
    args = ["edit", "rename", "a.ts::greet"]
    rust_root, py_root, rust, py = _apply_both(
        tmp_path, {"a.ts": source}, [*args, replacement, "--apply"], [*args, "--to", replacement, "--apply"],
    )
    assert rust.returncode == py.returncode == 0, (rust.stderr, py.stderr)
    for root in (rust_root, py_root):
        assert (root / "a.ts").read_text() == source.replace("greet", replacement)


def test_references_and_rename_fail_on_a_skipped_client(tmp_path):
    source = "def lookup(): pass\n"
    broken = b"from lib import lookup\nlookup()\n# \xff\n"
    for run, dest in ((_py, ["--to", "fetch"]), (_run, ["fetch"])):
        project = _project(tmp_path / run.__name__, {"lib.py": source})
        client = project / "client.py"
        client.write_bytes(broken)
        selector = "lib.py::lookup"
        for args in (["analyze", "refs", selector], ["edit", "rename", selector, *dest, "--apply"]):
            result = run(args, project)
            assert result.returncode != 0 and "client.py" in result.stderr, (result.stdout, result.stderr)
        assert (project / "lib.py").read_text() == source
        assert client.read_bytes() == broken
        client.write_text("from lib import lookup\nlookup()\n")
        assert run(["analyze", "refs", selector], project).returncode == 0


def test_rename_unknown_symbol_is_an_error(tmp_path: Path) -> None:
    root = _project(tmp_path, RENAME_FILES)
    res = _run(["edit", "rename", "pkg/a.py::nosuch", "x", "--apply"], root)
    assert res.returncode != 0
    assert "not found" in res.stderr


def _ref_sites(rows: list[dict]) -> set[tuple[str, int]]:
    return {(Path(r["file_path"]).name, r["line"]) for r in rows}


def test_refs_use_the_selected_definition(tmp_path: Path) -> None:
    rust_root, _py_root, rust, py = _apply_both(
        tmp_path, RENAME_FILES, ["analyze", "refs", "pkg/a.py::foo", "--json"],
    )
    assert rust.returncode == 0, rust.stderr
    assert py.returncode == 0, py.stderr
    rows = json.loads(rust.stdout)
    assert {r["symbol_qn"] for r in rows} == {"pkg.a.foo"}
    assert _ref_sites(rows) == _ref_sites(json.loads(py.stdout))
    assert _ref_sites(rows) == {("a.py", 6), ("a.py", 11), ("b.py", 1), ("b.py", 7)}

    res = _run(["analyze", "refs", "pkg/c.py::foo", "--json"], rust_root)
    assert res.returncode == 0, res.stderr
    assert _ref_sites(json.loads(res.stdout)) == {("c.py", 1), ("c.py", 6)}

    res = _run(["analyze", "refs", "pkg/a.py::Other.foo", "--json"], rust_root)
    assert res.returncode == 0, res.stderr
    assert {r["symbol_qn"] for r in json.loads(res.stdout)} == {"pkg.a.Other.foo"}


def test_callers_and_impact_use_the_selected_definition(tmp_path: Path) -> None:
    root = _project(tmp_path, RENAME_FILES)
    res = _run(["analyze", "refs", "pkg/c.py::foo", "--callers", "--json"], root)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == ["pkg.c.call"]

    res = _run(["analyze", "impact", "pkg/c.py::foo", "--json"], root)
    assert res.returncode == 0, res.stderr
    impact = json.loads(res.stdout)
    assert impact["seeds"] == ["pkg.c.foo"]
    assert {edge[0] for edge in impact["edges"]} == {"pkg.c.call"}


@pytest.mark.parametrize(
    "args",
    [
        ["analyze", "refs", "pkg/a.py::nosuch"],
        ["analyze", "refs", "foo"],  # three definitions share the name
        ["analyze", "refs", "no_such_symbol_anywhere"],
        ["analyze", "impact", "pkg/a.py::nosuch"],
        ["analyze", "impact", "foo"],
        ["analyze", "impact"],
    ],
)
def test_refs_and_impact_refuse_unknown_or_ambiguous_symbols(tmp_path: Path, args: list[str]) -> None:
    root = _project(tmp_path, RENAME_FILES)
    res = _run([*args, "--project", str(root)], root)
    assert res.returncode != 0, res.stdout
    assert res.stdout == ""
    assert "error" in res.stderr.lower()


# ---------------------------------------------------------------------------
# Component edits: same result as the Python CLI, never unparseable code
# ---------------------------------------------------------------------------

COMPONENTS = '''import functools


@functools.lru_cache(maxsize=None)
def cached(a, b=2):
    """Doc."""
    return a + b


class K(Base):
    @property
    def p(self):
        return 1

    def q(self, x):
        y = x
        return y


class Plain:
    pass


def typed(a: int, **kwargs) -> int:
    return a


def tail():
    return 0
'''


@pytest.mark.parametrize(
    "edit",
    [
        ["add", "m.py::tail[params]", "z=1"],
        ["add", "m.py::K.q[params]", "z=1"],
        ["add", "m.py::typed[params]", "z=1"],  # goes before **kwargs
        ["add", "m.py::cached[decorators]", "@staticmethod"],
        ["add", "m.py::tail[decorators]", "@staticmethod"],
        ["add", "m.py::tail[decorators]", "staticmethod"],
        ["add", "m.py::K[bases]", "Mixin"],
        ["add", "m.py::Plain[bases]", "Mixin"],
        ["rm", "m.py::cached[params][a]"],
        ["rm", "m.py::cached[params][b]"],
        ["rm", "m.py::cached[params]"],
        ["rm", "m.py::cached[decorators]"],
        ["rm", "m.py::cached[decorators][0]"],
        ["rm", "m.py::K.p[decorators][0]"],
        ["rm", "m.py::K[bases]"],
        ["rm", "m.py::K[bases][0]"],
        ["rm", "m.py::typed[returns]"],
        ["rm", "m.py::tail[returns]"],  # nothing to remove: a no-op in both
        ["rm", "m.py::cached"],
        ["rm", "m.py::K.q"],
        ["set", "m.py::tail[returns]", "int"],
        ["set", "m.py::typed[returns]", "str"],
        ["set", "m.py::cached[body]", "return 5"],
        ["set", "m.py::cached[body]", "x = 1\nreturn x"],
        ["set", "m.py::cached[params]", "x, y"],
        ["set", "m.py::cached[params][b]", "c=3"],
        ["set", "m.py::cached[decorators]", "functools.cache"],
        ["set", "m.py::K[bases]", "A, B"],
    ],
    ids=lambda edit: " ".join(edit).replace("\n", "\\n"),
)
def test_component_edit_matches_python_cli(tmp_path: Path, edit: list[str]) -> None:
    rust_root, py_root, rust, py = _apply_both(
        tmp_path, {"m.py": COMPONENTS}, ["edit", *edit, "--apply"],
    )
    assert rust.returncode == 0, rust.stderr
    assert py.returncode == 0, py.stderr
    after = (rust_root / "m.py").read_text(encoding="utf-8")
    assert after == (py_root / "m.py").read_text(encoding="utf-8")
    ast.parse(after)

    # Dry-run is the default: same diff, file untouched.
    dry_root = _project(tmp_path / "dry", {"m.py": COMPONENTS})
    dry = _run(["edit", *edit], dry_root)
    assert dry.returncode == 0, dry.stderr
    assert dry.stdout == rust.stdout
    assert (dry_root / "m.py").read_text(encoding="utf-8") == COMPONENTS


@pytest.mark.parametrize(
    ("edit", "expected"),
    [
        # Nested symbols and undecorated definitions: the lines keep the
        # definition's indentation (the Python CLI writes them at column 0).
        (["add", "m.py::K.q[decorators]", "staticmethod"], "    @staticmethod\n    def q(self, x):\n"),
        (["add", "m.py::K.p[decorators]", "functools.cache"], "    @property\n    @functools.cache\n    def p(self):\n"),
        (["set", "m.py::K.q[body]", "return x * 2"], "    def q(self, x):\n        return x * 2\n"),
        (["set", "m.py::tail[decorators]", "functools.cache"], "@functools.cache\ndef tail():\n"),
        (["set", "m.py::Plain[bases]", "A"], "class Plain(A):\n"),
    ],
    ids=lambda value: " ".join(value) if isinstance(value, list) else None,
)
def test_component_edit_keeps_code_valid(tmp_path: Path, edit: list[str], expected: str) -> None:
    root = _project(tmp_path, {"m.py": COMPONENTS})
    res = _run(["edit", *edit, "--apply"], root)
    assert res.returncode == 0, res.stderr
    after = (root / "m.py").read_text(encoding="utf-8")
    assert expected in after
    ast.parse(after)


@pytest.mark.parametrize(
    "edit",
    [
        ["add", "m.py::tail[body]", "print(1)"],  # body is not a list
        ["add", "m.py::tail[returns]", "int"],
        ["rm", "m.py::tail[body]"],
        ["set", "m.py::tail[params]", "(("],  # result would not parse
        ["set", "m.py::tail[returns]", "-> ("],
        ["set", "m.py::tail", "x = 1"],  # whole-symbol replacement: unsupported
        ["add", "m.py::tail", "x = 1"],
        ["add", "m.py::tail[params][0]", "z"],
        ["add", "m.py::tail[params]", ""],
        ["rm", "m.py::cached[params][nosuch]"],
        ["rm", "m.py::cached[decorators][7]"],
        ["set", "m.py::K[params]", "x"],  # a class has no parameters
        ["set", "m.py::tail[bases]", "x"],
    ],
    ids=lambda edit: " ".join(edit),
)
def test_component_edit_refuses_instead_of_damaging(tmp_path: Path, edit: list[str]) -> None:
    root = _project(tmp_path, {"m.py": COMPONENTS})
    res = _run(["edit", *edit, "--apply"], root)
    assert res.returncode != 0, res.stdout
    assert res.stdout == ""
    assert "error" in res.stderr.lower()
    assert (root / "m.py").read_text(encoding="utf-8") == COMPONENTS


# ---------------------------------------------------------------------------
# .emend/mappings.yaml is shared with the Python CLI
# ---------------------------------------------------------------------------


def _python_written_mappings(root: Path) -> Path:
    for args in (
        ["map", "add", "svc-a", "users.create", "svc-b", "POST /users", "--evidence", "seen in logs"],
        ["map", "add", "svc-a", "users.delete", "svc-b", "DELETE /users"],
        ["map", "add-module", "payments", "--repo", "org/payments", "--path", "../payments"],
    ):
        res = _py(args, root)
        assert res.returncode == 0, res.stderr
    path = root / ".emend" / "mappings.yaml"
    # Content this tool does not know about must survive a rewrite.
    path.write_text(
        path.read_text(encoding="utf-8")
        + "team_notes:\n  owner: platform\n",
        encoding="utf-8",
    )
    return path


def test_map_add_keeps_python_written_mappings(tmp_path: Path) -> None:
    import yaml

    root = _project(tmp_path, {"a.py": "x = 1\n"})
    path = _python_written_mappings(root)

    res = _run(["map", "lookup", "users.create", "--json"], root)
    assert res.returncode == 0, res.stderr
    hits = json.loads(res.stdout)
    assert [(h["target_identifier"], h["evidence"]) for h in hits] == [("POST /users", "seen in logs")]

    res = _run(["map", "add", "orders.place", "POST /orders", "--relationship", "calls"], root)
    assert res.returncode == 0, res.stderr
    res = _run(["map", "add-module", "billing", "org/billing", "src"], root)
    assert res.returncode == 0, res.stderr

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert list(data) == ["identifier_mappings", "module_mappings", "team_notes"]
    assert [m["source_identifier"] for m in data["identifier_mappings"]] == [
        "users.create", "users.delete", "orders.place",
    ]
    assert data["identifier_mappings"][0]["evidence"] == "seen in logs"
    assert data["identifier_mappings"][2]["relationship"] == "calls"
    assert data["module_mappings"] == [
        {"module_prefix": "payments", "repo": "org/payments", "path": "../payments"},
        {"module_prefix": "billing", "repo": "org/billing", "subpath": "src"},
    ]
    assert data["team_notes"] == {"owner": "platform"}

    # Each CLI sees what the other wrote.
    for identifier, target in (("users.create", "POST /users"), ("orders.place", "POST /orders")):
        py = _py(["map", "lookup", identifier], root)
        assert py.returncode == 0, py.stderr
        assert target in py.stdout
    res = _run(["map", "list-modules", "--json"], root)
    assert [(m["module_prefix"], m["local_path"]) for m in json.loads(res.stdout)] == [
        ("payments", "../payments"), ("billing", ""),
    ]


def test_map_rm_removes_only_the_match_and_never_rewrites_without_one(tmp_path: Path) -> None:
    import yaml

    root = _project(tmp_path, {"a.py": "x = 1\n"})
    path = _python_written_mappings(root)
    before = path.read_bytes()

    for args in (["map", "rm", "no.such.identifier"], ["map", "rm-module", "nosuch"]):
        res = _run(args, root)
        assert res.returncode == 1
        assert path.read_bytes() == before

    res = _run(["map", "rm", "users.create"], root)
    assert res.returncode == 0, res.stderr
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert [m["source_identifier"] for m in data["identifier_mappings"]] == ["users.delete"]
    assert data["module_mappings"][0]["module_prefix"] == "payments"
    assert data["team_notes"] == {"owner": "platform"}


@pytest.mark.parametrize(
    "content",
    [
        "identifier_mappings: [unclosed\n",
        "- a\n- list\n",
        "identifier_mappings: not-a-list\n",
    ],
)
def test_map_never_rewrites_a_file_it_could_not_load(tmp_path: Path, content: str) -> None:
    root = _project(tmp_path, {"a.py": "x = 1\n"})
    path = root / ".emend" / "mappings.yaml"
    path.parent.mkdir()
    path.write_text(content, encoding="utf-8")
    for args in (
        ["map", "add", "a.b", "c.d"],
        ["map", "add-module", "pkg", "org/repo", "src"],
        ["map", "rm", "a.b"],
        ["map", "lookup", "a.b"],
    ):
        res = _run(args, root)
        assert res.returncode != 0, args
        assert "error" in res.stderr.lower()
        assert path.read_text(encoding="utf-8") == content


# ---------------------------------------------------------------------------
# edit replace: captures are substituted once; nothing is half-applied
# ---------------------------------------------------------------------------


def test_replace_never_rescans_captured_text(tmp_path: Path) -> None:
    """A capture whose text contains `$B` must not have that `$B` substituted."""
    source = 'emit("price $B", total)\n'
    edit = ["edit", "replace", "emit($A, $B)", "send($B, $A)", "d.py", "--apply"]
    rust_root, py_root, rust, py = _apply_both(tmp_path, {"d.py": source}, edit)
    assert rust.returncode == 0, rust.stderr
    expected = 'send(total, "price $B")\n'
    assert (py_root / "d.py").read_text(encoding="utf-8") == expected
    assert (rust_root / "d.py").read_text(encoding="utf-8") == expected
    # The old result depended on per-process hash order; repeat in fresh processes.
    for attempt in range(8):
        root = _project(tmp_path / f"again{attempt}", {"d.py": source})
        assert _run(edit, root).returncode == 0
        assert (root / "d.py").read_text(encoding="utf-8") == expected


def test_replace_skips_non_utf8_files_and_applies_the_rest(tmp_path: Path) -> None:
    files = {"a.py": "print(1)\n", "z.py": "print(3)\n"}
    latin = b'x = "caf\xe9"\nprint(2)\n'
    edit = ["edit", "replace", "print($A)", "log($A)", ".", "--apply"]
    rust_root = _project(tmp_path / "rust" / "proj", files)
    py_root = _project(tmp_path / "python" / "proj", files)
    for root in (rust_root, py_root):
        (root / "m_latin.py").write_bytes(latin)
    rust = _run(edit, rust_root)
    py = _py(edit, py_root)
    assert rust.returncode == 0, rust.stderr
    assert py.returncode == 0, py.stderr
    for rel in files:
        after = (rust_root / rel).read_text(encoding="utf-8")
        assert after == (py_root / rel).read_text(encoding="utf-8")
        assert after.startswith("log(")
    assert (rust_root / "m_latin.py").read_bytes() == latin
    assert "m_latin.py" in rust.stderr and "UTF-8" in rust.stderr


def test_replace_that_would_break_syntax_writes_nothing(tmp_path: Path) -> None:
    files = {"a.py": "old_api(1)\n", "b.py": "def f():\n    return old_api(2)\n"}
    root = _project(tmp_path, files)
    res = _run(["edit", "replace", "old_api($X)", "new_api($X", ".", "--apply"], root)
    assert res.returncode != 0
    assert res.stdout == ""
    assert "unparseable" in res.stderr
    for rel, text in files.items():
        assert (root / rel).read_text(encoding="utf-8") == text


# ---------------------------------------------------------------------------
# check / lint / policy: evaluate the whole rules document or refuse
# ---------------------------------------------------------------------------

LINT_APP = '''import os
from flask import request


def handler(cursor):
    q = request.args.get("q")
    print(q)
    eval(q)
    cursor.execute(q)


def legacy():
    os.system("ls")
    old_api(1)
'''

# Everything here is evaluated by both CLIs: a macro, the `match`/`fix`
# spellings, a merge key, a language scope and a flow rule.
RULES_SUPPORTED = '''defaults: &defaults
  severity: error
  message: "merged message"
macros:
  DANGER: "eval($X)"
rules:
  no-eval:
    <<: *defaults
    find: "{DANGER}"
  no-print:
    match: "print($X)"
    fix: "log($X)"
    message: "no print"
  ts-only:
    find: "print($X)"
    language: typescript
    message: "must not fire on python files"
  sqli:
    flows-from: "request.args.get($K)"
    flows-to: "cursor.execute($Q)"
    message: "SQL injection"
    severity: error
deadcode: false
duplicate:
  enabled: false
'''


def _lint_project(root: Path, rules: str, files: dict[str, str] | None = None) -> Path:
    return _project(root, {"src/app.py": LINT_APP, ".emend/rules.yaml": rules, **(files or {})})


def _violation_keys(stdout: str) -> list[tuple[str, str, str, int, str, str]]:
    """Violations reduced to what both CLIs must agree on (paths as file names)."""
    return sorted(
        (
            v["rule"], v["kind"], Path(v["file"]).name, v["line"], v["severity"],
            re.sub(r"\(also at \S*/", "(also at ", v["message"]),
        )
        for v in json.loads(stdout)
    )


@pytest.mark.parametrize("command", ["check", "lint"])
def test_check_reports_what_the_python_cli_reports(tmp_path: Path, command: str) -> None:
    rust_root = _lint_project(tmp_path / "rust" / "proj", RULES_SUPPORTED)
    py_root = _lint_project(tmp_path / "python" / "proj", RULES_SUPPORTED)
    rust = _run([command, ".", "--json"], rust_root)
    assert rust.returncode == 1, rust.stderr
    found = _violation_keys(rust.stdout)
    assert found == [
        ("no-eval", "match", "app.py", 8, "error", "merged message"),
        ("no-print", "match", "app.py", 7, "warning", "no print"),
        ("sqli", "flow", "app.py", 9, "error", "SQL injection"),
    ]
    # `emend lint` has no --json in the Python CLI; `check` is the common contract.
    py = _py(["check", ".", "--json"], py_root)
    assert py.returncode == 1, py.stderr
    assert found == _violation_keys(py.stdout)

    text = _run([command, "."], rust_root)
    assert text.returncode == 1
    assert "app.py:9:4: [flow:sqli] SQL injection" in text.stdout


def test_check_clean_project_exits_zero(tmp_path: Path) -> None:
    root = _project(tmp_path, {"src/app.py": "x = 1\n", ".emend/rules.yaml": RULES_SUPPORTED})
    for command in ("check", "lint", "policy"):
        res = _run([command, "."], root)
        assert res.returncode == 0, (command, res.stderr)


@pytest.mark.parametrize(
    ("rules", "named"),
    [
        (
            "policies:\n  - name: no-os-system\n    checks:\n      - type: structural\n        pattern: 'os.system($X)'\n",
            "policies[no-os-system] (structural checks)",
        ),
        (
            "rules:\n  sqli:\n    flows-from: 'request.args.get($K)'\n    flows-to: 'cursor.execute($Q)'\n    not-through: 'escape($X)'\n",
            "rules.sqli.not-through",
        ),
        (
            "rules:\n  r:\n    flows-from: 'a($K)'\n    flows-to: 'b($Q)'\n    quantifier: some_path\n",
            "rules.r.quantifier",
        ),
        (
            "rules:\n  r:\n    flows-from: 'a($K)'\n    flows-to: 'b($Q)'\n    scope-sanitizers: ['commit()']\n",
            "rules.r.scope-sanitizers",
        ),
        (
            "rules:\n  r:\n    flows-from: {pattern: 'a($K)', effect: 'reads($K)'}\n    flows-to: 'b($Q)'\n",
            "rules.r.flows-from.effect",
        ),
        ("rules:\n  r:\n    flow:\n      from: 'a($K)'\n      to: 'b($Q)'\n", "rules.r.flow"),
        ("rules:\n  r:\n    find: 'print($X)'\n    where: 'def test_*'\n", "rules.r.where"),
        (
            "rules:\n  r:\n    type-check:\n      selector: 'f'\n      expected: 'int'\n",
            "rules.r.type-check",
        ),
        ("rules:\n  r:\n    message: 'does nothing'\n", "rules.r"),
        ("deadcode:\n  exclude-references-from: ['tests']\n", "deadcode.exclude-references-from"),
        ("deadcode:\n  strings-count-as-references: true\n", "deadcode.strings-count-as-references"),
    ],
    ids=lambda value: value if "\n" not in value else None,
)
def test_check_refuses_configuration_it_cannot_evaluate(tmp_path: Path, rules: str, named: str) -> None:
    """A partly evaluated document must not look like a clean (or complete) run."""
    root = _project(tmp_path, {"src/app.py": "x = 1\n", ".emend/rules.yaml": rules})
    res = _run(["check", "."], root)
    assert res.returncode == 2, res.stdout
    assert named in res.stderr
    assert "cannot evaluate" in res.stderr


def test_lint_and_policy_split_the_document_like_the_python_cli(tmp_path: Path) -> None:
    rules = (
        "rules:\n  no-print:\n    find: 'print($X)'\n    message: 'no print'\n"
        "policies:\n  - name: no-os-system\n    checks:\n      - type: structural\n        pattern: 'os.system($X)'\n"
    )
    root = _lint_project(tmp_path, rules)
    # lint does not look at policies, so it can answer.
    lint = _run(["lint", ".", "--json"], root)
    assert lint.returncode == 1, lint.stderr
    assert [v["rule"] for v in json.loads(lint.stdout)] == ["no-print"]
    # policy and check would have to evaluate them.
    for command in ("policy", "check"):
        res = _run([command, "."], root)
        assert res.returncode == 2, command
        assert "policies[no-os-system]" in res.stderr


def test_trace_refuses_a_trace_section_instead_of_reporting_no_flows(tmp_path: Path) -> None:
    rules = (
        "trace:\n  labels: [user_input]\n  sources:\n    - {pattern: 'request.args.get($X)', label: user_input}\n"
        "  sinks:\n    - {pattern: 'cursor.execute($X)', label: user_input, message: SQLi}\n"
    )
    root = _lint_project(tmp_path, rules)
    res = _run(["analyze", "trace", "."], root)
    assert res.returncode == 2
    assert res.stdout == ""
    assert "trace" in res.stderr and "cannot evaluate" in res.stderr
    # `check` and `lint` never evaluate `trace:` (nor does the Python CLI).
    assert _run(["check", "."], root).returncode == 0


@pytest.mark.parametrize(
    ("setting", "expect_dead"),
    [
        ("deadcode: false\n", False),
        ("deadcode: off\n", False),
        ("deadcode:\n  enabled: false\n", False),
        ("deadcode:\n  enabled: no\n", False),
        ("deadcode: true\n", True),
        ("deadcode:\n  entry-point-names: ['handler']\n", True),
    ],
)
def test_check_honours_deadcode_switch(tmp_path: Path, setting: str, expect_dead: bool) -> None:
    root = _lint_project(tmp_path, "rules: {}\n" + setting)
    res = _run(["check", ".", "--json"], root)
    dead = sorted(v["message"].rsplit(": ", 1)[1] for v in json.loads(res.stdout) if v["kind"] == "deadcode")
    if not expect_dead:
        assert res.returncode == 0, res.stdout
        assert dead == []
    elif "entry-point-names" in setting:
        assert res.returncode == 1
        assert dead == ["legacy"]
    else:
        assert res.returncode == 1
        assert dead == ["handler", "legacy"]


def test_check_honours_enabled_and_language(tmp_path: Path) -> None:
    rules = (
        "rules:\n"
        "  off-false:\n    find: 'old_api($X)'\n    enabled: false\n"
        "  off-word:\n    find: 'os.system($X)'\n    enabled: off\n"
        "  off-flow:\n    flows-from: 'request.args.get($K)'\n    flows-to: 'cursor.execute($Q)'\n    enabled: no\n"
        "  off-unsupported:\n    find: 'eval($X)'\n    where: 'def *'\n    enabled: false\n"
        "  py-rule:\n    find: 'print($X)'\n    language: python\n"
        "  ts-rule:\n    find: 'print($X)'\n    language: typescript\n"
    )
    root = _lint_project(tmp_path, rules, {"src/web.ts": "export function f(x: string) {\n  print(x);\n}\n"})
    args = ["check", ".", "--json"]
    native = _run(args, root)
    # A directory defaults to Python in the Typer CLI. Select both languages.
    python = [_py(["-L", lang, *args], root) for lang in ("python", "typescript")]
    for res in (native, *python):
        assert res.returncode == 1, res.stderr
    assert _violation_keys(native.stdout) == sorted(key for res in python for key in _violation_keys(res.stdout))
    assert sorted((v["rule"], Path(v["file"]).name) for v in json.loads(native.stdout)) == [
        ("py-rule", "app.py"),
        ("ts-rule", "web.ts"),
    ]


DUPLICATED = '''def summarize_{n}(items, scale, offset):
    total = 0
    count = 0
    for item in items:
        adjusted = item * scale + offset
        if adjusted > 10:
            total += adjusted * 2
            count += 1
        elif adjusted > 0:
            total += adjusted
            count += 1
        else:
            total -= adjusted
    if count == 0:
        return 0
    return total // count
'''


@pytest.mark.parametrize("key", ["duplicate-code", "duplicate"])
def test_check_runs_duplicate_rule_under_both_spellings(tmp_path: Path, key: str) -> None:
    files = {"src/one.py": DUPLICATED.format(n=1), "src/two.py": DUPLICATED.format(n=2)}
    root = _project(tmp_path / "on", {**files, ".emend/rules.yaml": f"{key}:\n  min-score: 0\n"})
    res = _run(["check", ".", "--json"], root)
    assert res.returncode == 1, res.stderr
    rust_keys = _violation_keys(res.stdout)
    assert {key[1] for key in rust_keys} == {"duplicate-code"}
    assert {key[2] for key in rust_keys} == {"one.py", "two.py"}
    # Same clusters, members and messages as the Python rule.
    py = _py(["check", ".", "--json"], root)
    assert rust_keys == _violation_keys(py.stdout)
    root = _project(tmp_path / "off", {**files, ".emend/rules.yaml": f"{key}:\n  enabled: false\n"})
    assert _run(["check", "."], root).returncode == 0


def test_datalog_rule_failure_is_an_error(tmp_path: Path) -> None:
    ok = "rules:\n  functions:\n    datalog: \"?[name] := *symbol[_, _, name, 'function', _, _, _]\"\n    message: found\n"
    root = _lint_project(tmp_path / "ok", ok)
    res = _run(["check", ".", "--json"], root)
    assert res.returncode == 1, res.stderr
    assert sorted(v["row"][0] for v in json.loads(res.stdout)) == ["handler", "legacy"]

    broken = "rules:\n  broken:\n    datalog: \"?[x] := *no_such_relation[x]\"\n"
    root = _lint_project(tmp_path / "broken", broken)
    res = _run(["check", "."], root)
    assert res.returncode == 2, res.stdout
    assert "broken" in res.stderr and "datalog query failed" in res.stderr


def test_bad_pattern_or_missing_config_is_an_error(tmp_path: Path) -> None:
    root = _lint_project(tmp_path / "bad", "rules:\n  bad:\n    find: 'print($X'\n")
    res = _run(["check", "."], root)
    assert res.returncode == 2
    assert "bad" in res.stderr
    root = _project(tmp_path / "none", {"src/app.py": "x = 1\n"})
    assert _run(["check", "."], root).returncode == 2


def test_lint_positive_scope_matches_python_before_and_after_fix(tmp_path: Path) -> None:
    source = "def keep(): old(1)\ndef test_run(): old(2)\n"
    files = {
        "app.py": source,
        ".emend/rules.yaml": "rules:\n  upgrade:\n    find: old($X)\n    replace: fresh($X)\n    within: def test_*\n",
    }
    for run, directory in ((_py, "py"), (_run, "rust")):
        root = _project(tmp_path / directory, files)
        report = run(["check", ".", "--json"], root)
        assert report.returncode == 1, report.stderr
        assert [v["line"] for v in json.loads(report.stdout)] == [2]
        run(["lint", ".", "--fix"], root)
        assert (root / "app.py").read_text() == source.replace("old(2)", "fresh(2)")
        assert run(["check", ".", "--json"], root).returncode == 0


def test_lint_file_alias_and_exclusions_match_python(tmp_path: Path) -> None:
    sources = ["src/app.py", "src/generated.py", "src/skip.py", "other.py"]
    files = {file: "old(1)\n" for file in sources}
    files[".emend/rules.yaml"] = (
        "exclude-paths: [src/generated.py]\nrules:\n  upgrade:\n    find: old($X)\n"
        "    file: src/**\n    exclude-paths: [src/skip.py]\n    replace: fresh($X)\n"
    )
    for run, directory in ((_py, "py"), (_run, "rust")):
        root = _project(tmp_path / directory, files)
        for scope in (".", "src", str(root / "src"), "src/app.py"):
            report = run(["check", scope, "--json"], root)
            assert report.returncode == 1, report.stderr
            assert [Path(r["file"]).name for r in json.loads(report.stdout)] == ["app.py"]
        (error, message), = _mcp_calls(root, [("check", {})])
        assert not error, message
        assert [Path(r["file"]).name for r in json.loads(message)["violations"]] == ["app.py"]
        run(["lint", ".", "--fix"], root)
        assert [(root / file).read_text() for file in sources] == ["fresh(1)\n"] + ["old(1)\n"] * 3


@pytest.mark.parametrize("scope", [
    "within: null", "inside: def\n    not-within: class", "not_inside: []", "files: []",
    "language: null", "file: src/**\n    files: lib/**", "not-where: def",
])
def test_lint_refuses_ambiguous_fixes(tmp_path: Path, scope: str) -> None:
    files = {
        "app.py": "old(1)\n",
        ".emend/rules.yaml": f"rules:\n  upgrade:\n    find: old($X)\n    replace: fresh($X)\n    {scope}\n",
    }
    for run, directory in ((_py, "py"), (_run, "rust")):
        root = _project(tmp_path / directory, files)
        failure = run(["lint", ".", "--fix"], root)
        assert failure.returncode != 0
        assert "upgrade" in failure.stderr + failure.stdout
        assert (root / "app.py").read_text() == files["app.py"]


def test_lint_fix_applies_valid_fixes_and_matches_python(tmp_path: Path) -> None:
    rules = (
        "rules:\n"
        "  no-print:\n    find: 'print($X)'\n    replace: 'log($X)'\n    message: 'no print'\n"
        "  ts-only:\n    find: 'eval($X)'\n    replace: 'safe_eval($X)'\n    language: typescript\n"
        "  no-fix:\n    find: 'old_api($X)'\n    message: 'still here'\n"
    )
    rust_root = _lint_project(tmp_path / "rust" / "proj", rules)
    py_root = _lint_project(tmp_path / "python" / "proj", rules)
    rust = _run(["lint", ".", "--fix"], rust_root)
    py = _py(["lint", ".", "--fix"], py_root)
    after = (rust_root / "src/app.py").read_text(encoding="utf-8")
    assert after == (py_root / "src/app.py").read_text(encoding="utf-8")
    assert "    log(q)\n" in after
    assert "    eval(q)\n" in after  # the typescript-only fix does not touch python
    # What a fix cannot resolve is still reported.
    assert rust.returncode == 1 and py.returncode == 1
    assert "[match:no-fix] still here" in rust.stdout
    assert "no-print" not in rust.stdout


def test_lint_fix_refuses_a_fix_that_breaks_the_file(tmp_path: Path) -> None:
    rules = "rules:\n  swap:\n    find: 'old_api($X)'\n    replace: 'new_api($X'\n"
    root = _lint_project(tmp_path, rules)
    res = _run(["lint", ".", "--fix"], root)
    assert res.returncode == 2
    assert "swap" in res.stderr and "unparseable" in res.stderr
    assert (root / "src/app.py").read_text(encoding="utf-8") == LINT_APP


@pytest.mark.parametrize("command", ["check", "policy"])
def test_fix_exists_only_on_lint(tmp_path: Path, command: str) -> None:
    rules = "rules:\n  swap:\n    find: 'old_api($X)'\n    replace: 'new_api($X)'\n"
    root = _lint_project(tmp_path, rules)
    res = _run([command, ".", "--fix"], root)
    assert res.returncode == 2
    assert "--fix" in res.stderr
    assert (root / "src/app.py").read_text(encoding="utf-8") == LINT_APP


# ---------------------------------------------------------------------------
# facts.db: checked against the sources, rebuilt beside and renamed into place
# ---------------------------------------------------------------------------


def _callers_of_c_foo(root: Path) -> list[str]:
    res = _run(["analyze", "refs", "pkg/c.py::foo", "--callers", "--json"], root)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def test_facts_follow_source_edits(tmp_path: Path) -> None:
    root = _project(tmp_path, RENAME_FILES)
    assert _callers_of_c_foo(root) == ["pkg.c.call"]

    # An edited file.
    (root / "pkg/c.py").write_text(RENAME_C + "\n\ndef newcaller():\n    return foo()\n", encoding="utf-8")
    assert _callers_of_c_foo(root) == ["pkg.c.call", "pkg.c.newcaller"]

    # A new file, then its removal.
    (root / "pkg/d.py").write_text("from pkg.c import foo\n\n\ndef from_d():\n    return foo()\n", encoding="utf-8")
    assert _callers_of_c_foo(root) == ["pkg.c.call", "pkg.c.newcaller", "pkg.d.from_d"]
    (root / "pkg/d.py").unlink()
    assert _callers_of_c_foo(root) == ["pkg.c.call", "pkg.c.newcaller"]

    # A renamed function is not reported under its old name.
    (root / "pkg/c.py").write_text(RENAME_C.replace("def call()", "def call_renamed()"), encoding="utf-8")
    res = _run(["analyze", "deadcode", ".", "--json"], root)
    names = {s["name"] for s in json.loads(res.stdout)["dead_symbols"]}
    assert "call_renamed" in names and "call" not in names


def test_facts_rebuild_never_writes_the_published_file_in_place(tmp_path: Path) -> None:
    import sqlite3

    root = _project(tmp_path, RENAME_FILES)
    assert _callers_of_c_foo(root) == ["pkg.c.call"]
    cache = root / ".emend" / "cache"
    facts = cache / "facts.db"
    first_inode = facts.stat().st_ino

    # Unchanged sources: the published file is reused, not rebuilt.
    assert _callers_of_c_foo(root) == ["pkg.c.call"]
    assert facts.stat().st_ino == first_inode

    # A reader (as the Python package would be) holding the published file.
    reader = sqlite3.connect(f"file:{facts}?mode=ro", uri=True)
    try:
        reader.execute("BEGIN")
        before = reader.execute("SELECT COUNT(*) FROM symbol").fetchone()[0]

        (root / "pkg/c.py").write_text(RENAME_C + "\n\ndef newcaller():\n    return foo()\n", encoding="utf-8")
        assert _callers_of_c_foo(root) == ["pkg.c.call", "pkg.c.newcaller"]

        # The stale file was replaced by a new one; the reader's file is intact.
        assert facts.stat().st_ino != first_inode
        assert reader.execute("SELECT COUNT(*) FROM symbol").fetchone()[0] == before
        assert reader.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        reader.close()
    with sqlite3.connect(f"file:{facts}?mode=ro", uri=True) as fresh:
        assert fresh.execute("SELECT COUNT(*) FROM symbol").fetchone()[0] == before + 1
        assert fresh.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    leftovers = sorted(p.name for p in cache.iterdir() if p.name.startswith("native-build-"))
    assert leftovers == []
    assert not (cache / "facts.db-wal").exists()

    # `tool index` rebuilds the same way.
    inode = facts.stat().st_ino
    assert _run(["tool", "index", str(root)], root).returncode == 0
    assert facts.stat().st_ino != inode
    assert sorted(p.name for p in cache.iterdir() if p.name.startswith("native-build-")) == []


def test_facts_published_by_python_are_rebuilt_not_trusted(tmp_path: Path) -> None:
    root = _project(tmp_path, RENAME_FILES)
    py = _py(["analyze", "refs", "pkg/c.py::foo"], root)
    assert py.returncode == 0, py.stderr
    assert (root / ".emend" / "cache" / "facts.db").exists()

    (root / "pkg/c.py").write_text(RENAME_C + "\n\ndef newcaller():\n    return foo()\n", encoding="utf-8")
    assert _callers_of_c_foo(root) == ["pkg.c.call", "pkg.c.newcaller"]

    # The Python CLI keeps working on a project whose facts the binary rebuilt.
    py = _py(["analyze", "refs", "pkg/c.py::foo", "--json"], root)
    assert py.returncode == 0, py.stderr
    assert _ref_sites(json.loads(py.stdout)) == {("c.py", 1), ("c.py", 6), ("c.py", 10)}


def test_facts_imports_query(tmp_path: Path) -> None:
    root = _project(tmp_path, RENAME_FILES)
    res = _run(["analyze", "facts", "--type", "imports", "--project", str(root), "--json"], root)
    assert res.returncode == 0, res.stderr
    assert [row[:3] for row in json.loads(res.stdout)] == [["pkg/b.py", "pkg.a", "foo"]]
    res = _run(
        ["analyze", "facts", "--type", "imports", "--file", "pkg/c.py", "--project", str(root), "--json"], root,
    )
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == []


# ---------------------------------------------------------------------------
# What the binary does not implement is an error, not a quiet fallback
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        # Output modes of the Python CLI that this binary does not have.
        ["find", "print($X)", "pkg", "--output", "selector"],
        ["find", "print($X)", "pkg", "--output", "metadata"],
        ["find", "print($X)", "pkg", "--output", "summary"],
        ["find", "print($X)", "pkg", "--output", "code::dedent"],
        ["find", "pkg/a.py::foo", "--output", "metadata"],
        ["find", "pkg/a.py::foo", "--output", "count"],
        ["find", "pkg/a.py", "--output", "code"],
        ["find", "pkg/a.py", "--output", "summary::flat"],
        ["find", "pkg/a.py::foo", "--within", "def"],
        ["analyze", "impact", "pkg/c.py::foo", "--output", "tests"],
        ["analyze", "graph", "--format", "mermaid"],
        ["analyze", "cfg", "pkg/a.py", "--format", "svg"],
        ["analyze", "dupes", ".", "--mode", "fuzzy"],
        ["tool", "editor-search", "foo", "--mode", "bogus"],
        # No type engine is driven: neither a known nor an unknown engine "works".
        ["analyze", "types", "pkg/a.py"],
        ["analyze", "types", "pkg/a.py", "--engine", "pyright"],
        ["analyze", "types", "pkg/a.py", "--engine", "bogus"],
    ],
    ids=lambda args: " ".join(args),
)
def test_unsupported_modes_are_errors(tmp_path: Path, args: list[str]) -> None:
    root = _project(tmp_path, RENAME_FILES)
    res = _run(args, root)
    assert res.returncode == 2, res.stdout
    assert res.stdout == ""
    assert "error" in res.stderr.lower()


def test_analyze_types_names_the_reason(tmp_path: Path) -> None:
    root = _project(tmp_path, RENAME_FILES)
    res = _run(["analyze", "types", "pkg/a.py", "--engine", "bogus"], root)
    assert "bogus" in res.stderr and "pyright" in res.stderr
    res = _run(["analyze", "types", "pkg/a.py", "--engine", "pyright"], root)
    assert "not supported by the native binary" in res.stderr


# ---------------------------------------------------------------------------
# MCP transform, project root rules, server input handling
# ---------------------------------------------------------------------------

MCP_FILES = {
    "pkg/__init__.py": "",
    "pkg/api.py": "from pkg.core import compute\n\n\ndef endpoint(n):\n    print(n)\n    return compute(n)\n",
    "pkg/core.py": "def compute(a):\n    print(a)\n    return a\n",
}


def _mcp_calls(root: Path, calls: list[tuple[str, dict]]) -> list[tuple[bool, str]]:
    """Run tool calls through `emend tool mcp`; return (isError, text) per call."""
    requests = "".join(
        json.dumps({
            "jsonrpc": "2.0", "id": i + 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }) + "\n"
        for i, (name, arguments) in enumerate(calls)
    )
    # Check that a server started from elsewhere honors its project.
    res = _run(["tool", "mcp", "--project", str(root)], root.parent, input_text=requests)
    assert res.returncode == 0, res.stderr
    responses = [json.loads(line) for line in res.stdout.splitlines()]
    assert [r["id"] for r in responses] == list(range(1, len(calls) + 1))
    return [(r["result"]["isError"], r["result"]["content"][0]["text"]) for r in responses]


def test_mcp_transform_schema_has_the_python_servers_arguments() -> None:
    source = (REPO_ROOT / "src" / "emend" / "mcp" / "edit.py").read_text(encoding="utf-8")
    transform = next(
        node for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef) and node.name == "transform"
    )
    python_arguments = {arg.arg for arg in transform.args.args + transform.args.kwonlyargs}
    res = _run(["tool", "mcp", "--schema"], REPO_ROOT)
    assert res.returncode == 0, res.stderr
    tools = json.loads(res.stdout)
    assert all(t["inputSchema"]["additionalProperties"] is False for t in tools)
    tool = next(t for t in tools if t["name"] == "transform")
    assert set(tool["inputSchema"]["properties"]) == python_arguments


def test_mcp_transform_replace_touches_only_the_given_path(tmp_path: Path) -> None:
    root = _project(tmp_path, MCP_FILES)
    replace = {"operation": "replace", "pattern": "print($X)", "replacement": "log($X)", "apply": True}
    results = _mcp_calls(root, [
        ("transform", {**replace, "file": "pkg/api.py"}),  # not an argument of this tool
        ("transform", replace),  # no path: no implicit whole-project rewrite
        ("transform", {**replace, "path": "pkg/nosuch.py"}),
        ("transform", {**replace, "path": "pkg/api.py", "where": "def endpoint"}),
    ])
    assert [is_error for is_error, _ in results] == [True, True, True, True]
    assert "unknown argument" in results[0][1] and "file" in results[0][1]
    assert "path" in results[1][1]
    assert "where" in results[3][1]
    for rel, text in MCP_FILES.items():
        assert (root / rel).read_text(encoding="utf-8") == text

    (is_error, text), = _mcp_calls(root, [("transform", {**replace, "path": "pkg/api.py"})])
    assert not is_error, text
    assert [Path(f["file"]).name for f in json.loads(text)["files"]] == ["api.py"]
    assert "log(n)" in (root / "pkg/api.py").read_text(encoding="utf-8")
    assert (root / "pkg/core.py").read_text(encoding="utf-8") == MCP_FILES["pkg/core.py"]


def test_mcp_rejects_ambiguous_rewrites_before_saving(tmp_path: Path) -> None:
    files = {"a.py": "print(1)\n", "data.txt": "print(2)\n", "app.ts": "print(3);\n",
             "styles/a.css": ".print { color: red; }\n", "styles/page.py": "print(4)\n"}
    root = _project(tmp_path, files)
    replace = {"operation": "replace", "pattern": "print($X)", "replacement": "log($X)", "apply": True}
    invalid = [
        {"path": ""}, {"path": "data.txt"}, {"path": "."}, {"path": "styles"},
        {"path": "a.py", "apply": None}, {"path": "app.ts", "replacement": "log($TYPO)"},
        {"path": "app.ts", "replacement": "log('${X.content}')"},
    ]
    for (error, text), args in zip(_mcp_calls(root, [
        ("transform", {**replace, **args}) for args in invalid
    ]), invalid, strict=True):
        assert error, (args, text)
    assert {name: (root / name).read_text() for name in files} == files


def test_mcp_rewrite_aborts_on_unreadable_source(tmp_path: Path) -> None:
    root = _project(tmp_path, {"pkg/a.py": "print(1)\n"})
    (root / "pkg/b.py").write_bytes(b"\xff")
    (error, message), = _mcp_calls(root, [
        ("transform", {"operation": "replace", "pattern": "print($X)", "replacement": "log($X)",
                       "path": "pkg", "apply": True}),
    ])
    assert error and "b.py" in message
    assert (root / "pkg/a.py").read_text() == "print(1)\n"


def test_mcp_scopes_search_check_and_replace_to_configured_grammars(tmp_path: Path) -> None:
    rules = "rules:\n  old-style:\n    language: css\n    find: '.old'\n    message: 'migrate'\n"
    root = _project(tmp_path, {"styles/site.css": ".old { color: red; }\n", ".emend/rules.yaml": rules})
    search = {"query": ".old", "mode": "pattern"}
    scoped, missing, unscoped, unknown, check, edit, recheck = _mcp_calls(root, [
        ("search", {**search, "file": "styles/site.css"}),
        ("search", {**search, "file": "missing.css"}),
        ("search", search),
        ("check", {"rule": "typo"}),
        ("check", {"rule": "old-style"}),
        ("transform", {"operation": "replace", "pattern": ".old", "replacement": ".new",
                       "path": "styles", "apply": True}),
        ("check", {}),
    ])
    assert missing[0] and unknown[0]
    for error, text in (scoped, unscoped, check):
        assert not error and json.loads(text)["count"] == 1, text
    assert not edit[0] and (root / "styles/site.css").read_text() == ".new { color: red; }\n"
    assert not recheck[0] and json.loads(recheck[1])["count"] == 0


def test_mcp_search_and_graph_honor_file_and_see_renames(tmp_path: Path) -> None:
    root = _project(tmp_path, {**MCP_FILES, "other/pkg/core.py": "def compute(): pass\n",
                               "pkg/core.pyi": "def compute(a): ...\n"})
    scope = {"file": "pkg/core.py", "mode": "symbol"}
    before, graph, edit, after = _mcp_calls(root, [
        ("search", {**scope, "query": "compute"}),
        ("analyze", {"mode": "graph", "path": str(root / "pkg/api.py")}),
        ("transform", {"operation": "rename", "selector": "pkg/core.py::compute", "to": "calc",
                       "apply": True}),
        ("search", {**scope, "query": "calc"}),
    ])
    assert not any(error for error, _ in (before, graph, edit, after))
    for (_, result), name in [(before, "compute"), (after, "calc")]:
        hits = json.loads(result)["items"]
        assert [(r["name"], Path(r["file_path"])) for r in hits] == [(name, root / "pkg/core.py")]
    assert ["pkg.api.endpoint", "pkg.core.compute"] in json.loads(graph[1])["edges"]
    assert all(edge[0] == "pkg.api.endpoint" for edge in json.loads(graph[1])["edges"])


def test_mcp_refuses_irrelevant_filters(tmp_path: Path) -> None:
    root = _project(tmp_path, MCP_FILES)
    results = _mcp_calls(root, [
        ("analyze", {"mode": "deadcode", "path": "pkg/api.py"}),
        ("analyze", {"mode": "cfg", "path": "pkg/core.py", "limit": 1}),
        ("references", {"mode": "callers", "symbol": "pkg/core.py::compute", "reads_only": True}),
        ("references", {"mode": "callees", "symbol": "pkg/api.py::endpoint", "max_depth": 2}),
        ("mappings", {"action": "list_modules", "query": "foo"}),
    ])
    assert all(error for error, _ in results)


def test_mcp_does_not_overwrite_links_or_partially_save_a_batch(tmp_path: Path) -> None:
    root = _project(tmp_path, {"pkg/a.py": "print(1)\n", "b.py": "print(2)\n"})
    link = root / "pkg/b.py"
    link.symlink_to(root / "b.py")
    (error, message), = _mcp_calls(root, [
        ("transform", {"operation": "replace", "pattern": "print($X)", "replacement": "log($X)",
                       "path": "pkg", "apply": True}),
    ])
    assert error and "b.py" in message
    assert (root / "pkg/a.py").read_text() == "print(1)\n"
    assert link.is_symlink() and link.read_text() == "print(2)\n"


def test_mcp_transform_operations(tmp_path: Path) -> None:
    root = _project(tmp_path, MCP_FILES)
    results = _mcp_calls(root, [
        ("transform", {"operation": "rename", "selector": "pkg/core.py::compute", "to": "calc", "apply": True}),
        ("transform", {"operation": "add", "selector": "pkg/core.py::calc[params]", "value": "b=0", "apply": True}),
        ("transform", {"operation": "edit", "selector": "pkg/core.py::calc[returns]", "value": "int", "apply": True}),
        ("transform", {"operation": "remove", "selector": "pkg/api.py::endpoint", "apply": False}),
        ("transform", {"operation": "move", "selector": "pkg/core.py::calc", "destination": "pkg/api.py"}),
        ("transform", {"operation": "rename", "selector": "pkg/core.py::calc", "to": "x", "docs": True}),
        ("transform", {"operation": "add", "selector": "pkg/core.py::calc[params]", "value": "c", "before": "a"}),
        ("transform", {"operation": "rename", "selector": "pkg/core.py::nosuch", "to": "x"}),
    ])
    assert [is_error for is_error, _ in results] == [False, False, False, False, True, True, True, True]
    assert "def calc(a, b=0) -> int:" in (root / "pkg/core.py").read_text(encoding="utf-8")
    api = (root / "pkg/api.py").read_text(encoding="utf-8")
    assert "from pkg.core import calc" in api and "def endpoint(n):" in api  # remove was a dry run
    assert "move" in results[4][1] and "docs" in results[5][1] and "before" in results[6][1]


def test_mcp_tools_reject_unknown_arguments_and_wrong_types(tmp_path: Path) -> None:
    root = _project(tmp_path, MCP_FILES)
    results = _mcp_calls(root, [
        ("search", {"query": 123}),
        ("search", {"query": "compute", "bogus": True}),
        ("references", {"symbol": "pkg/core.py::compute", "selector": "x"}),
        ("check", {"fix": True}),
        ("mappings", {"action": "delete"}),
        ("search", {"query": "print($X)", "mode": "pattern"}),
    ])
    assert [is_error for is_error, _ in results] == [True, True, True, True, True, False]
    assert json.loads(results[5][1])["count"] == 2


def _raw_server_session(args: list[str], root: Path, payload: bytes) -> list[dict]:
    res = subprocess.run([str(RUST_BIN), *args], cwd=str(root), input=payload, capture_output=True, timeout=30)
    assert res.returncode == 0, res.stderr
    return [json.loads(line) for line in res.stdout.decode("utf-8").splitlines()]


def test_mcp_server_survives_malformed_input(tmp_path: Path) -> None:
    root = _project(tmp_path, MCP_FILES)
    payload = b"".join([
        b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n',
        b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"search","arguments":{"query":"caf\xe9"}}}\n',
        b"not json\n",
        b'[{"jsonrpc":"2.0","id":3,"method":"ping"}]\n',
        b'{"jsonrpc":"2.0","id":4,"method":"ping"}\n',
    ])
    responses = _raw_server_session(["tool", "mcp", "--project", str(root)], root, payload)
    assert [r.get("id") for r in responses] == [1, None, None, None, 4]
    assert [r.get("error", {}).get("code") for r in responses] == [None, -32700, -32700, -32600, None]


def test_editor_server_survives_malformed_input(tmp_path: Path) -> None:
    root = _project(tmp_path, MCP_FILES)
    payload = b"".join([
        b'{"id":1,"method":"status","params":{}}\n',
        b'{"id":2,"method":"search","params":{"query":"caf\xe9"}}\n',
        b"not json\n",
        b'{"id":3,"method":"status","params":{}}\n',
        b'{"id":4,"method":"shutdown","params":{}}\n',
    ])
    responses = _raw_server_session(["tool", "editor-server", "--project", str(root)], root, payload)
    assert [r.get("id") for r in responses] == [1, None, None, 3, 4]
    assert responses[1]["error"]["code"] == responses[2]["error"]["code"] == -32700
    assert responses[3]["result"]["backend"] == "rust"


def test_project_root_rules_match_the_python_cli(tmp_path: Path) -> None:
    files = {
        "pkg/__init__.py": "",
        "pkg/a.py": "def foo():\n    return 1\n",
        "app/main.py": "from pkg.a import foo\n\n\ndef main():\n    return foo()\n",
    }
    rust_root = _project(tmp_path / "rust" / "proj", files)
    py_root = _project(tmp_path / "python" / "proj", files)
    for root in (rust_root, py_root):
        # A stray cache directory and an empty `.git` are not project markers.
        (root / "pkg" / ".emend" / "cache").mkdir(parents=True)
        (root / "pkg" / ".git").mkdir()
    rust = _run(["edit", "rename", "pkg/a.py::foo", "bar", "--apply"], rust_root)
    py = _py(["edit", "rename", "pkg/a.py::foo", "--to", "bar", "--apply"], py_root)
    assert rust.returncode == 0, rust.stderr
    assert py.returncode == 0, py.stderr
    for rel in files:
        assert (rust_root / rel).read_text(encoding="utf-8") == (py_root / rel).read_text(encoding="utf-8"), rel
    assert "from pkg.a import bar" in (rust_root / "app/main.py").read_text(encoding="utf-8")


@pytest.mark.parametrize("marker", ["tsconfig.json", ".emend/rules.yaml", ".git/HEAD", "Cargo.toml"])
def test_project_root_markers(tmp_path: Path, marker: str) -> None:
    root = tmp_path / "proj"
    (root / "src" / "deep").mkdir(parents=True)
    (root / "src" / "deep" / "m.py").write_text("x = 1\n", encoding="utf-8")
    path = root / marker
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("rules: {}\n" if marker.endswith(".yaml") else "", encoding="utf-8")
    res = _run(["tool", "index", "src/deep", "--json"], root)
    assert res.returncode == 0, res.stderr
    assert Path(json.loads(res.stdout)["project_root"]) == root.resolve()


def test_check_does_not_judge_files_with_noqa_suppressions(tmp_path: Path) -> None:
    """`# noqa` is evaluated by the Python engine only; the binary says so."""
    rules = "rules:\n  no-print:\n    find: 'print($X)'\n    replace: 'log($X)'\n    message: 'no print'\n"
    suppressed = "print(1)  # noqa: emend:no-print\nprint(2)\n"
    files = {"src/app.py": suppressed, ".emend/rules.yaml": rules}
    rust_root, py_root, rust, py = _apply_both(tmp_path, files, ["check", ".", "--json"])
    # The reference implementation honours the suppression ...
    assert [v["line"] for v in json.loads(py.stdout)] == [2]
    # ... which the binary cannot, so it does not present its list as the answer.
    assert rust.returncode == 2, rust.stdout
    assert "noqa" in rust.stderr and "app.py" in rust.stderr

    res = _run(["lint", ".", "--fix"], rust_root)
    assert res.returncode == 2
    assert "noqa" in res.stderr
    assert (rust_root / "src/app.py").read_text(encoding="utf-8") == suppressed

    # Files without suppression comments are judged as usual.
    (rust_root / "src/app.py").write_text("print(1)\nprint(2)\n", encoding="utf-8")
    res = _run(["check", ".", "--json"], rust_root)
    assert res.returncode == 1
    assert [v["line"] for v in json.loads(res.stdout)] == [1, 2]


@pytest.mark.parametrize("body", [" pass", "\n        pass"])
def test_body_replacement_preserves_header_and_first_line_indent(tmp_path: Path, body: str) -> None:
    source = f"class C:\n    def foo(self):{body}\n"
    args = ["edit", "set", "src/app.py::C.foo[body]", "return 2", "--apply"]
    rust_root, py_root, rust, py = _apply_both(tmp_path, {"src/app.py": source}, args)
    assert rust.returncode == py.returncode == 0
    for root in (rust_root, py_root):
        assert (root / "src/app.py").read_text() == source.replace("pass", "return 2")


def test_multiline_body_in_inline_method_is_refused_without_corrupting_header(tmp_path: Path) -> None:
    source = "class C:\n    def foo(self): pass\n"
    args = ["edit", "set", "src/app.py::C.foo[body]", "x = 2\nreturn x", "--apply"]
    rust_root, py_root, rust, py = _apply_both(tmp_path, {"src/app.py": source}, args)
    assert rust.returncode != 0 and py.returncode != 0
    for root in (rust_root, py_root):
        assert (root / "src/app.py").read_text() == source


def test_policy_evaluates_unified_rules_section(tmp_path: Path) -> None:
    """`emend policy` must not report 0 violations when unified `rules:` fail or are unsupported."""
    rules = "rules:\n  no-print:\n    find: 'print($X)'\n    message: 'no print'\n"
    root = _project(tmp_path, {"src/app.py": "print(1)\n", ".emend/rules.yaml": rules})
    res = _run(["policy", ".", "--json"], root)
    assert res.returncode == 1, res.stderr
    assert [v["rule"] for v in json.loads(res.stdout)] == ["no-print"]

    unsupported_rules = (
        "rules:\n  typed:\n    flows-from: 'a($X)'\n    flows-to: 'b($X)'\n"
        "    type-constraint: 'str'\n    message: 'typed'\n"
    )
    (root / ".emend/rules.yaml").write_text(unsupported_rules, encoding="utf-8")
    res2 = _run(["policy", "."], root)
    assert res2.returncode == 2
    assert "type-constraint" in res2.stderr


def test_check_refuses_uppercase_noqa_without_printing_violations(tmp_path: Path) -> None:
    rules = "rules:\n  no-print:\n    find: 'print($X)'\n    replace: 'log($X)'\n    message: 'no print'\n"
    source = "print(1)  # NOQA: emend:no-print\n"
    root = _project(tmp_path, {"src/app.py": source, ".emend/rules.yaml": rules})
    res = _run(["check", ".", "--json"], root)
    assert res.returncode == 2
    assert res.stdout == ""
    assert "noqa" in res.stderr


def test_missing_top_level_selector_does_not_steal_nested_method(tmp_path: Path) -> None:
    source = "class A:\n    def foo(self):\n        return 1\n"
    root = _project(tmp_path, {"src/app.py": source})
    for cmd in (
        ["analyze", "refs", "src/app.py::foo"],
        ["edit", "rename", "src/app.py::foo", "bar"],
    ):
        res = _run(cmd, root)
        assert res.returncode != 0, (cmd, res.stdout)


def test_replace_interpolation_preserves_longer_identifier_tokens(tmp_path: Path) -> None:
    root = _project(tmp_path, {"src/app.py": "y = f(1)\n"})
    res = _run(["edit", "replace", "f($X)", 'g($X, "$X_suffix")', "src/app.py", "--apply"], root)
    assert res.returncode == 0, res.stderr
    assert (root / "src/app.py").read_text(encoding="utf-8") == 'y = g(1, "$X_suffix")\n'


def test_inline_effect_sink_is_refused_as_unsupported(tmp_path: Path) -> None:
    rules = (
        "rules:\n  write-sink:\n    flows-from: 'src()'\n"
        "    flows-to: 'writes($X)'\n    message: 'wrote'\n"
    )
    root = _project(tmp_path, {"src/app.py": "x = src()\n", ".emend/rules.yaml": rules})
    res = _run(["check", "."], root)
    assert res.returncode == 2
    assert "writes($X)" in res.stderr


def test_mcp_check_refuses_noqa_and_rejects_negative_limit(tmp_path: Path) -> None:
    rules = "rules:\n  no-print:\n    find: 'print($X)'\n    message: 'no print'\n"
    root = _project(tmp_path, {"src/app.py": "print(1)  # noqa\n", ".emend/rules.yaml": rules})
    reqs = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "check", "arguments": {}}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search", "arguments": {"query": "print", "limit": -5}}}),
    ]) + "\n"
    res = _run(["tool", "mcp"], root, input_text=reqs)
    assert res.returncode == 0, res.stderr
    lines = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
    assert lines[0]["result"]["isError"] is True
    assert "noqa" in lines[0]["result"]["content"][0]["text"]
    assert lines[1]["result"]["isError"] is True
    assert "limit" in lines[1]["result"]["content"][0]["text"]


def test_lean_wrapped_mutual_scope_matches_python_cli(tmp_path):
    root = _project(tmp_path / "proj", {"Scoped.lean": """module
public import Init.Data.Nat
namespace A
public section
set_option pp.universes true in
mutual
def one := 1
def two := 2
end
def visible := one + two
end
def hidden := 3
end A
"""})
    for query in ("Scoped.lean", "Scoped.lean::A.visible", "Scoped.lean::A.hidden"):
        args = ["find", query]
        rust, py = _run(args, root), _py(args, root)
        assert rust.returncode == py.returncode == 0
        assert rust.stdout == py.stdout
        assert ("hidden" if query.endswith("hidden") else "visible") in rust.stdout


def test_lean_patterns_and_proof_edit(tmp_path):
    files = {"Demo.lean": "namespace N\ndef f := 1\ndef f? := f\ndef cons (x : Nat) (xs : List Nat) := x :: xs\ntheorem t : f = 1 := by rfl\nend N\n"}
    root = _project(tmp_path / "proj", files)
    for args in (
        ["find", "theorem $N : $T := $P", "Demo.lean", "--output=count"],
        ["find", "$X = $Y", "Demo.lean", "--within=theorem", "--output=count"],
        ["find", "Demo.lean::N.t[proof]"],
        ["find", "N.f?", "Demo.lean"],
        ["find", "by rfl", "Demo.lean"],
        ["find", "by rfl", "Demo.lean", "-o", "location"],
        ["find", "theorem $N : $T := $P", "Demo.lean", "-o", "code"],
        ["find", "N.t[proof]", "Demo.lean"],
        ["find", "Demo.lean::N.t[statement]"],
        ["find", "Demo.lean::N.t"],
        ["find", "Demo.lean"],
    ):
        rust, py = _run(args, root), _py(args, root)
        assert rust.returncode == py.returncode == 0, (rust.stderr, py.stderr)
        assert rust.stdout.strip() == py.stdout.strip()
    for query in (["Demo.lean"], ["Demo.lean::N.t"], ["Demo.lean::N.t[proof]"],
                  ["N.f?", "Demo.lean"], ["sorry", "Demo.lean"],
                  ["$X :: $XS", "Demo.lean"], ["x :: xs", "Demo.lean"],
                  ["theorem $N : $T := $P", "Demo.lean"]):
        args = ["find", *query, "--output=json"]
        rust, py = _run(args, root), _py(args, root)
        assert rust.returncode == py.returncode == 0, (rust.stderr, py.stderr)
        assert json.loads(rust.stdout) == json.loads(py.stdout)
    rust_root, py_root, rust, py = _apply_both(
        tmp_path, files, ["edit", "set", "Demo.lean::N.t[proof]", "by simp [f]", "--apply"]
    )
    assert rust.returncode == py.returncode == 0, (rust.stderr, py.stderr)
    assert (rust_root / "Demo.lean").read_text() == (py_root / "Demo.lean").read_text()
    unsupported = _run(["edit", "set", "Demo.lean::N.t[proof]", "by sorry", "--verify", "--apply"], root)
    assert unsupported.returncode == 2 and "--verify" in unsupported.stderr
    assert (root / "Demo.lean").read_text() == files["Demo.lean"]
    unsupported = _run(["analyze", "goals", "Demo.lean::N.t"], root)
    assert unsupported.returncode == 2 and "goals" in unsupported.stderr
    unsupported = _run(["analyze", "refs", "Demo.lean::N.f"], root)
    assert unsupported.returncode == 2 and "unsupported" in unsupported.stderr


@pytest.mark.parametrize("name", ["app.js", "app.mjs", "app.cjs", "app.MjS"])
def test_javascript_module_extensions_use_the_typescript_grammar(tmp_path, name):
    root = _project(tmp_path / "proj", {name: "const x = 1;\nfunction f(a) { return g(a); }\n"})
    args = ["find", f"{name}::f", "-o", "code"]
    rust, py = _run(args, root), _py(args, root)
    assert rust.returncode == py.returncode == 0, (rust.stderr, py.stderr)
    assert "return g(a)" in rust.stdout
    assert rust.stdout.strip() == py.stdout.strip()


def test_cross_extension_module_rename(tmp_path):
    files = {
        "lib.mjs": "export function f(x) { return x; }\n",
        "app.js": "import { f } from './lib.mjs';\nf(1);\n",
        "app.ts": "import { f } from './lib.mjs';\nf(2);\n",
    }
    args = ["edit", "rename", "lib.mjs::f"]
    rust_root, py_root, rust, py = _apply_both(
        tmp_path, files, [*args, "g", "--project", ".", "--apply"],
        [*args, "--to", "g", "--project", ".", "--apply"],
    )
    assert rust.returncode == py.returncode == 0, (rust.stderr, py.stderr)
    for name, original in files.items():
        expected = original.replace("f(", "g(").replace("{ f }", "{ g }")
        assert (rust_root / name).read_text() == (py_root / name).read_text() == expected


@pytest.mark.parametrize(("name", "original", "component", "replacement", "expected"), [
    ("a.ts", "function f(): string { return 'a'; }", "body", "return 'b';",
     "function f(): string { return 'b'; }"),
    ("a.js", "function f() { return 0; }", "body", "{ return 1; }",
     "function f() { return 1; }"),
    ("a.rs", "fn f() -> u8 { 1 }", "body", "2", "fn f() -> u8 { 2 }"),
    ("a.ts", "function f(): string { return 'a'; }", "returns", "unknown",
     "function f(): unknown { return 'a'; }"),
    ("a.ts", "function f() { return 1; }", "returns", "number",
     "function f(): number { return 1; }"),
    ("a.rs", "fn f() -> u8 { 1 }", "returns", "u32", "fn f() -> u32 { 1 }"),
    ("Demo.LEAN", "def f : Nat := 1", "body", "2", "def f : Nat := 2"),
])
def test_inferred_language_component_edits(tmp_path, name, original, component, replacement, expected):
    args = ["edit", "set", f"{name}::f[{component}]", replacement, "--apply"]
    rust_root, py_root, rust, py = _apply_both(tmp_path, {name: original + "\n"}, args)
    assert rust.returncode == py.returncode == 0, (rust.stderr, py.stderr)
    for root in (rust_root, py_root):
        assert (root / name).read_text() == expected + "\n"


@pytest.mark.parametrize(("operation", "file", "source", "component", "value"), [
    ("add", "a.rs", "fn f() {}\n", "decorators", "unsafe"),
    ("set", "a.rs", "fn f() {}\n", "decorators", "unsafe"),
    ("set", "a.MJS", "function f() { return 1; }\n", "returns", "number"),
])
def test_unsupported_component_syntax_never_written(tmp_path, operation, file, source, component, value):
    args = ["edit", operation, f"{file}::f[{component}]", value, "--apply"]
    rust_root, py_root, rust, py = _apply_both(tmp_path, {file: source}, args)
    assert rust.returncode == py.returncode == 2
    for root in (rust_root, py_root):
        assert (root / file).read_text() == source


def test_mixed_file_arguments_are_rejected_before_writing(tmp_path):
    files = {"a.py": "x = 42\n", "b.lean": "def n := 42\n"}
    args = ["edit", "replace", "42", "7", *files, "--apply"]
    rust_root, py_root, rust, py = _apply_both(tmp_path, files, args)
    assert rust.returncode == py.returncode == 2
    for root in (rust_root, py_root):
        for name, text in files.items():
            assert (root / name).read_text() == text


def test_directory_defaults_do_not_rewrite_other_languages(tmp_path):
    files = {"work.lean/demo.py": "x = 42\n", "work.lean/Demo.lean": "def x := 42\n"}
    rust_root, py_root, rust, py = _apply_both(
        tmp_path, files, ["edit", "replace", "42", "7", "work.lean", "--apply"],
    )
    assert rust.returncode == py.returncode == 0, (rust.stderr, py.stderr)
    for root, cli in ((rust_root, _run), (py_root, _py)):
        assert (root / "work.lean/demo.py").read_text() == "x = 7\n"
        assert (root / "work.lean/Demo.lean").read_text() == files["work.lean/Demo.lean"]
        listing = cli(["find", "work.lean"], root)
        assert listing.returncode == 0 and "Demo.lean" not in listing.stdout


@pytest.mark.parametrize("cmd", ["(emit)", "[emit]", "⟨emit⟩"])
def test_lean_body_edit_preserves_following_macro_command(tmp_path, cmd):
    # An imported macro command can parse as an argument to the previous term.
    source = f"import Macros\ndef foo := 1\n{cmd}\ndef bar := 2\n"
    args = ["edit", "set", "Demo.lean::foo[body]", "0", "--apply"]
    rust_root, py_root, rust, py = _apply_both(tmp_path, {"Demo.lean": source}, args)
    assert rust.returncode == py.returncode == 2
    for root, cli in ((rust_root, _run), (py_root, _py)):
        ignored = cli(["edit", "replace", "def foo := $X", "def foo := 0", "Demo.lean", "--apply"], root)
        assert ignored.returncode == 0
        assert (root / "Demo.lean").read_text() == source


def test_lean_recovery_preserves_later_proof(tmp_path):
    source = (
        "namespace Ω\ndef prev := 0\ntheorem broken : True := by\n  " + "(" * 32
        + "\n\ntheorem later (x : Nat) : x = x := by rfl\nend Ω\n"
    )
    root = _project(tmp_path / "project", {"Demo.lean": source})
    proof = "Demo.lean::Ω.later[proof]"
    args = ["find", proof]
    rust, py = _run(args, root), _py(args, root)
    assert rust.returncode == py.returncode == 0, (rust.stderr, py.stderr)
    assert rust.stdout.strip() == py.stdout.strip() == "by rfl"
    args = ["edit", "set", proof, "(", "--apply"]
    assert _run(args, root).returncode == 2
    assert _py(args, root).returncode == 2
    assert (root / "Demo.lean").read_text() == source


@pytest.mark.parametrize("original", ["by", "by simpa [id] using h"])
def test_lean_proof_range_recovery_matches_python(tmp_path, original):
    source = f"namespace N\ntheorem t (p : Prop) (h : p) : p := {original}\nend N\n"
    files = {"Demo.lean": source}
    rust_root, py_root, rust, py = _apply_both(
        tmp_path, files, ["edit", "set", "Demo.lean::N.t[proof]", "by exact h", "--apply"]
    )
    assert rust.returncode == py.returncode == 0, (rust.stderr, py.stderr)
    expected = source.replace(original, "by exact h")
    for root in (rust_root, py_root):
        assert (root / "Demo.lean").read_text() == expected


def test_lean_literal_and_partial_tactic_replacement(tmp_path):
    source = (
        'def a := "abc"\ndef b := "xyz"\n'
        "theorem t (p : Prop) (h : p) : p := by simpa [id] using h\n"
    )
    files = {"Demo.lean": source}
    root = _project(tmp_path / "project", files)
    args = ["find", 'def $N := "abc"', "Demo.lean", "--output=count"]
    rust, py = _run(args, root), _py(args, root)
    assert rust.returncode == py.returncode == 0, (rust.stderr, py.stderr)
    assert rust.stdout.strip() == py.stdout.strip() == "1"
    rust_root, py_root, rust, py = _apply_both(tmp_path, files, [
        "edit", "replace", "theorem t $...ARGS : $T := $P",
        "theorem t $...ARGS : $T := by sorry", "Demo.lean", "--apply",
    ])
    assert rust.returncode == 2 and py.returncode == 2
    for root in (rust_root, py_root):
        assert (root / "Demo.lean").read_text() == source


def test_lean_standalone_cli_contract_edge_cases(tmp_path):
    files = {"Demo.lean": "namespace N\ntheorem t : True := by rfl\nend N\n"}
    root = _project(tmp_path / "project", files)
    assert _run(["find", "Demo.lean::N.t[proof]", "--output=location"], root).returncode == 2
    assert _run(["find", "Demo.lean::N.t", "--output=location"], root).returncode == 2
    for query in ("Demo.lean", "Demo.lean::", "Demo.lean::N.t", "Demo.lean::N.t[proof]"):
        for depth in (0, 1, 2):
            args = ["find", query, "--depth", str(depth), "--output=json"]
            rust, py = _run(args, root), _py(args, root)
            assert rust.returncode == py.returncode == 0, (rust.stderr, py.stderr)
            assert json.loads(rust.stdout) == json.loads(py.stdout)
    index_res = _run(["tool", "index", "."], root)
    assert index_res.returncode == 2 and "unsupported" in index_res.stderr
    assert not (root / ".emend" / "cache" / "parse.db").exists()
