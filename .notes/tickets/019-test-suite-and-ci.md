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

## Review

### What landed (web half — branch `t019-web`)

`web/` had zero tests. It now has 148 unit tests across 9 files plus a 2-test
Playwright suite, all wired into `make check`.

| file | what it covers |
|---|---|
| `web/vitest.config.mts`, `web/vitest.setup.ts` | vitest 4 + Testing Library over jsdom; `e2e/` excluded so the two runners never collide |
| `web/playwright.config.ts` | chromium only, over `next build && next start` on port 3100 |
| `web/src/data/client.test.ts` | the API seam: every response parsed against zod schemas mirroring `src/contracts`, plus the fixture store's mutation semantics |
| `web/src/data/hooks.test.tsx` | `useWorkspace` — `enabled` gating, loading settlement, error surfacing, action-envelope stability, invalidation |
| `web/src/modules/host.test.tsx` | `projectData` / `projectActions` (the capability-gating security property) and every `ModuleHost` failure card |
| `web/src/modules/layout.test.ts` | `validateLayout`, plus both shipped layouts validated against the real registry |
| `web/src/modules/registry.test.ts` | manifest contract: `{}`-parseable config, declared resources/writes are real, one lazy component per manifest |
| `web/src/modules/transcript-viewer/module.test.tsx` | step filtering, payload expansion, derived run state |
| `web/src/lib/*.test.ts` | `capabilitiesFor` matrix; identity store hydration, persistence, and private-mode failure |
| `web/e2e/task-run.spec.ts` | open a task → run → transcript → grade, and the read-only identity path |

Also: `make test` / `make lint` now fan out to `test-py`+`test-web` and
`lint-py`+`lint-web`; `make test-e2e` is its own target (browser download plus
a production build is minutes, not seconds); a `web` job was added to
`.github/workflows/ci.yml` running type-check, lint, vitest, and Playwright
with a cached chromium.

### Evidence

```
$ make check
uv run ruff check .            All checks passed!
uv run ruff format --check .   217 files already formatted
cd web && pnpm type-check      (clean)
cd web && pnpm lint            (clean)
uv run pytest packages services cli -q -m "not docker"
554 passed, 1 warning in 17.42s
cd web && pnpm test
 Test Files  9 passed (9)
      Tests  148 passed (148)
EXIT=0
```

```
$ cd web && pnpm test:e2e
Running 2 tests using 2 workers
  ✓  2 [chromium] › e2e/task-run.spec.ts:62:5 › a read-only identity loses the write affordances (654ms)
  ✓  1 [chromium] › e2e/task-run.spec.ts:18:5 › open a task, start a run, see the transcript and the grade (2.1s)
  2 passed (6.3s)
```

Teeth, checked rather than assumed. Flipping `if (permitted && supplied)` to
`if (supplied)` in `host.tsx` — i.e. removing capability gating — turns the
suite red:

```
× replaces -- does not merely hide -- a write the viewer may not make
× strips every write for a read-only viewer
Tests  2 failed | 19 passed (21)
```

And the ticket's own acceptance line, with one assertion in
`packages/ge-core/tests/test_models.py` negated:

```
FAILED packages/ge-core/tests/test_models.py::test_task_digest_matches_harbors_format
1 failed, 553 passed, 1 warning in 18.02s
make: *** [test-py] Error 1
```

### The honest state of `web/src/data/client.ts`

It is a **fixture stub, not a client**. Verified, not inferred: a test stubs
`globalThis.fetch` across four calls and asserts it is never invoked. There is
no `openapi-fetch`, no generated types, and nothing in `web/` consumes
`services/api/scripts/export_openapi.py`. Every function resolves an object
from `src/data/fixtures.ts` behind a 120 ms `setTimeout`, over a module-level
mutable `store`.

That makes three of the ticket's clauses unwritable as literally specified,
confirming defects D1–D3 in `questions/testing.md`:

- **"generated-type boundary"** — does not exist. What was built instead is the
  thing that *becomes* that test: zod schemas mirroring `src/contracts`, applied
  to every client response. Today they catch a fixture drifting from its type;
  the day `client.ts` becomes generated calls, the same schemas are the
  conformance check against the real server. Nothing was invented to fill the gap.
- **"trajectory viewer's streaming state"** — the component is
  `transcript-viewer` and there is no streaming. It takes a whole `Transcript`
  as a prop; its only local state is per-step payload expansion. Tested instead:
  the derived state (status → indicator, config → step filter) and the expand
  toggle, with a rerender standing in for what a polling or streaming host would
  produce.
- **"start a run"** — exists in the *UI* but not in the data layer.
  `workbench.tsx`'s Run button selects the newest existing trial and reveals the
  run pane; its own comment says it stands in for `POST /tasks/{id}/trials`.
  The e2e therefore does traverse open-task → run → transcript → grade, but on
  fixtures, with no agent executing. The spec file says so at the top rather
  than letting the test name imply more than it proves.

Three further gaps found while testing, each pinned by a characterization test
so the fix arrives as a deliberate test change rather than a surprise:

1. **Identity ids do not match.** `lib/identity-store.ts` mints
   `usr_dev_contributor` / `usr_dev_lab` / `usr_dev_admin`; the task fixture's
   owner is `usr_dev`. No identity the UI can adopt is ever the author of the
   task it is editing, so "is this mine?" cannot be tested at all today.
2. **`fetchTask` does not project `domain`** for index-only rows, so opening
   `tsk_emr_intake` (healthcare) shows the authored task's `accounting`.
3. **Writes against an unknown criterion are silent no-ops**, where the real
   endpoint should 404. Same for `setGroundTruth`, which ignores its `trialId`
   entirely — two trials of one task share ground truth.

### Two things fixed that were not in scope, and why

- `packages/ge-core/src/ge_core/adapters/local_storage.py` arrived unformatted
  at `main` (`376a305`), so `make check` was red before this branch touched
  anything. Fixed with `ruff format` on that one file — a 1-insertion,
  4-deletion whitespace change, in its own commit so the integrator can drop it
  if another branch already fixed it.
- `eslint.config.mjs` gained an override letting **test files** under
  `src/modules/**` import `@/data/fixtures`. The module-boundary rule exists so
  shipped module code cannot grow a private data path; a test ships nowhere, and
  the alternative is hand-copying the fixtures into `src/modules`. Runtime
  imports in module source stay banned.

`src/modules/host.tsx` gained two `export` keywords (`projectData`,
`projectActions`) with a comment saying why: asserting the gating property
through a rendered module only ever proves the module hid its own button.

### Worktree collision found (affects everyone, not just 019)

Every worktree runs against the same `ge_test` database, so the moment one
branch's `alembic upgrade head` stamps a revision another branch does not have,
the other branch's suite dies at fixture setup:

```
alembic.util.exc.CommandError: Can't locate revision identified by '012a1b2c3d4e'
```

183 errors, none of them a real failure. The fix is the env var that already
exists (`testing.py:47`) — one database per worktree:

```
createdb ge_test_t019
GE_API_TEST_DATABASE_URL=postgresql+asyncpg://ge:ge@localhost:5432/ge_test_t019 make check
```

This should be in the dispersal instructions, not discovered per agent. CI is
unaffected (one job, one service container).

### Deferred

- **No coverage thresholds.** Out of scope per the ticket, and still the right call.
- **`app/`, `components/`, and the remaining three modules are untested.**
  `criteria-list`, `instruction-editor`, and `grade-panel` are exercised through
  the host and the e2e path, not directly. `command-palette`, `app-shell`, and
  `nav.ts` have no tests. All are markup-heavy, which is exactly what the ticket
  said not to snapshot; they are worth real tests when they gain behaviour.
- **Cross-browser.** Chromium only. Firefox and WebKit triple the install for no
  signal on a contributor-facing internal workbench.
- **Branch protection** remains a human step: it needs repo admin, and the
  workflow triggers on `main` while the repo default branch is still `master`
  (D11).

## Review — the two red tests (integrator)

Both failures had **one cause, and the tests were right**: the suite hardcoded
`STORAGE_KEY = "ng.dev-identity"` while ticket 011's R30 rename had moved the store's key to
`ge.dev-identity`. The test wrote to one key and the store read another, so hydration found
nothing and `getItem` returned null. Not a bad test — a genuine cross-agent regression, caught
by a suite that had existed for about twenty minutes.

Fix: `STORAGE_KEY` is now **exported from the store and imported by the test** rather than
restated. The duplicated literal was the defect; correcting the copy would have left the next
rename free to break it again. 148/148 pass.

Worth recording that this is the same bug 011 fixed on the backend — the CLI wrote `[ng]` while
`bundles.PROFILE_TABLE` read `[ge]`, so every scaffolded bundle recorded `profile_version =
NULL`. Same failure, different layer: two string literals that must agree, with nothing
enforcing it. No type checker sees that.

Not a defect, checked and cleared: the `stored.role in PRESETS` guard looked suspicious because
the hydration fixture uses role `"admin"`, but `Role = "contributor" | "lab" | "admin"` and
`PRESETS` is `Record<Role, Identity>`, so `admin` is a valid key and the guard is correct.
