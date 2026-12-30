# Changelog

## Unreleased

- Add experimental Lean 4 support for declaration and proof selectors, structural
  patterns, lint fixes and migrations. The Python CLI uses fresh Lean `.ilean`
  indexes for references and transitive declaration impact. For trusted code,
  `emend edit set … --verify` checks a proof with the project's Lean compiler
  and rejects transitive uses of `sorryAx` before writing with `--apply`.
  `emend analyze goals` shows the initial goal with the solution masked.
  Failed proof checks can return structured goals and hypotheses for retries.

## 0.6.0

### Upgrade notes

- The fact database is now plain SQLite read and written by emend's Rust
  extension (CozoDB is no longer linked in), `lark` is no longer a dependency,
  and cache serialization uses `msgspec` instead of `pickle`. The fact database
  is rebuilt once automatically after upgrading, and an existing `parse.db` is
  converted in place and shrinks on the next `emend tool index`.
- **Custom CozoScript** (policy `datalog` checks) now sees integer ids in the
  path and qualified-name columns (`intern` and `interned` relations). A string
  literal written in such a column, as in `*call[caller, "os.system", ...]`,
  still works: it stands for its id. A comparison (`callee == "os.system"`),
  a string function, or `:order` on such a column sees the id, so bind the text
  first with `*interned[id, text]`, or the id with `*intern["pkg.mod.func", id]`.
  See "Interned paths and qualified names" in the technical details.
- **Flow findings change in both directions** due to method-receiver tracking
  and attribute-level taint propagation (see "Flow analysis" below).
- For JavaScript and TypeScript, editor reference search now finds references
  under the fact graph's dotted name (`util.run`) where the search index
  previously used the slash-separated module path (`util/run`).

### Native SQLite, Datalog, and Rust engine

- Replaced CozoDB with plain SQLite read and written directly by emend's Rust
  extension, and replaced `lark` with native Rust parsers for selectors and
  patterns (the `.lark` files remain as reference grammars).
- Policy `datalog` checks run on emend's own evaluator of the CozoScript 0.7.6
  subset emend uses (stored and inline relations, rules, recursion, stratified
  negation, `or`, aggregates, the common functions, `:order`, `:limit`,
  `:timeout`, `:assert`). A script that uses anything outside it, names an
  unknown rule or function, or is unstratifiable is an error, not an empty
  result.
- Experimental: `make rust-bin` builds a standalone `emend` binary with no
  Python dependency. It implements a subset of the CLI and MCP server and
  exits with status 2 on anything it does not support; the Python package
  remains the supported tool.
- Cache rows are no longer unpickled. `.emend/cache` lives inside the analysed
  checkout, so a repository could ship a cache that ran code when read; every
  serialized row is now compressed JSON (via the new `msgspec` dependency).

### Flow analysis

- Flow rules and `analyze trace` follow a value through a method called on it.
  `eval(data.strip())` and `clean = data.strip(); eval(clean)` were not
  reported for a tainted `data`: only arguments counted as inputs of a call,
  so any method call laundered the value. **Expect new findings** where taint
  reaches a sink through a method call.
- A sink or sanitizer may capture the value a method is called on.
  `flows-to: "$QUERY.execute()"` never fired, and `not-through:
  "$TEXT.escaped()"` never sanitized.
- Flow analysis tracks taint per attribute. `box.raw = tainted` taints
  `box.raw`, not `box` or `box.other`, and the attribute keeps its taint when
  the object crosses a resolved call: as the value a method is called on, as an
  argument, as a return value, and back out of a method that stored into it.
  A resolved constructor taints only the attributes it stores into. Where the
  analysis cannot see which part of an object is read or written (an opaque
  call, a base class outside the project) it falls back to the whole object.
  See "Attributes and containers" in the linting guide. **Findings change in
  both directions.** New: taint that crosses a call inside an attribute, a read
  below a tainted attribute (`box.raw.strip()`), and a container read whole
  after an element store (`params["q"] = tainted; execute(sql % params)`).
  Gone: `Box(tainted).untouched_attribute`, a store into the object a name
  held before it was rebound, and `box.other` after `box.items.append(tainted)`.
- Instance attributes are no longer confused with locals. In Python `self.raw`
  was recorded as the variable `raw`, so a clean store to the attribute cleaned
  a tainted local of the same name and the reverse. In TypeScript and Rust
  `this.raw` and `self.raw` were not recorded at all; they are now.
- A call on `self` resolves to a method of the same class or of a base class
  in the same file, and `super().method()` to the base class's method. Two
  classes that each define `get` or `__init__` used to leave every such call
  unresolved.
- Whole-project `analyze trace` and flow rules now finish on large projects:
  call and container linking no longer rescan every occurrence per call site,
  and control-path flow rules (a rule whose sanitizer is called somewhere, or a
  source in code connected to a `finally`) now cover only the functions the
  value reaches instead of every call-connected function (four whole-project
  flow rules over Django: 30 s, 3.3 GB).

### Indexing, storage, and performance

- Commands that read facts no longer copy `facts.db` or leave a private copy
  behind. The published database is opened through a hard link (copied on
  Windows), private generations are removed at exit, and copies abandoned by
  earlier versions or killed processes are swept automatically.
- Much smaller and faster fact indexes: flow occurrences are stored as one
  compact value per file instead of a row each, database keys are stored once
  instead of twice, facts are written with a bulk import, the redundant
  per-file fact cache is gone, each file path and qualified name is interned
  once as an integer id (`intern` and `interned` relations), and freshly built
  `facts.db` files are compacted before publication (for Django, `facts.db`
  shrank from 755 MB to 367 MB).
- A much smaller search index. `parse.db` no longer keeps its own copy of
  every reference (the fact graph has them), stores each file path once, and
  its full-text index holds neither a copy of the text nor trigram positions.
  For Django it shrinks from 411 MB plus a 32 MB write-ahead log to 32 MB.
- Write-ahead logs are emptied when indexing finishes; they were left at their
  largest size.
- A cold index parses each file once. Fact extraction now returns the symbol
  rows and name set that the search index used to derive with a second parse
  (Django: 25 s to 19 s).
- A query on a project with no index stores facts a few files at a time
  instead of holding the whole project's facts in memory first.
- Adding or removing a module, and reverting a file's content, now re-parse the
  affected files instead of loading cached per-file facts. A changed set of
  modules builds a new fact generation rather than rewriting every row of the
  old one, so the first query afterwards costs about as much as a cold index
  (Django: 23 s, where rewriting took 90 s).
- `analyze deadcode` is about three times faster on a large project (Django:
  104 s to 35 s). It made a database query per file and per symbol, and ran
  its analysis for languages with no symbols.
- Faster pattern linting and repeated queries: language lookup no longer
  rescans installed plugins per file, reading up-to-date facts scans the
  project once without waiting on the publication lock, embedded SQL, Jinja,
  and GraphQL detection parses each file once instead of seven times, the
  project scan asks the file system about each directory once, and updating
  facts after an edit copies the database as a file and removes the edited
  file's rows by file (Django: warm `analyze refs` 2.7 s to 1.4 s; first query
  after an edit 4.3 s to 1.6 s).

### Editor search and fixes

- Editor reference search (`references`, the fallback for incomplete patterns,
  members offered after a dot) reads the fact graph as of the last index and
  accepts the name a symbol has within its file (`Widget.render`, as the picker
  shows it) as well as its full qualified name; the former previously found
  nothing. The first such lookup after an index reads the name dictionary into
  memory.
- The incomplete-pattern fallback now reports when its results were truncated.
- JavaScript and TypeScript re-exports (`export * from './x'`,
  `export { a } from './x'`) are stored under the module's name. They were
  stored under a name built from the absolute path of the checkout, so a
  barrel file was missing from the references of what it re-exports.
- `analyze facts --transitive` no longer crashes with a `TypeError`, and its
  depth bound counts the shortest call chain.
- A rules file whose `rules` is a list, or whose rule is not a mapping, is an
  error. It was read as a file with no rules, so `emend check` passed.
- `emend tool index` builds the search index for every language in the
  project. It indexed Python only unless `--language` was given, and handed a
  type engine files of languages it does not check.

## 0.5.6

- Added Python 3.15 and free-threaded 3.15t support, including CI and release
  wheels. Free-threaded 3.13t support was retired following the PyO3 upgrade;
  ordinary Python 3.13 and free-threaded 3.14t remain supported.
- Development builds now honor `PYTHON_VERSION` and accept absolute virtualenv
  paths. `make venv` now creates the development environment as documented.

## 0.5.5

- The Vim/Neovim picker now shows ordinary files while indexing runs in the
  background, then refreshes the current query automatically when ready.
- Fixed flow analysis across exception handlers, sanitizers, and surviving
  values, including control flow through `finally` blocks.
- Large diff selections now use compact intervals instead of one entry per
  changed line. Git patch payloads are parsed from disk, further reducing memory
  use, and impact analysis skips symbol boundaries outside changed intervals.
- Faster repeated file-picker searches and sanitizer checks. Native flow
  extraction retains a sparse control graph through empty finalizers instead
  of expanding their combinations.
- Removed unused indexing metadata and SQLite import/DSL caches. Existing
  cache upgrades preserve editor results and work on SQLite older than 3.35.
  `index --status` no longer displays the obsolete import-edge count.
- Type analysis now reports failed inference instead of returning successful
  empty results. Missing or incompatible TypeScript compilers show an
  actionable diagnostic; TypeScript 7 support remains pending.

## 0.5.4

- Fixed virtualenv exclusion during source discovery and stopped `index` from
  traversing installed dependencies by default.
- Faster cold indexing: Pyrefly now overlaps source extraction, with results
  revalidated before caching. Warm indexing continues to reuse cached types.

## 0.5.3

- Added `--diff [RANGE]` to analysis commands and checks. Without a range,
  use staged changes if present, otherwise changes since the PR/default-branch
  merge base. Reports retain analysis context and unchanged duplicate partners.
- `dupes -v` shows matched source; `dupes --near` now accepts `--min-lines`.
- Source discovery now skips `static/` and Cargo `target/`. Index progress
  covers all analyzed languages, and slow files no longer leave workers idle.
- Fixed impact analysis with nested project paths. Diff selection handles Git
  presentation settings, unstaged line shifts, and non-UTF-8 patch content;
  checks retain finding spans so body-only edits remain reportable.

## 0.5.2

- Linux wheels for free-threaded Python 3.13 and 3.14 now support glibc 2.17+
  on x86_64 and aarch64, instead of requiring glibc 2.39.
- Extended exact and statement-sequence duplicate detection to Rust and
  TypeScript/JavaScript, including TSX/JSX. Added experimental `emend dupes
  --near` to show near-clone differences for review across those languages
  and Python; findings are review candidates, not confirmed bugs.
- Fixed duplicate matching around string escapes and Rust/TypeScript local
  scope resolution, including Rust tail expressions and arrow parameters.
- Faster cold indexing: parallel file extraction streams into fact storage,
  with type checking overlapping fact processing. Cold fact builds use more
  temporary memory to reduce disk writes; incremental updates remain disk-backed.
- Ordinary indexing no longer precomputes duplicate analysis; duplicate
  detection prepares its data on demand.
- Prevented long native database operations from stalling Python threads and
  fixed transaction completion and failure handling.
- Preserved dotted TypeScript module names during cross-file resolution.

## 0.5.1 (2026-09-08)

### Upgrade note

- Removed the obsolete `trace --max-iterations` option. Use
  `--max-chain-depth` to bound flow traversal.

### Analysis and language support

- Extended structural patterns across Python, TypeScript, and Rust while
  preserving partial definitions, globs, wildcards, and captures. Malformed
  trailing syntax is now rejected, and exception-alias captures are correct.
- Added Rust resolution for inherent methods, qualified calls, top-level `use`
  aliases, and method calls whose receiver type is available from syntax.
- Corrected flow behavior across overwrites, branches, sanitizers, effects,
  cross-file calls and returns, including endpoints with multiple captures.
- Fixed duplicate detection to preserve semantic differences and report real
  maximal statement runs without treating comments as code.

### Dead code

- Made `--exclude-path` resolve relative to the project root and avoid matching
  similarly named siblings. Relative imports and member references now count.
- Reports dependencies used only by unused code briefly under their unused
  roots. Use `--include-transitive` to list them as separate findings.

### Reliability

- Analysis and editor results now refresh after file additions, edits, branch
  changes, and unsaved-buffer updates while reusing identical-content work.
- Fixed empty batch replacements, symlink traversal cycles, and cache results
  leaking between different files or mutable callers.

## 0.5.0 (2026-09-01)

### Upgrade notes

- `emend analyze deadcode` now reports unused modules and private symbols and
  methods by default, and ignores references from tests by default. Use
  `--no-unused-modules`, `--exclude-private`, or `--include-test-references`
  to restore the previous scope.
- The optional MCP integration now requires `mcp>=2.0`. Reinstall or upgrade
  with `pip install -U 'emend[mcp]'`; MCP mode now supports free-threaded
  Python 3.14 as well as the other supported Python runtimes.
- Mutable `parse.db` and `facts.db` analysis snapshots are now local to each
  Git worktree. User-authored mappings remain shared, and stale analysis
  databases are rebuilt automatically.

### Dead code and indexing

- Made `emend deadcode` cold starts fact-only: type inference, editor FTS, and
  duplicate-code caching stay lazy, and empty fact databases are rebuilt
  instead of triggering the slow in-memory fallback.
- Dead-code results now include unused Python modules and private symbols and
  methods by default, while references from tests are ignored by default.
  Use `--no-unused-modules`, `--exclude-private`, or
  `--include-test-references` to opt out.
- Added packaging-metadata and Python CLI entry-point recognition, plus
  import/constructor and cached-type resolution for framework decorator
  receivers such as FastAPI routers and Typer applications.
- Removed a non-indexable private-member query that could grow quadratically,
  and fall back to threads when a runtime cannot create a process pool.
- Made the FactGraph the single owner of its schema, refresh long-lived graphs
  when the source manifest changes, and recover from stale or corrupt facts and
  duplicate caches instead of leaking database errors.

### MCP

- Migrated the server to the MCP v2 `MCPServer` API and removed unused MCP CLI
  dependencies.
- Removed eager whole-project indexing during MCP startup. Tools now build or
  refresh analysis data lazily when a request needs it.
- Made MCP search summaries preserve project/module hierarchy, return cleanly
  for empty globs, and honor the requested impact output projection.

### Rules and analysis

- Added list-valued `not-through` sanitizer alternatives for flow rules and
  made required/sanitized path points work when they coincide with a source or
  sink endpoint.
- Fixed exact `# noqa` tag handling, slash-aware path globs, CFG identity and
  line spans for same-named functions, exported-symbol ownership in incremental
  facts, and unavailable type-oracle reporting.
- Made `analyze impact --output tests|graph --json` return only the requested
  projection, matching its text output and MCP behavior.

### Editing and language support

- Made the global `--language` override select the requested grammar throughout
  single-file, multi-file, glob, and Rust-backed pattern operations, without
  leaking that selection into later CLI invocations.
- Enforced the complete Python parameter ordering invariant when adding
  positional-only, positional-or-keyword, keyword-only, variadic, and defaulted
  parameters.
- Fixed one-pass replacement-template interpolation, anonymous `$_` captures,
  alias re-exports, relative package imports, regex backreferences, and import
  updates when moving symbols with local dependencies.

### Reliability and maintenance

- Centralized best-effort exception handling so environmental failures degrade
  gracefully while programming errors and process-control exceptions remain
  visible.
- Simplified repeated source branches and compacted overlapping regression-test
  setup, reducing both total code size and measured cyclomatic complexity.
- Refreshed CI actions, isolated workflow concurrency by Git ref, and corrected
  virtual-environment rebuild dependencies.

## 0.4.1 (2026-07-09)

### Performance

- Reduced fully cached `emend index` runs from tens of seconds to roughly one
  second on large projects by skipping redundant FactGraph reconstruction and
  whole-project duplicate-analysis setup.
- Reduced cold facts-index CPU work by fast-pathing qualified-name
  normalization and memoizing CFG block lookup per source line.
- Added phase-aware progress output for type analysis, full-text indexing,
  FactGraph construction, and duplicate analysis.

### Type inference

- Changed `emend index` to use Pyrefly by default. Repository-based type-engine
  detection remains available with `--type-engine auto`.

## 0.4.0 (2026-07-09)

### Highlights

- **TypeScript and Rust analysis parity.** References, callers, callees, call
  graphs, dead-code detection, lint and flow rules, impact analysis, and both
  intra- and interprocedural trace analysis now share the tree-sitter/Rust and
  FactGraph pipelines across Python, TypeScript, and Rust.
- **Datalog-backed trace analysis.** Trace, flow, policy, and sequence checks now
  run on a unified FactGraph engine, with path-sensitive sanitizers,
  scope-bounded sanitizers, field/subscript tracking, effect predicates such as
  `writes($X)` and `reads($X)`, type-conditioned filtering, and temporal
  sequence rules. Framework presets are available for Django, Flask, FastAPI,
  SQLAlchemy, Express, Next.js, React, Axum, Actix Web, Diesel, sqlx, and Node
  SQL libraries.
- **Duplicate-code detection.** The new `emend analyze dupes` command finds
  structural duplicate clusters using AST canonicalization, Merkle hashing,
  and sibling-sequence winnowing, with configurable boilerplate suppression.
  Duplicate detection is also available from lint, policy, and MCP checks.
- **Incremental project facts and faster indexing.** `facts.db` can now update or
  remove individual files instead of rebuilding the project. Index extraction
  is parallelized, common graph queries have optimized access paths, and cached
  status reports include the indexed Git revision and timestamp.
- **Richer Vim integration.** The editor plugin adds incremental background
  indexing, unsaved-buffer snapshots, local outline and impact navigation,
  semantic hotkeys, result provenance, query history, CFG-informed completion
  ranking, module-map management, and improved goto-definition behavior.

### Analysis and automation

- Added cross-language type-oracle support for Python, TypeScript, and Rust,
  including type and return constraints in patterns.
- Added unreachable-block reporting through the indexed FactGraph and improved
  CFG precision for exception handling and control-flow terminators.
- Added transitive parameter-to-sink propagation for multi-hop call chains.
- Added incremental editor search with file-path fallback and support for live,
  unsaved buffer contents.
- Expanded MCP tools for search, transforms, references, analysis, checks,
  fact queries, mappings, and grammar/cookbook discovery.

### Architecture and compatibility

- Split the CLI, transform engine, checks engine, and MCP server into focused
  packages while preserving their public import facades and command aliases.
- Replaced hand-written source import parsing with tree-sitter extraction and
  standardized Rust/Python source positions on zero-based indexing.
- Consolidated lint and policy configuration in `.emend/rules.yaml` and added a
  unified `emend check` entry point for CI.
- Added explicit `click` compatibility for free-threaded Python 3.14 builds.

### Reliability

- Improved Unicode-safe byte-range editing, nested-call rewrite parsing,
  module rename/move import updates, file-cache invalidation, single-file
  search, goto-definition, CFG locations, trace path identity, and structured
  MCP/CLI error handling.

### Removed

- **Legacy `.emend/patterns.yaml` and `.emend/policies.yaml` fallback paths.**
  All rule loading now requires `.emend/rules.yaml` (the canonical layout
  added in the simplify roadmap). Migrate by renaming or merging legacy
  files into a single `rules.yaml` document. Users with the old filenames
  will see a clear "Config file not found" error pointing at the expected
  path.

### Trace Analysis (renamed from `taint`)

- **Renamed `taint` → `trace`**: The taint analysis engine is now called "trace" to reflect that it is a general labeled data-flow tracer, not only for security taint analysis. All classes (`TraceConfig`, `TraceSource`, `TraceSink`, `TraceSanitizer`, `TraceViolation`), source files (`trace.py`, `trace_presets.py`), CLI commands (`emend trace`), Datalog relations (`trace_flow`, `trace_source`, `trace_sink`), and YAML config sections (`trace:`) have been renamed.
- **Object-sensitive dispatch**: `method_call_types()` on `FactGraph` joins `method_call` with `type_binding` to resolve receiver types, enabling `type_constraint` filtering on method-call patterns.
- **`TraceDatalogConfig` dataclass**: Groups the 9 parameters of `trace_propagation_datalog()` into a single config object for cleaner call sites.
- **`_inline_relation()` helper**: Extracted common CozoScript inline-relation building pattern used across 12+ sites in `fact_graph.py`.
- **Deduplicated blocker resolution**: `compile_sequence_rule()` blocker loops (`not_through` / `not_through_scope`) consolidated into a shared `_resolve_blockers()` helper.
- **Cached type constraint parsing**: `evaluate_type_constraint()` now caches parsed constraint expressions via `functools.lru_cache`.

## 0.3.0

### Features

#### Impact Analysis (`impact` command)

- **New `impact` command**: Compute the transitive set of impacted symbols from a change via reverse-caller BFS closure
  - `emend impact mymodule.py::func` — from a selector
  - `emend impact --diff HEAD` — from a git diff (auto-maps changed lines to symbols)
  - `--output symbols` (default), `tests`, or `graph` for witness edges
  - `--json` for structured output, `--max-depth` to limit traversal

#### Trace Analysis (`trace` command, formerly `taint`)

- **New `trace` command**: Intraprocedural trace analysis tracking value flow from sources to sinks within individual functions
  - Configurable via `trace` section in `.emend/patterns.yaml` with `sources`, `sinks`, `sanitizers`, and `labels`
  - Propagates traced labels through variable assignments; sanitizers remove labels before sink checks
  - `--trace` shows full propagation path from source to sink
  - `--label` filters to a specific trace label; `--json` for structured output

#### Flow-Based Lint Rules

- **New `flows-from` / `flows-to` / `not-through` lint rule predicates**: Define data-flow lint rules in `.emend/patterns.yaml` that detect when values matching a source pattern reach a sink pattern without passing through a sanitizer
  - Intraprocedural analysis within each function body
  - `FlowWitness` traces show source, propagation chain, and sink
  - Integrates with existing `# noqa` suppression and `--rule` filtering

#### Unified Module Mapping System (`map` command)

- **New `map` command**: Unified identifier and module mappings with subcommands:
  - `add`, `add-module` — create mappings
  - `lookup`, `search` — query mappings
  - `resolve`, `resolve-file` — resolve identifiers to file paths with import-aware Tier 3 resolution
  - `rm`, `rm-module`, `list-modules`, `update-module` — manage mappings
- **Smart module resolution**: Follows re-exports at any depth, resolves plain module paths to `__init__.py`, handles snake_case file names
- **Dotted selector support**: Extended selectors with dot notation (e.g., `module.submodule::Symbol[component]`) for navigating nested structures and re-exports

#### Vim Plugin Improvements

- **`:EmendGoto` fixes**: Smart navigation with local variable support and file context passing for import-aware resolution
- **Enhanced `:Emend` search**:
  - File path search via FTS5 trigram index with fuzzy subsequence matching
  - Auto-detection of file-like queries (`/` or known extensions)
  - File results displayed with distinct styling and higher scores
- **Improved C-Space completion**: Better filtering and result scoring
- **Selection highlighting**: Fixed caret display during navigation (`j`/`k`/`C-n`/`C-p`) with extmark-based selection

#### Multi-Language Environment Lookup

- **Environment lookup generalization**: Renamed `venv_lookup` to `environment_lookup` to support all languages
- **TypeScript/JavaScript support**: `node_modules` directory lookup for installed npm packages
- **Rust support**: `target/` directory lookup for Cargo build artifacts and workspace crates
- **Language-specific defaults**: Each language (`languages/python/config.toml`, `languages/typescript/config.toml`, `languages/rust/config.toml`) now includes environment lookup configuration with appropriate default paths

### Configuration Changes

- Renamed project config section from `[venv_lookup]` to `[environment_lookup]`
  - Old function names (`get_venv_lookup_config`, `resolve_venv_site_packages`) deprecated but remain for backward compatibility
  - New functions: `get_environment_lookup_config()`, `resolve_environment_path()` in `project_config.py`

---

## 0.2.0

### Features

#### Lint Engine

- **`# noqa` inline suppression** (PR #6): suppress violations per-line with `# noqa`, `# noqa: emend:rule-name`, or mixed with other linter tags (`# noqa: E501, emend:no-print`).
- **pre-commit integration** (PR #4): emend can run as a pre-commit hook via `.pre-commit-hooks.yaml`. Add `emend-lint` to your `.pre-commit-config.yaml`.

#### Pattern Replace: `${NAME.content}` String Interpolation (PR #10)

Replace patterns can now extract the inner content of a captured string literal by appending `.content`:

```bash
# Captured $X = "foo" → substitutes foo (quotes stripped)
emend replace 'Union["$X", $Y]' '${X.content} | $Y' src/ --apply
```

Use `${NAME.content}` in a replacement template to strip surrounding quotes from a captured string node. If the captured node is not a string literal, the replacement is skipped for that match. Useful for migrating `Union["X", Y]` (deferred-annotation style) to PEP 604 `X | Y` union syntax.

#### `emend deadcode` detection

* Traces references to find unreferenced symbols.
* False positive reduction:
  * Uses heuristics to see where symbols may be referenced as strings.
  * Special-cases common framework decorator names like `@post`.
* Finds last reference in git.
* May be used in lint, but is too slow to use as a pre-commit hook on large projects.

#### Performance

Refactored much of the codebase to use Rust, tree-sitter, and Python free-threading.

#### Complete tree-sitter migration

LibCST has been fully replaced by the Rust `emend_core` extension built on tree-sitter. All pattern matching, symbol collection, scope resolution, and code transformation now runs through the Rust backend.

- **Removed `parse_cache`** — the LibCST parse cache table is no longer needed; all caching is content-hash based via the scope resolver and symbol index.
- **Removed all LibCST visitors and transformers** — `PatternFinder`, `ConstrainedPatternFinder`, `PatternReplacer`, `_SymbolRenamer`, `ComponentSetter`, `ComponentAdder`, `ComponentRemover`, `SymbolRemover`, `_ReferenceFinder`, `_CallerFilter`, `_CalleeCollector`, `_ImportOriginCollector`, `_BulkReferenceFinder`, and others have been replaced by Rust equivalents.
- **Rust structural matcher** covers all Python expression and statement types: assignments, comprehensions, f-strings, imports, compound statements (`if`/`while`/`for`/`with`/`try`), lambda, walrus, and more.
- **`PyScopeResolver`** provides qualified name resolution, reference finding, and dead code analysis entirely in Rust.
- **`PyFileTransform`** handles all code mutations via non-overlapping byte-range edits.

#### Language configuration reorganization

Language-specific configuration is now organized in per-language directories under `languages/`:

```
languages/
├── python/
│   ├── config.toml      # Scope resolver config
│   └── symbols.scm      # Tree-sitter symbol query
└── typescript/
    └── config.toml      # Scope resolver config
```

Documentation now includes a guide for adding new language support.

---

## 0.1.0 (2026-02-22)

Initial public release.

### Features

#### CLI Consolidation

The command surface was unified to reduce cognitive overhead:

- **Merged** `find`, `lookup`, `list-symbols`, `query`, `show`, `get` → unified `search` command that auto-detects mode from the query (`$` → pattern mode; `::` → lookup mode; bare path → summary mode). All old names remain as aliases.
- **Merged** `callers`, `find-references` → `refs`. Added `--calls-only` to filter to call sites; `--writes-only` and `--reads-only` for read/write context.
- **Merged** `rename-symbol` and `rename-module` → `rename`. Mode auto-detected: selector with `::` renames a symbol; bare path renames a module.
- **Merged** `move-module` → `move`. Same auto-detection.
- **Unified** `--output` flag: `code`, `location`, `selector`, `summary`, `metadata`, `json`, `count`, with optional `::flat` and `::dedent` modifiers.
- **Unified** `--where` flag for scope/structural constraints.

#### Documentation

- Full Sphinx documentation at [lucaswiman.github.io/emend](https://lucaswiman.github.io/emend/) covering commands, patterns, selectors, linting, installation, quickstart, and recipes.
- GitHub Pages CI/CD for automatic doc publishing.

#### Versioning

- Git tag-based versioning via `hatch-vcs`; no hardcoded version numbers.

### Known Limitations / Future Work

See [`TODOS.md`](TODOS.md) and [`ideas/FUTURE_WORK.md`](ideas/FUTURE_WORK.md). Short summary:

- `$X:stmt` type constraint is parsed by the grammar but not fully implemented.
- `graph`, `callers`, and `refs` use per-file `QualifiedNameProvider`; switching to `FullRepoManager` + `FullyQualifiedNameProvider` would improve cross-file name resolution
