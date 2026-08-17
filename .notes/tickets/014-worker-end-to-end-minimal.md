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
```
# runbook commands, whatever they end up being
uv run python -m ge_worker.main &
uv run python -m ge_api.cli job-submit --task <task_id> --agent nop     # or the API route
```
then
```
psql -U ge -d ge -c "select job_id, status, started_at, finished_at from job_submissions order by created_at desc limit 1" \
  -c "select count(*) from trials where job_id = '<job_id>'"
```
shows `succeeded` with a `finished_at`, and at least one trial row plus its `trial_rewards`.

```
uv run pytest services/worker/tests -q
```
passes, including `test_resume_after_restart_does_not_relaunch` — assert the child process
id / `external_ref` is unchanged across the restart, not merely that the job completed.

## Notes
- `services/worker/src/ge_worker/service.py`: `submit` (:75, ceiling check), `claim_and_launch`
  (:111, handle persisted immediately after launch), `poll` (:161), `resume` (:259), `tick` (:280).
- `services/worker/src/ge_worker/store.py`: `claim`, `record_handle`, `adopt_running` (:230 —
  the docstring explains why `harbor run` is started with `start_new_session`).
- `packages/ge-core/src/ge_core/adapters/local_runner.py` writes `handle.json` before
  returning; that ordering is the durability guarantee and the restart test is what pins it.
- Environment: native Postgres 18 on 5432, role `ge`, databases `ge`/`ge_test`. No
  docker-compose — do not add one.
