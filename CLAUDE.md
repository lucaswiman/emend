# emend Development Guide

## File Locations

### Source Code (`src/emend/`)

#### CLI surface

| File | Purpose |
|------|---------|
| `cli.py` | Wires command functions from `cli_*.py` into the Typer `app` and the `edit` / `analyze` / `tool` / `map` subapps. Holds `main()`. Most command bodies live in the `cli_*.py` files. |
| `cli_base.py` | Shared CLI helpers: `app`/`edit_app`/`analyze_app`/`tool_app` Typer instances, the `cli_error_handler` context manager, `ApplyFlag`/`JsonFlag` annotated types, `resolve_files`, `parse_where_clause`, `QueryShape`, top-level `--version` callback. |
| `cli_find.py` | `find` (and hidden aliases `grep`, `search`, `show`, `get`, `lookup`, `ls`) — unified search command. |
| `cli_edit.py` | `set`, `rm`, `delete`, `add`, `replace`, `cp` (copy-to), `rename`, `mv` (move), `batch`, `saturate`. |
| `cli_analysis.py` | `refs`, `graph`, `deadcode`, `impact`, `types`, `trace`, `facts`, `cfg`, `dsl-debug`, `dupes`. |
| `cli_checks.py` | `lint`, `policy`, `check` (the unified runner that calls into `checks/engine.py`). |
| `cli_map.py` | `map add` / `add-module` / `lookup` / `search` / `resolve` / `rm` / `rm-module` / `list-modules` / `update-module`. |
| `cli_tooling.py` | `index`, `editor-search`, `editor-server`, `mcp`. |
| `cli_output.py` | Shared output helpers: `format_json(data)` and `emit_json(data)` for consistent JSON serialisation across CLI commands. |

#### Core engine

| File | Purpose |
|------|---------|
| `transform/` | Core engine package (was `transform.py`). Re-exports, from its 12 submodules, the names callers import as `from emend.transform import X`; everything else is imported from the defining submodule. Submodules: `__init__.py` (re-export facade), `cache.py` (SQLite `parse.db` and `facts.db` management), `components.py` (component access, modification, and diff generation), `deadcode.py` (dead code detection: symbols, blocks, modules, safe deletion), `dispatch.py` (unified command dispatch: lookup, edit, add), `impact.py` (impact analysis: reverse-caller BFS closure, diff-to-selector mapping), `index.py` (symbol index, QN cache, and venv index management), `patterns.py` (pattern matching, find, replace, copy, and symbol source utilities), `project_iter.py` (project file iteration, pattern search, and module utilities), `refs.py` (reference finding, callers, callees, and call graph generation), `rename_move.py` (symbol and module rename/move operations), `venv_index.py` (separate venv symbol cache backed by `parse_venv.db`), `verification.py` (compiler-checked component edits and initial proof states, through the plugin's `edit_verifier`). |
| `pattern.py` | Pattern parsing (backed by native Rust recursive-descent parser in `rust/src/syntax.rs`) and Rust IR compilation with `$METAVAR` support. |
| `component_selector.py` | Extended selector parser (`file.py::Sym[component][accessor]`), backed by native Rust parser in `rust/src/syntax.rs`. |
| `ast_commands.py` | List-symbols and copy-to commands (uses Rust `emend_core` for symbol collection). |
| `ast_utils.py` | AST traversal utilities backed by `emend_core.collect_symbols_from_str()`. |
| `query.py` | Symbol collection and filtering for `lookup` (uses `PyScopeResolver`). |
| `cfg.py` | Per-function CFG: `build_cfgs_for_source/file()`, `find_unreachable_blocks()`, text/JSON/DOT formatters; wraps `emend_core.PyCfg`. |
| `location_resolver.py` | Pattern match → exact CFG-block resolver: `ResolvedLocation` (frozen dataclass), `LocationResolver` (FactGraph-backed or on-the-fly), `MODULE_LEVEL_FUNC`/`MODULE_LEVEL_BLOCK` sentinels. |

#### Analysis engines

| File | Purpose |
|------|---------|
| `fact_graph.py` | Relational fact model and Datalog query layer, backed by native SQLite + Rust (`emend_core.PyFactDb`, `rust/src/fact_db.rs`, `rust/src/datalog.rs`, `rust/src/fact_linker.rs`). Fact dataclasses (`SymbolFact`, `CallFact`, `ReferenceFact`, `DefUseFact`, `CfgBlockFact`, …); `FactGraph` class: `extract_and_replace_files()` runs parallel Rust extraction+linking+SQLite writes (`replace_extracted()`/`remove_files()` for Python-provided batches; `update_files()`, `build_from_files()` and `build_from_project()` are legacy entry points with no production caller; `from_json()` backs `AnalysisStore.detached_facts()`); native Rust graph/query methods (`refs_datalog`, `callers_datalog`, `callees_datalog`, `graph_datalog`, `dead_code_unified`, `unreachable_blocks_datalog`, `impact_closure`, `cascade_dead`) plus custom stratified semi-naive Datalog (`run_query`; `rust/src/datalog.rs` implements the CozoScript 0.7.6 subset that `tests/test_emend/test_datalog_engine.py` pins, and anything outside it must raise, never return an empty result); flow occurrences are stored per file in the `flow_blob` relation (LZ4-compressed) and read with `flow_events()`/`flow_edges()` or directly in Rust by `PyFlowEngine`. File paths and qualified names are stored as integer ids (`intern` table, starting at `ID_BASE = 1 << 40`): writes encode them by column name, Rust decodes query results back to text, and the Datalog engine itself (for every caller: `run_query`, policy checks, the standalone CLI and MCP server) rewrites a string literal written in an interned column of a stored relation to its id; a comparison such as `caller == "pkg.f"` still sees the id. |
| `trace.py` | Trace/taint analysis. `TraceConfig`, `TraceSource`, `TraceSink` (optional `effect: writes($X)/reads($X)`), `TraceSanitizer` (`quantifier: all_paths/some_path`), `TraceScopeSanitizer` (scope-bounded kills), `TraceViolation` (aliases of the `checks/flow.py` types). Thin adapter: `run_trace_analysis()` and `run_interprocedural_trace()` both call `checks.flow.evaluate_compiled_flow()` (with parallel Rust `PyFlowEngine.project_summaries()`). YAML `presets:` key for auto-loading framework rules. |
| `trace_presets.py` | Framework preset loader: `get_preset()` reads `src/emend/presets/*.yaml` (Flask, Django, SQLAlchemy, FastAPI, Express, Axum, Diesel, Next.js, React, …); `merge_configs()` composes multiple configs. |
| `lint.py` | Lint public API layer (~560 lines). Pattern-based rules, flow rules (`flows-from`/`flows-to`/`not-through`), `deadcode` rule, `duplicate-code` rule. Loads from `.emend/rules.yaml`. Bulk of the implementation now lives in `checks/` submodules; full reduction to a thin shim is deferred post-release. |
| `policy.py` | Policy public API layer (~440 lines). `Policy`, `FlowCheck`, `StructuralCheck`, `TypeCheck`, `DeadCodeCheck`, `DatalogCheck`, `CustomCheck`, `SequenceCheck`. Loads from `.emend/rules.yaml`. Bulk of the implementation now lives in `checks/` submodules; full reduction to a thin shim is deferred post-release. |
| `checks/` | Unified rule engine package (was `checks.py`). Public surface: `CheckViolation`, `run_checks` re-exported from `checks/__init__.py`. Submodules: `engine.py` (unified runner — dispatches to lint + policy, normalises results; CLI `check` and MCP `check` tool entry point), `flow.py` (the single flow evaluator, delegating to the native Rust `emend_core.PyFlowEngine` over compressed flow blobs and multi-pattern matching: `evaluate_compiled_flow()`, `CompiledFlowConfig`, `EvaluatedFlow`, `WitnessStep`; `FlowSpec`/`FlowViolation`/`execute_flow_spec()` have no production caller), `rule_model.py` (immutable compiled rules document), `violations.py` (`PolicyViolation`), `pattern_rules.py` (pattern-based lint rule matching), `rules_config.py` (YAML config loader: `DeadCodeConfig`, `load_rules_document()`), `structural.py` (structural pattern checks), `types.py` (oracle-driven type constraint checks), `custom.py` (custom expert query checks), `datalog.py` (CozoScript Datalog query checks executed by `rust/src/datalog.rs`), `deadcode.py` (dead code detection as a policy check wrapper), `duplicates.py` (duplicate code detection), `sequence.py` (temporal sequence / CFG-reachability checks). |
| `dsl.py` | Embedded-DSL support: `DslRegion`, `DslSymbol`, `DslLink`, `RegexNamedGroup`. Delegates single-parse region detection, SQL/Jinja2/GraphQL symbol extraction, ORM class/`__tablename__` indexing, and parallel regex named-group scanning to `rust/src/dsl.rs`; resolves ORM/template/GraphQL links and computes DSL impact. |
| `duplicate.py` | Duplicate-code detection facade over `rust/src/duplicate.rs` (parallel single-parse AST canonicalisation, pure-Rust BLAKE2b-128 Merkle hashing, boilerplate suppression heuristics, and suffix-array + Kasai LCP + DSU sibling-sequence clustering). Backs `analyze dupes`, lint, and MCP. |
| `rewrite_engine.py` | **Experimental** equality-saturation rewrites: `EGraph`, `ENode`, `RewriteRule`, `run_saturation()`. Loads `.emend/rewrites.yaml`. CLI: `saturate` (hidden). |
| `union_find.py` | `UnionFind` disjoint-set; used by `rewrite_engine.py` (`EGraph`). |
| `cache_codec.py` | Serialization for cache rows: compressed JSON via `msgspec`. Cache databases live in the analysed checkout and are untrusted input, so **never use `pickle`** for anything stored under `.emend/cache`. |
| `analysis_store.py` | `AnalysisStore`: the project-scoped owner of source snapshots, the published `facts.db` generation, private generations (owner-tagged, linked rather than copied, swept when abandoned), and the shared artifact database (source text, import lists, symbol projections, type results). |
| `type_oracle.py` | Type-inference adapter. `TypeOracle` ABC + `PyreflyAdapter`/`PyrightAdapter`/`TyAdapter` (Python LSPs), `TypeScriptAdapter` (Node Compiler API), `RustAnalyzerAdapter` (LSP). `parse_type_string` parses Python/TS/Rust type syntaxes. `create_type_oracle("auto")` autodetects. Two-tier cache (LRU + SQLite `type_cache` in `parse.db`). |

#### Language plugins

| File | Purpose |
|------|---------|
| `language_registry.py` | Single source of truth for `language ↔ extensions` mapping, populated from `languages/*/config.toml`. `detect_language(path)`, `get_extensions(lang)`, `is_source_file(path)`. |
| `language_plugins.py` | Multi-language plugin protocol: `LanguagePlugin`, `ImportHandler`, `CommentHandler`, `PatternCompiler`. Tree-sitter-backed default implementations consumed by Rust/TypeScript/Python plugins. |
| `python_plugin.py` | Concrete Python `LanguagePlugin` (import handling, noqa parsing, pattern compilation). |
| `languages/lean/` | Lean 4 plugin: `plugin.py` (`.ilean` compiler references), `verification.py` + `Verify.lean` (runs the project's own Lean toolchain for `edit set --verify` and `analyze goals`). Declaration scoping is in `rust/src/namespaces.rs`. |
| `presets/` | Framework rule presets as YAML data files (Flask, Django, SQLAlchemy, FastAPI, Express, Axum, Diesel, Next.js, React, sqlx, node-sql, actix-web). Loaded by `trace_presets.get_preset()`. |
| `project_config.py` | Project-level config: `EnvironmentLookupConfig`, loader for `.emend/config.toml` / `pyproject.toml [tool.emend]` / language defaults. |
| `file_collection.py` | Cached project file discovery: `collect_source_files_scandir()`, `detect_project_languages()`. Single code path shared by CLI, lint, duplicates, and MCP. |

#### Editor / agent integration

| File | Purpose |
|------|---------|
| `editor_search.py` | Editor integration: `EditorSearchEngine`, FTS5 trigram index, JSON-RPC server (`run_editor_server`), scoring, partial-pattern normalisation. **3.2k lines.** `parse.db` holds symbols only (`symbol_index` is a view over `symbol` and `symbol_file`); reference lookups read the fact graph as last published (`AnalysisStore.published_facts()`), never scanning the project. |
| `mcp/` | Model Context Protocol server (optional `mcp` extra). `dispatch.py` registers closed tool schemas, selects profiles and serves stdio or SSE. `find.py`, `edit.py`, `analyze.py`, `checks.py` and `tooling.py` implement standard operations. `agent.py` adapts shared operations for the smaller project profile. `file.py` and `proof.py` expose the single-file and Lean proof environments. |
| `pi.py`, `pi_sandbox.py`, `pi_lean.py` | The `emend-pi` launcher, session metering, compiler sandbox and proof replay. `file_context.py` handles source paging, repeat-call hints and syntax locations. `edit_session.py` stages changes and publishes them after checking source snapshots. |
| `knowledge.py` | Identifier and module mapping store: `MappingStore` (YAML-backed at `.emend/mappings.yaml`), repo checkout helpers, MCP/RPC integration. |

#### Grammars

| File | Purpose |
|------|---------|
| `grammars/selector.lark` | Formal reference grammar for selector syntax (parsed natively in `rust/src/syntax.rs`; `lark` is not a runtime dependency). |
| `grammars/pattern.lark` | Formal reference grammar for pattern syntax (parsed natively in `rust/src/syntax.rs`; `lark` is not a runtime dependency). |
| `grammar_and_cookbook.rst` | Selector/pattern grammar docs and worked-example cookbook. |

### Vim Plugin (`vim/`)

| File | Purpose |
|------|---------|
| `plugin/emend.vim` | Plugin entry point: `:Emend`, `:EmendSearch`, `:EmendOutline`, `:EmendRefs` commands |
| `autoload/emend.vim` | RPC client over stdio, server lifecycle, executable detection (`uv tool` / `$PATH`) |
| `autoload/emend/ui.vim` | Split-pane search UI: floating windows (Neovim) / splits (Vim), navigation, preview, cache warming |
| `doc/emend.txt` | Vim help documentation (`:help emend`) |
| `test/emend.vader` | Vader.vim plugin tests |
| `test/run_tests.sh` | Test runner (auto-downloads vader.vim) |

### Tests (`tests/test_emend/`)

There are ~115 test files. Most map 1:1 to a command (`test_<command>.py`)
or a module (`test_<module>.py`). Use `ls tests/test_emend/` for the full
list. Conventions:

- `test_<command>.py` — the public CLI behaviour for that command. Start here when changing a command.
- `test_<module>.py` — direct unit tests for `src/emend/<module>.py`.
- `test_<command|module>_<lang>.py` (e.g. `test_lint_typescript.py`, `test_cfg_rust.py`) — language-specific variants. Add one of these when extending a feature beyond Python.
- `test_regressions.py`, `test_bug_report_regressions.py` — catch-all bug-report regressions.
- `test_cli_surface_consolidation.py` — pins the visible CLI surface (commands, hidden aliases, help text). Touched when CLI structure changes.

Notable suites worth knowing:

| Test File | Tests For |
|-----------|-----------|
| `test_fact_graph.py` | `FactGraph` Datalog query layer end-to-end (refs / callers / callees / graph / dead code / unreachable blocks / trace propagation / interprocedural trace / flow rule checks). |
| `test_incremental_facts.py` | `FactGraph.update_files()` / `remove_files()` incremental updates and parity with full rebuild. |
| `test_effect_predicates.py`, `test_path_sensitive_sanitization.py`, `test_scope_boundaries.py` | Trace-CFG effects, path sensitivity, and scope-bounded sanitisers. |
| `test_trace.py`, `test_interprocedural_trace.py` | Intra- and interprocedural trace, including the `trace` CLI routes. |
| `test_location_resolver.py` | Pattern match → CFG location resolution. |
| `test_dsl.py` | DSL detection, ORM link resolution, regex named groups. |
| `test_language_registry.py` | Language/extension registry and DSL grammar loading. |
| `test_refs.py`, `test_graph.py` | `refs` filters, callers, callees, and the Python call graph. |
| `test_fact_generations.py`, `test_cache_untrusted_rows.py` | Lifetime of `facts.db` generations; cache rows are never unpickled. |
| `test_type_oracle.py`, `test_typeoracle_integration.py` | Type oracle adapters and `:type[X]` / `:returns[X]` pattern constraints. |
| `test_vim_rpc.py` | Vim plugin JSON-RPC protocol. |
| `test_mcp_server.py` | MCP schemas, handler behavior and real stdio checks for project edits across all extensions. Run with `make test-mcp`. |
| `test_pi.py`, `test_agent_harness.py`, `test_agent_rl.py`, `test_compare_mcp.py` | Offline tests for the Pi client, coding gym, replay, session isolation and metering. |
| `test_cli_surface_consolidation.py` | Snapshot of registered commands and their visibility. |

## Commands

The CLI is structured as four Typer subapps plus a handful of hidden
top-level aliases for muscle memory. The canonical invocation is
`emend <subapp> <command>`; the hidden aliases (`emend grep ...`,
`emend rm ...`, …) call the same functions.

### `emend find` (and aliases `grep`, `search`, `show`, `get`, `lookup`, `ls`)

Unified search. Auto-detects pattern mode (if `$` in query), symbol-lookup
mode, or summary mode (bare file/dir). Flags: `--output={code|location|selector|summary|metadata|json|count}`
(modifiers `summary::flat`, `code::dedent`), `--depth`, `--within`,
`--not-within`, `--where`, `--imported-from`, `--scope-local`, `--matching`,
`--type-engine`, `--include-map`.

### `emend edit <command>`

Modify code. All commands are dry-run by default and support `--apply`.
Hidden top-level aliases exist for most of these.

| Command | Description |
|---|---|
| `set` | Replace a symbol component (e.g. body, decorators, parameters). `--verify` checks a Lean `[proof]` with the project compiler first. |
| `rm` (alias `remove`, `delete`) | Remove a symbol or component. |
| `delete` | Safe delete with optional `--cascade` for transitive dead-code removal. Without `--cascade`, equivalent to `rm`. |
| `add` (alias `insert`) | Insert into list components (parameters, decorators, bases, body). |
| `replace` | Pattern-based replacement; `--within` / `--not-within` / `--where` restrict where it applies. |
| `cp` (alias `copy`, `copy-to`) | Copy a symbol to another file. |
| `rename` | Rename symbol or module (auto-detects by `::` in selector). Flags: `--docs`, `--no-hierarchy`, `--unsure`. |
| `mv` (alias `move`) | Move a symbol or module, rewriting imports. |
| `batch` | Apply YAML/JSON operation files. |
| `saturate` | **Experimental** equality-saturation rewrites from `.emend/rewrites.yaml`. |

### `emend analyze <command>`

Read-only analysis.

| Command | Description |
|---|---|
| `refs` (alias `references`) | Find references. Flags: `--writes-only`, `--reads-only`, `--calls-only`. |
| `goals` | Initial Lean proof goals for a theorem, with its proof masked. |
| `graph` | Call graph in plain / JSON / DOT format. |
| `deadcode` (alias `dead-code`) | Find unreferenced code. Flags: `--kind`, `--include-private`, `--exclude-references-from`, `--no-strings`, `--no-last-reference`, `--all-files`, `--entry-point-decorator`, `--entry-point-name`, `--exclude-path`. |
| `impact` | Reverse-caller closure for a diff or symbol set. Flags: `--diff`, `--output={symbols|tests|graph}`, `--max-depth`. |
| `types` | Inferred types per symbol. Flags: `--name`, `--kind`, `--definitions-only`, `--engine={pyrefly|pyright|ty|typescript|rust-analyzer|auto}`. |
| `trace` | Source-to-sink flow analysis. Flags: `--config`, `--label`, `--trace`, `--interprocedural`, `--max-chain-depth`, `--preset`, `--exclude-path`. |
| `facts` | Query the FactGraph. Flags: `--type={symbols|calls|references|trace_flows|types|imports}`, `--name`, `--kind`, `--file`, `--symbol`, `--label`, `--transitive`. |
| `cfg` | Per-function CFG. Flags: `--function`, `--format={text|json|dot}`, `--unreachable`. |
| `dsl-debug` | Inspect detected DSL regions, symbols, links, impact. Flags: `--type sql`, `--orm={sqlalchemy|django}`, `--resolve`. |
| `dupes` | Duplicate-code clusters with boilerplate suppression. |

### Top-level checks

| Command | Description |
|---|---|
| `lint` | Pattern + flow + deadcode + duplicate-code rules from `.emend/rules.yaml`. `--fix` auto-applies attached `replace` patterns. |
| `policy` | Declarative policies from `.emend/rules.yaml`: flow, structural, type, deadcode, datalog, custom, sequence checks. |
| `check` | Unified runner that dispatches to both. Preferred for CI. |

### `emend map <command>`

Identifier and module mappings stored in `.emend/mappings.yaml`.
Subcommands: `add`, `add-module`, `lookup`, `search`, `resolve`, `rm`,
`rm-module`, `list-modules`, `update-module`.

### `emend tool <command>`

| Command | Description |
|---|---|
| `index` | Pre-build parse, QN, and type caches in `parse.db`. Flags: `--jobs`. |
| `editor-search` | One-shot JSON search for editor integration. |
| `editor-server` | Long-running JSON-RPC server over stdio for the Vim plugin. |
| `mcp` | Run the MCP server (`--transport=stdio` default; `--transport=sse --port=N`). |

Common flags across mutating commands: `--apply` / `-a` (write changes;
default is dry-run), `--json` (machine-readable output), `--project`
(operate over a project root rather than a single file).

## Architecture

### Roadmaps

There is no active roadmap. Completed roadmaps (simplify-codebase, modularize, the Datalog/CFG/trace cutover, ts-rust-parity, ast-dedup, import-regex, vim-plugin-improvements) were deleted after completion — retrieve them from git history if needed. The `ideas/*.md` files are exploratory notes (`auto-reindex`, `feature-work`, `mcp-review`, `next-analyses`, `querying-rewrite`, `static-analysis-literature-review`, `symbolic`, `FUTURE_WORK`).

### Design Philosophy: Tree-sitter and Configuration over Language-Specific Logic

**This is a fundamental principle of emend's design.** Although Python is the primary language emend is written and tested with, language-specific code must be avoided wherever possible. Prefer:

1. **Tree-sitter via the Rust `emend_core` extension** — Use `PyScopeResolver`, `find_pattern_in_files`, `PyFileTransform`, and other Rust APIs for source analysis and transformation. These work across all supported languages via the same code paths.
2. **Language configuration in `languages/<lang>/config.toml`** — Node types (e.g. `string`, `function_definition`), import syntax, comment prefixes, and other language-specific details belong in TOML configuration, not hard-coded in Python.
3. **The `ImportHandler` / language plugin protocol** — When language-specific behavior is unavoidable, it goes in the plugin interface (`language_plugins.py`), not inline in transform logic.

**Do not** use Python's `ast` module, hand-rolled regexes for parsing source code, or other Python-specific approaches when a tree-sitter-based solution exists or can be built. For example:
- To find string literals in source code, use tree-sitter pattern matching (`{type: "string", value: null}`), not a regex.
- To detect references to a symbol, use `PyScopeResolver.references_in_file()`, not a regex over source lines.
- To get statement boundaries, use `get_statement_ranges()` or tree-sitter node spans, not Python's `ast.parse()`.
- To find function calls and extract arguments, use `find_pattern("$F($ARGS)", file)` or tree-sitter call-node queries, not `re.finditer(r"\b(\w+)\s*\(([^)]*)\)", ...)`.

**Regexes in analysis code are a big code smell** and almost always indicate that the tree-sitter/config.toml design is being violated. Regexes over source code are fragile — they break on nested parentheses, string literals, comments, multi-line expressions, and countless other edge cases that a real parser handles correctly. They should almost always be avoided. If you find yourself writing `re.match(...)` or `re.finditer(...)` to extract structure from source code (call sites, assignments, function signatures, etc.), stop and use tree-sitter instead. The `find_pattern()` API with `$METAVAR` captures provides a clean, language-agnostic way to match structural patterns. Language differences should be encoded as **data** in `config.toml` files and consumed by language-agnostic code. When a Python-only implementation exists and needs to be extended to TypeScript/Rust, the right approach is to **refactor the Python implementation to be language-agnostic** (driven by config data), not to write a parallel implementation for each language. The Datalog/FactGraph layer is intentionally language-independent — only fact *population* changes per language, never the queries or analysis logic.

If the Rust extension lacks a needed capability, extend it rather than working around the gap with Python-specific code.

### Tree-sitter + Rust Backend

The Python package (`src/emend/`) is the product: its CLI, MCP server and editor server are what users install, and it calls the Rust `emend_core` crate (`rust/src/`) for parsing, matching, facts, Datalog and flow evaluation:
- **Syntax & matching**: `syntax.rs` (native pattern & selector parsers), `pattern.rs`, `matcher.rs`, `refactor.rs` (pattern compiler, parallel find/replace, unified diff, scope-aware rename).
- **Analysis engines**: `scope.rs`, `symbols.rs`, `cfg.rs`, `fact_db.rs` (`PyFactDb` + pure-Rust `NativeFactDb`), `fact_rows.rs`, `fact_linker.rs`, `datalog.rs` (the CozoScript subset emend's queries and `datalog` policies use), `flow_blob.rs`, `flow_engine.rs` (`PyFlowEngine` + pure-Rust `NativeFlowEngine`), `duplicate.rs`, `dsl.rs`, `type_oracle.rs`, `rules_config.rs` (glob matcher + YAML rules/mappings loader).
- Supported languages: Python, TypeScript/TSX/JS/JSX, Rust, HTML, CSS, SQL, Jinja2, Lean 4 (configs in `languages/<lang>/config.toml`).

PyO3 bindings are gated behind the default `python` feature so the crate builds in two modes:
- **Python extension (`maturin develop --release`, `make venv`)**: exports `emend_core` to Python.
- **Standalone binary (`make rust-bin`)**: `cargo build --manifest-path rust/Cargo.toml --release --no-default-features --features cli --bin emend` produces `rust/target/release/emend` with no `libpython` dependency.

### Standalone binary (experimental)

`cli.rs` + `bin/emend.rs` (`clap` CLI), `mcp.rs` (MCP JSON-RPC 2.0 stdio server), `editor_server.rs`, `store.rs` and `rules_config.rs` are a **second, partial implementation** of the commands, not the code the Python CLI runs. Rules for working on it:

- Its contract is the Python CLI. `tests/test_emend/test_rust_standalone_cli.py` runs both on the same fixtures and compares; add a comparison there for anything the binary learns to do.
- Where it cannot do what the Python CLI does, it must exit 2 with a message naming what is unsupported. It must never print a result the Python CLI would not (an empty `check`, a partial rename, a best-effort edit). Today it refuses, among others: `policies:` entries, flow rules with `not-through` / scope sanitizers / effects, `trace:` sections, files with `noqa` comments, whole-symbol `set`/`add`, `analyze types`, and several output modes.
- `make test` and CI build the binary; a missing binary fails the suite (`EMEND_SKIP_RUST_CLI_TESTS=1` opts out locally).
- It keeps its own `facts.db` revision records (`native_builder` in `facts_meta`), so a database published by the Python package is rebuilt by the binary and vice versa.

### Cross-Project Operations

Renames and moves use `visit_project_ts()` in `transform/project_iter.py`, which iterates project files with parallel read + pre-filtering via the Rust extension. Reference and call queries read the project `FactGraph` (`AnalysisStore.open(root).query_facts()`):

- `find_references()` — `FactGraph.refs_datalog()`
- `rename_symbol()` — uses scope resolver + byte-range edits via `PyFileTransform`
- `move_module()` / `rename_module()` — import rewriting + filesystem operations
- `find_callers()` — `FactGraph.callers_datalog()`
- `find_callees()` — `FactGraph.callees_datalog()`
- `generate_graph()` — `FactGraph.graph_datalog()`

### Rules and policies

Lint rules and policies live in a single document: `.emend/rules.yaml`
(loader: `checks/rules_config.load_rules_document`). The legacy
`.emend/patterns.yaml` and `.emend/policies.yaml` fallbacks were removed
in roadmap-modularize Phase 4; only `rules.yaml` is accepted.

A rules document mixes the following top-level keys:

- `macros` — named reusable pattern fragments.
- `rules` — pattern lint rules: `find` + optional `not-inside` / `message` / `replace`. `--fix` applies `replace`.
- Flow rules: `flows-from` + `flows-to` + optional `not-through`, executed by `checks.flow.evaluate_compiled_flow` (a Python walker over flow occurrence facts).
- `deadcode` — `DeadCodeConfig`: `entry-point-decorators`, `entry-point-names`, `exclude-paths` (globs).
- `duplicate-code` — `DuplicateCodeConfig` for duplicate detection thresholds (`duplicate` accepted as a legacy alias).
- `policies` — declarative policy checks (flow / structural / type / datalog / custom / sequence / deadcode), each runnable independently.
- `trace` — `labels`, `sources`, `sinks`, `sanitizers`, `scope_sanitizers`, optional `presets:` list to compose framework rules from `src/emend/presets/*.yaml`.

`checks/engine.py` is the unified entry point that loads the document once and
dispatches to lint and policy engines, normalising results into
`CheckViolation`. Prefer `emend check` in CI; `emend lint` and `emend
policy` filter to subsets of the kinds.

### Trace analysis

`trace.py` is a thin adapter over the single flow evaluator in
`checks/flow.py` (`evaluate_compiled_flow`, a Python walker over flow
occurrence facts). The public surface:

- `run_trace_analysis(paths, config, label_filter=None, language="python", project_path=None)` — evaluates without interprocedural call edges.
- `run_interprocedural_trace(paths, config, …, max_chain_depth=None)` — the same evaluator with call edges admitted; returns an `InterproceduralResult` whose `FunctionSummary` records are a compatibility report shape, not an evaluator.
- `format_violations(violations, show_trace=False, json_output=False)` — output formatting with optional propagation witnesses.

Path-sensitivity, per-variable sanitisation, scope-bounded sanitisers
(e.g. `session.commit()` killing taint within a request scope), and
`writes($X)` / `reads($X)` effect predicates are evaluated in Python by
`checks/flow.py` over the flow events and edges that Rust
`build_flow_facts` (`rust/src/cfg.rs`) emits; the `FactGraph` stores them
per file in the `flow_blob` relation. They are not Datalog rules.

Taint is tracked per attribute. Flow facts keep the receiver (`self`, `cls`,
`this`: `receiver_names` under `[cfg]`) as the root of an access path. A
`store` edge links a write below an object (`b.raw = x`) to later reads of the
object, `param_out` and `arg_out` occurrences mark an object at the end of a
callee and after a call, and an `arg_return` edge carries the callee's stores
back to the caller. Both walks in `checks/flow.py` carry the tainted *part* of
an occurrence (`""` for the whole value, `.raw` for one attribute); the rules
are in `_field_step`. Where the part cannot be seen (an opaque call, an
unresolved constructor) the whole value is tainted. Calls on the receiver are
resolved by class in `build_analysis_from_tree` (`rust/src/cfg.rs`);
constructors resolve to `constructor_methods` under `[trace]` in
`_add_cross_file_calls`.

### Impact analysis

`find_impact()` in `transform/impact.py`:

- Depth-bounded transitive reverse-caller closure, expressed as a Datalog query over the FactGraph's `call` facts (`_find_impact_via_fact_graph()`).
- `_parse_diff_to_selectors()` maps git diff hunks (`git_diff.read_diff` / `LineIntervals`) to symbol selectors using symbol line ranges from `find_nested_definitions()`.
- Test-file / test-symbol heuristics surface affected tests separately.
- Witness edges record why each symbol is impacted (which caller pulled it in).

### Type oracle

`type_oracle.py` provides `TypeOracle` (abstract) plus adapters:

- `PyreflyAdapter` runs `pyrefly check --debug-info` and parses the JSON binding dump.
- `PyrightAdapter` / `TyAdapter` use the language-server protocol (`pyright-langserver`, `ty server`).
- `TypeScriptAdapter` shells to a Node.js helper that drives the TS Compiler API in batch.
- `RustAnalyzerAdapter` is LSP-based.
- `create_type_oracle(engine="auto")` autodetects via config files (`pyrightconfig.json`, `ty.toml`, `pyrefly.toml`, `pyproject.toml [tool.X]`) and PATH.

Pattern constraints `:type[X]` and `:returns[X]` are parsed by the
`ORACLE_TYPE_CONSTRAINT` grammar terminal and post-filtered by
`_filter_matches_by_type_oracle()` in `transform/patterns.py`. Lookup falls back
to `_filter_by_returns_with_oracle()` in `query.py` when no annotation
is present.

Two-tier cache: in-memory LRU + SQLite `type_cache` table in
`.emend/cache/parse.db`, keyed by file content hash.

### Dead code detection

`find_dead_code()` in `transform/deadcode.py`:

- Datalog query `FactGraph.dead_code_unified()` over the project fact graph; string-literal filtering is a Python post-filter.
- `_find_source_root()` detects `src/` layout via `pyproject.toml`.
- Entry-point heuristics skip decorated symbols, dunders, tests, and `__all__` members.
- Configurable `entry-point-decorators`, `entry-point-names`, `exclude-paths` (globs) via `.emend/rules.yaml` or CLI flags.
- String-literal scanning for dynamic references (`getattr`, serialisation).
- `git log -S` integration for last-reference tracking.
- `# noqa: emend:deadcode` inline suppression.

### Environment path lookup

`project_config.py` configures lookup of installed dependency sources:

- **Python** — `.venv` / `venv` site-packages.
- **TypeScript / JavaScript** — `node_modules`.
- **Rust** — `target/`.

Enabled via `[environment_lookup]` in `.emend/config.toml`,
`pyproject.toml [tool.emend]`, or per-language defaults. Indexed lazily
into a separate database per language (`parse_venv.db` for Python,
`parse_environment_<lang>.db` otherwise) and refreshed from a file-metadata
inventory (`transform/venv_index.py`). Used as a fallback in `query_symbol_index()` and
`EditorSearchEngine` when a symbol is not found in the project index.

## Configuration

Project-level settings are loaded from (in priority order, highest wins):
1. ``.emend/config.toml`` in the project root
2. ``pyproject.toml`` under ``[tool.emend]``
3. Language-level defaults from ``languages/<lang>/config.toml``

### Environment Lookup Configuration

Enable symbol lookup in environment paths (venv, node_modules, Cargo build artifacts):

```toml
# pyproject.toml or .emend/config.toml
[environment_lookup]
enabled = true
paths = [".venv", "venv"]  # For Python
paths = ["node_modules"]   # For TypeScript/JavaScript
paths = ["target"]         # For Rust
```

## Running Tests

Tests run in a virtual environment managed by the Makefile.

```bash
# Run the main suite
make test

# Run the optional MCP suite in its own environment
make test-mcp

# Run specific test file
make test TESTS=tests/test_emend/test_refs.py

# Run specific test by name
make test TESTS="tests/test_emend/test_refs.py::TestFindCallees::test_callees_basic"

# Run tests matching a pattern
make test TESTS="-k default"
```

## Adding Commands

1. Implement the engine function in the appropriate `transform/` submodule (for tree-sitter-based operations) or `ast_commands.py` (for symbol listing). Read-only analysis usually has a counterpart in `fact_graph.py` if it needs Datalog.
2. Add the Typer command function to the appropriate `cli_*.py` file:
   - Editing operations → `cli_edit.py`.
   - Read-only analysis → `cli_analysis.py`.
   - Lint/policy/check → `cli_checks.py`.
   - Tooling (indexes, servers, MCP) → `cli_tooling.py`.
   - Search/lookup → `cli_find.py`.
   - Map operations → `cli_map.py`.
3. Wire it into `cli.py` under the right subapp (`edit_app`, `analyze_app`, `tool_app`, `map_app`) and add any hidden top-level aliases there.
4. If the command should be exposed to LLM clients, add an MCP tool wrapper in the matching `mcp/` submodule (`mcp/dispatch.py` holds the `MCPServer` app and registration).
5. Add tests in `tests/test_emend/test_<command>.py`. For language-specific behaviour, add a `test_<command>_<lang>.py` companion.

> Note: `cli.py` is the canonical (single-source) registration site. Steps 2 and 3 above are kept for clarity but both point to the same place.

## Code Conventions

- Most commands follow the dry-run by default pattern (except read-only commands like `search`, `graph`)
- Selectors use the `ExtendedSelector` type from `component_selector.py`
- Tests use `tmp_path` fixture for file operations
- Test functions use descriptive names: `test_<command>_<scenario>`
- Read-only commands that output to stdout use `print(content, end='')` to avoid adding extra newlines

## Development Workflow

* Use Red/Green TDD. If writing an automated test is infeasible or redundant, use a manual testing procedure and verify that fails then succeeds.
* Always identify yourself in commit messages (Claude Code, Gemini, Codex, etc.)
* You should use `make test` rather than trying to run tests directly from the environment.

<roadmaps-and-phasing>
<layout>
Projects in progress are put in the ideas/roadmap/ folder with an index.md with `- [ ] TODOs` for each phase and more detailed instructions in linked markdown files also in the roadmap directory.

Completed roadmaps are deleted (they remain retrievable from git history), but only after the user confirms the deletion.
</layout>

<instructions>
"Implement the next phase." refers to referencing that index.md file, finding the next phase that was not implemented, implementing it, then checking off finished TODOs.

ALWAYS check off TODOs and phases when you complete them. This can waste time in later sessions duplicating work and sow confusion.

When you finish a phase, you should always let the user know if there are any unfinished tasks from earlier phases, including xfailed tests.

You should only xfail tests if the user tells you to. It's preferable to leave red/failing tests so that the CI build demonstrates the current project status.
</instructions>

<planning>
When asked to create a roadmap for something, use that directory structure.
Put it in ideas/roadmap-project-name if there is an active roadmap rn.
</planning>

</roadmaps-and-phasing>

## Environment notes

Do not assume the dependencies will be installed on the active python installation. The venv must be built to include the compiled rust emend_core. THAT LIBRARY IS _REQUIRED_ for `emend` to function. DO NOT hack around its absence, which indicates you are not working in the correct environment. Try `make clean test` to build a functional .venv and run the test suite.

Use `uv` commands for everything. If you do need to manually install a dependency, use `uv pip install` rather than `.venv/bin/pip install`.
