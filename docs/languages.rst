Language Support
================

emend provides multi-language support through a configuration-driven architecture
built on `tree-sitter <https://tree-sitter.github.io>`_. Each grammar is compiled into the Rust
extension. TOML configuration and optional plugins describe how to use it.

Built-in Languages
------------------

Language capabilities vary by command.

.. list-table::
   :header-rows: 1
   :widths: 15 15 70

   * - Language
     - Extensions
     - Notes
   * - Python
     - ``.py``, ``.pyi``
     - Full support: imports via AST, docstrings, patterns, scope resolution,
       type oracle integration, dead-code analysis.
   * - TypeScript / JavaScript
     - ``.ts``, ``.tsx``, ``.js``, ``.jsx``, ``.mjs``, ``.cjs``
     - Symbols, patterns, scope resolution, JSDoc comment handling,
       import extraction, ``node_modules`` environment lookup.
   * - Rust
     - ``.rs``
     - Symbols, patterns, scope resolution, ``///`` doc comment handling,
       ``use`` import extraction, ``target/`` environment lookup.
   * - Lean 4
     - ``.lean``
     - Experimental declaration selectors, structural search and edits, lint
       rules, verified proof edits, compiler-backed references and impact analysis.

The CLI infers the language from explicit file extensions. Directory searches
and replacements default to Python. For files in different languages, run the
command once per language. Use ``-L`` to choose a grammar explicitly.

Lean 4
------

The bundled grammar supports common Lean 4 commands and terms. Structural
operations run offline, even in a project that does not currently build.
The CLI recognizes an explicit ``.lean`` file. Use ``-L lean`` before the command
to search or check a directory.

For example, save the following as ``Demo.lean``.

.. code-block:: lean

   namespace Demo

   def twice (n : Nat) := n + n

   theorem twice_zero : twice 0 = 0 := by rfl

   theorem keep (P : Prop) : P → P := fun h => h

   end Demo

Inspect a declaration or match a term with a metavariable.

.. code-block:: bash

   emend find Demo.lean
   emend find Demo.lean --kind theorem --output json
   emend find Demo.lean --kind theorem --matching 'by rfl' --output selector
   emend find 'Demo.lean::Demo.twice_zero[statement]'
   emend find 'Demo.lean::Demo.twice_zero[proof]'
   emend find 'twice $X' Demo.lean --output json
   emend -L lean find 'theorem $N $...ARGS : $T := $P' . --output json
   emend -L lean find sorry . --output location
   emend -L lean find 'by $...STEPS' . --within theorem --output json

For scripts, a declaration query with ``--output json`` returns a list
with a reusable ``path``, the declaration kind and its line range. A
component query returns a list of ``symbol`` and ``value`` pairs, even
for a single proof. Directory and file glob component queries also include
``file`` on each row.
Pattern queries return ``count`` and ``matches``.

Use the name as declared, including any enclosing namespaces. A named
``section`` does not add a name segment. Reopening a namespace resumes the
same path. The grammar groups ``lemma`` with ``theorem`` in summaries and
``--kind`` filters. Patterns distinguish the literal keywords.

In a file with a ``module`` header the symbol index treats declarations as
private unless they have a ``public`` modifier or are in a ``public section``.
An explicit ``private`` still applies inside a public section.

* ``[statement]`` selects the explicit type after the colon.
* ``[proof]`` selects the theorem's proof term, including ``by`` when present.
* ``[body]`` selects the term after ``:=`` in a definition or theorem.
* ``[binders]`` selects the whole binder group, including delimiters.
* ``[attributes]`` selects existing attributes, including ``@[...]``.

A single metavariable matches one syntax node. Use ``$...ARGS`` for zero
or more binders and ``by $...STEPS`` for a tactic sequence. An unadorned
theorem pattern leaves surrounding attributes and modifiers intact.
Restrict matches with ``--within`` or ``--not-within`` and an enclosing
node kind such as ``theorem``, ``example``, ``def`` or ``by``, or a complete
pattern. A ``namespace`` or ``section`` command is a sibling of the declarations
that follow it, so these commands cannot be used as enclosing filters.
To select declarations by namespace, use a path such as
``Demo.lean::Demo.*[proof]``. Preview an edit, then pass ``--apply`` to write it.

.. code-block:: bash

   emend edit set 'Demo.lean::Demo.twice_zero[proof]' 'by simp [twice]'
   emend edit replace 'twice $X' '($X + $X)' Demo.lean

For a migration between two APIs with the same argument order, put rules
like these in ``.emend/rules.yaml`` and run ``emend -L lean check .``.
Add ``--fix`` to apply the replacement and run ``lake build`` to check the
result with Lean.

.. code-block:: yaml

   rules:
     incomplete-proof:
       language: lean
       find: sorry
       not-inside: example
       message: Complete this proof
     migrate-normalize:
       language: lean
       find: 'Old.normalize $X'
       replace: 'New.normalize $X'
       message: Use New.normalize

.. _verify-lean-proof:

Compiler-verified proof edits
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Use the Python CLI's ``--verify`` to check one named theorem or lemma before
changing its proof. Preview the result first. Add ``--apply`` to recheck and
write the change.

.. code-block:: bash

   emend edit set 'Demo.lean::Demo.twice_zero[proof]' 'by simp [twice]' --verify --json
   emend edit set 'Demo.lean::Demo.twice_zero[proof]' 'by simp [twice]' --verify --apply

The package includes a small Lean source helper. Verification uses the local
``lean`` executable, or ``lake env lean`` in a Lake project. Install the
toolchain specified in ``lean-toolchain`` and build imported modules first.
The helper uses Lean's frontend APIs and has been tested with Lean 4.36.0,
4.37.0-rc1 and 4.37.1. Ordinary structural commands can run without either
executable.

.. warning::

   Only run ``--verify`` and ``analyze goals`` on trusted code. Lean tactics,
   initializers and Lake configuration can execute code, even during a
   preview. Run untrusted model attempts in an isolated environment.

Emend selects the existing ``[proof]`` with the static grammar and sends the
entire proposed file to Lean in memory. Lean elaborates the module, locates
the selected theorem, and reports its declaration range and transitive
axioms. Errors anywhere in the file reject the candidate. A proof depending
on ``sorryAx`` fails even through another declaration or when warnings are
disabled. Other axioms are reported and allowed. An unrelated admitted
theorem may produce a warning. Run ``lake build`` separately to check dependent
modules and refresh compiler indexes.

With ``--apply``, emend checks that the file still matches the original
snapshot before atomically replacing it. On POSIX, concurrent verified writers
take an advisory lock for this step. Other editors can ignore that lock.
A verified no-op leaves the file alone.
The default timeout is 60 seconds. Override it with ``--verify-timeout 120``.
Verification requires one exact proof selector. Wildcards, batches and the
standalone Rust CLI do not support this mode.

For scripts, ``--json`` returns ``selector``, ``verified``, ``applied``,
``diff``, ``diagnostics`` and ``details``. Compiler diagnostics include
one-based lines and zero-based columns when available. A checked theorem's
details include the compiler version, theorem name and axioms. The command
exits with 0 on success, 1 for a rejected candidate, 2 for invalid input or
a verifier failure and 3 for a missing file. Failure never falls back to
an unchecked write.

.. _lean-goals:

Lean proof states
~~~~~~~~~~~~~~~~~

Use the Python CLI to inspect what Lean expects before attempting a proof.
Pass one exact theorem or lemma selector, optionally ending in ``[proof]``.

.. code-block:: bash

   emend analyze goals 'Demo.lean::Demo.keep' --json

Emend replaces the existing proof with ``by sorry`` in memory and elaborates
the module with the project's compiler. The command leaves the file alone
and omits the original proof from the result. It can show goals despite
errors in a different declaration. Verified edits still require the entire
candidate module to pass. The default timeout is 60 seconds. Change it
with ``--timeout``. Without ``--json`` the command prints the local context
and target in Lean notation.

.. code-block:: json

   {
     "selector": "Demo.lean::Demo.keep",
     "proof_state": {
       "phase": "initial", "line": 7, "column": 35,
       "goals": [{"hypotheses": {"P": "Prop"}, "goal": "P → P"}]
     }
   }

For feedback on a proposed proof, try a verified edit. This example
introduces ``h`` and then supplies a proof of ``True`` where Lean expects ``P``.

.. code-block:: bash

   emend edit set 'Demo.lean::Demo.keep[proof]' 'by intro h; exact True.intro' --verify --json

The command exits with 1. Alongside the compiler diagnostics, the same
compiler run supplies ``details.proof_state`` when Lean has a goal to show.

.. code-block:: json

   {
     "phase": "before", "line": 7, "column": 47,
     "goals": [{"hypotheses": {"P": "Prop", "h": "P"}, "goal": "P"}]
   }

Here ``exact h`` would close the goal. For a retry, use the diagnostic and
the goals. The verified edit's ``diff`` can contain the original solution,
so omit it from model prompts.

* ``initial`` shows the target at the start of the proof. ``before`` shows
  the context at a failing tactic, term or explicit hole. ``after`` shows
  the remaining goals of an incomplete tactic block.
* Positions refer to the proposed file, with one-based lines and zero-based
  character columns. Each goal has its own ordered ``hypotheses`` and may
  include a ``case`` name and local definition ``values``. Lean formats the
  types and distinguishes shadowed names.
* A syntax error or a failure outside the selected proof can leave no
  proof state. Check ``verified`` and ``diagnostics`` independently.

Compiler references and impact
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Build the project with ``lake build`` first, or run
``lean -i Demo.ilean Demo.lean`` for the standalone example. The Python
CLI reads Lean's JSON reference indexes without invoking a compiler.

.. code-block:: bash

   emend analyze refs 'Demo.lean::Demo.twice'
   emend analyze impact 'Demo.lean::Demo.twice' --json

The example reports the use in ``Demo.twice_zero``. A reference with an
enclosing declaration is stored as ``ref_kind = "dependency"`` and participates
in transitive impact. These uses include statements and proof terms.
They count as reads and do not populate the function call graph.
As in other languages, fact names include the module name followed by
the local selector path, so the fact name here is ``Demo.Demo.twice``.

* Supported indexes are versions 5 and 6 in ``.lake/build/lib/lean``
  (project-relative module paths) or beside the source. Files older than
  their source, mismatched modules and unsaved editor buffers contribute
  no compiler references. Rebuild after changes to imports or toolchains.
  Missing or incomplete indexes can produce empty or partial results.
  The CLI warns on standard error about missing indexes. The dead-code
  detector skips Lean files because compiler usage data can be incomplete.
* The static grammar cannot follow all custom notation, macros or tactic
  extensions. Syntax recovery can miss declarations. When one unsupported
  declaration disrupts the entire parse, emend tries once to resume at the
  next top-level declaration. The skipped span contributes no matches.
  The index can also recover a name when a proof absorbs the next
  declaration or a local command such as ``open Classical in`` wraps it.
  In these cases ``find`` can show the name and line, but component
  selection and edits by name require an unambiguous source range.
  Structural edits skip compiler checks by default.
* Semantic rename, move and cascade deletion are unsupported. The
  experimental standalone binary supports structural operations and
  rejects compiler-backed project analysis.

TypeScript Type Inference
-------------------------

Inferred types require Node.js and a project-local TypeScript compiler with the
JavaScript Compiler API. TypeScript 5.9 is the verified version; install it with
``npm install --save-dev typescript@5.9``. TypeScript 7 support is tracked in
`issue #284 <https://github.com/lucaswiman/emend/issues/284>`_. This restriction
applies to type inference; structural search and parsing use tree-sitter.

``emend analyze types`` exits with an error when inference fails, including when
the compiler cannot load or exposes an incompatible API. Successful analysis of
a file without type bindings still produces an empty result.

Architecture Overview
---------------------

Language support is divided into three layers:

1. **Rust core** (``emend_core``): Tree-sitter parsing, scope resolution, pattern
   matching.  Driven entirely by TOML config files embedded at compile time.

2. **Language config** (``src/emend/languages/<lang>/config.toml``): Declarative rules for
   scoping, bindings, imports, qualified names, symbols, pattern matching, and
   environment lookup.

3. **Python plugin** (``src/emend/languages/<lang>/plugin.py``): Composable handlers for
   import manipulation, comment/docstring handling, and pattern compilation.

Adding a New Built-in Language
------------------------------

Follow these steps to add support for a new language directly in the emend
repository.

Step 1: Create language directory
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Create ``src/emend/languages/<lang>/`` with three files:

.. code-block:: text

   src/emend/languages/
     <lang>/
       config.toml    # Required: language configuration
       plugin.py      # Optional: plugin handler composition
       symbols.scm    # Optional: tree-sitter query (documentation only)

Without a ``plugin.py``, ``load_plugin()`` falls back to a generic plugin: a
no-op import handler, a line-comment ``noqa`` handler using the configured
comment prefix, and the tree-sitter pattern compiler.  Of the built-in
languages ``lean``, ``rust``, and ``typescript`` ship a ``plugin.py``;
Python's plugin lives in ``src/emend/python_plugin.py``.

Step 2: Write ``config.toml``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

This is the most important file.  It drives the Rust scope resolver, symbol
extractor, and pattern matcher.  See :ref:`config-reference` below for the full
specification.

Minimal example for a Go-like language:

.. code-block:: toml

   [language]
   name = "go"
   tree_sitter_grammar = "tree-sitter-go"
   file_extensions = ["go"]
   keywords = ["func", "var", "const", "type", "package", "import"]

   [scoping]
   [[scoping.scope_creators]]
   node = "source_file"
   kind = "module"

   [[scoping.scope_creators]]
   node = "function_declaration"
   kind = "function"

   [scoping.rules.function]
   is_closure_boundary = true
   names_visible_to_inner = true

   [scoping.rules.module]
   is_closure_boundary = false
   names_visible_to_inner = true

   [bindings]
   [[bindings.assignment]]
   node = "short_var_declaration"
   target = "left"

   [bindings.parameters]
   param_nodes = ["parameter_declaration"]
   name_field = "name"

   [bindings.definitions]
   function_def = "function_declaration"
   class_def = "type_declaration"
   name_field = "name"

   [imports]
   import_statement = "import_declaration"
   module_field = "path"
   name_field = "name"
   resolution = "go"
   dotted_name = "identifier"
   aliased_import = "import_spec"
   identifier = "identifier"

   [qualified_names]
   module_separator = "."
   class_member_prefix = true

   [exports]
   public_by_default = true

   [symbols]
   function_node = "function_declaration"
   class_node = "type_declaration"
   name_field = "name"
   parameters_field = "parameter_list"
   return_type_field = "result"
   body_field = "block"

   [pattern_matching]
   function_def = "function_declaration"
   class_def = "type_declaration"
   call = "call_expression"
   attribute = "selector_expression"
   identifier = "identifier"
   # ... map other pattern node types

   [builtins]
   names = ["error", "string", "int", "bool", "nil", "true", "false"]

Step 3: Write ``plugin.py``
~~~~~~~~~~~~~~~~~~~~~~~~~~~

The plugin file composes three handlers into a ``LanguagePlugin``:

.. code-block:: python

   from __future__ import annotations
   from emend.language_plugins import (
       LanguagePlugin,
       TreeSitterImportHandler,
       DocCommentHandler,
       TreeSitterPatternCompiler,
   )

   def create_plugin() -> LanguagePlugin:
       return LanguagePlugin(
           import_handler=TreeSitterImportHandler(
               language="go",
               extensions=["go"],
               import_keywords=("import",),
           ),
           comment_handler=DocCommentHandler("//", doc_style="line"),
           pattern_compiler=TreeSitterPatternCompiler("go"),
       )

Available handler implementations:

- ``TreeSitterImportHandler``: Generic import handler using the scope resolver.
  Works for any language whose ``config.toml`` defines an ``[imports]`` section.
- ``DocCommentHandler``: Extends ``RegexCommentHandler`` with doc comment support.
  ``doc_style="block"`` for ``/** */`` (JSDoc), ``doc_style="line"`` for ``///``.
- ``TreeSitterPatternCompiler``: Universal pattern compiler using tree-sitter.
- ``NoOpImportHandler``: Stub that performs no import operations.
- ``RegexCommentHandler``: Basic ``// noqa:`` handling without doc comment support.

Step 4: Add tree-sitter grammar (Rust core)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Add the tree-sitter grammar crate to ``rust/Cargo.toml``:

.. code-block:: toml

   [dependencies]
   tree-sitter-go = "0.23"

Then update the parser dispatch in ``rust/src/pattern.rs``:

.. code-block:: rust

   // In get_parser():
   "go" => tree_sitter_go::LANGUAGE,

   // In parse_by_extension():
   "go" => { let mut p = get_parser("go"); p.parse(source.as_bytes(), None) },

And the config dispatch in ``rust/src/scope.rs``:

.. code-block:: rust

   const GO_CONFIG_TOML: &str = include_str!("../../src/emend/languages/go/config.toml");

   // In config_for_ext():
   "go" => GO_CONFIG.get_or_init(|| {
       LanguageConfig::from_toml(GO_CONFIG_TOML)
           .expect("Failed to parse Go config")
   }),

Step 5: Add tests
~~~~~~~~~~~~~~~~~

Add tests in ``tests/test_emend/test_multi_language.py`` covering:

- File resolution
- Symbol collection
- Pattern matching
- Scope resolution
- Import handling
- Doc comment handling

.. _config-reference:

Config.toml Reference
---------------------

The language configuration file is divided into the following sections.

``[language]``
~~~~~~~~~~~~~~

.. code-block:: toml

   [language]
   name = "python"                          # Language identifier
   tree_sitter_grammar = "tree-sitter-python"  # Grammar crate name
   file_extensions = ["py", "pyi"]          # File extensions (no leading dot)
   keywords = ["def", "class", "import"]    # Language keywords (for scope resolver)

``[scoping]``
~~~~~~~~~~~~~

Defines which tree-sitter node types create new scopes:

.. code-block:: toml

   [[scoping.scope_creators]]
   node = "function_definition"    # Tree-sitter node type
   kind = "function"               # Scope kind: module, function, class, comprehension, block

   [scoping.rules.function]
   is_closure_boundary = true      # Whether this scope captures enclosing names
   names_visible_to_inner = true   # Whether names leak into nested scopes

``[bindings]``
~~~~~~~~~~~~~~

How variable names are introduced:

.. code-block:: toml

   [[bindings.assignment]]
   node = "assignment"         # AST node for assignments
   target = "left"             # Field containing the bound name

   [[bindings.loop]]
   node = "for_statement"
   target = "left"

   [bindings.parameters]
   param_nodes = ["identifier", "typed_parameter"]
   name_field = "name"

   [bindings.definitions]
   function_def = "function_definition"
   class_def = "class_definition"
   name_field = "name"

``[imports]``
~~~~~~~~~~~~~

Import statement recognition:

.. code-block:: toml

   [imports]
   import_statement = "import_statement"
   module_field = "module_name"
   name_field = "name"
   resolution = "python"          # Resolution strategy: python, node, rust
   dotted_name = "dotted_name"
   aliased_import = "aliased_import"
   identifier = "identifier"

``[qualified_names]``
~~~~~~~~~~~~~~~~~~~~~

How qualified names are constructed:

.. code-block:: toml

   [qualified_names]
   module_separator = "."         # "." for Python, "::" for Rust, "/" for TS
   class_member_prefix = true     # Include class name in member QNs
   nested_function_prefix = false # Include enclosing function name

``[exports]``
~~~~~~~~~~~~~

Visibility rules:

.. code-block:: toml

   [exports]
   public_by_default = true       # Whether symbols are public unless marked private
   private_prefix = "_"           # Name prefix that marks symbols as private

``[symbols]``
~~~~~~~~~~~~~

Symbol extraction configuration:

.. code-block:: toml

   [symbols]
   function_node = "function_definition"
   class_node = "class_definition"
   name_field = "name"
   parameters_field = "parameters"
   return_type_field = "return_type"
   body_field = "body"
   superclasses_field = "argument_list"
   decorator_node = "decorator"
   async_keyword = "async"

   [[symbols.param_types]]
   node = "identifier"
   name_source = "self"           # "self" (node text), "field:X" (field X), "child:N" (Nth child)

   [[symbols.param_separators]]
   node = "/"
   display = "/"

``[pattern_matching]``
~~~~~~~~~~~~~~~~~~~~~~

Maps abstract pattern node types to language-specific tree-sitter node names:

.. code-block:: toml

   [pattern_matching]
   function_def = "function_definition"
   class_def = "class_definition"
   call = "call"
   attribute = "attribute"
   identifier = "identifier"
   assignment = "assignment"
   return_stmt = "return_statement"
   # ... many more node type mappings
   func_field = "function"        # Field names for call expressions
   args_field = "arguments"
   object_field = "object"
   attr_field = "attribute"

``[environment_lookup]``
~~~~~~~~~~~~~~~~~~~~~~~~

Where to find symbols from dependencies:

.. code-block:: toml

   [environment_lookup]
   enabled = true
   paths = [".venv", "venv"]     # Python
   # paths = ["node_modules"]    # TypeScript
   # paths = ["target"]          # Rust

``[builtins]``
~~~~~~~~~~~~~~

Names that should be treated as always-available:

.. code-block:: toml

   [builtins]
   names = ["print", "len", "range", "True", "False", "None"]


Plugin Package System
---------------------

emend supports external language plugins distributed as Python packages.  This
allows adding language support without modifying the emend core.

Package structure
~~~~~~~~~~~~~~~~~

An external language plugin (e.g., ``emend-golang``) has this structure:

.. code-block:: text

   emend-golang/
     pyproject.toml
     src/
       emend_golang/
         __init__.py    # Module entry point
         config.toml    # Language configuration
         plugin.py      # Plugin handlers

Entry points
~~~~~~~~~~~~~

Register the language via the ``emend.languages`` entry point group:

.. code-block:: toml

   # pyproject.toml
   [project]
   name = "emend-golang"
   dependencies = ["emend"]

   [project.entry-points."emend.languages"]
   go = "emend_golang"

The entry point name (``go``) becomes the language identifier.  The value
(``emend_golang``) is the Python module whose directory contains ``config.toml``
and ``plugin.py``.

What the package must provide
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The module directory must contain:

1. ``config.toml`` -- Full language configuration (see :ref:`config-reference`).
2. ``plugin.py`` -- A module with a ``create_plugin()`` function returning a
   ``LanguagePlugin`` instance.
3. ``__init__.py`` -- Standard Python package init (can be empty).

.. note::

   External plugins cannot add new tree-sitter grammars to the Rust core.
   Pattern matching and scope resolution for plugin languages use the
   ``TreeSitterPatternCompiler`` and ``TreeSitterImportHandler`` which
   delegate to ``emend_core``.  The grammar must already be compiled into
   ``emend_core``, or the plugin must provide its own tree-sitter bindings.

Discovery order
~~~~~~~~~~~~~~~

emend discovers languages in this order:

1. **Built-in languages** from ``src/emend/languages/*/config.toml`` (highest priority)
2. **Entry-point plugins** from installed packages (cannot override built-ins)
3. **Hardcoded fallbacks** for Python, TypeScript, and Rust

Language Plugin API
-------------------

Each language plugin composes three handler objects, plus optional
``compiler_references`` and ``edit_verifier`` hooks:

``ImportHandler``
~~~~~~~~~~~~~~~~~

.. code-block:: python

   class ImportHandler(ABC):
       def extract_imports(self, source: str) -> str: ...
       def add_import_text(self, import_str: str, position: int, source_code: str) -> str: ...
       def remove_import(self, source: str, module: str, name: str) -> str: ...

``CommentHandler``
~~~~~~~~~~~~~~~~~~

.. code-block:: python

   class CommentHandler(ABC):
       def find_docstrings(self, source: str, symbol_byte_range: tuple[int, int]) -> list: ...
       def find_noqa_comments(self, source: str) -> dict: ...
       def rename_in_docstrings(self, content: str, old_name: str, new_name: str) -> str | None: ...

``PatternCompiler``
~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   class PatternCompiler(ABC):
       def compile(self, pattern_str: str) -> dict | None: ...
