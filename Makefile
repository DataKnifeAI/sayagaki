# Sayagaki — the written appraisal
.DEFAULT_GOAL := help

SHELL := /bin/bash
ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
VENV := $(ROOT)/.venv
PY := $(VENV)/bin/python

.PHONY: help install verify lint test review operator-test crd clean

help: ## Show targets
	@awk 'BEGIN {FS = ":.*?## "} /^[a-zA-Z_-]+:.*?## / {printf "  %-12s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

install: ## Create .venv and install the package with dev tools
	@command -v uv >/dev/null 2>&1 && uv venv $(VENV) || python3 -m venv $(VENV)
	@command -v uv >/dev/null 2>&1 && uv pip install --python $(PY) -e '.[dev]' || $(PY) -m pip install -e '.[dev]'
	@echo "ok: install"

verify: ## Full gate
	@$(MAKE) lint
	@$(MAKE) test
	@$(MAKE) operator-test
	@echo "ok: sayagaki verify"

lint: ## Ruff
	@$(VENV)/bin/ruff check src tests
	@echo "ok: lint"

test: ## Unit tests
	@$(VENV)/bin/pytest -q
	@echo "ok: test"

review: ## Review the current diff
	@$(VENV)/bin/sayagaki review

operator-test: ## Operator unit tests
	@cargo test --workspace
	@echo "ok: operator"

crd: ## Regenerate the Sayagaki CRD
	@cargo run -q -p sayagaki-operator --bin sayagaki-crdgen > config/crd/sayagaki.dataknife.ai_sayagakis.yaml
	@echo "ok: crd"

clean: ## Remove local caches
	@rm -rf $(ROOT)/.pytest_cache $(ROOT)/.ruff_cache $(ROOT)/src/*.egg-info
