Commands Reference
==================

emend's public CLI is organized around a small set of top-level commands:

- ``find`` -- unified search, lookup, and summary output
- ``edit`` -- mutating refactors and code transforms
- ``analyze`` -- read-only code analysis
- ``tool`` -- operational and debugging commands
- ``check`` -- unified project rules from ``.emend/rules.yaml``
- ``lint`` / ``policy`` -- focused rule runners kept for compatibility
- ``map`` -- identifier and module mappings
- ``mcp`` -- MCP server for LLM clients

Hidden compatibility aliases still exist.  For example, ``emend rm`` maps to
``emend edit rm``, and legacy read commands such as ``search``, ``grep``,
``show``, ``get``, and ``lookup`` route to ``emend find``.

Global options
--------------

Global options must appear before the command name:

- ``--language`` / ``-L`` -- select a source grammar explicitly. This is useful
  for extensionless files or files whose suffix does not match their contents.
  The override applies to single files, directories, and globs.
- ``--version`` -- print the installed emend version and exit.
- ``--verbose`` / ``-v`` -- enable informational logging; repeat as ``-vv``
  for timestamped debug output.

For example, this treats ``generated.py`` as TypeScript throughout the batch
scan and replacement:

.. code-block:: bash

   emend --language typescript edit replace '$X == $Y' '$X === $Y' generated.py --apply


Diff-scoped analysis
--------------------

All ``analyze`` commands, plus ``lint``, ``policy`` and ``check``, accept
``--diff [RANGE]``. Put a bare ``--diff`` after positional arguments:

.. code-block:: bash

   emend analyze deadcode . --diff
   emend analyze dupes . --diff main..HEAD -v --min-lines 8
   emend check . --diff

Without a range, staged changes take precedence. Otherwise emend compares HEAD
to its merge base with the current PR's base (when ``gh`` is installed and the
PR can be resolved), or the repository's default branch. Base refs must be
available locally; emend does not fetch or modify Git state. An explicit range
overrides automatic selection.
Combined merge diffs are not supported; select an explicit parent-to-merge range.

Analysis runs on the current working tree, preserving unchanged project context.
Reports select changed lines or overlapping symbol/function spans; duplicate
clusters retain unchanged partners. File-level facts match changed files.
``impact`` instead uses changed symbols as roots and reports their dependents.
Deleted files have no current findings, but can still seed impact analysis.
An empty diff reports no selected findings. ``--diff`` cannot be combined with
``--fix``; it is a report filter, not authorization to edit other findings.

``dupes -v`` includes source excerpts (full function diffs for ``--near``).
``--min-lines`` works for exact, sequence, and near matches; without the option,
the existing defaults remain three lines for exact/sequence and one for near.


find
----

Unified search: auto-detects pattern matching vs symbol lookup.

.. code-block:: text

   emend find [OPTIONS] QUERY [FILES]...

Canonical syntax is ``emend find [FLAGS] QUERY [FILES...]``.

The ``--name`` filter needs no prebuilt index. For example,
``emend -L lean find Mathlib/ --name isOpen_iUnion`` reads source files in
parallel and parses only candidates containing the exact name. A glob like
``--name 'isOpen_iUnion*'`` uses the literal prefix to narrow the same search.
Directory searches share a symbol cache per project. If SQLite storage is
unavailable, lookup still works with an in-memory cache. Broad patterns and
regular expressions can require parsing many more files.

Mode detection:

- Query contains ``$`` metavariables -> pattern mode
- Query parses as a selector -> selector lookup mode
- Bare file/directory path -> summary mode
- ``PATH::QUERY`` keeps file scope explicit while still auto-detecting the
  right-hand side as selector vs pattern

Useful options:

+-------------------------+------------------------------------------------+
| Option                  | Description                                    |
+=========================+================================================+
| ``--kind``              | Filter symbol kind in lookup/summary mode      |
+-------------------------+------------------------------------------------+
| ``--name``              | Filter symbol names by glob or ``/regex/``     |
+-------------------------+------------------------------------------------+
| ``--returns``           | Filter by return annotation / inferred return  |
+-------------------------+------------------------------------------------+
| ``--has-param``         | Filter symbols by parameter name               |
+-------------------------+------------------------------------------------+
| ``--output`` / ``-o``   | ``code``, ``location``, ``selector``,          |
|                         | ``summary``, ``metadata``, ``json``,           |
|                         | ``count``, ``summary::flat``, ``code::dedent`` |
+-------------------------+------------------------------------------------+
| ``--within``            | Structural containment for pattern mode        |
+-------------------------+------------------------------------------------+
| ``--not-within``        | Exclude pattern matches inside a structure     |
+-------------------------+------------------------------------------------+
| ``--matching``          | Lookup-mode body/decorator filter              |
+-------------------------+------------------------------------------------+
| ``--where``             | Legacy compatibility shorthand                 |
+-------------------------+------------------------------------------------+
| ``--imported-from``     | Import-aware filter for pattern mode           |
+-------------------------+------------------------------------------------+
| ``--scope-local``       | Exclude imported symbols in pattern mode       |
+-------------------------+------------------------------------------------+
| ``--include-map``       | Resolve dotted selectors through mappings      |
+-------------------------+------------------------------------------------+
| ``--dsl``               | Search embedded SQL/CSS/HTML regions           |
+-------------------------+------------------------------------------------+

Examples:

.. code-block:: bash

   emend find 'print($X)' src/
   emend find 'src/::assert False'
   emend find file.py::handler[params]
   emend find file.py --output summary::flat
   emend find src/ --kind function --matching '@app.command'
   emend find 'json.loads($X)' src/ --imported-from json


edit
----

Grouped code changes and refactors.

.. code-block:: text

   emend edit COMMAND [ARGS]...

Subcommands:

+----------------+---------------------------------------------------+
| Subcommand     | Description                                       |
+================+===================================================+
| ``set``        | Edit or replace existing symbol components        |
+----------------+---------------------------------------------------+
| ``rm``         | Remove a symbol or component                      |
+----------------+---------------------------------------------------+
| ``delete``     | Safe delete with optional cascading removal       |
+----------------+---------------------------------------------------+
| ``add``        | Insert new items into list components             |
+----------------+---------------------------------------------------+
| ``replace``    | Pattern-based replacement                         |
+----------------+---------------------------------------------------+
| ``cp``         | Copy a symbol to another file                     |
+----------------+---------------------------------------------------+
| ``rename``     | Rename a symbol or module                         |
+----------------+---------------------------------------------------+
| ``mv``         | Move a symbol or module with import updates       |
+----------------+---------------------------------------------------+
| ``batch``      | Apply YAML/JSON refactoring batches               |
+----------------+---------------------------------------------------+
| ``saturate``   | Experimental equality-saturation rewrites         |
+----------------+---------------------------------------------------+

Examples:

.. code-block:: bash

   emend edit set api.py::get_user[returns] "User | None" --apply
   emend edit add api.py::get_user[params] "timeout: int = 30" --apply
   emend edit rm api.py::deprecated_func --apply
   emend edit replace 'print($X)' 'logger.info($X)' src/ --apply
   emend edit rename models.py::User --to Account --apply
   emend edit rename pkg/models.py --to entities --project .
   emend edit mv utils.py::helper helpers/core.py --apply
   emend edit cp workflow.py::Builder._build.helper tasks.py --dedent --apply
   emend edit batch refactor.yaml --apply

Notes:

- All write operations default to dry-run; add ``--apply`` to write changes.
- For a trusted Lean project, :ref:`verify-lean-proof` describes how to
  check an individual proof with ``edit set --verify`` before writing it.
- Hidden aliases such as ``emend rm``, ``emend replace``, ``emend add``,
  ``emend rename``, and ``emend mv`` still work.


analyze
-------

Read-only code analysis commands.

.. code-block:: text

   emend analyze COMMAND [ARGS]...

Subcommands:

+----------------+---------------------------------------------------+
| Subcommand     | Description                                       |
+================+===================================================+
| ``refs``       | Find references to a symbol                       |
+----------------+---------------------------------------------------+
| ``goals``      | Show initial Lean goals with the proof masked     |
+----------------+---------------------------------------------------+
| ``graph``      | Generate call graphs                              |
+----------------+---------------------------------------------------+
| ``deadcode``   | Find potentially unused symbols and modules       |
+----------------+---------------------------------------------------+
| ``impact``     | Compute transitive impact from a change           |
+----------------+---------------------------------------------------+
| ``types``      | Show inferred types                               |
+----------------+---------------------------------------------------+
| ``trace``      | Trace unsafe data flows                           |
+----------------+---------------------------------------------------+
| ``facts``      | Query the relational fact graph                   |
+----------------+---------------------------------------------------+
| ``cfg``        | Show control-flow graphs                          |
+----------------+---------------------------------------------------+
| ``dsl``        | Debug embedded DSL detection                      |
+----------------+---------------------------------------------------+
| ``dupes``      | Find duplicate code via AST canonicalization      |
+----------------+---------------------------------------------------+

Examples:

.. code-block:: bash

   emend analyze refs src/api.py::process_request --calls-only
   emend analyze goals 'Demo.lean::Demo.keep' --json
   emend analyze graph src/app.py --format dot
   emend analyze deadcode src/
   emend analyze deadcode src/ --include-test-references
   emend analyze deadcode src/ --exclude-private --no-unused-modules
   emend analyze impact models.py::User --json
   emend analyze impact models.py::User --output tests --json
   emend analyze impact --diff HEAD --output graph
   emend analyze trace src/ --preset flask --interprocedural
   emend analyze facts --type references --symbol package.module.func --json
   emend analyze cfg src/module.py --format json
   emend analyze dupes src/                                   # scan whole tree
   emend dupes src/ --near                                    # near-clone review diffs
   emend analyze dupes --check-file src/emend/foo.py --json   # post-write hook

Use ``analyze goals`` only on trusted projects. The command runs the
project's Lean compiler. See :ref:`lean-goals` for the JSON format and an
example of a failed tactic with its local context.

``analyze dupes`` detects exact structural duplicates (alpha-renamed AST
subtrees) and sibling-sequence duplicates (shared statement runs across
functions) in Python, Rust, and TypeScript/JavaScript (including TSX/JSX).
All modes share language-configured parsing and canonicalization; clusters
never mix languages. Optional duplicate-cache prewarming supports the same
languages. Useful flags:

- ``--mode exact|sequence|all`` -- which detector(s) to run.
- ``--file PATH`` -- restrict the scan to one file or directory (intra-scope only).
- ``--check-file PATH`` -- scan the whole project and report only clusters with at
  least one member in ``PATH``. Designed for post-write hooks; returns exit
  code 0 and empty JSON (``[]``) when nothing is found.
- ``--min-lines N`` / ``--min-score S`` -- tighten the signal/noise floor.
- ``--json`` -- machine-readable output with line ranges, scores, and members.

``emend dupes PATH --near`` compares near-identical Python, Rust, and
TypeScript/JavaScript function bodies (including TSX/JSX) within each language and
prints their differences for review, not confirmed bugs. Use ``--json`` for
structured results and ``--limit`` to cap pairs (default: 50). Near mode does
not accept exact/sequence filters such as ``--mode`` or ``--check-file``.

Post-write hook example (Claude Code ``settings.json``): run the duplicate
check after every successful ``Edit``/``Write`` and surface non-trivial
findings back to the model.

.. code-block:: json

   {
     "hooks": {
       "PostToolUse": [
         {
           "matcher": "Edit|Write|MultiEdit",
           "hooks": [
             {
               "type": "command",
               "command": "emend analyze dupes --check-file \"$CLAUDE_TOOL_FILE_PATH\" --min-score 100 --limit 5"
             }
           ]
         }
       ]
     }
   }

The equivalent MCP tool ``analyze(mode="duplicates", ...)`` can be
invoked by the model directly without a shell hook.


tool
----

Operational and debugging commands.

Project source discovery skips dot-directories (including ``.venv``), ``venv``,
``node_modules``, ``static``, ``build``, ``dist``, and Cargo's ``target`` directory.
Index progress counts all files analyzed for project facts, including non-Python
sources. Use ``emend tool index -v`` to log file starts and completions; subsequent
type-analysis and database phases are reported separately.

.. code-block:: text

   emend tool COMMAND [ARGS]...

Subcommands:

- ``index`` -- pre-build caches for faster cross-project operations
- ``editor-search`` -- one-shot JSON search for editors
- ``editor-server`` -- long-running stdio JSON-RPC server for the Vim plugin

Examples:

.. code-block:: bash

   emend tool index
   emend tool index src/ --jobs 8
   emend tool editor-server


check, lint, and policy
-----------------------

``check`` is the canonical rules entry point.  It reads
``.emend/rules.yaml`` by default and can run match, flow, deadcode, and type rules.
Each rule runs once. Type and Datalog checks can appear under ``rules``
alongside pattern rules or in a separate ``policies`` list. The combined
report labels pattern matches ``match``. Requesting ``--kind structural``
selects the policy view of those patterns.

.. code-block:: text

   emend check [PATHS]... [OPTIONS]

Useful options:

- ``--config`` -- path to ``rules.yaml``
- ``--rule`` -- run one named rule
- ``--kind`` -- select ``match``, ``flow``, ``deadcode``,
  ``duplicate-code``, ``structural``, ``type``, ``datalog``,
  ``custom`` or ``sequence``
- ``--fix`` -- apply auto-fixes for match rules
- ``--json`` -- structured output

Examples:

.. code-block:: bash

   emend check src/
   emend check src/ --kind flow
   emend check src/ --rule no-print --fix

Set ``enabled: false`` on a rule or policy to exclude it from checks
and fixes. Omit ``replace`` for a report-only pattern. An explicit
``replace: ""`` deletes the matching text during a fix. The check reports
policy violations on the original files. Run it again after applying the fixes.
If a policy cannot be evaluated, the MCP reports an error and skips the
migration. Use ``within`` or ``not-within`` to restrict both matches and edits to a
structural scope. See :doc:`linting` for examples.

``lint`` and ``policy`` remain available for focused workflows and compatibility
with older configs.  They fall back to ``.emend/rules.yaml`` when possible.


map
---

Cross-repo identifier and module mappings.

.. code-block:: bash

   emend map add backend "UserService.create" gateway "POST /api/v1/users" --rel calls
   emend map add-module payments --repo org/payments-service
   emend map resolve payments.models.Order


mcp
---

Start the MCP server in the project root. Install the optional MCP SDK v2
dependency with ``pip install 'emend[mcp]'``. MCP mode supports the same
standard and free-threaded Python versions as the core CLI.

.. code-block:: bash

   emend tool mcp
   emend tool mcp --transport sse --port 8080
   emend tool mcp --profile agent
   emend tool mcp --profile agent --schema
   emend tool mcp --profile agent --tools search,references,check

Choose a profile
~~~~~~~~~~~~~~~~

The default ``core`` and its alias ``refactor`` offer ``search``,
``transform``, ``references``, ``analyze``, ``check``, ``facts_query``
and ``grammar_and_cookbook``. Both ``expert`` and ``full`` add ``mappings``.
Use ``--tools`` to request specific tool names. The ``agent`` profile uses
a separate set of smaller actions, with different arguments even for shared
names. Both commands infer a compatible profile for ``--tools``. For example,
``--tools search,rewrite`` selects agent and ``--tools search,transform`` selects
core. If every name is shared, ``emend tool mcp`` defaults to core and
``emend-pi`` defaults to agent. An explicit ``--profile`` limits which tools
can be selected. Inspect ``--schema`` for the selected profile.

Each server processes tool calls one at a time, in arrival order. An edit
and its check finish before the next call reads the file. If a call needs
an earlier result, wait for that result before sending the next request.
Separate servers can run in parallel.

All profiles reject unrecognized arguments. Use JSON booleans for write
flags. In the standard profile, ``transform`` also rejects filters for a
different operation. To narrow a ``replace``, use ``where``.

For a module rename, use the standard profile. For example,
``transform(operation="rename", selector="pkg/models.py", to="entities")``
shows the file rename and the import edits. Inspect both before repeating
with ``apply=true``. Use a single new stem without a directory or extension.
For a symbol, select ``pkg/models.py::User`` instead. The MCP no longer
advertises ``no_hierarchy`` or ``unsure``, which had no effect.

Module renames cover Python imports and exports, relative JavaScript and
TypeScript imports, and Rust file modules. Review dynamic loads and macros
separately. A Rust move across parent modules needs changes to the module
declarations and is unsupported. For Lean, CSS, HTML, Jinja, SQL and Datalog,
use ``edit`` or ``rewrite`` for changes inside files. When the server
cannot find a project manifest or a Git root, it uses its working directory
as the project boundary for sources underneath it.

Omit ``check.paths`` for the whole project. Each explicit scope must
select supported files. A named rule must be enabled and match the selected
``mode`` and ``kind``. A pattern the checker cannot compile for a selected
grammar is a tool error. In a mixed project, scope language-specific rules
with ``language`` or ``files``. Check the resulting diff after ``fix=true``.

Work with the agent profile
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Use the host editor for file reads and literal edits. In Pi, ``edit``
can batch several distinct replacements in the original file.

* ``search(query, path=".")`` accepts a name, selector, file, directory
  or pattern. A bare name returns definition selectors. Use a qualified
  name such as ``Client.send`` to narrow the search across files. If no
  declarations match a bare name, it returns structural matches as ``file:line`` locations. Use
  ``mode="symbol"`` or ``::name`` for declarations only. Both ``old(2)``
  and ``old($X)`` match code. Use ``mode="code"`` to search for occurrences
  even if a definition exists or to preserve a leading ``::`` in a pattern.
* ``references(selector)`` lists resolved uses of one symbol. Dynamic calls
  can be missed. Lean references need current compiler indexes. References
  and symbol renames require readable UTF-8 sources for the selected language.
  If a source cannot be read, the error identifies the file. A rename stops
  before writing any changes.
* ``check(path=".", rule="")`` reports violations of project rules.
  An empty rule selection checks all enabled rules. Pattern matches use
  one-based lines and zero-based byte columns. Repeated findings on the
  same line are grouped with a count. In an unconfigured
  project it checks whole-file Tree-sitter syntax and reports the first
  problem per file with one-based line and character column. Requesting a
  specific rule still requires a rules file. Neither mode runs tests.
* ``rewrite(path, pattern, replacement)`` changes every structural match
  in a file, glob or single-language directory.
* ``set_component(selector, value)`` takes a selector such as
  ``src/client.py::send[body]`` and just the new component contents.
  ``rename(selector, to)`` takes a symbol such as ``src/client.py::send``.
  Availability of components and rename support depends on the language.

Structural patterns can also match parts of a statement. For example,
``lower($X)`` works inside a SQL query. A bare name can match a column,
a Datalog relation, a Jinja identifier or a CSS class. Include the dot in a
CSS selector such as ``.notice`` to target the class selector itself.
Use a single parsed expression for a Jinja rewrite. A pattern combining
literal HTML with an embedded expression is rejected if the grammar would
discard the markup.

To narrow a change, try the pattern with ``search(mode="code", ...)``
first. For example, matching a Datalog fact including the final dot
leaves declarations and calls inside rules alone. Use the same path and
pattern for the ``rewrite`` preview.

.. list-table:: Examples for the agent's ``rewrite`` action
   :header-rows: 1
   :widths: 36 30 34

   * - Target
     - Pattern
     - Replacement
   * - Python, TypeScript, JavaScript or Rust calls
     - ``old($X)``
     - ``modern($X, 1)``
   * - Lean applications
     - ``inc $X``
     - ``step $X``
   * - SQL calls
     - ``lower($X)``
     - ``upper($X)``
   * - HTML paragraphs without attributes, including nested markup
     - ``<p>$...X</p>``
     - ``<strong>$...X</strong>``
   * - CSS class selectors
     - ``.old``
     - ``.fresh``
   * - Jinja identifiers outside comments
     - ``old``
     - ``modern``
   * - Datalog facts
     - ``old($X).``
     - ``current($X).``

The three emend editing actions return a preview by default. Repeat with
``apply=true`` to save. Previews of large changes can be truncated.
Narrow the path to inspect the full diff before saving. A multi-file
rewrite validates all proposed edits before publishing them. Inspect
the working tree if a write is interrupted. For a read-only checkout,
set ``EMEND_ANALYSIS_CACHE_DIR`` to a writable directory for the analysis
store. It separates different project roots automatically.

In a trusted Linux project, ``emend-pi`` starts a fresh Pi session with a
private analysis cache. It registers the six emend tools by their MCP names
alongside Pi's ``read``, ``bash``, ``edit`` and ``write``. For example,
``--tools search,check`` restricts the additions to two. For standard
schemas, pass ``--profile core`` or a list that requires them, such as
``--tools search,transform``. The project is read-only unless ``--apply``
is given. With write access, Pi's native tools can change files directly.

Use ``--file`` for a staged syntax-checked edit or ``--proof`` for one
Lean proof. Both focused modes use disposable workspaces. The latter adds
``goals``, ``lookup``, ``signatures`` and ``prove``. A successful ``prove``
saves the proof in the staged file. A fresh verifier checks the final
proof before publication.

When a Lake dependency provides both compiled Mathlib and its source tree,
``--proof`` mounts that tree read-only at ``/mathlib`` for Pi and emend.
The source directory keeps its module prefix, so ``Mathlib.Topology.Basic`` is
``/mathlib/Mathlib/Topology/Basic.lean``.
Use ``search(query="isOpen_iUnion", path="/mathlib")`` to find a definition
without building an index. A source match can come from a module outside
the current imports. Use ``signatures`` to check exact names in Lean and
``lookup`` to search by concepts. The first broader lookup builds an
in-memory index of imported theorems for that session.

For example, to migrate a call from end coordinates to lengths, rewrite
``interval($START, $END)`` as ``span($START, ($END) - ($START))`` if the end
is exclusive and the arguments have no side effects. Inspect the diff
for duplicated evaluation.
