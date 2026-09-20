# general-environments


## Rules

1. **Pin every dependency with `==`. Never `>=`, `~=`, or a range.**
   Two reasons, both real. A range is a standing invitation to a package hijack — a
   compromised patch release satisfies `>=x` and installs itself with no diff to review,
   which is exactly how the published LiteLLM-style incidents work. And ranges break things:
   our `tasks.digest` is a reimplementation of Harbor's content-digest algorithm, so a patch
   release that changes it stops trials resolving to tasks with no error anywhere.
   `uv.lock` pins transitively and is the second layer, not a substitute — the declared
   spec is what a fresh resolve reads. Upgrades are a deliberate edit plus a green `make check`.

2. **Pre-push runs the PR's touched surfaces; the full local gate is optional**
   (principal ruling, 2026-09-10). Compare each pushed head with the remote default
   branch's merge base. API, worker, core, web and other packages run their own
   suites; mixed changes run their union, without downstream-suite fanout. Test-only
   changes run the exact tests; shared Python configuration/dependencies affect all
   Python surfaces. PR CI likewise runs only touched suites; main and manual CI
   runs cover the complete suite. Unmapped source changes trigger full CI coverage.
   Use `GE_PRE_PUSH_FULL=1 git push` to opt into `make contracts check`, or run
   `make check` / `make check-full` manually; these include the production Next build.
   Playwright is retired; browser-only
   gaps are recorded in `docs/testing/frontend-audit.md`. Required CI checks have a
   ten-minute budget from runner startup, including setup but excluding queue time
   and external review bots. **The selected gate runs exactly once per push, by the pushing session,
   immediately before the push (principal ruling, 2026-08-25).** Implementer agents run the
   focused suites their diff touches and report those; the controller pushes. Full suites
   overlapping on one machine
   corrupt each other's worker tests even on separate databases (it broke five pushes in
   one evening), and `scripts/suite_lock.py` enforces the serialization that this rule
   makes unnecessary in the common case. It runs `ruff format --check`, so
   **run `uv run ruff format .` before committing** — an unformatted file makes the gate red
   for every agent, and it happened three times in one evening. A red gate does not land — fix it
   or revert. Docker-dependent suites are marked `docker` and run via `make test-docker`;
   they are deselected in CI *loudly*, never silently skipped.

3. **One Alembic head.** Every migration's `down_revision` is the pre-wave head
   `e7a2c8b41f36`; the integrator rebases one line per merge. `test_exactly_one_alembic_head`
   enforces it, because N files sharing a parent merge cleanly in git and fail at runtime.

4. **Evidence, not assertion.** Never claim a ticket done without the real command output. If
   an acceptance criterion is impossible as written, amend the ticket and say why.

   **Use `set -o pipefail` in every verification command.** `pnpm build 2>&1 | tail -40`
   reports the *pipeline's* exit code, so a failed build comes back as exit 0 and reads as a
   pass. An agent nearly reported a green build off exactly that. Any command whose output you
   pipe through `tail`, `head`, or `grep` has lost its exit status unless pipefail is set —
   which makes "evidence, not assertion" silently false in the one place it matters most.

5. **Never stop progress until complete.** Resolve blockers rather than reporting them. Where
   something is genuinely unknown, do everything that does not depend on it, state the
   assumption in the ticket, and keep going.

6. keep the `## Review` self-review note honest; record
   findings you judged wrong with a one-line rebuttal rather than dropping them silently;
   and never weaken an assertion to go green — a test relaxed to match broken behaviour
   certifies the bug.

   **Every opened non-draft GitHub PR must immediately enter the `ce-babysit-pr`
   workflow (principal ruling, 2026-08-31).** Keep one watcher on the canonical PR until
   it reaches a terminal, merge-ready, externally blocked, or budget stop. Process review
   feedback before CI, validate findings before editing, reply with evidence, and resolve
   threads only after the fix or rebuttal is complete. Babysitting watches configured
   reviewers; it does not reinstate a mandatory extra independent review for every diff.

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

    Corollary 1: **before attributing a red test to a specific change, re-run it in isolation.**
    A single failure in a shared checkout is not evidence about any particular file.

    Corollary 2: **your isolated database goes stale when someone else adds a migration.**
    It reads exactly like their bug and it is very convincing — an agent saw 82 failures all
    pointing at another ticket's migration with `UndefinedColumnError: column "credential_id"
    of relation "job_submissions" does not exist`. That migration was correct and complete;
    the database was simply behind it. `dropdb && createdb` and re-run before you report
    anything. The tell is that the failures accuse a migration rather than a code path.

    Corollary 3: **"the build is red" is only attributable to a committed state.** An
    uncommitted tree is a snapshot of someone mid-keystroke. Two agents each reported a
    genuine-looking break tonight that was a peer partway between adding a field and
    populating it. Check whether the work you are blaming is committed.

11. **Never commit on `main` (principal ruling, 2026-09-02 — SPEC §11 R35).** Every change
    lands through a branch, a push, and a PR; the main checkout is read-only and `git pull`
    there must always fast-forward. A local-only commit on `main` is a defect the moment it
    exists: move it to a branch (`git branch <name> main`, push it, open the PR) and reset the
    checkout to `origin/main`. Never rebase or merge unpushed main commits onto the new main.
    Found the hard way: four docs and CLAUDE.md commits made straight on `main` left it 117
    commits behind and unable to pull.

12. **The canonical local `main` always reflects `origin/main` (principal ruling,
    2026-09-03).** Fetch and fast-forward the root checkout before creating a worktree,
    running migrations or services, reporting repository status, and immediately after a
    known remote merge. A non-overlapping user edit does not justify staleness: preserve it
    and use `git merge --ff-only origin/main`. If an overlapping edit or another Git
    obstruction prevents the fast-forward, report the exact obstruction immediately; never
    silently continue from or hand off a stale local `main`.

13. **The application database is Cloud SQL. The local Postgres on `5432` is the test engine
    only (principal, 2026-09-20).** Development moved to Cloud SQL `ge-dev-pg` on 2026-09-05;
    services reach it through the Cloud SQL Auth Proxy's unix socket named in the root `.env`
    (`GE_API_DATABASE_URL`). There is no default database: a checkout with no `.env` refuses at
    the first database use (`DatabaseNotConfigured`), so a new worktree needs this machine's
    runtime URL in its own `.env` before it can run services or migrations
    (`okf/runbooks/cloud-sql-database-cutover.md`). Never copy another machine's socket URL.

    Why it is a rule: the default used to be a local `ge` database, and it kept working after
    the move. A process with no `.env` ran against that stale copy with no error and migrated
    it as late as 2026-09-18, and a session described the local Postgres as part of the running
    stack. That copy is renamed `ge_retired_20260904` and fenced with `CONNECTION LIMIT 0`;
    every row in it was verified present in Cloud SQL. The only databases this repo uses on the
    local instance are `ge_test*` (rule 10). Before saying which database something used, ask
    the connection (`select version()`, the URL's `host=` parameter), not the port list.

## The principal's standing intuitions

Not rulings (those are SPEC §11 R1-R32) — the reasoning behind them, recorded because agents
inherit files rather than conversations. When a decision is not covered by a ruling, decide the
way these decide.

1. **Duplication is a defect, not a cost of doing business.** 11 GB became 116 GB and the
   response was not "buy disk", it was "find the concept we removed". Removing worlds took away
   what expressed the sharing; layers put it back at the storage tier. When a number looks
   absurd, the design is usually wrong, not the number.

2. **Measure before believing, and prefer two methods that share no code.** Three independent
   measurements agreeing (inode analysis, a live store run, and the predicted floor) is worth
   more than one precise one. A 30-task extrapolation was wrong by 2.4x; the full run was not.

3. **Pin everything exactly.** A range is a standing invitation to a hijacked patch release and
   a silent behaviour change. `==` or nothing.

4. **Default to the backwards-compatible, narrowest, safest value.** New controls ship hidden.
   Components stay private until published AND reviewed — both, never either. A raw INSERT that
   bypasses the app can only ever under-share.

5. **Build the switch, not the migration.** Anything that must change later should change by
   flipping one thing that something else already has to flip. Deriving private-by-default from
   `identity.backend` beat a parallel flag, because the flag can be forgotten and the backend
   cannot.

6. **Logical order, no rush.** Merge when the last agent is standing. Ingest once against the
   final schema rather than twice against a moving one.

7. **Never fake a result.** If a step needs a paid credential and there is none, mark it, skip
   it, and say so. A green run that quietly stubbed the expensive half is worse than a gap,
   because it certifies something nobody checked.

8. **An acceptance number is a design decision wearing a number's clothing.** 005's "under 5 GB"
   was below the physical floor and silently mandated the design its own prose argued against.
   If a target cannot be met by a perfect implementation, the target is the bug.

9. **One-offs are the debt; the registry is the design (principal, 2026-08-27).**
   A provider, membership/subscription, catalog, or credential fact stated in
   two places is a bug even when both places are right. Prefer one declarative
   row a new case is added to (`SHAPED_JUDGE_MODELS` over the if-chain it
   replaced). When a fix wants a special case, first ask which table it should
   be a row in; if the table doesn't exist yet, note it in the 138.A debt
   register rather than adding branch number four.

11. **No comment or docstring body over 2 lines (principal ruling, 2026-08-27).**
    State the constraint, cite the ruling/PR if needed, stop. History and
    reasoning essays belong in tickets and commit messages, not the code.

12. **Quarantine registry releases for 14 days.** Every new or updated Python
    and pnpm package, including transitives, must be at least two weeks old when
    resolved. Keep `uv`'s `exclude-newer = "2 weeks"` and pnpm's
    `minimumReleaseAge: 20160`; `scripts/check_dependency_policy.py` enforces
    both settings and exact direct pins. Existing young locks may use a fixed,
    past RFC 3339 package cutoff; rolling or disabled bypasses are forbidden.

13. **Usability over speed-to-land (principal, 2026-09-07).** A change is not
    done when it works for the cases in front of you but needs a code edit for
    the next provider, subscription, or CLI. Ask what the next case costs; if
    the answer is "edit this file", derive from data the system already carries
    (roster, registry, descriptor row) instead. PR 249: a route label keyed by
    CLI name became a label derived from the roster's provider and credential kind.

14. **One layer per PR, about a thousand hand-written lines (generated files
    excluded); anything larger needs a one-line reason in the body.** Late
    review findings on a merge-ready PR go to a follow-on PR unless they are a
    regression the PR introduced (principal, 2026-09-09, PR 248: eight thousand
    lines, nine review rounds, fifty-nine threads).

## Scope of the two agent rules below (Dave, 2026-09-09)

The Sonnet pin and the no-subagent rule bind Claude Code sessions and the lanes
they spawn. Codex sessions are not bound by them and may use whatever Codex
agents they choose; the rules exist because Claude sessions inherit an expensive
model rung by default, which Codex does not.

## Claude Code sessions: Delegated agents run on Sonnet — repository rule 

## Codex Sessions: Deleted agents should be an appropriate model for the task Terra or Luna Xhigh.

## Delegated agents may not spawn agents — repository rule 

A lane/agent spawned from this repo MUST NOT spawn subagents, teams, workflows, or any further agents. Parallelism is sized only by the orchestrating session (the main loop), which spawns every lane directly on Sonnet. Every Agent brief must state "Do NOT spawn subagents or teams." A lane that believes it needs parallel help reports back to the orchestrator instead.

## All PRs must have accurate OKF documentation updated.

There has been a problem with OKR docs being rushed and not updated appropriately.  Any PR lacking accurate and appropriate OKF documenation will be sent back.