CARGO ?= $(shell if [ -x /opt/homebrew/bin/cargo ]; then echo /opt/homebrew/bin/cargo; else echo cargo; fi)

# Lint: ruff check (config in pyproject.toml). Install: pip install -e ".[dev]"
.PHONY: lint
lint:
	ruff check .

# Format check only (CI); use 'make format' to fix.
.PHONY: format-check
format-check:
	ruff format --check .

# Apply ruff format to all sources.
.PHONY: format
format:
	ruff format .

# Test: pytest (testpaths in pyproject.toml).
.PHONY: test
test:
	python -m pytest

# Lint + test (full check without format).
.PHONY: check
check: lint test

# Synchronize embedded core tool schemas for Rust pp-mcp-stdio.
.PHONY: mcp-schema-sync
mcp-schema-sync:
	python scripts/sync_mcp_stdio_schemas.py

# Build release Rust pp-mcp-stdio thin proxy.
.PHONY: mcp-proxy-build
mcp-proxy-build:
	$(CARGO) build --release --manifest-path adapters/pp-mcp-stdio/Cargo.toml

# Run Rust unit tests for pp-mcp-stdio.
.PHONY: mcp-proxy-test
mcp-proxy-test:
	$(CARGO) test --manifest-path adapters/pp-mcp-stdio/Cargo.toml --locked

# Build and install Rust pp-mcp-stdio (~450KB) into ~/.local/bin/pp-mcp-stdio.
.PHONY: mcp-proxy-install
mcp-proxy-install: mcp-proxy-build
	@mkdir -p "$(HOME)/.local/bin"
	install -m 0755 adapters/pp-mcp-stdio/target/release/pp-mcp-stdio "$(HOME)/.local/bin/pp-mcp-stdio"
	@echo "  ✔ Installed ~/.local/bin/pp-mcp-stdio ($$(du -h "$(HOME)/.local/bin/pp-mcp-stdio" | cut -f1 | tr -d ' '))"
