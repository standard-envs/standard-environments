# One entry point. The loop and CI both call `make check`; if it is green the
# round is shippable, and if it is not the round does not land.
.PHONY: check test test-py test-web test-e2e test-docker lint lint-py type-py lint-web fmt

check: lint test

test: test-py test-web test-e2e

lint: lint-py type-py lint-web

test-py:
	uv run pytest packages services cli -q -m "not docker"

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

lint-py:
	uv run ruff check .
	uv run ruff format --check .

type-py:
	uv run mypy packages/ge-core/src packages/ge-criteria/src packages/ge-adapter-apex/src services/api/src services/worker/src cli/src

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
