"""Tests for the type inference adapter (type_oracle.py).

Tests cover:
- TypeDescriptor parsing from pyrefly type strings
- TypeDescriptor structural matching
- Pyrefly debug-info JSON parsing into FileTypes
- FileTypes indexing (by position, by name)
- _FileTypeCache behavior (FIFO eviction, thread safety)
- PyreflyAdapter integration (requires pyrefly installed)
- PyrightAdapter integration (requires pyright installed)
- TyAdapter integration (requires ty installed)
- Engine autodetection (detect_type_engine)
- CLI `types` command integration
"""
from __future__ import annotations

import json
import hashlib
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

from emend.type_oracle import (
    FileTypes,
    PyrightAdapter,
    PyreflyAdapter,
    RustAnalyzerAdapter,
    TyAdapter,
    TypeBinding,
    TypeDescriptor,
    TypeScriptAdapter,
    _LSPTypeOracle,
    _FileTypeCache,
    _parse_callable_arrow,
    _parse_pyrefly_debug,
    _parse_rust_fn_signature,
    parse_type_string,
    _split_params,
    _split_union,
    create_type_oracle,
    detect_type_engine,
    _file_cache_key,
    load_cached_file_types,
)


def write_pyrefly_config(tmp_path):
    """Write a minimal pyrefly.toml into *tmp_path* so pyrefly runs cleanly."""
    (tmp_path / "pyrefly.toml").write_text('[default]\nproject_includes = ["."]\n')


def _type_shape(descriptor):
    """Literal contract snapshot, independent of parsing and display logic."""
    if descriptor is None:
        return None
    return (
        descriptor.kind,
        descriptor.name,
        tuple(_type_shape(param) for param in descriptor.params),
        _type_shape(descriptor.return_type),
    )


def _named(name):
    return ("named", name, (), None)


def _parameterized(name, *params):
    return ("parameterized", name, params, None)


def _union(*members):
    return ("union", "", members, None)


def _callable(params, returns):
    return ("callable", "", params, returns)


# ---------------------------------------------------------------------------
# TypeDescriptor parsing
# ---------------------------------------------------------------------------

class TestParseTypeString:
    """Tests for parse_type_string()."""

    @pytest.mark.parametrize("name", ["int", "str", "None", "Connection"])
    def test_named_type(self, name):
        td = parse_type_string(name)
        assert td.kind == "named"
        assert td.name == name

    def test_unknown(self):
        td = parse_type_string("Unknown")
        assert td.kind == "unknown"

    def test_empty_string(self):
        td = parse_type_string("")
        assert td.kind == "unknown"

    def test_parameterized_list(self):
        td = parse_type_string("list[int]")
        assert td.kind == "parameterized"
        assert td.name == "list"
        assert len(td.params) == 1
        assert td.params[0].kind == "named"
        assert td.params[0].name == "int"

    def test_parameterized_dict(self):
        td = parse_type_string("dict[str, int]")
        assert td.kind == "parameterized"
        assert td.name == "dict"
        assert len(td.params) == 2
        assert td.params[0].name == "str"
        assert td.params[1].name == "int"

    def test_nested_parameterized(self):
        td = parse_type_string("dict[str, list[int]]")
        assert td.kind == "parameterized"
        assert td.name == "dict"
        assert len(td.params) == 2
        assert td.params[1].kind == "parameterized"
        assert td.params[1].name == "list"
        assert td.params[1].params[0].name == "int"

    def test_union_simple(self):
        td = parse_type_string("str | None")
        assert td.kind == "union"
        assert len(td.params) == 2
        assert td.params[0].name == "str"
        assert td.params[1].name == "None"

    def test_union_three_members(self):
        td = parse_type_string("str | int | None")
        assert td.kind == "union"
        assert len(td.params) == 3

    def test_union_with_trailing_array_member(self):
        # Regression: a union whose last member is a TS array shorthand
        # (``A | B[]``) must parse as ``union(A, Array[B])`` — the ``[]`` binds
        # tighter than ``|``.  Previously the array-shorthand check ran before
        # the union split, producing the wrong ``Array[A | B]``.
        td = parse_type_string("str | int[]")
        assert td.kind == "union"
        assert len(td.params) == 2
        assert td.params[0].name == "str"
        assert td.params[1].kind == "parameterized"
        assert td.params[1].name == "Array"
        assert td.params[1].params[0].name == "int"

    def test_union_with_trailing_array_member_ts(self):
        td = parse_type_string("string | number[]")
        assert td.kind == "union"
        assert td.params[1].name == "Array"
        assert td.params[1].params[0].name == "number"

    def test_callable_simple(self):
        td = parse_type_string("() -> Pool")
        assert td.kind == "callable"
        assert len(td.params) == 0
        assert td.return_type.name == "Pool"

    def test_callable_with_params(self):
        td = parse_type_string("(conn: Connection) -> str")
        assert td.kind == "callable"
        assert len(td.params) == 1
        assert td.params[0].name == "Connection"
        assert td.return_type.name == "str"

    def test_callable_with_self(self):
        td = parse_type_string("(self: Self@Connection, host: str, port: int) -> None")
        assert td.kind == "callable"
        assert len(td.params) == 3
        assert td.params[0].name == "Connection"  # Self@Connection -> Connection
        assert td.params[1].name == "str"
        assert td.params[2].name == "int"
        assert td.return_type.name == "None"

    def test_self_at_type(self):
        td = parse_type_string("Self@Pool")
        assert td.kind == "named"
        assert td.name == "Pool"

    def test_type_bracket(self):
        td = parse_type_string("type[Connection]")
        assert td.kind == "parameterized"
        assert td.name == "type"
        assert td.params[0].name == "Connection"

    def test_overload(self):
        td = parse_type_string("Overload[\n  [...] -> int\n  [...] -> str\n]")
        assert td.kind == "named"
        assert td.name == "Overload"


class TestSplitUnion:
    """Tests for _split_union()."""

    @pytest.mark.parametrize("raw, expected", [
        ("str | None", ["str", "None"]),
        ("list[str | int] | None", ["list[str | int]", "None"]),
        ("(int, str) -> bool | None", ["(int, str) -> bool", "None"]),
    ])
    def test_split(self, raw, expected):
        assert _split_union(raw) == expected


class TestSplitParams:
    """Tests for _split_params()."""

    @pytest.mark.parametrize("raw, expected", [
        ("str, int", ["str", "int"]),
        ("str, list[int, float]", ["str", "list[int, float]"]),
        ("int", ["int"]),
    ])
    def test_split(self, raw, expected):
        assert _split_params(raw) == expected


# ---------------------------------------------------------------------------
# TypeDescriptor.display()
# ---------------------------------------------------------------------------

class TestTypeDescriptorDisplay:
    @pytest.mark.parametrize(
        "descriptor, expected",
        [
            pytest.param(TypeDescriptor.named("int"), "int", id="named"),
            pytest.param(
                TypeDescriptor.parameterized("list", (TypeDescriptor.named("int"),)),
                "list[int]",
                id="parameterized",
            ),
            pytest.param(
                TypeDescriptor.union((TypeDescriptor.named("str"), TypeDescriptor.named("None"))),
                "str | None",
                id="union",
            ),
            pytest.param(
                TypeDescriptor.callable_((TypeDescriptor.named("str"),), TypeDescriptor.named("int")),
                "(str) -> int",
                id="callable",
            ),
            pytest.param(TypeDescriptor.unknown(), "Unknown", id="unknown"),
        ],
    )
    def test_display(self, descriptor, expected):
        assert descriptor.display() == expected


# ---------------------------------------------------------------------------
# TypeDescriptor.matches()
# ---------------------------------------------------------------------------

class TestTypeDescriptorMatches:

    def test_exact_named(self):
        assert TypeDescriptor.named("int").matches(TypeDescriptor.named("int"))

    def test_named_mismatch(self):
        assert not TypeDescriptor.named("int").matches(TypeDescriptor.named("str"))

    def test_parameterized_exact(self):
        td = TypeDescriptor.parameterized("list", (TypeDescriptor.named("int"),))
        constraint = TypeDescriptor.parameterized("list", (TypeDescriptor.named("int"),))
        assert td.matches(constraint)

    def test_parameterized_mismatch_param(self):
        td = TypeDescriptor.parameterized("list", (TypeDescriptor.named("int"),))
        constraint = TypeDescriptor.parameterized("list", (TypeDescriptor.named("str"),))
        assert not td.matches(constraint)

    def test_named_matches_parameterized_base(self):
        """list[int] should match a named 'list' constraint (ignoring params)."""
        td = TypeDescriptor.parameterized("list", (TypeDescriptor.named("int"),))
        constraint = TypeDescriptor.named("list")
        assert td.matches(constraint)

    def test_unknown_constraint_matches_anything(self):
        assert TypeDescriptor.named("int").matches(TypeDescriptor.unknown())

    def test_unknown_type_matches_nothing(self):
        assert not TypeDescriptor.unknown().matches(TypeDescriptor.named("int"))

    def test_union_constraint(self):
        td = TypeDescriptor.named("str")
        constraint = TypeDescriptor.union((TypeDescriptor.named("str"), TypeDescriptor.named("int")))
        assert td.matches(constraint)

    def test_union_constraint_no_match(self):
        td = TypeDescriptor.named("float")
        constraint = TypeDescriptor.union((TypeDescriptor.named("str"), TypeDescriptor.named("int")))
        assert not td.matches(constraint)

    def test_fq_named_matches_short_constraint(self):
        """'redis.client.Redis' should match short constraint 'Redis'."""
        td = TypeDescriptor.named("redis.client.Redis")
        constraint = TypeDescriptor.named("Redis")
        assert td.matches(constraint)

    def test_fq_named_no_match_wrong_suffix(self):
        """'redis.client.StrictRedis' should NOT match 'Redis'."""
        td = TypeDescriptor.named("redis.client.StrictRedis")
        constraint = TypeDescriptor.named("Redis")
        assert not td.matches(constraint)

    def test_fq_parameterized_matches_short_constraint(self):
        """'collections.abc.Sequence[int]' should match named 'Sequence'."""
        td = TypeDescriptor.parameterized("collections.abc.Sequence", (TypeDescriptor.named("int"),))
        constraint = TypeDescriptor.named("Sequence")
        assert td.matches(constraint)

    def test_fq_parameterized_matches_short_parameterized_constraint(self):
        """'collections.abc.Sequence[int]' should match 'Sequence[int]'."""
        td = TypeDescriptor.parameterized("collections.abc.Sequence", (TypeDescriptor.named("int"),))
        constraint = TypeDescriptor.parameterized("Sequence", (TypeDescriptor.named("int"),))
        assert td.matches(constraint)


# ---------------------------------------------------------------------------
# Pyrefly debug-info JSON parsing
# ---------------------------------------------------------------------------

class TestParsePyreflyDebug:
    """Tests for _parse_pyrefly_debug()."""

    def _make_debug_json(self, bindings: list[dict]) -> dict:
        return {"modules": {"test_module": {"bindings": bindings}}}

    def test_definition_binding(self):
        debug = self._make_debug_json([
            {
                "key": "Key::Definition(MyClass 5:7-14)",
                "location": "5:7-14",
                "binding": "ClassDef(KeyClass(MyClass 5:7-14))",
                "result": "type[MyClass]",
            }
        ])
        ft = _parse_pyrefly_debug(debug, "test_module.py")
        assert len(ft.bindings) == 1
        b = ft.bindings[0]
        assert b.name == "MyClass"
        assert b.line == 5
        assert b.col_start == 7
        assert b.col_end == 14
        assert b.binding_kind == "definition"
        assert b.raw_type == "type[MyClass]"

    def test_function_definition(self):
        debug = self._make_debug_json([
            {
                "key": "Key::Definition(get_name 10:5-13)",
                "location": "10:5-13",
                "binding": "Function(KeyDecoratedFunction(get_name 10:5-13))",
                "result": "(self: Self@User) -> str",
            }
        ])
        ft = _parse_pyrefly_debug(debug, "test_module.py")
        assert len(ft.bindings) == 1
        b = ft.bindings[0]
        assert b.name == "get_name"
        assert b.binding_kind == "definition"
        assert b.type_descriptor.kind == "callable"

    def test_variable_binding(self):
        debug = self._make_debug_json([
            {
                "key": "Key::Definition(x 29:1-2)",
                "location": "29:1-2",
                "binding": "NameAssign(x, None, create_pool())",
                "result": "Pool",
            }
        ])
        ft = _parse_pyrefly_debug(debug, "test_module.py")
        assert len(ft.bindings) == 1
        b = ft.bindings[0]
        assert b.name == "x"
        assert b.type_descriptor.kind == "named"
        assert b.type_descriptor.name == "Pool"

    def test_bound_name_reference(self):
        debug = self._make_debug_json([
            {
                "key": "Key::BoundName(y 31:29-30)",
                "location": "31:29-30",
                "binding": "Forward(Key::Definition(y 30:1-2))",
                "result": "Connection",
            }
        ])
        ft = _parse_pyrefly_debug(debug, "test_module.py")
        assert len(ft.bindings) == 1
        b = ft.bindings[0]
        assert b.name == "y"
        assert b.binding_kind == "reference"

    def test_skips_builtins(self):
        debug = self._make_debug_json([
            {
                "key": "Key::Import(int 1:1)",
                "location": "1:1",
                "binding": "Import(builtins, int, None)",
                "result": "type[int]",
            },
            {
                "key": "Key::Definition(x 5:1-2)",
                "location": "5:1-2",
                "binding": "NameAssign(x, None, 42)",
                "result": "int",
            }
        ])
        ft = _parse_pyrefly_debug(debug, "test_module.py")
        # Only the definition, not the builtin import
        assert len(ft.bindings) == 1
        assert ft.bindings[0].name == "x"

    def test_empty_modules(self):
        debug = {"modules": {}}
        ft = _parse_pyrefly_debug(debug, "test_module.py")
        assert len(ft.bindings) == 0

    def test_skips_empty_result(self):
        debug = self._make_debug_json([
            {
                "key": "Key::Definition(x 5:1-2)",
                "location": "5:1-2",
                "binding": "NameAssign(x, None, 42)",
                "result": "()",
            }
        ])
        ft = _parse_pyrefly_debug(debug, "test_module.py")
        assert len(ft.bindings) == 0

    def test_deduplication_prefers_definition(self):
        debug = self._make_debug_json([
            {
                "key": "Key::Definition(x 5:1-2)",
                "location": "5:1-2",
                "binding": "NameAssign(x, None, 42)",
                "result": "int",
            },
            {
                "key": "Key::CompletedPartialType(x 5:1-2)",
                "location": "5:1-2",
                "binding": "CompletedPartialType(...)",
                "result": "int",
            }
        ])
        ft = _parse_pyrefly_debug(debug, "test_module.py")
        # Only one binding for (x, 5, 1)
        assert len(ft.bindings) == 1
        assert ft.bindings[0].binding_kind == "definition"

    def test_unknown_module_standalone_file(self):
        """When pyrefly uses __unknown__ as module key for standalone files,
        bindings should still be extracted and keyed by file path."""
        bindings = [
            {
                "key": "Key::Definition(foo 3:5-8)",
                "location": "3:5-8",
                "binding": "Function(KeyDecoratedFunction(foo 3:5-8))",
                "result": "(x: int) -> str",
            },
            {
                "key": "Key::Definition(x 1:1-2)",
                "location": "1:1-2",
                "binding": "NameAssign(x, None, 42)",
                "result": "int",
            },
        ]
        debug = {"modules": {"__unknown__": {"bindings": bindings}}}
        ft = _parse_pyrefly_debug(debug, "/tmp/standalone.py")
        assert len(ft.bindings) > 0, (
            "Expected bindings from __unknown__ module, got 0. "
            "Pyrefly uses __unknown__ for standalone files outside a project."
        )
        names = {b.name for b in ft.bindings}
        assert "foo" in names
        assert "x" in names

    def test_unknown_module_alongside_builtins(self):
        """When __unknown__ module appears alongside other modules (e.g. builtins),
        the correct bindings from the target file's module should be returned."""
        target_bindings = [
            {
                "key": "Key::Definition(my_func 5:5-12)",
                "location": "5:5-12",
                "binding": "Function(KeyDecoratedFunction(my_func 5:5-12))",
                "result": "(r: SomeType) -> None",
            },
        ]
        builtin_bindings = [
            {
                "key": "Key::Import(int 1:1)",
                "location": "1:1",
                "binding": "Import(builtins, int, None)",
                "result": "type[int]",
            },
        ]
        debug = {
            "modules": {
                "builtins": {"bindings": builtin_bindings},
                "__unknown__": {"bindings": target_bindings},
            }
        }
        ft = _parse_pyrefly_debug(debug, "/tmp/pytest-xyz/mymodule.py")
        assert len(ft.bindings) > 0, (
            "Expected bindings from __unknown__ module alongside builtins, got 0."
        )
        names = {b.name for b in ft.bindings}
        assert "my_func" in names


# ---------------------------------------------------------------------------
# FileTypes indexing
# ---------------------------------------------------------------------------

class TestFileTypes:

    def _make_binding(self, name="x", line=1, col=1, raw_type="int", kind="definition"):
        return TypeBinding(
            name=name,
            line=line,
            col_start=col,
            col_end=col + len(name),
            type_descriptor=parse_type_string(raw_type),
            raw_type=raw_type,
            binding_kind=kind,
        )

    def test_type_at(self):
        ft = FileTypes(path="test.py", bindings=[self._make_binding(line=5, col=3)])
        ft.build_index()
        b = ft.type_at(5, 3)
        assert b is not None
        assert b.name == "x"

    def test_type_at_miss(self):
        ft = FileTypes(path="test.py", bindings=[self._make_binding(line=5, col=3)])
        ft.build_index()
        assert ft.type_at(5, 999) is None

    def test_types_for_name(self):
        ft = FileTypes(path="test.py", bindings=[
            self._make_binding(name="x", line=1),
            self._make_binding(name="x", line=5),
            self._make_binding(name="y", line=3),
        ])
        ft.build_index()
        assert len(ft.types_for_name("x")) == 2
        assert len(ft.types_for_name("y")) == 1
        assert len(ft.types_for_name("z")) == 0

    def test_definitions(self):
        ft = FileTypes(path="test.py", bindings=[
            self._make_binding(name="x", kind="definition"),
            self._make_binding(name="y", kind="reference"),
            self._make_binding(name="z", kind="definition", line=3),
        ])
        defs = ft.definitions()
        assert len(defs) == 2
        assert {b.name for b in defs} == {"x", "z"}


def test_hover_rechecks_null_when_analysis_finishes_mid_request(tmp_path, monkeypatch):
    from emend.type_oracle import LSPClient

    client = LSPClient([], tmp_path)
    client._server_message({"method": "experimental/serverStatus", "params": {"quiescent": False}})

    def request(method, params):
        if not client._ready.is_set():
            client._server_message({"method": "experimental/serverStatus", "params": {"quiescent": True}})
            return {"result": None}
        return {"result": {"contents": {"value": "i32"}}}

    monkeypatch.setattr(client, "send_request", request)
    assert client.hover(tmp_path / "lib.rs", 1, 2) == "i32"


def test_lsp_refresh_cannot_answer_an_outstanding_hover(tmp_path):
    from io import BytesIO
    from types import SimpleNamespace
    from emend.type_oracle import LSPClient

    client = LSPClient([], tmp_path)
    body = b'{"jsonrpc":"2.0","id":0,"method":"workspace/diagnostic/refresh"}'
    request = f"Content-Length: {len(body)}\r\n\r\n".encode() + body
    stdin = BytesIO()
    client.process = SimpleNamespace(stdout=BytesIO(request), stdin=stdin)
    client._read_loop()
    assert json.loads(stdin.getvalue().split(b"\r\n\r\n", 1)[1]) == {"jsonrpc": "2.0", "id": 0, "result": None}
    assert not client._responses
    assert client.send_request("textDocument/hover", {}, timeout=0) is None


# ---------------------------------------------------------------------------
# _FileTypeCache
# ---------------------------------------------------------------------------

class TestFileTypeCache:

    @pytest.mark.parametrize("engine,suffix", [("pyrefly", "py"), ("typescript", "ts"), ("pyright", "py")])
    @pytest.mark.parametrize("batch", [False, True])
    @pytest.mark.parametrize("empty", [False, True])
    def test_failed_analysis_retries_but_success_is_cached(
        self, tmp_path, monkeypatch, engine, suffix, batch, empty
    ):
        target = tmp_path / f"target.{suffix}"
        target.write_text("value = 1\n" if suffix == "py" else "const value = 1;\n")
        adapter = create_type_oracle(engine, tmp_path)
        calls = []

        def run(cmd, **kwargs):
            if "--version" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "test", "")
            calls.append(cmd)
            if len(calls) == 1:
                raise subprocess.TimeoutExpired(cmd, 60)
            if engine == "pyright":
                result = None if empty else {"contents": {"value": "```python\nvalue: int\n```"}}
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": result}), "")
            if engine == "pyrefly":
                bindings = [] if empty else [{"key": "Key::Definition(value 1:1-6)", "result": "int"}]
                Path(cmd[cmd.index("--debug-info") + 1]).write_text(json.dumps(
                    {"modules": {"__unknown__": {"bindings": bindings}}}
                ))
                return subprocess.CompletedProcess(cmd, 0, "", "")
            bindings = [] if empty else [{"name": "value", "line": 1, "col_start": 7, "type": "number"}]
            return subprocess.CompletedProcess(cmd, 0, json.dumps(bindings), "")

        monkeypatch.setattr("emend.type_oracle.subprocess.run", run)
        if engine == "pyright":
            from emend.type_oracle import LSPClient
            clients = []
            def request(*args, **kwargs):
                try:
                    return json.loads(run(["hover"]).stdout)
                except subprocess.TimeoutExpired:
                    return None
            def client_factory(*args):
                lsp = LSPClient([], tmp_path)
                clients.append(lsp)
                monkeypatch.setattr(lsp, "start", lambda: True)
                monkeypatch.setattr(lsp, "send_request", request)
                return lsp
            monkeypatch.setattr("emend.type_oracle.LSPClient", client_factory)
        def infer():
            return (adapter.infer_batch([target], tmp_path)[str(target)] if batch
                    else adapter.infer_file(target, tmp_path))
        failure = infer()
        assert not failure.complete and failure.bindings == []
        for _ in range(2):
            result = infer()
            assert result.complete and bool(result.bindings) is not empty
        assert len(calls) == 2
        if engine == "pyright":
            assert len(clients) == 2  # Failed transport is replaced before retry.

    def test_failed_lsp_startup_closes_each_client(self, tmp_path, monkeypatch):
        from unittest.mock import Mock

        client = Mock()
        client.start.return_value = False
        monkeypatch.setattr("emend.type_oracle.LSPClient", lambda *args: client)
        adapter = PyrightAdapter()
        for _ in range(2):
            assert adapter._get_lsp(tmp_path) is None
        assert client.stop.call_count == 2

    @pytest.mark.parametrize("engine, previous_version", [("pyrefly", 2), ("typescript", 3), ("typescript", 4)])
    def test_result_contract_upgrade_invalidates_cache_views(self, tmp_path, monkeypatch, engine, previous_version):
        from emend.analysis_store import TYPE_RESULT_VERSION
        from emend.type_oracle import load_cached_file_types

        target = tmp_path / "target.py"
        target.write_text("value = 1\n")
        monkeypatch.setattr("emend.analysis_store.TYPE_RESULT_VERSION", previous_version)
        old = create_type_oracle(engine, tmp_path)
        key = old._file_key(target, tmp_path)
        old._cache.put(key, FileTypes(path=str(target)))
        assert load_cached_file_types(target, project_root=tmp_path).complete
        monkeypatch.setattr("emend.analysis_store.TYPE_RESULT_VERSION", TYPE_RESULT_VERSION)
        current = create_type_oracle(engine, tmp_path)
        assert current._cache.get(key, target) is None
        assert load_cached_file_types(target, project_root=tmp_path) is None
        current._cache.put(key, FileTypes(path=str(target)))
        assert create_type_oracle(engine, tmp_path)._cache.get(key, target).complete

    def test_get_miss(self):
        cache = _FileTypeCache(max_entries=10)
        assert cache.get("nonexistent") is None

    def test_put_and_get(self):
        cache = _FileTypeCache(max_entries=10)
        cache.put("abc123", FileTypes(path="test.py", complete=False))
        assert cache.get("abc123") is None
        ft = FileTypes(path="test.py")
        cache.put("abc123", ft)
        assert cache.get("abc123") is ft

    @pytest.mark.parametrize("capacity", [1, 2, 3, 4])
    @pytest.mark.parametrize("disk", [False, True])
    def test_eviction(self, capacity, disk, tmp_path):
        db_path = str(tmp_path / "types.db") if disk else None
        cache = _FileTypeCache(max_entries=capacity, db_path=db_path)
        for i in range(capacity):
            cache.put(f"key{i}", FileTypes(path=f"test{i}.py"))
        cache.put("new", FileTypes(path="new.py"))
        assert len(cache) <= capacity
        assert "key0" not in cache._cache
        assert cache.get("new").path == "new.py"
        if disk:
            cache = _FileTypeCache(max_entries=capacity, db_path=db_path)
            for i in range(capacity):
                assert cache.get(f"key{i}").path == f"test{i}.py"
            assert cache.get("new").path == "new.py"
            assert len(cache) <= capacity

    def test_clear(self):
        cache = _FileTypeCache(max_entries=10)
        cache.put("abc", FileTypes(path="test.py"))
        assert len(cache) == 1
        cache.clear()
        assert len(cache) == 0

    def test_read_only_lookup_accepts_legacy_content_hash(self, tmp_path):
        """Single-file and read-only consumers address one disk entry."""
        target = tmp_path / "target.py"
        target.write_text("value = 1\n")
        oracle = create_type_oracle("pyrefly", project_root=tmp_path)
        oracle._cache.put(_file_cache_key(target), FileTypes(path=str(target)))

        legacy_hash = hashlib.md5(
            target.read_bytes(), usedforsecurity=False
        ).hexdigest()
        cached = load_cached_file_types(
            target, project_root=tmp_path, content_hash=legacy_hash
        )
        assert cached is not None
        assert cached.path == str(target.resolve())

    def test_pyrefly_cache_key_matches_disk_input_with_overlay(self, tmp_path, monkeypatch):
        """A disk-reading checker never caches disk results under overlay keys."""
        from emend.analysis_store import AnalysisStore

        target = tmp_path / "target.py"
        target.write_text("value = int\n")
        store = AnalysisStore.open(tmp_path)
        owner = object()
        store.update_overlay(target, "value = str\n", 1, owner=owner)
        adapter = PyreflyAdapter(pyrefly_path="pyrefly")
        calls = []

        def fake_pyrefly(paths, _project_root):
            path, = paths
            calls.append(path)
            raw_type = path.read_text().split("=", 1)[1].strip()
            debug = {"modules": {"__unknown__": {"bindings": [
                {"key": "Key::Definition(value 1:1-6)", "result": raw_type},
            ]}}}

            return {str(path): _parse_pyrefly_debug(debug, str(path))}

        monkeypatch.setattr(adapter, "_run_batch", fake_pyrefly)
        assert adapter.infer_file(target, tmp_path).bindings[0].raw_type == "int"
        store.remove_overlay(target, owner=owner)
        target.write_text("value = str\n")
        assert adapter.infer_file(target, tmp_path).bindings[0].raw_type == "str"
        assert len(calls) == 2
        unsaved = tmp_path / "unsaved.py"
        store.update_overlay(unsaved, "value = str\n", 1)
        assert adapter.infer_batch([unsaved], tmp_path)[str(unsaved)].bindings == []

    def test_pyrefly_does_not_cache_a_racing_disk_read(self, tmp_path, monkeypatch):
        target = tmp_path / "target.py"
        target.write_text("value = int\n")
        adapter = PyreflyAdapter(pyrefly_path="pyrefly")
        calls = 0

        def fake_pyrefly(paths, _project_root):
            path, = paths
            nonlocal calls
            calls += 1
            if calls == 1:
                path.write_text("value = str\n")
            raw_type = path.read_text().split("=", 1)[1].strip()
            debug = {"modules": {"__unknown__": {"bindings": [
                {"key": "Key::Definition(value 1:1-6)", "result": raw_type},
            ]}}}

            return {str(path): _parse_pyrefly_debug(debug, str(path))}

        monkeypatch.setattr(adapter, "_run_batch", fake_pyrefly)
        assert adapter.infer_file(target, tmp_path).bindings[0].raw_type == "str"
        target.write_text("value = int\n")
        assert adapter.infer_file(target, tmp_path).bindings[0].raw_type == "int"
        assert calls == 2

    def test_typescript_batch_does_not_cache_a_racing_disk_read(
        self, tmp_path, monkeypatch
    ):
        target = tmp_path / "target.ts"
        target.write_text("const value: number = 1;\n")
        adapter = TypeScriptAdapter(node_path="node")
        calls = 0

        def fake_tsc(path, _project_root):
            nonlocal calls
            calls += 1
            if calls == 1:
                path.write_text("const value: string = 'changed';\n")
            raw_type = path.read_text().split(":", 1)[1].split("=", 1)[0].strip()
            return FileTypes(path=str(path), bindings=[TypeBinding(
                "value", 1, 7, 12, parse_type_string(raw_type), raw_type, "definition"
            )])

        monkeypatch.setattr(adapter, "_run_tsc", fake_tsc)
        result = adapter.infer_batch([target], tmp_path)[str(target)]
        assert result.bindings[0].raw_type == "string"
        target.write_text("const value: number = 1;\n")
        assert adapter.infer_file(target, tmp_path).bindings[0].raw_type == "number"
        assert calls == 2

    @pytest.mark.parametrize("external", [False, True])
    def test_lsp_batch_opens_one_exact_snapshot_before_hover(self, tmp_path, external):
        from emend.analysis_store import AnalysisStore

        dependency = tmp_path / "dependency.py"
        leaf_root = tmp_path / ".venv/lib/python3.14/site-packages" if external else tmp_path
        leaf_root.mkdir(parents=True, exist_ok=True)
        leaf = leaf_root / "leaf.py"
        other = tmp_path / "other.py"
        target = tmp_path / "target.py"
        unsaved = tmp_path / "unsaved.py"
        leaf.write_text("value = int\n")
        other.write_text("unrelated = 1\n")
        dependency.write_text("from leaf import value\n")
        target.write_text("from dependency import value\nresult = value\n")
        store = AnalysisStore.open(tmp_path)
        if external:
            leaf.write_text("value = str\n")
        else:
            store.update_overlay(leaf, "value = str\n", 1)
        store.update_overlay(unsaved, "new_value = str\n", 1)

        class FakeLsp:
            opened = {}
            changed = {}
            closed = []
            project_changes = []

            def did_open(self, path, source, language_id="python"):
                self.opened[str(path)] = source

            def did_change(self, path, source, version):
                self.opened[str(path)] = source
                self.changed[str(path)] = version

            def did_close(self, path):
                self.opened.pop(str(path))
                self.closed.append(str(path))

            def did_change_watched_files(self, *, created, deleted):
                self.project_changes.append((created, deleted))

            def hover(self, path, line, col):
                assert {str(target), str(dependency)} <= self.opened.keys()
                return "str"

        class Oracle(_LSPTypeOracle):
            _tool_name = "fake"

            def _get_lsp(self, project_root):
                return lsp

            def _parse_hover_type(self, hover_text):
                return hover_text

            def _lsp_command(self):
                return []

        lsp = FakeLsp()
        oracle = Oracle("fake")
        assert oracle.infer_file(target, tmp_path).bindings[0].raw_type == "str"
        assert lsp.opened[str(leaf)] == "value = str\n"
        store.remove_overlay(leaf)
        leaf.unlink()
        oracle.infer_file(target, tmp_path)
        assert lsp.closed == [str(leaf)]
        assert lsp.project_changes == [(set(), {str(leaf)})]
        leaf.write_text("value = 'new'\n")
        oracle.infer_file(target, tmp_path)
        assert lsp.project_changes[-1] == ({str(leaf)}, set())
        oracle.infer_file(other, tmp_path)
        assert lsp.closed == [str(leaf)]
        if external:
            leaf.write_text("value = float\n")
        else:
            store.update_overlay(leaf, "value = float\n", 2)
        oracle.infer_file(target, tmp_path)
        assert lsp.opened[str(leaf)] == "value = float\n"
        results = oracle.infer_batch(
            [target, dependency, unsaved], project_root=tmp_path
        )

        assert set(lsp.opened) == {
            str(target), str(dependency), str(leaf), str(other), str(unsaved)
        }
        assert results[str(unsaved)].bindings[0].raw_type == "str"
        store.update_overlay(dependency, "value = bytes\n", 2)
        oracle.infer_batch([target, dependency, unsaved], project_root=tmp_path)
        assert lsp.opened[str(dependency)] == "value = bytes\n"
        assert lsp.changed == {str(dependency): 2, str(leaf): 2}

    @pytest.mark.parametrize("prefix", ['"ascii"', '"é"', '"😀😀😀"'])
    @pytest.mark.parametrize("suffix,source", [
        ("py", "value = PREFIX; target = value\n"),
        ("rs", "fn main() { let from = PREFIX; let target = from; }\n"),
    ])
    def test_lsp_hover_uses_language_and_utf16_positions(self, tmp_path, prefix, suffix, source):
        from unittest.mock import MagicMock
        from emend.type_oracle import PyrightAdapter, RustAnalyzerAdapter

        source = source.replace("PREFIX", prefix)
        path = tmp_path / f"sample.{suffix}"
        path.write_text(source)
        calls = []
        lsp = MagicMock()
        language = "rust" if suffix == "rs" else "python"
        lsp.hover.side_effect = lambda path, line, col: (
            calls.append((line, col)) or f"```{language}\nvalue: int\n```"
        )
        oracle = RustAnalyzerAdapter() if suffix == "rs" else PyrightAdapter()
        oracle._get_lsp = lambda root: lsp
        result = oracle.infer_file(path, tmp_path)
        names = ["main", "from", "target", "from"] if suffix == "rs" else ["value", "target", "value"]
        expected, start = [], 0
        for name in names:
            offset = source.index(name, start)
            expected.append((1, len(source[:offset].encode("utf-16-le")) // 2 + 1))
            start = offset + len(name)
        assert calls == expected
        target = next(binding for binding in result.bindings if binding.name == "target")
        assert target.col_start == len(source[:source.index("target")].encode()) + 1

    def test_long_lived_lsp_refreshes_config_and_engine_namespace(
        self, tmp_path, monkeypatch
    ):
        source = tmp_path / "app.py"
        source.write_text("value = 1\n")
        config = tmp_path / "pyproject.toml"
        config.write_text("[tool.pyright]\ntypeCheckingMode = 'basic'\n")

        class FakeLsp:
            instances = []

            def __init__(self, *_args):
                self.calls = 0
                self.stopped = False
                self.instances.append(self)

            def start(self):
                return True

            def stop(self):
                self.stopped = True

            def did_open(self, *_args, **_kwargs):
                pass

            def did_change_watched_files(self, **_kwargs):
                pass

            def hover(self, *_args):
                self.calls += 1
                return "```python\n(variable) value: int\n```"

        monkeypatch.setattr("emend.type_oracle.LSPClient", FakeLsp)
        adapter = PyrightAdapter(pyright_path="pyright", db_path=None)
        adapter.infer_file(source, tmp_path)
        config.write_text("[tool.pyright]\ntypeCheckingMode = 'strict'\n")
        adapter.infer_file(source, tmp_path)
        monkeypatch.setattr(
            "emend.type_oracle._type_engine_context", lambda *_args: "new-engine"
        )
        adapter.infer_file(source, tmp_path)
        assert len(FakeLsp.instances) == 3
        assert [lsp.calls for lsp in FakeLsp.instances] == [1, 1, 1]
        assert [lsp.stopped for lsp in FakeLsp.instances] == [True, True, False]

    @pytest.mark.parametrize("outcome", ["startup", "hover", "empty"])
    def test_lsp_caches_only_successful_inference(self, tmp_path, outcome):
        source = tmp_path / "app.py"
        source.write_text("value = 1\n")

        class FakeLsp:
            hover_calls = 0

            def did_open(self, *_args, **_kwargs):
                pass

            def hover(self, *_args):
                self.hover_calls += 1
                if outcome == "hover" and self.hover_calls == 1:
                    raise RuntimeError("temporary LSP failure")
                return None if outcome == "empty" else "int"

        class Oracle(_LSPTypeOracle):
            _tool_name = "fake"

            def __init__(self):
                super().__init__("fake", db_path=None)
                self.starts = 0

            def _get_lsp(self, _project_root):
                self.starts += 1
                return None if outcome == "startup" and self.starts == 1 else lsp

            def _parse_hover_type(self, hover_text):
                return hover_text

            def _lsp_command(self):
                return []

        lsp = FakeLsp()
        oracle = Oracle()

        first = oracle.infer_file(source, tmp_path)
        second = oracle.infer_file(source, tmp_path)
        assert first.bindings == []
        if outcome == "empty":
            assert second is first
            assert lsp.hover_calls == 1
        else:
            assert second.bindings[0].raw_type == "int"
            assert oracle.starts == 2


# ---------------------------------------------------------------------------
# create_type_oracle factory
# ---------------------------------------------------------------------------

class TestCreateTypeOracle:

    @pytest.mark.parametrize(
        "engine, cls",
        [
            ("pyrefly", PyreflyAdapter),
            ("pyright", PyrightAdapter),
            ("ty", TyAdapter),
        ],
    )
    def test_creates_adapter(self, engine, cls):
        assert isinstance(create_type_oracle(engine), cls)

    def test_auto_detection(self, tmp_path):
        """Auto mode should return *some* TypeOracle without error."""
        oracle = create_type_oracle("auto", project_root=tmp_path)
        assert isinstance(oracle, (PyreflyAdapter, PyrightAdapter, TyAdapter))

    def test_unknown_engine(self):
        with pytest.raises(ValueError, match="Unknown type inference engine"):
            create_type_oracle("nonexistent")


# ---------------------------------------------------------------------------
# Engine autodetection
# ---------------------------------------------------------------------------

class TestDetectTypeEngine:
    """Tests for detect_type_engine()."""

    def test_pyrightconfig_json(self, tmp_path):
        (tmp_path / "pyrightconfig.json").write_text("{}")
        assert detect_type_engine(tmp_path) == "pyright"

    def test_ty_toml(self, tmp_path):
        (tmp_path / "ty.toml").write_text("[default]\n")
        assert detect_type_engine(tmp_path) == "ty"

    def test_pyrefly_toml(self, tmp_path):
        (tmp_path / "pyrefly.toml").write_text("[default]\n")
        assert detect_type_engine(tmp_path) == "pyrefly"

    def test_pyproject_tool_pyright(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            "[project]\nname = 'foo'\n\n[tool.pyright]\ntypeCheckingMode = 'strict'\n"
        )
        assert detect_type_engine(tmp_path) == "pyright"

    def test_pyproject_tool_ty(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text(
            "[project]\nname = 'foo'\n\n[tool.ty]\n"
        )
        assert detect_type_engine(tmp_path) == "ty"

    def test_config_file_takes_precedence(self, tmp_path):
        """An explicit config file wins over pyproject.toml sections."""
        (tmp_path / "pyrightconfig.json").write_text("{}")
        (tmp_path / "pyproject.toml").write_text("[tool.ty]\n")
        assert detect_type_engine(tmp_path) == "pyright"

    def test_no_config_fallback(self, tmp_path):
        """Without config files, detect_type_engine falls through to PATH or default."""
        result = detect_type_engine(tmp_path)
        # Should return one of the valid engine names
        assert result in ("pyrefly", "pyright", "ty")

    def test_pyproject_without_tool_section(self, tmp_path):
        """pyproject.toml without [tool.pyright] or [tool.ty] should not match."""
        (tmp_path / "pyproject.toml").write_text("[project]\nname = 'foo'\n")
        # Falls through to PATH detection
        result = detect_type_engine(tmp_path)
        assert result in ("pyrefly", "pyright", "ty")


# ---------------------------------------------------------------------------
# Shared adapter unit tests (Pyright / Ty / TypeScript / RustAnalyzer)
# ---------------------------------------------------------------------------

# For each adapter: kwargs that force is_available() False, kwargs for normal
# construction (a bogus binary path or db_path=None so no real inference runs),
# the source file extension, and a minimal source snippet.
_ADAPTER_CASES = [
    pytest.param(
        PyrightAdapter,
        {"pyright_path": "/nonexistent/pyright"},
        {"pyright_path": "/nonexistent/pyright"},
        ".py",
        "x = 1\n",
        id="pyright",
    ),
    pytest.param(
        TyAdapter,
        {"ty_path": "/nonexistent/ty"},
        {"ty_path": "/nonexistent/ty"},
        ".py",
        "x = 1\n",
        id="ty",
    ),
    pytest.param(
        TypeScriptAdapter,
        {"node_path": "/nonexistent/node", "db_path": None},
        {"db_path": None},
        ".ts",
        "const x: number = 42;\n",
        id="typescript",
    ),
    pytest.param(
        RustAnalyzerAdapter,
        {"rust_analyzer_path": "/nonexistent/rust-analyzer", "db_path": None},
        {"db_path": None},
        ".rs",
        "fn main() { let x: i32 = 42; }\n",
        id="rust-analyzer",
    ),
]


@pytest.mark.parametrize(
    "adapter_cls, unavailable_kwargs, construct_kwargs, ext, source", _ADAPTER_CASES
)
class TestAdapterCommon:
    """Behaviour shared by every TypeOracle adapter's non-integration path."""

    def test_not_available_when_missing(
        self, adapter_cls, unavailable_kwargs, construct_kwargs, ext, source
    ):
        adapter = adapter_cls(**unavailable_kwargs)
        assert not adapter.is_available()

    def test_nonexistent_file(
        self, adapter_cls, unavailable_kwargs, construct_kwargs, ext, source, tmp_path
    ):
        adapter = adapter_cls(**construct_kwargs)
        ft = adapter.infer_file(tmp_path / ("nofile" + ext))
        assert isinstance(ft, FileTypes)
        assert len(ft.bindings) == 0

    def test_cache_behavior(
        self, adapter_cls, unavailable_kwargs, construct_kwargs, ext, source, tmp_path
    ):
        adapter = adapter_cls(**construct_kwargs)
        test_file = tmp_path / ("test" + ext)
        test_file.write_text(source)
        adapter._cache.put(adapter._file_key(test_file, tmp_path), FileTypes(path=str(test_file)))
        ft1 = adapter.infer_file(test_file, project_root=tmp_path)
        ft2 = adapter.infer_file(test_file, project_root=tmp_path)
        assert ft1 is ft2
        assert adapter.type_at(test_file, 1, 1, tmp_path) is ft1.type_at(1, 1)
        other_file = tmp_path / ("other" + ext)
        other_file.write_text(source)
        assert adapter.infer_file(other_file, tmp_path).path == str(other_file)
        adapter.clear_cache()
        ft3 = adapter.infer_file(test_file, project_root=tmp_path)
        assert ft3 is not ft1


# ---------------------------------------------------------------------------
# PyrightAdapter integration tests (require pyright installed)
# ---------------------------------------------------------------------------

_has_pyright = shutil.which("pyright") is not None


@pytest.mark.skipif(not _has_pyright, reason="pyright not installed")
class TestPyrightAdapterIntegration:

    def test_is_available(self):
        adapter = PyrightAdapter()
        assert adapter.is_available()

    def test_infer_file_with_error(self, tmp_path):
        """Pyright infers a type for the annotated variable."""
        test_file = tmp_path / "bad_types.py"
        test_file.write_text("x: str = 42\n")
        adapter = PyrightAdapter()
        ft = adapter.infer_file(test_file, project_root=tmp_path)
        assert isinstance(ft, FileTypes)
        x_types = ft.types_for_name("x")
        assert x_types, "expected a binding for x"
        assert x_types[0].raw_type == "str"

    def test_infer_clean_file(self, tmp_path):
        """A clean, fully-annotated function yields int bindings for its params."""
        test_file = tmp_path / "clean.py"
        test_file.write_text(
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
        )
        adapter = PyrightAdapter()
        ft = adapter.infer_file(test_file, project_root=tmp_path)
        assert isinstance(ft, FileTypes)
        a_types = ft.types_for_name("a")
        assert a_types, "expected bindings for parameter a"
        assert all(b.raw_type == "int" for b in a_types)


# ---------------------------------------------------------------------------
# TyAdapter integration tests (require ty installed)
# ---------------------------------------------------------------------------

_has_ty = shutil.which("ty") is not None


@pytest.mark.parametrize("adapter,label", [(TyAdapter, ""), (PyrightAdapter, "(function) ")])
def test_hover_keeps_the_whole_callable_signature(adapter, label):
    hover = "```python\n" + label + "def add(\n    x: int,\n    y: int\n) -> float\n```"
    result = parse_type_string(adapter()._parse_hover_type(hover))
    assert result.kind == "callable"
    assert [p.name for p in result.params] == ["int", "int"]
    assert result.return_type.name == "float"


def test_ty_hover_keeps_literal_colons_and_ignores_documentation():
    adapter = TyAdapter()
    assert adapter._parse_hover_type("```python\nLiteral['a: b']\n```") == "Literal['a: b']"
    assert adapter._parse_hover_type("```xml\n<module 'os'>\n```\n---\n```python\nexample\n```") is None


@pytest.mark.skipif(not _has_ty, reason="ty not installed")
class TestTyAdapterIntegration:

    def test_is_available(self):
        adapter = TyAdapter()
        assert adapter.is_available()

    def test_infer_file_with_error(self, tmp_path):
        """An annotation error must still return a type for the variable."""
        test_file = tmp_path / "bad_types.py"
        test_file.write_text("x: str = 42\n")
        adapter = TyAdapter()
        ft = adapter.infer_file(test_file, project_root=tmp_path)
        assert isinstance(ft, FileTypes)
        assert ft.types_for_name("x")

    def test_infer_clean_file(self, tmp_path):
        """A clean, annotated function yields a binding for at least one symbol."""
        test_file = tmp_path / "clean.py"
        test_file.write_text(
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
        )
        adapter = TyAdapter()
        ft = adapter.infer_file(test_file, project_root=tmp_path)
        assert isinstance(ft, FileTypes)
        assert ft.types_for_name("add")[0].type_descriptor.kind == "callable"
        assert ft.types_for_name("a")[0].raw_type == "int"


# ---------------------------------------------------------------------------
# PyreflyAdapter integration tests (require pyrefly installed)
# ---------------------------------------------------------------------------

_has_pyrefly = shutil.which("pyrefly") is not None


@pytest.mark.skipif(not _has_pyrefly, reason="pyrefly not installed")
class TestPyreflyAdapterIntegration:
    """Integration tests that run pyrefly on actual Python files."""

    def test_is_available(self):
        adapter = PyreflyAdapter()
        assert adapter.is_available()

    def test_infer_simple_file(self, tmp_path):
        test_file = tmp_path / "example.py"
        test_file.write_text(textwrap.dedent("""\
            def greet(name: str) -> str:
                return f"Hello, {name}"

            x: int = 42
            y = greet("world")
        """))

        # Create a minimal pyrefly config so it doesn't complain
        write_pyrefly_config(tmp_path)

        adapter = PyreflyAdapter()
        ft = adapter.infer_file(test_file, project_root=tmp_path)

        assert ft.path == str(test_file)
        assert len(ft.bindings) > 0

        # Should find the function definition
        defs = ft.definitions()
        def_names = {b.name for b in defs}
        assert "greet" in def_names

    def test_infer_type_inference(self, tmp_path):
        test_file = tmp_path / "infer.py"
        test_file.write_text(textwrap.dedent("""\
            class Connection:
                host: str
                port: int

                def __init__(self, host: str, port: int) -> None:
                    self.host = host
                    self.port = port

            def create() -> Connection:
                return Connection("localhost", 5432)

            conn = create()
        """))

        write_pyrefly_config(tmp_path)

        adapter = PyreflyAdapter()
        ft = adapter.infer_file(test_file, project_root=tmp_path)

        # Should find conn with inferred type Connection
        conn_bindings = ft.types_for_name("conn")
        assert len(conn_bindings) > 0
        # At least one binding should resolve to Connection
        conn_types = {b.raw_type for b in conn_bindings}
        assert "Connection" in conn_types

    def test_caching(self, tmp_path):
        test_file = tmp_path / "cached.py"
        test_file.write_text("x: int = 42\n")

        write_pyrefly_config(tmp_path)

        adapter = PyreflyAdapter()

        # First call should run pyrefly
        ft1 = adapter.infer_file(test_file, project_root=tmp_path)

        # Second call should use cache (same content hash)
        ft2 = adapter.infer_file(test_file, project_root=tmp_path)

        assert ft1 is ft2  # Should be the exact same object from cache

    def test_cache_invalidation_on_change(self, tmp_path):
        test_file = tmp_path / "changing.py"
        test_file.write_text("x: int = 42\n")

        write_pyrefly_config(tmp_path)

        adapter = PyreflyAdapter()

        ft1 = adapter.infer_file(test_file, project_root=tmp_path)

        # Modify the file
        test_file.write_text("x: str = 'hello'\n")

        # Should get fresh results (different content hash)
        ft2 = adapter.infer_file(test_file, project_root=tmp_path)

        assert ft1 is not ft2  # Different objects

    def test_nonexistent_file(self):
        adapter = PyreflyAdapter()
        ft = adapter.infer_file(Path("/nonexistent/file.py"))
        assert len(ft.bindings) == 0

    def test_type_at(self, tmp_path):
        test_file = tmp_path / "typed.py"
        test_file.write_text(textwrap.dedent("""\
            class Foo:
                x: int = 42
        """))

        write_pyrefly_config(tmp_path)

        adapter = PyreflyAdapter()
        ft = adapter.infer_file(test_file, project_root=tmp_path)

        # Should be able to find Foo definition
        foo_bindings = ft.types_for_name("Foo")
        assert len(foo_bindings) > 0
        binding = foo_bindings[0]
        assert adapter.type_at(test_file, binding.line, binding.col_start, tmp_path) is binding

    def test_clear_cache(self, tmp_path):
        test_file = tmp_path / "clear.py"
        test_file.write_text("x: int = 42\n")

        write_pyrefly_config(tmp_path)

        adapter = PyreflyAdapter()
        adapter.infer_file(test_file, project_root=tmp_path)
        assert len(adapter._cache) > 0

        adapter.clear_cache()
        assert len(adapter._cache) == 0

    def test_batch_infer(self, tmp_path):
        f1 = tmp_path / "mod_a.py"
        f1.write_text("a: int = 1\n")
        f2 = tmp_path / "mod_b.py"
        f2.write_text("b: str = 'hello'\n")

        write_pyrefly_config(tmp_path)

        adapter = PyreflyAdapter()
        results = adapter.infer_batch([f1, f2], project_root=tmp_path)

        assert str(f1.resolve()) in results
        assert str(f2.resolve()) in results

    def test_unavailable_engine(self):
        adapter = PyreflyAdapter(pyrefly_path="/nonexistent/pyrefly")
        assert not adapter.is_available()

    def test_union_type_inference(self, tmp_path):
        test_file = tmp_path / "union.py"
        test_file.write_text(textwrap.dedent("""\
            from typing import Optional

            def maybe_int(x: bool) -> Optional[int]:
                if x:
                    return 42
                return None

            result: Optional[int] = maybe_int(True)
        """))

        write_pyrefly_config(tmp_path)

        adapter = PyreflyAdapter()
        ft = adapter.infer_file(test_file, project_root=tmp_path)

        # Should find result with Optional[int] / int | None type
        result_bindings = ft.types_for_name("result")
        assert len(result_bindings) > 0
        result_types = {b.raw_type for b in result_bindings}
        assert any("int" in t and "None" in t for t in result_types)


# ---------------------------------------------------------------------------
# CLI integration tests
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize("complete", [False, True])
def test_types_cli_distinguishes_failed_inference_from_empty_success(
    tmp_path, monkeypatch, json_output, complete
):
    from types import SimpleNamespace
    from typer.testing import CliRunner
    from emend.cli import app

    target = tmp_path / "sample.ts"
    target.write_text("// no bindings\n")
    oracle = SimpleNamespace(
        is_available=lambda: True,
        infer_file=lambda path: FileTypes(path=str(path), complete=complete),
    )
    monkeypatch.setattr("emend.type_oracle.create_type_oracle", lambda **kwargs: oracle)
    args = ["analyze", "types", str(target), "--engine", "typescript"]
    if json_output:
        args.append("--json")
    result = CliRunner().invoke(app, args)
    if complete:
        assert result.exit_code == 0, result.output
        assert result.stdout.strip() == ("[]" if json_output else "No type information found.")
    else:
        assert result.exit_code == 2, result.output
        assert result.stdout == ""
        assert "typescript" in result.stderr and str(target) in result.stderr
        assert "inference failed" in result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
@pytest.mark.parametrize("compiler,diagnostic", [
    (None, "npm install --save-dev typescript@5.9"),
    ("module.exports = {version: '7.0.2'};", "Unsupported TypeScript Compiler API"),
    ("""module.exports = {
        sys: {fileExists: () => false}, findConfigFile: () => undefined,
        ScriptTarget: {ES2020: 99}, ModuleKind: {CommonJS: 1},
        createProgram: () => {throw new Error('compiler crashed');}
    };""", "compiler crashed"),
    ("""const identifier = {text: 'value', getStart: () => 0};
    const source = {getLineAndCharacterOfPosition: () => ({line: 0, character: 0})};
    module.exports = {
        sys: {}, findConfigFile: () => undefined,
        ScriptTarget: {ES2020: 99}, ModuleKind: {CommonJS: 1},
        createProgram: () => ({getSourceFile: () => source, getTypeChecker: () => ({
            getSymbolAtLocation: () => {throw new Error('identifier inference crashed');}
        })}),
        isIdentifier: node => node === identifier,
        forEachChild: (node, visit) => {if (node === source) visit(identifier);}
    };""", "identifier inference crashed"),
    ("""module.exports = {
        sys: {}, findConfigFile: () => 'tsconfig.json',
        ScriptTarget: {ES2020: 99}, ModuleKind: {CommonJS: 1},
        readConfigFile: () => {throw new Error('config loading crashed');},
        createProgram: () => ({getSourceFile: () => ({text: ''}), getTypeChecker: () => ({})}),
        isIdentifier: () => false, forEachChild: () => {}
    };""", "config loading crashed"),
])
def test_types_cli_reports_real_node_compiler_failures(
    tmp_path, monkeypatch, compiler, diagnostic
):
    from typer.testing import CliRunner
    from emend.cli import app

    target = tmp_path / "sample.ts"
    target.write_text("const value: string = 'hello';\n")
    package = tmp_path / "node_modules" / "typescript"
    package.mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({"name": "typescript", "main": "index.js"}))
    if compiler is not None:
        (package / "index.js").write_text(compiler)
    monkeypatch.delenv("NODE_PATH", raising=False)
    result = CliRunner().invoke(app, ["analyze", "types", str(target), "--json"])
    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    assert diagnostic in result.stderr and str(target) in result.stderr


@pytest.mark.skipif(not _has_pyrefly, reason="pyrefly not installed")
class TestTypesCLI:
    """Integration tests for the `emend types` CLI command."""

    def test_types_basic(self, tmp_path, run_emend_cmd):
        test_file = tmp_path / "example.py"
        test_file.write_text(textwrap.dedent("""\
            def add(a: int, b: int) -> int:
                return a + b
        """))

        write_pyrefly_config(tmp_path)

        result = run_emend_cmd(["types", str(test_file)], check=False)
        assert result.returncode == 0
        assert "add" in result.stdout

    def test_types_json_output(self, tmp_path, run_emend_cmd):
        test_file = tmp_path / "example.py"
        test_file.write_text(textwrap.dedent("""\
            x: int = 42
        """))

        write_pyrefly_config(tmp_path)

        result = run_emend_cmd(["types", str(test_file), "--json"], check=False)
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        assert isinstance(data, list)

    def test_types_definitions_only(self, tmp_path, run_emend_cmd):
        test_file = tmp_path / "example.py"
        test_file.write_text(textwrap.dedent("""\
            class Foo:
                x: int = 42

                def bar(self) -> str:
                    return "baz"
        """))

        write_pyrefly_config(tmp_path)

        result = run_emend_cmd(["types", str(test_file), "--definitions-only", "--json"], check=False)
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        assert isinstance(data, list)
        assert data, "expected at least one definition"
        for entry in data:
            assert entry["kind"] == "definition"

    def test_types_name_filter(self, tmp_path, run_emend_cmd):
        test_file = tmp_path / "example.py"
        test_file.write_text(textwrap.dedent("""\
            x: int = 42
            y: str = "hello"
        """))

        write_pyrefly_config(tmp_path)

        result = run_emend_cmd(["types", str(test_file), "--name", "x", "--json"], check=False)
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        assert isinstance(data, list)
        assert data, "expected the x binding to be reported"
        for entry in data:
            assert entry["name"] == "x"

    def test_types_unavailable_engine(self, tmp_path, run_emend_cmd):
        test_file = tmp_path / "example.py"
        test_file.write_text("x = 1\n")

        result = run_emend_cmd(["types", str(test_file), "--engine", "nonexistent"], check=False)
        assert result.returncode != 0


# ---------------------------------------------------------------------------
# Stress tests: parsing edge cases
# ---------------------------------------------------------------------------

class TestParseTypeStringEdgeCases:
    """Stress tests for parse_type_string with tricky inputs."""

    def test_whitespace_padded(self):
        td = parse_type_string("  int  ")
        assert td.kind == "named"
        assert td.name == "int"

    def test_deeply_nested_parameterized(self):
        raw = "dict[str, list[tuple[int, Optional[set[frozenset[bytes]]]]]]"
        td = parse_type_string(raw)
        assert td.kind == "parameterized"
        assert td.name == "dict"
        assert td.params[1].kind == "parameterized"
        assert td.params[1].name == "list"
        inner_tuple = td.params[1].params[0]
        assert inner_tuple.kind == "parameterized"
        assert inner_tuple.name == "tuple"

    def test_union_with_parameterized_members(self):
        td = parse_type_string("list[int] | dict[str, float] | None")
        assert td.kind == "union"
        assert len(td.params) == 3
        assert td.params[0].kind == "parameterized"
        assert td.params[0].name == "list"
        assert td.params[1].kind == "parameterized"
        assert td.params[1].name == "dict"
        assert td.params[2].kind == "named"
        assert td.params[2].name == "None"

    def test_callable_positional_only(self):
        td = parse_type_string("(x: int, /, y: str) -> bool")
        assert td.kind == "callable"
        # / should be skipped, yielding 2 param types
        assert len(td.params) == 2
        assert td.params[0].name == "int"
        assert td.params[1].name == "str"
        assert td.return_type.name == "bool"

    def test_callable_keyword_only(self):
        td = parse_type_string("(x: int, *, key: str) -> None")
        assert td.kind == "callable"
        # * should be skipped, yielding 2 param types
        assert len(td.params) == 2
        assert td.params[0].name == "int"
        assert td.params[1].name == "str"

    def test_callable_no_arrow(self):
        """Parenthesized expression without -> should fall through."""
        td = parse_type_string("(int, str)")
        # No " -> " in this string, so it's not a callable
        assert td.kind == "named"
        assert td.name == "(int, str)"

    def test_callable_with_union_return(self):
        td = parse_type_string("(x: int) -> str | None")
        assert td.kind == "callable"
        assert td.return_type.kind == "union"
        assert len(td.return_type.params) == 2

    def test_callable_with_nested_callable_param(self):
        td = parse_type_string("(callback: (int) -> str, x: int) -> None")
        assert td.kind == "callable"
        # The callback param type itself is a callable
        assert td.params[0].kind == "callable"
        assert td.params[0].return_type.name == "str"

    def test_empty_parameterized(self):
        # tuple[] is interpreted as the TS array shorthand Array[tuple]
        # (Python checkers never output "tuple[]" — they use "tuple[()]")
        td = parse_type_string("tuple[]")
        assert td.kind == "parameterized"
        assert td.name == "Array"
        assert len(td.params) == 1
        assert td.params[0].name == "tuple"

    def test_multiline_overload(self):
        raw = (
            "Overload[\n"
            "  [T](arg1: T, arg2: T) -> T\n"
            "  [T](iterable: Iterable[T]) -> T\n"
            "]"
        )
        td = parse_type_string(raw)
        assert td.kind == "named"
        assert td.name == "Overload"

    def test_self_at_with_dotted_path(self):
        td = parse_type_string("Self@MyModule.Connection")
        assert td.kind == "named"
        assert td.name == "MyModule.Connection"

    def test_pipe_in_identifier(self):
        """A | without spaces should NOT be treated as union."""
        td = parse_type_string("BitwiseOr")
        assert td.kind == "named"
        assert td.name == "BitwiseOr"

    def test_type_with_quoted_literal(self):
        """Literal types from pyrefly."""
        td = parse_type_string("Literal[True]")
        assert td.kind == "parameterized"
        assert td.name == "Literal"


class TestSplitUnionEdgeCases:
    @pytest.mark.parametrize(
        "raw, expected",
        [
            pytest.param("dict[str, list[int | float]] | None", ["dict[str, list[int | float]]", "None"], id="nested"),
            pytest.param("int", ["int"], id="no-pipe"),
            pytest.param("int|str", ["int|str"], id="unspaced-pipe"),
            pytest.param("int | str | None", ["int", "str", "None"], id="three-way"),
            pytest.param("(int) -> str | None", ["(int) -> str", "None"], id="callable"),
        ],
    )
    def test_split_contract(self, raw, expected):
        assert _split_union(raw) == expected


class TestSplitParamsEdgeCases:
    @pytest.mark.parametrize(
        "raw, expected",
        [
            pytest.param("", [], id="empty"),
            pytest.param(
                "dict[str, list[int]], tuple[float, complex]",
                ["dict[str, list[int]]", "tuple[float, complex]"],
                id="deeply-nested",
            ),
            pytest.param("(int) -> str, int", ["(int) -> str", "int"], id="callable"),
            pytest.param("int, str, ", ["int", "str", ""], id="trailing-comma"),
        ],
    )
    def test_split_contract(self, raw, expected):
        assert _split_params(raw) == expected


# ---------------------------------------------------------------------------
# Stress tests: matches() edge cases
# ---------------------------------------------------------------------------

class TestMatchesEdgeCases:

    def test_callable_exact_match(self):
        td = TypeDescriptor.callable_(
            (TypeDescriptor.named("int"),),
            TypeDescriptor.named("str"),
        )
        constraint = TypeDescriptor.callable_(
            (TypeDescriptor.named("int"),),
            TypeDescriptor.named("str"),
        )
        assert td.matches(constraint)

    def test_callable_param_mismatch(self):
        td = TypeDescriptor.callable_(
            (TypeDescriptor.named("int"),),
            TypeDescriptor.named("str"),
        )
        constraint = TypeDescriptor.callable_(
            (TypeDescriptor.named("float"),),
            TypeDescriptor.named("str"),
        )
        assert not td.matches(constraint)

    def test_callable_return_mismatch(self):
        td = TypeDescriptor.callable_(
            (TypeDescriptor.named("int"),),
            TypeDescriptor.named("str"),
        )
        constraint = TypeDescriptor.callable_(
            (TypeDescriptor.named("int"),),
            TypeDescriptor.named("int"),
        )
        assert not td.matches(constraint)

    def test_callable_wildcard_return_matches_unknown_return(self):
        """A wildcard (unknown) return constraint matches a callable whose
        return type is not known (return_type is None)."""
        td = TypeDescriptor(
            kind="callable",
            params=(TypeDescriptor.named("int"),),
            return_type=None,
        )
        constraint = TypeDescriptor.callable_(
            (TypeDescriptor.named("int"),),
            TypeDescriptor.unknown(),
        )
        assert td.matches(constraint)

    def test_callable_wildcard_return_matches_known_return(self):
        """A wildcard return constraint matches a callable with a concrete
        return type too."""
        td = TypeDescriptor.callable_(
            (TypeDescriptor.named("int"),),
            TypeDescriptor.named("str"),
        )
        constraint = TypeDescriptor.callable_(
            (TypeDescriptor.named("int"),),
            TypeDescriptor.unknown(),
        )
        assert td.matches(constraint)

    def test_callable_concrete_return_constraint_rejects_unknown_return(self):
        """A concrete return constraint must NOT match a callable whose return
        type is unknown (return_type is None)."""
        td = TypeDescriptor(
            kind="callable",
            params=(TypeDescriptor.named("int"),),
            return_type=None,
        )
        constraint = TypeDescriptor.callable_(
            (TypeDescriptor.named("int"),),
            TypeDescriptor.named("str"),
        )
        assert not td.matches(constraint)

    def test_callable_no_return_constraint_matches_any_return(self):
        """A constraint with no return type (None) does not constrain the
        return type and matches any callable."""
        td = TypeDescriptor.callable_(
            (TypeDescriptor.named("int"),),
            TypeDescriptor.named("str"),
        )
        constraint = TypeDescriptor(
            kind="callable",
            params=(TypeDescriptor.named("int"),),
            return_type=None,
        )
        assert td.matches(constraint)

    def test_callable_arity_mismatch(self):
        td = TypeDescriptor.callable_(
            (TypeDescriptor.named("int"), TypeDescriptor.named("str")),
            TypeDescriptor.named("None"),
        )
        constraint = TypeDescriptor.callable_(
            (TypeDescriptor.named("int"),),
            TypeDescriptor.named("None"),
        )
        assert not td.matches(constraint)

    def test_callable_vs_named(self):
        td = TypeDescriptor.named("Callable")
        constraint = TypeDescriptor.callable_(
            (TypeDescriptor.named("int"),),
            TypeDescriptor.named("str"),
        )
        assert not td.matches(constraint)

    def test_named_callable_constraint_doesnt_match_callable_type(self):
        td = TypeDescriptor.callable_(
            (TypeDescriptor.named("int"),),
            TypeDescriptor.named("str"),
        )
        constraint = TypeDescriptor.named("Callable")
        assert not td.matches(constraint)

    def test_parameterized_with_unknown_wildcard(self):
        """Unknown params in constraint should match anything."""
        td = TypeDescriptor.parameterized("list", (TypeDescriptor.named("int"),))
        constraint = TypeDescriptor.parameterized("list", (TypeDescriptor.unknown(),))
        assert td.matches(constraint)

    def test_union_self_matches_constraint_member(self):
        """A union type should match a union constraint if any member matches."""
        td = TypeDescriptor.union((TypeDescriptor.named("str"), TypeDescriptor.named("None")))
        constraint = TypeDescriptor.union((TypeDescriptor.named("str"), TypeDescriptor.named("int")))
        # td's "str" matches constraint's "str" member
        assert td.matches(constraint)

    def test_deeply_nested_parameterized_match(self):
        td = TypeDescriptor.parameterized("dict", (
            TypeDescriptor.named("str"),
            TypeDescriptor.parameterized("list", (TypeDescriptor.named("int"),)),
        ))
        constraint = TypeDescriptor.parameterized("dict", (
            TypeDescriptor.named("str"),
            TypeDescriptor.parameterized("list", (TypeDescriptor.named("int"),)),
        ))
        assert td.matches(constraint)


# ---------------------------------------------------------------------------
# Stress tests: display() roundtrip
# ---------------------------------------------------------------------------

class TestDisplayRoundtrip:
    """Verify display() output can be re-parsed to an equivalent descriptor."""

    @pytest.mark.parametrize("raw", [
        "int",
        "str",
        "list[int]",
        "dict[str, int]",
        "str | None",
        "int | str | None",
        "(int) -> str",
        "() -> None",
        "(str, int) -> bool",
    ])
    def test_roundtrip(self, raw):
        td1 = parse_type_string(raw)
        displayed = td1.display()
        td2 = parse_type_string(displayed)
        assert td1 == td2, f"Roundtrip failed: {raw!r} -> {displayed!r}"


# ---------------------------------------------------------------------------
# Stress tests: deduplication ordering
# ---------------------------------------------------------------------------

class TestDeduplicationOrdering:

    def test_definition_after_reference_wins(self):
        """If a reference binding arrives before the definition, the definition should win."""
        debug = {
            "modules": {
                "test_module": {
                    "bindings": [
                        {
                            "key": "Key::CompletedPartialType(x 5:1-2)",
                            "location": "5:1-2",
                            "binding": "CompletedPartialType(...)",
                            "result": "int",
                        },
                        {
                            "key": "Key::Definition(x 5:1-2)",
                            "location": "5:1-2",
                            "binding": "NameAssign(x, None, 42)",
                            "result": "int",
                        },
                    ]
                }
            }
        }
        ft = _parse_pyrefly_debug(debug, "test_module.py")
        assert len(ft.bindings) == 1
        assert ft.bindings[0].binding_kind == "definition"

    def test_two_references_at_same_position(self):
        """Only the first non-definition at a position should be kept."""
        debug = {
            "modules": {
                "test_module": {
                    "bindings": [
                        {
                            "key": "Key::BoundName(x 5:1-2)",
                            "location": "5:1-2",
                            "binding": "Forward(...)",
                            "result": "int",
                        },
                        {
                            "key": "Key::CompletedPartialType(x 5:1-2)",
                            "location": "5:1-2",
                            "binding": "CompletedPartialType(...)",
                            "result": "int",
                        },
                    ]
                }
            }
        }
        ft = _parse_pyrefly_debug(debug, "test_module.py")
        assert len(ft.bindings) == 1
        assert ft.bindings[0].binding_kind == "reference"


# ---------------------------------------------------------------------------
# Stress tests: module matching in _parse_pyrefly_debug
# ---------------------------------------------------------------------------

class TestModuleMatching:

    def test_exact_stem_match(self):
        debug = {
            "modules": {
                "mymod": {"bindings": [
                    {"key": "Key::Definition(x 1:1-2)", "location": "1:1-2",
                     "binding": "NameAssign(x, None, 1)", "result": "int"},
                ]},
                "other": {"bindings": []},
            }
        }
        ft = _parse_pyrefly_debug(debug, "/some/path/mymod.py")
        assert len(ft.bindings) == 1

    def test_dotted_module_matches_path(self):
        debug = {
            "modules": {
                "pkg.sub": {"bindings": [
                    {"key": "Key::Definition(x 1:1-2)", "location": "1:1-2",
                     "binding": "NameAssign(x, None, 1)", "result": "int"},
                ]}
            }
        }
        ft = _parse_pyrefly_debug(debug, "/project/src/pkg/sub.py")
        assert len(ft.bindings) == 1

    def test_substring_does_not_match(self):
        """Module 'a' should NOT match file 'bar.py' (substring match)."""
        debug = {
            "modules": {
                "a": {"bindings": [
                    {"key": "Key::Definition(x 1:1-2)", "location": "1:1-2",
                     "binding": "NameAssign(x, None, 1)", "result": "int"},
                ]},
            }
        }
        # File is "bar.py" — stem is "bar", not "a".
        # The old code would match "a" as a substring of "bar" via
        # `mod_name.replace('.', '/') in file_path`.
        ft = _parse_pyrefly_debug(debug, "/some/path/bar.py")
        # Falls through to first module (fallback), so still gets bindings.
        # But the important thing is it doesn't match on substring.
        # With only one module, fallback is fine. Test with two modules:
        debug2 = {
            "modules": {
                "bar": {"bindings": [
                    {"key": "Key::Definition(correct 1:1-2)", "location": "1:1-2",
                     "binding": "NameAssign(correct, None, 1)", "result": "int"},
                ]},
                "a": {"bindings": [
                    {"key": "Key::Definition(wrong 1:1-2)", "location": "1:1-2",
                     "binding": "NameAssign(wrong, None, 1)", "result": "str"},
                ]},
            }
        }
        ft2 = _parse_pyrefly_debug(debug2, "/some/path/bar.py")
        assert len(ft2.bindings) == 1
        assert ft2.bindings[0].name == "correct"


# ---------------------------------------------------------------------------
# Stress tests: cache under concurrent access
# ---------------------------------------------------------------------------

class TestCacheConcurrency:

    def test_concurrent_puts(self):
        """Multiple threads writing to cache simultaneously should not corrupt it."""
        import threading

        cache = _FileTypeCache(max_entries=100)
        errors = []

        def writer(thread_id):
            try:
                for i in range(50):
                    key = f"thread{thread_id}_key{i}"
                    cache.put(key, FileTypes(path=f"test{thread_id}_{i}.py"))
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=writer, args=(t,)) for t in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        assert len(cache) <= 100

    def test_concurrent_get_and_put(self):
        """Readers and writers concurrently should not crash."""
        import threading

        cache = _FileTypeCache(max_entries=50)
        errors = []

        def writer():
            try:
                for i in range(100):
                    cache.put(f"key{i}", FileTypes(path=f"test{i}.py"))
            except Exception as e:
                errors.append(e)

        def reader():
            try:
                for i in range(100):
                    cache.get(f"key{i}")
            except Exception as e:
                errors.append(e)

        threads = [
            threading.Thread(target=writer),
            threading.Thread(target=reader),
            threading.Thread(target=reader),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors


# ---------------------------------------------------------------------------
# Stress tests: PyreflyAdapter with malformed inputs
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not _has_pyrefly, reason="pyrefly not installed")
class TestPyreflyAdapterEdgeCases:

    def test_syntax_error_file(self, tmp_path):
        """Pyrefly should still produce some output for files with syntax errors."""
        test_file = tmp_path / "bad.py"
        test_file.write_text("def foo(\n")  # intentional syntax error

        write_pyrefly_config(tmp_path)

        adapter = PyreflyAdapter()
        # Should not raise — just return empty or partial results
        ft = adapter.infer_file(test_file, project_root=tmp_path)
        assert isinstance(ft, FileTypes)

    def test_empty_file(self, tmp_path):
        test_file = tmp_path / "empty.py"
        test_file.write_text("")

        write_pyrefly_config(tmp_path)

        adapter = PyreflyAdapter()
        ft = adapter.infer_file(test_file, project_root=tmp_path)
        assert isinstance(ft, FileTypes)

    def test_file_with_only_comments(self, tmp_path):
        test_file = tmp_path / "comments.py"
        test_file.write_text("# This is a comment\n# Another comment\n")

        write_pyrefly_config(tmp_path)

        adapter = PyreflyAdapter()
        ft = adapter.infer_file(test_file, project_root=tmp_path)
        assert isinstance(ft, FileTypes)

    def test_large_file(self, tmp_path):
        """Test with a file that has many symbols."""
        lines = []
        for i in range(100):
            lines.append(f"var_{i}: int = {i}")
        test_file = tmp_path / "large.py"
        test_file.write_text("\n".join(lines) + "\n")

        write_pyrefly_config(tmp_path)

        adapter = PyreflyAdapter()
        ft = adapter.infer_file(test_file, project_root=tmp_path)
        defs = ft.definitions()
        # Should find at least some of the 100 variables
        assert len(defs) >= 50

    def test_batch_partial_cache(self, tmp_path):
        """Batch infer where some files are cached and some are not."""
        f1 = tmp_path / "cached_file.py"
        f1.write_text("x: int = 1\n")
        f2 = tmp_path / "uncached_file.py"
        f2.write_text("y: str = 'hello'\n")

        write_pyrefly_config(tmp_path)

        adapter = PyreflyAdapter()

        # Pre-cache f1
        adapter.infer_file(f1, project_root=tmp_path)
        assert len(adapter._cache) == 1

        # Batch should use cache for f1 and run pyrefly for f2
        results = adapter.infer_batch([f1, f2], project_root=tmp_path)
        assert str(f1.resolve()) in results
        assert str(f2.resolve()) in results

    def test_cross_module_inference(self, tmp_path):
        """Test that pyrefly can resolve types across modules."""
        mod_a = tmp_path / "mod_a.py"
        mod_a.write_text(textwrap.dedent("""\
            class Widget:
                name: str
                def __init__(self, name: str) -> None:
                    self.name = name
        """))

        mod_b = tmp_path / "mod_b.py"
        mod_b.write_text(textwrap.dedent("""\
            from mod_a import Widget

            w = Widget("button")
        """))

        write_pyrefly_config(tmp_path)

        adapter = PyreflyAdapter()
        ft = adapter.infer_file(mod_b, project_root=tmp_path)

        # w should be inferred as Widget
        w_bindings = ft.types_for_name("w")
        assert w_bindings, "expected pyrefly to infer a type for w"
        w_types = {b.raw_type for b in w_bindings}
        assert "Widget" in w_types

    def test_nonexistent_batch_file(self, tmp_path):
        """Batch with a nonexistent file should produce empty FileTypes for it."""
        f1 = tmp_path / "exists.py"
        f1.write_text("x: int = 1\n")
        f2 = tmp_path / "does_not_exist.py"

        write_pyrefly_config(tmp_path)

        adapter = PyreflyAdapter()
        results = adapter.infer_batch([f1, f2], project_root=tmp_path)

        assert str(f2.resolve()) in results
        assert len(results[str(f2.resolve())].bindings) == 0


# ---------------------------------------------------------------------------
# Stress tests: CLI edge cases
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not _has_pyrefly, reason="pyrefly not installed")
class TestTypesCLIEdgeCases:

    def test_types_empty_file(self, tmp_path, run_emend_cmd):
        test_file = tmp_path / "empty.py"
        test_file.write_text("")

        write_pyrefly_config(tmp_path)

        result = run_emend_cmd(["types", str(test_file)], check=False)
        assert result.returncode == 0

    def test_types_json_empty_result(self, tmp_path, run_emend_cmd):
        test_file = tmp_path / "empty.py"
        test_file.write_text("")

        write_pyrefly_config(tmp_path)

        result = run_emend_cmd(["types", str(test_file), "--json"], check=False)
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        assert data == []

    def test_types_kind_filter(self, tmp_path, run_emend_cmd):
        test_file = tmp_path / "example.py"
        test_file.write_text(textwrap.dedent("""\
            x: int = 42
            y = x + 1
        """))

        write_pyrefly_config(tmp_path)

        result = run_emend_cmd(
            ["types", str(test_file), "--kind", "definition", "--json"],
            check=False,
        )
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        assert data, "expected at least one definition"
        for entry in data:
            assert entry["kind"] == "definition"


# ---------------------------------------------------------------------------
# Phase 11: Cross-Language Type Oracle — TypeScript type parsing
# ---------------------------------------------------------------------------


class TestParseTypeStringTypeScript:
    """Named TypeScript scenarios preserve the complete normalized structure."""

    @pytest.mark.parametrize(
        "raw, expected",
        [
            pytest.param("string", _named("string"), id="string"),
            pytest.param("number", _named("number"), id="number"),
            pytest.param("boolean", _named("boolean"), id="boolean"),
            pytest.param("void", _named("void"), id="void"),
            pytest.param("string[]", _parameterized("Array", _named("string")), id="array-shorthand"),
            pytest.param("number[][]", _parameterized("Array", _parameterized("Array", _named("number"))), id="nested-array"),
            pytest.param("Array<string>", _parameterized("Array", _named("string")), id="angle-generic"),
            pytest.param("Promise<string>", _parameterized("Promise", _named("string")), id="promise"),
            pytest.param("Map<string, number>", _parameterized("Map", _named("string"), _named("number")), id="map"),
            pytest.param("Map<string, Array<number>>", _parameterized("Map", _named("string"), _parameterized("Array", _named("number"))), id="nested-generics"),
            pytest.param("string | null", _union(_named("string"), _named("null")), id="nullable-union"),
            pytest.param("(a: string, b: number) => boolean", _callable((_named("string"), _named("number")), _named("boolean")), id="arrow"),
            pytest.param("(x: string) => void", _callable((_named("string"),), _named("void")), id="void-arrow"),
            pytest.param("Promise<string>[]", _parameterized("Array", _parameterized("Promise", _named("string"))), id="generic-array"),
        ],
    )
    def test_normalized_descriptor(self, raw, expected):
        assert _type_shape(parse_type_string(raw)) == expected


class TestParseTypeStringRust:
    """Named Rust scenarios preserve the complete normalized structure."""

    @pytest.mark.parametrize(
        "raw, expected",
        [
            pytest.param("i32", _named("i32"), id="i32"),
            pytest.param("String", _named("String"), id="string"),
            pytest.param("bool", _named("bool"), id="bool"),
            pytest.param("&str", _parameterized("&", _named("str")), id="reference"),
            pytest.param("&mut String", _parameterized("&", _named("String")), id="mutable-reference"),
            pytest.param("&'a str", _parameterized("&", _named("str")), id="lifetime-reference"),
            pytest.param("Vec<String>", _parameterized("Vec", _named("String")), id="vec"),
            pytest.param("Option<i32>", _parameterized("Option", _named("i32")), id="option"),
            pytest.param("Result<String, Error>", _parameterized("Result", _named("String"), _named("Error")), id="result"),
            pytest.param("Box<dyn Display>", _parameterized("Box", _named("dyn Display")), id="dyn"),
            pytest.param("Vec<Option<String>>", _parameterized("Vec", _parameterized("Option", _named("String"))), id="nested"),
            pytest.param("&Vec<String>", _parameterized("&", _parameterized("Vec", _named("String"))), id="reference-to-generic"),
            pytest.param("(i32, i32) -> i32", _callable((_named("i32"), _named("i32")), _named("i32")), id="callable"),
        ],
    )
    def test_normalized_descriptor(self, raw, expected):
        assert _type_shape(parse_type_string(raw)) == expected


class TestParseRustFnSignature:
    """Tests for _parse_rust_fn_signature()."""

    def test_simple_fn(self):
        result = _parse_rust_fn_signature("fn add(a: i32, b: i32) -> i32")
        assert result == "(i32, i32) -> i32"

    def test_fn_no_params(self):
        result = _parse_rust_fn_signature("fn foo() -> String")
        assert result == "() -> String"

    def test_fn_with_self(self):
        result = _parse_rust_fn_signature("fn name(&self) -> &str")
        assert result == "() -> &str"

    def test_fn_no_return(self):
        result = _parse_rust_fn_signature("fn run(x: i32)")
        assert result == "(i32) -> ()"

    def test_fn_generic_params(self):
        result = _parse_rust_fn_signature("fn get(key: &str) -> Option<String>")
        assert result == "(&str) -> Option<String>"


class TestParseCallableArrow:
    """Tests for _parse_callable_arrow()."""

    def test_simple_arrow(self):
        td = _parse_callable_arrow("(x: string) => boolean")
        assert td.kind == "callable"
        assert len(td.params) == 1
        assert td.params[0].name == "string"
        assert td.return_type.name == "boolean"

    def test_multi_param_arrow(self):
        td = _parse_callable_arrow("(a: string, b: number) => void")
        assert td.kind == "callable"
        assert len(td.params) == 2
        assert td.return_type.name == "void"

    def test_no_params_arrow(self):
        td = _parse_callable_arrow("() => string")
        assert td.kind == "callable"
        assert len(td.params) == 0
        assert td.return_type.name == "string"


class TestTypeDescriptorDisplayCrossLanguage:
    """Tests for display() with cross-language types."""

    def test_display_reference(self):
        td = parse_type_string("&str")
        assert td.display() == "&str"

    def test_display_reference_roundtrip(self):
        td = parse_type_string("&str")
        td2 = parse_type_string(td.display())
        assert td == td2

    def test_display_angle_bracket_as_square(self):
        td = parse_type_string("Vec<String>")
        assert td.display() == "Vec[String]"

    def test_display_array_shorthand(self):
        td = parse_type_string("string[]")
        assert td.display() == "Array[string]"


class TestTypeDescriptorMatchesCrossLanguage:
    """Tests for cross-language type matching."""

    def test_ts_string_matches_string(self):
        actual = parse_type_string("string")
        constraint = parse_type_string("string")
        assert actual.matches(constraint)

    def test_rust_i32_matches_i32(self):
        actual = parse_type_string("i32")
        constraint = parse_type_string("i32")
        assert actual.matches(constraint)

    def test_ts_array_matches_array(self):
        actual = parse_type_string("string[]")
        constraint = parse_type_string("Array[string]")
        assert actual.matches(constraint)

    def test_ts_angle_bracket_matches_square(self):
        """Vec<String> from Rust matches Vec[String] from pattern."""
        actual = parse_type_string("Vec<String>")
        constraint = parse_type_string("Vec[String]")
        assert actual.matches(constraint)

    def test_rust_ref_matches_ref(self):
        actual = parse_type_string("&str")
        constraint = parse_type_string("&str")
        assert actual.matches(constraint)

    def test_rust_ref_does_not_match_bare(self):
        actual = parse_type_string("&str")
        constraint = parse_type_string("str")
        assert not actual.matches(constraint)

    def test_generic_base_name_match(self):
        """Vec<String> matches bare 'Vec' constraint."""
        actual = parse_type_string("Vec<String>")
        constraint = parse_type_string("Vec")
        assert actual.matches(constraint)


# ---------------------------------------------------------------------------
# Phase 11: detect_type_engine with file_path and TS/Rust signals
# ---------------------------------------------------------------------------


class TestDetectTypeEngineCrossLanguage:
    """Tests for detect_type_engine with TypeScript and Rust projects."""

    @pytest.mark.parametrize(
        "filename, expected",
        [
            pytest.param("app.ts", "typescript", id="typescript"),
            pytest.param("App.tsx", "typescript", id="tsx"),
            pytest.param("index.js", "typescript", id="javascript"),
            pytest.param("lib.rs", "rust-analyzer", id="rust"),
        ],
    )
    def test_file_extension_selects_engine(self, tmp_path, filename, expected):
        source = tmp_path / filename
        source.write_text("")
        assert detect_type_engine(tmp_path, file_path=source) == expected

    @pytest.mark.parametrize(
        "filename, content, expected",
        [
            pytest.param("tsconfig.json", "{}", "typescript", id="typescript"),
            pytest.param("Cargo.toml", "[package]\nname = 'test'\n", "rust-analyzer", id="rust"),
        ],
    )
    def test_project_marker_selects_engine(self, tmp_path, filename, content, expected):
        (tmp_path / filename).write_text(content)
        assert detect_type_engine(tmp_path) == expected

    def test_file_ext_overrides_project_config(self, tmp_path):
        """A .rs file in a TypeScript project still returns rust-analyzer."""
        (tmp_path / "tsconfig.json").write_text("{}")
        rs_file = tmp_path / "build.rs"
        rs_file.write_text("")
        assert detect_type_engine(tmp_path, file_path=rs_file) == "rust-analyzer"

    def test_py_file_falls_through(self, tmp_path):
        """A .py file does NOT match TS/Rust, falls through to Python detection."""
        py_file = tmp_path / "app.py"
        py_file.write_text("")
        (tmp_path / "pyrefly.toml").write_text("")
        assert detect_type_engine(tmp_path, file_path=py_file) == "pyrefly"


# ---------------------------------------------------------------------------
# Phase 11: create_type_oracle cross-language factory
# ---------------------------------------------------------------------------


class TestCreateTypeOracleCrossLanguage:
    """Tests for create_type_oracle with TypeScript and Rust engines."""

    @pytest.mark.parametrize(
        "engine, adapter",
        [
            pytest.param("typescript", TypeScriptAdapter, id="typescript"),
            pytest.param("rust-analyzer", RustAnalyzerAdapter, id="rust"),
        ],
    )
    def test_explicit_engine(self, tmp_path, engine, adapter):
        assert isinstance(create_type_oracle(engine=engine, project_root=tmp_path), adapter)

    @pytest.mark.parametrize(
        "filename, adapter",
        [
            pytest.param("app.ts", TypeScriptAdapter, id="typescript"),
            pytest.param("lib.rs", RustAnalyzerAdapter, id="rust"),
        ],
    )
    def test_auto_detects_language(self, tmp_path, filename, adapter):
        source = tmp_path / filename
        source.write_text("")
        oracle = create_type_oracle(engine="auto", project_root=tmp_path, file_path=source)
        assert isinstance(oracle, adapter)


# ---------------------------------------------------------------------------
# Phase 11: TypeScriptAdapter integration (requires node + typescript)
# ---------------------------------------------------------------------------

_has_node = shutil.which("node") is not None


@pytest.mark.skipif(not _has_node, reason="node not available")
class TestTypeScriptAdapterIntegration:
    """Integration tests for TypeScriptAdapter (requires node + typescript)."""

    @pytest.fixture(autouse=True)
    def require_typescript(self):
        result = subprocess.run(["node", "-p", "require.resolve('typescript/package.json')"], capture_output=True, text=True)
        if result.returncode:
            pytest.skip("TypeScript dependency is not installed")
        return Path(result.stdout.strip()).parent

    @pytest.mark.parametrize("config,diagnostic", [
        ('{"compilerOptions": {"unknownOption": true}}', "Unknown compiler option"),
        ('{"compilerOptions":', "expected"),
    ])
    def test_invalid_configuration_is_failed_and_retryable(self, tmp_path, config, diagnostic):
        target = tmp_path / "sample.ts"
        target.write_text("const value: string = 'hello';\n")
        config_path = tmp_path / "tsconfig.json"
        config_path.write_text(config)
        adapter = TypeScriptAdapter(db_path=None)
        failed = adapter.infer_file(target, project_root=tmp_path)
        assert not failed.complete and diagnostic in failed.error
        assert len(adapter._cache) == 0
        config_path.write_text("{}")
        recovered = adapter.infer_file(target, project_root=tmp_path)
        assert recovered.complete and recovered.types_for_name("value")

    def test_requested_source_not_loaded_is_failed_inference(self, tmp_path):
        target = tmp_path / "sample.txt"
        target.write_text("const value = 'hello';\n")
        adapter = TypeScriptAdapter(db_path=None)
        result = adapter.infer_file(target, project_root=tmp_path)
        assert not result.complete and "could not load" in result.error
        assert len(adapter._cache) == 0

    def test_simple_variable(self, tmp_path, monkeypatch, require_typescript):
        modules = tmp_path / "node_modules"
        modules.mkdir()
        (modules / "typescript").symlink_to(require_typescript, target_is_directory=True)
        monkeypatch.delenv("NODE_PATH", raising=False)
        ts_file = tmp_path / "test.ts"
        prefix = "/* 😀 */ const "
        ts_file.write_text(prefix + "café: string = 'hello';\n")
        adapter = TypeScriptAdapter(db_path=None)
        ft = adapter.infer_file(ts_file, project_root=tmp_path)
        assert ft.complete
        binding = ft.type_at(1, len(prefix.encode()) + 1)
        assert binding is not None and binding.name == "café"
        assert binding.col_end == len((prefix + "café").encode()) + 1
        assert "string" in binding.raw_type
        from emend.transform import find_pattern
        assert [m.node_text for m in find_pattern("$X:type[string]", str(ts_file), type_oracle=adapter)] == ["café"]

    def test_function_types(self, tmp_path):
        ts_file = tmp_path / "test.ts"
        ts_file.write_text(textwrap.dedent("""\
            function add(a: number, b: number): number {
                return a + b;
            }
            const result = add(1, 2);
        """))
        adapter = TypeScriptAdapter(db_path=None)
        ft = adapter.infer_file(ts_file, project_root=tmp_path)
        assert ft.complete
        names = {b.name for b in ft.bindings}
        assert "add" in names or "result" in names

    def test_generic_type(self, tmp_path):
        ts_file = tmp_path / "test.ts"
        ts_file.write_text("const items: Array<string> = ['a', 'b'];\n")
        adapter = TypeScriptAdapter(db_path=None)
        ft = adapter.infer_file(ts_file, project_root=tmp_path)
        assert ft.complete
        items = ft.types_for_name("items")
        assert items
        assert "string" in items[0].raw_type


# ---------------------------------------------------------------------------
# Phase 11: RustAnalyzerAdapter integration (requires rust-analyzer)
# ---------------------------------------------------------------------------

_has_rust_analyzer = shutil.which("rust-analyzer") is not None


@pytest.mark.skipif(not _has_rust_analyzer, reason="rust-analyzer not available")
class TestRustAnalyzerAdapterIntegration:
    """Integration tests for RustAnalyzerAdapter (requires rust-analyzer)."""

    def test_simple_variable(self, tmp_path):
        # rustup may expose a shim even when the component is absent.
        if subprocess.run(["rust-analyzer", "--version"], capture_output=True).returncode:
            pytest.skip("rust-analyzer component not installed")
        # Create minimal Cargo project structure
        (tmp_path / "Cargo.toml").write_text(textwrap.dedent("""\
            [package]
            name = "test-project"
            version = "0.1.0"
            edition = "2021"
        """))
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        rs_file = src_dir / "main.rs"
        rs_file.write_text("fn main() { let x: i32 = 42; }\n")

        adapter = RustAnalyzerAdapter(db_path=None)
        ft = adapter.infer_file(rs_file, project_root=tmp_path)
        assert isinstance(ft, FileTypes)
        x_types = ft.types_for_name("x")
        assert x_types
        assert "i32" in x_types[0].raw_type


# ---------------------------------------------------------------------------
# Phase 11: _split_balanced with angle brackets and braces
# ---------------------------------------------------------------------------


class TestSplitBalancedCrossLanguage:
    """Tests for _split_balanced with <> and {} nesting."""

    def test_angle_brackets_prevent_split(self):
        result = _split_params("string, Array<number>")
        assert result == ["string", "Array<number>"]

    def test_nested_angle_brackets(self):
        result = _split_params("string, Map<string, Array<number>>")
        assert result == ["string", "Map<string, Array<number>>"]

    def test_braces_prevent_split(self):
        result = _split_params("{ name: string, age: number }, boolean")
        assert result == ["{ name: string, age: number }", "boolean"]

    def test_arrow_in_angle_brackets(self):
        """The > in => should not close an angle bracket context."""
        result = _split_params("(x: T) => U, number")
        assert result == ["(x: T) => U", "number"]

    def test_union_respects_angle_brackets(self):
        result = _split_union("Promise<string> | null")
        assert result == ["Promise<string>", "null"]
