.DEFAULT_GOAL := help
.PHONY: help install uninstall sync lint test cov check docs-serve docs-build

help: ## Show available targets
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z0-9_-]+:.*## / {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

install: ## Install dpf globally from this checkout in editable mode via uv tool
	uv tool install --force --editable .
	@tool_bin="$$(uv tool dir --bin 2>/dev/null || echo "$$HOME/.local/bin")/dpf"; \
	resolved="$$(command -v dpf 2>/dev/null || true)"; \
	if [ -n "$$resolved" ] && [ "$$resolved" != "$$tool_bin" ]; then \
		echo ""; \
		echo "Warning: 'dpf' on PATH currently resolves to $$resolved (shadowing $$tool_bin)."; \
		echo "Run 'deactivate' (or open a new shell / run '$$tool_bin') to use the installed CLI."; \
	fi

uninstall: ## Uninstall the global uv tool dpf installation
	uv tool uninstall dpf

sync: ## Sync local dev environment dependencies
	uv sync --frozen

lint: ## Run ruff lint checks
	uv run ruff check .

test: ## Run pytest suite
	uv run pytest -v

cov: ## Run pytest with coverage report
	uv run pytest --cov=dpf --cov-report=term-missing

check: lint test ## Run lint and tests

docs-serve: ## Run local documentation server
	uv run --group docs mkdocs serve

docs-build: ## Build documentation in strict mode
	uv run --group docs mkdocs build --strict
