# Runbook — one task through our own queue

Submit a job, watch a worker run it, see the trials land. This is the loop
everyone re-runs; it should not be reconstructed from source each time.

Everything below was run verbatim on 2026-08-17 (ticket 014). Real output is in
`.notes/tickets/014-worker-end-to-end-minimal.md` under `## Review`.

## 0. Environment

Native Postgres 18 on 5432, role `ge`, databases `ge` (development) and
`ge_test*` (suites). **No docker-compose — do not add one.** Docker itself is
required, because `harbor run --env docker` starts containers.

```
brew services start postgresql@18          # if it is not already up
psql -h localhost -U ge -d ge -c 'select 1'
docker info | head -3
```

State lives under `.ge-data/` in the working directory, never `~/.ge`, so two
checkouts cannot share a blob store:

```
.ge-data/blobs      the content-addressed store (layers, since 005)
.ge-data/bundles    bundles materialised for a runner, keyed by archive digest
.ge-data/runs       one directory per job: job.yaml, handle.json, harbor.log, jobs/
```

Deleting `.ge-data/bundles` is always safe — it is a cache keyed by content, so
the next claim re-materialises it. Deleting `.ge-data/runs` is **not**: it holds
`handle.json`, which is how a restarted worker finds a running job again.

## 1. The worker

```
uv run python -m ge_worker.main
```

It claims `harbor_run` and `validity_gate` by default
(`GE_WORKER_KINDS='["validity_gate"]'` splits the pools). On startup it
`resume()`s every job still marked running and adopts it — no relaunch. Stop it
with Ctrl-C or `SIGTERM`; in-flight `harbor run` children are deliberately left
alone, because they were started in their own session and the next worker picks
them up.

Running two workers at once is fine and is the normal deployment. The claim is
`FOR UPDATE SKIP LOCKED`, so they take different rows.

## 2. Submit a job

Either surface works and both go through the same `submit_task_job`.

**CLI** (operator, no session cookie):

```
uv run python -m ge_api.cli job-submit <task_id> --agent nop --estimated-usd 0.10
```

`--agent` repeats for Harbor's own fan-out; `--model` likewise; `--n-attempts`
passes straight through. `nop` and `oracle` drive no model, so leave `--model`
off for them.

**API** (a lab, or the web client):

```
uv run uvicorn ge_api.main:app --port 8000
```

If MinIO is not running, unset the S3 endpoint so bundle storage falls back to
the local store — otherwise startup fails on `localhost:9000`:

```
GE_API_S3_ENDPOINT_URL= uv run uvicorn ge_api.main:app --port 8000
```

```
curl -X POST localhost:8000/jobs \
  -H 'X-Dev-User: dev-lab' -H 'content-type: application/json' \
  -d '{"task_id":"<task_id>","agents":["nop"],"estimated_usd":0.10}'

curl localhost:8000/jobs/<job_id> -H 'X-Dev-User: dev-lab'
```

202 with a `job_id`. Nothing has run yet: the response is a receipt for a
durable row, and `external_ref` stays null until a worker launches Harbor.

### Finding a task id

```
psql -h localhost -U ge -d ge -c \
  "select task_id, org, name, version from tasks where org='ge' order by name"
```

`ge/gate-probe` v2 is the cheap one to use — a Harbor 0.21.0 hello-world on
`ubuntu:24.04` with a pure-bash verifier, no judge on either rung, about 14
seconds end to end.

## 3. Watch it

```
psql -h localhost -U ge -d ge -c \
  "select job_id, status, external_ref, attempts, started_at, finished_at
     from job_submissions where kind='harbor_run' order by submitted_at desc limit 1"
```

Harbor's own log for a job is `.ge-data/runs/<job_id>/harbor.log`, and its
output — `result.json` included — is `.ge-data/runs/<job_id>/jobs/<job_id>/`.

Trials, once the job is `succeeded`:

```
psql -h localhost -U ge -d ge -c \
  "select t.agent_name, t.task_name, r.dimension, r.value
     from trials t left join trial_rewards r on r.trial_id = t.trial_id
    where t.job_id = '<job_id>'"
```

## 4. What costs money, and what does not

`nop` is **free**. A do-nothing agent writes no answer file, so a well-authored
`tests/test.sh` short-circuits to a zero reward without ever calling a judge —
which is why the validity gate runs it first (010).

`oracle` is **not free** on any task with a rubric: `solution/solve.sh` writes
the gold answer, the verifier grades for real, and the judge is invoked. Every
apex task is judged (`openai/gpt-5-mini`). Prove things on the free rung.

The pre-flight refusal is the only point at which spend can still be refused
(SPEC 5.5). It is off by default — `NoopCostMeter` with no ceiling allows
everything — so to exercise it, configure one:

```
GE_METER__DEFAULT_MAX_JOB_USD=1.00 GE_METER__DEFAULT_BALANCE_USD=5.00 \
  uv run python -m ge_api.cli job-submit <task_id> --agent oracle --estimated-usd 500
# error: estimated $500.00 exceeds the per-job ceiling of $1.00   (exit 2)
```

Over HTTP the same refusal is a **402**, not a 400: the request was well-formed
and the caller was authorized; what was missing is budget.

Nothing is enqueued by a refused submission. Check it rather than trusting it —
`select count(*) from job_submissions` before and after.

## 5. Restart survival

The claim is: a deploy costs one poll interval, not a duplicated run. To see it:

```
# 1. submit, then wait for the worker to launch harbor
psql -h localhost -U ge -d ge -tAc \
  "select external_ref from job_submissions where job_id='<job_id>'"

# 2. kill the worker -- NOT the harbor child, which runs start_new_session
kill -9 $(pgrep -f 'ge_worker.main' | head -1)

# 3. the child is still there
ps -p <external_ref>

# 4. start a replacement
uv run python -m ge_worker.main
```

The replacement logs `resumed 1 running job(s)` and **never** logs `launched
job` for it. Afterwards `external_ref` is unchanged, `attempts` is unchanged,
and `.ge-data/runs/<job_id>/jobs/` holds exactly one directory. Those four
facts, not "the job finished", are what distinguishes adoption from a relaunch.

`pkill -f 'python -m ge_worker.main'` does **not** match a worker started
through `uv run` — the process reads `python3 -m`. Use `pkill -f ge_worker.main`.

The same guarantee is pinned by a test that kills a real worker process:
`services/worker/tests/test_restart.py`.

## 6. Gate runs

A validity gate run is the same machinery with `kind='validity_gate'` and a
ladder on top (010):

```
uv run python -m ge_api.cli gate <task_id> --estimated-usd 0.25
```

nop runs first and free; oracle is queued only behind a clean nop.

## 7. Cleaning up

```
pkill -f ge_worker.main
rm -rf .ge-data/bundles                # safe: a content-addressed cache
```

Leave `.ge-data/runs` alone while anything is running.
