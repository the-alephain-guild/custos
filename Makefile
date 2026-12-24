# custos Makefile
#
# Standalone open-source repository entrypoint. Standardized validation targets
# keep shell execution deterministic and avoid permission drift from ad-hoc commands.

.PHONY: check-contract-disclosure test-publisher help install install-nt install-lts fmt fmt-check lint check toolkit-typecheck test test-baseline test-nt test-docker test-docker-existing verify verify-base-clean verify-nt verify-runtime verify-runtime-existing verify-local-v030 verify-nats-revocation verify-authenticated-runtime-projection verify-runner-fact-publication verify-runner-fact-publication-network clean strategy-contract-assets check-strategy-contract-assets dist sign docker-build docker-build-local-v030 docker-sign verify-release release check-commit-hook commit-hook-dry-run

# Default target: help
.DEFAULT_GOAL := help

help:  ## List all targets and descriptions
	@awk 'BEGIN {FS = ":.*?## "} /^[a-zA-Z_-]+:.*?## / {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

install:  ## Install dependencies (dev extra) — uv sync --extra dev
	uv sync --package custos-runner --extra dev

install-nt:  ## Install dependencies + NT runtime (requires Python 3.12+) — uv sync --extra dev --extra nautilus
	uv sync --python 3.12 --package custos-runner --extra dev --extra nautilus

install-lts:  ## Install release-engineering LTS toolchain (sigstore + pytest-docker)
	uv sync --extra dev --extra lts

fmt:  ## Format source files (ruff format writes changes)
	uv run --package custos-runner ruff format src/ tests/ scripts/ packages/ acceptance/

fmt-check:  ## Check formatting (ruff format --check, no file changes)
	uv run --package custos-runner ruff format --check src/ tests/ scripts/ packages/ acceptance/

lint:  ## Lint check (ruff check)
	uv run --package custos-runner ruff check src/ tests/ scripts/ packages/ acceptance/

toolkit-typecheck:  ## Whole-package strict typing plus versioned T4 -> T4b evidence
	uv run --package custos-runner --extra dev mypy --config-file packages/custos-strategy-toolkit/pyproject.toml packages/custos-strategy-toolkit/src/custos_toolkit
	uv run --package custos-runner --extra dev --extra nautilus mypy --config-file packages/custos-strategy-toolkit-nautilus/pyproject.toml packages/custos-strategy-toolkit-nautilus/src/custos_toolkit_nautilus
	uv run --package custos-runner --extra dev --extra nautilus python scripts/check-toolkit-typing-closure.py

check: fmt-check lint  ## Combined formatting check and lint

check-commit-hook:  ## Run the repository pre-commit hook directly (dry, no commit created)
	.git/hooks/pre-commit

commit-hook-dry-run:  ## Validate the pre-commit hook path in a dry way (no real commit, always zero exit on success)
	@echo "Running pre-commit hook in dry mode..."
	make check-commit-hook

test:  ## Run full pytest (base profile; NT tests importorskip; includes known-failing wire_shapes)
	uv run pytest tests/

verify-nats-revocation:  ## Run opt-in real NATS User-JWT resolver revocation gate
	CUSTOS_RUN_REAL_NATS_REVOCATION=1 uv run pytest tests/integration/test_nats_revocation.py -v

verify-authenticated-runtime-projection:  ## Full service-issued authority, artifact, daemon and projection acceptance
	@test -n "$(CRUCIBLE_REPO)" || { echo "CRUCIBLE_REPO is required" >&2; exit 2; }
	CUSTOS_DAEMON_REPO="$(CURDIR)" $(MAKE) -C "$(CRUCIBLE_REPO)" verify-runner-transport-service-process

.PHONY: verify-refusal-stop-jetstream
verify-refusal-stop-jetstream:  ## Exercise real command lease renewal, lost ACK and pending stop recovery
	CUSTOS_RUN_REAL_REFUSAL_STOP=1 uv run --no-sync python -m pytest -v tests/integration/test_refusal_stop_jetstream.py

verify-runner-fact-publication:  ## Run opt-in real JetStream RunnerFact outbox/PubAck gate
	CUSTOS_RUN_REAL_RUNNER_FACT_PUBLICATION=1 uv run pytest tests/integration/test_runner_fact_publication.py -v

verify-runner-fact-publication-network:  ## Run RunnerFact PubAck gate inside an isolated Docker network
	uv run --no-sync python scripts/verify_runner_fact_publication_docker_network.py

.PHONY: verify-runtime-acceptance
verify-runtime-acceptance:  ## Run the acceptance matrix against a local image (IMAGE=...), with throwaway fixtures
	@test -n "$(IMAGE)" || { echo "IMAGE is required" >&2; exit 2; }
	CUSTOS_ACCEPTANCE_IMAGE="$(IMAGE)" uv run --no-sync python -m pytest -v tests/integration/test_runtime_acceptance.py

test-baseline:  ## Run the standalone green baseline
	# Base gate does not hard-require NT: if nautilus is missing, NT host tests are skipped by pytest.importorskip.
	uv run pytest tests/

test-nt:  ## Run NT gate (requires py3.12+): run NT host tests under --extra nautilus
	# Preflight hard gate: if NT is still unavailable in nautilus (py<3.12 or install failure), NT host tests are silently skipped by pytest.importorskip and verify-nt could appear green.
	# Validate NT importability first; fail early if missing.
	@uv run --extra nautilus python -c "import nautilus_trader; assert nautilus_trader.__version__" \
		|| (echo "❌ nautilus_trader is not installed with nautilus extra (requires Python 3.12+); NT gate cannot run"; exit 1)
	uv run --extra nautilus pytest tests/

check-public-surface:  ## Refuse tracked private working notes (runs first in verify)
	python3 scripts/check-public-surface.py --self-test
	python3 scripts/check-public-surface.py

check-contract-disclosure:  ## Refuse internal vocabulary in the text of published contract files
	python3 scripts/check-contract-disclosure.py --self-test
	python3 scripts/check-contract-disclosure.py

# The strategy release publisher is its own project with its own lock: it signs with a
# sigstore release the runner's verifier pin does not accept.
test-publisher:  ## Run the strategy release publisher's lint and tests in its own environment
	cd packages/custos-strategy-publisher && uv run --frozen ruff check src tests && \
	  uv run --frozen ruff format --check src tests && uv run --frozen pytest -q

verify: check-public-surface check-contract-disclosure check test-baseline test-publisher  ## Base release gate: public surface + contract disclosure + check + green test-baseline + publisher
	@echo "✅ make verify passed"

verify-base-clean:  ## Clean dev-only sync followed by the base release gate
	uv sync --package custos-runner --extra dev
	$(MAKE) verify

verify-nt: check test-nt test-publisher  ## NT release gate (requires py3.12+): check + green test-nt + publisher
	@echo "✅ make verify-nt passed"

clean:  ## Remove pycache / pytest cache / ruff cache
	find . -type d -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true
	rm -rf .pytest_cache .ruff_cache .mypy_cache

# --- Release engineering -----------------------------------------------------
# `make dist` produces the signed-artifact input; `docker-build` consumes it.
# `verify-release` is the post-publish smoke gate for the image on GHCR.

LOCAL_IMAGE ?= custos-runner:v0.8.0
SOURCE_REVISION := $(shell git rev-parse HEAD)

# NautilusTrader resolves from released, platform-specific wheel URLs. uv.lock
# binds each asset digest, so the runtime export can include it in the same
# `pip --require-hashes` contract as every other third-party dependency.
RUNTIME_LOCK_EXPORT := uv export --frozen --no-dev --extra nautilus --no-emit-workspace --no-header --format requirements-txt

runtime-lock:  ## Export the sole hash-pinned production dependency set from uv.lock
	mkdir -p docker
	$(RUNTIME_LOCK_EXPORT) --output-file docker/runtime-requirements.lock

check-runtime-lock:  ## Fail when the committed production dependency set drifts from uv.lock
	@tmp="$$(mktemp)"; \
	trap 'rm -f "$$tmp"' EXIT; \
	$(RUNTIME_LOCK_EXPORT) --output-file "$$tmp"; \
	diff -u docker/runtime-requirements.lock "$$tmp"

dist: check-runtime-lock  ## Build the runner sdist and all three exact runtime wheels
	rm -rf dist/
	uv build --out-dir dist
	uv build --package custos-strategy-toolkit --wheel --out-dir dist
	uv build --package custos-strategy-toolkit-nautilus --wheel --out-dir dist

# A release image carries the authorized toolkit rc, not the checkout's toolkit: the
# runner is built from HEAD with its toolkit pins rewritten to the rc, the two toolkit
# wheels are pulled from the registry by the rc's receipt, and toolkit-authority.json
# records what the image build must find. Needs TOOLKIT_REGISTRY_ACTOR/TOKEN.
.PHONY: dist-release
dist-release: check-runtime-lock  ## Build the release inputs: runner from HEAD, toolkit as the authorized rc
	rm -rf dist/
	uv run python scripts/release_dist.py --out dist

sign:  ## Sign every wheel under dist/ with sigstore keyless (requires OIDC; runs in CI)
	bash .github/workflows/scripts/sign-wheel.sh

docker-build: dist  ## Build custos-runner:test image from the local dist/*.whl wheel
	docker build \
		--build-arg SOURCE_REVISION=$(SOURCE_REVISION) \
		--label org.opencontainers.image.revision=$(SOURCE_REVISION) \
		--tag custos-runner:test \
		.

docker-build-local-v030: dist  ## Build the local consumer image with source provenance
	@dirty="$$(git status --porcelain --untracked-files=normal)"; \
		if [ -n "$$dirty" ]; then \
			echo "local consumer image requires a clean worktree:" >&2; \
			echo "$$dirty" >&2; \
			exit 1; \
		fi
	@if [ -n "$(LOCAL_NAUTILUS_WHEEL)" ]; then \
		test -n "$(LOCAL_NAUTILUS_WHEEL_SHA256)" && test -n "$(LOCAL_NAUTILUS_REVISION)" || \
			{ echo "local engine requires a wheel digest and source revision" >&2; exit 1; }; \
		cp "$(LOCAL_NAUTILUS_WHEEL)" dist/; \
	fi
	docker build \
		--build-arg SOURCE_REVISION=$(SOURCE_REVISION) \
		--build-arg LOCAL_NAUTILUS_WHEEL=$(notdir $(LOCAL_NAUTILUS_WHEEL)) \
		--build-arg LOCAL_NAUTILUS_WHEEL_SHA256=$(LOCAL_NAUTILUS_WHEEL_SHA256) \
		--build-arg LOCAL_NAUTILUS_REVISION=$(LOCAL_NAUTILUS_REVISION) \
		--label org.opencontainers.image.revision=$(SOURCE_REVISION) \
		--tag $(LOCAL_IMAGE) \
		.

docker-sign:  ## Sign the built docker image with cosign keyless (requires OIDC; runs in CI)
	@echo "docker-sign is exercised by the CI release workflow (needs GHCR + OIDC)." >&2
	@echo "Run cosign manually only for out-of-band re-signing." >&2

test-docker-existing:  ## Run runtime contracts against CUSTOS_TEST_IMAGE (default custos-runner:test)
	uv run --extra dev pytest -m docker tests/test_docker_non_root.py tests/test_docker_entrypoint_help.py tests/test_docker_image_size.py tests/test_docker_runtime_contract.py -v

test-docker: docker-build  ## Build local image, then run complete runtime contracts
	CUSTOS_EXPECT_TOOLKIT_IDENTITY=0 $(MAKE) test-docker-existing

# The release image path: build from release inputs (the authorized rc, see
# dist-release), then run the same runtime contracts plus the toolkit identity
# checks. test-docker above keeps checking the source-built image, which must
# carry no identity. Neither pushes or tags anything for publication.
RELEASE_LOCAL_IMAGE ?= custos-runner:release-local

.PHONY: docker-build-release-local
docker-build-release-local: dist-release  ## Build a local image from release inputs (toolkit = authorized rc)
	docker build \
		--build-arg SOURCE_REVISION=$(SOURCE_REVISION) \
		--build-arg CUSTOS_RELEASE_BUILD=1 \
		--label org.opencontainers.image.revision=$(SOURCE_REVISION) \
		--tag $(RELEASE_LOCAL_IMAGE) \
		.

.PHONY: test-docker-release
test-docker-release: docker-build-release-local  ## Build the release-input image, then run runtime and toolkit identity contracts
	CUSTOS_TEST_IMAGE=$(RELEASE_LOCAL_IMAGE) CUSTOS_EXPECT_TOOLKIT_IDENTITY=1 $(MAKE) test-docker-existing

# These gate the image contract only. The standalone deployment-wire acceptance
# they used to run was deleted along with `arx-runner deployment publish`, which
# is how it injected a spec -- publishing is not a runner operation, so the test
# could not survive the change. Restoring that coverage needs a signed command
# from a real producer, and until then these targets must not claim it.
verify-runtime-existing: test-docker-existing  ## Gate an existing image against the runtime contract

verify-runtime: test-docker  ## Build, then gate the image against the runtime contract

verify-local-v030: docker-build-local-v030  ## Build and gate the local downstream image
	CUSTOS_TEST_IMAGE=$(LOCAL_IMAGE) \
		CUSTOS_EXPECTED_REVISION=$(SOURCE_REVISION) \
		$(MAKE) verify-runtime-existing
	docker image inspect $(LOCAL_IMAGE) \
		--format '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}'

verify-release:  ## Post-publish smoke: pull image + verify sig + smoke run
	@bash .github/workflows/scripts/verify-release.sh $(VERSION)

release: dist sign docker-build docker-sign  ## Full local release rehearsal (real publish still lives in CI)
	@echo "Local release rehearsal complete. Publish to GHCR runs in CI." >&2

strategy-contract-assets:  ## Generate strategy execution schemas, inventory, and lifecycle golden
	uv run python scripts/generate_strategy_contract_assets.py

check-strategy-contract-assets:  ## Fail when generated strategy contract assets drift
	uv run python scripts/generate_strategy_contract_assets.py --check

# ---- Future targets (pending plan rollout) ----
# typecheck:  ## pyright type checks (to be integrated)
# 	uv run pyright src/ tests/
#
# docs:  ## Generate API docs when needed
# 	@echo "TODO"

# Architecture authority and document drift gate.
.PHONY: check-authority
check-toolkit-extraction:
	uv run python scripts/check-toolkit-extraction.py
	uv run --package custos-runner --extra dev --extra nautilus python scripts/check-toolkit-typing-closure.py

# Contracts other repositories vendor by revision: the vector files are what the
# runner writes, the revision index follows its rule, and the vendoring script's
# own tests pass under the system interpreter that consumers run it with. The
# contracts Custos consumes are checked against their revision pins offline; the
# canonical copy of the script is the sibling copy named below.
check-contract-revisions:
	uv run python scripts/generate_contract_conformance.py --check
	uv run python scripts/generate_payout_account_fact_contract.py --check
	uv run python scripts/generate_contract_revisions.py --check
	@/usr/bin/python3 -B scripts/tests/test_contract_vendor.py
	@/usr/bin/python3 -B scripts/contract_vendor.py check \
		--sibling-copy ../crucible-rust/scripts/contract_vendor.py

check-authority: check-strategy-contract-assets check-toolkit-extraction check-contract-revisions
	@/usr/bin/python3 scripts/check-authority-docs.py

verify: check-authority

verify: toolkit-typecheck

# A runner image installs the authorized toolkit rc, so a release is refused while
# the toolkit directories differ from that rc's source commit. Here the check only
# reports: a branch may legitimately be ahead of the rc until the next rc is
# promoted. The release workflow runs it with --release, where a difference fails.
.PHONY: check-toolkit-release-pin
check-toolkit-release-pin:  ## Report whether the toolkit source is the authorized rc
	python3 scripts/check-toolkit-release-pin.py

verify: check-toolkit-release-pin

.PHONY: verify-development-artifact

CUSTOS_DEVELOPMENT_MODE ?= sandbox
CUSTOS_DEVELOPMENT_ARTIFACT_ROOT ?= $(HOME)/.alephain/v1-team/strategy-artifacts

verify-development-artifact:  ## Verify one local artifact for sandbox or testnet (CUSTOS_DEVELOPMENT_MODE)
	@test -n "$(CUSTOS_DEVELOPMENT_SOURCE_SHA256)" || { echo "CUSTOS_DEVELOPMENT_SOURCE_SHA256 is required" >&2; exit 2; }
	@test -n "$(CUSTOS_DEVELOPMENT_PUBLICATION_RECEIPT_DIGEST)" || { echo "CUSTOS_DEVELOPMENT_PUBLICATION_RECEIPT_DIGEST is required" >&2; exit 2; }
	uv run --package custos-runner python scripts/verify_development_artifact.py \
		--mode "$(CUSTOS_DEVELOPMENT_MODE)" \
		--artifact-root "$(CUSTOS_DEVELOPMENT_ARTIFACT_ROOT)" \
		--source-sha256 "$(CUSTOS_DEVELOPMENT_SOURCE_SHA256)" \
		--publication-receipt-digest "$(CUSTOS_DEVELOPMENT_PUBLICATION_RECEIPT_DIGEST)"

.PHONY: check-toolkit-extraction
