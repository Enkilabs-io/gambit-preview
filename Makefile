PYTHON ?= python3
ENV_FILE ?= .env
export PYTHONPATH := gambit
# Settings come from $(ENV_FILE) when it exists, read as plain KEY=VALUE lines
# (never run as shell code); variables already set in your shell win.
ENV_ARG := $(if $(wildcard $(ENV_FILE)),--env-file $(ENV_FILE))

.PHONY: install demo run dry-run audit test docker

install: ## Install dependencies
	$(PYTHON) -m pip install -r requirements.txt

demo: ## Render the offline demo (fictional data, no network)
	$(PYTHON) gambit/digest.py demo

run: ## Scan your watchlist now and deliver the digest
	$(PYTHON) gambit/digest.py $(ENV_ARG) run

dry-run: ## Scan and print the digest without sending it
	$(PYTHON) gambit/digest.py $(ENV_ARG) run --dry-run

audit: ## Run a one-off audit (Excel and HTML)
	$(PYTHON) gambit/digest.py $(ENV_ARG) audit

test: ## Run every test suite (no network)
	$(PYTHON) tests/run_all.py

docker: ## Build and start the weekly digest container
	docker compose up -d --build
