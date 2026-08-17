---
id: 104
title: Launch a run from the platform — API to worker to Harbor, metered and attributed
spec: "§8.7, §5.5, §8.4a, §8.5, D10, D14"
depends_on: [014, 102]
estimate: M
---

## Context
The authoring loop this wave exists to build is *author → run → watch → fix*. The middle step
has no front door. The durable job service is real — `JobService.submit`
(`services/worker/src/ge_worker/service.py:75`) checks the ceiling, `store.enqueue`
(`services/worker/src/ge_worker/store.py:53`) persists the job, `claim_and_launch` (`:111`)
hands it to Harbor, and `resume` (`:259`) survives a restart. But nothing HTTP-facing calls
any of it: `main.py:102-107` mounts health, bundles, tasks, trials, review, and catalog, and
no `runs` router exists. The workbench's own comment says as much —
`web/src/app/(app)/tasks/[id]/workbench.tsx:55`: "Stands in for POST /tasks/{id}/trials."

So this ticket is the seam, not the machinery. It is small in code and load-bearing in
sequence: 105, 107, and 111 all need a run they can point at.

## Scope
In:
- `POST /tasks/{task_id}/runs` — body carries agent, model, and optionally a rung (111) or
  gate mode (107). It builds a Harbor `JobConfig` for the task's stored bundle, resolves the
  caller's credential per 102, runs the pre-flight ceiling check, and enqueues through
  `JobService.submit`. Returns the job id immediately; this is not a synchronous run.
- `GET /runs/{job_id}` — status, plus the trial ids once they exist, so a client can poll
  before the stream in 105 exists and after it drops.
- `POST /runs/{job_id}/cancel` — `JobRunner.cancel` already exists
  (`packages/ge-core/src/ge_core/ports/runner.py`, `local_runner.py:203`) and is unreachable.
  A run a contributor cannot stop is a bill they cannot stop.
- **Refusal reaches the person.** `SpendRefused` (`ports/meter.py:141`) must surface as a
  402/409 carrying `CeilingDecision.reason` verbatim — the reason string exists precisely
  because "over budget" with no number is a support ticket (meter.py:99).
- Credential injection and tier recording, per 101/103: the resolved env map goes into
  `JobSpec.extra_env` and the tier is written to the trial's `credential_source`. A run
  launched with no credential and no balance is refused before the queue, not after.
- Cost estimation before submit. `estimated_usd` is already a parameter of
  `JobService.submit` and is currently whatever the caller passes. Give it one honest
  implementation — even a crude tokens×rate estimate — because the ceiling check is
  meaningless against a hardcoded zero, and §8.7 item 4 makes refusing beforehand ours.
- Web: `startRun` becomes a real mutation through `web/src/data/client.ts`, with the run's
  status polled through TanStack Query. The module contract does not change; the host's
  data layer does.
- Visibility: a run may only be launched against a task the caller can see (007). The check
  is in the query layer, not the route.

Not in:
- Live output (105). This ticket ends at "a job id exists and its status is queryable".
- `--env gke` (D12). `LocalHarborRunner` is the adapter; the provider is a config value and
  changing it is not this ticket's work.
- Batch/matrix jobs across models (that is Harbor's `JobConfig` fan-out and a lab surface,
  not an authoring one). One task, one agent, one model, `n_attempts` allowed.

## Acceptance
```
uv run pytest services/api/tests/test_runs.py services/worker/tests/test_durability.py -q
```
passes, including:
- `test_launch_enqueues_and_returns_job_id` — 202 with a job id, and one row in
  `job_submissions`.
- `test_over_ceiling_is_refused_before_enqueue` — the response carries the reason string and
  `job_submissions` is empty. Assert the table, not just the status code: a refusal that
  still queues is the failure mode worth a test.
- `test_cancel_stops_a_running_job`.
- `test_run_on_an_invisible_task_is_404` — not 403. A private task the caller cannot see
  must not be confirmed to exist (007).
- `test_credential_tier_lands_on_the_trial` — a BYO-launched run produces a trial with
  `credential_source = byo_subscription`.

```
uv run python -m ge_worker.main &
curl -s -XPOST -H 'X-Dev-User: dev-contributor' localhost:8000/tasks/$TASK/runs \
  -d '{"agent":"oracle","model":null}' | jq -r .job_id
```
returns a job id; polling `GET /runs/{id}` reaches `succeeded`, and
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
