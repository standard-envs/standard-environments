---
id: 407
title: One queue — settle the port against the Postgres job table before adding Cloud Tasks
spec: "§8.7 item 1, §7.1 category B"
depends_on: [014]
estimate: M
---

## Context
The brief for this wave said "InMemoryQueue → Cloud Tasks". That framing is wrong, and
finding out why is worth more than the migration would have been.

There are already **two** queues in this repo:

1. `ge_core.ports.queue.JobQueue` with `InMemoryQueue` behind it, wired by
   `factory.build_job_queue` and refusing `CLOUD_TASKS` with `NotImplementedError`
   (`factory.py:77-85`). `InMemoryQueue` is honest about being process-local and non-durable
   (`memory_queue.py:1-19`).
2. The queue the system actually uses: a Postgres table. `JobSubmission`
   (`db/tables/jobs.py:97`, "lease protocol (mirrors the JobQueue port)") driven by
   `ge_worker/store.py` with `FOR UPDATE SKIP LOCKED`, lease tokens, explicit ack/nack, and a
   `StaleLease` error. Its module docstring says exactly why it exists: `InMemoryQueue` "is
   honest and correct for the POC — and unusable for the thing this service exists to
   guarantee" (`store.py:1-27`).

`JobService` never touches the port. It calls `store.enqueue`, `store.claim`, `store.nack`
directly (`service.py:100,118,137`). Grep confirms it: outside `factory.py` and docstrings,
nothing imports `JobQueue` or `InMemoryQueue`.

So the durable queue is already built and already survives a deploy. Adding Cloud Tasks would
make a **third** implementation of the same protocol, and would trade a transactional
enqueue — the job row and the domain rows commit together — for an at-least-once HTTP push
that cannot participate in our transaction. That is a downgrade for the job path.

## Scope
In:
- **Decide, in the PR, and record the decision:** either (a) delete `JobQueue` and
  `InMemoryQueue` and let `ge_worker.store` be the queue, or (b) make `ge_worker.store` a
  named adapter that formally satisfies `JobQueue` and delete `InMemoryQueue`'s claim to
  production use. Recommendation is (b): the port is a genuinely good description of the
  lease contract, and the docstring at `ports/queue.py:8-11` is the reason application code is
  written correctly against leases today. Losing the description to save an indirection is a
  bad trade; keeping two implementations of it is worse.
- Whichever is chosen, `QueueBackend.CLOUD_TASKS` stops being a promised backend for
  `harbor_run` jobs. If it stays in the enum, its docstring says what it is for.
- **Where Cloud Tasks does earn a place**, and this is the part worth building: scheduled and
  fan-out work that is not a long-running job — `atif2otel` conversion after a trial
  completes, diagnostics recomputation, calibration rollups, orphan sweeps (406), retention
  jobs. Those are short, idempotent, HTTP-shaped, and want retry/backoff we would otherwise
  hand-roll. Add it as a **task dispatcher**, a separate concept from the job queue, with its
  own port if one is needed.
- Multi-worker correctness under real concurrency: N workers claiming from one table, proven
  rather than assumed. `SKIP LOCKED` is right; the test is missing.
- Lease renewal for long jobs (see 406) — a claim that expires under a running 5,000-trial job
  is the two-writers bug the store docstring warns about.

Not in:
- Pub/Sub, Redis, Celery, or any second broker. One durable mechanism.
- Priority scheduling or fair-share across tenants — 411.

## Acceptance
```
rg -n "InMemoryQueue|JobQueue" packages services cli --glob '*.py' | grep -v tests
```
returns only the chosen home — no third implementation, no dangling `NotImplementedError` for
a backend nobody is going to build.

```
uv run pytest services/worker/tests/test_queue_concurrency.py -q
```
new: enqueue 200 jobs, run 8 concurrent claimers against real Postgres, assert every job is
claimed exactly once and no two claimers hold the same `job_id`. Then expire a lease mid-flight
and assert the job is reclaimed exactly once more.

```
uv run pytest services/worker/tests/test_durability.py -q
```
still passes unchanged — this ticket must not alter observable job behaviour.

If (b) is chosen, a structural test asserts `isinstance(store_adapter, JobQueue)` holds via the
`runtime_checkable` protocol, so the two cannot drift.

## Spec gap
§8.7 item 1 specifies "submit → queue → worker → status → resume" and says nothing about the
transport, which is correct and is why the repo could get this right without the spec. But the
`ports/queue.py` docstring names `CloudTasksQueue` as the P1 durable answer
(`ports/queue.py:13-14`) and the config enum promises it (`config.py:64-66`) — both were
written before the Postgres table existed and now point at the wrong thing. Fix the port
docstring in this ticket; it is the kind of stale signpost that sends the next person down a
week of unnecessary work.

## Notes
- The unused port: `packages/ge-core/src/ge_core/ports/queue.py:63` (`JobQueue`),
  `packages/ge-core/src/ge_core/adapters/memory_queue.py:30` (`InMemoryQueue`),
  `packages/ge-core/src/ge_core/adapters/factory.py:77-85`.
- The real queue: `services/worker/src/ge_worker/store.py:1-27` (rationale),
  `services/api/src/ge_api/db/tables/jobs.py:97` (lease columns),
  `services/worker/src/ge_worker/service.py:100,118,137` (the only caller).
- Transactional enqueue is the property to protect: `store.enqueue` takes the caller's
  `AsyncSession` (`store.py:53-57`), so the queue row and whatever else the request writes
  commit or roll back together. No external broker can offer that.
