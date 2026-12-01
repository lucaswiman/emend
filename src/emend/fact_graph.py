"""Relational fact model for code invariants, backed by native SQLite + Rust.

Provides a unified, queryable graph of code facts (symbols, calls,
references, trace flows, types, imports, CFG blocks/edges, flow blobs)
extracted from a project's source tree using emend's tree-sitter
infrastructure.

The backing store is a normalized SQLite database accessed through Rust
(``emend_core.PyFactDb``), providing:
- Integer-interned file paths and qualified names
- Normalized ``WITHOUT ROWID`` tables with real secondary B-tree indexes
- Native Rust graph algorithms (dead code, transitive closures, impact, cascade)
- A built-in Rust semi-naive Datalog query engine for ``run_query()`` and
  declarative ``datalog`` policy checks
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import re
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable

from emend.analysis_extraction import _extract_file_facts, _normalize_qn
from emend.analysis_snapshot import (
    AnalysisSnapshot,
    CallFact,
    CfgBlockFact,
    CfgEdgeFact,
    DecoratorOnFact,
    DefUseFact,
    EntryPointDecoratorFact,
    EntryPointNameFact,
    ExtractedFile,
    ExportedSymbolFact,
    Fact,
    FileRevision,
    FileNamespaceFact,
    FlowEdgeFact,
    FlowEventFact,
    FuncSummaryFact,
    ImportFact,
    MethodCallFact,
    ReferenceFact,
    SourceLocFact,
    SymbolFact,
    TraceFlowFact,
    TypeFact,
)

if TYPE_CHECKING:
    from emend.policy import SequenceCheck

logger = logging.getLogger(__name__)

FACT_GRAPH_SCHEMA_VERSION = "14"

# File paths and qualified names are stored as integer ids in the ``intern``
# table. Ids count up from ``ID_BASE``, which is also the id of the empty
# string, so each is larger than any line, column, block or byte offset.
ID_BASE = 1 << 40


@dataclass(frozen=True)
class DeadSymbolFact(SymbolFact):
    """A query result, not a stored fact; empty causes identify a direct root."""

    root_causes: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Native SQLite FactDb client helpers
# ---------------------------------------------------------------------------

def _create_fact_db(
    db_path: str | None = None,
    *,
    read_only: bool = False,
    initialize_schema: bool = True,
    initialize_indexes: bool = True,
) -> Any:
    """Open the native Rust SQLite FactDb, in memory unless a path is given."""
    from emend.emend_core import PyFactDb

    return PyFactDb(
        db_path,
        read_only=read_only,
        initialize_schema=initialize_schema,
        initialize_indexes=initialize_indexes,
    )


_WRITE_METHODS = frozenset({
    "extract_and_replace_files",
    "remove_files",
    "put_relations",
    "replace_types",
    "publish_snapshot_data",
    "clear_snapshot_marker",
    "compact",
})


class _SharedGenerationClient:
    """FactDb proxy for a published generation visible to other readers.

    Read calls execute directly against the read-only SQLite handle. The first
    mutating call copies the generation to a private writable database first.
    """

    def __init__(self, graph: "FactGraph", client: Any) -> None:
        self._graph = graph
        self._client = client

    def run(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        *,
        read_only: bool = True,
        decode: bool = True,
    ) -> dict[str, Any]:
        if not read_only:
            return self._graph._private_client().run(
                query, params, read_only=False, decode=decode,
            )
        return self._client.run(query, params, read_only=True, decode=decode)

    def close(self) -> None:
        self._client.close()

    def __getattr__(self, name: str) -> Any:
        if name in _WRITE_METHODS:
            def _write(*args: Any, **kwargs: Any) -> Any:
                return getattr(self._graph._private_client(), name)(*args, **kwargs)
            return _write
        return getattr(self._client, name)


# ---------------------------------------------------------------------------
# Relation column metadata (for _literals_as_ids in run_query)
# ---------------------------------------------------------------------------

_RELATION_COLUMNS: dict[str, list[str]] = {
    "intern": ["text", "id"],
    "interned": ["id", "text"],
    "symbol": ["qualified_name", "file_path", "name", "kind", "line", "end_line", "parent"],
    "search_symbol": [
        "file_path", "module_qualified_name", "name", "qualified_name", "kind",
        "line", "end_line", "depth", "parent", "signature", "returns", "decorators",
    ],
    "call": ["caller_qn", "callee_qn", "file_path", "line", "col", "func_qn", "block_id"],
    "call_by_callee": ["callee_qn", "caller_qn", "file_path", "line", "col", "func_qn", "block_id"],
    "call_by_file": ["file_path", "caller_qn", "callee_qn", "line", "col", "func_qn", "block_id"],
    "reference": ["symbol_qn", "file_path", "line", "col", "ref_kind", "func_qn", "block_id"],
    "trace_flow": ["source_var", "sink_var", "label", "file_path", "func_qn", "source_line", "sink_line"],
    "type_binding": ["symbol_qn", "file_path", "line", "binding_kind", "type_str"],
    "import": ["importing_file", "imported_module", "imported_name", "line", "alias"],
    "cfg_edge": ["file_path", "func_qn", "from_block", "to_block", "edge_kind", "from_line", "to_line"],
    "flow_blob": ["file_path", "payload"],
    "def_use": ["file_path", "func_qn", "var_name", "kind", "def_block", "use_block", "def_line", "use_line", "def_col", "use_col"],
    "method_call": ["file_path", "func_qn", "receiver", "method", "block_id", "line"],
    "cfg_block": ["file_path", "func_qn", "block_id", "is_entry", "is_exit"],
    "decorator_on": ["symbol_qn", "decorator", "file_path"],
    "source_loc": ["file_path", "loc_kind", "loc_id", "line", "col", "end_line", "rel_line"],
    "func_summary": ["func_qn", "param_name", "file_path", "flows_to_return", "flows_to_sink", "sink_label"],
    "entry_point_decorator": ["decorator"],
    "entry_point_name": ["name"],
    "entry_point_prefix": ["prefix"],
    "exported_symbol": ["file_path", "qualified_name"],
    "file_revision": ["file_path", "content_hash", "language", "module_name", "origin", "version"],
    "file_namespace": ["file_path", "namespace"],
    "ref_by_block": ["file_path", "func_qn", "block_id", "symbol_qn"],
    "noncall_private_member_ref": ["file_path", "func_qn", "block_id", "member_name"],
    "reachable_block": ["file_path", "func_qn", "block_id"],
    "module_level_ref": ["symbol_qn", "file_path", "line"],
    "facts_meta": ["key", "value"],
}

_INTERNED_COLUMNS: dict[str, frozenset[str]] = {
    "symbol": frozenset({"qualified_name", "file_path", "parent"}),
    "search_symbol": frozenset({"file_path", "module_qualified_name", "parent"}),
    "call": frozenset({"caller_qn", "callee_qn", "file_path", "func_qn"}),
    "call_by_callee": frozenset({"callee_qn", "caller_qn", "file_path", "func_qn"}),
    "call_by_file": frozenset({"file_path", "caller_qn", "callee_qn", "func_qn"}),
    "reference": frozenset({"symbol_qn", "file_path", "func_qn"}),
    "trace_flow": frozenset({"file_path", "func_qn"}),
    "type_binding": frozenset({"symbol_qn", "file_path"}),
    "import": frozenset({"importing_file"}),
    "cfg_edge": frozenset({"file_path", "func_qn"}),
    "flow_blob": frozenset({"file_path"}),
    "def_use": frozenset({"file_path", "func_qn"}),
    "method_call": frozenset({"file_path", "func_qn"}),
    "cfg_block": frozenset({"file_path", "func_qn"}),
    "decorator_on": frozenset({"symbol_qn", "file_path"}),
    "source_loc": frozenset({"file_path"}),
    "func_summary": frozenset({"func_qn", "file_path"}),
    "exported_symbol": frozenset({"file_path", "qualified_name"}),
    "file_namespace": frozenset({"file_path"}),
    "ref_by_block": frozenset({"file_path", "func_qn", "symbol_qn"}),
    "noncall_private_member_ref": frozenset({"file_path", "func_qn"}),
    "reachable_block": frozenset({"file_path", "func_qn"}),
    "module_level_ref": frozenset({"symbol_qn", "file_path"}),
}

_STORED_ATOM = re.compile(r"\*(\w+)\s*([\[{])")
_CLOSERS = {"[": "]", "{": "}", "(": ")"}


def _string_end(text: str, start: int) -> int:
    """Index just past the string literal that opens at *start*."""
    quote, index = text[start], start + 1
    while index < len(text):
        if text[index] == "\\":
            index += 2
        elif text[index] == quote:
            return index + 1
        else:
            index += 1
    return len(text)


def _top_level(text: str, start: int, stop_at: str) -> int:
    """Index of the first of *stop_at* outside every bracket, string, and comment, or -1."""
    depth, index = 0, start
    while index < len(text):
        char = text[index]
        if char in "\"'":
            index = _string_end(text, index)
            continue
        if char == "#":
            newline = text.find("\n", index)
            index = len(text) if newline == -1 else newline + 1
            continue
        if depth == 0 and char in stop_at:
            return index
        if char in _CLOSERS:
            depth += 1
        elif char in "]})":
            depth -= 1
        index += 1
    return -1


def _sole_string_literal(value: str) -> tuple[int, int] | None:
    """Return ``(start, end)`` if *value* holds only one string literal plus whitespace/comments."""
    index, length = 0, len(value)
    while index < length:
        if value[index].isspace():
            index += 1
        elif value[index] == "#":
            newline = value.find("\n", index)
            index = length if newline == -1 else newline + 1
        else:
            break
    if index >= length or value[index] not in "\"'":
        return None
    end = _string_end(value, index)
    rest = end
    while rest < length:
        if value[rest].isspace():
            rest += 1
        elif value[rest] == "#":
            newline = value.find("\n", rest)
            rest = length if newline == -1 else newline + 1
        else:
            return None
    return index, end


def _literals_as_ids(script: str, id_of: Callable[[str], int]) -> str:
    """Write the id for a string literal that sits in an ``Id`` column."""
    pieces: list[str] = []
    index = 0
    while index < len(script):
        char = script[index]
        if char in "\"'":
            end = _string_end(script, index)
        elif char == "#":
            end = script.find("\n", index)
            end = len(script) if end == -1 else end
        else:
            atom = _STORED_ATOM.match(script, index) if char == "*" else None
            interned = _INTERNED_COLUMNS.get(atom.group(1)) if atom else None
            close = _top_level(script, atom.end(), _CLOSERS[atom.group(2)]) if interned else -1
            if close == -1:
                pieces.append(char)
                index += 1
                continue
            columns = _RELATION_COLUMNS[atom.group(1)]
            pieces.append(script[index:atom.end()])
            position, start = 0, atom.end()
            while start <= close:
                comma = _top_level(script, start, ",")
                stop = close if comma == -1 or comma > close else comma
                argument = script[start:stop]
                column, value = None, argument
                if atom.group(2) == "{":
                    name, colon, bound = argument.partition(":")
                    if colon and name.strip().isidentifier():
                        column, value = name.strip(), bound
                        pieces.append(name + colon)
                elif position < len(columns):
                    column = columns[position]
                span = _sole_string_literal(value) if column in interned else None
                if span is not None:
                    lit_start, lit_end = span
                    try:
                        text = ast.literal_eval(value[lit_start:lit_end])
                    except (SyntaxError, ValueError):
                        text = None
                    if isinstance(text, str):
                        value = value[:lit_start] + str(id_of(text)) + value[lit_end:]
                pieces.append(value)
                pieces.append(script[stop])
                position, start = position + 1, stop + 1
            end = close + 1
            index = end
            continue
        pieces.append(script[index:end])
        index = end
    return "".join(pieces)


# ---------------------------------------------------------------------------
# FactGraph — Native SQLite + Rust engine
# ---------------------------------------------------------------------------

class FactGraph:
    """Queryable store of code facts, backed by native SQLite + Rust."""

    def __init__(
        self,
        db_path: str | None = None,
        *,
        snapshot: AnalysisSnapshot | None = None,
        source_overrides: dict[str, str] | None = None,
        source_loader: Callable[[FileRevision], str | None] | None = None,
        initialize_schema: bool = True,
        initialize_indexes: bool = True,
        read_only: bool = False,
    ) -> None:
        self._db_path = db_path
        self._client = _create_fact_db(
            db_path,
            read_only=read_only,
            initialize_schema=initialize_schema,
            initialize_indexes=initialize_indexes,
        )
        self._privatize: Callable[[str], str] | None = None
        self._privatize_lock = threading.Lock()
        self._snapshot = snapshot
        self._source_overrides = dict(source_overrides or {})
        self._source_loader = source_loader
        self._close_unlinks_db = False
        self._revisions_by_path = {
            revision.file_path: revision for revision in snapshot.files
        } if snapshot is not None else {}

    def mark_shared(self, privatize: Callable[[str], str]) -> None:
        """Stop writing this graph's backing file; other readers can see it."""
        with self._privatize_lock:
            if self._privatize is None:
                self._client = _SharedGenerationClient(self, self._client)
            self._privatize = privatize

    def compact(self) -> None:
        """Repack database pages to full density."""
        self._client.compact()

    def _private_client(self) -> Any:
        """Move this graph to a private writable copy of its shared generation."""
        with self._privatize_lock:
            privatize = self._privatize
            if privatize is not None:
                private_path = privatize(str(self._db_path))
                old_client = self._client
                self._client = _create_fact_db(
                    private_path, read_only=False, initialize_schema=False,
                )
                self._db_path = private_path
                self._privatize = None
                try:
                    old_client.close()
                except Exception:
                    pass
            return self._client

    @property
    def snapshot(self) -> AnalysisSnapshot:
        """The immutable source generation this graph represents."""
        if self._snapshot is None:
            raise RuntimeError("FactGraph is not bound to an analysis snapshot")
        return self._snapshot

    def bind_snapshot(
        self,
        snapshot: AnalysisSnapshot,
        *,
        source_overrides: dict[str, str] | None = None,
        source_loader: Callable[[FileRevision], str | None] | None = None,
    ) -> None:
        """Bind this store to a successfully-published source generation."""
        self._snapshot = snapshot
        self._source_overrides = {
            str(Path(path).resolve()): content
            for path, content in (source_overrides or {}).items()
        }
        self._source_loader = source_loader
        self._revisions_by_path = {
            revision.file_path: revision for revision in snapshot.files
        }

    def source_text(self, file_path: str | Path) -> str:
        """Read source from this graph's overlay, falling back to disk."""
        resolved = str(Path(file_path).resolve())
        if resolved in self._source_overrides:
            return self._source_overrides[resolved]
        revision = self._revisions_by_path.get(resolved)
        try:
            content = Path(resolved).read_text(encoding="utf-8")
        except OSError:
            content = None
        if content is not None and (
            revision is None
            or hashlib.sha256(content.encode()).hexdigest() == revision.content_hash
        ):
            return content
        if revision is not None and self._source_loader is not None:
            preserved = self._source_loader(revision)
            if preserved is not None:
                return preserved
        if revision is None and content is None:
            raise FileNotFoundError(resolved)
        raise RuntimeError(f"source no longer matches snapshot: {resolved}")

    def stored_path(self, file_path: str | Path) -> str:
        """Return the canonical fact path for this graph's project."""
        resolved = Path(file_path).resolve()
        if self._snapshot is not None:
            try:
                return str(resolved.relative_to(Path(self._snapshot.project_root)))
            except ValueError:
                pass
        return str(resolved)

    def stored_paths_containing(self, fragment: str) -> list[str]:
        """Stored paths of the files whose absolute path contains *fragment*, ignoring case."""
        if self._snapshot is None:
            return []
        root = Path(self._snapshot.project_root)
        fragment = fragment.lower()
        paths = []
        for revision in self._snapshot.files:
            if fragment in revision.file_path.lower():
                try:
                    paths.append(str(Path(revision.file_path).relative_to(root)))
                except ValueError:
                    paths.append(revision.file_path)
        return paths

    def published_snapshot_id(self) -> str | None:
        """Return the generation marker stored alongside the fact relations."""
        try:
            return self._client.published_snapshot_id()
        except Exception:
            return None

    def published_snapshot(self, project_root: str | Path) -> AnalysisSnapshot | None:
        """Load the source inventory published with this graph."""
        try:
            data = self._client.published_snapshot_data(FACT_GRAPH_SCHEMA_VERSION)
        except Exception:
            return None
        if data is None:
            return None
        snapshot_id, ctx_id, rows = data
        revisions = tuple(
            FileRevision.create(
                project_root, row[0], row[1], row[2], row[3],
                origin=row[4], version=None if row[5] == -1 else row[5],
            )
            for row in rows
        )
        return AnalysisSnapshot(
            str(Path(project_root).resolve()), snapshot_id, revisions,
            analysis_context_id=ctx_id,
        )

    def publish_snapshot(self, snapshot: AnalysisSnapshot) -> None:
        """Mark a generation current after all relation mutations succeed."""
        revisions = [
            (
                revision.file_path,
                revision.content_hash,
                revision.language,
                revision.module_name,
                revision.origin,
                -1 if revision.version is None else revision.version,
            )
            for revision in snapshot.files
        ]
        self._client.publish_snapshot_data(
            FACT_GRAPH_SCHEMA_VERSION,
            snapshot.project_root,
            snapshot.snapshot_id,
            snapshot.analysis_context_id,
            revisions,
        )
        self.bind_snapshot(snapshot)

    def clear_snapshot_marker(self) -> None:
        """Make a graph unpublishable before an in-place delta starts."""
        self._client.clear_snapshot_marker()

    @property
    def client(self) -> Any:
        """Expose the underlying native FactDb client."""
        return self._client

    def run_query(self, cozoscript: str, *, decode: bool = True) -> dict[str, Any]:
        """Execute a read-only CozoScript/Datalog query and return the result dict."""
        script = _literals_as_ids(cozoscript, self._id)
        return self._client.run(script, read_only=True, decode=decode)

    def _id(self, text: str) -> int:
        return self._client.intern_ids([text])[0]

    def _ids(self, texts: Iterable[str]) -> list[int]:
        return self._client.intern_ids(list(texts))

    def _known_ids(self, texts: Iterable[str]) -> list[int]:
        return [ident for ident in self._ids(texts) if ident >= 0]

    def close(self) -> None:
        """Close the underlying database connection."""
        db_path = self._db_path if self._close_unlinks_db else None
        try:
            if self._client is not None:
                self._client.close()
            self._client = None
        except Exception:
            logger.debug("Failed to close FactDb client", exc_info=True)
        finally:
            if db_path is not None:
                try:
                    Path(db_path).unlink(missing_ok=True)
                except OSError:
                    logger.debug("Failed to remove detached graph %s", db_path,
                                 exc_info=True)

    # -- Helper for auto-registering file namespaces on manual writes -----

    @staticmethod
    def _auto_namespaces(file_paths: Iterable[str]) -> list[tuple[str, str]]:
        from emend.language_registry import detect_language
        unique = sorted(set(file_paths))
        return [(fp, detect_language(fp) or "") for fp in unique]

    # -- Mutation ---------------------------------------------------------

    def add_symbol(self, fact: SymbolFact) -> None:
        self.add_symbols_batch([fact])

    def add_call(self, fact: CallFact) -> None:
        self.add_calls_batch([fact])

    def add_reference(self, fact: ReferenceFact) -> None:
        self.add_references_batch([fact])

    def add_trace_flow(self, fact: TraceFlowFact) -> None:
        self.add_trace_flows_batch([fact])

    def add_type(self, fact: TypeFact) -> None:
        self.add_types_batch([fact])

    def add_types_batch(self, facts: list[TypeFact]) -> None:
        if not facts:
            return
        rows = [[f.symbol_qn, f.file_path, f.line, f.binding_kind, f.type_str] for f in facts]
        self._client.put_relations(
            {"type_binding": rows},
            auto_namespaces=self._auto_namespaces(f.file_path for f in facts),
        )

    def replace_types_batch(self, facts: list[TypeFact]) -> None:
        rows = [(f.symbol_qn, f.file_path, f.line, f.binding_kind, f.type_str) for f in facts]
        self._client.replace_types(rows)

    def add_trace_flows_batch(self, facts: list[TraceFlowFact]) -> None:
        if not facts:
            return
        rows = [
            [f.source_var, f.sink_var, f.label, f.file_path, f.func_qn,
             f.source_line, f.sink_line]
            for f in facts
        ]
        self._client.put_relations(
            {"trace_flow": rows},
            auto_namespaces=self._auto_namespaces(f.file_path for f in facts),
        )

    def add_import(self, fact: ImportFact) -> None:
        self.add_imports_batch([fact])

    def add_cfg_edge(self, fact: CfgEdgeFact) -> None:
        self.add_cfg_edges_batch([fact])

    def _flow_blobs(self, file_path: str | None = None) -> list[tuple[str, bytes]]:
        return self._client.flow_blobs(file_path)

    def _merge_flow_facts(
        self,
        events: dict[str, list[tuple]],
        edges: dict[str, list[tuple]],
    ) -> None:
        from emend import emend_core

        rows = []
        for file_path in sorted(events.keys() | edges.keys()):
            stored_events: list[tuple] = []
            stored_edges: list[tuple] = []
            for _path, payload in self._flow_blobs(file_path):
                stored_events, stored_edges = emend_core.decode_flow_facts(payload)
            rows.append([file_path, emend_core.encode_flow_facts(
                [*stored_events, *events.get(file_path, ())],
                [*stored_edges, *edges.get(file_path, ())],
            )])
        if rows:
            self._client.put_relations(
                {"flow_blob": rows},
                auto_namespaces=self._auto_namespaces(r[0] for r in rows),
            )

    def add_flow_event(self, fact: FlowEventFact) -> None:
        self.add_flow_events_batch([fact])

    def add_flow_events_batch(self, facts: list[FlowEventFact]) -> None:
        events: dict[str, list[tuple]] = {}
        for f in facts:
            events.setdefault(f.file_path, []).append((
                f.event_id, f.func_id, f.func_name, f.func_start, f.role,
                f.var, f.access_path, f.block, f.start_byte, f.end_byte,
                f.start_line, f.start_col, f.end_line, f.end_col, f.ordinal,
                f.call_id, f.arg_index, f.arg_name, f.text,
            ))
        self._merge_flow_facts(events, {})

    def add_flow_edge(self, fact: FlowEdgeFact) -> None:
        self.add_flow_edges_batch([fact])

    def add_flow_edges_batch(self, facts: list[FlowEdgeFact]) -> None:
        edges: dict[str, list[tuple]] = {}
        for f in facts:
            edges.setdefault(f.file_path, []).append(
                (f.from_event, f.to_event, f.edge_kind)
            )
        self._merge_flow_facts({}, edges)

    def add_def_use(self, fact: DefUseFact) -> None:
        self.add_def_uses_batch([fact])

    def namespace_for_file(self, file_path: str) -> str:
        ns = self._client.namespace_for_paths([file_path, self.stored_path(file_path)])
        if ns is not None:
            return ns
        from emend.language_registry import detect_language
        return detect_language(file_path) or ""

    def namespaces(self) -> list[str]:
        return self._client.namespaces()

    def namespace_lookup(self) -> Callable[[str], str]:
        namespaces = dict(self._client.file_namespaces())
        answered: dict[str, str] = {}

        def namespace_of(file_path: str) -> str:
            namespace = answered.get(file_path)
            if namespace is None:
                namespace = namespaces.get(file_path)
                if namespace is None:
                    namespace = namespaces.get(self.stored_path(file_path))
                if namespace is None:
                    from emend.language_registry import detect_language
                    namespace = detect_language(file_path) or ""
                answered[file_path] = namespace
            return namespace

        return namespace_of

    def add_file_namespace(self, fact: FileNamespaceFact) -> None:
        self._client.put_relations({"file_namespace": [[fact.file_path, fact.namespace]]})

    def _symbol_owner(self, qn: str, file_path: str) -> str:
        if file_path:
            return file_path
        owners = self._client.symbol_owners(qn)
        if len(owners) > 1:
            raise ValueError(f"Ambiguous symbol {qn!r}; provide file_path")
        return owners[0] if owners else ""

    def require_unambiguous_symbols(self, qnames, *, namespace=None) -> None:
        seen = set()
        namespace_of = self.namespace_lookup()
        for symbol in self.symbols():
            qn = symbol.qualified_name
            if qn not in qnames or (namespace is not None and
                                   namespace_of(symbol.file_path) != namespace):
                continue
            if qn in seen:
                raise ValueError(f"Ambiguous symbol {qn!r}; cannot plan a cascade")
            seen.add(qn)

    def add_symbols_batch(self, facts: list[SymbolFact]) -> None:
        if not facts:
            return
        rows = [[f.qualified_name, f.file_path, f.name, f.kind, f.line, f.end_line, f.parent or ""] for f in facts]
        self._client.put_relations(
            {"symbol": rows},
            auto_namespaces=self._auto_namespaces(f.file_path for f in facts),
        )

    def add_calls_batch(self, facts: list[CallFact]) -> None:
        if not facts:
            return
        rows = [[f.caller_qn, f.callee_qn, f.file_path, f.line, f.col, f.func_qn, f.block_id] for f in facts]
        self._client.put_relations(
            {"call": rows},
            auto_namespaces=self._auto_namespaces(f.file_path for f in facts),
        )

    def add_references_batch(self, facts: list[ReferenceFact]) -> None:
        if not facts:
            return
        rows = [[f.symbol_qn, f.file_path, f.line, f.col, f.ref_kind, f.func_qn, f.block_id, 0] for f in facts]
        self._client.put_relations(
            {"reference": rows},
            auto_namespaces=self._auto_namespaces(f.file_path for f in facts),
        )

    def add_imports_batch(self, facts: list[ImportFact]) -> None:
        if not facts:
            return
        rows = [[f.importing_file, f.imported_module, f.imported_name or "", f.line, f.alias or ""] for f in facts]
        self._client.put_relations(
            {"import": rows},
            auto_namespaces=self._auto_namespaces(f.importing_file for f in facts),
        )

    def add_cfg_edges_batch(self, facts: list[CfgEdgeFact]) -> None:
        if not facts:
            return
        rows = [[f.file_path, f.func_qn, f.from_block, f.to_block, f.edge_kind, f.from_line, f.to_line] for f in facts]
        self._client.put_relations(
            {"cfg_edge": rows},
            auto_namespaces=self._auto_namespaces(f.file_path for f in facts),
        )

    def add_def_uses_batch(self, facts: list[DefUseFact]) -> None:
        if not facts:
            return
        rows = [
            [f.file_path, f.func_qn, f.var_name, f.kind, f.def_block, f.use_block,
             f.def_line, f.def_col, f.use_line, f.use_col]
            for f in facts
        ]
        self._client.put_relations(
            {"def_use": rows},
            auto_namespaces=self._auto_namespaces(f.file_path for f in facts),
        )

    def add_cfg_block(self, fact: CfgBlockFact) -> None:
        self.add_cfg_blocks_batch([fact])

    def add_cfg_blocks_batch(self, facts: list[CfgBlockFact]) -> None:
        if not facts:
            return
        rows = [[f.file_path, f.func_qn, f.block_id, f.is_entry, f.is_exit] for f in facts]
        self._client.put_relations(
            {"cfg_block": rows},
            auto_namespaces=self._auto_namespaces(f.file_path for f in facts),
        )

    def add_method_call(self, fact: MethodCallFact) -> None:
        self.add_method_calls_batch([fact])

    def add_method_calls_batch(self, facts: list[MethodCallFact]) -> None:
        if not facts:
            return
        rows = [[f.file_path, f.func_qn, f.receiver, f.method, f.block_id, f.line] for f in facts]
        self._client.put_relations(
            {"method_call": rows},
            auto_namespaces=self._auto_namespaces(f.file_path for f in facts),
        )

    def add_decorator_on(self, fact: DecoratorOnFact) -> None:
        self.add_decorator_on_batch([fact])

    def add_decorator_on_batch(self, facts: list[DecoratorOnFact]) -> None:
        if not facts:
            return
        rows = [[f.symbol_qn, f.decorator, self._symbol_owner(f.symbol_qn, f.file_path)] for f in facts]
        self._client.put_relations(
            {"decorator_on": rows},
            auto_namespaces=self._auto_namespaces(r[2] for r in rows),
        )

    def add_source_loc(self, fact: SourceLocFact) -> None:
        self.add_source_locs_batch([fact])

    def add_source_locs_batch(self, facts: list[SourceLocFact]) -> None:
        if not facts:
            return
        rows = [[f.file_path, f.loc_kind, f.loc_id, f.line, f.col, f.end_line, f.rel_line] for f in facts]
        self._client.put_relations(
            {"source_loc": rows},
            auto_namespaces=self._auto_namespaces(f.file_path for f in facts),
        )

    def add_func_summary(self, fact: FuncSummaryFact) -> None:
        self.add_func_summaries_batch([fact])

    def add_func_summaries_batch(self, facts: list[FuncSummaryFact]) -> None:
        if not facts:
            return
        rows = [
            [f.func_qn, f.param_name, self._symbol_owner(f.func_qn, f.file_path),
             f.flows_to_return, f.flows_to_sink, f.sink_label]
            for f in facts
        ]
        self._client.put_relations(
            {"func_summary": rows},
            auto_namespaces=self._auto_namespaces(r[2] for r in rows),
        )

    def add_entry_point_decorator(self, fact: EntryPointDecoratorFact) -> None:
        self.add_entry_point_decorators_batch([fact])

    def add_entry_point_decorators_batch(self, facts: list[EntryPointDecoratorFact]) -> None:
        if not facts:
            return
        self._client.put_relations({"entry_point_decorator": [[f.decorator] for f in facts]})

    def add_entry_point_name(self, fact: EntryPointNameFact) -> None:
        self.add_entry_point_names_batch([fact])

    def add_entry_point_names_batch(self, facts: list[EntryPointNameFact]) -> None:
        if not facts:
            return
        self._client.put_relations({"entry_point_name": [[f.name] for f in facts]})

    def add_exported_symbol(self, fact: ExportedSymbolFact) -> None:
        self.add_exported_symbols_batch([fact])

    def add_exported_symbols_batch(
        self, facts: list[ExportedSymbolFact | tuple[str, str] | str]
    ) -> None:
        if not facts:
            return
        rows = [
            [fact.file_path, fact.qualified_name]
            if isinstance(fact, ExportedSymbolFact)
            else (["", fact] if isinstance(fact, str) else [fact[0], fact[1]])
            for fact in facts
        ]
        self._client.put_relations(
            {"exported_symbol": rows},
            auto_namespaces=self._auto_namespaces(r[0] for r in rows),
        )

    # -- Native Queries ---------------------------------------------------

    def symbols(
        self,
        name: str | None = None,
        kind: str | None = None,
        file_path: str | None = None,
    ) -> list[SymbolFact]:
        return [
            SymbolFact(
                file_path=r[0], name=r[1], qualified_name=r[2], kind=r[3],
                line=r[4], end_line=r[5], parent=r[6] if r[6] else None,
            )
            for r in self._client.symbols(name=name, kind=kind, file_path=file_path)
        ]

    def calls_from(self, caller_qn: str, *, namespace: str | None = None) -> list[CallFact]:
        return [
            CallFact(caller_qn=r[0], callee_qn=r[1], file_path=r[2], line=r[3],
                     col=r[4], func_qn=r[5], block_id=r[6])
            for r in self._client.calls(caller_qn=caller_qn, namespace=namespace)
        ]

    def calls_to(self, callee_qn: str, *, namespace: str | None = None) -> list[CallFact]:
        return [
            CallFact(caller_qn=r[0], callee_qn=r[1], file_path=r[2], line=r[3],
                     col=r[4], func_qn=r[5], block_id=r[6])
            for r in self._client.calls(callee_qn=callee_qn, namespace=namespace)
        ]

    def references_to(self, symbol_qn: str, *, namespace: str | None = None) -> list[ReferenceFact]:
        return [
            ReferenceFact(symbol_qn=r[0], file_path=r[1], line=r[2], col=r[3],
                          ref_kind=r[4], func_qn=r[5], block_id=r[6])
            for r in self._client.references(symbol_qn=symbol_qn, namespace=namespace)
        ]

    def trace_flows(
        self,
        label: str | None = None,
        file_path: str | None = None,
    ) -> list[TraceFlowFact]:
        return [
            TraceFlowFact(
                source_var=r[0], sink_var=r[1], label=r[2],
                file_path=r[3], func_qn=r[4], source_line=r[5], sink_line=r[6],
            )
            for r in self._client.trace_flows(label=label, file_path=file_path)
        ]

    def types_for(self, symbol_qn: str) -> list[TypeFact]:
        return [
            TypeFact(symbol_qn=r[0], type_str=r[1], file_path=r[2], line=r[3], binding_kind=r[4])
            for r in self._client.types_for(symbol_qn)
        ]

    def imports_by_file(self) -> dict[str, list[tuple[str, str | None]]]:
        imports: dict[str, list[tuple[str, str | None]]] = {}
        for file_path, module, name, _alias, _line in self._client.imports(None):
            imports.setdefault(file_path, []).append((module, name or None))
        return imports

    def imports_in(self, file_path: str) -> list[ImportFact]:
        return [
            ImportFact(
                importing_file=r[0],
                imported_module=r[1],
                imported_name=r[2] if r[2] else None,
                alias=r[3] if r[3] else None,
                line=r[4],
            )
            for r in self._client.imports(file_path)
        ]

    def files_importing_module(self, imported_module: str) -> list[str]:
        return self._client.files_importing_module(imported_module)

    def cfg_edges(
        self,
        func_qn: str | None = None,
        file_path: str | None = None,
    ) -> list[CfgEdgeFact]:
        return [
            CfgEdgeFact(
                file_path=r[0], func_qn=r[1], from_block=r[2],
                to_block=r[3], edge_kind=r[4], from_line=r[5], to_line=r[6],
            )
            for r in self._client.cfg_edges(func_qn=func_qn, file_path=file_path)
        ]

    def flow_events(
        self,
        file_path: str | None = None,
        func_id: str | None = None,
        role: str | None = None,
    ) -> list[FlowEventFact]:
        from emend import emend_core

        facts: list[FlowEventFact] = []
        for path, payload in self._flow_blobs(file_path):
            events = emend_core.decode_flow_events(payload)
            if func_id is not None:
                events = [event for event in events if event[1] == func_id]
            if role is not None:
                events = [event for event in events if event[4] == role]
            facts.extend(FlowEventFact(path, *event) for event in events)
        return facts

    def flow_edges(
        self,
        file_path: str | None = None,
        edge_kind: str | None = None,
    ) -> list[FlowEdgeFact]:
        from emend import emend_core

        facts: list[FlowEdgeFact] = []
        for path, payload in self._flow_blobs(file_path):
            edges = emend_core.decode_flow_edges(payload)
            if edge_kind is not None:
                edges = [edge for edge in edges if edge[2] == edge_kind]
            facts.extend(FlowEdgeFact(path, *edge) for edge in edges)
        return facts

    def def_uses(
        self,
        func_qn: str | None = None,
        var_name: str | None = None,
        file_path: str | None = None,
    ) -> list[DefUseFact]:
        return [
            DefUseFact(
                file_path=r[0], func_qn=r[1], var_name=r[2],
                kind=r[3], def_block=r[4], use_block=r[5],
                def_line=r[6], def_col=r[7], use_line=r[8], use_col=r[9],
            )
            for r in self._client.def_uses(func_qn=func_qn, var_name=var_name, file_path=file_path)
        ]

    def method_calls(
        self,
        func_qn: str | None = None,
        file_path: str | None = None,
    ) -> list[MethodCallFact]:
        return [
            MethodCallFact(
                file_path=r[0], func_qn=r[1], receiver=r[2],
                method=r[3], block_id=r[4], line=r[5],
            )
            for r in self._client.method_calls(func_qn=func_qn, file_path=file_path)
        ]

    def cfg_blocks(self, func_qn: str | None = None, file_path: str | None = None) -> list[CfgBlockFact]:
        return [
            CfgBlockFact(file_path=r[0], func_qn=r[1], block_id=r[2],
                         is_entry=r[3], is_exit=r[4])
            for r in self._client.cfg_blocks(func_qn=func_qn, file_path=file_path)
        ]

    def decorators_on(self, symbol_qn: str) -> list[DecoratorOnFact]:
        return [
            DecoratorOnFact(symbol_qn=r[0], decorator=r[1], file_path=r[2])
            for r in self._client.decorators_on(symbol_qn)
        ]

    def source_locs(self, loc_id: str | None = None, loc_kind: str | None = None) -> list[SourceLocFact]:
        return [
            SourceLocFact(file_path=r[0], loc_kind=r[1], loc_id=r[2],
                          line=r[3], col=r[4], end_line=r[5], rel_line=r[6])
            for r in self._client.source_locs(loc_id=loc_id, loc_kind=loc_kind)
        ]

    def func_summaries(self, func_qn: str | None = None) -> list[FuncSummaryFact]:
        return [
            FuncSummaryFact(func_qn=r[0], param_name=r[1], flows_to_return=r[2],
                            flows_to_sink=r[3], sink_label=r[4], file_path=r[5])
            for r in self._client.func_summaries(func_qn)
        ]

    def exported_symbols(
        self,
        file_path: str | None = None,
        qualified_name: str | None = None,
    ) -> list[ExportedSymbolFact]:
        return [
            ExportedSymbolFact(file_path=r[0], qualified_name=r[1])
            for r in self._client.exported_symbols(file_path=file_path, qualified_name=qualified_name)
        ]

    def search_symbols(
        self,
        *,
        name_pattern: str | None = None,
        kind: str | None = None,
        file_path: str | None = None,
        qualified_name: str | None = None,
        limit: int = 0,
    ) -> list[tuple]:
        return self._client.search_symbols(
            name_pattern=name_pattern,
            kind=kind,
            file_path=file_path,
            qualified_name=qualified_name,
            limit=limit,
        )

    def lookup_search_symbol_mqn(
        self, file_path: str, local_qn: str, name: str | None = None,
    ) -> list[str]:
        return self._client.lookup_search_symbol_mqn(file_path, local_qn, name)

    def all_search_symbol_local_names(self) -> list[tuple[str, str, str]]:
        return self._client.all_search_symbol_local_names()

    def resolve_location(self, file_path: str, line: int) -> tuple[str, int]:
        from emend.location_resolver import LocationResolver

        resolver = LocationResolver.from_fact_graph(self, file_path=file_path)
        loc = resolver.resolve(file_path, line)
        return loc.func_qn, loc.block_id

    # -- Native Rust Graph Algorithms -------------------------------------

    def transitive_callers(self, symbol_qn: str, max_depth: int | None = None) -> set[str]:
        if max_depth is not None and max_depth <= 0:
            return set()
        return set(self._client.transitive_callers(symbol_qn, max_depth=max_depth))

    def transitive_callees(self, symbol_qn: str) -> set[str]:
        return set(self._client.transitive_callees(symbol_qn))

    @staticmethod
    def _datalog_quote(value: str | int) -> str:
        if isinstance(value, str):
            return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"
        return str(value)

    @staticmethod
    def _inline_relation(
        name: str,
        columns: list[str],
        rows: list[tuple[str | int, ...]],
    ) -> str:
        header = ", ".join(columns)
        if not rows:
            return f"{name}[{header}] <- []\n"
        quote = FactGraph._datalog_quote
        values = ", ".join(
            "[" + ", ".join(quote(value) for value in row) + "]"
            for row in rows
        )
        return f"{name}[{header}] <- [{values}]\n"

    def dead_code(self, entry_kinds: set[str] | None = None) -> list[SymbolFact]:
        return [
            SymbolFact(
                file_path=r[0], name=r[1], qualified_name=r[2],
                kind=r[3], line=r[4], end_line=r[5],
                parent=r[6] if r[6] else None,
            )
            for r in self._client.unreferenced_symbols(None)
        ]

    def entry_point_qualified_names(
        self,
        *,
        namespace: str | None = None,
        entry_point_decorators: list[str] | None = None,
        entry_point_names: list[str] | None = None,
        entry_point_prefixes: list[str] | None = None,
        entry_point_qualified_names: list[str] | None = None,
    ) -> set[str]:
        return set(self._client.entry_point_qualified_names(
            list(entry_point_decorators or ()),
            list(entry_point_names or ()),
            list(entry_point_prefixes or ()),
            list(entry_point_qualified_names or ()),
            namespace=namespace,
        ))

    def dead_code_unified(
        self,
        entry_point_decorators: list[str] | None = None,
        entry_point_names: list[str] | None = None,
        exclude_reference_paths: list[str] | None = None,
        exclude_reference_segments: list[str] | None = None,
        exclude_reference_files: list[str] | None = None,
        entry_point_prefixes: list[str] | None = None,
        entry_point_qualified_names: list[str] | None = None,
        include_transitive: bool = False,
        namespace: str | None = None,
    ) -> tuple[list[DeadSymbolFact], list[CfgBlockFact]]:
        dead_rows, unreach_rows = self._client.dead_code_unified(
            list(entry_point_decorators or ()),
            list(entry_point_names or ()),
            list(entry_point_prefixes or ()),
            list(entry_point_qualified_names or ()),
            list(exclude_reference_files or ()),
            list(exclude_reference_paths or ()),
            list(exclude_reference_segments or ()),
            bool(include_transitive),
            namespace=namespace,
        )
        dead_symbols = [
            DeadSymbolFact(
                file_path=r[0], name=r[1], qualified_name=r[2],
                kind=r[3], line=r[4], end_line=r[5],
                parent=r[6] if r[6] else None,
                root_causes=tuple(sorted(r[7])),
            )
            for r in dead_rows
        ]
        unreachable_blocks = [
            CfgBlockFact(
                file_path=r[0], func_qn=r[1], block_id=r[2],
                is_entry=r[3], is_exit=r[4],
            )
            for r in unreach_rows
        ]
        return dead_symbols, unreachable_blocks

    def unreachable_blocks_datalog(self, func_qn: str | None = None) -> list[CfgBlockFact]:
        return [
            CfgBlockFact(
                file_path=r[0], func_qn=r[1], block_id=r[2],
                is_entry=r[3], is_exit=r[4],
            )
            for r in self._client.unreachable_blocks(func_qn)
        ]

    def impact_closure(
        self,
        changed_qns: set[str],
        max_depth: int = 10,
    ) -> dict[str, Any]:
        if not changed_qns or max_depth <= 0:
            return {"impacted": set(), "edges": []}
        edges = self._client.impact_closure(sorted(changed_qns), int(max_depth))
        impacted = {caller for caller, _callee in edges}
        return {"impacted": impacted, "edges": edges}

    def impact_with_selectors(
        self,
        changed_ns_mqns: list[tuple[str, str]],
        max_depth: int = 10,
    ) -> list[tuple[str, str, str, str, str]]:
        return self._client.impact_with_selectors(changed_ns_mqns, int(max_depth))

    def cascade_dead(
        self,
        initial_deletes: set[str],
        exclude_entry_points: bool = True,
        *, namespace: str | None = None,
    ) -> list[SymbolFact]:
        if not initial_deletes:
            return []
        self.require_unambiguous_symbols(initial_deletes, namespace=namespace)
        rows = self._client.cascade_dead(sorted(initial_deletes), namespace=namespace)
        self.require_unambiguous_symbols({r[2] for r in rows}, namespace=namespace)
        return [
            SymbolFact(
                file_path=r[0], name=r[1], qualified_name=r[2],
                kind=r[3], line=r[4], end_line=r[5],
                parent=r[6] if r[6] else None,
            )
            for r in rows
        ]

    def cascade_step(
        self, deleted_qns: list[str], namespace: str,
    ) -> list[tuple[str, str, str, str, int]]:
        return self._client.cascade_step(deleted_qns, namespace)

    def unreferenced_symbols(
        self,
        exclude_qns: set[str] | None = None,
        kinds: set[str] | None = None,
    ) -> list[SymbolFact]:
        rows = self._client.unreferenced_symbols(
            sorted(exclude_qns) if exclude_qns else None
        )
        facts = [
            SymbolFact(
                file_path=r[0], name=r[1], qualified_name=r[2],
                kind=r[3], line=r[4], end_line=r[5],
                parent=r[6] if r[6] else None,
            )
            for r in rows
        ]
        if kinds:
            facts = [f for f in facts if f.kind in kinds]
        return facts

    def refs_datalog(
        self,
        symbol_qn: str,
        writes_only: bool = False,
        reads_only: bool = False,
        calls_only: bool = False,
        include_definition: bool = True,
        include_imports: bool = True,
        namespace: str | None = None,
    ) -> list[ReferenceFact]:
        return [
            ReferenceFact(
                symbol_qn=r[0], file_path=r[1], line=r[2], col=r[3],
                ref_kind=r[4], func_qn=r[5], block_id=r[6],
            )
            for r in self._client.references(
                symbol_qn=symbol_qn,
                writes_only=writes_only,
                reads_only=reads_only,
                calls_only=calls_only,
                include_definition=include_definition,
                include_imports=include_imports,
                namespace=namespace,
            )
        ]

    def reference_locations(
        self, symbol_qn: str, *, ref_kind: str | None = None, limit: int | None = None,
    ) -> list[tuple[str, int, int, str]]:
        return self._client.reference_locations(symbol_qn, ref_kind=ref_kind, limit=limit)

    def qualified_names_of(self, name: str) -> list[str]:
        return self._client.qualified_names_of(name)

    def references_to_names_containing(
        self, fragment: str, *, limit: int, file_paths: Iterable[str] | None = None,
    ) -> list[tuple[str, str, int, int, str]]:
        return self._client.references_to_names_containing(
            fragment,
            limit=int(limit),
            file_paths=list(file_paths) if file_paths is not None else None,
        )

    def referenced_names_containing(
        self, fragments: str | Iterable[str], *, limit: int,
    ) -> list[str]:
        frags = [fragments] if isinstance(fragments, str) else list(fragments)
        return self._client.referenced_names_containing(frags, limit=int(limit))

    def reference_count(self) -> int:
        return int(self._client.reference_count())

    def callers_datalog(self, symbol_qn: str, *, namespace: str | None = None) -> list[CallFact]:
        return self.calls_to(symbol_qn, namespace=namespace)

    def callees_datalog(self, func_qn: str, *, namespace: str | None = None) -> list[CallFact]:
        return self.calls_from(func_qn, namespace=namespace)

    def graph_datalog(self, file_path: str | None = None) -> list[tuple[str, str]]:
        return self._client.graph_edges(file_path)

    # -- Generic query & serialization ------------------------------------

    def _fact_accessors(self) -> list[Callable[[], list[Fact]]]:
        return [
            self.symbols,
            self._all_calls,
            self._all_references,
            self.trace_flows,
            self._all_types,
            self._all_imports,
            self._all_cfg_edges,
            self._all_def_uses,
            self._all_method_calls,
            self._all_cfg_blocks,
            self._all_decorator_on,
            self._all_source_locs,
            self._all_func_summaries,
            self._all_entry_point_decorators,
            self._all_entry_point_names,
            self._all_exported_symbols,
            self.flow_events,
            self.flow_edges,
            self._all_file_namespaces,
        ]

    def query(self, predicate: Callable[[Fact], bool]) -> list[Fact]:
        results: list[Fact] = []
        for accessor in self._fact_accessors():
            results.extend(fact for fact in accessor() if predicate(fact))
        return results

    def _all_calls(self) -> list[CallFact]:
        return [
            CallFact(caller_qn=r[0], callee_qn=r[1], file_path=r[2], line=r[3],
                     col=r[4], func_qn=r[5], block_id=r[6])
            for r in self._client.calls(None, None, None)
        ]

    def _all_references(self) -> list[ReferenceFact]:
        return [
            ReferenceFact(symbol_qn=r[0], file_path=r[1], line=r[2], col=r[3],
                          ref_kind=r[4], func_qn=r[5], block_id=r[6])
            for r in self._client.references(None)
        ]

    def _all_types(self) -> list[TypeFact]:
        return [
            TypeFact(symbol_qn=r[0], type_str=r[1], file_path=r[2], line=r[3], binding_kind=r[4])
            for r in self._client.types_for(None)
        ]

    def _all_imports(self) -> list[ImportFact]:
        return [
            ImportFact(
                importing_file=r[0], imported_module=r[1],
                imported_name=r[2] if r[2] else None,
                alias=r[3] if r[3] else None, line=r[4],
            )
            for r in self._client.imports(None)
        ]

    def _all_cfg_edges(self) -> list[CfgEdgeFact]:
        return self.cfg_edges()

    def _all_def_uses(self) -> list[DefUseFact]:
        return self.def_uses()

    def _all_method_calls(self) -> list[MethodCallFact]:
        return self.method_calls()

    def _all_cfg_blocks(self) -> list[CfgBlockFact]:
        return self.cfg_blocks()

    def _all_decorator_on(self) -> list[DecoratorOnFact]:
        return [
            DecoratorOnFact(symbol_qn=r[0], decorator=r[1], file_path=r[2])
            for r in self._client.decorators_on(None)
        ]

    def _all_source_locs(self) -> list[SourceLocFact]:
        return self.source_locs()

    def _all_func_summaries(self) -> list[FuncSummaryFact]:
        return self.func_summaries()

    def _all_entry_point_decorators(self) -> list[EntryPointDecoratorFact]:
        return [EntryPointDecoratorFact(decorator=d) for d in self._client.entry_point_decorators()]

    def _all_entry_point_names(self) -> list[EntryPointNameFact]:
        return [EntryPointNameFact(name=n) for n in self._client.entry_point_names()]

    def _all_exported_symbols(self) -> list[ExportedSymbolFact]:
        return self.exported_symbols()

    def _all_file_namespaces(self) -> list[FileNamespaceFact]:
        return [FileNamespaceFact(fp, ns) for fp, ns in self._client.file_namespaces()]

    def to_json(self) -> str:
        def _tag(fact: Fact) -> dict[str, Any]:
            d = asdict(fact)  # type: ignore[arg-type]
            d["_type"] = type(fact).__name__
            return d

        data: list[dict[str, Any]] = []
        for accessor in self._fact_accessors():
            data.extend(_tag(fact) for fact in accessor())
        return json.dumps(data, indent=2)

    @classmethod
    def from_json(cls, json_str: str) -> FactGraph:
        graph = cls()
        flow_events: list[FlowEventFact] = []
        flow_edges: list[FlowEdgeFact] = []
        _TYPE_MAP: dict[str, tuple[type, Callable[..., None]]] = {
            "SymbolFact": (SymbolFact, graph.add_symbol),
            "CallFact": (CallFact, graph.add_call),
            "ReferenceFact": (ReferenceFact, graph.add_reference),
            "TraceFlowFact": (TraceFlowFact, graph.add_trace_flow),
            "TypeFact": (TypeFact, graph.add_type),
            "ImportFact": (ImportFact, graph.add_import),
            "CfgEdgeFact": (CfgEdgeFact, graph.add_cfg_edge),
            "FlowEventFact": (FlowEventFact, flow_events.append),
            "FlowEdgeFact": (FlowEdgeFact, flow_edges.append),
            "DefUseFact": (DefUseFact, graph.add_def_use),
            "MethodCallFact": (MethodCallFact, graph.add_method_call),
            "CfgBlockFact": (CfgBlockFact, graph.add_cfg_block),
            "DecoratorOnFact": (DecoratorOnFact, graph.add_decorator_on),
            "SourceLocFact": (SourceLocFact, graph.add_source_loc),
            "FuncSummaryFact": (FuncSummaryFact, graph.add_func_summary),
            "EntryPointDecoratorFact": (EntryPointDecoratorFact, graph.add_entry_point_decorator),
            "EntryPointNameFact": (EntryPointNameFact, graph.add_entry_point_name),
            "ExportedSymbolFact": (ExportedSymbolFact, graph.add_exported_symbol),
            "FileNamespaceFact": (FileNamespaceFact, graph.add_file_namespace),
        }

        for entry in json.loads(json_str):
            type_name = entry.pop("_type", None)
            if type_name not in _TYPE_MAP:
                logger.warning("Unknown fact type in JSON: %s", type_name)
                continue
            fact_cls, adder = _TYPE_MAP[type_name]
            if type_name == "ExportedSymbolFact":
                entry.setdefault("file_path", "")
            adder(fact_cls(**entry))
        graph.add_flow_events_batch(flow_events)
        graph.add_flow_edges_batch(flow_edges)
        return graph

    # -- Incremental update / removal -------------------------------------

    def remove_files(self, file_paths: list[str]) -> None:
        if file_paths:
            self._client.remove_files(list(file_paths))

    def extract_and_replace_files(
        self,
        inventory: list[tuple[str, str, str]],
        changed_files: list[tuple[str, str, str, str, str, str, str, str, str, str]],
        removed_paths: list[str],
        *,
        bulk_cold: bool = False,
    ) -> list[tuple[str, list[tuple[str, str | None]]]]:
        return self._client.extract_and_replace_files(
            inventory, changed_files, removed_paths, bulk_cold=bulk_cold,
        )

    def replace_extracted(
        self,
        extracted_files: list[ExtractedFile],
        *,
        stored_paths: list[str],
    ) -> None:
        """Replace path-owned rows using precomputed extraction artifacts."""
        key_to_relation = {
            "fg_sym": "symbol",
            "search_sym": "search_symbol",
            "dec": "decorator_on",
            "fg_refs": "reference",
            "calls": "call",
            "cfg_blocks": "cfg_block",
            "cfg_edges": "cfg_edge",
            "flow_blob": "flow_blob",
            "def_uses": "def_use",
            "method_calls": "method_call",
            "source_locs": "source_loc",
            "imports": "import",
            "noncall_private_member_refs": "noncall_private_member_ref",
            "exported_qns": "exported_symbol",
            "reachable_blocks": "reachable_block",
            "file_namespace": "file_namespace",
        }
        data: dict[str, list[list[Any]]] = {}
        for extracted in extracted_files:
            sym_defs = {
                (r[0], r[1], r[4])
                for r in extracted.rows.get("fg_sym", ())
            }
            for key, relation in key_to_relation.items():
                rel_rows = extracted.rows.get(key)
                if not rel_rows:
                    continue
                if key == "fg_refs":
                    data.setdefault(relation, []).extend(
                        r if len(r) > 7 else [*r, int((r[0], r[1], r[2]) in sym_defs)]
                        for r in rel_rows
                    )
                else:
                    data.setdefault(relation, []).extend(rel_rows)
        if not data and not stored_paths:
            return
        self._client.put_relations(
            data,
            remove_paths=list(stored_paths) if stored_paths else None,
        )

    def update_files(
        self,
        file_list: list[tuple[str, str]],
        language: str = "python",
        *,
        project_root: str | None = None,
        resolver_root: str | None = None,
    ) -> None:
        resolved_project_root = Path(project_root).resolve() if project_root else None

        def stored_path(file_path: str) -> str:
            resolved = Path(file_path).resolve()
            if resolved_project_root is not None:
                try:
                    return str(resolved.relative_to(resolved_project_root))
                except ValueError:
                    pass
            return str(resolved)

        from emend.analysis_linking import ModuleCatalog, link_extracted_files
        from emend.analysis_snapshot import FileRevision
        from emend.language_registry import (
            detect_language,
            get_module_separator,
            registry_and_config_snapshots,
        )

        extracted_files = []
        revisions = []
        for abs_file_path, content in file_list:
            rel_path = stored_path(abs_file_path)
            from emend.project_config import module_name_for_file

            root = resolved_project_root or Path(abs_file_path).resolve().parent
            registry, configs = registry_and_config_snapshots(root)
            file_language = detect_language(abs_file_path, registry=registry) or language
            config = configs[file_language]
            module_name = (
                module_name_for_file(
                    abs_file_path, root, language=file_language,
                    module_separator=get_module_separator(file_language, config),
                )
                if resolved_project_root is not None
                else Path(abs_file_path).stem
            )
            revision = FileRevision.create(
                root, abs_file_path, hashlib.sha256(content.encode()).hexdigest(),
                file_language, module_name, analysis_config=config,
            )
            revisions.append(revision)
            extracted_files.append(_extract_file_facts(
                revision, rel_path, content,
            ))
        extracted_files = link_extracted_files(
            extracted_files, ModuleCatalog.from_revisions(revisions)
        )
        self.replace_extracted(
            extracted_files,
            stored_paths=[stored_path(fp) for fp, _ in file_list],
        )

    @classmethod
    def build_from_files(
        cls,
        file_paths: list[str],
        language: str = "python",
        db_path: str | None = None,
    ) -> FactGraph:
        graph = cls(db_path=db_path)

        file_list: list[tuple[str, str]] = []
        for abs_file_path in file_paths:
            try:
                content = Path(abs_file_path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                logger.debug("Could not read %s", abs_file_path, exc_info=True)
                continue
            file_list.append((abs_file_path, content))

        if file_list:
            graph.update_files(file_list, language=language)

        return graph

    @classmethod
    def build_from_project(
        cls,
        project_path: str,
        language: str | None = None,
        db_path: str | None = None,
        languages: list[str] | None = None,
        include_types: bool = True,
    ) -> FactGraph:
        from emend.fact_graph_compat import build_from_project

        return build_from_project(
            cls, project_path, language, db_path, languages, include_types
        )


# ---------------------------------------------------------------------------
# Predicate helpers & sequence rule compiler
# ---------------------------------------------------------------------------

def flows_from(source_pattern: str) -> Callable[[Fact], bool]:
    compiled = re.compile(source_pattern)

    def _predicate(fact: Fact) -> bool:
        return isinstance(fact, TraceFlowFact) and compiled.search(fact.source_var) is not None

    return _predicate


def flows_to(sink_pattern: str) -> Callable[[Fact], bool]:
    compiled = re.compile(sink_pattern)

    def _predicate(fact: Fact) -> bool:
        return isinstance(fact, TraceFlowFact) and compiled.search(fact.sink_var) is not None

    return _predicate


def _parse_effect(effect_str: str) -> tuple[str, str] | None:
    m = re.match(r"(writes|reads)\(\$(\w+)\)", effect_str)
    if m:
        return m.group(1), m.group(2)
    return None


def _compile_sequence_query(
    check: "SequenceCheck",
    step_locations: dict[str, list[tuple[str, str, int, int, dict[str, str]]]],
    blocker_locations: dict | None = None,
) -> str | None:
    """Join occurrence-local captures and CFG paths without losing their origin."""
    if errors := check.contract_errors():
        raise ValueError("; ".join(errors))
    steps = check.sequence
    if len(steps) < 2:
        return None

    rules: list[str] = []
    keys: list[list[str]] = []
    origins: dict[str, int] = {}
    effects: dict[int, tuple[str, str]] = {}
    for i, step in enumerate(steps):
        locs = step_locations.get(step.bind, [])
        if step.effect:
            parsed = _parse_effect(step.effect)
            if parsed is None or parsed[1] not in origins:
                return None
            effects[i] = parsed
            names = [parsed[1]]
        else:
            if not locs:
                return None
            names = sorted({name for *_, bindings in locs for name in bindings})
        keys.append(names)
        for name in names:
            origins.setdefault(name, i)

    variables = {name: f"v{i}" for i, name in enumerate(origins)}

    def located(name: str, captures: list[str], rows: list[tuple]) -> list[str]:
        columns = ", ".join(["block", "line", *captures])
        return [
            FactGraph._inline_relation(
                f"{name}_at", ["path", "function", "block", "line", *captures], rows,
            ).rstrip("\n"),
            f"{name}[fp, fq, {columns}] := {name}_at[path, function, {columns}], "
            "*intern[path, fp], *intern[function, fq]",
        ]

    def relation(i: int, block: str, line: str) -> str:
        args = ["fp", "fq", block, line, *(variables[name] for name in keys[i])]
        return f"step_{i}[{', '.join(args)}]"

    for i, step in enumerate(steps):
        if i not in effects:
            rules.extend(located(
                f"step_{i}", [variables[name] for name in keys[i]],
                [(fp, fq, bid, line, *(bindings.get(name) for name in keys[i]))
                 for fp, fq, bid, line, bindings in step_locations[step.bind]],
            ))
            continue
        kind, name = effects[i]
        var = variables[name]
        origin = origins[name]
        seed = relation(origin, "_", "_")
        candidates = [
            f'*def_use[fp, fq, {var}, "read", block, _, line, _, _, _]'
        ] if kind == "reads" else [
            f'*def_use[fp, fq, target, kind, block, _, line, _, _, _], '
            f'kind in ["write", "aug_write"], '
            f'(target == {var} || starts_with(target, concat({var}, ".")))',
            f'*method_call[fp, fq, {var}, _, block, line]',
        ]
        for candidate in candidates:
            rules.append(f'{relation(i, "block", "line")} := {seed}, {candidate}')

    joins = [relation(i, f"block_{i}", f"line_{i}") for i in range(len(steps))]
    for i in range(len(steps) - 1):
        pair = (steps[i].bind, steps[i + 1].bind)
        blockers = (blocker_locations or {}).get(pair, {})
        rows = [row for kind in ("not_through", "not_through_scope")
                for row in blockers.get(kind, [])]
        blocker_keys = sorted({name for row in rows if len(row) > 3
                               for name in row[3] if name in variables})
        capture_args = [variables[name] for name in blocker_keys]
        suffix = "".join(f", {arg}" for arg in capture_args)
        rules.extend(located(
            f"blocker_rows_{i}", capture_args,
            [(row[0], row[1], row[2], row[4] if len(row) > 4 else -1,
              *((row[3] if len(row) > 3 else {}).get(name) for name in blocker_keys))
             for row in rows],
        ))
        blocker_params = "".join(f", b{j}" for j in range(len(capture_args)))
        checks = "".join(f", (b{j} == null || b{j} == {var})"
                         for j, var in enumerate(capture_args))
        seeds = [relation(i, "origin", "start_line"), relation(i + 1, "endpoint", "end_line")]
        for origin in sorted({origins[name] for name in blocker_keys} - {i, i + 1}):
            seeds.append(relation(origin, "_", "_"))
        context = "fp, fq, origin, start_line, endpoint, end_line"
        for part, condition in {
            "any": "true",
            "start": "block == origin, (line < 0 || line >= start_line)",
            "end": "block == endpoint, (line < 0 || line <= end_line)",
            "direct": "block == origin, (line < 0 || (line >= start_line && line <= end_line))",
        }.items():
            rules.append(
                f'blocked_{part}_{i}[{context}, block{suffix}] := '
                + ", ".join(seeds) + ", "
                f'blocker_rows_{i}[fp, fq, block, line{blocker_params}]{checks}, {condition}'
            )
        rules.append(
            f'reach_{i}[{context}, target{suffix}] := ' + ", ".join(seeds)
            + f', *cfg_edge[fp, fq, origin, target, _, _, _], '
            f'not blocked_start_{i}[{context}, origin{suffix}]'
        )
        rules.append(
            f'reach_{i}[{context}, target{suffix}] := '
            f'reach_{i}[{context}, source{suffix}], '
            f'*cfg_edge[fp, fq, source, target, _, _, _], '
            f'not blocked_any_{i}[{context}, source{suffix}]'
        )
        rules.append(
            f'ordered_{i}[{context}{suffix}] := '
            f'reach_{i}[{context}, endpoint{suffix}], '
            f'not blocked_end_{i}[{context}, endpoint{suffix}]'
        )
        ordering = ">" if i + 1 in effects else ">="
        rules.append(
            f'ordered_{i}[{context}{suffix}] := ' + ", ".join(seeds)
            + f', origin == endpoint, end_line {ordering} start_line, '
            f'not blocked_direct_{i}[{context}, origin{suffix}]'
        )
        joins.append(f'ordered_{i}[fp, fq, block_{i}, line_{i}, '
                     f'block_{i + 1}, line_{i + 1}{suffix}]')

    for i, names in enumerate(keys):
        for name in names:
            origin = origins[name]
            if origin == i:
                continue
            var = variables[name]
            live = f"live_{i}_{var}"
            rules.extend([
                f'defined_{i}_{var}[fp, fq, block, {var}] := '
                f'*def_use[fp, fq, {var}, _, block, _, _, _, _, _]',
                f'{live}[fp, fq, origin, target, {var}] := '
                f'{relation(origin, "origin", "_")}, {relation(i, "target", "_")}, '
                f'*def_use[fp, fq, {var}, _, origin, target, _, _, _, _]',
                f'{live}[fp, fq, origin, target, {var}] := '
                f'{relation(origin, "origin", "_")}, {relation(i, "target", "_")}, '
                f'not defined_{i}_{var}[fp, fq, origin, {var}]',
            ])
            joins.append(f'{live}[fp, fq, block_{origin}, block_{i}, {var}]')

    rules.append(
        '?[fp, fq, first_line, last_line] := ' + ", ".join(joins)
        + f', first_line = line_0, last_line = line_{len(steps) - 1}'
    )
    return "\n".join(rules)


def compile_sequence_rule(
    graph: "FactGraph",
    check: "SequenceCheck",
    project_path: str | None = None,
) -> tuple[str, dict[str, Any]] | None:
    if errors := check.contract_errors():
        raise ValueError("; ".join(errors))
    steps = check.sequence
    if not steps or len(steps) < 2:
        return None

    sym_result = graph.run_query("?[fp] := *symbol[_, fp, _, _, _, _, _]")
    file_paths = sorted({r[0] for r in sym_result["rows"]})
    if not file_paths:
        return None

    resolve_root: Path | None = None
    if project_path:
        resolve_root = Path(project_path).resolve()

    from emend.location_resolver import LocationResolver
    from emend.transform import find_pattern

    resolvers = {fp: LocationResolver.from_fact_graph(graph, fp) for fp in file_paths}

    def resolve_patterns(patterns: list[str]) -> list[tuple[str, str, int, int, dict[str, str]]]:
        locations = []
        for fp in file_paths:
            path = (resolve_root / fp) if resolve_root else Path(fp)
            try:
                source = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                logger.debug("Could not read %s for sequence resolution", path, exc_info=True)
                continue
            for pattern in patterns:
                matches = find_pattern(pattern, str(path), source_override=source)
                for match in matches:
                    if match.line is None:
                        continue
                    location = resolvers[fp].resolve(fp, match.line)
                    if not location.is_module_level:
                        locations.append((fp, location.func_qn, location.block_id,
                                          match.line, dict(match.captures or {})))
        return locations

    step_locations = {
        step.bind: resolve_patterns([step.pattern]) if step.pattern and not step.effect else []
        for step in steps
    }
    blocker_locations = {
        (pc.from_step, pc.to_step): {
            kind: [(fp, fq, bid, bindings, line) for fp, fq, bid, line, bindings
                   in resolve_patterns(getattr(pc, kind))]
            for kind in ("not_through", "not_through_scope")
        }
        for pc in check.path_constraints
    }

    query = _compile_sequence_query(check, step_locations, blocker_locations)
    if query is None:
        return None

    step_data = {
        "step_locations": {
            k: [(fp, fq, bid, line) for fp, fq, bid, line, _ in locs]
            for k, locs in step_locations.items()
        },
        "blocker_locations": {
            f"{k[0]}->{k[1]}": v for k, v in blocker_locations.items()
        },
        "bindings": {
            step: [bindings for *_, bindings in locs]
            for step, locs in step_locations.items()
        },
    }
    return query, step_data


def symbol_has_type(type_pattern: str) -> Callable[[Fact], bool]:
    compiled = re.compile(type_pattern)

    def _predicate(fact: Fact) -> bool:
        return isinstance(fact, TypeFact) and compiled.search(fact.type_str) is not None

    return _predicate
