"""Production duplicate code detection via AST canonicalization.

Core parsing, scope-aware canonicalization, BLAKE2b Merkle hashing,
boilerplate suppression heuristics, and suffix-array sibling-sequence
clustering all run natively in Rust (`emend_core`).

Shared backend for CLI (``emend analyze dupes``), lint, and MCP.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from hashlib import md5
from pathlib import Path
from typing import Any

from emend import emend_core
from emend.language_registry import detect_language, load_config, registry_snapshot

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Cached payloads include the containing function/class symbol. Bump this whenever
# the payload shape or canonicalization changes so stale rows cannot differ from
# the cold (fresh-parse) path.
DUP_CACHE_VERSION = "9"

# Minimum contiguous run; individual shared statements are not duplicates.
MIN_SEQUENCE_STATEMENTS = 4


def _duplicate_cache_key(file_path, content):
    """Content addressing includes the grammar, not the worktree path."""
    return md5((Path(file_path).suffix + "\0" + content).encode(), usedforsecurity=False).hexdigest()


def _duplicate_config(language):
    document = load_config(language)
    config = dict(
        document["duplicates"],
        name_field=document["symbols"]["name_field"],
        function_nodes=document["cfg"]["function_nodes"],
        block_nodes=document["cfg"]["block_nodes"],
        class_nodes=[
            s["node"]
            for s in document["scoping"]["scope_creators"]
            if s["kind"] == "class"
        ],
        label_fields={
            document["pattern_matching"]["attribute"]: document["pattern_matching"]["attr_field"]
        },
    )
    config["label_fields"].update(config.get("extra_label_fields", {}))
    config["keywords"] = set(document["trace"]["keywords"]) | set(config.get("extra_keywords", []))
    config["candidate_nodes"] = set(
        config["function_nodes"]
        + config["class_nodes"]
        + document["cfg"].get("container_nodes", [])
        + config.get("extra_candidate_nodes", [])
    )
    config["control_nodes"] = {
        node
        for key in ("if_nodes", "for_nodes", "while_nodes", "try_nodes", "loop_nodes", "match_nodes")
        for node in document["cfg"].get(key, [])
    }
    return config


def _parsed_inputs(files):
    registry = registry_snapshot()
    groups = defaultdict(list)
    for path in sorted({str(Path(p).resolve()) for p in files}):
        language = detect_language(path, registry=registry)
        if language in {"python", "typescript", "rust"}:
            groups[language, Path(path).suffix.lstrip(".")].append(path)
    for (language, extension), paths in groups.items():
        config = _duplicate_config(language)
        _, parsed = _preparse_files(paths, extension=extension)
        for path, data in parsed.items():
            yield language, config, path, data


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DuplicateMember:
    """One member of a duplicate cluster."""
    file: str
    symbol: str
    start_line: int
    end_line: int
    node_count: int = 0
    stmt_count: int = 0


@dataclass
class DuplicateCluster:
    """A group of code locations that are duplicates of each other."""
    kind: str  # "exact" or "sequence"
    score: float
    members: list[DuplicateMember] = field(default_factory=list)
    explanation: str = ""


def _clusters_from_rust(raw_clusters: list[dict[str, Any]]) -> list[DuplicateCluster]:
    return [
        DuplicateCluster(
            kind=c["kind"],
            score=c["score"],
            explanation=c["explanation"],
            members=[
                DuplicateMember(
                    file=m["file"],
                    symbol=m["symbol"],
                    start_line=m["start_line"],
                    end_line=m["end_line"],
                    node_count=m["node_count"],
                    stmt_count=m["stmt_count"],
                )
                for m in c["members"]
            ],
        )
        for c in raw_clusters
    ]


# ---------------------------------------------------------------------------
# PyNode canonicalization helpers (shared with inconsistency.py & unit tests)
# ---------------------------------------------------------------------------


def _build_qn_at(file_path: str, scope_resolver) -> tuple[dict[tuple[int, int], str], dict[str, tuple[int, int]]]:
    """Build position-to-QN and QN-to-def-position maps from scope resolver."""
    qn_at: dict[tuple[int, int], str] = {}
    def_loc: dict[str, tuple[int, int]] = {}

    try:
        refs = scope_resolver.references_in_file(file_path)
    except Exception:
        logger.debug("references_in_file failed for %s", file_path, exc_info=True)
        refs = []

    for ref in refs:
        qn = ref[0]
        line_1 = ref[1]
        col = ref[2]
        kind = ref[5] if len(ref) > 5 else ""
        key = (line_1 - 1, col)
        qn_at[key] = qn
        if qn not in def_loc and kind in ("definition", "write", "parameter"):
            def_loc[qn] = key

    return qn_at, def_loc


def _build_symbol_index(content: str, ext: str = "py") -> list[tuple[str, int, int]]:
    """Build ``(qn, start_line_0indexed, end_line_0indexed)`` from Rust symbol collector."""
    raw = emend_core.collect_symbols_from_str(content, ext=ext)
    result: list[tuple[str, int, int]] = []

    def _collect(syms: list[dict], prefix: str = "") -> None:
        for d in syms:
            kind = d.get("kind", "")
            if kind in ("variable", "reference"):
                continue
            name = d.get("name", "")
            qn = f"{prefix}.{name}" if prefix else name
            sl = d["line"] - 1
            el = d["end_line"] - 1
            result.append((qn, sl, el))
            _collect(d.get("children", []), prefix=qn)

    _collect(raw)
    return sorted(result, key=lambda t: (t[1], -(t[2] - t[1])))


def _is_bound_inside(
    qn: str,
    def_loc: dict[str, tuple[int, int]],
    subtree_start: tuple[int, int],
    subtree_end: tuple[int, int],
) -> bool:
    """Check binding ownership using exact, end-exclusive source positions."""
    loc = def_loc.get(qn)
    if loc is None:
        return False
    return subtree_start <= loc < subtree_end


def canonicalize_subtree(
    node,
    qn_at: dict[tuple[int, int], str],
    def_loc: dict[str, tuple[int, int]],
    *,
    binding_scope: tuple[tuple[int, int], tuple[int, int]] | None = None,
    bound_map: dict[str, str] | None = None,
    config: dict | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Canonicalize a PyNode subtree with production rules."""
    subtree_start, subtree_end = binding_scope or (node.start_point, node.end_point)

    if bound_map is None:
        bound_map = {}
    config = config or {}
    comments = config.get("comment_nodes", ["comment"])
    classes = config.get("class_nodes", ["class_definition"])
    labels = config.get("label_fields", {"attribute": "attribute", "keyword_argument": "name"})
    class_scopes: set[str] = set()

    def record_class(n):
        if n.kind in classes:
            name = n.child_by_field_name("name")
            if name is not None and (qn := qn_at.get(name.start_point)):
                class_scopes.add(qn)

    def collect_classes(n):
        record_class(n)
        for child in n.named_children():
            collect_classes(child)

    collect_classes(node)
    ancestor = node.parent()
    while ancestor is not None:
        record_class(ancestor)
        ancestor = ancestor.parent()

    kind_seq: list[str] = []
    token_seq: list[str] = []

    def walk(n, preserve_name: bool = False):
        if n.kind in comments:
            return

        kind_seq.append(n.kind)

        if n.child_count == 0 or n.kind == "string_content":
            text = n.text()
            if n.kind == "identifier" and not preserve_name:
                qn = qn_at.get(n.start_point)
                if (
                    qn
                    and qn.rpartition(".")[0] not in class_scopes
                    and _is_bound_inside(qn, def_loc, subtree_start, subtree_end)
                ):
                    text = bound_map.setdefault(qn, f"bound_{len(bound_map)}")
            token_seq.append(text)
        else:
            label = n.child_by_field_name(labels[n.kind]) if n.kind in labels else None
            for child in n.children():
                walk(child, label is not None and child.start_byte == label.start_byte)

    walk(node)
    return tuple(kind_seq), tuple(token_seq)


def _find_containing_symbol(
    line: int,
    symbol_index: list[tuple[str, int, int]],
) -> str:
    """Find the innermost symbol containing a given line."""
    best = ""
    best_span = 999999
    for qn, sl, el in symbol_index:
        if sl <= line <= el:
            span = el - sl
            if span < best_span:
                best = qn
                best_span = span
    return best


def _function_bindings(node, qn_at, def_loc, config):
    """Preserve parameter positions when comparing bodies without signatures."""
    bindings = {}
    parameters = node.child_by_field_name("parameters") or node.child_by_field_name("parameter")
    if parameters is not None:
        canonicalize_subtree(
            parameters,
            qn_at,
            def_loc,
            binding_scope=(node.start_point, node.end_point),
            bound_map=bindings,
            config=config,
        )
    return bindings


# ---------------------------------------------------------------------------
# Public API: Rust-backed cache payload builders
# ---------------------------------------------------------------------------


def canonicalize_file_for_cache(
    file_path: str,
    content: str,
    scope_resolver=None,
    *,
    _prepared: Any = None,
) -> list[dict]:
    """Compute production canonical subtree payloads for *file_path* in Rust."""
    return emend_core.build_duplicate_payload(file_path, content, mode="exact")["subtrees"]


def build_statement_seqs_for_cache(
    file_path: str,
    content: str,
    scope_resolver=None,
    *,
    _prepared: Any = None,
) -> list[dict]:
    """Compute production sibling-sequence payloads for *file_path* in Rust."""
    return emend_core.build_duplicate_payload(file_path, content, mode="sequence")["sequences"]


def _build_duplicate_payload_for_cache(
    file_path: str,
    content: str,
    scope_resolver=None,
    *,
    _prepared=None,
    mode="all",
) -> dict[str, list[dict]]:
    """Build both duplicate views from one native Rust parse."""
    return emend_core.build_duplicate_payload(file_path, content, mode=mode)


# ---------------------------------------------------------------------------
# File collection & pre-parse helpers
# ---------------------------------------------------------------------------


def _collect_duplicate_files(root_path: str) -> list[str]:
    from emend.file_collection import collect_all_source_files
    return collect_all_source_files(root_path, ["python", "rust", "typescript"])


_FileData = dict[str, tuple[str, Any, dict, dict, list[tuple[str, int, int]]]]


def _preparse_files(
    source_files: list[str],
    *,
    extension: str = "py",
) -> tuple[Any, _FileData]:
    """Read, parse, and index all *source_files* once (used by inconsistency.py)."""
    project_root = str(Path(source_files[0]).parent) if source_files else "."
    try:
        scope_resolver = emend_core.PyScopeResolver(project_root, extension)
    except TypeError:
        scope_resolver = emend_core.PyScopeResolver(project_root)

    file_data: _FileData = {}

    for file_path in source_files:
        try:
            with open(file_path, encoding="utf-8", errors="replace") as fh:
                content = fh.read()
        except OSError:
            continue
        try:
            scope_resolver.index_file(file_path, content)
        except Exception:
            logger.debug("index_file failed for %s", file_path, exc_info=True)
        tree = emend_core.parse_source(content, extension)
        if tree is None:
            continue

        qn_at, def_loc = _build_qn_at(file_path, scope_resolver)
        ext = Path(file_path).suffix.lstrip(".") or "py"
        symbol_index = _build_symbol_index(content, ext=ext)
        file_data[file_path] = (content, tree, qn_at, def_loc, symbol_index)

    return scope_resolver, file_data


# ---------------------------------------------------------------------------
# Rust-backed clustering query layer
# ---------------------------------------------------------------------------


def _sequence_clusters_from_seqs(
    all_seqs: list[dict],
    min_lines: int,
    cross_file: bool | None,
) -> list[DuplicateCluster]:
    """Report maximal, non-overlapping copies of contiguous statement runs in Rust."""
    return _clusters_from_rust(
        emend_core.cluster_sequence_duplicates(all_seqs, min_lines=min_lines, cross_file=cross_file)
    )


def _clusters_from_cached_subtrees(
    cached: dict[str, dict],
    min_lines: int,
    cross_file: bool | None,
) -> list[DuplicateCluster]:
    """Build exact-duplicate clusters from cached subtree payloads in Rust."""
    items = [(file_path, payload.get("subtrees", [])) for file_path, payload in cached.items()]
    return _clusters_from_rust(
        emend_core.cluster_exact_duplicates(items, min_lines=min_lines, cross_file=cross_file)
    )


def _clusters_from_cached_sequences(
    cached: dict[str, dict],
    min_lines: int,
    cross_file: bool | None,
) -> list[DuplicateCluster]:
    """Build sequence-duplicate clusters from cached sequence payloads in Rust."""
    all_seqs: list[dict] = []
    for file_path, payload in cached.items():
        for seq in payload.get("sequences", []):
            all_seqs.append({"file": file_path, **seq})
    return _sequence_clusters_from_seqs(all_seqs, min_lines, cross_file)


# ---------------------------------------------------------------------------
# Public query / cache / format API
# ---------------------------------------------------------------------------


def _load_cached_payloads(
    project_path: str,
    source_files: list[str],
) -> dict[str, dict] | None:
    """Try to load per-file subtree/sequence payloads from dup_cache."""
    import sqlite3

    from emend import cache_codec
    from emend.transform import _cache_db_dir

    try:
        db_path = _cache_db_dir(project_path) / "parse.db"
        if not db_path.exists():
            return None
    except OSError:
        logger.debug("Could not stat dup_cache db for %s", project_path, exc_info=True)
        return None

    try:
        conn = sqlite3.connect(str(db_path), timeout=5)
        cached_rows: dict[str, bytes] = {}
        for row in conn.execute(
            "SELECT hash, data FROM dup_cache WHERE version = ?",
            (DUP_CACHE_VERSION,),
        ):
            cached_rows[row[0]] = row[1]
        conn.close()
    except sqlite3.Error:
        logger.debug("dup_cache query failed for %s", db_path, exc_info=True)
        return None

    if not cached_rows:
        return None

    result: dict[str, dict] = {}
    for file_path in source_files:
        try:
            with open(file_path, encoding="utf-8", errors="replace") as fh:
                content = fh.read()
        except OSError:
            continue
        content_hash = _duplicate_cache_key(file_path, content)
        blob = cached_rows.get(content_hash)
        if blob is not None:
            try:
                payload = cache_codec.decode(blob)
            except ValueError:
                logger.debug("Corrupt dup_cache entry for %s", file_path, exc_info=True)
                continue
            if isinstance(payload, dict) and all(
                isinstance(payload.get(view, []), list)
                for view in ("subtrees", "sequences")
            ):
                result[file_path] = payload
    return result if result else None


def query_duplicates(
    project_path: str,
    mode: str = "all",
    file_scope: str | None = None,
    symbol_scope: str | None = None,
    limit: int | None = 50,
    min_lines: int = 3,
    min_score: float = 0.0,
    cross_file: bool | None = None,
    involves_file: str | None = None,
) -> list[DuplicateCluster]:
    """Find duplicate code clusters in a project.

    Uses explicitly prewarmed payloads when available, otherwise computes
    duplicate analysis on demand in parallel in Rust without persisting its payloads.
    """
    root = Path(project_path)
    if not root.exists():
        return []

    if root.is_file():
        source_files = [str(root)]
    else:
        resolved = str(root.resolve())
        if file_scope:
            scope_path = Path(file_scope)
            if scope_path.is_file():
                source_files = [str(scope_path)]
            elif scope_path.is_dir():
                source_files = _collect_duplicate_files(str(scope_path))
            else:
                source_files = [p for p in _collect_duplicate_files(resolved) if file_scope in p]
        else:
            source_files = _collect_duplicate_files(resolved)

    if not source_files:
        return []

    source_files = [str(Path(p).resolve()) for p in source_files]
    cached = _load_cached_payloads(project_path, source_files) or {}
    uncached = sorted({p for p in source_files if p not in cached})
    if uncached:
        fresh = emend_core.extract_duplicate_payloads_from_paths(uncached, mode=mode)
        cached.update(fresh)
    cached = dict(sorted(cached.items()))
    clusters: list[DuplicateCluster] = []
    if mode in ("exact", "all"):
        clusters.extend(_clusters_from_cached_subtrees(cached, min_lines, cross_file))
    if mode in ("sequence", "all"):
        clusters.extend(_clusters_from_cached_sequences(cached, min_lines, cross_file))

    if involves_file:
        target = str(Path(involves_file).resolve())
        clusters = [
            c
            for c in clusters
            if any(str(Path(m.file).resolve()) == target for m in c.members)
        ]

    if symbol_scope:
        clusters = [
            c
            for c in clusters
            if any(
                m.symbol == symbol_scope or m.symbol.endswith("." + symbol_scope)
                for m in c.members
            )
        ]

    if min_score > 0.0:
        clusters = [c for c in clusters if c.score >= min_score]

    clusters.sort(key=lambda c: (-c.score, -len(c.members)))
    return clusters[:limit]


def format_duplicates_text(clusters: list[DuplicateCluster], *, verbose: bool = False) -> str:
    """Format duplicate clusters as human-readable text."""
    if not clusters:
        return ""
    lines: list[str] = []
    sources: dict[str, list[str]] = {}
    for i, cluster in enumerate(clusters, 1):
        lines.append(
            f"[{i}] {cluster.kind.upper()}  score={cluster.score:.1f}  {cluster.explanation}"
        )
        for j, member in enumerate(cluster.members):
            prefix = "  primary:" if j == 0 else "  also:   "
            sym = f"  ({member.symbol})" if member.symbol else ""
            size = (
                f"  [{member.node_count} nodes]"
                if member.node_count
                else (f"  [{member.stmt_count} stmts]" if member.stmt_count else "")
            )
            lines.append(
                f"{prefix} {member.file}:{member.start_line}-{member.end_line}{sym}{size}"
            )
            if verbose:
                if member.file not in sources:
                    sources[member.file] = Path(member.file).read_text().splitlines()
                source = sources[member.file]
                lines.extend(
                    f"    {number}: {source[number - 1]}"
                    for number in range(member.start_line, min(member.end_line, len(source)) + 1)
                )
        lines.append("")
    return "\n".join(lines)


def format_duplicates_json(clusters: list[DuplicateCluster]) -> str:
    """Format duplicate clusters as JSON."""
    import json as _json

    data = [
        {
            "kind": c.kind,
            "score": c.score,
            "explanation": c.explanation,
            "members": [
                {
                    "file": m.file,
                    "symbol": m.symbol,
                    "start_line": m.start_line,
                    "end_line": m.end_line,
                    "node_count": m.node_count,
                    "stmt_count": m.stmt_count,
                }
                for m in c.members
            ],
        }
        for c in clusters
    ]
    return _json.dumps(data, indent=2)


__all__ = [
    "DuplicateMember",
    "DuplicateCluster",
    "DUP_CACHE_VERSION",
    "canonicalize_file_for_cache",
    "build_statement_seqs_for_cache",
    "query_duplicates",
    "format_duplicates_text",
    "format_duplicates_json",
]
