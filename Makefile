# The gate, run locally by the pre-push hook. CI intentionally runs only
# `contracts lint`: fast checks from a clean Linux checkout that complement,
# rather than duplicate, the native-Postgres/unit gate.
#
# `check` is lint + Python + web unit tests. The hook runs `check-py` when the
# push touches no web files, and `check` otherwise. Playwright (`test-e2e`,
# which needs a `next build`) is deliberately outside the gate until there is a
# substantive UI to protect; run `make check-full` by hand before UI-bearing
# merges.
.PHONY: check check-py check-full contracts install-hooks test test-py test-web test-e2e test-docker test-apex test-gcs lint lint-py type-py lint-web fmt

check: lint test

check-py: lint-py type-py test-py

check-full: check test-e2e

contracts:
	uv lock --check
	uv run python services/api/scripts/export_openapi.py --check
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
		test -z "$$existing" -o "$$existing" = ".githooks" || { \
			echo "refusing to replace existing core.hooksPath=$$existing" >&2; \
			exit 1; \
		}
	git config core.hooksPath .githooks
	@echo "installed .githooks/pre-push (runs make contracts check-py, or check when web/ changed)"

test: test-py test-web

lint: lint-py type-py lint-web

test-py:
	uv run python scripts/suite_lock.py -- uv run pytest packages services cli -q -m "not docker and not apex and not gcs"

# Web unit tests (vitest + Testing Library): the API seam, the module host's
# projection and capability gating, layout validation, and the transcript
# viewer's derived state. jsdom, no server, no database.
test-web: web/node_modules
	cd web && pnpm test

# Playwright, over `next build && next start` on fixture data. Browser install
# is idempotent, so this remains an honest one-command gate on a fresh checkout
# while CI can preinstall OS dependencies and restore the browser cache first.
test-e2e: web/node_modules
	cd web && pnpm exec playwright install chromium
	cd web && pnpm exec playwright test

# Anything needing a real multi-gigabyte image. Never runs in CI.
test-docker:
	uv run pytest packages services cli -q -m docker

# Ticket 116 M4's frozen sample and 116-E2. Needs the read-only Harbor dataset
# export mounted at /Volumes/datasets/harbor-datasets, and creates two
# databases of its own beside GE_API_TEST_DATABASE_URL. Never runs in CI.
test-apex:
	uv run pytest services/api/tests/test_harbor_dataset_sample.py \
		services/api/tests/test_z_harbor_dataset_apex.py -q -m apex

# The pooled upload path against the real GCS bucket, on a small synthetic
# envelope. Needs ADC, GE_STORAGE__* pointing at a bucket, and its own
# database. Never runs in CI: it writes objects that are never deleted.
test-gcs:
	uv run pytest services/api/tests/test_z_gcs_pool_acceptance.py -q -m gcs

lint-py:
	uv run ruff check .
	uv run ruff format --check .

type-py:
	uv run mypy packages/ge-core/src packages/ge-criteria/src packages/ge-adapter-apex/src services/api/src services/orchestrator/src services/worker/src cli/src

lint-web: web/node_modules
	cd web && pnpm type-check
	cd web && pnpm lint

# `web/` is its own project root with its own lockfile -- there is no root JS
# workspace. Installing on demand keeps `make check` runnable on a fresh
# checkout instead of failing with a bare "vitest: not found".
web/node_modules: web/package.json web/pnpm-lock.yaml
	cd web && pnpm install --frozen-lockfile
	@touch web/node_modules

fmt:
	uv run ruff format .
	uv run ruff check --fix .
	cd web && pnpm lint:fix
