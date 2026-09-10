---
type: architecture
title: "Run Submission and Durable Run Groups"
description: "Ownership of evaluation submission, frozen selections, leases, and retry lineage."
resource: "services/api/src/ge_api/services/run_groups.py"
tags: [architecture, okf, integrity]
timestamp: "2026-09-10T20:05:00Z"
status: stable
verified:
  by: "controller"
  at: "2026-09-10T20:05:00Z"
  method: "Re-attested after additive self-hosted endpoint-model OpenAPI fields; run submission contracts and behavior are unchanged. OpenAPI contract and the 5,197-test pre-push gate passed. Prior evidence: Re-attested after 233c-2b launch-path hook and admission gate; then as before: Re-attested after merging main into 233c-2a; then as before: Late PR298 GCP credential-origin fix: the public-bootstrap/private-registry regression failed in both phases before repair; 64 focused runner, source-client and token-phase tests now pass. Existing AWS/local scope and private builder intersection remain unchanged. No cloud acceptance claimed. Prior evidence: PR298 central-registry compatibility: 255 focused core tests passed, including private token rotation, both phase failure lifecycles, no-token shared/scratch/public tasks, and exact-host client scoping. No live cloud acceptance claimed. Prior evidence: PR298 GCP registry refresh evidence: 46 focused tests and one real Docker hostile token-realm fixture passed; no cloud acceptance claimed. GE-265A prior evidence: 143 focused core tests and 14 real Docker fixtures cover network and token-realm isolation; cloud acceptance remains pending. GE-265B integration with main PR289: 151 focused API admission/readiness/CLI tests and 71 AWS lifecycle/provenance/GCP runner tests passed. Source approvals use explicit central digests or same-digest mirrors without catalog alias selection; foreign and stale AWS targets refuse before allocation. Shared task-bound central registry flow and protocol-1 compatibility are preserved. No cloud deployment or live acceptance claimed. Prior evidence: GE-265B: 101 focused core tests, 54 API admission tests, 30 runner/manifest tests passed; real Docker approved-base, inherited-ONBUILD denial and local-registry tag-repoint proofs passed. No cloud deployment or network-isolation acceptance claimed. Prior merged evidence: 233b round one: PhaseManifest.gateway_channel is a typed field feeding manifest_schema_hash (0aaf70d6b85b8355 -> 75363181e3f864ba) so pre-233b runner images are refused by the existing schema label check; legacy active jobs dedupe with the derived channel excluded from intent comparison; main merged after PRs 286 and 293; then as before: GE-265 source and diff inspection; required pre-push gate passed 5746 tests and 5 real Docker fixtures passed at 9629666. This update records source-build behavior and its deployment limits; no live Terminal Bench cloud run is claimed. Incoming main evidence: Merged main 8265a1bd network/auth controls into the source review follow-up. Preserved immutable approvals, isolated BuildKit networking, scoped token renewal, and protocol fences; classified network/client initialization and later-recipe token failures as infrastructure and journaled network cleanup completion. Validation passed 541 focused source/runner/token/API tests and 2 group-retry regressions; 17 Docker/Harbor tests were deselected. Ruff and mypy passed. The prior controller gate at 89adadfb passed 6009 Python tests with 3 skipped. No new live Docker, cloud deployment, or production backfill is claimed."
  status: pass
covers:
  - "services/api/src/ge_api/services/review.py"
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
configuration, and lane readiness before accepting work. Draft approval copies
the bundle's parsed `runtime_image_policy` into the accepted immutable Task,
alongside its other runtime requirements. An on-demand source task can have an
empty image-reference list while retaining its `on_demand` policy. Persisted submissions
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
`task_image_build_setup_failed` is also registered for agent and grader stages,
using the existing `SANDBOX_STARTUP_LOSS` classification. Builder creation and
bootstrap failures enter the same bounded retry path; contributor recipe failures
do not become retryable. This adds no credential substitution or budget authority.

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

## AWS central image references (232)

AWS submission resolves image aliases from ingest-produced registry-digest rows
and freezes their Artifact Registry references in existing job image records.
It accepts embedded central digests and refuses foreign or unresolved images;
no regional mirror map participates. Resource sizing still uses recorded image
bytes. The worker preserves these references through agent and grader phases.


## Per-task source builds (GE-265)

Individual and grouped GCP/AWS submissions inspect explicitly opted-in source
bundles and exclude source output aliases from registry requirements. For these
tasks, the immutable bundle takes precedence over stale flattened image indexes.
Image-only Compose services use the same immutable task approvals. Shared-image
inventories retain their catalog mapping behavior. Provider enablement, resource admission,
and credential requirements continue to gate launch.

## AWS image and network admission (232 follow-up)

AWS submissions size disks from the same accepted task version's image bindings
used to freeze registry digests. A later catalog publication under an existing
alias cannot reduce the reservation for the admitted older image. Admission
refuses an estate whose disk class cannot fit that reservation before capacity
allocation. Unknown recorded sizes remain best-effort zero.

AWS resource inspection also rejects task-authored Compose networking that can
escape the managed bridges: `network_mode`, custom/external network definitions,
nondefault attachment options, includes and extensions. The direct Harbor runtime
rechecks these controls before startup, including extra Compose overlays.
Frozen task selection, durable leases, retry lineage and gateway-route persistence
retain their existing contracts.

## Immutable source dependencies (GE-265B)

Both providers require an accepted source task and its exact stored approvals.
Missing, foreign, mutable, or unavailable digests produce named admission
refusals; source dependency failures never trigger per-task image publishing.
See [source image approval](../../docs/source-image-approval.md) for the metadata
contract, supported dependency forms, receipts, and rollout limits.


## Isolated source-build networking (GE-265A)

On-demand admission now requires metadata.ge.build_network and a pinned trusted egress helper independently of runtime networking. Runtime phases validate policy again before staging, reject mixed source/shared manifests, and stage only trusted bootstrap images. Task-controlled dependency pulls run inside the build boundary.

Registry token fetching is forced into the isolated daemon. The private build client
retains authentication only for approved dependency hosts matching the trusted
provider registry origin: configured GCP registry host, or AWS/local bootstrap
registry. A public GCP bootstrap does not narrow the private dependency grant;
task kwargs cannot expand it.

For long GCP phases, every source recipe/import refreshes the private client token
for the exact registry authorized by the GCP runner, intersected with approved
platform dependency hosts. The fixed metadata request bypasses environment proxies
and rejects redirects; task kwargs cannot grant this capability, and cleanup does
not depend on metadata. AWS and local authentication behavior remains unchanged.


Exact digest-pinned ancillary images are sized without mutable task bindings.
Exact-reference inspection evidence is retained across registry-copy RepoDigest
differences; repository/alias fallback requires matching the pulled digest.
Duplicate content sizes use the maximum once, and unrelated mutable aliases remain
restricted to the accepted task's bindings.


## Automatic runner image recovery (2026-09-10)

A schema-incompatible GCP image now reports repairable image drift at readiness,
so admission queues the run behind a rebuild instead of reporting ready and
failing at worker launch. `rebuild_required` is a server-owned readiness field;
only image incompatibility may defer admission, while unrelated refusals remain.
The launcher polls readiness, shows the selected lane's preparation message,
permits queued submission, and retains the rebuild notice.

The background worker also detects incompatibility without a launch. Builds,
failure propagation and the claim gate are provider-scoped: a GCP build cannot
release AWS work. Before dispatch, the worker adopts the latest successful
immutable reference for the selected provider and contract. See [worker recovery](../runbooks/worker-loop.md#automatic-runner-image-recovery-2026-09-10)
for Beast execution, verification, bounded retries, migration and evidence limits.

## Provider-qualified platform intent — 2026-09-10

Explicit `gateway: "litellm"` submission canonicalizes an unqualified legacy
model to OpenRouter, while a registered prefix such as
`cheaperinference/gpt-4.1-nano` remains unchanged. Unknown prefixes and malformed
ids fail before a key is minted. The browser uses the same qualified roster id
when deciding whether a selection needs the gateway, so it cannot silently
reinterpret a CheaperInference choice as OpenRouter.
