SHELL := /bin/sh
.DEFAULT_GOAL := help

# ==============================================================================
# Tools
# ==============================================================================

DOCKER ?= docker
COMPOSE ?= $(DOCKER) compose
UV ?= uv
PNPM ?= pnpm
D2_BINARY ?= d2
TYPST_BINARY ?= typst
# Pinned (infra/typst.lock) non-snap Typst/tool binaries, when installed for the
# host test suite; the snap Typst cannot read pytest's /tmp directories.
AUTOWORK_TOOLS_BIN ?= $(HOME)/.local/share/autowork-tools/bin
TEST_TYPST_BINARY = $(TYPST_BINARY)
ifeq ($(origin TYPST_BINARY),file)
ifneq ($(wildcard $(HOME)/.local/share/autowork-tools/typst),)
TEST_TYPST_BINARY = $(HOME)/.local/share/autowork-tools/typst
endif
endif
TEST_PATH_PREFIX := $(if $(wildcard $(AUTOWORK_TOOLS_BIN)),$(AUTOWORK_TOOLS_BIN):,)
FONT_BUNDLE_ROOT ?= $(CURDIR)/chpTypst
export FONT_BUNDLE_ROOT

PYTHON_VERSION ?= 3.12

BACKEND_DIR := backend
FRONTEND_DIR := frontend

# Keep this in sync with compose.yaml "name:".
COMPOSE_PROJECT ?= cti-bulletin
# Keep this in sync with compose.yaml's `name:` and honor Compose's override.
DISK_COMPOSE_PROJECT ?= $(if $(COMPOSE_PROJECT_NAME),$(COMPOSE_PROJECT_NAME),cti-bulletin)
DISK_MIN_FREE_GB ?= 25
DISK_WARN_FREE_GB ?= 50
DOCKER_GC_KEEP_STORAGE_GB ?= 15
DOCKER_GC_UNTIL ?= 168h
AUTO_GC ?= 1
DRY_RUN ?= 0
MINIO_VOLUME_NAME ?=
export DISK_MIN_FREE_GB DISK_WARN_FREE_GB DOCKER_GC_KEEP_STORAGE_GB
export DOCKER_GC_UNTIL AUTO_GC DRY_RUN MINIO_VOLUME_NAME
ifneq ($(strip $(COMPOSE_PROJECT_NAME)),)
export COMPOSE_PROJECT_NAME
endif

# `yes` confirms only the one-time cleanup of existing local DB data. It cannot
# bypass target validation or the persistent marker for a started supervised run.
CONFIRM_INITIAL_RESET ?= no
SUPERVISED_FIRST_RUN_DB_DISPOSABLE ?= 0
# Live smoke approval: the exact plan SHA-256 printed by `make smoke-live-plan`.
SMOKE_LIVE_PLAN_SHA256 ?=
SMOKE_LIVE_OPERATOR ?=

# Application stack files. compose.models.yaml joins the external MetaHarness
# network so the services reach the ChatGPT Bridge by its Docker name; without it
# they fall back to host.docker.internal, which the loopback-only Bridge refuses.
# A recreate (make up) must never silently drop that connection, so the override
# follows the network:
#   COMPOSE_MODELS=auto  (default) use it when the network exists
#   COMPOSE_MODELS=on    require it (fails if the network is missing)
#   COMPOSE_MODELS=off   standalone compose.yaml only
MODEL_PROVIDERS_NETWORK ?= metaharness-models
COMPOSE_MODELS ?= auto
ifeq ($(COMPOSE_MODELS),auto)
# Resolve only when a stack recipe needs it; dry runs skip the daemon probe.
COMPOSE_MODELS_ACTIVE = $(if $(filter n,$(firstword $(MAKEFLAGS))),unprobed (dry-run),$(shell $(DOCKER) network inspect $(MODEL_PROVIDERS_NETWORK) >/dev/null 2>&1 && echo on || echo off))
STACK_COMPOSE = $(COMPOSE) -f compose.yaml $(if $(filter on,$(COMPOSE_MODELS_ACTIVE)),-f compose.models.yaml)
else
COMPOSE_MODELS_ACTIVE := $(COMPOSE_MODELS)
ifeq ($(COMPOSE_MODELS_ACTIVE),on)
STACK_COMPOSE = $(COMPOSE) -f compose.yaml -f compose.models.yaml
else
STACK_COMPOSE = $(COMPOSE) -f compose.yaml
endif
endif

# PostgreSQL dedicated to integration tests.
TEST_POSTGRES_PORT ?= 55432

# Export so docker compose and shell recipes see the same values.
export TEST_POSTGRES_PORT
export TEST_POSTGRES_ADMIN_DSN

# Some UV_* environment variables can silently prevent uv from syncing the
# project or loading dependency groups. Make commands should be reproducible,
# so neutralise those variables explicitly.
UV_ENV := env \
	-u UV_NO_SYNC \
	-u UV_NO_DEFAULT_GROUPS \
	-u UV_NO_DEV \
	-u UV_NO_GROUP \
	-u UV_FROZEN

# Exact project environment required for development and tests.
UV_SYNC := $(UV_ENV) $(UV) sync \
	--locked \
	--python $(PYTHON_VERSION) \
	--group dev \
	--group analysis

# Commands using the environment synchronised by backend-sync.
# --no-sync is deliberate: backend-sync already validated and prepared it.
UV_RUN := $(UV_ENV) $(UV) run --no-sync


# ==============================================================================
# Test options
# ==============================================================================

# Additional arguments for ordinary backend pytest runs:
#
#   make test-backend PYTEST_ARGS="-x -vv"
#   make test-backend PYTEST_ARGS="tests/test_editorial.py -vv"
#
PYTEST_ARGS ?=

# Read-only supervised investigation preflight options.
PREFLIGHT_ARGS ?=

# Integration tests live here. Can be narrowed explicitly:
#
#   make test-integration \
#       INTEGRATION_TEST_PATH=tests/integration/production \
#       INTEGRATION_PYTEST_ARGS="-x -vv"
#
INTEGRATION_TEST_PATH ?= tests/integration
INTEGRATION_PYTEST_ARGS ?=

# W14 adds five PostgreSQL-backed FAST scenarios (A, C, D, E, F).
WORKFLOW_FAST_MIN ?= 15
WORKFLOW_FULL_MIN ?= 21
WORKFLOW_RESULTS_DIR ?= $(CURDIR)/var/workflow-results

# Optional command prefix used to measure the pytest process (for example,
# WORKFLOW_PYTEST_TIME_CMD="/usr/bin/time -v -o /tmp/pytest-time.txt").
WORKFLOW_PYTEST_TIME_CMD ?=

# Goodware sources remain outside the repository; derived artifacts do too.
GOODWARE_SOURCE_DIR ?= $$HOME/tools/yarGen/dbs
GOODWARE_ARTIFACT_DIR ?= $$HOME/.local/share/autowork/goodware/v2
GOODWARE_INVESTIGATION_ID ?=
GOODWARE_REBUILD ?= 0


# ==============================================================================
# Application data
# ==============================================================================

CLEAN_VOLUMES := postgres_data redis_data minio_data
CLEAN_PATHS := \
	var/diagnostics/runs \
	var/workspaces/editions \
	var/workspaces/subjects


# ==============================================================================
# Phony targets
# ==============================================================================

.PHONY: \
	help \
	doctor \
	setup \
	backend-sync \
	backend-lock \
	frontend-sync \
	stack-clean-stale \
	reset-backend-env \
	disk-check \
	docker-gc \
	disk-preflight \
	host-agent-up \
	host-agent-down \
	host-agent-status \
	host-agent-logs \
	up \
	down \
	dev \
	stop \
	status \
	logs \
	clean \
	clean-dev \
	up-clean \
	test \
	test-all \
	test-backend \
	preflight-supervised-first-run \
	preflight-supervised-first-run-stack \
	smoke-live \
	smoke-live-plan \
	test-frontend \
	test-frontend-e2e \
	test-integration \
	test-workflow \
	test-workflow-full \
	test-workflow-browser \
	test-workflow-browser-investigation \
	test-editorial-browser \
	test-investigation-browser \
	test-ci-scripts \
	measure-workflow \
	integration-db-up \
	integration-db-down \
	integration-db-logs \
	lint \
	lint-backend \
	lint-frontend \
	typecheck \
	typecheck-backend \
	typecheck-frontend \
	format \
	model-run-diagnostics \
	goodware-build \
	goodware-load \
	goodware-status \
	diagnostics \
	ctx \
	ctx-dense \
	ctx-lexical \
	ctx-status \
	ctx-doctor \
	ctx-benchmark


# ==============================================================================
# Help
# ==============================================================================

help: ## Affiche les commandes disponibles
	@printf '\nAutoWork\n'
	@printf '========\n\n'
	@awk 'BEGIN {FS = ":.*## "} \
		/^[a-zA-Z0-9_.-]+:.*## / { \
			printf "  \033[36m%-24s\033[0m %s\n", $$1, $$2 \
		}' $(MAKEFILE_LIST)
	@printf '\n'


# ==============================================================================
# Environment / bootstrap
# ==============================================================================

doctor: ## Vérifie les prérequis locaux
	@set -eu; \
	fail=0; \
	for command in "$(DOCKER)" "$(UV)" "$(PNPM)" node; do \
		if ! command -v "$$command" >/dev/null 2>&1; then \
			echo "ERREUR: commande introuvable: $$command" >&2; \
			fail=1; \
		fi; \
	done; \
	if [ "$$fail" -ne 0 ]; then \
		exit 1; \
	fi; \
	if ! $(COMPOSE) version >/dev/null 2>&1; then \
		echo "ERREUR: Docker Compose v2 est indisponible." >&2; \
		exit 1; \
	fi; \
	if ! $(DOCKER) info >/dev/null 2>&1; then \
		echo "ERREUR: le daemon Docker n'est pas accessible." >&2; \
		exit 1; \
	fi; \
	node_major="$$(node -p 'process.versions.node.split(".")[0]')"; \
	if [ "$$node_major" -lt 22 ]; then \
		echo "ERREUR: Node.js >= 22 requis, trouvé $$(node --version)." >&2; \
		exit 1; \
	fi; \
	pnpm_version="$$($(PNPM) --version)"; \
	pnpm_major="$$(printf '%s' "$$pnpm_version" | cut -d. -f1)"; \
	if [ "$$pnpm_major" -lt 10 ]; then \
		echo "ERREUR: pnpm >= 10 requis, trouvé $$pnpm_version." >&2; \
		exit 1; \
	fi; \
	./scripts/check-d2.sh "$(D2_BINARY)"; \
	./scripts/check-typst.sh "$(TYPST_BINARY)"; \
	echo "OK: Docker, Compose, uv, Node.js et pnpm sont disponibles."

setup: doctor backend-sync frontend-sync ## Prépare entièrement l'environnement de développement
	@echo
	@echo "Environnement AutoWork prêt."
	@echo "Tu peux lancer:"
	@echo "  make test"
	@echo "  make test-integration"
	@echo "  make up"

backend-sync: ## Synchronise exactement l'environnement Python depuis uv.lock
	cd $(BACKEND_DIR) && $(UV_SYNC)

backend-lock: ## Met volontairement à jour backend/uv.lock
	cd $(BACKEND_DIR) && $(UV_ENV) $(UV) lock

frontend-sync: ## Installe les dépendances frontend depuis pnpm-lock.yaml
	cd $(FRONTEND_DIR) && $(PNPM) install --frozen-lockfile

reset-backend-env: ## Supprime et recrée complètement backend/.venv
	rm -rf $(BACKEND_DIR)/.venv
	$(MAKE) backend-sync


# ==============================================================================
# Docker application stack
# ==============================================================================

disk-check: ## Affiche l'espace disque Docker/MinIO et bloque sous le seuil minimum
	python3 scripts/ops/disk_guard.py check \
		--docker "$(DOCKER)" \
		--compose-project "$(DISK_COMPOSE_PROJECT)"

# Garbage collection is limited to aged BuildKit cache with a keep-storage cap,
# plus dangling images. It never prunes volumes, tagged/in-use images, or all
# images/system state; MinIO data volumes remain canonical application data.
docker-gc: ## Nettoie le cache BuildKit ancien et les seules images dangling
	python3 scripts/ops/disk_guard.py gc --docker "$(DOCKER)"

disk-preflight:
	python3 scripts/ops/disk_guard.py preflight \
		--docker "$(DOCKER)" \
		--compose-project "$(DISK_COMPOSE_PROJECT)" \
		--auto-gc "$(AUTO_GC)"

# Un `up` interrompu laisse un conteneur « Created » (jamais démarré) et des
# points de terminaison réseau orphelins : Docker refuse alors de recréer le
# conteneur (« endpoint with name ... already exists in network »). On ne retire
# que les conteneurs du projet jamais démarrés, donc sans état à perdre ;
# compose les recrée. Le disconnect est best-effort : « endpoint not found »
# est le cas normal quand rien n'est orphelin.
stack-clean-stale: disk-preflight ## Retire les conteneurs jamais démarrés et leurs endpoints réseau orphelins
	@set -eu; \
	for id in $$($(STACK_COMPOSE) ps -a --status created -q); do \
		name="$$($(DOCKER) inspect --format '{{.Name}}' "$$id" | sed 's|^/||')"; \
		networks="$$($(DOCKER) inspect --format '{{range $$k, $$v := .NetworkSettings.Networks}}{{$$k}} {{end}}' "$$id")"; \
		echo "Nettoyage: conteneur jamais démarré $$name"; \
		$(DOCKER) rm "$$id" >/dev/null; \
		for net in $$networks; do \
			$(DOCKER) network disconnect -f "$$net" "$$name" >/dev/null 2>&1 || true; \
		done; \
	done

# L'agent hôte doit précéder la pile : si le répertoire socket n'existe pas,
# Docker le crée en root et l'agent refuse ensuite de démarrer.
host-agent-up: ## Démarre l'agent hôte du workspace avant la pile Docker
	scripts/host-agent.sh ensure-env
	scripts/host-agent.sh start

host-agent-down: ## Arrête l'agent hôte démarré par make up
	scripts/host-agent.sh stop

host-agent-status: ## Affiche l'état de l'agent hôte du workspace
	scripts/host-agent.sh status

host-agent-logs: ## Affiche les derniers journaux de l'agent hôte
	scripts/host-agent.sh logs

up: host-agent-up stack-clean-stale ## Démarre la stack applicative
	@echo "Stack: compose.models.yaml override = $(COMPOSE_MODELS_ACTIVE)"
	$(STACK_COMPOSE) up -d --build --wait

down: ## Arrête la stack applicative et l'agent hôte
	$(STACK_COMPOSE) down
	scripts/host-agent.sh stop

dev: disk-preflight ## Démarre la stack au premier plan
	@echo "Stack: compose.models.yaml override = $(COMPOSE_MODELS_ACTIVE)"
	$(STACK_COMPOSE) up --build

stop: down ## Alias de make down

status: ## Affiche l'état des conteneurs et de l'agent hôte
	$(STACK_COMPOSE) ps
	scripts/host-agent.sh status

logs: ## Suit les logs principaux
	$(STACK_COMPOSE) logs --tail=200 -f \
		backend \
		worker \
		job-recovery \
		frontend


# ==============================================================================
# Cleanup
# ==============================================================================

# WARNING:
# This target deliberately removes application data.
clean: ## ATTENTION: supprime les données applicatives locales
	$(UV_RUN) --project $(BACKEND_DIR) python scripts/ops/safe_local_reset.py \
		--project-name "$(COMPOSE_PROJECT)" \
		--compose-command '$(COMPOSE)' \
		$(if $(filter yes,$(CONFIRM_INITIAL_RESET)),--confirm-initial-reset,)

clean-dev: ## Supprime uniquement les environnements de dépendances locaux
	rm -rf $(BACKEND_DIR)/.venv
	rm -rf $(FRONTEND_DIR)/node_modules
	@echo "Environnements de développement effacés."

up-clean: clean up ## Réinitialise les données puis redémarre la stack


# ==============================================================================
# Tests — ordinary / fast
# ==============================================================================

# Normal tests deliberately exclude tests/integration.
#
# This has two advantages:
#   1. `make test` does not unexpectedly require PostgreSQL.
#   2. pytest does not collect integration modules just to deselect them.
#
test-backend: backend-sync ## Lance les tests backend hors intégration
	cd $(BACKEND_DIR) && \
		TYPST_BINARY="$(TEST_TYPST_BINARY)" PATH="$(TEST_PATH_PREFIX)$$PATH" $(UV_RUN) pytest \
			--ignore=tests/integration \
			-m "not integration" \
			$(PYTEST_ARGS)

preflight-supervised-first-run: ## Prévol local en lecture seule du premier run CTI supervisé
	cd $(BACKEND_DIR) && \
		UV_PYTHON_DOWNLOADS=never $(UV_RUN) --python $(PYTHON_VERSION) \
			python ../scripts/ops/supervised_first_run_preflight.py \
			$(PREFLIGHT_ARGS)

preflight-supervised-first-run-stack: ## Prévol en lecture seule depuis le worker de la stack cti-bulletin
	@test "$(COMPOSE_PROJECT)" = "cti-bulletin" || { echo "ERREUR: cette cible exige COMPOSE_PROJECT=cti-bulletin." >&2; exit 2; }
	@test "$(SUPERVISED_FIRST_RUN_DB_DISPOSABLE)" = "1" || { echo "ERREUR: attestez la base locale autorisée avec SUPERVISED_FIRST_RUN_DB_DISPOSABLE=1." >&2; exit 2; }
	$(STACK_COMPOSE) --project-name cti-bulletin exec -T \
		-e SUPERVISED_FIRST_RUN_COMPOSE_PROJECT=cti-bulletin \
		-e SUPERVISED_FIRST_RUN_DB_DISPOSABLE=1 \
		worker python /app/scripts/ops/supervised_first_run_preflight.py \
		$(PREFLIGHT_ARGS)

SMOKE_LIVE_EXEC = $(STACK_COMPOSE) --project-name cti-bulletin exec -T \
	worker python /app/scripts/ops/live_smoke.py

smoke-live-plan: ## Affiche le plan du smoke live (requêtes, données, coût) et son SHA-256; aucun appel réseau
	$(SMOKE_LIVE_EXEC) --plan-only

smoke-live: ## Smoke live Bridge + VT (proxy) + Shodan passif depuis le worker; exige SMOKE_LIVE_PLAN_SHA256 et SMOKE_LIVE_OPERATOR
	@if [ -n "$(PREFLIGHT_ARGS)" ]; then $(MAKE) preflight-supervised-first-run-stack; fi
	$(SMOKE_LIVE_EXEC) \
		$(if $(SMOKE_LIVE_PLAN_SHA256),--approve-sha256 "$(SMOKE_LIVE_PLAN_SHA256)") \
		$(if $(SMOKE_LIVE_OPERATOR),--operator "$(SMOKE_LIVE_OPERATOR)")

test-frontend: frontend-sync ## Lance les tests frontend
	cd $(FRONTEND_DIR) && $(PNPM) test --run

test-frontend-e2e: frontend-sync ## Lance les tests Playwright frontend
	cd $(FRONTEND_DIR) && $(PNPM) exec playwright test

test-workflow-browser: backend-sync frontend-sync ## Vérifie W10 au navigateur avec PostgreSQL réel jetable
	@set -eu; \
	if [ -z "$${TEST_POSTGRES_ADMIN_DSN:-}" ]; then \
		echo "ERREUR: TEST_POSTGRES_ADMIN_DSN est requis pour test-workflow-browser." >&2; \
		exit 2; \
	fi; \
	results="$(abspath $(WORKFLOW_RESULTS_DIR))/browser"; \
	api_port="$${WORKFLOW_BROWSER_API_PORT:-18765}"; \
	state="$$results/state.json"; \
	server_log="$$results/server.log"; \
	mkdir -p "$$results"; \
	rm -f -- "$$state"; \
	export WORKFLOW_BROWSER_STATE="$$state"; \
	export WORKFLOW_BROWSER_API_PORT="$$api_port"; \
	export VITE_API_PROXY_TARGET="http://127.0.0.1:$$api_port"; \
	export WORKFLOW_BROWSER_OUTPUT_DIR="$$results/playwright-results"; \
	started_at="$$(date +%s)"; \
	(cd $(BACKEND_DIR) && exec $(UV_RUN) python -m tests.workflow_emulator.browser_server) >"$$server_log" 2>&1 & \
	server_pid=$$!; \
	status=0; \
	cleanup() { \
		result=$$?; \
		stop_requested=0; \
		trap - EXIT; \
		if kill -0 "$$server_pid" 2>/dev/null; then \
			if curl --silent --fail --request POST "http://127.0.0.1:$$api_port/__workflow_browser/shutdown" >/dev/null; then \
				stop_requested=1; \
			else \
				if ! kill -TERM "$$server_pid"; then \
					echo "ERREUR: impossible d'arrêter le serveur W10." >&2; \
					if [ "$$result" -eq 0 ]; then result=1; fi; \
				else \
					stop_requested=1; \
				fi; \
			fi; \
		fi; \
		if wait "$$server_pid"; then :; else \
			server_status=$$?; \
			if [ "$$result" -eq 0 ] && [ "$$stop_requested" -eq 0 ]; then result=$$server_status; fi; \
		fi; \
		exit "$$result"; \
	}; \
	trap cleanup EXIT; \
	trap 'exit 130' INT; \
	trap 'exit 143' TERM; \
	ready=0; \
	attempt=0; \
	while [ "$$attempt" -lt 90 ]; do \
		if curl --silent --fail "http://127.0.0.1:$$api_port/api/health" >/dev/null; then ready=1; break; fi; \
		if ! kill -0 "$$server_pid" 2>/dev/null; then break; fi; \
		sleep 1; \
		attempt=$$((attempt + 1)); \
	done; \
	if [ "$$ready" -ne 1 ]; then \
		echo "ERREUR: serveur W10 indisponible sur le port $$api_port; journal:" >&2; \
		sed -n '1,240p' "$$server_log" >&2; \
		exit 1; \
	fi; \
	if (cd $(FRONTEND_DIR) && $(PNPM) exec playwright test -c playwright.real.config.ts e2e-real/exclusion-real-backend.spec.ts); then :; else status=$$?; fi; \
	if [ "$$status" -eq 0 ]; then \
		if (cd $(BACKEND_DIR) && $(UV_RUN) python -m tests.workflow_emulator.browser_verify); then :; else status=$$?; fi; \
	fi; \
	finished_at="$$(date +%s)"; \
	echo "W10-browser-exclusion / elapsed_seconds=$$((finished_at - started_at))"; \
	exit "$$status"

test-workflow-browser-investigation: backend-sync frontend-sync ## Vérifie J2 enquête/avis/repin/PDF au navigateur réel
	@set -eu; \
	if [ -z "$${TEST_POSTGRES_ADMIN_DSN:-}" ]; then \
		echo "ERREUR: TEST_POSTGRES_ADMIN_DSN est requis pour test-workflow-browser-investigation." >&2; \
		exit 2; \
	fi; \
	results="$(abspath $(WORKFLOW_RESULTS_DIR))/browser-investigation"; \
	api_port="$${WORKFLOW_BROWSER_INVESTIGATION_API_PORT:-18766}"; \
	state="$$results/state.json"; \
	server_log="$$results/server.log"; \
	mkdir -p "$$results"; \
	rm -f -- "$$state"; \
	export WORKFLOW_BROWSER_STATE="$$state"; \
	export WORKFLOW_BROWSER_API_PORT="$$api_port"; \
	export VITE_API_PROXY_TARGET="http://127.0.0.1:$$api_port"; \
	export WORKFLOW_BROWSER_OUTPUT_DIR="$$results/playwright-results"; \
	started_at="$$(date +%s)"; \
	(cd $(BACKEND_DIR) && exec $(UV_RUN) python -m tests.workflow_emulator.investigation_browser_server) >"$$server_log" 2>&1 & \
	server_pid=$$!; \
	status=0; \
	cleanup() { \
		result=$$?; \
		stop_requested=0; \
		trap - EXIT; \
		if kill -0 "$$server_pid" 2>/dev/null; then \
			if curl --silent --fail --request POST "http://127.0.0.1:$$api_port/__workflow_browser/shutdown" >/dev/null; then \
				stop_requested=1; \
			else \
				if ! kill -TERM "$$server_pid"; then \
					echo "ERREUR: impossible d'arrêter le serveur J2-browser-investigation." >&2; \
					if [ "$$result" -eq 0 ]; then result=1; fi; \
				else \
					stop_requested=1; \
				fi; \
			fi; \
		fi; \
		if wait "$$server_pid"; then :; else \
			server_status=$$?; \
			if [ "$$result" -eq 0 ] && [ "$$stop_requested" -eq 0 ]; then result=$$server_status; fi; \
		fi; \
		exit "$$result"; \
	}; \
	trap cleanup EXIT; \
	trap 'exit 130' INT; \
	trap 'exit 143' TERM; \
	ready=0; \
	attempt=0; \
	while [ "$$attempt" -lt 180 ]; do \
		if curl --silent --fail "http://127.0.0.1:$$api_port/api/health" >/dev/null; then ready=1; break; fi; \
		if ! kill -0 "$$server_pid" 2>/dev/null; then break; fi; \
		sleep 1; \
		attempt=$$((attempt + 1)); \
	done; \
	if [ "$$ready" -ne 1 ]; then \
		echo "ERREUR: serveur J2 indisponible sur le port $$api_port; journal:" >&2; \
		sed -n '1,260p' "$$server_log" >&2; \
		exit 1; \
	fi; \
	if (cd $(FRONTEND_DIR) && $(PNPM) exec playwright test -c playwright.real.config.ts investigation-opinion-repin.spec.ts); then :; else status=$$?; fi; \
	if [ "$$status" -eq 0 ]; then \
		if (cd $(BACKEND_DIR) && $(UV_RUN) python -m tests.workflow_emulator.browser_verify); then :; else status=$$?; fi; \
	fi; \
	finished_at="$$(date +%s)"; \
	echo "J2-browser-investigation / elapsed_seconds=$$((finished_at - started_at))"; \
	exit "$$status"

test-editorial-browser: backend-sync frontend-sync ## Vérifie l'atelier éditorial au navigateur avec PostgreSQL réel et provider factice
	@set -eu; \
	owned_postgres=0; \
	cleanup_postgres() { \
		if [ "$$owned_postgres" -eq 1 ]; then \
			$(COMPOSE) \
				--profile integration-test \
				rm -sf postgres-test \
				>/dev/null 2>&1 || true; \
		fi; \
	}; \
	if [ -z "$${TEST_POSTGRES_ADMIN_DSN:-}" ]; then \
		running_id="$$( \
			$(COMPOSE) \
				--profile integration-test \
				ps --status running -q postgres-test \
				2>/dev/null || true \
		)"; \
		if [ -z "$$running_id" ]; then \
			owned_postgres=1; \
		fi; \
		$(COMPOSE) \
			--profile integration-test \
			up -d --wait postgres-test; \
		export TEST_POSTGRES_ADMIN_DSN="postgresql+asyncpg://postgres:postgres@127.0.0.1:$${TEST_POSTGRES_PORT}/postgres"; \
		echo "Editorial browser: PostgreSQL d'intégration jetable sur le port $${TEST_POSTGRES_PORT}."; \
	fi; \
	results="$(abspath $(WORKFLOW_RESULTS_DIR))/browser-editorial"; \
	api_port="$${EDITORIAL_BROWSER_API_PORT:-18767}"; \
	state="$$results/state.json"; \
	server_log="$$results/server.log"; \
	mkdir -p "$$results"; \
	rm -f -- "$$state"; \
	export EDITORIAL_REAL_LITE_ATTESTED_FAKE_PROVIDER=1; \
	export EDITORIAL_PLAYWRIGHT_MODE=real-backend-lite; \
	export WORKFLOW_BROWSER_STATE="$$state"; \
	export WORKFLOW_BROWSER_API_PORT="$$api_port"; \
	export VITE_API_PROXY_TARGET="http://127.0.0.1:$$api_port"; \
	export WORKFLOW_BROWSER_OUTPUT_DIR="$$results/playwright-results"; \
	export PATH="$(TEST_PATH_PREFIX)$$PATH"; \
	export TYPST_BINARY="$(TYPST_BINARY)"; \
	started_at="$$(date +%s)"; \
	(cd $(BACKEND_DIR) && exec $(UV_RUN) python -m tests.workflow_emulator.editorial_browser_server) >"$$server_log" 2>&1 & \
	server_pid=$$!; \
	status=0; \
	cleanup() { \
		result=$$?; \
		stop_requested=0; \
		trap - EXIT; \
		if kill -0 "$$server_pid" 2>/dev/null; then \
			if curl --silent --fail --request POST "http://127.0.0.1:$$api_port/__editorial_browser/shutdown" >/dev/null; then \
				stop_requested=1; \
			else \
				if ! kill -TERM "$$server_pid"; then \
					echo "ERREUR: impossible d'arrêter le serveur éditorial." >&2; \
					if [ "$$result" -eq 0 ]; then result=1; fi; \
				else \
					stop_requested=1; \
				fi; \
			fi; \
		fi; \
		if wait "$$server_pid"; then :; else \
			server_status=$$?; \
			if [ "$$result" -eq 0 ] && [ "$$stop_requested" -eq 0 ]; then result=$$server_status; fi; \
		fi; \
		cleanup_postgres; \
		exit "$$result"; \
	}; \
	trap cleanup EXIT; \
	trap 'exit 130' INT; \
	trap 'exit 143' TERM; \
	ready=0; \
	attempt=0; \
	while [ "$$attempt" -lt 180 ]; do \
		if curl --silent --fail "http://127.0.0.1:$$api_port/api/health" >/dev/null; then ready=1; break; fi; \
		if ! kill -0 "$$server_pid" 2>/dev/null; then break; fi; \
		sleep 1; \
		attempt=$$((attempt + 1)); \
	done; \
	if [ "$$ready" -ne 1 ]; then \
		echo "ERREUR: serveur éditorial indisponible sur le port $$api_port; journal:" >&2; \
		sed -n '1,260p' "$$server_log" >&2; \
		exit 1; \
	fi; \
	if (cd $(FRONTEND_DIR) && $(PNPM) exec playwright test --config playwright.editorial.config.ts); then :; else status=$$?; fi; \
	finished_at="$$(date +%s)"; \
	echo "M23-editorial-browser / elapsed_seconds=$$((finished_at - started_at))"; \
	exit "$$status"

test-investigation-browser: backend-sync frontend-sync ## Parcours navigateur M24 réel (étapes 1-24) avec PostgreSQL jetable et fournisseurs factices
	@set -eu; \
	owned_postgres=0; \
	cleanup_postgres() { \
		if [ "$$owned_postgres" -eq 1 ]; then \
			$(COMPOSE) \
				--profile integration-test \
				rm -sf postgres-test \
				>/dev/null 2>&1 || true; \
		fi; \
	}; \
	if [ -z "$${TEST_POSTGRES_ADMIN_DSN:-}" ]; then \
		running_id="$$( \
			$(COMPOSE) \
				--profile integration-test \
				ps --status running -q postgres-test \
				2>/dev/null || true \
		)"; \
		if [ -z "$$running_id" ]; then \
			owned_postgres=1; \
		fi; \
		$(COMPOSE) \
			--profile integration-test \
			up -d --wait postgres-test; \
		export TEST_POSTGRES_ADMIN_DSN="postgresql+asyncpg://postgres:postgres@127.0.0.1:$${TEST_POSTGRES_PORT}/postgres"; \
		echo "M24 workshop browser: PostgreSQL d'intégration jetable sur le port $${TEST_POSTGRES_PORT}."; \
	fi; \
	results="$(abspath $(WORKFLOW_RESULTS_DIR))/browser-m24-workshop"; \
	api_port="$${INVESTIGATION_BROWSER_API_PORT:-18768}"; \
	operator_token="$${M24_BROWSER_OPERATOR_TOKEN:-m24-browser-operator-token-0123456789abcdef}"; \
	state="$$results/state.json"; \
	server_log="$$results/server.log"; \
	mkdir -p "$$results"; \
	rm -f -- "$$state"; \
	export M24_REAL_LITE_ATTESTED_FAKE_PROVIDER=1; \
	export WORKFLOW_BROWSER_STATE="$$state"; \
	export WORKFLOW_BROWSER_API_PORT="$$api_port"; \
	export OPERATOR_API_TOKEN="$$operator_token"; \
	export VITE_API_PROXY_TARGET="http://127.0.0.1:$$api_port"; \
	export WORKFLOW_BROWSER_OUTPUT_DIR="$$results/playwright-results"; \
	export CHOKIDAR_USEPOLLING=1; \
	export PATH="$(TEST_PATH_PREFIX)$$PATH"; \
	export TYPST_BINARY="$(TYPST_BINARY)"; \
	if ! (cd $(BACKEND_DIR) && $(UV_RUN) python -m pytest tests/workflow_emulator/test_m24_browser_server.py -q --tb=short); then \
		cleanup_postgres; \
		exit 1; \
	fi; \
	started_at="$$(date +%s)"; \
	(cd $(BACKEND_DIR) && exec $(UV_RUN) python -m tests.workflow_emulator.m24_browser_server) >"$$server_log" 2>&1 & \
	server_pid=$$!; \
	status=0; \
	cleanup() { \
		result=$$?; \
		stop_requested=0; \
		trap - EXIT; \
		if kill -0 "$$server_pid" 2>/dev/null; then \
			if curl --silent --fail --request POST "http://127.0.0.1:$$api_port/__m24_browser/shutdown" >/dev/null; then \
				stop_requested=1; \
			else \
				if ! kill -TERM "$$server_pid"; then \
					echo "ERREUR: impossible d'arrêter le serveur M24 navigateur." >&2; \
					if [ "$$result" -eq 0 ]; then result=1; fi; \
				else \
					stop_requested=1; \
				fi; \
			fi; \
		fi; \
		if wait "$$server_pid"; then :; else \
			server_status=$$?; \
			if [ "$$result" -eq 0 ] && [ "$$stop_requested" -eq 0 ]; then result=$$server_status; fi; \
		fi; \
		if grep -R -F -q -- "$$operator_token" "$$results" 2>/dev/null; then \
			echo "ERREUR: le jeton opérateur synthétique a fui dans $$results." >&2; \
			if [ "$$result" -eq 0 ]; then result=1; fi; \
		fi; \
		cleanup_postgres; \
		exit "$$result"; \
	}; \
	trap cleanup EXIT; \
	trap 'exit 130' INT; \
	trap 'exit 143' TERM; \
	ready=0; \
	attempt=0; \
	while [ "$$attempt" -lt 180 ]; do \
		if curl --silent --fail "http://127.0.0.1:$$api_port/api/health/live" >/dev/null; then ready=1; break; fi; \
		if ! kill -0 "$$server_pid" 2>/dev/null; then break; fi; \
		sleep 1; \
		attempt=$$((attempt + 1)); \
	done; \
	if [ "$$ready" -ne 1 ]; then \
		echo "ERREUR: serveur M24 navigateur indisponible sur le port $$api_port; journal:" >&2; \
		sed -n '1,260p' "$$server_log" >&2; \
		exit 1; \
	fi; \
	attempt=0; \
	while [ ! -s "$$state" ] && [ "$$attempt" -lt 60 ]; do \
		if ! kill -0 "$$server_pid" 2>/dev/null; then break; fi; \
		sleep 1; \
		attempt=$$((attempt + 1)); \
	done; \
	if [ ! -s "$$state" ]; then \
		echo "ERREUR: le serveur M24 n'a pas écrit son fichier d'état $$state; journal:" >&2; \
		sed -n '1,260p' "$$server_log" >&2; \
		exit 1; \
	fi; \
	if (cd $(FRONTEND_DIR) && $(PNPM) exec playwright test --config playwright.investigation.config.ts); then :; else status=$$?; fi; \
	finished_at="$$(date +%s)"; \
	echo "M24.1-investigation-browser / elapsed_seconds=$$((finished_at - started_at))"; \
	exit "$$status"

test: test-backend test-frontend ## Lance les tests rapides backend + frontend


# ==============================================================================
# PostgreSQL integration test service
# ==============================================================================

integration-db-up: ## Démarre PostgreSQL réservé aux tests d'intégration
	$(COMPOSE) \
		--profile integration-test \
		up -d --wait postgres-test

test-migrations-compose: backend-sync ## Valide les migrations Alembic dans Compose sur un PostgreSQL tmpfs jetable
	./scripts/dev/compose_migration_check.sh

integration-db-down: ## Supprime PostgreSQL réservé aux tests d'intégration
	$(COMPOSE) \
		--profile integration-test \
		rm -sf postgres-test

integration-db-logs: ## Affiche les logs PostgreSQL d'intégration
	$(COMPOSE) \
		--profile integration-test \
		logs --tail=200 -f postgres-test


# ==============================================================================
# Integration tests
# ==============================================================================

test-integration: backend-sync ## Lance uniquement les tests PostgreSQL d'intégration
	@set -eu; \
	owned_postgres=0; \
	cleanup() { \
		if [ "$$owned_postgres" -eq 1 ]; then \
			$(COMPOSE) \
				--profile integration-test \
				rm -sf postgres-test \
				>/dev/null 2>&1 || true; \
		fi; \
	}; \
	trap cleanup EXIT INT TERM; \
	\
	if [ -n "$${TEST_POSTGRES_ADMIN_DSN:-}" ]; then \
		test_dsn="$$TEST_POSTGRES_ADMIN_DSN"; \
		echo "Integration DB: DSN externe fourni."; \
	else \
		running_id="$$( \
			$(COMPOSE) \
				--profile integration-test \
				ps --status running -q postgres-test \
				2>/dev/null || true \
		)"; \
		\
		if [ -z "$$running_id" ]; then \
			owned_postgres=1; \
		fi; \
		\
		$(COMPOSE) \
			--profile integration-test \
			up -d --wait postgres-test; \
		\
		test_dsn="postgresql+asyncpg://postgres:postgres@127.0.0.1:$${TEST_POSTGRES_PORT}/postgres"; \
	fi; \
	\
	echo "Integration tests: $(INTEGRATION_TEST_PATH)"; \
	cd $(BACKEND_DIR); \
	TEST_POSTGRES_ADMIN_DSN="$$test_dsn" \
		$(UV_RUN) $(WORKFLOW_PYTEST_TIME_CMD) pytest \
			-m integration \
			$(INTEGRATION_TEST_PATH) \
			$(INTEGRATION_PYTEST_ARGS)

test-workflow: ## Émule les scénarios workflow_fast et vérifie JUnit + traces
	@set -u; \
	results="$(abspath $(WORKFLOW_RESULTS_DIR))/fast"; \
	rm -rf -- "$$results"; \
	mkdir -p "$$results/traces"; \
	if WORKFLOW_EMULATOR_REQUIRED=1 \
		WORKFLOW_TRACE_DIR="$$results/traces" \
		WORKFLOW_PYTEST_TIME_CMD="$(WORKFLOW_PYTEST_TIME_CMD)" \
		$(MAKE) test-integration \
			INTEGRATION_TEST_PATH=tests/workflow_emulator \
			INTEGRATION_PYTEST_ARGS="-m workflow_fast --durations=0 -o xfail_strict=true --junitxml=$$results/junit.xml"; then \
		pytest_status=0; \
	else \
		pytest_status=$$?; \
	fi; \
	if cd backend && $(UV_ENV) $(UV) run --no-sync --python $(PYTHON_VERSION) -- python -I \
		../scripts/ci/check_workflow_results.py \
			--junitxml "$$results/junit.xml" \
			--expression "workflow_fast" \
			--min-count "$(WORKFLOW_FAST_MIN)" \
			--uv "$(UV)"; then \
		guard_status=0; \
	else \
		guard_status=$$?; \
	fi; \
	if [ "$$pytest_status" -ne 0 ]; then exit "$$pytest_status"; fi; \
	exit "$$guard_status"

test-workflow-full: ## Émule workflow_fast + workflow_full et vérifie JUnit + traces
	@set -u; \
	results="$(abspath $(WORKFLOW_RESULTS_DIR))/full"; \
	rm -rf -- "$$results"; \
	mkdir -p "$$results/traces"; \
	if WORKFLOW_EMULATOR_REQUIRED=1 \
		WORKFLOW_TRACE_DIR="$$results/traces" \
		WORKFLOW_PYTEST_TIME_CMD="$(WORKFLOW_PYTEST_TIME_CMD)" \
		$(MAKE) test-integration \
			INTEGRATION_TEST_PATH=tests/workflow_emulator \
			INTEGRATION_PYTEST_ARGS="-m 'workflow_fast or workflow_full' --durations=0 -o xfail_strict=true --junitxml=$$results/junit.xml"; then \
		pytest_status=0; \
	else \
		pytest_status=$$?; \
	fi; \
	if cd backend && $(UV_ENV) $(UV) run --no-sync --python $(PYTHON_VERSION) -- python -I \
		../scripts/ci/check_workflow_results.py \
			--junitxml "$$results/junit.xml" \
			--expression "workflow_fast or workflow_full" \
			--min-count "$(WORKFLOW_FULL_MIN)" \
			--uv "$(UV)"; then \
		guard_status=0; \
	else \
		guard_status=$$?; \
	fi; \
	if [ "$$pytest_status" -ne 0 ]; then exit "$$pytest_status"; fi; \
	exit "$$guard_status"

test-ci-scripts: ## Teste sans base les scripts de garde CI
	bash -n scripts/dev/compose_migration_check.sh
	@if command -v shellcheck >/dev/null 2>&1; then shellcheck scripts/dev/compose_migration_check.sh; else echo "shellcheck unavailable; bash syntax check completed"; fi
	cd backend && $(UV_ENV) $(UV) run --no-sync --python $(PYTHON_VERSION) -- python -I \
		../scripts/ci/test_check_workflow_results.py
	cd backend && $(UV_ENV) $(UV) run --no-sync --python $(PYTHON_VERSION) -- python -I -m pytest \
		../scripts/ops/test_disk_guard.py -q --tb=short

measure-workflow: ## Mesure trois exécutions de chaque profil workflow
	./scripts/ci/measure_workflow_profiles.sh

test-all: test test-integration ## Lance tests rapides puis tests d'intégration


# ==============================================================================
# Lint
# ==============================================================================

lint-backend: backend-sync ## Ruff backend + vérification du format
	cd $(BACKEND_DIR) && $(UV_RUN) ruff check .
	cd $(BACKEND_DIR) && $(UV_RUN) ruff format --check .

lint-frontend: frontend-sync ## ESLint frontend
	cd $(FRONTEND_DIR) && $(PNPM) lint

lint: lint-backend lint-frontend ## Lance tous les linters


# ==============================================================================
# Type checking
# ==============================================================================

typecheck-backend: backend-sync ## mypy backend
	cd $(BACKEND_DIR) && $(UV_RUN) mypy src tests

typecheck-frontend: frontend-sync ## TypeScript typecheck frontend
	cd $(FRONTEND_DIR) && $(PNPM) typecheck

typecheck: typecheck-backend typecheck-frontend ## Lance tous les typechecks


# ==============================================================================
# Formatting
# ==============================================================================

format: backend-sync frontend-sync ## Formate automatiquement backend + frontend
	cd $(BACKEND_DIR) && $(UV_RUN) ruff format .
	cd $(BACKEND_DIR) && $(UV_RUN) ruff check --fix .
	cd $(FRONTEND_DIR) && $(PNPM) format


# ==============================================================================
# Diagnostics
# ==============================================================================

model-run-diagnostics: ## Diagnostic d'un model run: RUN_ID=<uuid>
	@test -n "$(RUN_ID)" || ( \
		echo "Usage: make model-run-diagnostics RUN_ID=<uuid>" >&2; \
		exit 2 \
	)
	$(STACK_COMPOSE) exec -T backend \
		python -m cti_app.model_run_diagnostics "$(RUN_ID)"

goodware-build: ## Construit ou vérifie l'index goodware v2 hors dépôt
	@set -eu; \
	source_dir="$(GOODWARE_SOURCE_DIR)"; \
	artifact_dir="$(GOODWARE_ARTIFACT_DIR)"; \
	if [ "$(GOODWARE_REBUILD)" = "1" ]; then \
		python3 scripts/import_goodware.py build-index "$$source_dir" "$$artifact_dir" --overwrite; \
	elif [ -f "$$artifact_dir/manifest.json" ]; then \
		python3 scripts/import_goodware.py verify-index "$$artifact_dir" --source-dir "$$source_dir"; \
	else \
		python3 scripts/import_goodware.py build-index "$$source_dir" "$$artifact_dir"; \
	fi

goodware-load: goodware-build ## Importe via GoodwareService et prépare le cache local
	cd $(BACKEND_DIR) && PYTHONPATH=src $(UV_RUN) python ../scripts/goodware_admin.py load --artifact-dir "$(GOODWARE_ARTIFACT_DIR)" --source-dir "$(GOODWARE_SOURCE_DIR)" $(if $(GOODWARE_INVESTIGATION_ID),--investigation-id "$(GOODWARE_INVESTIGATION_ID)")

goodware-status: ## Affiche les baselines goodware sans modifier l'état
	cd $(BACKEND_DIR) && PYTHONPATH=src $(UV_RUN) python ../scripts/goodware_admin.py status

# Timeline of var/diagnostics/events.jsonl.
#
# Examples:
#   make diagnostics ARGS="--failures -v"
#   make diagnostics ARGS="merge. -n 100"
#
diagnostics: ## Explore les événements de diagnostic
	@python3 scripts/diagnostics.py $(ARGS)


# ==============================================================================
# Context tooling
# ==============================================================================

ctx: ctx-dense ## Construit le contexte dense

ctx-dense: ## Construit explicitement l'index dense
	$(UV) run scripts/ctx/ctx.py build

ctx-lexical: ## Construit uniquement l'index lexical
	python3 scripts/ctx/ctx.py build --lexical-only

ctx-status: ## Affiche l'état de l'index de contexte
	python3 scripts/ctx/ctx.py status

ctx-doctor: ## Diagnostique l'index de contexte
	python3 scripts/ctx/ctx.py doctor

ctx-benchmark: ctx-lexical ## Lance le benchmark lexical R67
	env \
		-u BASE_URL \
		-u EMBEDDING_API_KEY \
		python3 scripts/ctx/benchmark.py --lexical-only
