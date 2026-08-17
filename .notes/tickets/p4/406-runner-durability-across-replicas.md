---
id: 406
title: Runner durability across replicas — kill the PID and the local handle file
spec: "§8.7 item 1, D12, §7.1 category A"
depends_on: [405, 014]
estimate: L
---

## Context
`LocalHarborRunner` is a good adapter for the thing it was written for. It writes `job.yaml`,
`handle.json`, and an exit-code file before the child is running, starts `harbor run` in its
own session so the job outlives the API process, and reads status from disk rather than from
in-process state (`local_runner.py:1-25`). That is real durability, and P0 ticket 014 proves
it end to end.

All of it is durability *against process restart on one machine*. Three things pin it there:

- **`external_ref` is a PID.** `_submit_sync` sets `external_ref=str(process.pid)`
  (`local_runner.py:127`) and `_status_sync` casts it back with
  `_pid_alive(int(persisted.external_ref))` (`:171`). On a second replica that PID is either
  nothing or somebody else's process — and `_pid_alive` returns `True` for a PID owned by
  another user (`:227-228`), so a recycled PID reads as "still running" forever.
- **The handle lives on local disk.** `read_handle` reads `<work_dir>/<job_id>/handle.json`
  (`:145-150`) and `collect` reads `<output_dir>/result.json` (`:208-215`). `config.py:100-104`
  says outright that this "must be durable storage in any real deployment". On GKE with more
  than one worker replica it is a pod's ephemeral filesystem.
- **`cancel` kills a local process group** with `os.killpg` (`:189-201`). Against `--env gke`
  that terminates the local Harbor client and leaves the cluster's pods running. The job is
  marked `CANCELLED` in our database while it continues to spend money.

The port already states the requirement this violates: implementations "must be resumable:
`status()` and `collect()` have to work from a persisted RunHandle after a restart"
(`ports/runner.py:75-79`). It works after *our* restart. It does not work from a different
pod, and the multi-replica worker is the entire point of moving to a cluster.

## Scope
In:
- **A `GkeHarborRunner` as a separate class.** `factory.build_job_runner` currently returns
  `LocalHarborRunner` for both environments on the reasoning that only `--env` differs
  (`factory.py:62-74`). That reasoning holds for launching and fails for status, cancel, and
  collect. Split it, and update the factory docstring to say why the claim did not survive
  contact.
- `external_ref` becomes a provider-meaningful identity, not a PID — the Kubernetes job or
  pod name Harbor creates, resolvable by any replica through the cluster API. Persist it on
  `job_submissions` where the handle columns already live.
- `cancel` deletes the cluster workload, then reconciles. A cancel that cannot reach the
  cluster must fail loudly rather than mark the row `CANCELLED`.
- Handle and result state move off local disk: handle fields into Postgres (they are already
  partly there via `store.record_handle`), Harbor's `jobs/` output into the artifact bucket
  from 404 so `collect()` works from any replica.
- **Orphan reconciliation.** A periodic sweep comparing cluster workloads against
  `job_submissions`: cluster job with no row → delete; row `RUNNING` with no cluster job and no
  result → fail it with a reason. Today `_status_sync:175-181` handles exactly this case for a
  local process and its comment is right about why ("a stuck job nobody can see is worse than
  a failed one") — the same rule needs a cluster-shaped implementation.
- Lease duration versus job duration: `WorkerSettings.lease_seconds` defaults are sized for a
  poll loop, and a 5,000-trial job outlives any sane lease. Confirm the Postgres queue's lease
  renewal covers long jobs, or the job gets claimed twice and two Harbor processes write the
  same output directory — the exact failure `ge_worker/store.py:14-19` warns about.

Not in:
- Cluster provisioning and node pools (411).
- Streaming trajectories (D21/§8.4i) — that reads the trial directory and is its own ticket.
- Changing anything Harbor owns inside a run. If retries or pass@k appear in this diff, the
  seam has slipped (`ports/runner.py:9-11`).

## Acceptance
```
uv run pytest services/worker/tests/test_durability.py -q
```
gains `test_status_from_a_second_replica`: submit a job through worker A, construct worker B
with a *different* `work_dir` and no shared filesystem, and have B report the correct status
and collect the result. This test fails against `LocalHarborRunner` today — write it first and
show it failing in the PR.

```
uv run pytest services/worker/tests/test_orphan_reconciliation.py -q
```
covers: a cluster workload with no `job_submissions` row is deleted; a `RUNNING` row with no
workload and no result is failed with a reason, not left running.

Against a real cluster:
```
uv run python -m ge_api.cli job submit --env gke … && kubectl get pods -n <ns>
uv run python -m ge_api.cli job cancel <job_id> && kubectl get pods -n <ns>
```
the second `kubectl get pods` shows the workload gone. Paste both outputs into the ticket.

```
kill -9 $(pgrep -f ge_worker.main) && uv run python -m ge_worker.main
```
mid-job: the job completes and ingests, with no duplicate `trials` rows (ingestion is already
idempotent — `ge_worker/ingest.py` — so this is a regression guard on that property).

## Notes
- `packages/ge-core/src/ge_core/adapters/local_runner.py:113-132` (submit + PID),
  `:145-150` (`read_handle`), `:152-182` (`_status_sync`), `:189-201` (`cancel`),
  `:208-215` (`collect`), `:222-229` (`_pid_alive`, including the `PermissionError → True`
  case).
- `packages/ge-core/src/ge_core/config.py:100-104` — the docstring that already concedes the
  point.
- `packages/ge-core/src/ge_core/adapters/factory.py:62-68` — the claim to revise.
- `services/worker/src/ge_worker/service.py:16-21` documents the current restart story
  accurately; it needs a paragraph on the replica story once this lands.
- `services/worker/src/ge_worker/store.py:14-19` — the two-writers failure mode, and why the
  lease token exists.
