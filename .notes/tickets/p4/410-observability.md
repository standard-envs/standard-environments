---
id: 410
title: Observability — what a run failure looks like at 3am on someone else's cluster
spec: "§8.4i, §8.4d, §5.3a, D21"
depends_on: [405, 406]
estimate: L
---

## Context
Right now a failed run is debugged by reading files on the machine that ran it.
`LocalHarborRunner` writes `harbor.log` next to `job.yaml` and records
`error = "harbor exited {code}; see harbor.log"` (`local_runner.py:167`). On a laptop that is
a perfectly good error message. On GKE it names a file on a pod that no longer exists.

The instrumentation inventory, verified: stdlib `logging` in nine modules, `basicConfig` in
the worker (`ge_worker/main.py:28`), unstructured `%s` format strings, and **no**
`opentelemetry`, `structlog`, `sentry`, or `prometheus` dependency anywhere in
`pyproject.toml`, `services/*/pyproject.toml`, or `packages/*/pyproject.toml`. Health
endpoints exist and are well reasoned (`routers/health.py:1-11`, liveness vs readiness), which
is the one piece already right.

The spec has no observability section. It has D21/§8.4i, which is a *product* surface — live
trajectory display for a user watching their own run — and notes that Harbor's `atif2otel` is
post-hoc, and that "spans are for querying across runs". That is the seed, but a viewer
watching their trajectory is not the same artefact as an on-call engineer reconstructing why
forty trials voided overnight.

Get this right before the first lab job, not after. §5.3a already found the failure that will
cause the first 3am page: a judge API error voids the entire trial, writes zero reward files,
and surfaces as `RewardFileNotFoundError` — "at 480-task scale, transient 429s would void
whole trials." P0 016 hardens the judge path; this ticket makes the next one visible.

## Scope
In:
- **Structured logging** across API, worker, and CLI: JSON to stdout, with `job_id`,
  `trial_id`, `task_digest`, `user_id`, and `request_id` as fields rather than interpolated
  text. Replace `basicConfig` and the `%s` calls. One logging setup module, imported by both
  services.
- **Trace context that survives the boundary.** A request that submits a job, a worker that
  claims it, and the Harbor process it launches are three hops today with nothing linking
  them. Propagate a correlation id into `JobSpec.extra_env` so it lands in the trial
  directory, and record it on `job_submissions`.
- **Harbor output is an artefact, not a local file.** `harbor.log`, the trial directory, and
  `result.json` go to the artifact bucket (404) and are addressable from the API. The error on
  a failed job links to them instead of naming a path.
- **The taxonomy already exists — use it.** §8.4d splits failures into task-attributable,
  agent-attributable, and harness-attributable, and §5.3a insists a void trial is categorically
  not a zero. P0 009 put that vocabulary in the validity gate. Logging and alerting must use
  the same three buckets, or the on-call view and the diagnostics view will disagree about
  what happened.
- **Metrics worth paging on**, and only those: trial void rate (harness-attributable failures
  per job), queue depth and oldest-pending age, job failure rate by environment, Cloud Build
  duration (405 will have measured it), spend rate against ceilings (408), orphaned cluster
  workloads (406).
- **Post-run OTel via Harbor's own converter.** §8.4i is explicit: run `atif2otel` after
  completion and keep the spans, so our traces are compatible with any OTel backend and we do
  not write a second exporter. Wire it as a task on 407's dispatcher.
- Health endpoints gain the cluster: `/health/ready` currently checks Postgres and storage
  (`routers/health.py:31-40`); on GKE it must also report kubeconfig/cluster reachability,
  which 405 makes a startup concern.

Not in:
- The live trajectory SSE stream (D21/§8.4i product surface). Same data, different consumer,
  its own ticket.
- Failure-mode analysis (§8.4d) as a product. This ticket makes its inputs durable and
  queryable; the analyzer is separate.
- Choosing a vendor. Emit OTel and stdout JSON; the backend is a deployment decision.

## Acceptance
```
uv run python -m ge_worker.main --once 2>&1 | head -1 | jq -e '.job_id and .level and .msg'
```
succeeds — the first log line is parseable JSON with the expected fields.

```
uv run pytest services/worker/tests/test_observability.py -q
```
covers: a correlation id set at submit appears on the `job_submissions` row, in the worker's
log records, and in the environment handed to Harbor; a void trial (no reward file) is logged
and counted as harness-attributable, never as a 0.0 score.

After a deliberately failed job on GKE:
```
uv run python -m ge_api.cli job show <job_id>
```
prints the failure bucket, the correlation id, and retrieval URLs for `harbor.log` and the
trial directory — with the cluster pod already deleted. That last clause is the whole point;
verify it by deleting the pod first.

```
curl -s localhost:8000/health/ready | jq
```
reports `cluster: ok` under a GKE configuration and `cluster: unreachable` with a bad
kubeconfig, without raising.

## Spec gap
**The spec has no observability section at all.** §8.7 lists six things we still build and
observability is not among them, even though items 1, 2, and 5 (durable jobs, cluster
plumbing, multi-tenancy) are unoperable without it. §8.4i covers the user-facing view and
explicitly scopes OTel to "querying across runs" without saying who queries or what they are
looking for. Add a section, and make the failure taxonomy of §8.4d the shared vocabulary
between diagnostics and operations rather than two parallel ones.

## Notes
- `packages/ge-core/src/ge_core/adapters/local_runner.py:47` (`_LOG_FILE`), `:167` (the error
  string that names a local path).
- `services/worker/src/ge_worker/main.py:23-40`, `services/api/src/ge_api/main.py:32,58,69` —
  the entire logging surface.
- `services/api/src/ge_api/routers/health.py:1-11,24-40` — already correct in shape.
- §5.3a's judge-error finding and P0 016 are the worked example to instrument against.
- `packages/ge-core/src/ge_core/ports/runner.py:87-93` — `collect()` returns Harbor's
  `JobResult` verbatim for category-A storage. `exception_info` is a field on `TrialResult`
  (§7.1) and is where a void trial's cause already lives; make sure ingest promotes it to a
  queryable column rather than leaving it in jsonb.
