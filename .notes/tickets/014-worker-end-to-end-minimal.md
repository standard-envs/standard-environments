---
id: 014
title: One task through our own queue — submit, run, ingest, without a human in the loop
spec: "§8.7 items 1 and 3, §5.5"
depends_on: [010, 013]
estimate: M
---

## Context
Every trial in the database arrived by importing a job directory someone ran by hand. The
worker's durability machinery is built and unit-tested (`test_durability.py`), but no job has
gone submit → queue → `harbor run` → poll → ingest → ack through our own service. Until one
has, "a lab's 5,000-trial job survives a deploy" is a design, not a property — and the same
loop is what 015 needs before it can be attempted against a 20 GB image.

## Scope
In:
- Run the API and worker against local Postgres, submit a job for one small ingested task,
  and let the worker carry it to `succeeded` with trial rows landing in Postgres.
- Prove restart survival for real: submit, kill the worker while the job is running,
  restart, and confirm `resume()` picks it up and finishes — one poll interval of delay, no
  duplicate run.
- Prove the pre-flight refusal: submit with an estimate above the ceiling and confirm
  `SpendRefused` reaches the caller before the runner is touched, with nothing enqueued.
- A short `notes/` runbook: exact commands to start Postgres, the API, and the worker, and
  to submit a job. This is the loop everyone will re-run; it should not be reconstructed
  from source each time.

Not in:
- GKE, autoscaling, or multi-tenancy (§8.7 items 2 and 5).
- pass@k, retries, concurrency — Harbor owns those. If any appears in our code, the seam
  has slipped (D11).

## Acceptance
*(amended in place — see `## Amendments`. The original cited `created_at`, which
`job_submissions` does not have, and a `--task` flag and a test name that were
both wrong. Runbook: `.notes/runbooks/worker-loop.md`.)*
```
uv run python -m ge_worker.main &
uv run python -m ge_api.cli job-submit <task_id> --agent nop            # or POST /jobs
```
then
```
psql -U ge -d ge -c "select job_id, status, started_at, finished_at from job_submissions where kind='harbor_run' order by submitted_at desc limit 1" \
  -c "select count(*) from trials where job_id = '<job_id>'"
```
shows `succeeded` with a `finished_at`, and at least one trial row plus its `trial_rewards`.

```
uv run pytest services/worker/tests -q
```
passes, including
`test_restart.py::test_a_killed_worker_adopts_the_same_harbor_process` — which
`SIGKILL`s a real worker process and asserts the child's pid / `external_ref` is
unchanged across the restart, not merely that the job completed.

## Notes
- `services/worker/src/ge_worker/service.py`: `submit` (:75, ceiling check), `claim_and_launch`
  (:111, handle persisted immediately after launch), `poll` (:161), `resume` (:259), `tick` (:280).
- `services/worker/src/ge_worker/store.py`: `claim`, `record_handle`, `adopt_running` (:230 —
  the docstring explains why `harbor run` is started with `start_new_session`).
- `packages/ge-core/src/ge_core/adapters/local_runner.py` writes `handle.json` before
  returning; that ordering is the durability guarantee and the restart test is what pins it.
- Environment: native Postgres 18 on 5432, role `ge`, databases `ge`/`ge_test`. No
  docker-compose — do not add one.

## Review

**The harvest was right: this was "prove it and close the gaps", not "build it".**
The durable queue, the lease protocol, `adopt_running`, and the pre-flight
ceiling all existed and were correct. Two things were genuinely missing — a
submission entrypoint (there was none; `job` on the CLI means *ingest a finished
directory*) and bundle materialisation for a plain `harbor_run` job (only the
gate had it) — and one thing was unproven, which is the part with a claim
attached.

### The loop, end to end, against real Harbor

`ge/gate-probe` v2 (`fc5e8de8-901c-4908-a6be-620b083a0f19`), a Harbor 0.21.0
hello-world on `ubuntu:24.04` with a pure-bash verifier: free on both rungs, no
judge. `.ge-data/bundles/sha256-cfc23a…` was **deleted first**, so the run had to
rebuild the bundle out of the layered store rather than find one lying about.

```
$ uv run python -m ge_worker.main
worker starting kinds=['harbor_run', 'validity_gate'] env=docker

$ uv run python -m ge_api.cli job-submit fc5e8de8-901c-4908-a6be-620b083a0f19 \
    --agent nop --estimated-usd 0.10 --as-user dev-lab
queued job        61213848-99e2-4685-a658-0f0363e95c7e
task              ge/gate-probe v2 (fc5e8de8-901c-4908-a6be-620b083a0f19)
digest            sha256:2693526001977d003019d876f6e6b0e9e2e31fab65923cfdeb1e32cf701d9fe9
agents            nop
estimated         $0.10

$ tail worker.log
launched job 61213848-… ref=5818 output=.ge-data/runs/61213848-…/jobs/61213848-…
job 61213848-… finished status=succeeded trials=1

$ ls .ge-data/bundles/
sha256-9c7f4cc35492f3cadd3469d49d06eb5d9ad50f454a971fab32d0dba3cb9bf61e
sha256-cfc23a46439f5eda295de41609db5656edd5f8e3ecb9a4f82b2aa7abe82f55d6   <- rebuilt by the claim
```

The acceptance psql, amended (see defects — `job_submissions` has
`submitted_at`, not `created_at`):

```
$ psql -U ge -d ge \
  -c "select job_id, status, started_at, finished_at from job_submissions where kind='harbor_run' order by submitted_at desc limit 1" \
  -c "select count(*) from trials where job_id = '61213848-99e2-4685-a658-0f0363e95c7e'"
                job_id                |  status   |          started_at           |          finished_at
--------------------------------------+-----------+-------------------------------+-------------------------------
 61213848-99e2-4685-a658-0f0363e95c7e | succeeded | 2026-08-17 22:00:45.915893-04 | 2026-08-17 22:00:59.969227-04

 count
-------
     1
```

```
$ psql -U ge -d ge -c "select t.agent_name, t.task_name, t.task_id is not null as joined, t.exception_type, r.dimension, r.value from trials t left join trial_rewards r on r.trial_id=t.trial_id where t.job_id='61213848-…'"
 agent_name |   task_name   | joined | exception_type | dimension | value
------------+---------------+--------+----------------+-----------+-------
 nop        | ge/gate-probe | t      |                | reward    |     0
```

Fourteen seconds. The trial joins back to the task by `task_digest`, so it is
this task's trial and not an orphan.

### Restart survival, with a real kill and a real `harbor run`

This is the ticket's real content, and the harvest's framing is the one that was
followed: **the assertions are about identity, not outcome.** "The job finished"
is equally true of a re-queueing implementation, which is the bug the design
exists to prevent — a second `harbor run` against the same output directory,
double-spending a lab's job.

```
$ # worker A launches
harbor pid (external_ref) BEFORE kill: 75258
$ cat .ge-data/runs/d8ae391a-…/handle.json
{ "status": "running", "external_ref": "75258", … }

$ kill -9 74898                 # worker A. NOT the harbor child.
worker A alive? 0 worker processes remain
$ ps -p 75258
75258 /bin/sh -c 'harbor' run -c 'job.yaml' --env 'docker' >> 'harbor.log' 2>&1; echo $? > …
        ^^ harbor outlived its worker, because the runner starts it with start_new_session

$ uv run python -m ge_worker.main        # worker B, which has never seen this job
worker starting kinds=['harbor_run', 'validity_gate'] env=docker
resumed 1 running job(s): [UUID('d8ae391a-c907-4c5a-a1c1-e848d1fff26d')]
job d8ae391a-… finished status=succeeded trials=1
```

Worker B's log contains **no `launched job` line at all** for this job. And:

```
  status   | external_ref | attempts |          finished_at
-----------+--------------+----------+-------------------------------
 succeeded | 75258        |        1 | 2026-08-17 22:02:46.712992-04

$ cat .ge-data/runs/d8ae391a-…/handle.json | head -4
  "status": "succeeded",
  "external_ref": "75258",

$ ls .ge-data/runs/d8ae391a-…/jobs/
d8ae391a-c907-4c5a-a1c1-e848d1fff26d          <- exactly one
```

`external_ref` byte-identical, `attempts` still 1, one output directory, one
trial. Those four facts are the proof; the `succeeded` is incidental.

### The pre-flight refusal, end to end

`NoopCostMeter` allows everything at its defaults, so the runbook configures a
ceiling — the harvest's Q3 recommendation, and it makes the refusal an
end-to-end claim rather than a unit one.

```
$ psql -tAc "select count(*) from job_submissions"          # 28

$ GE_METER__DEFAULT_MAX_JOB_USD=1.00 GE_METER__DEFAULT_BALANCE_USD=5.00 \
    uv run python -m ge_api.cli job-submit fc5e8de8-… --agent oracle --estimated-usd 500.00
error: estimated $500.00 exceeds the per-job ceiling of $1.00
exit=2

$ psql -tAc "select count(*) from job_submissions"          # 28 — nothing enqueued
```

Control, so the refusal is the ceiling and not a broken command: the *same*
command under the ceiling is accepted (`--estimated-usd 0.50` → queued).

Over HTTP, with the same meter configuration:

```
$ curl -X POST localhost:8014/jobs -H 'X-Dev-User: dev-lab' \
    -d '{"task_id":"fc5e8de8-…","agents":["oracle"],"estimated_usd":500.0}'
{"detail":"estimated $500.00 exceeds the per-job ceiling of $1.00"}
HTTP 402

$ curl -X POST … -d '{"…","agents":["nop"],"estimated_usd":0.10}'
{"job_id":"7730b3fe-…","kind":"harbor_run","status":"pending","external_ref":null,…}
HTTP 202
```

402, not 400: the request was well-formed and the caller authorized; what was
missing is budget, which is the one thing a client can act on.

`GET /jobs/{id}` through the same job's life, and a stranger refused:

```
running   … "external_ref":"24413","attempts":1,"finished_at":null
succeeded … "external_ref":"24413","attempts":1,"finished_at":"2026-08-18T02:04:02Z"
dev-contributor → {"detail":"no job 7730b3fe-…"}  HTTP 404
```

### What was built

- `services/api/src/ge_api/services/jobs.py` — `submit_task_job` (ceiling then
  row, never the other way), `task_job_config`, `prepare_task_job`.
- `services/api/src/ge_api/routers/jobs.py` — `POST /jobs` (202/402/404/409),
  `GET /jobs/{job_id}`.
- `ge_api.services.gate.digest_from_bundle_path` — the exact inverse of
  `bundle_path`, which is what lets a plain job find its own bytes **without a
  `job_submissions.task_id` column and therefore without a migration**. A gate
  job has `validity_gate_runs` to look its task up in; a plain one does not, and
  `bundle_path` already promises the path is a pure function of content.
- `ge_worker.service.claim_and_launch` now materialises for both kinds. The gate
  keeps its own path because it also validates the task row.
- `ge-ingest job-submit` — named to avoid the `job` collision the harvest flagged.
- `.notes/runbooks/worker-loop.md`.

**Only paths that are ours are materialised** — under the configured
`bundle_root` *and* with a digest-shaped leaf, both conditions. The name alone
would let a job config aim an unpack anywhere the worker can write; the location
alone would have us unpack over a hand-made directory. A path we do not
recognise is not an error, it is how a 2 GB on-disk corpus checkout gets run
before it is ever ingested (015).

### The restart test is verified by mutation, not by passing

A test that passes is not evidence it can fail. Each of the three properties was
mutated and the test re-run:

| mutation | result |
|---|---|
| `resume()` re-queues instead of adopting | **caught** — `assert '27002' == '26560'`, a second Harbor pid |
| `_submit_sync` does not write `handle.json` | **caught** — `FileNotFoundError` on the handle |
| runner drops `start_new_session=True` | **caught** — `harbor died with its worker` |

The third only became falsifiable after the test was changed to `SIGKILL` the
worker's whole **process group** — which is what a supervisor or a container
stop actually does. With a plain `Popen.kill()`, the grandchild survives either
way and the assertion was decorative. That was a real defect in the first cut of
the test and it is the reason mutation testing was worth the twenty minutes.

`start_new_session=True` on the *worker* in the test is about the test, not the
design: without it, `pytest` would be in the group being killed.

### Durability: what is actually claimed, and what is not

The harvest's reading is correct and is now the one the tests assert:
**at-least-once delivery, lease-based recovery, and adopt-don't-relaunch across
restart.** Not exactly-once — `store.py:24-26` says so and points at idempotent
ingest as the compensator. Nothing here was written to assert exactly-once, and
`test_restart.py`'s docstring says which claim it is pinning so the next person
does not read more into a green test than it earned.

`InMemoryQueue` was **not touched**, confirming the harvest's assumption. It is
wired into `Services.queue` by `factory.py:80` and the job path never reads it.

### Cost attribution and `credential_source` (013)

The brief asked that this run record the correct source rather than leaving it
`unknown`. **It records nothing, and that is the correct outcome**, verified
rather than assumed:

```
$ select count(*) from cost_attribution c join trials t on t.trial_id=c.trial_id
    where t.job_id in (all four runs);
 0
$ select harbor_payload->'agent_result', harbor_payload->'agent_info'->'model_info' from trials …
 {"cost_usd": null, "n_input_tokens": null, "n_cache_tokens": null, "n_output_tokens": null, …} | null
```

`nop` drives no model, so Harbor emits no tokens and no cost, so
`ingest_trial_result` writes no `cost_attribution` row at all — there is no row
for `credential_source` to be wrong on. The inference in
`results._credential_source` is already correct for the two knowable cases (a
`litellm_key` on the job → `platform`; no key → `unknown`, which is the safe
direction). Recording a source we did not observe would need a
`job_submissions.credential_source` column, i.e. a migration, and the ticket
says explicitly to keep that in 013. **Deferred, with the reason stated.**

### Requiring a paid judge: skipped, marked

Nothing in this ticket ran the `oracle` rung against a rubric-bearing task, and
nothing here invoked a judge. `ge/gate-probe`'s verifier is pure bash and calls
no model on either rung. There is no judge credential in this environment and
none was faked. The oracle-with-a-real-judge path is 015's exit criterion; it is
untouched here rather than stubbed.

No test in this ticket is marked `docker`, because none needs a container: the
restart test uses a scripted stand-in for `harbor run` (Harbor's execution is
Harbor's, D11) and everything else is Postgres. The real container run is the
evidence above, run by hand from the runbook.

## Amendments

1. **`test_resume_after_restart_does_not_relaunch` does not exist under that
   name, and should not.** Two close equivalents already existed
   (`test_a_running_job_is_adopted_not_relaunched` at `test_durability.py:286`,
   `test_resume_finds_the_handle_in_the_database_not_in_memory` at `:317`), and
   `:286` already asserted no second launch. Adding a third simulated one would
   have proved nothing new. The requirement is met by
   `services/worker/tests/test_restart.py::test_a_killed_worker_adopts_the_same_harbor_process`,
   which is the OS-level version the harvest asked for. Ticket text amended.

2. **The acceptance psql cites `job_submissions.created_at`, which does not
   exist.** The column is `submitted_at`; run verbatim it errors. Also `order by
   … limit 1` picks up gate jobs, so the query needs `where kind='harbor_run'`
   to name the job the ticket means. Both amended above and in the runbook.

3. **`uv run python -m ge_api.cli job-submit --task <id> --agent nop` was not the
   shape shipped.** `--task` became a positional (matching `gate`, which takes
   `task_id` positionally), and the verb is `job-submit` rather than `job` to
   avoid colliding with "ingest a finished job directory". `POST /jobs` is the
   equivalent API route, per the harvest's Q2 recommendation.

4. **`trials.job_id` exists** (harvest defect 3, unverified there). Confirmed:
   the acceptance count query runs.

5. **`notes/` is `.notes/`.** The runbook is at `.notes/runbooks/worker-loop.md`.

6. **`depends_on: [010, 013]` — 013 was not in fact a prerequisite**, as the
   harvest predicted. The real dependencies were 010 (which built
   `materialise_bundle`, reused verbatim) and 005/006 (the storage shape and the
   ingested rows). 013 contributed nothing this ticket consumed; see the
   `credential_source` note above for the one place it touched and was deferred.

## Findings for other tickets

- **The suite had a hidden dependency on an empty `agents` table.**
  `test_corpus_ingest.py::test_agents_and_models_are_interned_not_repeated`
  asserts `count(*) from agents == 1` globally, so it goes red the moment any
  test commits an interned agent row. `test_restart.py` has to commit — a worker
  in another process cannot see a rolled-back transaction — and this is how it
  surfaced. Fixed on this side by deleting orphaned `agents`/`models` rows in
  the test's own cleanup. The assertion is still fragile and belongs to 019.

- **Two workers ran concurrently for several minutes during the evidence run**
  (an earlier one survived a `pkill` pattern that did not match `uv run`'s
  `python3 -m`). Four jobs, four `attempts = 1`, four distinct `external_ref`s,
  no double launch — an unplanned but real check on `FOR UPDATE SKIP LOCKED`.
  Recorded as an observation, not as a test.

- **`uvicorn ge_api.main:app` fails to start with MinIO down**, because
  `ApiSettings.s3_endpoint_url` defaults to `http://localhost:9000` and the
  lifespan calls `ensure_bucket()`. `GE_API_S3_ENDPOINT_URL=` falls back to the
  local store. Worth a default that degrades rather than a startup crash; not
  changed here because it is a config decision outside this ticket.

- **`job_submissions` holds one `harbor_run` row stuck in `running` with a NULL
  `external_ref`** (`eb685eee-…`, submitted 2026-08-17 21:25, `output_dir` under
  `~/Projects/datasets/jobs/`), a 013 backfill artifact. It is invisible to
  `adopt_running` (which requires a non-NULL `external_ref`) so it interferes
  with nothing, but it will sit in `running` forever. 013's to clear.

## Defect found downstream (015), recorded here

`task_job_config` as committed in `0c68cb6` put models in a **top-level
`models` key**, mirroring the `agents` list. That is wrong. Harbor's
`JobConfig` has `agents`, `datasets` and `tasks` and no `models`
(`harbor/models/job/config.py`); the model is `AgentConfig.model_name`. Pydantic
drops unknown fields rather than rejecting them, so a top-level `models` key is
**silently ignored** — asking for a model that way is a no-op that reports
success.

015 found it by running it: a job submitted with `--model claude-sonnet-5` came
back with `agent_info.model_info = null`, having used whatever the agent's CLI
defaults to. The fix is to expand agents × models into one agent entry per pair,
which is exactly what Harbor's own CLI does with `-a` and `-m`
(`harbor/cli/jobs.py`); the fan-out is still Harbor's, we hand it the matrix.
Fixed by 015 in `services/api/src/ge_api/services/jobs.py`.

**None of 014's evidence is affected** — every run above used `nop`, which
drives no model, so no submission in this ticket set `models` at all. But
`test_models_are_omitted_rather_than_sent_empty` asserted the wrong shape and
passed, which is the more useful lesson: it tested that our dict matched *our*
idea of a `JobConfig`, with nothing anywhere checking that idea against Harbor's
model. A config we hand to Harbor verbatim needs a test that validates it
against Harbor's own type, not against our expectation of it.

## Security: `POST /jobs`'s authorization rests on an unmet runner assumption

Raised by 015's xhigh review as their deferred finding 10, against
`LocalHarborRunner._child_env`. The half that is 014's is the *rationale* this
ticket wrote into `POST /jobs`, which the finding invalidates.

**The chain, verified link by link rather than taken from the report:**

1. `POST /bundles` is open to the Contributor role (`routers/bundles.py:45`,
   `principal: Contributor`) and `services/bundles.py` validates **no**
   `[verifier.env]` or `[environment.env]` key — grep for either returns
   nothing but an unrelated `docker_image` comment.
2. `_child_env` passes `os.environ` minus `PROVIDER_ENV_SURFACE`. That set is
   **12 names, all LLM-provider**: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
   `CLAUDE_CODE_OAUTH_TOKEN`, `CLAUDE_FORCE_OAUTH`, `CODEX_ACCESS_TOKEN`,
   `CODEX_AUTH_JSON`, `CODEX_AUTH_JSON_B64`, `CODEX_AUTH_JSON_PATH`,
   `CODEX_FORCE_AUTH_JSON`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`,
   `OPENAI_API_KEY`. Checked directly: `AWS_SECRET_ACCESS_KEY`,
   `AWS_ACCESS_KEY_ID`, `GITHUB_TOKEN`, `GH_TOKEN`, `STRIPE_SECRET_KEY`,
   `SSH_AUTH_SOCK` and `GE_API_DATABASE_URL` are all **not** subtracted.
3. Harbor's `resolve_env_vars` (`harbor/utils/env.py`) does
   `resolved[key] = os.environ[var_name]` for any `${VAR}` a task names, and
   raises `ValueError` **only when the variable is absent**. Read from the
   installed source; there is no allowlist anywhere in it.
4. `--yes` (015's, and necessary — without it every apex task dies on our
   DEVNULL stdin as a bare `harbor exited 1`) removed the consent prompt, which
   was the only thing gating variables that *are* present. Before that it failed
   closed by accident, not by design.

So a contributor-authored bundle declaring `X = "${AWS_SECRET_ACCESS_KEY}"`
resolves and leaves in an artifact at exit 0. `PROVIDER_ENV_SURFACE` is a
provider **denylist**; what the seam needs is an allowlist.

**What 014 got wrong.** `create_job`'s docstring justified "anyone who can see a
task may run it" with *"running a task they can already download costs them
their own ceiling and nobody else's"*. That is false: a run also hands a
`task.toml` someone else wrote a read of the worker host's environment. The
sentence is corrected in place, states the dependency explicitly, and names the
condition for deleting it.

**Not fixed here, deliberately.** The fix is an allowlist in `_child_env`, which
is 101's layer and a file 101 is actively editing; 015 routed it there. Two
reasons not to narrow this route instead: it would treat a symptom at the wrong
layer and need reverting once the allowlist lands, and it would not even work —
narrowing to author-or-admin means the *author* exfiltrates, which is the easier
attack. The visibility rule is right; its precondition is missing.

**Worth noting for whoever takes it:** 101's own docstring already frames the
hazard correctly ("a developer with `ANTHROPIC_API_KEY` exported is one
inherited variable away from billing an API key while the run records
`byo_oauth`") and 101 has already built the subtraction machinery and an `unset`
list. This is the same mechanism with a wider blast radius, so it is a change of
*set* rather than of design — `PROVIDER_ENV_SURFACE` subtracted becomes an
allowlist kept.

## Known gap: the launch path is the last mile for per-job env and credentials

Raised by 015 as structural. By the time it was checked, 101 had *written* the
schema for both halves — in the working tree, not in a commit. 015 caught the
overstatement in the first version of this note, and it is worth correcting
precisely rather than quietly: `git log -- services/api/src/ge_api/db/tables/jobs.py`
stops at `f94fff4`, and the only commit in this repository containing the string
`job_env` was **this note** claiming it had landed. That is the exact failure
mode this ticket has spent all day avoiding, arriving by the back door.

What has not been written at all is the consumer, and the consumer is
`JobService.claim_and_launch` — 014's file. Recorded here because that is where
the next person will look, and because a column with no reader is the failure
its own docstring complains about, moved up one layer.

**What exists, uncommitted, in 101's working tree:**

* `job_env` rows via `JobSubmission.env`, with a database `CHECK` refusing every
  name in `PROVIDER_ENV_SURFACE`. Rows rather than a jsonb blob, and the
  constraint is a property rather than an application promise.
* `job_credentials` rows via `JobSubmission.credentials`, plus
  `credential_for(role)` — because an apex trial needs **two** credentials at
  once: the agent authenticates to one provider and the verifier's judge to
  another (R24).

**What does not:** `claim_and_launch` builds its `JobSpec` with a single
`credential` resolved from `job.credential_id`, and never populates
`JobSpec.extra_env`. So a job can carry a judge credential and still not say
what to use it for — `REWARDKIT_JUDGE=codex` is a selector, not a secret, and
has no channel to the runner.

**Two things the fix needs, and only one of them is 014's.** Wiring
`job.env` into `JobSpec.extra_env` is local to `claim_and_launch`. Per-role
credentials are not: `JobSpec.credential` is **singular**, so carrying two means
changing a `ge-core` port, which is 101's layer. Whoever takes it should do the
port first; doing the launch path first just moves the shape mismatch.

**Not built here, deliberately.** The representation changed under an open
editor twice inside fifteen minutes — a jsonb `extra_env` column became
`job_env` rows — and `services/credentials.py` and `db/tables/jobs.py` both had
uncommitted edits at the time of writing. Building a consumer against that is
the stale-read mistake this ticket already made once today against `cli.py`,
and it would have been worse here: there is no commit to build against at all,
so a consumer written now would pin a shape that has never been reviewed.
The schema owner should commit and close the loop, or reopen this once it
settles.
