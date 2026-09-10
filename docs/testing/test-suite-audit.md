# Test suite audit and CI recovery — Ticket 136

Audit baseline: `1e1d5d52a3801f0c57c8584350c98e0c393c64ff`. Implementation rebased
onto `8c1bb1d1` (PR #308). Worktree: `test-suite-audit`.
Decision: remove Playwright entirely; prune only evidence-backed duplication or
no-signal assertions. Required repository CI checks must finish within ten minutes
of runner startup, including setup, excluding queue time and external review bots.

## Baseline evidence

- [Cancelled CI run](https://github.com/davidbzyk/general-environments/actions/runs/34438172929):
  tests began 04:42:52 UTC, reached 99% at 04:55:20, and were cancelled at
  10:42:06 on 2026-09-10. The job runs Python then Vitest; it never runs Playwright.
- [Latest main run at investigation](https://github.com/davidbzyk/general-environments/actions/runs/34478214301):
  GitHub refused to start jobs because account payments failed or the spending
  limit needs increasing. This is independent of the test hang.
- macOS diagnostic baseline: 6,348 passed, 28 failed, 3 skipped; pytest 184.96s,
  command wall 190.0s with four workers. Seventeen failures reproduced separately
  as expired ORM reads. Eleven remaining failures were diagnostic-export artifacts
  from missing Git history/checkout identity and are not attributed to product code.
- Vitest baseline: 81 files, 1,381 passing tests, approximately 35s.
- Eight Playwright specs (18 scenarios) plus browser launch/build harnesses
  existed outside required CI. They are removed under the principal's decision.

## Disposition maps

- [Python inventory, deletion ledger and fixes](python-audit.md)
- [Frontend/browser inventory, replacements and accepted gaps](frontend-audit.md)
- [CLI and CI-tooling inventory](cli-audit.md)
- [Linux hang reproduction and production correction](linux-ci-diagnosis.md)

Inventories cover every collected test file. File classification and automated
candidate scans are distinguished from deep semantic review of every assertion.
No deletion quota or coverage-percentage target was used. Expensive real
Docker/cloud/live cases remain explicit opt-in gates; no unique authorization,
retry, persistence, cancellation or concurrency guarantee was retired for speed.

## CI behavior

Five Python jobs own disjoint tests: two deterministic API file shards, worker,
core, and remaining packages plus orchestrator/CLI. A coverage check requires every
configured Python test file to occur exactly once across the matrix. Each uses two xdist workers and its own PostgreSQL service;
xdist isolates the per-worker databases. Vitest and static/contracts jobs run in
parallel. Python no longer installs frontend dependencies before starting.

Each test job has a nine-minute ceiling. Test commands have a 390-second process
group timeout with ten seconds for forced shutdown, leaving time for diagnostics.
Python additionally has a 60-second per-test timeout and no worker restart, so
hung tests fail with the active node identified. An abruptly terminated xdist
worker may lose its captured traceback; a worker crash is never a successful test. Logs and JUnit files are retained
for fourteen days. A missing XML after forced termination is not treated as success.
The `full-tests` aggregate runs after both test dependencies and accepts only
success; failure, cancellation and skipped jobs all fail it. Static checks remain
a separate `lint` job. Superseded PR runs are cancelled; main pushes are not.

`make check-full` aliases `make check`, including a production Next build after
the Python/Vitest suites and static checks. `make test-e2e` and Playwright dispatch are
retired. Pre-push selects the entire PR's touched surfaces, unions Python roots
into one run and keeps lock, pushed-tree, rename and shell-safe-path protections.
The complete local gate is opt-in via `GE_PRE_PUSH_FULL=1 git push` or `make check`;
CI always runs the full retained suite. Hermetic Python tests ignore implicit
operator dotenv files; explicit fixture dotenv files and opt-in live gates work.

## Validation status

- Full macOS Python suite before the rebase: **6,345 passed, 3 skipped in 181.38s**
  with four workers. The earlier integrated run loaded an old cache-harness module
  while that file was being corrected; all four cache/alias checks subsequently
  passed together in 8.10s.
- Final frontend suite: **1,377 passed across 82 Vitest files in 28.05s**.
  TypeScript and ESLint pass. Three targeted mutation probes failed as expected.
- CLI tooling, CI partition/aggregate contracts and settings isolation:
  **74 passed in 34.07s**. A forced hanging pytest child failed the run in 1.36s
  with its node identified, instead of silently restarting the worker. The final
  focused pre-push root-config correction passes **55 tooling tests in 43.90s**.
- Ruff, mypy (316 source files), dependency policy, frozen lock checks, and
  OpenAPI contracts pass before the rebase. OKF graph regeneration, strict
  validation, impact and freshness checks also pass after the rebase.
- Final Linux matrix on the rebased implementation: **6,352 passed, 5 skipped**.
  The longest surface completed in **170 seconds wall time**; dependency and
  hosted runner setup are excluded. Full measurements are in the
  [Linux diagnosis](linux-ci-diagnosis.md). That published revision passed its then-required full local gate before publication.

Hosted acceptance requires three successful runs on the final revision, including
one cold-cache run, all inside the budget. The account owner topped up billing and
[PR #309](https://github.com/davidbzyk/general-environments/pull/309) now starts
hosted jobs. Local Linux results do not substitute for those hosted measurements.

The first published revision also passed the full local pre-push gate: **6,354
Python tests in 154.43s**, **1,377 Vitest tests in 23.75s**, all contracts and static
checks. Total gate and push wall time was **3m20s**.

## Review

Retained source/policy checks that protect dependency pins, subprocess secrecy,
private evidence authority and pushed-tree isolation. A source-text assertion is
not automatically a tautology, and mocks are not automatically redundant. The
credential-renewal test that exposed the production hang is retained and repaired
at the production process-lifecycle boundary rather than removed.
