---
type: architecture
title: "Run Submission and Durable Run Groups"
description: "Ownership of evaluation submission, frozen selections, leases, and retry lineage."
resource: "services/api/src/ge_api/services/run_groups.py"
tags: [architecture, okf, integrity]
timestamp: "2026-09-09T19:02:45Z"
status: stable
verified:
  by: "claude/lane-229d-admission"
  at: "2026-09-09T17:24:14Z"
  method: "229d follow-on: deployment-wide AWS RUNNING cap (AwsBatchSettings.max_running_jobs, test_aws_running_jobs_are_capped_deployment_wide), slot ceiling evaluated before matrix expansion (test_aws_ceiling_refuses_before_resolving_sandboxes_or_expanding_the_matrix), disk reservation from recorded image bytes, lanesUnknown gates Run, accepts_drafts lane registry column hides draft-refusing lanes; touched governed sources re-verified by their focused suites (330 passed) and web vitest (82 passed); then as before: PR 194: RunGroupAutomaticRetryPolicy.max_retries defaults to 1 (was 0); spend_ceiling_usd defaults to None and is derived server-side from the launch's own per-attempt cost x max_retries in finalize_run_group when omitted, so the frozen budget is never a zero ceiling that refuses the retry it just granted; then as before: PR 264: the explicitly selected OAuth credential enumerates its own provider when the adapter accepts OAuth (ModelCatalogService.supports_oauth); PR 262 round six: an explicitly selected API key is the enumeration key for its own provider, and credentialless agents (nop, oracle) are skipped by explicit-model admission; then as before: PR 262 round five: submit-time enumeration uses the roster's credential_scope (an API key, never the launch subscription); PR 262 round four: explicit-model admission is per agent and the static credential-path list applies only when no provider row serves the agent; then as before: source review for PR 262: explicit-model validation now also consults harness-less credential-path provider rows (openai, google) and passes the caller credential for the per-user fallback; submission flow otherwise unchanged; then as before: source-inspection; runtime not re-executed; re-attested for 180/183 after rebasing onto the 244 merge (body unchanged by the rebase). ticket 403: web/src/data/run-groups-client.ts and run-groups-hooks.ts dropped the dead devUserId/userId argument from every function (fetchRunGroups, submitRunGroup, cancelRunGroup, retryRunGroupFailures, etc.) -- identity now travels via the /api/ge bridge cookie, not through these call signatures; submission and retry semantics are unchanged. PR 248 (aws-batch, merged origin/main after PRs 277 and 278): AWS execution lane added beside docker and gcpbatch through the EXECUTION_LANES registry; this document's own evidence otherwise unchanged, re-attested on the merge."
  status: pass
covers:
  - "services/api/openapi.json"
  - "services/api/src/ge_api/db/tables/model_routes.py"
  - "services/api/src/ge_api/db/tables/gateway_routes.py"
  - "services/api/src/ge_api/services/run_group*.py"
  - "services/api/src/ge_api/services/jobs.py"
  - "services/api/src/ge_api/services/native_launches.py"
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

Benchmark-native catalog adapters are refused at submission and explicit retry
before credential or spend preparation until retained compatibility evidence is
available. API agent selections also reject Python import paths: approved custom
names resolve server-side at the Harbor process boundary. See the
[agents integration runbook](../agents/integration.md) for runtime prerequisites.

The 2026-09-09 native admission path now checks exact operator profiles against
stored task control files, current adapter/gateway evidence and a fresh platform
OpenRouter model catalog. Visibility/draft ownership comes first; credential
probes and sandbox resolution come after admission. Every selected run-group task
is checked before child creation. Server-created config freezes profile IDs and
approved native entries; single-job agent retries revalidate the original receipt.
The worker strips the receipt only from its validated execution copy.
Native group-replacement/grader-only retry integration and GUI selection remain
open. No qualifying live profile is installed. Verification used isolated
PostgreSQL/CAS and fixture catalog/gateway boundaries, not a live benchmark launch.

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

## Retry-policy registry (ticket 182)

`ge_core.retry_policy.RETRY_POLICY_REGISTRY` is the single declarative table
naming which `failure_reason`s are retryable, at which stage, and whether
retry is automatic; both `run_group_retries.py` and the worker's
terminalization derive their behavior from this one row set (principal
intuition 9 -- no parallel copy). `capacity_unavailable` is registered for
the agent and grader stages; the earlier five reasons remain agent-only.

- **Terminalization narrows, never widens.** A runner reports
  `failure_retryable`; the worker's `_record_terminal_failure` ANDs that
  with the registry's decision for `(failure_reason, failure_stage)`, so an
  unregistered reason stays non-retryable even if a runner claims otherwise,
  and a registered reason a runner explicitly narrows to `False` stays
  non-retryable.
- **A grader-stage retry regrades, not re-runs.** When the current failed
  slot's stage is `grader` and it carries a `retained_output_ref` (a durable
  CAS digest of the agent phase's output), `create_run_group_attempt_replacement`
  builds an agent-less replacement (`source_jobs` pointing at that digest)
  instead of cloning the agent config. The GCP Batch adapter's `submit()`
  detects the marker and starts the replacement handle already in the
  grader phase.
- **Operator "retry retryable failures"** (`POST /run-groups/{id}/retry`
  with `reason_codes` omitted) auto-selects every registry-retryable reason
  currently present among the group's failed current slots, rather than
  requiring the operator to name them.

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
resources and refuses unsupported host classes or image mappings. Execution lanes
come from one registry (`ge_api.services.run_group_lanes.EXECUTION_LANES`): the
readiness endpoint lists every lane with its live readiness, the CLI `--sandbox`
choices and the launcher radios derive from that list, and a sandbox provider
outside the registry is refused at validation (PR 248).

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

AWS capacity and startup refusals are typed retryable system failures through
the shared retry-policy registry (`capacity_unavailable`,
`grader_capacity_unavailable`, `startup_timeout`), bounded by the group's frozen
automatic-retry budget like every other provider; a zero budget leaves them to the
operator. An operator retry retains logical lineage and frozen resources in a new
physical job.
