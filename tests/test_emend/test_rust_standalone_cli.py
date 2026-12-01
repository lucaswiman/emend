"""End-to-end integration tests for the standalone zero-Python Rust `emend` binary."""

from __future__ import annotations

import ast
import json
import os
import shutil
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
    res = _run(["--version"], sample_project)
    assert res.returncode == 0
    assert "emend 0.5.6" in res.stdout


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
    for new_name in ("existing", "zap"):
        _rust_root, py_root, rust, py = _apply_both(
            tmp_path / new_name,
            RENAME_FILES,
            ["edit", "rename", "pkg/a.py::foo", new_name, "--apply"],
            ["edit", "rename", "pkg/a.py::foo", "--to", new_name, "--apply"],
        )
        assert py.returncode != 0 and rust.returncode != 0
        for rel, text in RENAME_FILES.items():
            assert (py_root / rel).read_text(encoding="utf-8") == text, rel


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
        (["set", "m.py::K.q[body]", "return x * 2"], "    def q(self, x):\n\n        return x * 2\n"),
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
