# general-environments

Working name. An open market for verifiable agent tasks.
Spec: `../studio/.notes/NEXT-GEN/SPEC.md` — §11 Principal rulings are authoritative.
Backlog and state: `.notes/tickets/`, with `PROGRESS.md` as the source of truth.

## Rules

1. **Pin every dependency with `==`. Never `>=`, `~=`, or a range.**
   Two reasons, both real. A range is a standing invitation to a package hijack — a
   compromised patch release satisfies `>=x` and installs itself with no diff to review,
   which is exactly how the published LiteLLM-style incidents work. And ranges break things:
   our `tasks.digest` is a reimplementation of Harbor's content-digest algorithm, so a patch
   release that changes it stops trials resolving to tasks with no error anywhere.
   `uv.lock` pins transitively and is the second layer, not a substitute — the declared
   spec is what a fresh resolve reads. Upgrades are a deliberate edit plus a green `make check`.

2. **`make check` is the gate.** Lint plus the full suite. A red gate does not land — fix it
   or revert. Docker-dependent suites are marked `docker` and run via `make test-docker`;
   they are deselected in CI *loudly*, never silently skipped.

3. **One Alembic head.** Every migration's `down_revision` is the pre-wave head
   `e7a2c8b41f36`; the integrator rebases one line per merge. `test_exactly_one_alembic_head`
   enforces it, because N files sharing a parent merge cleanly in git and fail at runtime.

4. **Evidence, not assertion.** Never claim a ticket done without the real command output. If
   an acceptance criterion is impossible as written, amend the ticket and say why.

5. **Never stop progress until complete.** Resolve blockers rather than reporting them. Where
   something is genuinely unknown, do everything that does not depend on it, state the
   assumption in the ticket, and keep going.

6. **Reviews run at `xhigh` on Opus only.** Never Haiku, never Sonnet, at any step.

7. **Harbor is the first-class citizen.** Harbor owns execution, grading, adapters, metrics,
   pass@k, and container providers. We own the marketplace, calibration, catalog, and
   authoring. Test for whether the boundary holds: delete our domain tables and a plain
   Harbor installation should remain.

8. **Never `ScheduleWakeup` for compute-bound work.** The tool ends the turn the moment it
   returns, so "arming the loop" *is* stopping. It is built for waiting on external events
   (CI, a deploy, a remote queue) where there is genuinely nothing to do meanwhile. Grinding
   through a backlog has nothing to wait for: keep issuing tool calls back to back in one
   turn, and use `run_in_background` for anything long. Self-check: if the next action is a
   wakeup and no external system is being waited on, that is a stop wearing a loop's clothing.

9. **Fan out independent tickets to agents.** Tickets whose `depends_on` do not overlap should
   run as concurrent agents, not sequentially in the foreground. One agent per ticket, each
   owning its own files per the collision matrix in `.notes/tickets/questions/collisions.md`.

10. **Every agent gets its own test database.** Set `GE_API_TEST_DATABASE_URL` to a database
    name unique to your work — `postgresql+asyncpg://ge:ge@localhost:5432/ge_test_<ticket>` —
    before running the suite. `ge_api.testing.test_database_url` already reads it.

    Why it is not optional: the suite drops and recreates schema, so two agents testing at the
    same moment corrupt each other's fixture setup. That produces `DeadlockDetected` and
    missing-relation errors attributed to whatever change happened to be in flight, which is
    worse than a slow test run — it generates confident, specific, wrong bug reports. It has
    already happened twice (SPEC §11 R31, amended).

    Corollary: **before attributing a red test to a specific change, re-run it in isolation.**
    A single failure in a shared checkout is not evidence about any particular file.
