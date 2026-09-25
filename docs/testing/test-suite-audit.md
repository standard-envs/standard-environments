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
- [Deeper core/worker assertion audit](core-worker-reduction.md)
- [Collection-time settings isolation](settings-isolation.md)

Inventories cover every collected test file. File classification and automated
candidate scans are distinguished from deep semantic review of every assertion.
No deletion quota or coverage-percentage target was used. Expensive real
Docker/cloud/live cases remain explicit opt-in gates; no unique authorization,
retry, persistence, cancellation or concurrency guarantee was retired for speed.

## CI behavior

The complete matrix has seven Python jobs: three API file shards balanced by
pytest-collected case count (483), worker, gateway-runtime, core, and remaining
packages plus orchestrator/CLI. The `Tests` workflow runs only when dispatched,
and a dispatched run selects all of them. A coverage check requires every
configured Python test file to occur exactly once across the complete matrix.
Each selected job uses two xdist workers and its own PostgreSQL service;
xdist isolates the per-worker databases. Vitest and static/contracts jobs run in
parallel. Python no longer installs frontend dependencies before starting.

Each test job has a nine-minute ceiling. Test commands have a 390-second process
group timeout with ten seconds for forced shutdown, leaving time for diagnostics.
Python additionally has a 60-second per-test timeout and no worker restart, so
hung tests fail with the active node identified. An abruptly terminated xdist
worker may lose its captured traceback; a worker crash is never a successful test. Logs and JUnit files are retained
for fourteen days. A missing XML after forced termination is not treated as success.
The `full-tests` aggregate requires planning and static checks to succeed. A
selected test job must succeed; only deliberately unselected jobs may skip.
Static checks remain a separate `lint` job. Since 2026-09-25 these jobs live in the
`Tests` workflow, which runs only when dispatched; tests and lint run locally through
the pre-push gate, and `CI` is one step on main pushes for `Migrate database`.

`make check-full` aliases `make check`, including a production Next build after
the Python/Vitest suites and static checks. `make test-e2e` and Playwright dispatch are
retired. Pre-push selects the entire PR's touched surfaces, unions Python roots
into one run and keeps lock, pushed-tree, rename and shell-safe-path protections.
The complete local gate is opt-in via `GE_PRE_PUSH_FULL=1 git push` or `make check`;
A dispatched `Tests` run covers the complete matrix; nothing runs per PR on Actions.
Hermetic Python tests ignore implicit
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

The original acceptance plan requested three hosted runs including a cold-cache
run. After two successful runs of `5276f525` (first cold), the principal stopped
repeat reruns because they reset the visible checks. The final reduction batch
will receive one hosted run. Local Linux results do not substitute for hosted
measurements; exact published timing is retained in
[PR #309](https://github.com/davidbzyk/general-environments/pull/309).

The first published revision also passed the full local pre-push gate: **6,354
Python tests in 154.43s**, **1,377 Vitest tests in 23.75s**, all contracts and static
checks. Total gate and push wall time was **3m20s**.

## Review

Retained source/policy checks that protect dependency pins, subprocess secrecy,
private evidence authority and pushed-tree isolation. A source-text assertion is
not automatically a tautology, and mocks are not automatically redundant. The
credential-renewal test that exposed the production hang is retained and repaired
at the production process-lifecycle boundary rather than removed.

## PR CI scope and deeper reduction follow-up

Since 2026-09-25 no workflow runs on pull requests, so the PR scoping below is
retained in `scripts/ci_test_plan.py` but unused. When it ran, PR CI reused the local path-to-surface classifier and computes changes from the
PR merge base through its head, including both sides of renames and deleted tests.
It runs each touched Python owner suite (API retains three file shards) and Vitest
only when web is touched. The tools job narrows to the selected packages instead
of running all five tools roots. Python-only changes omit Node installation and
web static checks; web-only changes omit Python static checks. OKF integrity,
freshness and source-impact checks ran for every PR.

A dispatched `Tests` run executes the complete matrix and compares OKF against
the ref's merge base with `origin/main`. Shared Python config
selects all Python surfaces; unknown non-documentation paths fall back to the
complete matrix and record the reason. Metadata-only PRs select no test jobs.
The aggregate requires planning and lint success and accepts a skipped test job
only when the plan explicitly deselected it. Missing selections, failed planning,
failures and cancellations remain red. Test-only PR CI changes run the owner
suite; local pre-push retains its finer exact-test-file selection.

The principal stopped repeated acceptance reruns after observing the checks
reset. The prior committed revision passed twice (the first with cold dependency
caches); this follow-up is batched into one push and will receive one final hosted
run. Earlier timings are evidence for those exact revisions, not a promise about
an unrun revision. The deeper API and core/worker reduction ledgers distinguish
removed definitions from retained behavioral scenarios and measured setup costs.
