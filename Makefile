VENV := .venv
PYTHON_VERSION ?= 3.14t
PYTHON := $(VENV)/bin/python
TESTS ?=

.PHONY: venv rust-bin test test-ci test-mcp test-package deadcode docs docs-html benchmark clean

RUST_LIB_SOURCES := $(wildcard rust/src/*.rs)
RUST_BIN_SOURCES := $(wildcard rust/src/bin/*.rs)
RUST_SOURCES := $(RUST_LIB_SOURCES) $(RUST_BIN_SOURCES)
# Standalone zero-Python binary (see rust/src/bin/emend.rs).
RUST_TARGET_DIR := $(if $(CARGO_TARGET_DIR),$(CARGO_TARGET_DIR),rust/target)
RUST_BIN := $(RUST_TARGET_DIR)/release/emend
LANGUAGE_CONFIGS := $(wildcard src/emend/languages/*/config.toml)

# Use local caches for sandboxed environments
export CARGO_HOME := $(CURDIR)/.cargo-cache
export UV_CACHE_DIR := $(CURDIR)/.uv-cache
export VIRTUAL_ENV := $(abspath $(VENV))
export PATH := $(VIRTUAL_ENV)/bin:$(shell echo $$PATH)

$(VENV)/bin/activate:
	uv venv $(VENV) --python $(PYTHON_VERSION)
	uv pip install --python $(VENV) maturin
	touch $(VENV)/bin/activate

# Keep local indexing representative of wheels: parsing/fact extraction needs
# optimized Rust even in an editable install.
$(VENV)/lib/emend_core: Makefile pyproject.toml $(RUST_LIB_SOURCES) $(LANGUAGE_CONFIGS) rust/Cargo.toml rust/Cargo.lock | $(VENV)/bin/activate
	$(VENV)/bin/maturin develop --release --extras dev
	@mkdir -p $(@D) && touch $@

venv: $(VENV)/lib/emend_core

# The standalone binary is a separate cargo feature set (`cli`, no PyO3), so
# the extension build above never compiles it. Build it here so that
# tests/test_emend/test_rust_standalone_cli.py runs against current sources.
$(RUST_BIN): Makefile $(RUST_SOURCES) $(LANGUAGE_CONFIGS) rust/Cargo.toml rust/Cargo.lock
	cargo build --manifest-path rust/Cargo.toml --locked --release --no-default-features --features cli --bin emend
	@touch $@

rust-bin: $(RUST_BIN)

test: $(VENV)/bin/activate $(VENV)/lib/emend_core $(RUST_BIN)
	cargo test --manifest-path rust/Cargo.toml
	EMEND_RUST_BIN=$(abspath $(RUST_BIN)) $(VENV)/bin/pytest --tb=short $(if $(TESTS),$(TESTS),tests/)



test-ci: $(VENV)/bin/activate $(VENV)/lib/emend_core $(RUST_BIN)
	cargo test --manifest-path rust/Cargo.toml
	EMEND_RUST_BIN=$(abspath $(RUST_BIN)) $(VENV)/bin/pytest -n 8 --tb=short $(if $(TESTS),$(TESTS),tests/)

test-package: $(VENV)/lib/emend_core
	@set -e; package_dir=$$(mktemp -d); \
	$(VENV)/bin/maturin build --out "$$package_dir"; \
	$(VENV)/bin/maturin sdist --out "$$package_dir"; \
	$(PYTHON) scripts/package_smoke.py "$$package_dir"/*.whl "$$package_dir"/*.tar.gz

MCP_VENV := .venv-mcp

$(MCP_VENV)/bin/activate:
	uv venv $(MCP_VENV) --python $(PYTHON_VERSION)
	uv pip install --python $(MCP_VENV) maturin
	@touch $@

$(MCP_VENV)/lib/emend_core: Makefile pyproject.toml $(RUST_LIB_SOURCES) $(LANGUAGE_CONFIGS) rust/Cargo.toml rust/Cargo.lock | $(MCP_VENV)/bin/activate
	VIRTUAL_ENV=$(abspath $(MCP_VENV)) PATH=$(abspath $(MCP_VENV))/bin:$$PATH \
		$(MCP_VENV)/bin/maturin develop --release --extras dev,mcp
	@mkdir -p $(@D) && touch $@

test-mcp: $(MCP_VENV)/lib/emend_core
	$(MCP_VENV)/bin/pytest --tb=short tests/test_emend/test_mcp_server.py

deadcode: $(VENV)/bin/activate $(VENV)/lib/emend_core
	$(VENV)/bin/emend deadcode src/emend/ --exclude-references-from tests/ --no-last-reference

docs: docs-html

docs/_static/mcp_schema.json: $(wildcard src/emend/mcp/*.py) | $(MCP_VENV)/lib/emend_core
	@mkdir -p docs/_static
	$(MCP_VENV)/bin/emend mcp --schema > $@

docs-html: $(VENV)/bin/activate docs/_static/mcp_schema.json
	$(VENV)/bin/sphinx-build -b html docs docs/_build/html

BENCH_LABEL ?=

benchmark: $(VENV)/bin/activate
	@mkdir -p benchmark-results
	$(PYTHON) benchmarks/bench_django.py --json --save benchmark-results/$$(date +%Y%m%d-%H%M%S).json --label "$(BENCH_LABEL)" $(BENCH_ARGS)

clean:
	rm -rf $(VENV) $(MCP_VENV) build *.egg-info src/*.egg-info docs/_build
