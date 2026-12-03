"""Tests for ``emend index`` cache-hit behavior.

Verifies that a second call to ``warm_caches`` on an unchanged project
skips all files (cache hits) instead of re-parsing them.

Also tests symbol/reference rows, file manifests, and staleness detection.
"""
import shutil
import sqlite3
from pathlib import Path

import pytest


SOURCE = "def hello():\n    return 42\n"


def test_warm_skip_revalidates_module_context_after_parent_cache_probe(tmp_path, monkeypatch):
    from emend import cache_codec
    from emend.analysis_store import AnalysisStore
    from emend.transform.index import warm_caches

    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'context'\n")
    (tmp_path / "app").mkdir()
    (tmp_path / "app/hello.py").write_text(SOURCE)
    warm_caches(str(tmp_path), type_engine="none", jobs=1)
    prepare = AnalysisStore.prepare_index_facts

    def change_context(store, *args, **kwargs):
        (tmp_path / "setup.cfg").write_text("[options]\npackage_dir =\n    = app\n")
        return prepare(store, *args, **kwargs)

    monkeypatch.setattr(AnalysisStore, "prepare_index_facts", change_context)
    warm_caches(str(tmp_path), type_engine="none", jobs=1)
    with sqlite3.connect(tmp_path / ".emend/cache/parse.db") as conn:
        payload = conn.execute("SELECT names FROM qn_index").fetchone()[0]
        assert cache_codec.decode(payload) == ["hello.hello"]


def test_source_root_change_refreshes_editor_projection_without_content_edits(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from emend import cache_codec, emend_core
    from emend.transform import index
    from emend.transform.index import warm_caches, _ensure_index_fresh

    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'context'\n")
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "hello.py").write_text(SOURCE)
    warm_caches(str(tmp_path), type_engine="none", jobs=1)
    batches = Mock(wraps=index._index_batch)
    monkeypatch.setattr(index, "_index_batch", batches)
    symbols = Mock(wraps=emend_core.collect_symbols_from_str)
    monkeypatch.setattr(emend_core, "collect_symbols_from_str", symbols)
    with sqlite3.connect(tmp_path / ".emend/cache/parse.db") as conn:
        def names():
            return set(cache_codec.decode(conn.execute("SELECT names FROM qn_index").fetchone()[0]))

        assert names() == {"app.hello.hello"}
        config = tmp_path / "setup.cfg"
        for payload, expected in [("[options]\npackage_dir =\n    = app\n", "hello.hello"), ("", "app.hello.hello")]:
            config.write_text(payload)
            assert _ensure_index_fresh(str(tmp_path))
            assert names() == {expected}
            count = batches.call_count
            assert _ensure_index_fresh(str(tmp_path))
            assert batches.call_count == count
    assert batches.call_count == 2
    # The cold build took its symbols from the fact pass, so the first refresh
    # parses the file for them; the second finds that projection stored.
    assert symbols.call_count == 1


@pytest.mark.parametrize("failure", [None, "extraction", "writer"])
def test_native_facts_stream_from_initial_index_without_reloading(tmp_path, monkeypatch, failure):
    from contextlib import closing
    from threading import Event
    from emend import analysis_extraction, analysis_linking
    from emend.analysis_store import AnalysisStore
    from emend.fact_graph import FactGraph
    from emend.transform import warm_caches

    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'pipeline-test'\n")
    store = AnalysisStore.open(tmp_path)
    previous = store.query_facts()
    (tmp_path / "a.py").write_text("def target():\n    return 1\n")
    (tmp_path / "b.py").write_text("from a import target\ndef caller():\n    return target()\n")
    if failure == "writer":
        for index in range(20):
            (tmp_path / f"c{index}.py").write_text(SOURCE)
    persisted, fresh = Event(), {}
    extract = analysis_extraction._extract_file_facts
    link = analysis_linking.link_extracted_files
    replace = FactGraph.replace_extracted

    def checked_extract(revision, *args):
        if Path(revision.file_path).name == "b.py":
            assert persisted.wait(10), "facts waited for all extraction to finish"
            if failure == "extraction":
                raise ValueError("extraction failed")
        fresh[revision.file_path] = file = extract(revision, *args)
        return file

    def checked_link(files, catalog):
        files = list(files)
        assert all(file is fresh[file.revision.file_path] for file in files)
        return link(files, catalog)

    def checked_replace(graph, files, **kwargs):
        replace(graph, files, **kwargs)
        if files:
            persisted.set()
            if failure == "writer":
                raise ValueError("writer failed")

    monkeypatch.setattr(analysis_extraction, "_extract_file_facts", checked_extract)
    monkeypatch.setattr(analysis_linking, "link_extracted_files", checked_link)
    monkeypatch.setattr(FactGraph, "replace_extracted", checked_replace)
    if failure:
        with pytest.raises(ValueError, match=f"{failure} failed"):
            warm_caches(str(tmp_path), jobs=2, type_engine="none")
        assert store._disk_graph is previous
        with closing(FactGraph(db_path=str(store.facts_path))) as published:
            assert published.published_snapshot(tmp_path).snapshot_id == previous.snapshot.snapshot_id
    else:
        assert warm_caches(str(tmp_path), jobs=2, type_engine="none")["indexed"] == 2
        assert store.query_facts().refs_datalog("a.target")


def test_index_leaves_duplicates_for_on_demand_analysis(tmp_path, monkeypatch):
    from emend.duplicate import query_duplicates
    from emend.transform import _cache_db_dir, warm_caches

    body = "    total = 0\n    for item in items:\n        total += item * item\n    return total\n"
    (tmp_path / "a.py").write_text("def first(items):\n" + body)
    (tmp_path / "b.py").write_text("def second(items):\n" + body)
    warmed = []
    monkeypatch.setattr("emend.transform.index._compute_duplicate_payloads",
                        lambda *args, **kwargs: warmed.append(True))

    warm_caches(str(tmp_path), jobs=1, type_engine="none")
    assert not warmed, "Index must not compute duplicate payloads"
    assert query_duplicates(str(tmp_path), mode="exact", min_lines=3)
    with sqlite3.connect(_cache_db_dir(str(tmp_path)) / "parse.db") as conn:
        assert conn.execute("SELECT count(*) FROM dup_cache").fetchone() == (0,)


def test_index_writes_completed_file_before_deriving_next(tmp_path, monkeypatch):
    from emend import analysis_store
    from emend.transform import _index_batch
    from emend.transform import index

    db_path = tmp_path / "parse.db"
    files = [(str(tmp_path / name), SOURCE) for name in ("a.py", "b.py")]
    connections = []
    write = index._write_index_rows
    def checked_write(conn, *rows):
        connections.append(conn)
        return write(conn, *rows)
    monkeypatch.setattr(index, "_write_index_rows", checked_write)
    collect = analysis_store.collect_symbol_info
    def checked_collect(path, source):
        if path.name == "b.py":
            with sqlite3.connect(db_path) as conn:
                assert conn.execute("SELECT file_path FROM qn_index").fetchall() == [(files[0][0],)]
                assert conn.execute("SELECT name FROM symbol_index").fetchall() == [("hello",)]
        return collect(path, source)
    monkeypatch.setattr(analysis_store, "collect_symbol_info", checked_collect)
    counts = _index_batch((str(db_path), str(tmp_path), files))
    assert counts[:4] == (2, 2, 0, 2)
    assert len(connections) == 2 and connections[0] is connections[1]
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT file_path FROM qn_index ORDER BY file_path").fetchall() == [
            (path,) for path, _ in files
        ]


def make_project_dir(tmp_path: Path) -> Path:
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".emend").mkdir()
    return project


def test_index_cli_reports_long_running_phases(monkeypatch, tmp_path):
    """The progress display must not go silent during post-parse phases."""
    from typer.testing import CliRunner
    from emend.cli import app

    (tmp_path / "a.py").write_text(SOURCE)

    def fake_warm_caches(path, *, jobs, callback, type_engine):
        callback("total", "2")
        callback("start", str(tmp_path / "bundle.js"))
        callback("index", str(tmp_path / "bundle.js"))
        callback("index", str(tmp_path / "a.py"))
        callback("phase", "Type analysis (pyrefly)")
        callback("phase", "Full-text search index")
        callback("phase", "Facts database")
        return {"files": 1, "indexed": 1, "qn_cached": 1}

    monkeypatch.setattr("emend.cli_tooling.warm_caches", fake_warm_caches)
    result = CliRunner().invoke(
        app, ["tool", "index", str(tmp_path), "--type-engine", "pyrefly", "-v"]
    )

    assert result.exit_code == 0, result.output
    assert "Starting: " + str(tmp_path / "bundle.js") in result.output
    assert "2/2" in result.output
    for label in (
        "Type analysis (pyrefly)",
        "Full-text search index",
        "Facts database",
    ):
        assert label in result.output


def test_index_progress_covers_all_fact_files(tmp_path, monkeypatch):
    from threading import Event
    from emend import analysis_extraction
    from emend.transform import warm_caches

    sources = {"a.py": SOURCE, "b.js": "function example() { return 1; }", "c.py": SOURCE}
    for name, source in sources.items():
        (tmp_path / name).write_text(source)
    (tmp_path / "static").mkdir()
    (tmp_path / "static" / "bundle.js").write_text(sources["b.js"])
    events = []
    replenished = Event()
    progressed = []
    extract = analysis_extraction._extract_file_facts

    def checked_extract(revision, *args):
        assert ("start", revision.file_path) in events
        if Path(revision.file_path).name == "a.py":
            progressed.append(replenished.wait(3))
        elif Path(revision.file_path).name == "c.py":
            replenished.set()
        return extract(revision, *args)

    monkeypatch.setattr(analysis_extraction, "_extract_file_facts", checked_extract)
    warm_caches(str(tmp_path), jobs=2, type_engine="none",
                callback=lambda *event: events.append(event))
    assert progressed == [True], "a slow first file must not stall other workers"
    assert ("total", "3") in events
    for phase in ("start", "index"):
        assert {Path(path).name for kind, path in events if kind == phase} == sources.keys()


def test_index_cli_defaults_to_pyrefly(monkeypatch, tmp_path):
    """Repository config must not override the index command's default engine."""
    from typer.testing import CliRunner
    from emend.cli import app

    (tmp_path / "a.py").write_text(SOURCE)
    (tmp_path / "pyrightconfig.json").write_text("{}")
    selected = []

    def fake_warm_caches(path, *, jobs, callback, type_engine):
        selected.append(type_engine)
        return {"files": 1, "indexed": 1, "qn_cached": 1}

    monkeypatch.setattr("emend.cli_tooling.warm_caches", fake_warm_caches)
    result = CliRunner().invoke(app, ["tool", "index", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert selected == ["pyrefly"]


def _db_row_count(db_path: Path, table: str) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    except Exception:
        return 0
    finally:
        conn.close()


def test_cache_migration_preserves_editor_rows_and_freshness(tmp_path):
    from emend.transform.cache import _initialize_cache_connection

    with sqlite3.connect(tmp_path / "parse.db") as conn:
        conn.executescript("""
            CREATE TABLE symbol_index (
                content_hash BLOB NOT NULL, file_path TEXT NOT NULL,
                name TEXT, qualified_name TEXT, module_qn TEXT, kind TEXT,
                line INTEGER, end_line INTEGER, depth INTEGER, parent TEXT,
                bases TEXT, signature TEXT, returns TEXT, decorators TEXT,
                is_entry_point INTEGER DEFAULT 0, is_exported INTEGER DEFAULT 0,
                has_noqa INTEGER DEFAULT 0);
            CREATE INDEX idx_sym_hash ON symbol_index(content_hash);
            INSERT INTO symbol_index (rowid, content_hash, file_path, name)
                VALUES (42, x'12', 'a.py', 'hello');
            CREATE VIRTUAL TABLE symbol_fts USING fts5(name);
            INSERT INTO symbol_fts (rowid, name) VALUES (42, 'hello');
            CREATE TABLE reference_index (
                content_hash BLOB NOT NULL, target_qn TEXT, file_path TEXT,
                line INTEGER, col INTEGER, ref_kind TEXT);
            CREATE INDEX idx_ref_hash ON reference_index(content_hash);
            INSERT INTO reference_index VALUES (x'12', 'a.hello', 'b.py', 3, 4, 'call');
            CREATE TABLE venv_files (
                path TEXT PRIMARY KEY, device INTEGER, inode INTEGER,
                size INTEGER, mtime_ns INTEGER, ctime_ns INTEGER, content_hash BLOB NOT NULL);
            INSERT INTO venv_files VALUES ('lib.py', 1, 2, 3, 4, 5, x'78');
            CREATE TABLE file_manifest (
                worktree_id TEXT, path TEXT, mtime_ns INTEGER, size INTEGER,
                content_hash BLOB, indexed_at REAL, scope_hash BLOB,
                PRIMARY KEY (worktree_id, path));
            INSERT INTO file_manifest VALUES ('project', 'a.py', 1, 2, x'34', 3, x'56');
            CREATE TABLE import_graph (file_path TEXT, imported_module TEXT, content_hash BLOB, PRIMARY KEY(file_path, imported_module));
            CREATE TABLE dsl_symbols (name TEXT, host_file TEXT, content_hash BLOB);
            CREATE TABLE dsl_links (target_qn TEXT, content_hash BLOB);
        """)
        _initialize_cache_connection(conn)
        _initialize_cache_connection(conn)
        assert conn.execute("SELECT rowid, file_path, name FROM symbol_index").fetchall() == [
            (42, "a.py", "hello")
        ]
        assert conn.execute("SELECT * FROM file_manifest").fetchall() == [
            ("project", "a.py", b"\x34", b"\x56")
        ]
        assert conn.execute(
            "SELECT s.name FROM symbol_fts f JOIN symbol_index s ON f.rowid = s.rowid "
            "WHERE symbol_fts MATCH 'hello'"
        ).fetchall() == [("hello",)]
        assert conn.execute("SELECT * FROM venv_files").fetchall() == [
            ("lib.py", 1, 2, 3, 4, 5)
        ]
        conn.execute("INSERT INTO venv_files VALUES ('other.py', 6, 7, 8, 9, 10)")
        # Reduced-schema writes must work on upgraded caches too.
        conn.execute("INSERT INTO symbol_index (file_path, name) VALUES ('b.py', 'world')")
        assert conn.execute("SELECT rowid FROM symbol_index WHERE name='world'").fetchone() == (43,)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        # References are read from the fact graph: the old table is dropped.
        assert not tables & {"import_graph", "dsl_symbols", "dsl_links", "reference_index"}


def test_cache_migration_copy_failure_preserves_rows_and_outer_transaction(tmp_path):
    from emend.transform.cache import _drop_cache_columns

    with sqlite3.connect(tmp_path / "parse.db") as conn:
        conn.executescript("""
            CREATE TABLE file_manifest (
                worktree_id TEXT NOT NULL DEFAULT '', path TEXT NOT NULL,
                content_hash BLOB NOT NULL, scope_hash BLOB, mtime_ns INTEGER,
                PRIMARY KEY (worktree_id, path));
            INSERT INTO file_manifest (rowid, path, content_hash, mtime_ns)
                VALUES (19, 'a.py', x'12', 34);
            CREATE TABLE index_meta (key TEXT PRIMARY KEY, value TEXT);
        """)
        conn.execute("INSERT INTO index_meta VALUES ('pending', 'outer transaction')")

        def deny_data_insert(action, table, *args):
            return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_INSERT and table != "sqlite_master" else sqlite3.SQLITE_OK

        conn.set_authorizer(deny_data_insert)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            _drop_cache_columns(conn, "file_manifest", {"mtime_ns"})
        conn.set_authorizer(None)
        assert conn.in_transaction
        assert conn.execute("SELECT rowid, * FROM file_manifest").fetchall() == [
            (19, "", "a.py", b"\x12", None, 34)
        ]
        assert conn.execute("SELECT value FROM index_meta").fetchone() == ("outer transaction",)

        _drop_cache_columns(conn, "file_manifest", {"mtime_ns"})
        conn.execute("INSERT INTO file_manifest (path, content_hash) VALUES ('b.py', x'56')")
        assert conn.execute("SELECT rowid, worktree_id FROM file_manifest WHERE path='b.py'").fetchone() == (20, "")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO file_manifest (path, content_hash) VALUES ('a.py', x'78')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO file_manifest (path) VALUES ('c.py')")


class TestIndexBatchCacheHit:
    """Unit tests for _index_batch cache-hit fast path."""

    @pytest.mark.parametrize("legacy_schema", [False, True])
    def test_cold_then_warm_cache_preserves_rows(self, tmp_path, legacy_schema):
        import hashlib
        from emend.transform import _index_batch

        db_path = tmp_path / "parse.db"
        if legacy_schema:
            with sqlite3.connect(db_path) as conn:
                conn.execute("CREATE TABLE qn_index (hash BLOB PRIMARY KEY, qnames BLOB)")
        args = (str(db_path), str(tmp_path),
                [(str(tmp_path / "a.py"), SOURCE)])
        assert _index_batch(args)[:4] == (1, 1, 0, 1)
        assert _db_row_count(db_path, "qn_index") == 1
        assert _index_batch(args) == (0, 0, 1, 0)
        assert _db_row_count(db_path, "qn_index") == 1
        with sqlite3.connect(db_path) as conn:
            content_hash = hashlib.md5(SOURCE.encode(), usedforsecurity=False).digest()
            assert conn.execute("SELECT name FROM symbol_index").fetchall() == [("hello",)]
            assert conn.execute("SELECT hash FROM qn_index").fetchone() != (content_hash,)


class TestWarmCachesSkipped:
    """Integration tests for warm_caches skipped-file tracking."""

    def _make_project(self, tmp_path: Path) -> Path:
        proj = make_project_dir(tmp_path)
        (proj / "a.py").write_text(SOURCE)
        (proj / "b.py").write_text("x = 1\n")
        return proj

    def test_cold_then_warm_index_reuses_facts_without_processes(self, tmp_path, monkeypatch):
        from emend.analysis_store import AnalysisStore
        from emend.transform import warm_caches

        def forbidden(*args, **kwargs):
            pytest.fail("unexpected process-pool startup or warm-cache extraction")
        monkeypatch.setattr("concurrent.futures.ProcessPoolExecutor", forbidden)
        project = self._make_project(tmp_path)
        store = AnalysisStore.open(project)
        for expected in ((0, 2, 2), (2, 0, 0)):
            stats = warm_caches(str(project), type_engine=None)
            assert tuple(stats[key] for key in ("skipped", "indexed", "qn_cached")) == expected
            if expected[0] == 0:
                first = store.query_facts()
                monkeypatch.setattr("emend.analysis_extraction._extract_file_facts", forbidden)
            else:
                assert store.query_facts() is first


def test_duplicate_cache_hit_does_not_build_scope_resolver(tmp_path, monkeypatch):
    """Fully cached duplicate payloads should return before project indexing."""
    from emend.transform import _compute_duplicate_payloads
    from emend.transform import index as index_module
    from emend.transform.cache import _init_cache_schema

    source = str(tmp_path / "a.py")
    file_contents = [(source, SOURCE)]
    db_path = tmp_path / "parse.db"
    conn = sqlite3.connect(db_path)
    _init_cache_schema(conn)
    conn.close()

    _compute_duplicate_payloads(str(db_path), str(tmp_path), file_contents)

    class UnexpectedResolver:
        def __init__(self, *args, **kwargs):
            raise AssertionError("scope resolver constructed for a full cache hit")

    monkeypatch.setattr(index_module._rust, "PyScopeResolver", UnexpectedResolver)
    _compute_duplicate_payloads(str(db_path), str(tmp_path), file_contents)


# ---------------------------------------------------------------------------
# Type cache warming
# ---------------------------------------------------------------------------

_HAS_TYPE_ENGINE = bool(
    shutil.which("pyright-langserver") or shutil.which("pyright")
    or shutil.which("pyrefly") or shutil.which("ty")
)


class TestTypeCacheWarming:
    """Verify that warm_caches populates the type_cache table."""

    def _make_project(self, tmp_path: Path) -> Path:
        proj = make_project_dir(tmp_path)
        (proj / "a.py").write_text("def hello(x: int) -> str:\n    return str(x)\n")
        (proj / "b.py").write_text("y: float = 3.14\n")
        return proj

    @pytest.mark.parametrize("failure", [None, "types", "facts"])
    @pytest.mark.parametrize("overlay", [False, True])
    def test_types_overlap_fact_materialization(self, tmp_path, monkeypatch, failure, overlay):
        from threading import Event, get_ident
        from emend import analysis_extraction, type_oracle
        from emend.fact_graph import FactGraph
        from emend.analysis_store import AnalysisStore
        from emend.transform import warm_caches

        proj = self._make_project(tmp_path)
        materializing, written = Event(), Event()
        materialize = FactGraph.replace_extracted
        extract = analysis_extraction._extract_file_facts
        extracted = []

        def checked_extract(*args):
            with sqlite3.connect(AnalysisStore.open(proj).artifact_path, timeout=1) as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS extraction_probe (value INTEGER)")
            extracted.append(args[0].file_path)
            return extract(*args)

        def checked_materialize(*args, **kwargs):
            materializing.set()
            assert written.wait(10), "type cache write blocked by fact indexing"
            if failure == "facts":
                raise RuntimeError("facts failed")
            return materialize(*args, **kwargs)

        class Oracle(type_oracle.TypeOracle):
            def is_available(self):
                return True

            def infer_file(self, path, project_root=None):
                raise AssertionError("expected batch inference")

            def clear_cache(self):
                pass

            def infer_batch(self, paths, project_root, *, inputs=None):
                assert len(self._prepare_file_keys(paths, project_root, inputs)) == 2
                assert materializing.wait(10), "types and facts did not overlap"
                # Real adapters revalidate before caching. This must finish
                # while fact materialization is paused, including fresh edits.
                store = AnalysisStore.open(proj)
                if overlay:
                    store.update_overlay(proj / "b.py", "y: str = 'edited'\n", 1)
                else:
                    (proj / "b.py").write_text("y: str = 'edited'\n")
                current = store.type_file_identities(paths, include_overlays=overlay)
                assert current[str(proj / "a.py")] == inputs[0][str(proj / "a.py")]
                assert current[str(proj / "b.py")] != inputs[0][str(proj / "b.py")]
                captured = store.type_file_inputs(paths, include_overlays=overlay)
                assert captured[0] == current
                assert captured[1][str(proj / "b.py")] == "y: str = 'edited'\n"
                if overlay:
                    assert store.remove_overlay(proj / "b.py", version=1).accepted
                    assert store.type_file_identities(paths, include_overlays=True) == inputs[0]
                # Independent cache writes must succeed during fact indexing.
                with sqlite3.connect(AnalysisStore.open(proj).artifact_path, timeout=1) as conn:
                    conn.execute("CREATE TABLE overlap_probe (value INTEGER)")
                written.set()
                if failure == "types":
                    raise RuntimeError("types failed")
                return dict.fromkeys(paths)

        orig_native_extract = FactGraph.extract_and_replace_files

        def checked_native_extract(self, inventory, changed_files, removed_paths, *, bulk_cold=False):
            if failure == "facts":
                raise RuntimeError("facts failed")
            for item in changed_files:
                extracted.append(item[0])
            return orig_native_extract(
                self, inventory, changed_files, removed_paths, bulk_cold=bulk_cold,
            )

        monkeypatch.setattr(type_oracle, "create_type_oracle", lambda **kw: Oracle())
        monkeypatch.setattr(analysis_extraction, "_extract_file_facts", checked_extract)
        monkeypatch.setattr(FactGraph, "replace_extracted", checked_materialize)
        monkeypatch.setattr(FactGraph, "extract_and_replace_files", checked_native_extract)
        callback_threads = set()
        def run():
            return warm_caches(
                str(proj), jobs=1, type_engine="auto", build_duplicates=False,
                callback=lambda *args: callback_threads.add(get_ident()),
            )

        if failure:
            with pytest.raises(RuntimeError, match=f"{failure} failed"):
                run()
        else:
            assert run()["type_cached"] == 2
        assert callback_threads == {get_ident()}
        assert written.is_set()
        # Facts are parsed when they are stored; an unseen revision is also
        # parsed once when its imports are first needed for a type identity.
        # Cold index: a.py and b.py.  Identity of the edited b.py: b.py.
        expected = ["a.py", "b.py", "b.py"]
        if failure != "facts" and not overlay:
            # The edit reached disk, so its facts are stored afterwards.  A
            # failing fact write stops before any further file is parsed.
            expected += ["b.py"]
        assert sorted(extracted) == sorted(str(proj / name) for name in expected)

    @pytest.mark.parametrize("edit", [None, "source", "config"])
    def test_pyrefly_starts_before_extraction(self, tmp_path, monkeypatch, edit):
        from threading import Event
        from emend import analysis_extraction, type_oracle
        from emend.transform import warm_caches

        proj = self._make_project(tmp_path)
        started = Event()
        oracle = type_oracle.PyreflyAdapter()
        calls = []

        def compute(paths, project_root):
            calls.append(tuple(paths))
            started.set()
            return {str(p): type_oracle.FileTypes(path=str(p)) for p in paths}

        extract = analysis_extraction._extract_file_facts
        def checked_extract(*args):
            assert started.wait(5), "Pyrefly waited for extraction"
            if edit == "source" and len(calls) == 1:
                (proj / "b.py").write_text("y: str = 'changed'\n")
            elif edit == "config" and len(calls) == 1:
                (proj / "pyrefly.toml").write_text('python-version = "3.13"\n')
            return extract(*args)

        monkeypatch.setattr(oracle, "_run_batch", compute)
        monkeypatch.setattr(oracle, "is_available", lambda: True)
        monkeypatch.setattr(type_oracle, "create_type_oracle", lambda **kw: oracle)
        monkeypatch.setattr(analysis_extraction, "_extract_file_facts", checked_extract)
        assert warm_caches(str(proj), jobs=1)["type_cached"] == 2
        assert len(calls) == (2 if edit else 1)
        if not edit:
            assert warm_caches(str(proj), jobs=1)["type_cached"] == 2
            assert len(calls) == 1  # Warm indexing must not speculate past its cache.

    @pytest.mark.skipif(not _HAS_TYPE_ENGINE, reason="no type engine on PATH")
    def test_type_cache_populated(self, tmp_path):
        """warm_caches with auto engine writes rows to the type_cache table."""
        from emend.analysis_store import AnalysisStore
        from emend.transform import warm_caches

        proj = self._make_project(tmp_path)
        stats = warm_caches(str(proj), type_engine="auto")

        assert stats["type_cached"] >= 2
        assert stats["type_engine"] != ""

        db_path = AnalysisStore.open(proj).artifact_path
        assert _db_row_count(db_path, "type_cache") >= 2

    @pytest.mark.skipif(not _HAS_TYPE_ENGINE, reason="no type engine on PATH")
    def test_type_cache_warm_run_uses_disk_cache(self, tmp_path):
        """Second warm_caches call reads types from disk, not the engine."""
        from emend.analysis_store import AnalysisStore
        from emend.transform import warm_caches

        proj = self._make_project(tmp_path)
        warm_caches(str(proj), type_engine="auto")

        db_path = AnalysisStore.open(proj).artifact_path
        rows_after_cold = _db_row_count(db_path, "type_cache")
        assert rows_after_cold >= 2

        # Second run — type_cache rows should not grow.
        warm_caches(str(proj), type_engine="auto")
        rows_after_warm = _db_row_count(db_path, "type_cache")
        assert rows_after_warm == rows_after_cold

    def test_type_engine_none_skips_type_cache(self, tmp_path):
        """type_engine=None skips type indexing entirely."""
        from emend.transform import warm_caches

        proj = self._make_project(tmp_path)
        stats = warm_caches(str(proj), type_engine=None)

        assert stats["type_cached"] == 0
        assert stats["type_engine"] == ""


# ---------------------------------------------------------------------------
# Error caching — files that fail type inference should be cached so they
# are not re-computed on every run.
# ---------------------------------------------------------------------------


class TestErrorFileCaching:
    """Verify that files causing errors during infer_file are cached."""

    def test_base_infer_batch_caches_on_error(self, tmp_path):
        """Base class infer_batch returns empty FileTypes for files that raise."""
        from unittest.mock import patch
        from emend.type_oracle import FileTypes, _FileTypeCache, TypeOracle

        # Create a concrete adapter with a real cache to test the base class
        # infer_batch fallback.
        class _StubAdapter(TypeOracle):
            def __init__(self):
                self._cache = _FileTypeCache(max_entries=16)

            def infer_file(self, path, project_root=None):
                raise RuntimeError("simulated parse failure")

            def type_at(self, path, line, col, project_root=None):
                return None

            def clear_cache(self):
                self._cache.clear()

            def is_available(self):
                return True

        adapter = _StubAdapter()
        py = tmp_path / "bad.py"
        py.write_text("this is not valid: python [\n")

        results = adapter.infer_batch([py])
        key = str(py.resolve())
        assert key in results
        assert isinstance(results[key], FileTypes)
        assert results[key].bindings == []

    @pytest.mark.parametrize("engine", ["pyright", "ty"])
    def test_lsp_decoding_errors_are_not_cached(self, tmp_path, engine):
        from emend.type_oracle import create_type_oracle, _file_cache_key
        adapter = create_type_oracle(engine, tmp_path)
        py = tmp_path / "bad.py"
        py.write_bytes(b"x = 1\n\xff\xfe invalid utf8\n")
        content_hash = _file_cache_key(py)
        ft = adapter.infer_file(py)
        assert not ft.complete and ft.bindings == []
        assert adapter._cache.get(content_hash) is None


# ---------------------------------------------------------------------------
# Index tables: symbol_index and the import query
# ---------------------------------------------------------------------------


class TestSymbolIndex:
    """Tests for the symbol_index table population and querying."""

    def test_symbol_index_populated(self, tmp_path):
        """Indexing populates the symbol_index table."""
        from emend.transform import _index_batch

        db_path = tmp_path / "parse.db"
        source = "def process_request(x: int) -> str:\n    return str(x)\n\nclass MyClass:\n    pass\n"
        batch = [(str(tmp_path / "mod.py"), source)]
        _index_batch((str(db_path), str(tmp_path), batch))

        count = _db_row_count(db_path, "symbol_index")
        assert count >= 2  # at least process_request + MyClass

        # Check symbol details
        conn = sqlite3.connect(str(db_path))
        rows = conn.execute(
            "SELECT name, kind, line FROM symbol_index ORDER BY line"
        ).fetchall()
        conn.close()

        names = [r[0] for r in rows]
        assert "process_request" in names
        assert "MyClass" in names

    def test_symbol_index_has_signature(self, tmp_path):
        """Symbol index stores function signatures."""
        from emend.transform import _index_batch

        db_path = tmp_path / "parse.db"
        source = "def greet(name: str, loud: bool = False) -> str:\n    pass\n"
        batch = [(str(tmp_path / "mod.py"), source)]
        _index_batch((str(db_path), str(tmp_path), batch))

        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT signature, returns FROM symbol_index WHERE name = 'greet'"
        ).fetchone()
        conn.close()

        assert row is not None
        assert "name" in row[0]
        assert row[1] == "str"

    def test_completion_query_preserves_symbol_metadata(self, tmp_path):
        from emend.transform import query_symbol_index

        project = make_project_dir(tmp_path)
        source = project / "mod.py"
        source.write_text(
            "@decorator\n"
            "def greet(name: str) -> str:\n    return name\n\n"
            "class Greeter:\n"
            "    def greet(self, name: str) -> str:\n        return name\n"
        )

        results = query_symbol_index(str(project), name_pattern="greet")
        assert results is not None
        assert [
            (
                result["qualified_name"], result["depth"],
                result["signature"], result["returns"], result["decorators"],
            )
            for result in results
        ] == [
            ("greet", 1, "def greet(name: str) -> str", "str", ["decorator"]),
            (
                "Greeter.greet", 2,
                "def greet(self, name: str) -> str", "str", [],
            ),
        ]
        source.write_text("def welcome(name: str) -> str:\n    return name\n")
        assert query_symbol_index(str(project), name_pattern="greet") == []
        assert query_symbol_index(str(project), name_pattern="welcome")[0][
            "signature"
        ] == "def welcome(name: str) -> str"

    def test_symbol_index_kind_query(self, tmp_path):
        """Can query symbol_index by kind."""
        from emend.transform import _index_batch

        db_path = tmp_path / "parse.db"
        source = "def foo(): pass\nclass Bar: pass\ndef baz(): pass\n"
        batch = [(str(tmp_path / "mod.py"), source)]
        _index_batch((str(db_path), str(tmp_path), batch))

        conn = sqlite3.connect(str(db_path))
        funcs = conn.execute(
            "SELECT name FROM symbol_index WHERE kind = 'function'"
        ).fetchall()
        classes = conn.execute(
            "SELECT name FROM symbol_index WHERE kind = 'class'"
        ).fetchall()
        conn.close()

        assert len(funcs) == 2
        assert len(classes) == 1

    def test_symbol_index_prefix_query(self, tmp_path):
        """Can query symbols by name prefix (typeahead)."""
        from emend.transform import _index_batch

        db_path = tmp_path / "parse.db"
        source = (
            "def process_data(): pass\n"
            "def process_request(): pass\n"
            "def handle_error(): pass\n"
        )
        batch = [(str(tmp_path / "mod.py"), source)]
        _index_batch((str(db_path), str(tmp_path), batch))

        conn = sqlite3.connect(str(db_path))
        results = conn.execute(
            "SELECT name FROM symbol_index WHERE name LIKE 'process%'"
        ).fetchall()
        conn.close()

        assert len(results) == 2
        names = {r[0] for r in results}
        assert names == {"process_data", "process_request"}


def test_import_query_uses_canonical_facts(tmp_path):
    from emend.transform import warm_caches, query_import_graph

    project = make_project_dir(tmp_path)
    path = project / "imports.py"
    path.write_text("import os\nfrom pathlib import Path\nimport os\n")
    warm_caches(str(project), type_engine="none")
    assert query_import_graph(str(project), "os") == [str(path)]
    path.write_text("import json\n")
    warm_caches(str(project), type_engine="none")
    assert query_import_graph(str(project), "os") == []
    assert query_import_graph(str(project), "json") == [str(path)]


class TestFileManifest:
    """Tests for the file_manifest table via warm_caches."""

    def test_manifest_populated_after_index(self, tmp_path):
        """warm_caches populates the file_manifest table."""
        from emend.transform import warm_caches

        proj = make_project_dir(tmp_path)
        (proj / "a.py").write_text(SOURCE)

        warm_caches(str(proj), type_engine=None)

        db_path = proj / ".emend" / "cache" / "parse.db"
        count = _db_row_count(db_path, "file_manifest")
        assert count == 1

    def test_manifest_has_correct_hash(self, tmp_path):
        """File manifest content_hash matches actual file hash."""
        import hashlib
        from emend.transform import warm_caches

        proj = make_project_dir(tmp_path)
        (proj / "a.py").write_text(SOURCE)

        warm_caches(str(proj), type_engine=None)

        expected_hash = hashlib.sha256(SOURCE.encode()).digest()

        db_path = proj / ".emend" / "cache" / "parse.db"
        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT content_hash FROM file_manifest"
        ).fetchone()
        conn.close()

        assert row[0] == expected_hash


class TestScanManifest:
    """Tests for the _scan_manifest staleness detection."""

    def test_unchanged_files_detected(self, tmp_path):
        """Unchanged files are correctly identified."""
        from emend.transform import warm_caches, _scan_manifest

        proj = make_project_dir(tmp_path)
        (proj / "a.py").write_text(SOURCE)

        warm_caches(str(proj), type_engine=None)

        result = _scan_manifest(str(proj))
        assert len(result.unchanged) == 1
        assert len(result.changed) == 0
        assert len(result.new_files) == 0
        assert len(result.deleted) == 0

    def test_new_file_detected(self, tmp_path):
        """New files not in manifest are detected."""
        from emend.transform import warm_caches, _scan_manifest

        proj = make_project_dir(tmp_path)
        (proj / "a.py").write_text(SOURCE)

        warm_caches(str(proj), type_engine=None)

        # Add a new file
        (proj / "b.py").write_text("x = 1\n")

        result = _scan_manifest(str(proj))
        assert len(result.new_files) == 1

    def test_changed_file_detected(self, tmp_path):
        """Modified files are detected via content hash."""
        import time
        from emend.transform import warm_caches, _scan_manifest

        proj = make_project_dir(tmp_path)
        (proj / "a.py").write_text(SOURCE)

        warm_caches(str(proj), type_engine=None)

        # Modify file content
        time.sleep(0.01)  # ensure different mtime
        (proj / "a.py").write_text("def goodbye():\n    return 0\n")

        result = _scan_manifest(str(proj))
        assert len(result.changed) == 1


class TestIndexStatus:
    """Tests for get_index_status."""

    def test_status_returns_info(self, tmp_path, monkeypatch):
        """get_index_status returns useful information after indexing."""
        from emend.transform import warm_caches, get_index_status

        proj = make_project_dir(tmp_path)
        (proj / "a.py").write_text(SOURCE)
        (proj / "b.py").write_text("class Foo:\n    pass\n")

        warm_caches(str(proj), type_engine=None)

        from emend.analysis_store import AnalysisStore
        def unexpected_analysis(*args, **kwargs):
            raise AssertionError("status must not build facts")
        monkeypatch.setattr(AnalysisStore, "query_facts", unexpected_analysis)
        (proj / "a.py").write_text(SOURCE + "extra = 1\n")
        info = get_index_status(str(proj))
        assert info is not None
        assert info["changed_files"] == 1
        assert info["file_manifest_count"] == 2
        assert info["symbol_index_count"] >= 2  # hello + Foo
        from emend.transform.cache import _SCHEMA_VERSION
        assert info["schema_version"] == _SCHEMA_VERSION

    def test_status_returns_none_without_index(self, tmp_path):
        """get_index_status returns None when no index exists."""
        from emend.transform import get_index_status

        (tmp_path / ".emend").mkdir()
        info = get_index_status(str(tmp_path))
        assert info is None

    def test_status_exposes_git_head_and_indexed_at(self, tmp_path):
        """``info['git_head']`` and ``info['indexed_at']`` are populated
        after indexing — they must not remain under their worktree-scoped
        keys, otherwise ``emend index --status`` prints "unknown"."""
        import subprocess
        from emend.transform import warm_caches, get_index_status

        proj = make_project_dir(tmp_path)
        (proj / "a.py").write_text(SOURCE)

        # Initialise a git repo so that indexing records a real HEAD sha.
        git_env = [
            "-c", "user.email=t@t", "-c", "user.name=t",
            "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false",
        ]
        subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
        subprocess.run(
            ["git", *git_env, "add", "a.py"], cwd=proj, check=True,
        )
        subprocess.run(
            ["git", *git_env, "commit", "-q", "-m", "init"],
            cwd=proj, check=True,
        )
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=proj,
            capture_output=True, text=True, check=True,
        ).stdout.strip()

        warm_caches(str(proj), type_engine=None)

        info = get_index_status(str(proj))
        assert info is not None
        # Each worktree stores its metadata under "<key>:<worktree_id>",
        # but the returned dict should also expose the current worktree's
        # values under the plain key names — the CLI status formatter
        # in ``cli_tooling.py`` calls ``info.get('git_head')`` / ``get('indexed_at')``
        # and silently prints "unknown" otherwise.
        assert info.get("git_head") == head
        assert info.get("indexed_at")  # non-empty timestamp string

def test_owned_cache_initializer_configures_and_commits_migration(tmp_path):
    from contextlib import closing
    from emend.transform.cache import _initialize_cache_connection

    path = tmp_path / "parse.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE qn_index (hash BLOB PRIMARY KEY, qnames BLOB)")
        conn.execute("INSERT INTO qn_index VALUES (X'01', X'02')")

    with closing(sqlite3.connect(path)) as conn:
        _initialize_cache_connection(conn)
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("PRAGMA synchronous").fetchone() == (1,)

    with sqlite3.connect(path) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(qn_index)")]
        assert columns == ["file_path", "hash", "names"]


def test_cache_initializer_drops_qualified_name_rows_in_the_old_row_format(tmp_path):
    from contextlib import closing
    from emend.transform.cache import _initialize_cache_connection

    path = tmp_path / "parse.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE qn_index (file_path TEXT NOT NULL, hash BLOB NOT NULL, "
            "qnames BLOB, PRIMARY KEY (file_path, hash))"
        )
        conn.execute("INSERT INTO qn_index VALUES ('a.py', X'01', X'02')")

    with closing(sqlite3.connect(path)) as conn:
        _initialize_cache_connection(conn)

    with sqlite3.connect(path) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(qn_index)")]
        assert columns == ["file_path", "hash", "names"]
        assert conn.execute("SELECT count(*) FROM qn_index").fetchone() == (0,)


class TestCacheFootprintAfterIndexing:
    """An index build gives back the disk space it no longer needs."""

    def test_index_leaves_an_empty_write_ahead_log(self, tmp_path):
        """SQLite keeps the log at its largest size while any connection is
        open, so a build empties it instead of leaving megabytes behind."""
        from emend.transform import warm_caches

        proj = make_project_dir(tmp_path)
        (proj / "a.py").write_text(SOURCE)
        warm_caches(str(proj), type_engine=None)

        cache = proj / ".emend" / "cache"
        assert (cache / "parse.db").stat().st_size > 0
        for name in ("parse.db-wal", "analysis-artifacts.db-wal"):
            log = cache / name
            assert not log.exists() or log.stat().st_size == 0, name

    def test_index_reclaims_the_space_of_a_dropped_table(self, tmp_path):
        """Dropping the old reference table frees its pages inside the file;
        the build that follows an upgrade returns them to the file system."""
        from emend.transform import warm_caches

        proj = make_project_dir(tmp_path)
        (proj / "a.py").write_text(SOURCE)
        cache = proj / ".emend" / "cache"
        cache.mkdir()
        db_path = cache / "parse.db"
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE reference_index (target_qn TEXT NOT NULL, "
                "file_path TEXT NOT NULL, line INTEGER NOT NULL, "
                "col INTEGER NOT NULL, ref_kind TEXT NOT NULL)"
            )
            conn.executemany(
                "INSERT INTO reference_index VALUES (?, ?, ?, 0, 'read')",
                ((f"pkg.module.name_{n}", "/a/long/path/to/some/file.py", n)
                 for n in range(100_000)),
            )
        assert db_path.stat().st_size > 4_000_000

        warm_caches(str(proj), type_engine=None)

        assert db_path.stat().st_size < 500_000
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("SELECT name FROM symbol_index").fetchall() == [("hello",)]

    def test_compaction_leaves_a_busy_database_alone(self, tmp_path):
        """Another connection in the middle of a read keeps its snapshot."""
        from emend.transform.cache import compact_cache_database

        db_path = tmp_path / "parse.db"
        with sqlite3.connect(db_path) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE t (v)")
            conn.executemany("INSERT INTO t VALUES (?)", ((n,) for n in range(1000)))
        reader = sqlite3.connect(db_path)
        try:
            cursor = reader.execute("SELECT v FROM t")
            assert cursor.fetchone() == (0,)
            compact_cache_database(db_path)
            assert len(cursor.fetchall()) == 999
        finally:
            reader.close()

    def test_compaction_ignores_a_missing_database(self, tmp_path):
        from emend.transform.cache import compact_cache_database

        compact_cache_database(tmp_path / "absent.db")
        assert not (tmp_path / "absent.db").exists()


# ---------------------------------------------------------------------------
# Symbol rows come from the fact pass; the standalone collector is the fallback
# ---------------------------------------------------------------------------

SYMBOL_SAMPLES = {
    "shapes.py": (
        "import abc\n"
        "\n"
        "LIMIT = 3\n"
        "\n"
        "\n"
        "class Shape(abc.ABC, object):\n"
        "    sides: int = 0\n"
        "\n"
        "    @property\n"
        "    def area(self) -> float:\n"
        "        return 0.0\n"
        "\n"
        "    async def load(self, source: dict[str, int], *args, key=(1, 2), **kwargs) -> None:\n"
        "        def inner(value):\n"
        "            return value\n"
        "        return inner(source)\n"
        "\n"
        "\n"
        "def build(kind, size: int = 1):\n"
        "    class Local:\n"
        "        def method(self):\n"
        "            pass\n"
        "    return Local\n"
        "\n"
        "\n"
        "def no_parameters():\n"
        "    return LIMIT\n"
    ),
    "widgets.ts": (
        "export interface Options { size: number }\n"
        "export class Widget extends Base implements Options {\n"
        "  size = 1;\n"
        "  render(target: string, options?: Options): void {}\n"
        "}\n"
        "export function make(kind: string): Widget { return new Widget(); }\n"
        "const helper = (a: number, b: number) => a + b;\n"
    ),
    # A relative path import is named after the project's roots, which fact
    # extraction does not have: its names must come from the scope resolver.
    "view.ts": (
        "import { render } from './widgets';\n"
        "export * from './shared';\n"
        "export function show(target: string): void { render(target); }\n"
    ),
    "engine.rs": (
        "pub struct Engine { power: u32 }\n"
        "impl Engine {\n"
        "    pub fn start(&self, key: &str) -> bool { true }\n"
        "}\n"
        "pub trait Runs { fn run(&mut self); }\n"
        "pub fn build(power: u32) -> Engine { Engine { power } }\n"
    ),
}


def _mentioned_names(db_path: Path) -> dict[str, list[str]]:
    from emend import cache_codec

    with sqlite3.connect(db_path) as conn:
        return {
            path: cache_codec.decode(names)
            for path, names in conn.execute("SELECT file_path, names FROM qn_index")
        }


def _symbol_rows(db_path: Path) -> list[tuple]:
    with sqlite3.connect(db_path) as conn:
        return conn.execute(
            "SELECT file_path, name, qualified_name, module_qn, kind, line, end_line, "
            "depth, parent, bases, signature, returns, decorators "
            "FROM symbol_index ORDER BY rowid"
        ).fetchall()


@pytest.mark.parametrize("name", sorted(SYMBOL_SAMPLES))
def test_fact_pass_search_rows_match_the_standalone_derivation(tmp_path, name):
    """Both ways of deriving a file's symbols and names give the same rows."""
    from emend.analysis_extraction import _extract_file_facts
    from emend.analysis_store import AnalysisStore
    from emend.transform import _index_batch

    project = make_project_dir(tmp_path)
    path = project / name
    path.write_text(SYMBOL_SAMPLES[name])
    store = AnalysisStore.open(project)
    (revision,) = store.disk_snapshot().files
    extracted = _extract_file_facts(revision, name, SYMBOL_SAMPLES[name])

    standalone, shared = tmp_path / "standalone.db", tmp_path / "shared.db"
    batch = [(str(path), SYMBOL_SAMPLES[name])]
    _index_batch((str(standalone), str(project), batch))
    _index_batch(
        (str(shared), str(project), batch),
        extracted={str(path): extracted},
    )

    rows = _symbol_rows(standalone)
    assert rows
    assert _symbol_rows(shared) == rows
    names = _mentioned_names(standalone)
    assert names[str(path)]
    assert _mentioned_names(shared) == names


def _record_scope_indexing(monkeypatch) -> list[str]:
    """Return a list that receives each file the scope resolver is given."""
    from emend import emend_core

    indexed: list[str] = []
    resolver = emend_core.PyScopeResolver

    class Recording:
        def __init__(self, *args):
            self._resolver = resolver(*args)

        def index_file(self, path, source):
            indexed.append(Path(path).name)
            return self._resolver.index_file(path, source)

        def __getattr__(self, name):
            return getattr(self._resolver, name)

    monkeypatch.setattr(emend_core, "PyScopeResolver", Recording)
    return indexed


def test_cold_index_takes_symbols_and_names_from_the_fact_pass(tmp_path, monkeypatch):
    """A cold build parses each file once, for its facts."""
    import emend.analysis_store as analysis_store
    from emend.transform import warm_caches

    project = make_project_dir(tmp_path)
    (project / "a.py").write_text(SOURCE)
    (project / "b.py").write_text(
        "from a import hello\n"
        "\n"
        "\n"
        "class Thing:\n"
        "    def go(self, speed):\n"
        "        return hello()\n"
    )

    def collect(path, source):
        raise AssertionError(f"symbols of {path.name} were collected a second time")

    monkeypatch.setattr(analysis_store, "collect_symbol_info", collect)
    indexed = _record_scope_indexing(monkeypatch)
    warm_caches(str(project), type_engine=None)

    assert indexed == []
    names = _mentioned_names(project / ".emend" / "cache" / "parse.db")
    assert set(names[str(project / "a.py")]) == {"a.hello"}
    assert {"a.hello", "b.Thing", "b.Thing.go"} <= set(names[str(project / "b.py")])

    with sqlite3.connect(project / ".emend" / "cache" / "parse.db") as conn:
        rows = conn.execute(
            "SELECT name, qualified_name, kind, parent, signature "
            "FROM symbol_index ORDER BY qualified_name"
        ).fetchall()
    assert rows == [
        ("Thing", "Thing", "class", None, None),
        ("go", "Thing.go", "method", "Thing", "def go(self, speed)"),
        ("hello", "hello", "function", None, None),
    ]


def test_relative_path_imports_are_named_once_for_facts_and_search(tmp_path, monkeypatch):
    """A relative path import is named against the module root.  Fact
    extraction is given that root, so its names are the scope resolver's and
    the file is not analysed a second time for them."""
    from emend.transform import warm_caches

    project = make_project_dir(tmp_path)
    (project / "src").mkdir()
    (project / "src" / "helpers.ts").write_text("export function run(): void {}\n")
    (project / "src" / "view.ts").write_text(
        "import { run } from './helpers';\nexport function show(): void { run(); }\n"
    )
    (project / "src" / "index.ts").write_text(
        "export * from './helpers';\nexport { show } from './view';\n"
    )
    indexed = _record_scope_indexing(monkeypatch)
    warm_caches(str(project), type_engine=None, language=None)

    # Only ``index.ts`` goes back to the scope resolver: it names an index
    # file's module after its directory, the fact snapshot after the file.
    assert indexed == ["index.ts"]
    names = _mentioned_names(project / ".emend" / "cache" / "parse.db")
    assert "helpers/run" in names[str(project / "src" / "view.ts")]
    assert {"helpers", "view/show"} <= set(names[str(project / "src" / "index.ts")])
    assert not [name for file_names in names.values() for name in file_names
                if tmp_path.name in name]


def test_search_index_is_rebuilt_when_facts_are_already_current(tmp_path):
    """Facts that need no parse leave no symbols to share: the collector runs."""
    from emend.transform import warm_caches

    project = make_project_dir(tmp_path)
    (project / "a.py").write_text(SOURCE)
    warm_caches(str(project), type_engine=None)
    db_path = project / ".emend" / "cache" / "parse.db"
    before = _symbol_rows(db_path)
    assert [row[1] for row in before] == ["hello"]
    for suffix in ("", "-wal", "-shm"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)

    warm_caches(str(project), type_engine=None)

    assert _symbol_rows(db_path) == before


# ---------------------------------------------------------------------------
# Symbol storage: each path once, a full-text index without its own text
# ---------------------------------------------------------------------------


def _objects(conn: sqlite3.Connection) -> dict[str, str]:
    return dict(conn.execute("SELECT name, type FROM sqlite_master"))


class TestSymbolStorage:
    def _indexed(self, tmp_path) -> Path:
        from emend.transform import warm_caches

        project = make_project_dir(tmp_path)
        (project / "a.py").write_text(SOURCE)
        (project / "b.py").write_text(
            "class Thing:\n    def go(self, speed):\n        pass\n\n\ndef stop():\n    pass\n"
        )
        warm_caches(str(project), type_engine=None)
        return project

    def test_each_path_is_stored_once(self, tmp_path):
        """A symbol row names its file by id; ``symbol_index`` is the view
        that readers and older writers keep using."""
        project = self._indexed(tmp_path)
        with sqlite3.connect(project / ".emend" / "cache" / "parse.db") as conn:
            objects = _objects(conn)
            assert objects["symbol_index"] == "view"
            assert objects["symbol"] == objects["symbol_file"] == "table"
            assert conn.execute("SELECT path FROM symbol_file ORDER BY path").fetchall() == [
                (str(project / "a.py"),), (str(project / "b.py"),),
            ]
            assert {type(row[0]) for row in conn.execute("SELECT file_id FROM symbol")} == {int}
            assert conn.execute(
                "SELECT file_path, qualified_name FROM symbol_index ORDER BY qualified_name"
            ).fetchall() == [
                (str(project / "b.py"), "Thing"),
                (str(project / "b.py"), "Thing.go"),
                (str(project / "a.py"), "hello"),
                (str(project / "b.py"), "stop"),
            ]

    def test_view_accepts_the_writes_a_table_did(self, tmp_path):
        from emend.transform.cache import _initialize_cache_connection

        with sqlite3.connect(tmp_path / "parse.db") as conn:
            _initialize_cache_connection(conn)
            conn.executemany(
                "INSERT INTO symbol_index "
                "(file_path, name, qualified_name, kind, line, end_line, signature) "
                "VALUES (?, ?, ?, 'function', ?, ?, ?)",
                [
                    ("/p/a.py", "one", "one", 1, 2, "def one(x)"),
                    ("/p/a.py", "two", "two", 4, 5, None),
                    ("/p/b.py", "three", "three", 1, 2, None),
                ],
            )
            assert conn.execute("SELECT COUNT(*) FROM symbol_file").fetchone() == (2,)
            assert conn.execute(
                "SELECT rowid, file_path, name, depth, signature FROM symbol_index ORDER BY rowid"
            ).fetchall() == [
                (1, "/p/a.py", "one", 1, "def one(x)"),
                (2, "/p/a.py", "two", 1, None),
                (3, "/p/b.py", "three", 1, None),
            ]
            conn.execute("DELETE FROM symbol_index WHERE file_path = ?", ("/p/a.py",))
            assert conn.execute("SELECT name FROM symbol_index").fetchall() == [("three",)]
            conn.execute("DELETE FROM symbol_index")
            assert conn.execute("SELECT COUNT(*) FROM symbol").fetchone() == (0,)

    def test_old_table_is_converted_in_place(self, tmp_path):
        """Rows keep their rowids, so full-text rows written before the
        upgrade still point at them."""
        from emend.transform.cache import _initialize_cache_connection

        with sqlite3.connect(tmp_path / "parse.db") as conn:
            conn.executescript("""
                CREATE TABLE symbol_index (
                    file_path TEXT NOT NULL, name TEXT NOT NULL, qualified_name TEXT NOT NULL,
                    module_qn TEXT, kind TEXT NOT NULL, line INTEGER NOT NULL,
                    end_line INTEGER NOT NULL, depth INTEGER NOT NULL DEFAULT 1, parent TEXT,
                    bases TEXT, signature TEXT, returns TEXT, decorators TEXT);
                CREATE INDEX idx_sym_name ON symbol_index(name);
                CREATE INDEX idx_sym_qn ON symbol_index(qualified_name);
                CREATE INDEX idx_sym_file ON symbol_index(file_path);
                CREATE INDEX idx_sym_kind ON symbol_index(kind);
                INSERT INTO symbol_index (rowid, file_path, name, qualified_name, kind, line, end_line, depth, parent, bases)
                    VALUES (7, '/p/a.py', 'go', 'Thing.go', 'method', 3, 4, 2, 'Thing', NULL),
                           (9, '/p/a.py', 'Thing', 'Thing', 'class', 1, 4, 1, NULL, 'Base'),
                           (12, '/p/b.py', 'stop', 'stop', 'function', 1, 2, 1, NULL, NULL);
                CREATE VIRTUAL TABLE symbol_fts USING fts5(name, qualified_name, signature, tokenize='trigram');
                INSERT INTO symbol_fts (rowid, name, qualified_name, signature)
                    SELECT rowid, name, qualified_name, '' FROM symbol_index;
            """)
            _initialize_cache_connection(conn)
            _initialize_cache_connection(conn)

            assert _objects(conn)["symbol_index"] == "view"
            assert "idx_sym_kind" not in _objects(conn)
            assert conn.execute(
                "SELECT rowid, file_path, name, qualified_name, kind, line, end_line, depth, parent, bases "
                "FROM symbol_index ORDER BY rowid"
            ).fetchall() == [
                (7, "/p/a.py", "go", "Thing.go", "method", 3, 4, 2, "Thing", None),
                (9, "/p/a.py", "Thing", "Thing", "class", 1, 4, 1, None, "Base"),
                (12, "/p/b.py", "stop", "stop", "function", 1, 2, 1, None, None),
            ]
            assert conn.execute(
                "SELECT s.qualified_name FROM symbol_fts f JOIN symbol_index s ON f.rowid = s.rowid "
                "WHERE symbol_fts MATCH 'thing' ORDER BY s.rowid"
            ).fetchall() == [("Thing.go",), ("Thing",)]

    def test_full_text_index_keeps_no_copy_of_the_text(self, tmp_path):
        project = self._indexed(tmp_path)
        from emend.editor_search import EditorSearchEngine

        engine = EditorSearchEngine(str(project))
        try:
            assert [item["name"] for item in engine.search_symbols("hing").items] == ["Thing"]
        finally:
            engine.close()
        with sqlite3.connect(project / ".emend" / "cache" / "parse.db") as conn:
            objects = _objects(conn)
            assert conn.execute("SELECT COUNT(*) FROM symbol_fts").fetchone() == (4,)
        assert "symbol_fts_data" in objects
        assert "symbol_fts_content" not in objects


# ---------------------------------------------------------------------------
# `tool index` covers every language; the type engine only its own
# ---------------------------------------------------------------------------


def _mixed_project(tmp_path) -> Path:
    project = make_project_dir(tmp_path)
    (project / "app.py").write_text(SOURCE)
    (project / "widget.ts").write_text("export function render(target: string): void {}\n")
    (project / "engine.rs").write_text("pub fn start(key: &str) -> bool { true }\n")
    return project


def test_tool_index_makes_every_language_searchable(tmp_path):
    """The command indexed Python only, so a TypeScript project had facts but
    nothing for symbol search to find."""
    from typer.testing import CliRunner

    from emend.cli import app
    from emend.editor_search import EditorSearchEngine

    project = _mixed_project(tmp_path)
    result = CliRunner().invoke(app, ["tool", "index", str(project), "--type-engine", "none"])
    assert result.exit_code == 0, result.output

    with sqlite3.connect(project / ".emend" / "cache" / "parse.db") as conn:
        indexed = dict(conn.execute("SELECT name, file_path FROM symbol_index"))
    assert {name: Path(path).name for name, path in indexed.items()} == {
        "hello": "app.py", "render": "widget.ts", "start": "engine.rs",
    }
    engine = EditorSearchEngine(str(project))
    try:
        assert [item["name"] for item in engine.search_symbols("render").items] == ["render"]
    finally:
        engine.close()


def test_type_engine_is_given_only_files_of_its_language(tmp_path, monkeypatch):
    from emend import type_oracle
    from emend.transform import warm_caches

    project = _mixed_project(tmp_path)
    given: dict[str, list[str]] = {}

    class Oracle(type_oracle.TypeOracle):
        def is_available(self):
            return True

        def infer_file(self, path, project_root=None):
            raise AssertionError("expected batch inference")

        def clear_cache(self):
            pass

        def infer_batch(self, paths, project_root, *, inputs=None):
            given["inferred"] = sorted(Path(path).name for path in paths)
            return dict.fromkeys(paths)

    monkeypatch.setattr(type_oracle, "create_type_oracle", lambda **kw: Oracle())
    stats = warm_caches(str(project), type_engine="pyrefly")

    assert given["inferred"] == ["app.py"]
    assert stats["files"] == 3 and stats["sym_cached"] == 3
