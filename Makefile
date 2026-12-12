# Local and CI gates cover Python and Vitest; expensive live suites are explicit.
#
# `check` runs Python, Vitest and the production web build. Pre-push selects focused
# PR surfaces; it runs no repository-wide suite and refuses GE_PRE_PUSH_FULL set to anything but 0.
.PHONY: contracts-policy contracts-okf contracts-terraform contracts-locks contracts-openapi contracts-temp contracts-schema check check-py check-full contracts install-hooks test test-py test-api test-worker test-orchestrator test-cli test-trace-studio-local test-criteria test-adapter-apex test-okf test-okf-live test-web coverage coverage-py coverage-web coverage-zero coverage-map build-web test-docker test-apex lint lint-py type-py lint-web fmt services/zero/node_modules

check: lint test build-web

check-py: lint-py type-py test-py

check-full: check

# Terraform comes from mise.lock, never PATH, trusting this checkout's mise.toml; CI's
# runner has no mise, so its lint job installs the same pin and sets TERRAFORM=terraform.
TERRAFORM ?= MISE_TRUSTED_CONFIG_PATHS="$(CURDIR)" mise exec -- terraform
# Review note: a pushed tree cut before this pin has no mise entry and requires 1.16.0,
# so the shared hook falls through to PATH's Terraform there; that tree already fails
# against Homebrew's 1.16.4 without this change, and merging main gives it the pin.

# Terraform's plugins open a unix socket under TMPDIR, which macOS refuses past 104 bytes and a
# gate's TMPDIR can pass (#2526); each target below uses a short folder or the caller's.
TF_SOCKETS := $(or $(PLUGIN_UNIX_SOCKET_DIR),$(HOME)/.cache/ge-gate-tmp/contracts)
# The inline assignment outranks a PLUGIN_UNIX_SOCKET_DIR= given on the make command line.
# A path holding `$`, a double quote or a backtick is unsupported, here and in `mkdir` below.
TF_RUN := PLUGIN_UNIX_SOCKET_DIR="$(TF_SOCKETS)" $(TERRAFORM)
contracts-terraform tf-plan tf-apply: | tf-sockets

# Only an absolute folder is made here: Terraform resolves a relative one after -chdir, so
# one made from the repo root would be another folder; as before #2593, the caller makes it.
.PHONY: tf-sockets
tf-sockets:
	case "$(TF_SOCKETS)" in /*) mkdir -p "$(TF_SOCKETS)";; esac

# The impact base is origin/main because origin is the one remote this repo pushes to.
# The Terraform test moved here from the paused lint job; the pushing machine has
# mise (for Terraform) just as it has the uv and pnpm this gate also needs.
contracts: contracts-policy contracts-okf contracts-terraform contracts-locks contracts-openapi contracts-temp contracts-schema

contracts-policy:
	uv run --no-project --python 3.13 python scripts/check_dependency_policy.py

contracts-okf:
	uv run ge-okf validate okf/ --profile ge-graph --strict --external-root .notes
	uv run ge-okf impact okf/ --policy okf/coverage-policy.json --base origin/main
	uv run ge-okf freshness okf/ --no-strict --external-root .notes --base origin/main

# The pushed tree's own script checks its registry by that tree's rules; this Makefile's script
# lists the roots with a test file, as an older tree's own script has no `tested`.
# Review (pre-push), shown invalid: "--no-project drops requires-python, so tomllib may be
# missing". `uv run --no-project` still picks the tree's .python-version, 3.13 in every tree
# since 0a46d5360a (2026-08-18).
# Review (#3803), shown invalid: "add a custom gate/message when a lockfile lacks the host
# hash". Code rule 14 forbids unrequested gates; failing on a missing hash is intentional so
# locks are never rewritten, and pre-push-reviews.md documents `terraform providers lock`.
contracts-terraform:
	test -f infra/terraform-roots.toml || exit 0; \
	uv run --no-project --quiet python scripts/terraform_roots.py check --repo . || exit 1; \
	roots="$$(uv run --no-project --quiet python "$(dir $(abspath $(lastword $(MAKEFILE_LIST))))scripts/terraform_roots.py" tested --repo .)" || exit 1; \
	printf '%s\n' "$$roots" | while IFS= read -r root; do \
		$(TF_RUN) -chdir="$$root" init -backend=false -input=false -lockfile=readonly </dev/null || exit 1; \
		$(TF_RUN) -chdir="$$root" test -no-color </dev/null || exit 1; \
	done

contracts-locks:
	uv lock --check
	uv lock --project infra/litellm --check

contracts-openapi:
	uv run python services/api/scripts/export_openapi.py --check

# $(lastword $(MAKEFILE_LIST)) splits on spaces, so a checkout path containing one breaks the
# runner lookup below. No checkout, worktree or CI runner path here has a space, and Make
# mishandles such paths in many other places, so the lookup stays as is.
contracts-temp:
	! grep -q test_temp_folder_guard.py Makefile || { \
		if test -z "$(GE_PRE_PUSH_TEMP_GUARD_DONE)" || test ! -f "$(GE_PRE_PUSH_TEMP_GUARD_DONE)"; then \
			mkdir -p "$$HOME/.cache/ge-gate-tmp/contracts" && \
			TMPDIR="$$HOME/.cache/ge-gate-tmp/contracts" uv run python "$(dir $(abspath $(lastword $(MAKEFILE_LIST))))scripts/lanes/bounded_suite.py" gate --suite-lock cli/tests/test_temp_folder_guard.py -- -p no:cacheprovider && { \
				test -z "$(GE_PRE_PUSH_TEMP_GUARD_DONE)" || touch "$(GE_PRE_PUSH_TEMP_GUARD_DONE)"; \
			}; \
		fi; \
	}

contracts-schema:
	@heads="$$(cd services/api && uv run alembic heads)" || { \
		status=$$?; \
		echo "alembic heads failed (exit $$status)" >&2; \
		exit $$status; \
	}; \
		count="$$(printf '%s\n' "$$heads" | awk 'NF { count++ } END { print count + 0 }')"; \
		test "$$count" = "1" || { \
			echo "expected exactly one Alembic head, found $$count" >&2; \
			printf '%s\n' "$$heads" >&2; \
			exit 1; \
		}

install-hooks:
	@existing="$$(git config --get core.hooksPath || true)"; \
		test -z "$$existing" -o "$$existing" = ".githooks" -o "$$existing" = "$(CURDIR)/.githooks" || { \
			echo "refusing to replace existing core.hooksPath=$$existing" >&2; \
			exit 1; \
		}
	git config core.hooksPath "$(CURDIR)/.githooks"
# Review (#2506), shown invalid: 60 s is a keepalive period, not a cap on size, count,
# length or rate; it only has to sit under GitHub's 361 s idle cutoff, which carries its
# measured date in scripts/ssh_keepalive.sh.
# Without a clone command, ask each push URL twice: without GIT_SSH_COMMAND, then with
# it. A missing perl fails the target; a ControlMaster with a ControlPath warns.
# Review (pre-push), shown invalid: the basename test is copied on purpose.
# The script decides whether to probe, the hook which refusal to print, and this
# target whether core.sshCommand would outrank GIT_SSH. Variant does not change
# that last decision, so one shared exit code would mix the three.
# `check` exits the target when perl is missing or a probe was cancelled,
# and returns every other status.
# A GIT_SSH path is shell-quoted: core.sshCommand is read by the shell.
	@keepalive="$(dir $(abspath $(lastword $(MAKEFILE_LIST))))scripts/ssh_keepalive.sh"; \
		configured=$$(git config --get core.sshCommand || true); \
		custom=; \
		case $${GIT_SSH-} in \
			"") ;; \
			*) case $$(basename "$$GIT_SSH") in ssh) ;; *) custom=1 ;; esac ;; \
		esac; \
		missing=; \
		refused=; \
		check() { \
			sh "$$keepalive" "$$@"; status=$$?; \
			[ "$$status" -ne 2 ] || exit 2; \
			[ "$$status" -le 128 ] || exit "$$status"; \
			return $$status; \
		}; \
		nl=$$(printf '\n_'); IFS=$${nl%_}; set -f; \
		for remote in $$(git remote); do \
			for url in $$(git remote get-url --push --all "$$remote" 2>/dev/null); do \
				if [ -z "$$configured" ] && [ -z "$$custom" ]; then \
					status=0; \
					(unset GIT_SSH_COMMAND; sh "$$keepalive" "$$url") || status=$$?; \
					[ "$$status" -ne 2 ] || exit 2; \
					[ "$$status" -le 128 ] || exit "$$status"; \
					[ "$$status" -eq 0 ] || missing=$$url; \
				fi; \
				[ -z "$${GIT_SSH_COMMAND+set}" ] || check "$$url" || refused=$$url; \
				check --control "$$url"; \
			done; \
		done; \
		if [ -n "$$missing" ]; then \
			program=ssh; \
			if [ -n "$${GIT_SSH-}" ]; then \
				case $$GIT_SSH in \
					*[!A-Za-z0-9_@%+=:,./-]*) \
						q=$$(printf '%s' "$$GIT_SSH" | sed "s/'/'\\\\''/g"); \
						program="'$$q'" ;; \
					*) program=$$GIT_SSH ;; \
				esac; \
			fi; \
			git config core.sshCommand "$$program -o ServerAliveInterval=60" && \
			echo "set core.sshCommand so GitHub keeps an SSH push connected through the gate"; \
		fi && \
		if [ -n "$$refused" ]; then \
			echo "GIT_SSH_COMMAND outranks core.sshCommand, so this shell's push to $$refused is still refused: put -o ServerAliveInterval=60 in it ahead of any interval it has" >&2; \
		fi
	@echo "installed .githooks/pre-push (runs the impacted verification surface)"

test: test-py test-web

lint: lint-py type-py lint-web

# Suites run through scripts/lanes/bounded_suite.py: one lane of five-file pytest
# within 1.5 GB and one core, on a pool of ten slots, never `-n auto`.
#
# A run holds its slot until it finishes. Other worktrees use the other slots.
test-py:
	uv run python scripts/lanes/bounded_suite.py gate --suite-lock packages services cli -- -m "not docker and not apex and not gcs and not live"

test-api:
	uv run python scripts/lanes/bounded_suite.py gate --suite-lock services/api/tests -- -m "not docker and not apex and not gcs"

test-worker:
	uv run python scripts/lanes/bounded_suite.py gate --suite-lock services/worker/tests -- -m "not docker"

test-orchestrator:
	uv run python scripts/lanes/bounded_suite.py gate --suite-lock services/orchestrator/tests -- -m "not docker"

test-cli:
	uv run python scripts/lanes/bounded_suite.py gate cli -- -m "not docker"

test-trace-studio-local:
	uv run python scripts/lanes/bounded_suite.py gate --suite-lock scripts/trace_studio_spike -- --confcutdir scripts/trace_studio_spike -p no:cacheprovider
	node --test scripts/trace_studio_spike/test_browser_client.cjs

test-criteria:
	uv run python scripts/lanes/bounded_suite.py gate packages/ge-criteria -- -m "not docker"

test-adapter-apex:
	uv run python scripts/lanes/bounded_suite.py gate packages/ge-adapter-apex -- -m "not docker and not apex"

test-okf:
	uv run python scripts/lanes/bounded_suite.py gate packages/ge-okf -- -m "not live"

test-okf-live:
	uv run pytest packages/ge-okf/tests/test_e2e_suite.py -q -m live

# Match the hook's precedence in the pushed cwd, even when make reads an absolute -f.
WEB_NODE_LOCK := $(or $(wildcard web/pnpm-lock.yaml),$(wildcard web/bun.lock),web/pnpm-lock.yaml)
ifeq ($(WEB_NODE_LOCK),web/bun.lock)
WEB_NODE_MANAGER := bun
WEB_NODE_CONFIG := $(wildcard web/bunfig.toml)
WEB_NODE_RUN := $(WEB_NODE_MANAGER) run
WEB_NODE_EXEC := $(WEB_NODE_RUN)
else
WEB_NODE_MANAGER := pnpm
WEB_NODE_RUN := $(WEB_NODE_MANAGER)
WEB_NODE_EXEC := $(WEB_NODE_MANAGER) exec
endif

# Web unit tests (vitest + Testing Library): the API seam, the module host's
# projection and capability gating, layout validation, and the transcript
# viewer's derived state. jsdom, no server, no database.
test-web: web/node_modules services/zero/node_modules
	cd web && $(WEB_NODE_RUN) test

# On-demand coverage and timing for every suite, never a gate (STA-107). A red test still
# writes its reports; `coverage-map` adds per-test seconds and redundant tests.
COVERAGE_DIR ?= $(HOME)/.cache/ge-coverage/$(notdir $(CURDIR))
override COVERAGE_DIR := $(abspath $(COVERAGE_DIR))

# The report runs after the suites, so `make -j coverage` cannot summarize a half run.
coverage: coverage-py coverage-web coverage-zero
	$(MAKE) coverage-map

coverage-py:
	rm -rf $(COVERAGE_DIR)/py
	mkdir -p $(COVERAGE_DIR)/py
	-start=$$(date +%s); COVERAGE_PROCESS_START="$$(uv run python scripts/coverage_map.py rc --out $(COVERAGE_DIR))" uv run python scripts/lanes/bounded_suite.py gate --suite-lock packages services cli -- -m "not docker and not apex and not gcs and not live" --durations=0 --durations-min=0 2>&1 | tee $(COVERAGE_DIR)/py/run.log; echo $$(( $$(date +%s) - start )) > $(COVERAGE_DIR)/py/wall_seconds

coverage-web: web/node_modules services/zero/node_modules
	rm -rf $(COVERAGE_DIR)/web
	-start=$$(date +%s); cd web && $(WEB_NODE_EXEC) vitest run --coverage.enabled --coverage.reportOnFailure --coverage.include='src/**' --coverage.include='scripts/**' --coverage.reporter=json-summary --coverage.reporter=text-summary --coverage.reportsDirectory=$(COVERAGE_DIR)/web --reporter=default --reporter=json --outputFile.json=$(COVERAGE_DIR)/web/results.json; echo $$(( $$(date +%s) - start )) > $(COVERAGE_DIR)/web/wall_seconds

coverage-zero: services/zero/node_modules
	npm --prefix services/zero ci --ignore-scripts
	rm -rf $(COVERAGE_DIR)/zero
	mkdir -p $(COVERAGE_DIR)/zero
	-start=$$(date +%s); ZERO_COVERAGE_LCOV=$(COVERAGE_DIR)/zero/lcov.info uv run python scripts/suite_lock.py -- uv run python scripts/run_zero_tests.py --script test:coverage; echo $$(( $$(date +%s) - start )) > $(COVERAGE_DIR)/zero/wall_seconds

coverage-map:
	uv run python scripts/coverage_map.py report --out $(COVERAGE_DIR)

build-web: web/node_modules services/zero/node_modules
	cd web && $(WEB_NODE_RUN) build

# Anything needing a real multi-gigabyte image. Never runs in CI.
test-docker:
	uv run pytest packages services cli -q -m docker

# Ticket 116 M4's frozen sample and 116-E2. Needs the read-only Harbor dataset
# export mounted at /Volumes/datasets/harbor-datasets. Never runs in CI.
test-apex:
	uv run pytest services/api/tests/test_harbor_dataset_sample.py \
		services/api/tests/test_z_harbor_dataset_apex.py -q -m apex

# -- GCP Batch lane (ticket 121) ------------------------------------------
tf-plan:
	$(TF_RUN) -chdir=infra/gcpbatch plan -input=false

tf-apply:
	$(TF_RUN) -chdir=infra/gcpbatch apply -input=false

# 187: defaults from .env's own `GE_GCPBATCH__RUNNER_IMAGE` (host/project/ge),
# stripping the `/batch-runner:<tag>` suffix, so the one-liner below is copy-pasteable.
GE_BATCH_REGISTRY ?= $(shell grep -m1 '^GE_GCPBATCH__RUNNER_IMAGE=' .env 2>/dev/null | cut -d= -f2- | sed -E "s/^['\"]//; s/['\"]$$//; s|/batch-runner[:@].*$$||")

build-batch-runner:
	@test -n "$(GE_BATCH_REGISTRY)" || { \
		echo "GE_BATCH_REGISTRY is unset and .env has no GE_GCPBATCH__RUNNER_IMAGE to derive it from" >&2; \
		exit 1; \
	}
	uv run python scripts/build_batch_runner_image.py --registry $(GE_BATCH_REGISTRY)

# Rebake after every image push; then `make tf-apply` rolls the template.
# IMAGES = digest-pinned registry refs (runner + every platform image).
bake-batch-boot-image:
	uv run python scripts/bake_batch_boot_image.py --project $(GE_BATCH_PROJECT) \
	  --zone $(GE_BATCH_ZONE) --subnetwork ge-batch-subnet \
	  --service-account $(GE_BATCH_RUNNER_SA) $(IMAGES)

lint-py:
	uv run ruff check .
	uv run ruff format --check .

type-py:
	uv run mypy packages/ge-cli-core/src packages/ge-core/src packages/ge-criteria/src packages/ge-adapter-apex/src packages/ge-cloud-run-identity/src packages/ge-okf/src services/api/src services/gateway-runtime/src services/orchestrator/src services/worker/src cli/src

lint-web: web/node_modules services/zero/node_modules
	cd web && $(WEB_NODE_RUN) type-check
	cd web && $(WEB_NODE_RUN) lint

# `web/` is its own project root with its own lockfile -- there is no root JS
# workspace. Installing on demand keeps `make check` runnable on a fresh
# checkout instead of failing with a bare "vitest: not found".

web/node_modules: web/package.json $(WEB_NODE_LOCK) $(WEB_NODE_CONFIG)
	cd web && $(WEB_NODE_MANAGER) install --frozen-lockfile
	@touch web/node_modules

# The web imports services/zero's sources: each package they depend on and lack links to
# web's copy, so `npm ci` there unlinks them and leaves web's alone; installed ones stay.
services/zero/node_modules: | web/node_modules
	test ! -f services/zero/package.json || for package in $$(node -p "Object.keys(require('./services/zero/package.json').dependencies).join(' ')"); do \
		if test -e "web/node_modules/$$package" && ! test -e "$@/$$package"; then \
			mkdir -p "$$(dirname "$@/$$package")" && ln -sfn "$(CURDIR)/web/node_modules/$$package" "$@/$$package"; \
		fi; \
	done

fmt:
	uv run ruff format .
	uv run ruff check --fix .
	cd web && $(WEB_NODE_RUN) lint:fix
