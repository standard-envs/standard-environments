---
type: architecture
title: "Private generated task records"
description: "Private generated task records delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "services/api/src/ge_api/db/schema_revision.py"
verified:
  by: "codex/skill2env"
  at: "2026-10-04T06:19:19Z"
  method: "Read the changed benchmark ownership, append/save locking and generated-fork contracts against current services and unchanged database guards; 258 local PostgreSQL/API tests passed. Hosted acceptance remains deferred."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "services/api/src/ge_api/db/tables/run_purges.py"
  - "services/api/src/ge_api/services/run_purge.py"
  - "services/api/tests/test_skill2env_evidence.py"
  - "services/api/migrations/versions/20261001_skill2env.py"
  - "services/api/src/ge_api/db/schema_revision.py"
  - "services/api/src/ge_api/db/tables/__init__.py"
  - "services/api/src/ge_api/db/tables/skill2env.py"
  - "services/api/src/ge_api/routers/custom_benchmarks.py"
  - "services/api/src/ge_api/services/custom_benchmarks.py"
  - "services/api/src/ge_api/services/forks.py"
  - "services/api/tests/test_skill2env_benchmark_feedback.py"
  - "services/api/tests/test_skill2env_fork_feedback.py"
  - "services/api/src/ge_api/services/run_visibility.py"
  - "services/api/src/ge_api/services/skill2env.py"
  - "services/api/src/ge_api/services/trial_artifacts.py"
  - "services/api/src/ge_api/services/trial_policy.py"
  - "services/api/src/ge_api/services/visibility.py"
  - "services/api/src/ge_api/skill2env_schemas.py"
  - "services/api/tests/test_cli_credentials.py"
  - "services/api/tests/test_migrations.py"
  - "services/api/tests/test_no_local_task_data.py"
---

The migration persists source snapshots, conversion progress and exact task-version origins. Database guards retain private lineage until explicit security approval. Services validate the owner-selected credential and stored CLI model list before admission; trusted receipts import immutable private drafts. Benchmark membership pins the owned version.

Validation receipts use the bounded storage port and verify their content address before import. An adapter-specific whole-object reader is not required.

Forking and owned-version append share ordinal allocation and member persistence while keeping their separate admission rules. The router describes both routes accurately. The later security acceptance layer exercises receipt refusal, replay, transactional rollback, sharing approval and exact-version benchmark membership against a local test database.

Failed and infrastructure-failed revalidation preserve their reason without renewing the task origin. Owner deletion extends the existing hashed-token preview table with a nullable owner scope. Admin previews retain null scope; each owner keeps at most five previews within the existing global limit. Migration round-trip and ORM drift checks run against a local test database.

The owner lock and active-conversion check precede native preflight refresh, so a refused second request cannot rotate a running creator's credential. Creation and exact-version revalidation share queued request persistence and the active-owner guard. Downgrade refuses to remove containment when task origins exist. API configuration exposes the converter defaults and compressed upload limit.

The benchmark append endpoint ships its generated OpenAPI contract in this layer.
Its documentation links to this note so intermediate revisions have no missing target.

Exact-version benchmark append validates task ownership against the benchmark owner, including when an administrator acts for that owner. Sorted task locks precede the benchmark update lock, matching private-save membership repointing; live benchmark state is checked under its lock. PostgreSQL regressions exercise administrator ownership and concurrent append/save without reversing lock order.

Forks with generated lineage remain private drafts with a new unapproved origin, even when the parent has security approval and accepted review state. Ordinary accepted task forks retain their existing state inheritance. Database publication guards stay unchanged; generated fork approval is never copied from the parent.
