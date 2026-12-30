Technical Details
=================

This document describes emend's internal design, the rationale behind key
architectural choices, and the dependencies that underpin each subsystem.

Overview
--------

emend is structured around two complementary refactoring primitives that share
a common execution model:

- **Structured edits** — component-level surgery on symbol metadata (parameters,
  return types, decorators, bases, body) addressed via a selector grammar.
- **Pattern transforms** — code-pattern search and replace using metavariable
  capture syntax (``$X``, ``$...ARGS``) compiled to a unified structural matcher.

Both systems parse source files into a concrete syntax tree (CST) using
`Tree-sitter <https://tree-sitter.github.io>`_ via a Rust backend.
Transformations produce a sequence of byte-range edits that are applied to the
original source, ensuring that untouched code is reproduced character-for-character
while maintaining high performance.

Two-layer architecture
-----------------------

Rust layer: ``emend_core``
~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``emend_core`` extension is a `PyO3 <https://pyo3.rs>`_ / `maturin
<https://www.maturin.rs>`_ Rust crate compiled directly into the emend wheel.
It handles all performance-critical AST analysis and manipulation:

- **File discovery** — parallel directory walk via ``rayon``.
- **Unified Scope Resolver** — a multi-language-capable engine that builds
  scope trees and resolves qualified names.  Scoping and binding rules are
  driven by a language configuration file (e.g., ``src/emend/languages/python/config.toml``).
- **Structural Matcher** — a generic matcher that executes structural queries
  and captures metavariables directly on the Tree-sitter AST.
- **Mutation Engine** — ``PyFileTransform`` manages a set of non-overlapping
  byte-range replacements, providing the foundation for all code edits.
- **Symbol collection** — extracts definition trees with rich metadata
  (signatures, return types, visibility) for the ``search --output summary``
  command.
- **Reference analysis** — resolves all identifiers and attributes to
  qualified names, supporting ``refs``, ``rename``, and ``deadcode``.

Python layer: CLI and Orchestration
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The Python layer provides the user-facing CLI and orchestrates complex
refactoring workflows:

- **CLI Entry Point** — command definitions and argument parsing using `Typer`.
- **Query Parsing** — thin wrappers over the Rust parsers for the selector and
  pattern languages (``rust/src/syntax.rs``).
- **Transform Orchestration** — higher-level refactoring logic (e.g., ``move``,
  ``copy-to``) that combines primitives like symbol extraction and byte-range
  edits.
- **Type Oracle integration** — adapters for external type inference engines
  (Pyright, Pyrefly) that provide optional semantic metadata.

Language Configuration
----------------------

emend's scoping and binding logic is language-agnostic and data-driven. Each
supported language is defined by a TOML configuration file that specifies:

- **Scope Creators** — AST node types that create new lexical scopes (functions,
  classes, comprehensions).
- **Binding Rules** — rules for how names are introduced (assignments, loop
  variables, parameters).
- **Import Resolution** — strategies for resolving cross-file qualified names.
- **Visibility Rules** — language-specific conventions for public vs. private
  API detection.

Adding a new language
---------------------

To add support for a new language, create a directory under ``src/emend/languages/`` with
two files:

.. code-block:: text

   src/emend/languages/<lang_name>/
   ├── config.toml       # scope resolver configuration
   └── symbols.scm       # tree-sitter query for symbol extraction

config.toml
~~~~~~~~~~~

The configuration file drives the scope resolver and qualified-name builder.
Use ``src/emend/languages/python/config.toml`` as a reference.  The file contains the
following sections:

``[language]``
   Top-level metadata: language ``name``, the ``tree_sitter_grammar`` crate to
   use for parsing, ``file_extensions`` (e.g., ``[".py"]``), and ``keywords``
   that the pattern compiler should treat as reserved.

``[scoping]``
   Declares which AST node types create new scopes (``scope_creators``) and per-
   kind rules.  Each scope kind has an ``is_closure_boundary`` flag that controls
   whether name lookups propagate outward (e.g., Python class scopes are closure
   boundaries, so inner functions cannot see class-level names directly).

``[bindings]``
   Rules for how names are introduced into a scope: assignments, loop targets,
   function/class parameters, ``with`` targets, exception handler names, and
   definition nodes (functions, classes).  Each rule maps an AST node type to
   the child field that holds the bound name.

``[imports]``
   Describes the structure of import statements so the resolver can extract
   module paths and bound names.  ``resolution`` selects one of the built-in
   resolvers (see below).

``[qualified_names]``
   Controls how qualified names are assembled: ``module_separator`` (``"."`` for
   Python), ``class_member_prefix`` and ``nested_function_prefix`` flags, and
   the ``locals_marker`` string for nested scopes.

``[exports]``
   Public API conventions such as ``__all__`` membership or naming patterns
   that mark a symbol as an entry point for dead-code analysis.

``[builtins]``
   A list of names that are always in scope and do not need resolution (e.g.,
   ``print``, ``len``, ``True`` in Python).

symbols.scm
~~~~~~~~~~~~

A `tree-sitter query <https://tree-sitter.github.io/tree-sitter/using-parsers/queries/>`_
file that defines which AST nodes constitute symbols for the ``search --output
summary`` and ``deadcode`` commands.  The Python query captures function
definitions, class definitions, decorated definitions, and top-level variable
assignments.  Each captured node should use a ``@name`` capture for the
symbol's identifier and a top-level capture (e.g., ``@function``, ``@class``,
``@variable``) for the full node.

Import resolution strategies
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The Rust backend provides built-in import resolution strategies selected by
the ``resolution`` field in ``[imports]``:

- ``"python"`` — follows importlib semantics: ``sys.path``, ``src/`` layout
  detection, relative imports, and namespace packages.
- ``"node"`` — implements Node.js module resolution for JavaScript and
  TypeScript: ``node_modules`` lookup, ``index.js`` defaults, and
  ``package.json`` ``main``/``exports`` fields.

Adding a new resolution strategy requires changes to the Rust ``emend_core``
crate.

Testing
~~~~~~~

After adding a new language configuration, run the full test suite to verify
that the scope resolver, symbol collection, and reference analysis all behave
correctly:

.. code-block:: bash

   make test

Pay particular attention to qualified-name construction and import resolution,
as errors in those areas propagate to ``refs``, ``rename``, and ``deadcode``.

Caching and indexing
--------------------

emend maintains a cache at ``.emend/cache/parse.db`` (SQLite, WAL mode).
Syntax caches reuse content-addressed results; search projections also track
file paths and module-resolution configuration.  A ``.gitignore`` and ``.dockerignore`` are auto-generated inside
``.emend/cache/`` to prevent the database from being checked in.  Each git
worktree owns its cache because the manifest, editor projections, and fact
graph describe one mutable source snapshot.

Cache rows are untrusted input
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``.emend/cache`` lives inside the analysed checkout, so a repository can ship
prepared cache databases.  Every serialized row is therefore compressed JSON
(``emend.cache_codec``, backed by ``msgspec``), which can only produce plain
data.  Nothing in a cache is ever unpickled.

Overview of cache tables
~~~~~~~~~~~~~~~~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 20 15 65

   * - Table
     - Key
     - Contents
   * - ``qn_index``
     - (absolute path, content/module-context hash)
     - Compressed JSON list of every qualified name in the file.
       Used by ``visit_project_ts()`` to skip files that cannot reference a target
       symbol.
   * - ``type_cache``
     - content MD5 (TEXT)
     - Compressed JSON form of ``FileTypes`` from the type oracle.  Avoids
       re-running pyrefly / pyright / ty on unchanged files.
   * - ``file_manifest``
     - (worktree_id, absolute path)
     - ``(content_hash, scope_hash)``. Records the source content and module
       context used for each file's search projection, scoped to the worktree.
   * - ``symbol_index``
     - (file_path, name, ...)
     - One row per symbol definition (function, class, method).  Stores name,
       qualified name, kind, line range, depth, parent, signature, return type,
       and bases.  It is a view: the rows live in ``symbol``, which names each
       file by an id into ``symbol_file``, so a path is stored once rather than
       in every row and again in an index.  Triggers make the view accept the
       inserts and deletes a table would.  Indexed on ``name``,
       ``qualified_name`` and file.
   * - ``symbol_fts``
     - symbol rowid
     - FTS5 trigram index over name, qualified name and signature, for
       substring search.  It holds neither the text (read back from
       ``symbol_index`` by rowid) nor trigram positions, so it is queried with
       ``LIKE``: the trigrams pick the candidates and the text decides.
   * - ``index_meta``
     - key name (TEXT)
     - Key-value pairs: ``schema_version``, ``git_head:<worktree_id>``,
       ``indexed_at:<worktree_id>``.  Per-worktree keys are scoped by the
       worktree's resolved root path.

``parse.db`` holds no references.  The editor's reference search, its
fallback for incomplete patterns and the members it offers for dotted
completion read the fact graph as last published (``AnalysisStore.published_facts()``),
without scanning the project; a reindex brings the facts up to date.  Looking
names up by fragment searches the fact graph's name dictionary in memory, in
the Rust bridge (``PyFactDb.referenced_names_containing``).  The first such lookup on a
database reads the whole dictionary.

How caches are populated
~~~~~~~~~~~~~~~~~~~~~~~~

``emend tool index`` calls ``warm_caches()``, which scans the project in parallel
using a ``ThreadPoolExecutor``.  ``--jobs`` controls file-worker concurrency
(default: CPU count), not the separate type engine's worker count.  Each
worker caches a file's search projections:

1. **Mentioned names** — compressed JSON → ``qn_index``.
2. **Symbols** — ``symbol_index`` rows (name, kind, line, signature, etc.).

A file whose facts are extracted in the same pass is parsed once: fact
extraction (``emend_core.extract_file_fact_rows``) returns its symbol rows and
its mentioned names along with its facts.  Extraction is given the project
and module roots, so a relative path import (``./helpers``) is named there as
the configured ``PyScopeResolver`` names it.  The names are still used only
when the rest agrees: a file under a Rust crate root (facts are extracted
without one; the linker resolves ``crate::`` paths), or whose module the two
name differently (an ``index`` file), is given to the scope resolver.
A file whose facts are already stored is parsed for both
(``PyScopeResolver``, ``emend_core.collect_symbols_from_str()``).

All analysis is handled by the Rust tree-sitter backend.

Workers extract native facts for the files the fact database must store:
every file on a cold build, afterwards only files whose revision changed (a
change to the set of modules re-extracts every file).  A bounded queue feeds
these directly to one fact writer while subsequent files are still being
processed.  Extraction results are not cached per file: ``facts.db`` is the
only store of facts.  The shared artifact database keeps two small things per
revision, the exact source text (``source_artifact``) and the import list
(``revision_import_artifact``), so a file whose facts are already stored and
whose imports are remembered is not parsed again.  Cold fact graphs are
built in memory and bulk-saved to SQLite before atomic publication; incremental
updates use disk-backed private generations.  Cold builds therefore trade
higher temporary memory use for fewer disk writes.

After extraction supplies the import inventory, the configured type engine
runs in a separate subprocess, overlapping the remaining fact writes and
publication.  It stores its results in ``type_cache``.  Indexing also updates:

- **File manifest** — writes
  ``(worktree_id, path, content_hash, scope_hash)`` to
  ``file_manifest``.  Each worktree maintains its own set of manifest rows.
- **Git HEAD** — runs ``git rev-parse HEAD`` and stores the SHA in
  ``index_meta`` under the key ``git_head:<worktree_id>``.
- **Editor search** — populates the full-text search index.

Workers write per-file search rows through their own SQLite connections.
WAL mode allows readers alongside a writer; SQLite still serializes writers.
Search rows of unchanged files are reused and their facts stay in ``facts.db``
untouched.  Ordinary indexing does
not precompute duplicate analysis; duplicate detection prepares it on demand.

How caches are invalidated
~~~~~~~~~~~~~~~~~~~~~~~~~~

``AnalysisStore`` owns source revision detection. ``_scan_manifest()`` compares
that snapshot's content hashes and module-resolution context against
``file_manifest``. Git HEAD changes are reported separately; an unchanged HEAD
does not imply an unchanged working tree.

When a file changes, its QN marker, symbol rows, and reference rows are replaced
in one transaction, keyed by file path. A module-root configuration change also
refreshes these projections even if source text is unchanged. Canonical imports
and other analysis facts are maintained separately in ``facts.db``.

This check is implemented in ``_scan_manifest()`` and exposed through
``_ensure_index_fresh()``, which commands call before querying the index.  If
fewer than 50 files are stale, they are re-indexed inline; otherwise the caller
falls back to the cold path or advises running ``emend tool index``.

How caches are cleaned
~~~~~~~~~~~~~~~~~~~~~~

emend does **not** aggressively prune old entries.  Content-hash keyed tables
such as ``type_cache`` accumulate entries across branch switches, which
is intentional: switching back to an earlier branch reuses those entries.

Path-indexed rows are kept consistent by the re-index cycle described above:
when a file's content changes, its old rows (keyed by file path) are deleted
before new rows are inserted.  Deleted files are removed from
``file_manifest`` and their derived rows are cleaned up during
``_ensure_index_fresh()``.

To reclaim disk space or force a full rebuild:

.. code-block:: bash

   # Delete the entire cache and rebuild from scratch:
   rm -rf .emend/cache/
   emend tool index

   # Or just rebuild (existing entries are overwritten):
   emend tool index

The ``emend tool index --status`` command reports the number of indexed files,
symbols, and references, plus how many files are stale. It does not build
analysis facts to collect these statistics.

Warm-path query acceleration
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Editor symbol search and reference lookup use the SQLite search projections.
Semantic symbol, reference, and import queries use the canonical facts through
``AnalysisStore``. The old SQLite import and DSL tables are no longer populated;
DSL commands extract their data on demand.

Existing SQLite caches migrate in place. Obsolete columns and tables are dropped
while symbol row IDs are preserved for the editor's full-text index. The shared
symbol schema retains module names and decorators for dependency lookup; project
search does not populate those fields.

Git worktree support
~~~~~~~~~~~~~~~~~~~~

When emend runs inside a `git worktree
<https://git-scm.com/docs/git-worktree>`_, ``parse.db`` and ``facts.db`` stay
under that worktree's own ``.emend/cache/``.  Content hashes are safe to share,
but the databases also contain mutable manifests, full-text projections, and a
project-wide fact snapshot; sharing those structures lets one branch overwrite
another branch's analysis.

User-managed mappings are different: they are durable input rather than a
recomputable snapshot.  For those files, emend follows the worktree's
``commondir`` reference and stores the mapping data in the main checkout's
``.emend/`` directory.

SQLite WAL mode still protects concurrent readers and writers operating on the
same worktree cache.

Selector grammar
----------------

Selectors are parsed by a hand-written recursive-descent parser in the Rust
extension (``rust/src/syntax.rs``) into ``ExtendedSelector`` dataclasses.
``grammars/selector.lark`` is the reference grammar for that parser, written in
`Lark <https://github.com/lark-parser/lark>`_ notation; Lark itself is not a
dependency.  The grammar handles:

- dotted symbol paths with wildcard segments (``Class.*``, ``Test*``)
- component accessors (``[params]``, ``[returns]``, ``[decorators]``, ``[bases]``,
  ``[body]``, ``[imports]``)
- by-name and by-index sub-accessors (``[ctx]``, ``[0]``)
- pseudo-classes (``:KEYWORD_ONLY``, ``:POSITIONAL_ONLY``, ``:POSITIONAL_OR_KEYWORD``)
- line-range selectors (``file.py:42-100``)
- file glob expansion (``src/**/*.py::*[params]``)

Pattern grammar
---------------

Patterns are parsed by a second parser in ``rust/src/syntax.rs`` (reference
grammar: ``grammars/pattern.lark``) into ``Pattern`` dataclasses containing
``MetaVar`` objects.
``compile_pattern_to_rust_ir()`` translates a ``Pattern`` into a JSON IR
consumed by the Rust structural matcher engine, which performs matching directly
on the Tree-sitter AST.

Metavariable types:

- ``$X`` — captures any expression node
- ``$_`` — anonymous, matches any expression and discards the capture
- ``$...ARGS`` — variadic capture (sequence of arguments)
- ``$X:str`` / ``$X:int`` / ``$X:call`` / ``$X:attr`` — syntactic type-constrained capture
- ``$X:type[T]`` / ``$X:returns[T]`` — inferred type constraint (requires TypeOracle; see below)

TypeOracle layer
----------------

``type_oracle.py`` provides a pluggable type inference adapter used by ``find``
(for ``:type[X]`` / ``:returns[X]`` pattern constraints and ``--returns`` lookup
filtering) and the ``analyze types`` command.

Abstract interface: ``TypeOracle``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``TypeOracle`` is an abstract base class with three abstract methods:

- ``infer_file(path, project_root) → FileTypes`` — return all type bindings for a file
- ``clear_cache()`` — evict cached results
- ``is_available() → bool`` — check if the backing tool is installed

``type_at(path, line, col) → TypeBinding | None`` is a concrete convenience
method that looks the position up in ``infer_file()``'s result.

Results are returned as ``FileTypes`` (a list of ``TypeBinding`` objects with
positional and name indexes built by ``FileTypes.build_index()``).  ``TypeBinding``
records the name, source location, ``raw_type`` string from the engine, and a
parsed ``TypeDescriptor`` tree.

Backends
~~~~~~~~

Python has three backends.

- **PyreflyAdapter** — shells out to ``pyrefly check --debug-info`` and parses the
  JSON binding dump.  This is the most comprehensive source of type information
  (full binding dump, not just diagnostics) but requires pyrefly to be installed.
  Supports ``infer_batch()`` for multi-file queries in one subprocess call.

- **PyrightAdapter** — starts ``pyright-langserver`` via the LSP protocol and
  queries ``textDocument/hover`` for each identifier collected by ``_collect_symbols()``.
  Type strings are extracted from the hover markdown and parsed into ``TypeDescriptor``
  trees.  The LSP process is started once and reused across calls.

- **TyAdapter** — same approach as PyrightAdapter but using ``ty server``.

TypeScript uses the compiler API via Node. Rust uses ``rust-analyzer`` via LSP.
During crate loading the server can return an empty hover. The client retries
after the server signals readiness.

Cache keys account for the source snapshot, project settings and analyzer
identity. Failed queries remain eligible for a fresh attempt.

Type string parsing
~~~~~~~~~~~~~~~~~~~

``parse_type_string(raw)`` converts type strings from any backend into a
``TypeDescriptor`` tree, handling named types, parameterized generics
(``list[int]``, ``dict[str, int]``), union types (``str | None``), callable
signatures (``(x: int) -> str``), and ``Self@ClassName`` prefixes from Pyrefly.
``TypeDescriptor.matches(constraint)`` performs structural matching: an unknown
constraint acts as a wildcard, a named constraint matches parameterized types by
base name, and union types match if any member satisfies the constraint.

Integration with pattern matching
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``:type[X]`` and ``:returns[X]`` constraints do not restrict the structural
match (any node passes); the matches are then *post-filtered* by
``_filter_matches_by_type_oracle()`` in ``transform/patterns.py``.  This keeps
the Rust matcher simple: any oracle constraint is post-filtered after the Rust
structural matcher returns positional match data.

Engine autodetection
~~~~~~~~~~~~~~~~~~~~~

``detect_type_engine(project_root)`` checks for config files in order
(``pyrightconfig.json`` → ``ty.toml`` → ``pyrefly.toml`` → ``pyproject.toml``
sections), then falls back to tool availability on PATH
(pyrefly → ty → pyright).  ``create_type_oracle(engine="auto")`` combines
detection and instantiation in one call.

Lint engine
-----------

``lint.py`` loads rules from ``.emend/rules.yaml`` (or the file given with
``--config``).  Each rule specifies a ``match`` pattern, a
``message``, an optional ``not-within`` constraint, and an optional ``fix``
pattern for ``--fix`` mode.

The lint engine applies a two-tier scan:

1. **Batch Rust path** — rules whose ``match`` pattern compiles to Rust IR are
   batched into a single ``find_multi_patterns_in_files`` call.  This handles
   the common case of simple pattern rules (function calls, attribute accesses)
   with no structural scope constraint.
2. **Single-file Rust path** — rules with complex patterns or ``not-within``
   constraints are evaluated per-file using ``find_pattern()`` with the Rust
   structural matcher.

``# noqa`` suppression is implemented by tokenizing the source for ``# noqa``
comments, then mapping each comment to its enclosing statement range.  A
suppressed statement suppresses all matches inside it.

Free-threaded Python
---------------------

Python 3.13 introduced an experimental **free-threaded** build (``--disable-gil``)
and 3.14 continues this as a supported configuration.  emend is designed to
take full advantage:

- ``emend_core`` is registered ``gil_used = false``, so all Rust functions
  release the GIL immediately and can run on multiple OS threads simultaneously.
- Multi-file pattern search (``find_pattern_in_project``) and fact extraction
  (``AnalysisStore``, used by indexing and by ``refs`` when files are stale)
  fan files out over a ``ThreadPoolExecutor``; on free-threaded Python those
  workers run the Rust extension in parallel.
- ``rename`` does not use a Python thread pool.  Its file pre-filters
  (``find_name_in_files``, ``read_and_filter_files``) are parallelised inside
  the Rust extension with rayon.

To enable free-threaded speedups, install emend with a free-threaded Python:

.. code-block:: bash

   uv tool install --python 3.14t emend

Fact identities and language boundaries
------------------------------------------

Qualified names remain human-readable (for example, ``api.common``), but are
not globally unique: Python and TypeScript can both define that name.
The FactGraph schema stores symbols by ``(qualified_name, file_path)`` and
records each file's effective configured language in ``file_namespace``.
JavaScript and TypeScript share a namespace; Rust and Python do not.
This metadata survives incremental updates and JSON serialization, including
project-configured file extensions.

Built-in call, reference, dead-code and impact queries keep recursive edges
within a language namespace. File selectors supply that namespace; bare-name
read-only queries aggregate namespaces without connecting them. Destructive
cascade planning rejects ambiguous names. Same-language module-resolution
ambiguities are not resolved by this language boundary.

Custom CozoScript queries intentionally see all stored facts. Join
``file_namespace[file_path, namespace]`` explicitly when relating names across
files. ``decorator_on`` now has columns ``symbol_qn, decorator, file_path``;
``func_summary`` has ``func_qn, param_name, file_path, flows_to_return,
flows_to_sink, sink_label``. Public metadata constructors accept a trailing
``file_path``; omitting it requires an unambiguous definition owner. Existing
persistent fact caches rebuild automatically after the schema change.

Interned paths and qualified names
----------------------------------

A file path or a qualified name is repeated in nearly every fact row, so the
fact database stores each such text once and refers to it by an integer id.
Two relations hold the dictionary, in the same database as the facts:
``intern[text, id]`` and ``interned[id, text]``. Ids are at least 2\ :sup:`40`
(the empty string is exactly 2\ :sup:`40`), which no line, column or block
number reaches.

The id columns are every ``file_path`` and ``importing_file``, and the
qualified-name columns ``qualified_name`` (of ``symbol`` and
``exported_symbol``), ``module_qualified_name``, ``symbol_qn``, ``caller_qn``,
``callee_qn``, ``func_qn`` and ``parent``. Everything else is text as before,
including ``name``, ``kind``, ``decorator``, ``var_name``,
``import.imported_module``, ``source_loc.loc_id``, the in-file
``search_symbol.qualified_name`` (``Class.method``) and the absolute
``file_revision.file_path``.

Results are decoded: rows returned by ``emend analyze facts``, the MCP tools,
policy ``datalog`` checks and ``FactGraph.run_query`` carry the text, in the
order of that text. The Python API takes and returns text throughout. Rule
bodies that join these columns with each other need no change, because ids are
equal exactly when the texts are.

Custom CozoScript does see the ids *inside* a script:

- A string literal written in an id column of a stored relation stands for
  its id, so this works as it reads::

      ?[callee, line] := *call["pkg.mod.func", callee, _, line, _, _, _]

  The literal has to be the whole of the column's position (or the value of
  ``column: "..."`` in the named form).  A comparison such as
  ``caller == "pkg.mod.func"`` compares an id with text and matches nothing.
  Look the id up instead::

      ?[callee, line] := *intern["pkg.mod.func", caller],
                         *call[caller, callee, _, line, _, _, _]

- String functions and regular expressions need the text. Bind it from the
  id::

      ?[name] := *symbol[qn, _, _, _, _, _, _], *interned[qn, name],
                 starts_with(name, "pkg.mod.")

- ``:order`` on an id column sorts by id. Bind the text as above and order by
  it instead. Without ``:order``, rows come back in text order.
- An integer in a result that happens to be a stored id is returned as that
  id's text.

Existing fact databases are rebuilt once after this storage change.

Build system
------------

The project uses `maturin <https://www.maturin.rs>`_ as its build backend.
``pyproject.toml`` declares ``build-backend = "maturin"`` and a ``[tool.maturin]``
section that points at ``rust/Cargo.toml`` and sets ``module-name =
"emend.emend_core"``.  maturin compiles the Rust crate and packages the resulting
shared library alongside the Python source into a single platform wheel.  Users
receive one wheel with no additional binary dependencies.

Version numbers are stored in ``rust/Cargo.toml`` and propagated to Python
metadata automatically by maturin (``dynamic = ["version"]`` in ``pyproject.toml``).
