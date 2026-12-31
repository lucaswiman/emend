Installation
=============

emend wheels include the compiled ``emend_core`` Rust extension — there is no
separate binary package to install.

Using uv with free-threaded Python (recommended)
-------------------------------------------------

.. code-block:: bash

   uv tool install --python 3.14t emend

Supported **free-threaded** variants (``3.14t``, ``3.15t``) remove
the Global Interpreter Lock (GIL). emend's Rust core is already GIL-free, so on a
free-threaded interpreter it can parallelize file I/O and pattern-matching with no
lock contention — giving substantially faster results on multi-file operations like
``find``, ``lint``, ``analyze refs``, and ``edit rename`` across large codebases.

Both variants can run the optional MCP server. Python 3.13t is no longer
supported; ordinary Python 3.13 remains supported.

.. code-block:: bash

   uv tool install --python 3.14t emend
   uv tool install --python 3.15t emend

Using uv (standard Python)
--------------------------

.. code-block:: bash

   uv tool install emend

Using pip
---------

.. code-block:: bash

   pip install emend

MCP server
----------

Install the `MCP <https://modelcontextprotocol.io/>`_ extra with
``uv tool install 'emend[mcp]'`` or use pip in your Python environment.

.. code-block:: bash

   pip install 'emend[mcp]'

For a coding agent, use the ``agent`` profile. Run one of these commands in
the project root.

.. code-block:: bash

   emend tool mcp --profile agent              # compact coding tools over stdio
   emend tool mcp                              # standard tools over stdio
   emend tool mcp --transport sse --port 8080  # standard tools over SSE

The optional extra installs MCP SDK v2 (``mcp>=2.0``).

Adding emend to Claude Code
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The quickest way to connect emend to
`Claude Code <https://code.claude.com/>`_ is the ``claude mcp add`` CLI:

.. code-block:: bash

   # Add for the current project (default scope: local)
   claude mcp add --transport stdio emend -- emend mcp

   # Or share with your team via .mcp.json (project scope)
   claude mcp add --transport stdio --scope project emend -- emend mcp

These examples use the standard profile. To launch the agent profile through
``uvx`` without installing a persistent tool, include the MCP extra.

.. code-block:: bash

   claude mcp add --transport stdio emend -- uvx --from 'emend[mcp]' emend tool mcp --profile agent

You can also configure it by editing JSON directly:

.. code-block:: bash

   claude mcp add-json emend '{"type":"stdio","command":"emend","args":["mcp"]}'

For a **team-shared** setup, add a ``.mcp.json`` file to your project root
(and commit it to version control):

.. code-block:: json

   {
     "mcpServers": {
       "emend": {
         "type": "stdio",
         "command": "emend",
         "args": ["mcp"]
       }
     }
   }

Verify the server is connected:

.. code-block:: bash

   claude mcp list          # from the terminal

Or inside Claude Code, type ``/mcp`` to see all connected servers and their
status.

**Scopes.** Claude Code has three MCP configuration scopes:

- ``local`` (default) -- private to you, current project only (stored in
  ``~/.claude.json``)
- ``project`` -- shared with the team via ``.mcp.json`` in the project root
  (committed to version control)
- ``user`` -- available to you across all projects (stored in
  ``~/.claude.json``)

Use ``--scope`` with ``claude mcp add`` to choose. See the
`Claude Code MCP documentation <https://code.claude.com/docs/en/mcp>`_ for
full details on scopes, environment variables, and managed configurations.

Vim / Neovim plugin
-------------------

emend ships with a Vim/Neovim plugin for interactive code search.  It
communicates with ``emend tool editor-server`` via JSON-RPC over stdio pipes,
keeping the server warm for sub-5ms symbol lookups.

Install with `vim-plug <https://github.com/junegunn/vim-plug>`_:

.. code-block:: vim

   Plug 'lucaswiman/emend', { 'rtp': 'vim' }

Or for local development, point to your checkout:

.. code-block:: vim

   Plug '~/src/emend', { 'rtp': 'vim' }
   let g:emend_command = '~/src/emend/.venv/bin/emend'

After installing, use ``:Emend`` to open the search prompt.  See
``vim/README.md`` and ``:help emend`` for full documentation.

Verifying installation
----------------------

.. code-block:: bash

   emend --help

Dependencies
------------

emend uses the bundled ``emend_core`` Rust extension (built on tree-sitter) as its AST backend — all parsing, traversal, scope analysis, pattern matching, and transformation go through tree-sitter and Rust. The extension is GIL-free and optimized for parallel file scanning on free-threaded Python.

Runtime dependencies (all installed automatically):

- `Typer <https://typer.tiangolo.com/>`_ -- CLI framework
- `PyYAML <https://pyyaml.org/>`_ -- YAML parsing for batch operations and lint rules
- `msgspec <https://jcristharif.com/msgspec/>`_ -- Native JSON codec for cache rows

The ``emend_core`` extension (tree-sitter, rayon, PyO3) is compiled into the wheel
and requires no separate installation.

Installing from source
----------------------

Requires a Rust toolchain (``rustup``) and `maturin <https://github.com/PyO3/maturin>`_.

.. code-block:: bash

   git clone https://github.com/lucaswiman/emend
   cd emend

   # Create a free-threaded venv, compile the Rust extension, install dev deps
   make venv

Or manually:

.. code-block:: bash

   uv venv .venv --python 3.14t
   uv pip install maturin
   .venv/bin/maturin develop -E dev
