---
id: 019
title: Test suite across the whole repo, enforced by CI
spec: "cross-cutting"
depends_on: []
estimate: M
---

## Context
Python is reasonably covered — 24 suites across `packages/`, `services/`, and `cli/`. Two
gaps make that coverage weaker than it looks:

1. **`web/` has no tests at all.** No vitest config, no playwright config, no test files. The
   whole frontend is unverified.
2. **Nothing enforces any of it.** `.github/workflows/` does not exist. Every suite is
   opt-in, run by whoever remembers. A green suite that nobody runs is not a signal.

Every ticket in this wave writes tests as part of its acceptance. This ticket makes them
runnable as one command and makes a failure block a merge, which is the only thing that turns
a test suite into a gate.

## Scope
In:
- **One entry point.** `make test` (or `mise test`, matching whatever this repo settles on)
  runs every suite: Python across all workspace members, web unit tests, and the migration
  round-trip. Individual suites stay runnable on their own.
- **Web unit tests.** vitest + Testing Library, configured and wired, with real coverage of
  the pieces worth testing: API client and generated-type boundary, the trajectory viewer's
  streaming state, and any non-trivial reducer. Not snapshot tests of markup.
- **One end-to-end web test** (playwright) covering the path the product is about: open a
  task, start a run, see the trajectory render, see the grade. It may run against fixtures.
- **CI workflow** on push and PR: Postgres 18 service container, `uv sync`, run the entry
  point, fail the build on any red. Include a lint and type-check job (ruff, mypy or
  pyright, tsc).
- **A shared fixture corpus.** One small real task bundle checked into the repo that every
  suite can use, rather than each writing its own ad-hoc bundle. `write_bundle` in
  `services/api/src/ge_api/testing.py` is the seed of this and should become the single
  source.
- **Determinism regression** (from 001) runs in CI, so a packer change that breaks stability
  fails a build instead of costing an afternoon.

Not in:
- Coverage thresholds. A percentage target this early buys tests written for the number.
- Load or performance testing.
- Running Docker-dependent suites in CI. Anything needing a real image (012, 018, 015) is
  marked and skipped there, with a local `make test:docker` that runs them. Mark them
  explicitly — silently skipping a Docker test in CI is how 015 stays broken for a week.

## Acceptance
```
make test
```
runs everything and exits 0 on a clean checkout with Postgres running.

```
make test 2>&1 | tail -5
```
after deliberately breaking one assertion in `packages/ge-core/tests/test_models.py` exits
non-zero and names that test.

A PR with a failing test shows a red required check. A PR touching only `web/` still runs the
web suites and the type check.

```
cd web && pnpm test
```
runs the vitest suite with at least the API-client and trajectory-viewer tests present and
passing.

## Notes
- `services/api/src/ge_api/testing.py` already documents the two decisions worth preserving:
  tests run against real Postgres rather than SQLite, and isolation is a rolled-back outer
  transaction. CI must not quietly substitute SQLite to go faster.
- The migration round-trip test (`test_migrations.py`) is the one that catches a bad
  downgrade, and it is exactly the test people stop running locally. It belongs in CI.
- Docker-dependent suites are the ones most likely to rot. Whatever marker is used, make the
  skip visible in the CI summary rather than silent.
