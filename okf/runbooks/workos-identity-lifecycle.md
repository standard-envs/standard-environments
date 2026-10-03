---
type: runbook
title: "Runbook: WorkOS Identity Lifecycle Preparation"
description: "Bounded deletion reconciliation and explicit dry-run owner mapping; remaining session and recovery gates."
status: draft
timestamp: "2026-10-02T15:00:00Z"
tags: [workos, identity, security, migrations]
verified:
  by: "claude/cli-model-lists"
  at: "2026-10-02T15:00:00Z"
  details: "Earlier: user_cli_models head (2026-10-02): new schema section; read against migration 2b8d5f2a0c4e (user_id FK ON DELETE CASCADE) and deletion reconciliation, which tombstones and never deletes user rows; test_migrations green. Earlier: Release artifacts head (2026-10-02): schema_revision's head moves to 2a7c4e1f9b3d; the migration touches only harness_releases, so identity tables, tombstones and owner mapping are unchanged; test_migrations green. Earlier: Run-group cancel drains (2026-09-30): re-read the owner disable/cancel lines: the group cancel stays available without a new challenge and emergency job cancellation is unchanged; nothing changed. Earlier: Benchmark imports accepted (2026-09-28): schema_revision's head moves to 1c2a3b4d5e6f, a data-only migration on tasks.state; read against the migration and schema_revision.py; identity tables untouched. Earlier: Invite friends (2026-09-25): read against services/people.py deletion_sync, schema_revision.py and infra/hosted-vm/compose.yaml; test_people_api deletion-sync tests green. Earlier: Runner code per job (2026-09-23): the runner recovery schema note now names migration 63a252230ed3 as the head that drops the runner_image_builds table; checked against schema_revision.py and the migration. ge-core runner, contract, code, registry, AWS lifecycle/provenance and build-script suites green; worker suite 837 passed; API suite 3737 passed; no live Batch run claimed. Earlier: harness versions layer 3b (2026-09-24): migration 465a1b2c3d4e adds trials.reported_agent_version and trials.agent_version_check and the schema head advances; no identity table or WorkOS flow changed. Earlier: harness versions layer 2 (2026-09-23): migration 464a1b2c3d4e adds run_group_targets.harness_version and run_groups.comparison_id after 463 and schema_revision.ALEMBIC_HEAD advances to it; re-read the identity sections, no WorkOS identity behavior touched. Earlier: harness versions (2026-09-23): migration 463a1b2c3d4e adds the harness_releases catalog table after 457 (rebased onto main's 212/457 chain) and schema_revision.ALEMBIC_HEAD advances to it; re-read the identity sections, no WorkOS identity behavior touched. Earlier: taxonomy live rollout (2026-09-24): re-read this note against migrations 212 and 457 and schema_revision.py after merging main; the WorkOS behavior described here remains unchanged. Earlier: ticket 462 (2026-09-22): reviewed against this note after a change to a file this concept is also mapped to (migration 462a1b2c3d4e replaces agy's frozen job_env CHECK/trigger with a shape-and-regex rule; schema_revision.ALEMBIC_HEAD advanced); no WorkOS identity behavior touched. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 427: reviewed against this note after a change to a file this concept is also mapped to (defer the gcpbatch registry liveness probe to the worker); ticket 425: only the schema head constant advanced (migration 425a1b2c3d4e, a job_env CHECK constraint clause for the CheaperInference judge route); no WorkOS identity behavior touched. then as before: 422 (PR pending): a submission whose only refusal is local-only images is held PENDING on the publish it started (pending_image_publish_* columns, migration 2a95a45b90ec); the worker polls the workflow per claim, remaps and launches in the same claim, fails on workflow failure or after 45 minutes; api sandbox/jobs/dataset-images suites 106 passed, worker job-submission and barrier suites 94 passed, HTTP-level hold tests for /jobs and /run-groups added; then as before: PR348 late-review re-attestation: the unmerged CheaperInference migration now includes optional cache-price columns. Migration round-trip, route schema, single-head, and runtime revision checks passed; WorkOS behavior is unchanged. Earlier (main): Ticket 461 (2026-09-22): `users` gained `max_spend_per_run_usd` (NULL by default), the account owner's own per-run gateway cap, written only by its owner through `/settings/spend-limit`; identity events never touch it. Read against `identity.py` and the 461 migration. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 427: reviewed against this note after a change to a file this concept is also mapped to (defer the gcpbatch registry liveness probe to the worker); ticket 425: only the schema head constant advanced (migration 425a1b2c3d4e, a job_env CHECK constraint clause for the CheaperInference judge route); no WorkOS identity behavior touched. then as before: 422 (PR pending): a submission whose only refusal is local-only images is held PENDING on the publish it started (pending_image_publish_* columns, migration 2a95a45b90ec); the worker polls the workflow per claim, remaps and launches in the same claim, fails on workflow failure or after 45 minutes; api sandbox/jobs/dataset-images suites 106 passed, worker job-submission and barrier suites 94 passed, HTTP-level hold tests for /jobs and /run-groups added; then as before: PR348 late-review re-attestation: the unmerged CheaperInference migration now includes optional cache-price columns. Migration round-trip, route schema, single-head, and runtime revision checks passed; WorkOS behavior is unchanged. Custom benchmarks, layer 1 API (2026-09-30): schema_revision's head moves to 1d9e2f3a4b5c; re-read Deletion reconciliation, which tombstones and leaves owned data, against the new owner_id RESTRICT key. Earlier: schema_revision's head moves to 1c2a3b4d5e6f (benchmark imports accepted, data only). Earlier: schema_revision's head moves to 470a1b2c3d4e (dev role). People reads identity_event_cursors.checked_at and calls the deletion sync stale after three missed intervals; the hosted VM runs the reconcile script every GE_API_IDENTITY_SYNC_INTERVAL_SECONDS (new section)."
  method: "Attestation only (agy base plus --effort, 2026-10-02): the agy provider row gains effort_suffix_pattern, effort_agent_kwarg and its efforts binding, agy_model_efforts admits a tiered family's base, and the schema head moves to 2c7d9e1f3a5b; only the schema head constant moves; no identity step changes."
  status: pass
sources:
  - resource: "packages/ge-core/src/ge_core/adapters/oidc_identity.py"
  - resource: "services/api/src/ge_api/services/identity_lifecycle.py"
  - resource: "services/api/src/ge_api/services/identity.py"
  - resource: "services/api/src/ge_api/services/api_keys.py"
  - resource: "services/api/src/ge_api/db/tables/identity.py"
  - resource: "services/api/src/ge_api/db/schema_revision.py"
  - resource: "services/api/migrations/versions/20260905_0100_workos_identity_lifecycle.py"
  - resource: "services/api/migrations/versions/20260908_0100_api_keys.py"
  - resource: "services/api/migrations/versions/20260911_cheaperinference_user_byok.py"
  - resource: "services/api/scripts/migrate_workos_identities.py"
  - resource: "services/api/scripts/reconcile_workos_identities.py"
  - resource: "https://workos.com/docs/events/data-syncing/events-api"
  - resource: "https://workos.com/docs/events/data-syncing/data-reconciliation"
  - resource: "https://workos.com/docs/authkit/reauthentication"
related:
  - "okf/runbooks/workos-auth-foundation.md"
depends_on: []
implements: []
supersedes: []
---

# Runbook: WorkOS Identity Lifecycle Preparation

This is a bounded part of PR04, not completed identity lifecycle or a production
cutover. No real WorkOS account, owner mapping, deployed migration, or scheduler was
configured. The operator must review the mapping and recovery procedure before use.

## Deletion reconciliation

The Events API client requests only `user.deleted`, in ascending order, from the fixed
HTTPS WorkOS endpoint with an operator-provided environment API key. Redirects fail;
responses are limited to 100 events and 1 MB, with a 10-second HTTP timeout. Validate
that this key belongs to the same WorkOS environment as the configured client ID.
There is no public webhook route or browser-accessible API key in this slice.

Each invocation applies one page. A PostgreSQL transaction serializes consumers per
provider, stores permanent subject tombstones, and advances the cursor together.
Retries are safe. An empty successful poll updates `checked_at`; a failed fetch does
not advance it. `checked_at` records the last successful page, not proof that all
backlog is drained. Run successive invocations until fewer than 100 events are read.

```sh
uv run python services/api/scripts/reconcile_workos_identities.py
```

The command reads `WORKOS_API_KEY`, the existing GE API database settings, and
`GE_IDENTITY__OIDC_ISSUER` / `GE_IDENTITY__WORKOS_CLIENT_ID`. Supply these through the
operator's managed environment. It never accepts an event payload from the caller.
Use a separate reconciliation workload identity; browser requests do not need the
WorkOS API key. Scheduling, alerting on poll failures/lag, initial backfill completeness,
and full WorkOS state-API repair after an event-history gap remain release work.
No claim is made that periodic deletion sync is already running.

A tombstone prevents first-login account creation and denies later principal lookup,
including worker lookup. Final principal reads take shared identity locks, so an
in-flight deletion holding the exclusive identity lock must commit before authorization
can proceed. Reads stabilize the owner's mapping set with a key-share row lock;
first-login insertion commits before final principal validation to preserve lock order.
Any tombstoned linked identity denies that GE account;
recovery/linking requires a separate reviewed procedure. GE's `is_active`, roles,
capabilities, owned data, mappings and the owner's own per-run spend cap
(`max_spend_per_run_usd`, 461) remain unchanged. Events cannot clear a local
suspension or grant privileges. Creation/profile events are deliberately not consumed,
so reordered delivery cannot resurrect a deleted subject. Ordinary logout is unrelated
to this deletion feed and does not change existing run authority.

The additive migration is `a04d1e7e9100`, following inspected head `191a1b2c3d4e`.
Apply schema before new API/worker code. Downgrade refuses to erase existing tombstones.
Retain tombstones during rollback; rolling back enforcement requires a separate security
review. This does not proactively revoke gateway keys, stop current compute, or invalidate
an already-open resource stream; those remain PR04/PR14 work.

Migration 212 only advances the schema head after migration 456 and adds a partial
recent-run index for bounded task-result reads. It changes no WorkOS subject, user
mapping, session, deletion, role, or ownership behavior.

## Explicit owner mapping

Use a reviewed JSON array containing exact WorkOS subjects and existing GE owner IDs:

```json
[{"subject": "user_REVIEWED", "user_id": "existing-ge-owner-id"}]
```

```sh
uv run python services/api/scripts/migrate_workos_identities.py reviewed-mapping.json
uv run python services/api/scripts/migrate_workos_identities.py reviewed-mapping.json --apply
```

The first command is a dry run. The second revalidates and inserts atomically; a conflict
rolls back the entire batch. Neither command changes data ownership, roles or active state.
No email matching, reassignment, duplicate subjects, or multiple same-provider subjects
per owner are accepted. Concurrent first login and migrations share the subject lock;
concurrent owner mappings also lock the owner. Existing identical mappings are idempotent.
The tool validates database consistency, not the human's proof of WorkOS subject ownership.
Do not infer approval from a dry-run success. No real mapping was supplied or executed.

## Fresh authentication and remaining gates

Official WorkOS reauthentication documentation inspected on 2026-09-05 specifies
`auth_time` in access tokens, updated by active authentication rather than token refresh,
and authorization `max_age`. Therefore `iat` is not a valid freshness substitute. This
slice does not expose or enforce a fresh-authentication contract; the configured test
application must prove its actual signed claims and pinned SDK redirect behavior first.
The five-minute window remains proposed, and MFA/recovery policy remains undecided.
Urgent owner-authorized disable/cancel must remain available without a new challenge.

Session revocation ingestion, recovery assurance, fresh-auth sensitive actions, resource
stream invalidation, already-running job cancellation, and full state reconciliation are
not implemented here. Provider deletion sync is separate from session logout/revocation.

## Review and proof

Synthetic transport tests cover fixed endpoint/authentication/filter/cursor, malformed
payloads, redirects, failures and size bounds. PostgreSQL tests cover delete-before-login,
duplicate deliveries, worker denial, preserved local suspension/role, cursor rollback,
concurrent consumers, migration dry run, all-or-nothing conflict handling, mapping/login
races, blocking behind in-flight deletion commits and refusal to downgrade across tombstones. Evidence is local; no real-provider
or production-lifecycle certification is implied.

Local proof: 54 focused Python tests passed (36 unrelated migration tests deselected),
including schema/model comparison, full empty-schema migration round trip and one-head
check. Four existing schema-comparison warnings concern older cyclic/computed columns.
Focused mypy passed four source files; Ruff passes across the checkout.

## Per-task source builds (GE-265)

The schema readiness head advances from `a5b4c3d2e106` to `265a1b2c3d4e` for the
nullable, constrained task `runtime_image_policy` column. Apply that migration before
running the new API build. It adds no identity tables and changes no reconciliation
or owner-mapping behavior; existing lifecycle deployment gates remain outstanding.


## Runner recovery schema follow-up (2026-09-10)

The schema readiness head advanced to `98bf4c72d1a0` for provider-scoped
runner image builds; migration `63a252230ed3` (2026-09-23) drops that table
again, and is the head to apply before restarting API and workers. Identity
tables, tombstones and owner mapping retain their existing contracts.

## CheaperInference gateway-route schema follow-up (2026-09-11)

The schema readiness head advances to `c1b90f44d720`. The migration adds the
CheaperInference credential provider, the user-funded LiteLLM gateway kind, and
durable upstream-route metadata with complete non-negative input/output prices
and optional non-negative cache-read/cache-creation prices.
Apply it before the matching API and worker build. Identity tables, tombstones,
and WorkOS owner mapping are unchanged.

## Benchmark import acceptance (2026-09-28)

The schema readiness head advances to `1c2a3b4d5e6f`, a data-only migration that
moves never-reviewed `benchmark_reference` tasks from `draft` to `accepted`.
Identity tables, tombstones and owner mapping are unchanged.

## Scheduled reconcile and its freshness (2026-09-25)

The hosted VM's `identity-sync` service runs `reconcile_workos_identities.py` every `GE_API_IDENTITY_SYNC_INTERVAL_SECONDS` (300 on the VM). People in Settings shows the cursor's `checked_at` and marks the sync stale when it is older than three intervals or has never run, so a stalled sync is visible to the owner.

## User CLI model lists schema (2026-10-02)

The schema readiness head advances to `2b8d5f2a0c4e`, which adds
`user_cli_models`: one row per user and CLI holding that user's model lists and
pending listings. `user_id` references `users` ON DELETE CASCADE, since the lists
are derived from the user's own credentials and are listed again on demand.
Deletion reconciliation still never deletes a user row, so it never fires that
cascade; identity tables, tombstones and owner mapping are unchanged.

## Harness release artifacts schema (2026-10-02)

The schema readiness head advances to `2a7c4e1f9b3d`, which adds the nullable
`harness_releases.artifact` column. Identity tables, tombstones and owner mapping
are unchanged.

## Custom benchmarks schema follow-up (2026-09-30)

The schema readiness head advances to `1d9e2f3a4b5c`, which adds
`custom_benchmarks` and `custom_benchmark_tasks` and lets a run group name a
custom benchmark instead of a dataset. `custom_benchmarks.owner_id` references
`users` with RESTRICT, like `tasks.contributor_id`; deletion reconciliation
tombstones the subject and leaves owned data in place, so it never deletes a user
row that key would block. Identity tables, tombstones and owner mapping are
unchanged.
