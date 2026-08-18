---
id: 010
title: Run the validity gate server-side and persist the result
spec: "§3.4, §8.4b, §5.5, §8.7"
depends_on: [009]
estimate: M
---

## Context
The gate's two load-bearing checks — nop scores 0.0, oracle scores 1.0 — are only ever run
from the contributor's laptop today (`ng task validate`). Server-side, `nop_reward` and
`oracle_reward` are written as NULL by `_write_gate` and nothing ever fills them, so no task
in the index has actually been gated by us and `validity_gate_results.passed` is false for
every row. §3.4 requires a server-side re-run; the review queue is meaningless without it.

## Scope
In:
- A gate job kind the worker can run: given a `task_id`, materialise the bundle, run
  `harbor run -a nop` and `-a oracle` (n=1 each), and write `nop_reward`, `oracle_reward`,
  the exception counts from 009, and `checked_at`.
- Reuse the existing durable job machinery — `JobSubmission` + `store.claim/ack/nack` +
  `LocalHarborRunner`. Do not add a second queue.
- Pre-flight cost check via `CostMeter.check_ceiling`, same as any other job (§5.5). A gate
  run is metered work.
- Idempotent per digest: re-gating an unchanged digest updates the existing row rather than
  creating a second one; a task whose digest changed gets a fresh gate row and never
  inherits the old one.
- An API endpoint (or CLI subcommand) to enqueue a gate run for a task id, and the gate
  outcome exposed on `GET /tasks/{id}` using 009's read model.

Not in:
- The LLM quality check (`harbor check`) — it costs tokens and has its own model choice;
  keep `quality_check_passed` as-is this wave and note it.
- Gating all 480 apex tasks. That is a scale run; 015 gates one for real.

## Acceptance
Pick one small task that is known to pass (the spike probe under `docs/spike/a1` or a
`harbor`-scaffolded hello-world), ingest it, enqueue a gate run, and:
```
psql -U ge -d ge -c "select nop_reward, oracle_reward, nop_exceptions, oracle_exceptions, checked_at, passed from validity_gate_results where task_id = '<id>'"
```
must show `0 | 1 | 0 | 0 | <timestamp> | t` — with `passed` true only once the quality
check is also satisfied, so state explicitly in the PR which of the five checks were live.

```
uv run pytest services/worker/tests/ -q -k gate
```
includes `test_gate_job_writes_rewards_and_is_idempotent` (running it twice leaves one row
with the same values) and `test_void_gate_run_records_exceptions_not_zero` (a runner that
produces no reward file yields `nop_exceptions >= 1`, not `nop_reward = 0.0`).

## Notes
- Worker service: `services/worker/src/ge_worker/service.py` (`submit`, `claim_and_launch`,
  `poll`, `resume`). Queue store: `services/worker/src/ge_worker/store.py`.
- Runner port and local adapter: `packages/ge-core/src/ge_core/ports/runner.py`,
  `packages/ge-core/src/ge_core/adapters/local_runner.py`.
- The CLI already does exactly these two runs and reads the reward —
  `cli/src/ng_cli/main.py:239` (`_gate_runs`) and `:268` (`_score_with_agent`) — so the
  scoring logic is prior art to lift, not to invent. Keep one definition of "the main score"
  (`ng_cli/_harbor.main_score`) rather than a second one server-side.
- Apex tasks need the 20.6 GB `apex-agents-env:0.2.0` image present; a gate run against one
  of those is 015's problem, not this ticket's.

## Review

**Acceptance met, with one amendment.** The ticket's own psql block asks for
`passed = t`; it reads `f`, and it cannot read anything else this wave. See
"Amendments" below — the harvest predicted this and it is a defect in the
ticket, not in the gate.

A real gate run, end to end through the API and the worker, against a Harbor
0.21.0 scaffolded hello-world (`ge/gate-probe` v2: write `hello` to
`/app/out.txt`, pure-bash verifier, `ubuntu:24.04`, no network at run time and
no judge on either rung):

```
$ curl -X POST /bundles -H 'X-Dev-User: dev-contributor' -F bundle=@gate-probe.tar.gz
task_id      fc5e8de8-901c-4908-a6be-620b083a0f19
digest       sha256:2693526001977d003019d876f6e6b0e9e2e31fab65923cfdeb1e32cf701d9fe9
gate outcome not_run | canary true | schema true

$ curl -X POST /tasks/fc5e8de8-.../gate -H 'X-Dev-User: dev-contributor' -d '{"estimated_usd":0.10}'
{"job_id":"57e5535a-47cc-4ad3-aac9-a6ea07d6cb79","kind":"validity_gate","status":"pending","estimated_usd":0.1}

$ uv run python -m ge_worker.main
worker starting kinds=['harbor_run', 'validity_gate'] env=docker
launched job 57e5535a-... ref=14914 output=.ge-data/runs/57e5535a-.../jobs/57e5535a-...
gate run 57e5535a-... wrote task fc5e8de8-...: nop=0.0 oracle=1.0 outcome=checks_failed
job 57e5535a-... finished status=succeeded trials=2
```

The ticket's acceptance query, verbatim:

```
$ psql -U ge -d ge -c "select nop_reward, oracle_reward, nop_exceptions, oracle_exceptions, checked_at, passed from validity_gate_results where task_id = 'fc5e8de8-901c-4908-a6be-620b083a0f19'"
 nop_reward | oracle_reward | nop_exceptions | oracle_exceptions |          checked_at           | passed
------------+---------------+----------------+-------------------+-------------------------------+--------
          0 |             1 |              0 |                 0 | 2026-08-17 20:51:43.068309-04 | f
```

**Which of the five checks were live**, as the ticket asks: **four**.
`nop_reward` and `oracle_reward` are this ticket's, and both ran for real.
`canary_present` and `schema_valid` were already answered at ingest by
`_write_gate`. `quality_check_passed` is explicitly out of scope here, so it is
still `false` — and it is a conjunct of the generated `passed` column, which is
why `passed` is `f` beside four green checks.

```
$ psql -U ge -d ge -c "select canary_present, schema_valid, quality_check_passed, gate_error, gate_error_detail from validity_gate_results where task_id='fc5e8de8-...'"
 canary_present | schema_valid | quality_check_passed | gate_error | gate_error_detail
----------------+--------------+----------------------+------------+-------------------
 t              | t            | f                    |            |
```

The two trials landed in `trials`/`trial_rewards` through the existing ingest
path, which is where the gate then read its numbers from (harvest Q10.4):

```
 agent_name | task_name     | exception_type      agent_name | dimension | value
------------+---------------+---------------     ------------+-----------+-------
 nop        | ge/gate-probe |                     nop        | reward    |     0
 oracle     | ge/gate-probe |                     oracle     | reward    |     1
```

**Idempotency, in the real database.** A second gate run was queued through the
CLI (`uv run python -m ge_api.cli gate <task_id>`) and executed:

```
 gate_rows_for_task | gate_runs_for_task
--------------------+--------------------
                  1 |                  2
```

Two attempts, one verdict. `test_gate_job_writes_rewards_and_is_idempotent`
covers the stricter half — re-polling the *same* job leaves the row
byte-identical, `checked_at` included, because `checked_at` is taken from the
trials rather than the clock.

```
$ uv run pytest services/worker/tests/ -q -k gate
..............                                                           [100%]
14 passed, 39 deselected in 1.43s
```

```
$ make check                                          # exit 0
uv run ruff check .
All checks passed!
uv run ruff format --check .
228 files already formatted
uv run pytest packages services cli -q -m "not docker"
682 passed, 3 deselected, 1 warning in 26.34s
cd web && pnpm test
 Test Files  9 passed (9)
      Tests  148 passed (148)
```

The Python half is green: **682 passed, 3 deselected**. The web half is green
too — 019's two red `identity-store.test.ts` cases were fixed while this ticket
was in flight.

The one warning is alembic's pre-existing "Computed default on
`validity_gate_results.passed` cannot be modified", which 009 documented.

### The four blocking questions, resolved

- **Q10.1 — `main_score` cannot be reused as written.** Option A, as
  recommended, with one correction the harvest missed: `ge-cli` declared no
  dependency on `ge-core` at all, so a re-export was not free. `ge-core` is now
  a CLI dependency. That is a different thing from the pin the CLI's own comment
  refuses — it declines *harbor's* dependency tree, and `ge-core` is our
  contracts package with three pinned deps. `main_score` (and a new `NoMainScore`
  so an authoring defect is catchable) live in `ge_core.harbor.scoring`;
  `cli/src/ge_cli/_harbor.py` imports them, so the 011 collision is one import
  line and a deleted body. `read_reward` stayed in the CLI: it globs the
  filesystem for a `reward.json`, which is a contributor-laptop concern, and the
  server reads its numbers out of `trial_rewards` instead.

- **Q10.2 — one worker kind or two.** Option A. `WorkerSettings.kind: str` →
  `kinds: list[str] = ["harbor_run", "validity_gate"]`, threaded through
  `claim`, `adopt_running`, and `tick`. One dev process claims both;
  `GE_WORKER_KINDS='["validity_gate"]'` splits the pools without a code change,
  which is what the `kind` column was for. `JobService.submit` also gained a
  `kind` parameter — it was calling `store.enqueue` without one, so every job
  was `harbor_run` regardless of what the store supported (the harvest flagged
  this as an assumption; it was true).

- **Q10.3 — two runs, one submission.** Option A, and confirmed against real
  Harbor *before* any code was written rather than assumed: `JobConfig.agents`
  is a list, so `agents: [nop, oracle]` against one task path is one job, one
  handle, one `collect()`, two trials.

  ```
  $ harbor run -c probe-job.yaml --env docker
  adhoc • nop      Trials 1 | Exceptions 0 | Mean 0.000
  adhoc • oracle   Trials 1 | Exceptions 0 | Mean 1.000
  Total runtime: 12s
  ```

  So fan-out stays Harbor's (D11), the durable queue keeps modelling exactly
  one submission, and the estimate stays at M. Rungs are matched to trials by
  `TrialResult.agent_info.name`, which is Harbor's own vocabulary.

- **Q10.4 — do gate trials land in `trials`.** Yes, through the existing
  `ingest_job_result` path, and the gate writer then reads its two numbers back
  out of `trials`/`trial_rewards`. One ingest path, one set of numbers: a second
  reader of the same Harbor result is how the gate and the trial list start
  disagreeing about what a task scored. Cost attribution comes free with it
  (§5.5) — for this task both rungs are genuinely free, so the columns are NULL,
  which is the honest reading of "no model was driven".

### Decisions taken, and why

- **A migration was needed after all, and the harvest's "none" was right about
  what it examined.** 009 did add every column this ticket writes and `task_id`
  is already the primary key of `validity_gate_results`, so per-task idempotency
  is structural — all confirmed. What the harvest did not consider is that a
  gate job has to say *which task it is gating*, and `job_submissions` has no
  task and should not: a lab's job runs thousands of tasks, so a `task_id`
  column there would be NULL for the common case and wrong for the rest.

  Recovering it from the trials was the alternative and it fails exactly where
  it matters. `trials.task_id` is resolved from each trial's lock digest, so any
  run that produced trials is attributable for free — but a run where the
  harness died before a trial existed has no trials to read, and that is
  precisely when a `gate_error` has to be written. A void that cannot be
  attributed is a void that cannot be recorded, which would have left eight of
  009's nine labels unreachable from the only writer that can set them.

  So: `validity_gate_runs (job_id PK, task_id, digest, requested_at)`, revision
  `010a1b2c3d4e`. It also carries the digest the run was aimed at, which is the
  anti-race check the harvest wanted.

- **`down_revision = "017a1b2c3d4e"`, not `012a1b2c3d4e` as briefed.** The chain
  moved while this ticket was in flight: 017's migration entered the shared tree
  with `down_revision = 012a1b2c3d4e` (uncommitted when this was written, since
  committed as `9ec67fe`). Chaining onto 012 as briefed would have produced a
  second head and turned `test_exactly_one_alembic_head` red for every agent at
  once, which is the failure PROGRESS's R31 addendum describes. Chained onto the
  current head instead; `alembic heads` reads `010a1b2c3d4e (head)`, single.

- **The gate service lives in `ge_api`, not `ge_worker/gate.py` as the harvest's
  file map proposed.** It cannot live in the worker: the enqueue half is called
  from an API route, `ge-worker` depends on `ge-api`, and the reverse import is
  a cycle. Splitting it — enqueue in `ge_api`, recording in `ge_worker` — would
  put one feature in two packages with the shared vocabulary in neither. So
  `ge_api/services/gate.py` owns the whole thing and the worker calls into it,
  which is the same direction `ge_worker/ingest.py` already re-exports across.

- **`gate_error` is set whenever a rung could not answer, not only when the job
  produced no trials.** 009's column docstring reads "a harness-level failure
  that produced no trial at all", but all nine of its labels are *trial-level*
  causes — `RewardFileNotFoundError` is raised inside a trial, as are §8.4b's
  image, verifier, artifact, and judge failures. Read literally, the writer
  could only ever set `harness_error`. Read as "why the gate has no answer", the
  taxonomy works as designed and the exception counts stay the thing that says
  *which* rung voided. Taken the second way, with the reasoning attached to
  `_harness_failure`.

- **Exception classification is a substring table over Harbor's exception type
  names**, not an exhaustive mapping. We do not own that list and it will grow;
  an unrecognised type lands on `harness_error` with the type name in
  `gate_error_detail`, which is 009's own stated intent for the catch-all.

- **`checked_at` comes off the trials, not `now()`.** It is the time the
  evidence was produced, which makes re-recording one job a genuine no-op rather
  than a row whose only change is a clock reading — the property an
  at-least-once queue actually needs.

- **Bundles materialise at claim time, into a content-addressed cache**
  (`Settings.bundle_root`, keyed by `archive_digest`). The path is a pure
  function of content, so the job config is complete at enqueue and the worker
  only has to guarantee the bytes are present — no config rewriting, and a
  retry, a restart, or a second worker all cost at most one extra unpack. The
  reader tries the layer manifest first and falls back to the tarball, because
  `archive_digest` is documented as an address rather than a format and 005/006
  write manifests while an upload writes a tarball. `ingest_bundle`'s own
  docstring names this ("a store holding a mix can only be read by something
  that knows which is which"); this is that something.

- **`enqueue_gate_run` refuses before the runner is touched**, via a new
  `ge_core.ports.meter.enforce_ceiling` that `JobService.submit` now also calls.
  Two callers submit metered work and the refusal rule is written once, so the
  second cannot quietly become the one that checks something slightly different.

- **`POST /tasks/{task_id}/gate` is author-or-admin, 202.** Not "anyone who can
  read the task": after 007 every contributor can see the whole benchmark
  corpus, so read access would mean any contributor can queue 480 metered runs
  on someone else's bytes. Reviewers are deliberately excluded — a reviewer who
  wants a gate run asks the author, which keeps the spend attached to the owner.
  `SpendRefused` becomes 402, not 400: the request is well-formed and the caller
  is authorized, and budget is the one thing a client can act on.
  `ge-ingest gate <task_id>` is the operator's equivalent, because re-gating an
  imported corpus is an operator action over rows that binary already writes.

- **`estimated_usd` is never defaulted to zero.** `check_ceiling` with an
  estimate of 0.0 always allows, which would make the §5.5 pre-flight
  ceremonial. The API defaults to `ApiSettings.gate_estimated_usd` (0.25) and
  says in the comment that it is a placeholder awaiting a measured figure from
  015.

- **The test file is `services/worker/tests/test_gate_runs.py`, not
  `test_gate.py`.** 009 already owns `services/api/tests/test_gate.py`, the test
  directories carry no `__init__.py`, and pytest imports by basename — two files
  with one name is a collection error. `-k gate` selects both, which is what the
  acceptance command asks for.

### Amendments to the ticket

1. **The acceptance block cannot show `passed = t`, and asks for `f`.** Exactly
   as the harvest predicted: `passed` is a generated column including
   `quality_check_passed`, which this same ticket puts out of scope. The
   expected output is `0 | 1 | 0 | 0 | <timestamp> | f`, with the four live
   checks asserted individually — which is what the ticket's own next sentence
   asks for and what the evidence above provides.

2. **`docs/spike/a1` is not a task bundle** and could not be the acceptance
   task — it is four loose files (`probe.py`, `tests/*.toml`, a prompt) with no
   `task.toml`, `environment/`, or `solution/`. Used the ticket's stated
   alternative: a `harbor init`-scaffolded hello-world, authored down to a
   pure-bash verifier so both rungs are free and offline. The bundle is
   reproducible from the Review's description; it is not committed, because a
   fixture task in the repo would need an owner and a place, and 014's runbook
   is where that belongs.

3. **`010:60`'s reuse instruction needed a dependency edit, not just a move.**
   See Q10.1.

4. **This ticket does add a migration.** See "Decisions".

### Findings not fixed

- **`passing` is still unreachable, for the whole corpus.** 009 recorded this
  and it is now demonstrated rather than predicted: a task with four green
  checks and a real two-rung gate run reads `outcome = checks_failed` and
  `passed = false`, and `open_submission` refuses to submit a task whose gate
  has not passed. The review pipeline is closed end to end until the quality
  check lands. Not a 010 defect — 010 is the ticket that makes it visible with
  real numbers instead of NULLs.

- **Harbor 0.21.0 scaffolds a canary marker we do not recognise.** `harbor init
  --include-canary-strings` writes `harbor-canary GUID <uuid>`;
  `services/bundles.CANARY_MARKER` looks for `t-bench-canary`. The first ingest
  of the probe therefore read `canary_present = false` on a task that carries a
  canary in every file. Worked around in the evidence above by adding a
  `t-bench-canary` line and ingesting a v2, which is why the acceptance task is
  version 2. Nothing in 010 touches that check, and widening the marker is a
  one-line change to a file 003/006 own — but every task authored with a current
  Harbor will fail check 3 until someone makes it.

- **The void path has unit evidence, not a real container.** `nop_exceptions >=
  1` on a rung with no reward file, a thrown rung classified to
  `image_unresolvable`, and a rung that produced no trial at all are all covered
  by `test_gate_runs.py` against a fake runner. Producing a real void means
  authoring a task that crashes a container on purpose, which is 016's subject.

- **A gate run against an apex task is untried.** They need the 20.6 GB
  `apex-agents-env:0.2.0` and the oracle rung there does invoke a judge
  (`openai/gpt-5-mini`), so `OPENAI_API_KEY` becomes load-bearing on that rung
  and `estimated_usd = 0.25` becomes a number worth measuring. That is 015's,
  as the ticket says.

- **Materialisation sniffs the storage format by trying the manifest first.**
  Cheap for a hello-world, and it reads the whole blob into memory for a tarball
  before failing over — `LocalFileStorage._materialise_sync` does
  `json.loads(get_bytes(digest))`. On a large tarball that is a real cost. The
  fix is a format column on `tasks`, which needs a backfill across every row 005
  and 006 wrote; not worth it before 015 measures whether it matters.

- **A gate run whose bundle will not materialise nacks and retries**, and after
  `max_attempts` the job fails with nothing written to the gate row, which stays
  `not_run`. Honest but incomplete: a permanently unfetchable bundle should
  probably land `gate_error = harness_error`. Left alone because writing a void
  on the first transient storage blip is worse, and the right fix is a
  terminal-failure hook on the queue rather than a branch in the gate.

- **`services/api/openapi.json` regenerated** (24 paths; `GateRunRead`,
  `GateRunRequest`, and `POST /tasks/{id}/gate`). Still nothing in CI gates on
  it — 019's.

- **Shared-worktree caveat, again.** Every agent in this wave works in one tree
  on `main`, so `db/tables/tasks.py`, `schemas.py`, and `cli.py` carry more than
  one ticket's changes. 017 landed (`9ec67fe`) before this commit, so the
  alembic chain does resolve in isolation — but that was luck of ordering, not
  design, and the next migration should check the head rather than the brief.

## Review — amendment: the gate is a ladder, not a pair

The first cut ran both rungs concurrently in one Harbor job. That was wrong, and
it was wrong in a way the acceptance criteria could not catch, because a task
that passes produces identical output either way.

**The rungs are not equivalent.** nop is free: a do-nothing agent writes no
answer file, so a well-authored `tests/test.sh` short-circuits to a zero reward
without ever calling a judge. oracle is not: `solution/solve.sh` writes the gold
answer, the verifier grades for real, and any task with a rubric invokes one.
Running them together spends the paid rung on tasks the free rung has already
disqualified.

It is also the wrong shape, which matters more than the money. The gate exists
to establish that a task is in order *before a real agent runs* (SPEC 3.4) — and
oracle **is** a real agent. A task where doing nothing already scores is
measuring something other than the work, so grading the reference solution
against it answers no question; it confirms, at cost, a task we had already
ruled out.

So a gate is now a **ladder**: one job per rung, `oracle` queued only behind a
clean `nop`. The free rung is useful on its own — a whole corpus can be swept
for nothing, and only the survivors cost anything.

### Proof, against real containers

Two tasks. `ge/gate-probe` is the healthy hello-world from the original
evidence. `ge/nop-positive` is the same bundle with one line changed —
`tests/test.sh` writes reward 1.0 unconditionally, which is exactly the
authoring defect the nop rung exists to catch.

```
$ tail worker.log
gate nop rung 40c24452-... wrote task 958384ee-... (nop-positive): nop=1.0 oracle=None outcome=nop_positive
job 40c24452-... finished status=succeeded trials=1
queued oracle rung 43649a66-... for task fc5e8de8-... (gate-probe)
gate nop rung 27a929f9-... wrote task fc5e8de8-...: nop=0.0 oracle=None outcome=not_run (oracle queued)
job 27a929f9-... finished status=succeeded trials=1
launched job 43649a66-...
gate oracle rung 43649a66-... wrote task fc5e8de8-...: nop=0.0 oracle=1.0 outcome=checks_failed
job 43649a66-... finished status=succeeded trials=1
```

The broken task's ladder stops on the free rung. The healthy one climbs.

```
$ psql -U ge -d ge -c "select t.name, r.rung, j.status, (select count(*) from trials tr where tr.job_id=r.job_id) as trials from validity_gate_runs r join tasks t on t.task_id=r.task_id join job_submissions j on j.job_id=r.job_id where t.org='ge' order by t.name, r.requested_at"
     name     |  rung  |  status   | trials
--------------+--------+-----------+--------
 gate-probe   |        | succeeded |      2     <- pre-ladder run, rung NULL
 gate-probe   |        | succeeded |      2     <- pre-ladder run, rung NULL
 gate-probe   | nop    | succeeded |      1
 gate-probe   | oracle | succeeded |      1
 nop-positive | nop    | succeeded |      1     <- and no oracle row at all
```

```
$ psql -U ge -d ge -c "select t.name, g.nop_reward, g.oracle_reward, g.nop_exceptions, g.oracle_exceptions, g.checked_at, g.passed from ..."
     name     | nop_reward | oracle_reward | nop_exceptions | oracle_exceptions |          checked_at           | passed
--------------+------------+---------------+----------------+-------------------+-------------------------------+--------
 gate-probe   |          0 |             1 |              0 |                 0 | 2026-08-17 21:07:03.479438-04 | f
 nop-positive |          1 |               |              0 |                   | 2026-08-17 21:06:47.243724-04 | f
```

`nop-positive` has `oracle_reward` and `oracle_exceptions` NULL — not zero, not
a low score. The paid rung was never run, and the row says so.

Read model, over the API:

```
gate-probe     outcome=checks_failed  nop=0.0 oracle=1.0 passed=False
nop-positive   outcome=nop_positive   nop=1.0 oracle=None passed=False
```

```
$ uv run pytest services/worker/tests/ -q -k gate
19 passed, 39 deselected in 1.49s

$ GE_API_TEST_DATABASE_URL=...ge_test_010 make check          # exit 0
All checks passed!
228 files already formatted
687 passed, 3 deselected, 1 warning in 24.30s
 Test Files  9 passed (9)
      Tests  148 passed (148)
```

Python half green: **687 passed, 3 deselected** (+5 over the first cut, all
ladder tests). Web half green.

### Decisions this forced

- **Q10.3's answer is revised.** The empirical finding stands — `JobConfig.agents`
  is a list and Harbor fans out across it — but the right answer to "two runs,
  one submission" is **two submissions, sequenced**, not "express both in one
  config". The harvest framed the question as a modelling problem and every
  option it offered was about how to fit two runs into one row. The actual
  constraint was that the second run should often not happen at all. Fan-out
  within a rung is still Harbor's; the ladder sequences two *jobs*, which is our
  queue's job and not Harbor's (D11).

- **`validity_gate_runs.rung`**, migration `010b1c2d3e4f`, chained onto
  `010a1b2c3d4e`. Nullable, and NULL means one specific thing: a run recorded
  before the ladder existed, when one job carried both agents. Same treatment
  012 gave `contract_ok` — a backfill would have to invent a rung those rows
  never had, and inventing history to satisfy a NOT NULL is how an audit trail
  stops being one. `record_gate_result` still reads those rows correctly, and
  `test_a_pre_ladder_row_still_reads_both_rungs` keeps it that way.

- **`checked_at` marks a verdict, not activity.** This was the subtle one. Between
  the rungs, `oracle_reward` is NULL, and 009's read model reads a NULL
  `oracle_reward` with a non-NULL `checked_at` as `oracle_below_one` — a claim
  about a run that has not happened. Leaving `checked_at` NULL until the ladder
  is terminal makes that state report `not_run` instead, which is true: the gate
  has not finished. The alternative was adding a seventh outcome to 009's
  vocabulary, which would have meant editing 009's precedence table and its
  parity test for a state that is honestly just "not run yet".

- **A fresh nop clears the oracle columns.** Otherwise a task that has begun
  failing nop keeps last week's `oracle_reward = 1.0` sitting beside its new
  failure — a passing number attached to a task we just disqualified.

- **The ceiling is checked twice**: once at enqueue against the *whole ladder's*
  estimate (starting a ladder the caller cannot finish buys a half-gated task
  and a refusal later, when nobody is watching), and again at chain time against
  the rung that actually spends, because a balance moves. A refusal at chain
  time makes the gate `void` with `gate_error = harness_error` and the reason in
  the detail — it could not answer — rather than leaving it pending forever with
  nobody watching for a top-up.

- **`enqueue_gate_run` defaults to `rung=NOP`.** Asking for "a gate run" means
  asking for the ladder, and the ladder starts free. The oracle rung is queued
  by the recorder, never by a caller reaching past the ladder into the paid rung.

### Findings not fixed (amendment)

- **Re-polling a *nop* job after its ladder completed would clear the oracle
  answer and re-queue the paid rung.** Unreachable through the loop —
  `adopt_running` only returns jobs still `running`, and an acked job is
  `succeeded` — but it is a sharp edge, and `_repoll_rung` in the tests exists
  partly because it is. The clean fix is a ladder-generation stamp; not worth a
  column for a path the queue cannot take.

- **Both jobs of a ladder share a `submitted_at`.** They are written in one
  transaction and Postgres `now()` is transaction start, so ordering gate jobs
  by time is a coin flip. Nothing in the product orders them that way; the test
  helper selects by rung instead, and the note is here so the next person does
  not discover it via a flaky assertion.

- **The R31 amendment is adopted.** Everything above ran against
  `GE_API_TEST_DATABASE_URL=postgresql+asyncpg://ge:ge@localhost:5432/ge_test_010`.
  Creating it needed one step the new rule does not mention: the `ge` role has
  neither `CREATEDB` nor superuser, so the database has to be created by a
  superuser and then handed over (`alter database ge_test_010 owner to ge;
  alter schema public owner to ge`). Without the second statement every test
  errors at fixture setup with "permission denied for schema public", which
  looks exactly like the corruption the rule exists to prevent.
