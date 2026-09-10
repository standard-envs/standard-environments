---
type: runbook
title: "Runbook: WorkOS Identity Lifecycle Preparation"
description: "Bounded deletion reconciliation and explicit dry-run owner mapping; remaining session and recovery gates."
status: draft
timestamp: "2026-09-10T20:05:00Z"
tags: [workos, identity, security, migrations]
verified:
  by: "controller"
  at: "2026-09-10T20:05:00Z"
  method: "Re-attested after the self-hosted metadata migration advanced the single Alembic head from 98bf4c72d1a0 to b3e52d479c10; WorkOS identity lifecycle behavior is unchanged. Migration round-trip, schema parity, single-head, and runtime revision checks passed. Prior evidence: Re-attested after 233c-2b launch-path hook and admission gate; then as before: Re-attested after 233c-2a build-on-demand: runner_image_builds table, executor registry, worker poller, readiness rebuild note; then as before: GE-265 source and diff inspection; required pre-push gate passed 5746 tests and 5 real Docker fixtures passed at 9629666. This update records source-build behavior and its deployment limits; no live Terminal Bench cloud run is claimed. Incoming AWS journal migration a5b4c3d2e106 retained; GE-265 now follows it. Prior incoming evidence: 229b follow-on: AwsAllocation.errors persisted (test_settle_persists_the_rejection_code_across_a_mirror_crash), one active slot per job+phase via partial unique index and migration a5b4c3d2e106 (test_migration_resolves_existing_fallback_duplicates_before_the_new_index), S3 marker rollback (test_failed_sibling_marker_does_not_poison_a_slot_this_call_won), RegionalCapacity.error; then as before: PR 248: ALEMBIC_HEAD advances to a5b4c3d2e105 (five AWS Batch migrations rebased onto 4c7f9ede62a2); identity schema unchanged; then as before: source-inspection; re-attested for ticket 402, which added the api_keys table and its migration to the identity schema this runbook documents, bumping ALEMBIC_HEAD -- the reconciliation, dry-run mapping and lifecycle behavior described below is unchanged"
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
capabilities, owned data and mappings remain unchanged. Events cannot clear a local
suspension or grant privileges. Creation/profile events are deliberately not consumed,
so reordered delivery cannot resurrect a deleted subject. Ordinary logout is unrelated
to this deletion feed and does not change existing run authority.

The additive migration is `a04d1e7e9100`, following inspected head `191a1b2c3d4e`.
Apply schema before new API/worker code. Downgrade refuses to erase existing tombstones.
Retain tombstones during rollback; rolling back enforcement requires a separate security
review. This does not proactively revoke gateway keys, stop current compute, or invalidate
an already-open resource stream; those remain PR04/PR14 work.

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

The schema readiness head advances to `98bf4c72d1a0` for provider-scoped
runner image builds. Apply it before restarting API and workers. Identity
tables, tombstones and owner mapping retain their existing contracts.
