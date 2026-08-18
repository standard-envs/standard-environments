---
id: 104
title: Launch a run from the platform — API to worker to Harbor, metered and attributed
spec: "§8.7, §5.5, §8.4a, §8.5, D10, D14"
depends_on: [014, 102]
estimate: M
---

## Context
The authoring loop this wave exists to build is *author → run → watch → fix*. Ticket 014 has
already shipped the durable HTTP front door that this ticket originally assumed was absent:
`POST /jobs` queues a stored task, `GET /jobs/{job_id}` reports durable status, the worker hands
it to Harbor, and restart recovery adopts the same child process. The credential work in 101
subsequently added explicit agent and judge roles plus validated per-job non-secret environment
rows.

The remaining gap is reach, not another API vocabulary. The workbench still uses an in-memory
`startRun`, and the existing job status does not expose trial ids or cancellation. Building a
parallel `/runs` resource now would violate the project's one-way-to-do-each-thing rule and make
every later stream and diagnostic choose between two identifiers.

So this ticket connects the browser to the existing job seam and completes the two missing job
operations. It is small in backend code and load-bearing in sequence: 105, 107, and 111 all need
a real job they can point at.

## Scope
In:
- Keep `POST /jobs` as the single submission contract. Extend its request only where 102's
  derived roster or 103's eligibility rule requires it; do not add `/tasks/{id}/runs`.
- Extend `GET /jobs/{job_id}` with trial ids once they exist, so a client can poll before the
  stream in 105 exists and recover after it drops.
- Add `POST /jobs/{job_id}/cancel`. `JobRunner.cancel` already exists and is unreachable; a run
  a contributor cannot stop is a bill they cannot stop.
- **Refusal reaches the person.** Preserve the existing 402/409 behavior and carry
  `CeilingDecision.reason` verbatim — "over budget" with no number is a support ticket.
- Credential injection and tier recording, per 101/103: the selected agent and judge credential
  ids use `job_credentials`; validated selectors use `job_env`; the resulting tier lands on the
  trial. No secret may travel through `job_env` or a generic JSON object.
- Cost estimation before submit. `estimated_usd` is currently caller-supplied. Give it one honest
  implementation — even a crude tokens×rate estimate — because a ceiling check against a
  caller-chosen zero is not a ceiling.
- Web: `startRun` becomes a real `POST /jobs` mutation through `web/src/data/client.ts`, with
  `GET /jobs/{id}` polled through TanStack Query. Remove the fixture mutation for this path; the
  module contract remains unchanged because the host data layer owns the seam.
- Visibility: preserve 014's existing query-layer check. A run may only launch against a task the
  caller can see, and an invisible task stays 404 rather than becoming a second authorization
  vocabulary.

Not in:
- Live output (105). This ticket ends at "a job id exists and its status is queryable".
- `--env gke` (D12). `LocalHarborRunner` is the adapter; the provider is a config value and
  changing it is not this ticket's work.
- Batch/matrix jobs across models (that is Harbor's `JobConfig` fan-out and a lab surface,
  not an authoring one). One task, one agent, one model, `n_attempts` allowed.

## Acceptance
```
uv run pytest services/api/tests/test_jobs_api.py services/worker/tests/test_durability.py -q
cd web && pnpm exec vitest run src/data/client.test.ts src/data/hooks.test.tsx
```
passes, including:
- `test_launch_enqueues_and_returns_job_id` — the existing `POST /jobs` returns 202 with a job id
  and creates one `job_submissions` row.
- `test_over_ceiling_is_refused_before_enqueue` — the response carries the reason string and
  `job_submissions` is empty. Assert the table, not just the status code.
- `test_cancel_stops_a_running_job`.
- `test_job_status_includes_trial_ids_after_ingest`.
- `test_run_on_an_invisible_task_is_404` — not 403.
- `test_credential_tier_lands_on_the_trial` — a BYO-launched run records the applicable
  `credential_source` value from the shared enum, not a ticket-local spelling.
- The web tests assert `startRun` issues HTTP to `POST /jobs`, polls `GET /jobs/{id}`, and no
  longer mutates the fixture store for this path.

```
uv run python -m ge_worker.main &
curl -s -XPOST -H 'X-Dev-User: dev-contributor' localhost:8000/jobs \
  -H 'content-type: application/json' \
  -d '{"task_id":"'$TASK'","agents":["oracle"]}' | jq -r .job_id
```
returns a job id; polling `GET /jobs/{id}` reaches `succeeded`, names the resulting trial id, and
`psql -U ge -d ge -c "select count(*) from trials where job_id = '<id>'"` returns 1.

Re-running against the same task produces a second job, not an error — authoring iterates.

## Notes
- Worker service: `services/worker/src/ge_worker/service.py:75` (`submit`), `:111`
  (`claim_and_launch`), `:161` (`poll`), `:259` (`resume`). The module docstring is explicit
  that scheduling, retries, and pass@k are Harbor's — a route that starts computing any of
  them means the seam slipped (D11).
- `JobSpec`: `packages/ge-core/src/ge_core/ports/runner.py:56`. `_child_env`:
  `packages/ge-core/src/ge_core/adapters/local_runner.py:87`.
- Meter: `packages/ge-core/src/ge_core/ports/meter.py:113` (`CostMeter`), `:124`
  (`check_ceiling` — documented as authoritative and side-effect free; a route must not
  reserve or debit through it).
- Existing router style to match: `services/api/src/ge_api/routers/trials.py:25`, whose
  docstring states the read-side rule (no scoring, no aggregation) that applies here too.
- The trial dir Harbor writes to is host-local — `logs_dir=self.paths.agent_dir` in
  `/Users/djb/Projects/datasets/harbor/src/harbor/trial/trial.py:845`. 105 depends on that
  fact, so do not move the output root without reading 105 first.

## Spec gap
§5.5 requires pre-flight cost enforcement and §8.7 item 4 calls estimating-before-start ours,
but neither says *how* to estimate. There is no per-model rate table anywhere in the spec and
no guidance on estimating an agentic run's token count from a task bundle. This ticket ships
a deliberately crude estimate and names it as such; a real one needs either historical
per-task trial data (which 110 starts collecting) or a lab-supplied ceiling.
