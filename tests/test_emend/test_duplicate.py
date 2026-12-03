"""Tests for production duplicate detection (Phases 8-11).

Tests cover:
- Production canonicalization (literal-preserving, variable-renaming)
- Exact subtree duplicate detection
- Sibling-sequence duplicate detection
- Cache + facts integration
- CLI command (emend analyze dupes)
- Lint integration
- MCP tool
- Production heuristics and scoring
"""

from __future__ import annotations

import json
import os
import sqlite3
import pytest
from pathlib import Path
from textwrap import dedent

from emend import cache_codec
from emend.duplicate import DUP_CACHE_VERSION, _duplicate_cache_key
from emend.transform import warm_caches, _cache_db_dir, _compute_duplicate_payloads


def test_canonicalization_preserves_text_around_string_escapes():
    from emend import emend_core
    from emend.duplicate import canonicalize_subtree

    forms = [
        canonicalize_subtree(emend_core.parse_source(source, "py").root, {}, {})
        for source in ['consume("safe\\n")', 'consume("unsafe\\n")']
    ]
    assert forms[0] != forms[1]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

DUPLICATE_HELPER_A = '''\
def process_data(items):
    result = []
    for item in items:
        if item.is_valid():
            transformed = item.transform()
            result.append(transformed)
    return result


def unused_func():
    pass
'''

DUPLICATE_HELPER_B = '''\
def handle_records(records):
    output = []
    for record in records:
        if record.is_valid():
            converted = record.transform()
            output.append(converted)
    return output


def another_func():
    x = 1
    y = 2
    return x + y
'''

SEQUENCE_DUP_A = '''\
def setup_a(config):
    db = connect(config.db_url)
    db.initialize()
    cache = Cache(config.cache_size)
    cache.warm()
    logger = Logger(config.log_level)
    logger.start()
    return App(db, cache, logger)
'''

SEQUENCE_DUP_B = '''\
def setup_b(settings):
    database = connect(settings.db_url)
    database.initialize()
    store = Cache(settings.cache_size)
    store.warm()
    log = Logger(settings.log_level)
    log.start()
    return App(database, store, log)
'''

TRIVIAL_DUP = '''\
def __repr__(self):
    return f"{self.__class__.__name__}({self.name})"

class Foo:
    def __repr__(self):
        return f"{self.__class__.__name__}({self.name})"
'''

NON_TRIVIAL_DUP = '''\
def validate_and_transform(data, schema):
    errors = []
    for field_name, field_type in schema.items():
        value = data.get(field_name)
        if value is None:
            errors.append(f"Missing field: {field_name}")
            continue
        if not isinstance(value, field_type):
            errors.append(f"Wrong type for {field_name}")
            continue
        data[field_name] = field_type(value)
    if errors:
        raise ValidationError(errors)
    return data


def check_and_convert(payload, spec):
    issues = []
    for attr_name, attr_type in spec.items():
        val = payload.get(attr_name)
        if val is None:
            issues.append(f"Missing field: {attr_name}")
            continue
        if not isinstance(val, attr_type):
            issues.append(f"Wrong type for {attr_name}")
            continue
        payload[attr_name] = attr_type(val)
    if issues:
        raise ValidationError(issues)
    return payload
'''

ABSTRACT_STUB = '''\
class BaseHandler:
    def handle(self, request):
        raise NotImplementedError

    def validate(self, data):
        raise NotImplementedError

class AnotherBase:
    def handle(self, request):
        raise NotImplementedError

    def validate(self, data):
        raise NotImplementedError
'''

CONSTANT_TABLE_A = '''\
STATUS_CODES = {
    200: "OK",
    201: "Created",
    400: "Bad Request",
    404: "Not Found",
    500: "Internal Server Error",
}
'''

CONSTANT_TABLE_B = '''\
ERROR_MESSAGES = {
    200: "Success",
    201: "Resource Created",
    400: "Invalid Input",
    404: "Resource Missing",
    500: "Server Failure",
}
'''


def _write_files(tmp_path: Path, files: dict[str, str]) -> None:
    """Write a dict of {relative_path: content} to tmp_path."""
    for rel, content in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)


# ---------------------------------------------------------------------------
# Phase 8: Core duplicate detection
# ---------------------------------------------------------------------------


class TestCanonicalization:
    """Test the production canonicalizer."""

    @pytest.fixture
    def canonical_form(self, tmp_path):
        from emend import emend_core
        from emend.duplicate import canonicalize_subtree, _build_qn_at

        scope = emend_core.PyScopeResolver(str(tmp_path))
        path = str(tmp_path / "sample.py")

        def form(source, *, body=False):
            scope.index_file(path, source)
            node = emend_core.parse_source(source, "py").root.named_child(0)
            if body:
                node = node.child_by_field_name("body")
            return canonicalize_subtree(node, *_build_qn_at(path, scope))

        return form

    @pytest.mark.parametrize("left,right,equal", [
        ("y = x + 1; return y", "z = x + 1; return z", True),
        ("return x + 1", "return x - 1", False),
        ("return x + 1", "return x + 2", False),
        ('return "one"', 'return "two"', False),
        ("return len(x)", "return sum(x)", False),
        ("return call(x=x)", "return call(y=x)", False),
        ("y = x; return call(y=y)", "z = x; return call(z=z)", False),
        ("return x.first", "return x.second", False),
        ("return x + 1 # comment", "return x + 1", True),
    ])
    def test_semantic_equivalence(self, canonical_form, left, right, equal):
        assert (canonical_form(f"def f(x):\n    {left}\n") ==
                canonical_form(f"def g(x):\n    {right}\n")) == equal

    @pytest.mark.parametrize("left,right,equal", [
        ("class A:\n    x: int\n", "class B:\n    y: int\n", False),
        ("class A:\n    def f(self): return 1\n", "class B:\n    def g(self): return 1\n", False),
        ("class A:\n    def f(self, x): return x\n", "class B:\n    def f(self, y): return y\n", True),
        ("def f(x):\n    def g(y): return x\n", "def f(x):\n    def g(x): return x\n", False),
        ("def f(x):\n    def g(y): return x + y\n", "def f(a):\n    def g(b): return a + b\n", True),
        ("def f(x, y): return x\n", "def f(x, y): return y\n", False),
    ])
    def test_scope_bindings(self, canonical_form, left, right, equal):
        assert (canonical_form(left) == canonical_form(right)) == equal
        if left.startswith("class"):
            assert (canonical_form(left, body=True) == canonical_form(right, body=True)) == equal


class TestExactDuplicates:
    """Test exact (Merkle) duplicate detection."""

    def test_finds_exact_duplicates(self, tmp_path):
        """Two alpha-equivalent functions are detected as exact duplicates."""
        from emend.duplicate import query_duplicates

        _write_files(tmp_path, {
            "a.py": DUPLICATE_HELPER_A,
            "b.py": DUPLICATE_HELPER_B,
        })

        clusters = query_duplicates(
            str(tmp_path), mode="exact", min_lines=3, min_score=0.0,
        )
        # Should find at least one exact duplicate cluster
        exact = [c for c in clusters if c.kind == "exact"]
        assert len(exact) >= 1
        # The cluster should have members from both files
        cluster = exact[0]
        files = {m.file for m in cluster.members}
        assert len(files) >= 2

    def test_no_false_exact_for_different_code(self, tmp_path):
        """Structurally different functions are not exact duplicates."""
        from emend.duplicate import query_duplicates

        _write_files(tmp_path, {
            "a.py": "def add(x, y):\n    return x + y\n",
            "b.py": "def multiply(x, y):\n    result = x * y\n    print(result)\n    return result\n",
        })

        clusters = query_duplicates(
            str(tmp_path), mode="exact", min_lines=2, min_score=0.0,
        )
        # Should not find cross-file exact duplicates for different code
        cross = [c for c in clusters if len({m.file for m in c.members}) > 1]
        assert len(cross) == 0


class TestSequenceDuplicates:
    @pytest.mark.parametrize("left,right,wrong_return", [
        ("x = a\ny = b\nx = adjust(x)\nreturn x",
         "u = c\nv = d\nu = adjust(u)\nreturn u", "v"),
        ("record(a)\nrecord(b)\nfinish()\nreturn a",
         "record(c)\nrecord(d)\nfinish()\nreturn c", "d"),
    ])
    def test_binding_relationships_across_statements(self, tmp_path, left, right, wrong_return):
        from emend.duplicate import query_duplicates

        for name, params, body in (("f", "a, b", left), ("g", "c, d", right)):
            (tmp_path / f"{name}.py").write_text(
                f"def {name}({params}):\n" + "\n".join(f"    {line}" for line in body.splitlines()) + "\n")
        assert len(query_duplicates(str(tmp_path), mode="sequence")) == 1
        path = tmp_path / "g.py"
        path.write_text(path.read_text().rsplit("return ", 1)[0] + f"return {wrong_return}\n")
        assert query_duplicates(str(tmp_path), mode="sequence") == []

    """Test sibling-sequence duplicate detection."""

    @pytest.mark.parametrize("bodies, expected", [
        (["a" * 10000] * 2, [10000]),
        (["a" * 10000 + "Q", "a" * 10000 + "Z", "WXYZ"], [10000]),
        (["a" * 10000], [5000]),
        (["abcdWXYZ", "WXYZabcd"], [4, 4]),
        (["abcdWXYZabcd"], [4]),
    ])
    def test_maximal_nonoverlapping_runs(self, bodies, expected):
        from emend.duplicate import _sequence_clusters_from_seqs

        sequences = [dict(file=str(i), function_qn=str(i), hashes=list(body),
                          line_ranges=[[n, n] for n in range(len(body))], kinds=["call"] * len(body))
                     for i, body in enumerate(bodies)]
        clusters = _sequence_clusters_from_seqs(sequences, 3, None)
        assert sorted(c.members[0].stmt_count for c in clusters) == expected
        assert all(len(c.members) == 2 for c in clusters)
        for cluster in clusters:
            a, b = cluster.members
            assert a.file != b.file or a.end_line < b.start_line

    @pytest.mark.parametrize("cached", [False, True])
    def test_reports_only_shared_contiguous_runs(self, tmp_path, cached):
        from emend import emend_core
        from emend.duplicate import build_statement_seqs_for_cache, _clusters_from_cached_sequences, query_duplicates

        first = "    obj.open()\n    obj.read()\n    obj.check()\n    obj.close()\n"
        tail = "    obj.disconnect()\n"
        bodies = {"a": first, "bridge": first + tail, "long": first + tail,
                  "c": "".join(first.splitlines(keepends=True)[1:]) + tail,
                  "short": "".join(first.splitlines(keepends=True)[:3]),
                  "unrelated": "    obj.open()\n    obj.send()\n    obj.check()\n    obj.disconnect()\n"}
        bodies.update({f"comments_{name}": f"    obj.{name}()\n" + "    # one\n    # two\n    # three\n    # four\n" + f"    obj.{name}()\n"
                       for name in ("left", "right")})
        payloads = {}
        resolver = emend_core.PyScopeResolver(str(tmp_path))
        for name, body in bodies.items():
            path = tmp_path / f"{name}.py"
            source = f"def {name}(obj):\n{body}"
            path.write_text(source)
            resolver.index_file(str(path), source)
            payloads[str(path)] = {"sequences": build_statement_seqs_for_cache(str(path), source, resolver)}
        clusters = (_clusters_from_cached_sequences(payloads, 3, None) if cached
                    else query_duplicates(str(tmp_path), mode="sequence"))
        assert {frozenset(Path(m.file).stem for m in c.members) for c in clusters} == {
            frozenset({"a", "bridge", "long"}), frozenset({"bridge", "long", "c"}),
            frozenset({"bridge", "long"})}
        assert all(m.stmt_count == (5 if len(c.members) == 2 else 4)
                   for c in clusters for m in c.members)
        assert all(m.symbol == Path(m.file).stem for c in clusters for m in c.members)
        assert {(m.start_line, m.end_line) for c in clusters for m in c.members} == {(2, 5), (3, 6), (2, 6)}
        long_runs = (_clusters_from_cached_sequences(payloads, 5, None) if cached
                     else query_duplicates(str(tmp_path), mode="sequence", min_lines=5))
        assert len(long_runs) == 1
        assert all((m.start_line, m.end_line, m.stmt_count) == (2, 6, 5) for m in long_runs[0].members)

    def test_min_lines_counts_source_lines_not_statements(self, tmp_path):
        from emend.duplicate import query_duplicates

        body = "".join(f"    obj.{name}(\n        value,\n    )\n" for name in ("open", "read", "check", "close"))
        _write_files(tmp_path, {f"{name}.py": f"def {name}(obj, value):\n{body}" for name in ("a", "b")})
        clusters = query_duplicates(str(tmp_path), mode="sequence", min_lines=10)
        assert len(clusters) == 1
        assert all((m.start_line, m.end_line, m.stmt_count) == (2, 13, 4) for m in clusters[0].members)

    def test_short_occurrence_does_not_hide_overlapping_eligible_run(self):
        from emend.duplicate import _sequence_clusters_from_seqs

        ranges = [[(0, 0), (1, 1), (2, 2), (3, 3), (4, 13)],
                  [(0, 3), (4, 7), (8, 11), (12, 15)]]
        sequences = [dict(file=str(i), function_qn=str(i), hashes=["a"] * len(lines),
                          line_ranges=lines, kinds=["call"] * len(lines)) for i, lines in enumerate(ranges)]
        clusters = _sequence_clusters_from_seqs(sequences, 10, None)
        assert len(clusters) == 1
        assert {(m.start_line, m.end_line) for m in clusters[0].members} == {(2, 14), (1, 16)}

    def test_finds_shared_statement_runs(self, tmp_path):
        """Functions sharing a long initialization sequence are detected as a
        cross-file sequence cluster."""
        from emend.duplicate import query_duplicates

        _write_files(tmp_path, {
            "a.py": SEQUENCE_DUP_A,
            "b.py": SEQUENCE_DUP_B.replace("\n    ", "\n    # explanation\n    "),
        })

        clusters = query_duplicates(
            str(tmp_path), mode="sequence", min_lines=2, min_score=0.0,
        )
        seq = [c for c in clusters if c.kind == "sequence"]
        assert len(seq) >= 1
        # The shared initialization run spans both files.
        files = {m.file for m in seq[0].members}
        assert len(files) >= 2
        assert all(m.stmt_count == 7 for m in seq[0].members)
        assert {(m.start_line, m.end_line) for m in seq[0].members} == {(2, 8), (3, 15)}


# ---------------------------------------------------------------------------
# Phase 8: Cache + facts integration
# ---------------------------------------------------------------------------


_SIMPLE_FUNC = dedent("""\
    def process_items(items):
        result = []
        for item in items:
            if item.is_valid():
                transformed = item.transform()
                result.append(transformed)
        return result

    def filter_items(items):
        result = []
        for item in items:
            if item.is_valid():
                transformed = item.transform()
                result.append(transformed)
        return result
""")


_HELPER_FUNC = dedent("""\
    def compute_score(values, weights):
        total = 0.0
        count = 0
        for value, weight in zip(values, weights):
            total += value * weight
            count += 1
        if count == 0:
            return 0.0
        return total / count

    def compute_average(values, weights):
        total = 0.0
        count = 0
        for value, weight in zip(values, weights):
            total += value * weight
            count += 1
        if count == 0:
            return 0.0
        return total / count
""")


def _make_project(tmp_path: Path) -> Path:
    """Create a minimal project with two Python files."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "utils.py").write_text(_SIMPLE_FUNC)
    (src / "helpers.py").write_text(_HELPER_FUNC)
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'testpkg'\n")
    return tmp_path


def test_warm_caches_populates_valid_duplicate_payloads(tmp_path):
    """dup_cache data should be deserializable and contain subtrees/sequences."""
    _make_project(tmp_path)
    stats = warm_caches(str(tmp_path), type_engine="none", build_duplicates=True)
    assert stats["dup_cached"] == 2

    db_path = _cache_db_dir(str(tmp_path)) / "parse.db"
    conn = sqlite3.connect(str(db_path))
    rows = conn.execute("SELECT hash, version, data FROM dup_cache").fetchall()
    conn.close()

    assert len(rows) == 2

    for content_hash, version, data in rows:
        assert version == DUP_CACHE_VERSION
        payload = cache_codec.decode(data)
        assert isinstance(payload, dict), "Payload should be a dict"
        assert "subtrees" in payload, "Payload should have 'subtrees' key"
        assert "sequences" in payload, "Payload should have 'sequences' key"

        for s in payload["subtrees"]:
            assert "start_line" in s
            assert "end_line" in s
            assert "symbol" in s
            assert "canonical_hash" in s
            assert "score" in s
            assert isinstance(s["score"], float)

        for seq in payload["sequences"]:
            assert "function_qn" in seq
            assert "hashes" in seq
            assert len(seq["hashes"]) >= 2


def test_incremental_refresh_on_edit(tmp_path):
    """Editing a file should update its dup_cache row, not the unchanged file."""
    _make_project(tmp_path)
    warm_caches(str(tmp_path), type_engine="none", build_duplicates=True)

    db_path = _cache_db_dir(str(tmp_path)) / "parse.db"

    # Capture the original hashes.
    conn = sqlite3.connect(str(db_path))
    original_hashes = set(
        row[0] for row in conn.execute("SELECT hash FROM dup_cache")
    )
    conn.close()

    assert len(original_hashes) >= 1

    # Edit one file.
    utils_file = tmp_path / "src" / "utils.py"
    new_content = _SIMPLE_FUNC + "\ndef extra_function(x):\n    return x + 1\n"
    utils_file.write_text(new_content)

    # Re-run warm_caches.
    warm_caches(str(tmp_path), type_engine="none", build_duplicates=True)

    conn = sqlite3.connect(str(db_path))
    new_hashes = set(
        row[0] for row in conn.execute("SELECT hash FROM dup_cache")
    )
    conn.close()

    # The new set should differ from the original: the edited file produces a
    # new hash, so the total should have increased by 1 (new entry) while the
    # old entry for that file remains (content-addressed cache never deletes).
    new_file_hash = _duplicate_cache_key("sample.py", new_content)
    assert new_file_hash in new_hashes, "New content hash should be in dup_cache"


def test_no_recomputation_on_unchanged_files(tmp_path):
    """Re-running warm_caches with unchanged files should reuse dup_cache."""
    _make_project(tmp_path)
    warm_caches(str(tmp_path), type_engine="none", build_duplicates=True)

    db_path = _cache_db_dir(str(tmp_path)) / "parse.db"

    conn = sqlite3.connect(str(db_path))
    first_hashes = set(
        row[0] for row in conn.execute("SELECT hash FROM dup_cache")
    )
    first_count = len(first_hashes)
    conn.close()

    # Run again without any changes.
    warm_caches(str(tmp_path), type_engine="none", build_duplicates=True)

    conn = sqlite3.connect(str(db_path))
    second_hashes = set(
        row[0] for row in conn.execute("SELECT hash FROM dup_cache")
    )
    second_count = len(second_hashes)
    conn.close()

    # The set of hashes should not grow (no recomputation = same set of entries).
    assert first_hashes == second_hashes, (
        "dup_cache hashes should be identical on second run with no changes"
    )
    assert first_count == second_count


def test_compute_duplicate_payloads_directly(tmp_path):
    """_compute_duplicate_payloads should write dup_cache rows for .py files."""
    # Create a minimal parse.db with the dup_cache table.
    from emend.transform import _init_cache_schema

    db_path = tmp_path / "parse.db"
    conn = sqlite3.connect(str(db_path))
    _init_cache_schema(conn)
    conn.close()

    py_file = tmp_path / "sample.py"
    py_file.write_text(_SIMPLE_FUNC)

    file_contents = [(str(py_file), _SIMPLE_FUNC)]
    expected_hash = _duplicate_cache_key(str(py_file), _SIMPLE_FUNC)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO dup_cache (hash, version, data) VALUES (?, ?, ?)",
        (expected_hash, "1", b"stale"),
    )
    conn.commit()
    conn.close()

    _compute_duplicate_payloads(str(db_path), str(tmp_path), file_contents)

    conn = sqlite3.connect(str(db_path))
    rows = conn.execute("SELECT hash, version, data FROM dup_cache").fetchall()
    conn.close()

    assert len(rows) == 1
    content_hash, version, data = rows[0]
    assert version == DUP_CACHE_VERSION

    assert content_hash == expected_hash

    payload = cache_codec.decode(data)
    assert "subtrees" in payload
    assert "sequences" in payload
    assert all("symbol" in item for item in payload["subtrees"])


def test_compute_duplicate_payloads_skips_unsupported_languages(tmp_path):
    """Prewarming ignores grammars not supported by duplicate detection."""
    from emend.transform import _init_cache_schema

    db_path = tmp_path / "parse.db"
    conn = sqlite3.connect(str(db_path))
    _init_cache_schema(conn)
    conn.close()

    file_contents = [
        (str(tmp_path / "style.css"), "body { color: red; }"),
        (str(tmp_path / "config.json"), '{"x": 1}'),
    ]

    _compute_duplicate_payloads(str(db_path), str(tmp_path), file_contents)

    conn = sqlite3.connect(str(db_path))
    count = conn.execute("SELECT COUNT(*) FROM dup_cache").fetchone()[0]
    conn.close()

    assert count == 0, "Unsupported languages should produce no dup_cache rows"


def test_compute_duplicate_payloads_idempotent(tmp_path):
    """Calling _compute_duplicate_payloads twice with the same content is a no-op."""
    from emend.transform import _init_cache_schema

    db_path = tmp_path / "parse.db"
    conn = sqlite3.connect(str(db_path))
    _init_cache_schema(conn)
    conn.close()

    py_file = tmp_path / "sample.py"
    py_file.write_text(_HELPER_FUNC)
    file_contents = [(str(py_file), _HELPER_FUNC)]

    _compute_duplicate_payloads(str(db_path), str(tmp_path), file_contents)
    _compute_duplicate_payloads(str(db_path), str(tmp_path), file_contents)

    conn = sqlite3.connect(str(db_path))
    count = conn.execute("SELECT COUNT(*) FROM dup_cache").fetchone()[0]
    conn.close()

    assert count == 1, "Second run should not create a duplicate row"


@pytest.fixture
def duplicate_sample(tmp_path):
    from emend import emend_core

    file_path = str(tmp_path / "sample.py")
    Path(file_path).write_text(_SIMPLE_FUNC)
    resolver = emend_core.PyScopeResolver(str(tmp_path))
    resolver.index_file(file_path, _SIMPLE_FUNC)
    return file_path, resolver


def test_duplicate_cache_public_payloads(duplicate_sample):
    from emend.duplicate import canonicalize_file_for_cache, build_statement_seqs_for_cache

    file_path, resolver = duplicate_sample
    subtrees = canonicalize_file_for_cache(file_path, _SIMPLE_FUNC, resolver)
    sequences = build_statement_seqs_for_cache(file_path, _SIMPLE_FUNC, resolver)
    assert isinstance(subtrees, list) and subtrees
    assert isinstance(sequences, list) and sequences
    for subtree in subtrees:
        assert {"start_line", "end_line", "canonical_hash", "root_kind",
                "node_count", "total_lines", "score"} <= subtree.keys()
        assert isinstance(subtree["canonical_hash"], str)
        assert len(subtree["canonical_hash"]) == 32
    for sequence in sequences:
        assert {"function_qn", "start_line", "end_line", "hashes",
                "line_ranges", "kinds"} <= sequence.keys()
        assert len(sequence["hashes"]) == len(sequence["line_ranges"]) == len(sequence["kinds"]) >= 2
        assert all(isinstance(value, str) and len(value) == 32 for value in sequence["hashes"])


def test_duplicate_cache_path_hands_each_file_to_native_code_once(tmp_path, monkeypatch):
    """Building the payload cache must not parse and project a file twice.

    The parse now happens inside ``emend_core`` (one tree per file, shared by
    scope resolution, symbol collection and canonicalization) and cannot be
    counted from Python.  What is observable is the boundary: the cache path
    makes one batched native call that receives every uncached file exactly
    once, and touches none of the per-file entry points that would each parse
    the source again.
    """
    from unittest.mock import Mock

    from emend import emend_core
    from emend.transform import _init_cache_schema

    db_path = tmp_path / "parse.db"
    conn = sqlite3.connect(str(db_path))
    _init_cache_schema(conn)
    conn.close()
    file_contents = []
    for name, source in (("sample.py", _SIMPLE_FUNC), ("helper.py", _HELPER_FUNC)):
        (tmp_path / name).write_text(source)
        file_contents.append((str(tmp_path / name), source))

    per_file_entry_points = (
        "build_duplicate_payload",
        "extract_duplicate_payloads_from_paths",
        "parse_source",
        "collect_symbols_from_str",
        "PyScopeResolver",
    )
    watched = {
        name: Mock(wraps=getattr(emend_core, name))
        for name in ("build_duplicate_payloads_batch", *per_file_entry_points)
    }
    for name, mock in watched.items():
        monkeypatch.setattr(emend_core, name, mock)
    batch = watched["build_duplicate_payloads_batch"]

    _compute_duplicate_payloads(str(db_path), str(tmp_path), file_contents)

    assert batch.call_count == 1
    (files,), kwargs = batch.call_args
    assert sorted(files) == sorted(file_contents)
    assert kwargs == {"mode": "all"}
    assert {name: watched[name].call_count for name in per_file_entry_points} == dict.fromkeys(
        per_file_entry_points, 0
    )
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("SELECT COUNT(*) FROM dup_cache").fetchone()[0] == 2
    conn.close()

    # Unchanged files are cache hits: no native work at all the second time,
    # and only the edited file the third time.
    _compute_duplicate_payloads(str(db_path), str(tmp_path), file_contents)
    assert batch.call_count == 1
    edited = (file_contents[0][0], _SIMPLE_FUNC + "\n\ndef extra():\n    return 1\n")
    _compute_duplicate_payloads(str(db_path), str(tmp_path), [edited, file_contents[1]])
    assert batch.call_count == 2
    assert batch.call_args.args == ([edited],)
    assert {name: watched[name].call_count for name in per_file_entry_points} == dict.fromkeys(
        per_file_entry_points, 0
    )


def test_duplicate_module_near_duplicate_detection(tmp_path):
    """Two near-duplicate functions should produce the same canonical_hash."""
    from emend.duplicate import canonicalize_file_for_cache
    from emend import emend_core

    # Both functions have the same structure; only variable names differ.
    source = dedent("""\
        def compute_total(values, multipliers):
            accumulator = 0.0
            item_count = 0
            for val, mult in zip(values, multipliers):
                accumulator += val * mult
                item_count += 1
            if item_count == 0:
                return 0.0
            return accumulator / item_count

        def compute_weighted(data, weights):
            total = 0.0
            n = 0
            for x, w in zip(data, weights):
                total += x * w
                n += 1
            if n == 0:
                return 0.0
            return total / n
    """)

    file_path = str(tmp_path / "dup.py")
    (tmp_path / "dup.py").write_text(source)

    scope_resolver = emend_core.PyScopeResolver(str(tmp_path))
    scope_resolver.index_file(file_path, source)

    subtrees = canonicalize_file_for_cache(file_path, source, scope_resolver)

    # Both functions should be candidates and have the same canonical_hash
    # because variable names are alpha-renamed.
    func_subtrees = [s for s in subtrees if s["root_kind"] == "function_definition"]
    assert len(func_subtrees) == 2
    assert func_subtrees[0]["canonical_hash"] == func_subtrees[1]["canonical_hash"]


# ---------------------------------------------------------------------------
# Phase 9: CLI + JSON output
# ---------------------------------------------------------------------------


class TestCLI:
    """Test the emend analyze dupes CLI command."""

    def test_cli_returns_exact_duplicate(self, tmp_path):
        """CLI text output names the duplicated helper functions."""
        from emend.duplicate import query_duplicates, format_duplicates_text

        _write_files(tmp_path, {
            "a.py": DUPLICATE_HELPER_A,
            "b.py": DUPLICATE_HELPER_B,
        })
        clusters = query_duplicates(str(tmp_path), mode="all", min_score=0.0)
        text = format_duplicates_text(clusters)
        assert "process_data" in text
        assert "handle_records" in text

    def test_json_output_roundtrips(self, tmp_path):
        """--json output is valid JSON with expected fields."""
        from emend.duplicate import query_duplicates, format_duplicates_json

        _write_files(tmp_path, {
            "a.py": DUPLICATE_HELPER_A,
            "b.py": DUPLICATE_HELPER_B,
        })
        clusters = query_duplicates(str(tmp_path), mode="all", min_score=0.0)
        json_str = format_duplicates_json(clusters)
        data = json.loads(json_str)
        assert isinstance(data, list)
        assert data, "expected the duplicated helpers to produce a cluster"
        members = {
            member["symbol"]
            for cluster in data
            for member in cluster["members"]
        }
        assert {"process_data", "handle_records"} <= members
        assert all("kind" in cluster for cluster in data)
        assert all("score" in cluster for cluster in data)


# ---------------------------------------------------------------------------
# Phase 9: Lint integration
# ---------------------------------------------------------------------------


class TestLintIntegration:
    """Test lint duplicate-code check."""

    def test_lint_emits_nothing_for_trivial(self, tmp_path):
        """Trivial duplicated snippets below threshold produce no violations."""
        from emend.lint import _check_duplicate_code, DuplicateCodeConfig

        _write_files(tmp_path, {
            "a.py": TRIVIAL_DUP,
        })

        config = DuplicateCodeConfig(
            enabled=True,
            min_lines=5,
            min_score=50.0,
        )
        violations = _check_duplicate_code(
            [str(tmp_path / "a.py")],
            config,
            str(tmp_path),
        )
        assert len(violations) == 0

    def test_lint_emits_warning_for_nontrivial(self, tmp_path):
        """A non-trivial duplicate across two files emits lint violations."""
        from emend.lint import _check_duplicate_code, DuplicateCodeConfig

        # Duplicate detection needs the copies in separate files.
        funcs = NON_TRIVIAL_DUP.split("\n\n\n")
        assert len(funcs) == 2
        _write_files(tmp_path, {
            "a.py": funcs[0] + "\n",
            "b.py": funcs[1] + "\n",
        })

        config = DuplicateCodeConfig(
            enabled=True,
            min_lines=3,
            min_score=0.0,
        )
        violations = _check_duplicate_code(
            [str(tmp_path / "a.py"), str(tmp_path / "b.py")],
            config,
            str(tmp_path),
        )
        assert len(violations) >= 1
        assert all(v.rule_name == "duplicate-code" for v in violations)


# ---------------------------------------------------------------------------
# Phase 11: Production heuristics
# ---------------------------------------------------------------------------


class TestProductionHeuristics:
    """Integration tests: suppressions are applied through query_duplicates."""

    def test_abstract_stubs_suppressed(self, tmp_path):
        """Abstract stubs are penalised below the score threshold while a
        genuine duplicate in the same project survives.

        Paired control: at a threshold that keeps the real duplicate, the
        stub-only clusters must be filtered out entirely.
        """
        from emend.duplicate import query_duplicates

        _write_files(tmp_path, {
            "real.py": NON_TRIVIAL_DUP,
            "stub.py": ABSTRACT_STUB,
        })
        clusters = query_duplicates(
            str(tmp_path), mode="exact", min_lines=1, min_score=100.0,
        )
        symbols = {m.symbol for c in clusters for m in c.members}
        # Positive control: the genuine duplicate survives.
        assert "validate_and_transform" in symbols
        assert "check_and_convert" in symbols
        # Negative control: the abstract-stub classes/methods are suppressed.
        assert not any(
            "BaseHandler" in s or "AnotherBase" in s for s in symbols
        )

    def test_constant_tables_distinguished(self, tmp_path):
        """Literal-preserving hashing distinguishes constant tables with different values."""
        from emend.duplicate import query_duplicates

        _write_files(tmp_path, {
            "a.py": CONSTANT_TABLE_A,
            "b.py": CONSTANT_TABLE_B,
        })

        clusters = query_duplicates(
            str(tmp_path), mode="exact", min_lines=2, min_score=0.0,
        )
        cross = [
            c for c in clusters
            if len({m.file for m in c.members}) > 1
        ]
        assert len(cross) == 0

    # The boilerplate heuristics run inside the native exact clustering
    # (``rust/src/duplicate.rs``).  They are exercised through
    # ``emend_core.cluster_exact_duplicates``, the entry point production uses:
    # two members with a given canonical form are clustered and the penalty is
    # read off the score, ``node_count * log2(max(unique_non_keywords + 1, 2))``
    # (+20 across files) minus the penalties; a cluster whose score reaches 0
    # is dropped.

    @staticmethod
    def _cluster(kind_seq, token_seq, node_count, *, symbol="", files=("a.py", "b.py")):
        from emend import emend_core

        subtree = {
            "start_line": 0, "end_line": 9, "total_lines": 10, "symbol": symbol,
            "root_kind": kind_seq[0], "node_count": node_count, "canonical_hash": "c" * 32,
            "score": 0.0, "kind_seq": list(kind_seq), "token_seq": list(token_seq),
        }
        by_file: dict[str, list[dict]] = {}
        for name in files:
            by_file.setdefault(name, []).append(dict(subtree))
        clusters = emend_core.cluster_exact_duplicates(list(by_file.items()), min_lines=1)
        assert len(clusters) <= 1
        return clusters[0] if clusters else None

    @staticmethod
    def _base_score(token_seq, node_count, *, cross_file=True):
        import math

        from emend.duplicate import _duplicate_config

        unique = len(set(token_seq) - _duplicate_config("python")["keywords"])
        return node_count * math.log2(max(unique + 1, 2)) + (20.0 if cross_file else 0.0)

    def _penalty(self, kind_seq, token_seq, node_count, **kwargs):
        cluster = self._cluster(kind_seq, token_seq, node_count, **kwargs)
        assert cluster is not None, "penalty swallowed the whole score; raise node_count"
        cross_file = len(set(kwargs.get("files", ("a.py", "b.py")))) > 1
        return self._base_score(token_seq, node_count, cross_file=cross_file) - cluster["score"]

    def test_heuristics_unit_stubs(self):
        """Abstract stubs and property wrappers are penalised by the native clustering."""
        ks = ("function_definition", "block", "raise_statement", "identifier")
        ts = ("def", "handle", "raise", "NotImplementedError")
        assert self._penalty(ks, ts, 2000) == pytest.approx(1000.0)
        # At a realistic size the stub cluster is suppressed outright.
        assert self._cluster(ks, ts, 20) is None

        ks2 = ("function_definition", "block", "return_statement", "attribute", "identifier", "identifier")
        ts2 = ("def", "name", "return", "self", ".", "name")
        assert self._penalty(ks2, ts2, 2000) == pytest.approx(500.0)
        assert self._cluster(ks2, ts2, 20) is None

    def test_abstract_stub_with_real_body_not_suppressed(self):
        """``NotImplementedError`` inside a body that also assigns is not a stub."""
        ks = ("function_definition", "block", "assignment", "raise_statement", "identifier")
        ts = ("def", "handle", "value", "=", "compute", "raise", "NotImplementedError")
        assert self._penalty(ks, ts, 2000) == pytest.approx(0.0)

    def test_trivial_validator_isinstance_suppressed(self):
        """isinstance validators (small if-statements) must be suppressed."""
        ks = ("if_statement", "call", "identifier", "raise_statement")
        ts = ("if", "isinstance", "x", "int", "raise", "TypeError")
        assert self._base_score(ts, 8) == pytest.approx(8 * 2.321928 + 20.0)
        assert self._cluster(ks, ts, 8) is None
        # The penalty only applies below 12 nodes.
        assert self._penalty(ks, ts, 12) == pytest.approx(0.0)

    def test_trivial_validator_non_isinstance_call_not_suppressed(self):
        """A small if-statement with a non-isinstance call must NOT be
        suppressed.  Regression: 'call' in kind_seq matched any function
        call, not just isinstance."""
        ks = ("if_statement", "call", "identifier", "block", "expression_statement")
        ts = ("if", "validate", "data", "process", "data")
        assert self._penalty(ks, ts, 8) == pytest.approx(0.0)
        assert self._cluster(ks, ts, 8)["score"] == pytest.approx(8 * 2.0 + 20.0)

    def test_init_self_assignment_penalised(self):
        """Bodies that are mostly ``self.x = x`` assignments are boilerplate."""
        ks = ("assignment", "assignment", "assignment", "identifier")
        ts = ("self", ".", "a", "=", "a", "b", "c")
        assert self._penalty(ks, ts, 2000) == pytest.approx(500.0)
        # Branching makes the body interesting again.
        branching = ks + ("if_statement",)
        assert self._penalty(branching, ts, 2000) == pytest.approx(0.0)
        # So does a body where assignments are the minority (2 of 5 kinds).
        diluted = ("assignment", "assignment", "call", "call", "identifier")
        assert self._penalty(diluted, ts, 2000) == pytest.approx(0.0)

    def test_dunder_boilerplate_penalised(self):
        """Small ``__repr__``-style dunders are penalised by symbol name."""
        ks = ("function_definition", "block", "return_statement", "call")
        ts = ("def", "__repr__", "return", "repr", "value")
        assert self._penalty(ks, ts, 2000, symbol="Foo.__repr__") == pytest.approx(400.0)
        assert self._penalty(ks, ts, 2000, symbol="__eq__") == pytest.approx(400.0)
        assert self._penalty(ks, ts, 2000, symbol="Foo.render") == pytest.approx(0.0)
        with_branch = ks + ("if_statement",)
        assert self._penalty(with_branch, ts, 2000, symbol="Foo.__repr__") == pytest.approx(0.0)

    def test_tiny_same_file_fragment_suppressed(self):
        """Fragments under 15 nodes that all live in one file are dropped."""
        ks = ("expression_statement", "call", "identifier", "argument_list")
        ts = ("log", "(", "alpha", "beta", "gamma", ")")
        assert self._cluster(ks, ts, 14, files=("a.py", "a.py")) is None
        assert self._penalty(ks, ts, 15, files=("a.py", "a.py")) == pytest.approx(0.0)
        assert self._penalty(ks, ts, 14, files=("a.py", "b.py")) == pytest.approx(0.0)

    def test_python_heuristics_do_not_apply_to_other_languages(self):
        """The suppressions describe Python protocols; other grammars keep the cluster."""
        ks = ("function_definition", "block", "raise_statement", "identifier")
        ts = ("def", "handle", "raise", "NotImplementedError")
        assert self._cluster(ks, ts, 20) is None
        assert self._cluster(ks, ts, 20, files=("a.ts", "b.ts")) is not None

    def test_min_score_filters_low_clusters(self, tmp_path):
        """min_score strictly removes clusters scoring below the threshold."""
        from emend.duplicate import query_duplicates

        _write_files(tmp_path, {"a.py": NON_TRIVIAL_DUP})
        all_clusters = query_duplicates(
            str(tmp_path), mode="exact", min_lines=1, min_score=0.0,
        )
        assert all_clusters
        maximum = max(c.score for c in all_clusters)
        assert query_duplicates(str(tmp_path), mode="exact", min_lines=1, min_score=maximum)
        assert query_duplicates(str(tmp_path), mode="exact", min_lines=1, min_score=maximum + 1) == []


# ---------------------------------------------------------------------------
# Bug: symbol_index misinterprets (line, col) as (start_line, end_line)
# ---------------------------------------------------------------------------


DUNDER_BOILERPLATE_DUP = '''\
class Foo:
    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return f"{self.__class__.__name__}({self.name})"

    def process(self):
        x = 1
        y = 2
        z = 3
        return x + y + z

class Bar:
    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return f"{self.__class__.__name__}({self.name})"

    def process(self):
        a = 1
        b = 2
        c = 3
        return a + b + c
'''


class TestSymbolIndexLineRanges:
    """Regression: symbol_index must use (start_line, end_line) not (start_line, col)."""

    def test_find_containing_symbol_uses_line_ranges(self, tmp_path):
        """_find_containing_symbol should find symbols for lines deep in a method.

        The bug: _build_qn_at returns def_loc[qn] = (start_line_0idx, col),
        but the destructuring treats col as end_line. Since col is usually 0-8,
        lines > col would never match the 'sl <= line <= el' check in
        _find_containing_symbol. Even when it does match, it matches the
        wrong symbol (a local variable instead of the enclosing function).
        """
        from emend.duplicate import _find_containing_symbol, _preparse_files

        src = '''\
class MyClass:
    def method_a(self):
        x = 1
        y = 2
        z = 3
        w = 4
        return x + y + z + w

    def method_b(self):
        a = 10
        b = 20
        return a + b
'''
        p = tmp_path / "test.py"
        p.write_text(src)

        _scope, file_data = _preparse_files([str(p)])
        _content, _tree, _qn_at, _def_loc, symbol_index = file_data[str(p)]

        # symbol_index should only contain class/function definitions with
        # proper (start_line, end_line) ranges — NOT local variables.
        # With the bug, symbol_index entries use column numbers as end_line,
        # and include local variables like x, y, z which pollute the lookup.
        sym_names = [qn for qn, _sl, _el in symbol_index]
        # Should contain the class and methods
        assert any("MyClass" in n and "method" not in n for n in sym_names), (
            f"Expected MyClass in symbol_index, got {sym_names}"
        )
        assert any("method_a" in n for n in sym_names), (
            f"Expected method_a in symbol_index, got {sym_names}"
        )
        # Should NOT contain local variables like x, y, z, w, a, b
        for qn, _sl, _el in symbol_index:
            leaf = qn.rsplit(".", 1)[-1]
            assert leaf not in ("x", "y", "z", "w", "a", "b", "self"), (
                f"symbol_index should not contain local variable '{qn}', "
                f"but it does. Full index: {symbol_index}"
            )

        # Verify line ranges are correct: method_a spans lines 1-6 (0-indexed)
        method_a_entries = [(qn, sl, el) for qn, sl, el in symbol_index
                           if "method_a" in qn and "method_b" not in qn]
        assert len(method_a_entries) >= 1
        _qn, sl, el = method_a_entries[0]
        assert el > sl, (
            f"end_line ({el}) should be > start_line ({sl}) for method_a. "
            f"If el is a column number, this indicates the bug."
        )
        assert el >= 6, (
            f"method_a's end_line should be >= 6 (0-indexed), got {el}. "
            f"This looks like a column number, not an end line."
        )

        # Line 5 (0-indexed) is deep inside method_a.
        # Should return method_a (or MyClass.method_a), not a local variable.
        sym = _find_containing_symbol(5, symbol_index)
        assert sym != "", (
            f"Expected to find containing symbol for line 5, but got empty string. "
            f"symbol_index={symbol_index}"
        )
        # Should be the method itself, not a local variable
        leaf = sym.rsplit(".", 1)[-1]
        assert leaf == "method_a", (
            f"Expected innermost symbol for line 5 to be 'method_a', "
            f"got '{sym}' (leaf='{leaf}')"
        )

    def test_dunder_boilerplate_suppressed_via_symbol_index(self, tmp_path):
        """Dunder boilerplate suppression needs symbol names from symbol_index.

        When symbol_index is broken, symbol names are wrong (e.g. local
        variable names instead of the enclosing function), so
        is_dunder_boilerplate() never fires, leading to false-positive
        duplicate clusters for trivial __repr__/__eq__ methods.
        """
        from emend.duplicate import query_duplicates

        _write_files(tmp_path, {"a.py": DUNDER_BOILERPLATE_DUP})

        clusters = query_duplicates(
            str(tmp_path), mode="exact", min_lines=1, min_score=0.0,
        )

        # With a working symbol_index, member.symbol should be the actual
        # enclosing class/method name, not a local variable.
        assert clusters
        for cluster in clusters:
            for member in cluster.members:
                assert member.symbol
                leaf = member.symbol.rsplit(".", 1)[-1]
                # symbol should never be a local variable or parameter
                assert leaf not in ("self", "name", "x", "y", "z", "a", "b", "c"), (
                    f"member.symbol is '{member.symbol}' which looks like a "
                    f"local variable, not an enclosing class/method. "
                    f"This indicates symbol_index is using col as end_line."
                )


# ---------------------------------------------------------------------------
# Bug: run_duplicate_code_check only inspects first cluster member
# ---------------------------------------------------------------------------


class TestDuplicateCheckFirstMemberBug:
    """run_duplicate_code_check uses cluster.members[:1], skipping other members."""

    def test_reports_violation_when_first_member_not_in_file_set(self, tmp_path):
        """If the first cluster member is NOT in the linted file set but a
        later member IS, the violation should still be reported."""
        from unittest.mock import patch, MagicMock
        from emend.checks.duplicates import run_duplicate_code_check, DuplicateCodeConfig

        member_a = MagicMock()
        member_a.file = str(tmp_path / "not_linted.py")
        member_a.start_line = 1

        member_b = MagicMock()
        member_b.file = str(tmp_path / "linted.py")
        member_b.start_line = 10

        cluster = MagicMock()
        cluster.members = [member_a, member_b]
        cluster.explanation = "exact duplicate"

        config = DuplicateCodeConfig(enabled=True, min_lines=1, min_score=0.0)

        with patch("emend.duplicate.query_duplicates", return_value=[cluster]):
            violations = run_duplicate_code_check(
                [str(tmp_path / "linted.py")],
                config,
                str(tmp_path),
            )

        assert len(violations) >= 1, (
            "Expected a violation for linted.py but got none — "
            "run_duplicate_code_check only checks the first cluster member"
        )


# ---------------------------------------------------------------------------
# Bug: duplicate-code config is never wired through run_checks
# ---------------------------------------------------------------------------


class TestDuplicateCodeViaRunChecks:
    """run_checks must honour the duplicate-code section of rules.yaml.

    The canonical key is ``duplicate-code`` (matching the rule name, the
    violation kind, and ``--kind duplicate-code``); ``duplicate`` is accepted
    as a legacy alias.
    """

    def test_canonical_duplicate_code_key(self, tmp_path):
        import yaml
        from emend.lint import load_duplicate_code_config

        config_dir = tmp_path / ".emend"
        config_dir.mkdir()
        config_file = config_dir / "rules.yaml"
        config_file.write_text(yaml.dump({
            "duplicate-code": {"enabled": True, "min-lines": 3},
        }))

        config = load_duplicate_code_config(str(config_file))
        assert config is not None
        assert config.enabled
        assert config.min_lines == 3

    def test_legacy_duplicate_key_still_accepted(self, tmp_path):
        import yaml
        from emend.lint import load_duplicate_code_config

        config_dir = tmp_path / ".emend"
        config_dir.mkdir()
        config_file = config_dir / "rules.yaml"
        config_file.write_text(yaml.dump({
            "duplicate": {"enabled": True, "min-lines": 4},
        }))

        config = load_duplicate_code_config(str(config_file))
        assert config is not None
        assert config.enabled
        assert config.min_lines == 4

    def test_duplicate_code_section_produces_violations(self, tmp_path):
        import yaml
        from emend.checks.engine import run_checks

        config_dir = tmp_path / ".emend"
        config_dir.mkdir()
        config_file = config_dir / "rules.yaml"
        config_file.write_text(yaml.dump({
            "duplicate": {
                "enabled": True,
                "min-lines": 3,
                "min-score": 0.0,
                "cross-file-only": True,
            },
        }))

        funcs = NON_TRIVIAL_DUP.split("\n\n\n")
        assert len(funcs) == 2
        (tmp_path / "a.py").write_text(funcs[0] + "\n")
        (tmp_path / "b.py").write_text(funcs[1] + "\n")

        violations = run_checks(
            [str(tmp_path / "a.py"), str(tmp_path / "b.py")],
            config=str(config_file),
            project_path=str(tmp_path),
        )
        dup = [v for v in violations if v.rule_name == "duplicate-code"]
        assert len(dup) >= 1, (
            "Expected duplicate-code violations from run_checks but got none — "
            "the duplicate section was not wired through"
        )
        assert all(v.kind == "duplicate-code" for v in dup)


# ---------------------------------------------------------------------------
# Malformed cached payloads
# ---------------------------------------------------------------------------
#
# ``dup_cache`` rows live in the analysed checkout and are untrusted.  A row
# that decodes but has the wrong shape used to raise ``KeyError``/``IndexError``
# from the Python clustering code; the native clustering must do the same and
# never panic (a ``PanicException`` is a ``BaseException`` and escapes every
# ``except Exception`` between here and the user).


class TestMalformedDuplicatePayloads:
    _SEQUENCE = {
        "function_qn": "f",
        "hashes": ["a", "b", "c", "d"],
        "line_ranges": [[0, 0], [1, 1], [2, 2], [3, 3]],
        "kinds": ["expression_statement"] * 4,
    }

    @staticmethod
    def _subtree(**changes):
        subtree = {
            "start_line": 0, "end_line": 5, "symbol": "f", "root_kind": "function_definition",
            "node_count": 40, "total_lines": 6, "canonical_hash": "h" * 32, "score": 100.0,
            "kind_seq": ["function_definition", "block"], "token_seq": ["a", "b", "c", "d", "e"],
        }
        subtree.update(changes)
        return {key: value for key, value in subtree.items() if value is not ...}

    @pytest.mark.parametrize("missing", ["start_line", "end_line", "node_count", "canonical_hash"])
    def test_exact_clustering_missing_key_is_a_key_error(self, missing):
        from emend import emend_core

        payloads = [
            ("a.py", [self._subtree(**{missing: ...})]),
            ("b.py", [self._subtree()]),
        ]
        with pytest.raises(KeyError, match=missing):
            emend_core.cluster_exact_duplicates(payloads)

    def test_exact_clustering_rejects_non_dict_and_wrong_types(self):
        from emend import emend_core

        with pytest.raises(TypeError):
            emend_core.cluster_exact_duplicates([("a.py", ["not a dict"])])
        with pytest.raises(TypeError):
            emend_core.cluster_exact_duplicates([("a.py", [self._subtree(start_line="x")])])
        with pytest.raises((TypeError, OverflowError)):
            emend_core.cluster_exact_duplicates([("a.py", [self._subtree(end_line=-1)])])

    def test_exact_clustering_survives_absurd_line_numbers(self):
        from emend import emend_core

        huge = 2**64 - 1
        payloads = [
            (name, [self._subtree(start_line=huge, end_line=huge, total_lines=3)])
            for name in ("a.py", "b.py")
        ]
        (cluster,) = emend_core.cluster_exact_duplicates(payloads)
        assert len(cluster["members"]) == 2

    @pytest.mark.parametrize("missing", ["file", "hashes", "line_ranges", "kinds"])
    def test_sequence_clustering_missing_key_is_a_key_error(self, missing):
        from emend import emend_core

        good = {"file": "a.py", **self._SEQUENCE}
        bad = {key: value for key, value in {"file": "b.py", **self._SEQUENCE}.items() if key != missing}
        with pytest.raises(KeyError, match=missing):
            emend_core.cluster_sequence_duplicates([good, bad])

    @pytest.mark.parametrize("line_ranges", [
        [[0], [1, 1], [2, 2], [3, 3]],     # an entry that is not a [start, end] pair
        [[0, 0], [1, 1], [2, 2], []],
        [[0, 0], [1, 1]],                  # fewer ranges than statements
    ])
    def test_sequence_clustering_short_line_ranges_is_an_index_error(self, line_ranges):
        from emend import emend_core

        seqs = [
            {"file": "a.py", **self._SEQUENCE},
            {"file": "b.py", **self._SEQUENCE, "line_ranges": line_ranges},
        ]
        with pytest.raises(IndexError):
            emend_core.cluster_sequence_duplicates(seqs, min_lines=1)

    def test_sequence_clustering_tolerates_kinds_shorter_than_hashes(self):
        """A short ``kinds`` list only lowers the score, as slicing it did in Python."""
        from emend import emend_core

        full = [
            {"file": name, **self._SEQUENCE} for name in ("a.py", "b.py")
        ]
        short = [dict(seq, kinds=[]) for seq in full]
        (expected,) = emend_core.cluster_sequence_duplicates(full, min_lines=1)
        (cluster,) = emend_core.cluster_sequence_duplicates(short, min_lines=1)
        assert cluster["members"] == expected["members"]
        # score = 10 per statement + 3 per distinct kind (+20 across files)
        assert expected["score"] == 4 * 10.0 + 3.0 + 20.0
        assert cluster["score"] == 4 * 10.0 + 20.0

    def test_sequence_clustering_skips_reversed_line_ranges(self):
        """``end < start`` gives a negative span, which is below any ``min_lines``."""
        from emend import emend_core

        seqs = [
            {"file": name, **self._SEQUENCE, "line_ranges": [[9, 0]] * 4}
            for name in ("a.py", "b.py")
        ]
        assert emend_core.cluster_sequence_duplicates(seqs, min_lines=1) == []

    @pytest.fixture
    def project_with_malformed_cache_row(self, tmp_path):
        import sqlite3

        from emend import cache_codec
        from emend.duplicate import DUP_CACHE_VERSION, _duplicate_cache_key
        from emend.transform import _cache_db_dir, warm_caches

        body = "".join(f"    total += compute({index})\n" for index in range(8))
        for name in ("first", "second"):
            (tmp_path / f"{name}.py").write_text(f"def {name}(total):\n{body}    return total\n")
        warm_caches(str(tmp_path), type_engine=None, build_duplicates=True)

        source = tmp_path / "first.py"
        row = cache_codec.encode({"subtrees": [{"symbol": "x"}], "sequences": []})
        with sqlite3.connect(_cache_db_dir(str(tmp_path)) / "parse.db") as db:
            assert db.execute(
                "UPDATE dup_cache SET data = ? WHERE hash = ? AND version = ?",
                (row, _duplicate_cache_key(str(source), source.read_text()), DUP_CACHE_VERSION),
            ).rowcount == 1
        return tmp_path

    def test_query_with_malformed_cache_row_raises_an_ordinary_error(
        self, project_with_malformed_cache_row,
    ):
        from emend.duplicate import query_duplicates

        with pytest.raises(KeyError):
            query_duplicates(str(project_with_malformed_cache_row), min_lines=3)

    def test_cli_reports_malformed_cache_row_as_an_error(self, project_with_malformed_cache_row):
        from typer.testing import CliRunner
        from emend.cli import app

        # A panic is a BaseException and would escape ``invoke`` altogether; the
        # command must fail with the ordinary exception it raised before the port.
        result = CliRunner().invoke(app, ["analyze", "dupes", str(project_with_malformed_cache_row)])
        assert result.exit_code == 1
        assert isinstance(result.exception, KeyError)

    def test_exact_clustering_handles_max_usize_end_line_without_overflow(self):
        from emend import emend_core

        max_u64 = (1 << 64) - 1
        entry = {
            "symbol": "f",
            "root_kind": "function_definition",
            "start_line": 0,
            "end_line": max_u64,
            "node_count": 20,
            "canonical_hash": "abc",
            "token_seq": ["a", "b", "c"],
        }
        # Missing total_lines and total_lines=0 must saturate, not overflow/panic.
        emend_core.cluster_exact_duplicates([("a.py", [entry]), ("b.py", [{**entry, "total_lines": 0}])])
