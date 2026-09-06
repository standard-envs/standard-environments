---
type: architecture
title: "Run Submission and Durable Run Groups"
description: "Ownership of evaluation submission, frozen selections, leases, and retry lineage."
resource: "services/api/src/ge_api/services/run_groups.py"
tags: [architecture, okf, integrity]
timestamp: "2026-09-06T03:04:51Z"
status: stable
verified:
  by: "process:okf-source-reconciliation"
  at: "2026-09-06T03:04:51Z"
  method: "source-inspection and focused AWS submission tests; AWS live execution not accepted"
  status: pass
covers:
  - "services/api/openapi.json"
  - "services/api/src/ge_api/db/tables/model_routes.py"
  - "services/api/src/ge_api/db/tables/gateway_routes.py"
  - "services/api/src/ge_api/services/run_group*.py"
  - "services/api/src/ge_api/services/jobs.py"
  - "services/api/src/ge_api/services/job_env.py"
  - "services/api/src/ge_api/services/task_runtime.py"
  - "services/api/src/ge_api/services/submission_eligibility.py"
  - "services/api/src/ge_api/services/sandbox*.py"
  - "services/api/src/ge_api/routers/run_groups.py"
  - "services/api/src/ge_api/routers/jobs.py"
  - "services/api/src/ge_api/db/tables/run_groups.py"
  - "services/api/src/ge_api/db/tables/jobs.py"
  - "packages/ge-core/src/ge_core/models/job_env.py"
  - "packages/ge-core/src/ge_core/retry_policy.py"
  - "packages/ge-core/src/ge_core/comparison_fingerprint.py"
  - "web/src/data/run-groups-client.ts"
  - "web/src/data/run-groups-hooks.ts"
  - "web/src/data/run-setup.ts"
  - "web/src/components/run-setup.tsx"
  - "web/src/app/(app)/runs/benchmark-run-launcher.tsx"
  - "web/src/app/(app)/runs/benchmark-runs.tsx"
  - "web/src/app/(app)/runs/run-groups-table.tsx"
---

# Run Submission and Durable Run Groups

## Implemented boundary (source checked 2026-09-05)

Benchmark task selection is prospective execution; Runs is retained history.
The frontend composes harness, model, judge, lane, and repetitions and submits
through the jobs or run-group API. Group creation resolves an explicit selection
against canonical dataset membership and persists the selected task identities,
target configuration, and logical attempt slots. It is not a mutable query that
silently picks different tasks when resumed.

API services check access, credentials, harness/model eligibility, sandbox
configuration, and lane readiness before accepting work. Persisted submissions
are claimed by the PostgreSQL worker under leases. A queued or provider-scheduled
job is not evidence that an agent has started or a model has answered.

The model-route tables retain admitted per-job targets, prices, credential
references, and catalog freshness. Gateway-route rows retain protocol, budget,
secret references, and key-release state; plaintext keys remain in SecretStore.
These persisted contracts are consumed by launch and retry paths.

## Retry and presentation

Logical attempt slots and physical executions are separate. Retrying a permitted
failed slice preserves its predecessor and records replacement lineage; current
execution is an authority marker, not a successful-outcome marker. Retry count
and spend authority are explicit and bounded. Valid low scores are not repaired
by infrastructure retries.

The group exposes job progress separately from trial outcomes. UI clients must
not add failed counts across those axes. Exact drill-down carries both task and
job identity. Harbor retains numeric metric and pass@k authority; GE projects
state and comparison-safe evidence rather than inventing scores.

Delivery submission has a separate eligibility service over validity-gate
history and credential provenance. Permission to run a task is not proof that
its evidence is eligible for a delivery target.

## Launch-gate freshness rule (ticket 169)

`web/src/components/run-setup.tsx` gates a chosen target through
`targetIsCurrent` and `runTargetRefusal`, which `benchmark-run-launcher.tsx`
calls before submission. The rule: refuse a pick only on an explicitly
unavailable match in the provider's snapshot, or when the whole embedded
catalog is stale and the pick itself was never proven fresh. A model's mere
absence from the embedded snapshot is not staleness and is not grounds for
refusal, because the OpenRouter roster is now a bounded page, not the full
catalog — a pick can be real and simply outside the page that was embedded.
A pick carrying its own live-fresh source freshness (`modelFreshness`,
populated by the combobox search in `openrouter-model-combobox.tsx`)
overrides a stale embedded snapshot: the pick's own proof outranks the
snapshot it was found outside of.

Page-absence is not permanent leniency, though: `useDelistedTargetConfirmation`
confirms an absent-but-selected pick with one exact live lookup per id per
roster refresh, deduped, and never blocking on a failed lookup. Once that
lookup comes back with no match, the pick is refused with `"no longer
offered"` instead of staying silently current until the provider itself
rejects it at execution time.

## Related contracts and evidence

- [Outcome classification](run-outcome-classification.md) owns ingest decisions.
- [Worker operations](../runbooks/worker-loop.md) owns leases and recovery.
- [Credential vaulting](oidc-byok-vaulting.md) and [gateway routing](platform-gateway.md)
  own role selection and runtime model access.

This page was reconciled against services and their frontend consumers. It does
not certify a fresh benchmark run or claim completion of canary/quota admission
work retained in private Ticket 174.


## AWS physical execution admission

The optional [AWS Batch lane](aws-batch.md) freezes CPU, memory, disk and regional
image aliases at submission. It materializes the stored task before admitting
resources and refuses unsupported host classes or image mappings. The UI exposes
AWS only with readiness information; the deployment remains disabled pending
live acceptance.

AWS groups create one physical job per task/target/sample, while task-level
children retain their existing summary role. Each physical Harbor config has one
target and one attempt. Queries choose a representative task job instead of
multiplying result rows through all physical memberships. Existing Docker/GCP
fan-out and historical idempotency hashes retain their behavior.

`run.parallelism` is optional and positive. An omitted value admits the initial
group together, with one durable acquisition deadline across worker ticks.
A deliberate limit admits waves; retries and new waves get fresh acquisition
windows. A single-task AWS submission must describe exactly one execution;
multiple targets/samples use the group endpoint.

AWS capacity and startup refusals preserve typed manually retryable failures,
including grader capacity refusal. Automatic retries are exhausted for these
reasons, so capacity cannot become a hidden queue. An operator retry retains
logical lineage and frozen resources in a new physical job.
