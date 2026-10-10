---
type: architecture
title: "Private generated task records"
description: "Private generated task records delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "services/api/src/ge_api/db/schema_revision.py"
verified:
  by: "claude/github-app-repo-sources"
  at: "2026-10-10T12:15:00Z"
  details: "Attestation only (repo sources, 2026-10-10): db/schema_revision.py moves ALEMBIC_HEAD to c6d1a8e3f027 for the two repo-source tables; db/tables/__init__.py exports GithubInstallationGrant and RepoSource; nothing this note describes changed. Earlier: Attestation only (skill overlays, 2026-10-08): test_cli_credentials.py gains one job-submit overlay test; nothing this note describes changed. Earlier: Merge of main (#784) into round analyses (2026-10-08): both sides' stamps kept; the merge changed no note text except the schema-head sentence where named. Main: Rounds keyed by the model (2026-10-08): the head paragraph says the round-identity migration advances the runtime head to a7d2c9e4b1f3. Earlier: Round analyses (2026-10-08): the head paragraph now says the round analyses migration advances the runtime readiness head to d7a3f19c2e40. Earlier: Completed round ids (2026-10-08): the head paragraph now says the completed-round ids migration advances the runtime readiness head to c4e1d8a2f6b9. Earlier: User profiles (2026-10-07): Attestation only: no note text changes; schema_revision.py moved to head b7d3f9a1c6e2, which touches only the users table. Earlier: Attestation only (run-group retry panel, 2026-10-07): no note text changes; schema_revision.py moved to head f8b52d0a3c69, which touches only the two run-group retry request tables, and test_migrations.py gained one test for it. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): no note text changes; schema_revision.py moved to head e7a41c9d2b58, which touches no skill2env table."
  method: "Repo sources (2026-10-10): searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists; no claim names what changed. Not re-read otherwise. Earlier: Skill overlays (2026-10-08): searched the note body for job-submit, _run_job_submit and that test file; no claim rests on the new test. Not re-read otherwise. Earlier: Merge of main (#784) into round analyses (2026-10-08): checked the merged note holds both sides' sentences unchanged. Main: Rounds keyed by the model (2026-10-08): read the head paragraph against schema_revision.ALEMBIC_HEAD and `alembic heads` (one head, a7d2c9e4b1f3). The rest of the note was not re-read. Earlier: Round analyses (2026-10-08): read the head paragraph against schema_revision.ALEMBIC_HEAD and migration 20261008_round_analyses.py (d7a3f19c2e40 on c4e1d8a2f6b9); the migration tests pass. The body was not otherwise re-read. Earlier: Completed round ids (2026-10-08): read the head paragraph against schema_revision.ALEMBIC_HEAD and migration 20261008_completed_rounds.py (c4e1d8a2f6b9 on f8b52da03c69); test_migrations.py and test_migrations_report.py pass (78). The body was not otherwise re-read. Earlier: User profiles (2026-10-07): Attestation only: searched the note for the previous head id and for users; it names neither. The body was not otherwise re-read. Earlier: Attestation only (run-group retry panel, 2026-10-07): searched the note for the previous head id and for retry; it names neither. The body was not otherwise re-read. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): searched the note for the previous head id; it does not name one. The body was not otherwise re-read. Earlier: Attestation only (self-hosted names, 2026-10-06): no note text changes; the leaderboard reads one more optional configuration key and test_migrations.py gained one test with a new head revision d52e8fa3c171. Read the revision-chain paragraph: it describes the skill2env revisions, which this revision follows without touching. The body was not otherwise re-read. Earlier: Merge revision (2026-10-05): read the revision-chain paragraph against migrations/versions 20261001_skill2env.py (2ea34cde8901) and 20261005_gateway_login_models.py (e6a1c4d8b702), both on d3f4a7b9c015, and the new merge revision b980fe205c1b (no operations) and schema_revision.ALEMBIC_HEAD. Earlier: PR 683 feedback: read the changed record, visibility, retention and readiness paragraphs against their services and migration. The before-fix PostgreSQL cases failed; 410 affected API tests and four migration chain, round-trip and ORM-drift checks pass locally. Hosted acceptance is not attested. Earlier: Main restack (2026-10-05): read only the migration-parent paragraph against the Alembic graph, revision header and runtime schema revision. The graph had two heads before reparenting; the single-head, runtime-head, round-trip and ORM-drift checks pass on the owned ge_test_skill2env_710_20261005 database. No hosted acceptance or whole-note re-verification is attested. Earlier: Read the changed benchmark ownership, append/save locking and generated-fork contracts against current services and unchanged database guards; 258 local PostgreSQL/API tests passed. Hosted acceptance remains deferred."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "services/api/src/ge_api/db/tables/run_purges.py"
  - "services/api/src/ge_api/services/run_purge.py"
  - "services/api/tests/test_skill2env_evidence.py"
  - "services/api/tests/test_skill2env_683_feedback.py"
  - "services/api/src/ge_api/services/dataset_reads.py"
  - "services/api/src/ge_api/services/dataset_leaderboard.py"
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

This layer supplies records and services; owner routes and worker dispatch are later stack layers. It does not yet admit generated draft source builds. The migration persists source snapshots, conversion progress and exact task-version origins. Database guards retain private lineage until explicit security approval. Services validate the owner-selected credential and stored CLI model list before admission; trusted receipts import immutable private drafts. Benchmark membership pins the owned version.

Validation receipts use the bounded storage port and verify their content address before import. An adapter-specific whole-object reader is not required.

Forking and owned-version append share ordinal allocation and member persistence while keeping their separate admission rules. The router describes both routes accurately. The later security acceptance layer exercises receipt refusal, replay, transactional rollback, sharing approval and exact-version benchmark membership against a local test database.

Failed and infrastructure-failed revalidation preserve their reason without renewing the task origin. Owner deletion extends the existing hashed-token preview table with a nullable owner scope. Admin previews retain null scope; each owner keeps at most five previews within the existing global limit. Migration round-trip and ORM drift checks run against a local test database.

The owner lock and active-conversion check precede native preflight refresh, so a refused second request cannot rotate a running creator's credential. Creation and exact-version revalidation share queued request persistence and the active-owner guard. Downgrade locks all conversion tables and purge previews before checking for retained data. It refuses while any source, generation, task origin, share request or owner-scoped preview exists. API configuration exposes the converter defaults and compressed upload limit.

The benchmark append endpoint ships its generated OpenAPI contract in this layer.
Its documentation links to this note so intermediate revisions have no missing target.

Exact-version benchmark append validates task ownership against the benchmark owner, including when an administrator acts for that owner. Sorted task locks precede the benchmark update lock, matching private-save membership repointing; live benchmark state is checked under its lock. PostgreSQL regressions exercise administrator ownership and concurrent append/save without reversing lock order.

Forks with generated lineage remain private drafts with a new unapproved origin, even when the parent has security approval and accepted review state. Ordinary accepted task forks retain their existing state inheritance. Database publication guards stay unchanged; generated fork approval is never copied from the parent.

After rebasing onto main, revision `2ea34cde8901` followed `d3f4a7b9c015`. #737's gateway login models migration (`e6a1c4d8b702`) also followed `d3f4a7b9c015`, so main had two heads until revision `b980fe205c1b` merged them with no schema operations. That merge set the runtime readiness head to `b980fe205c1b`. Local single-head, migration round-trip and ORM-drift checks pass on an isolated test database.

Revalidation refuses a foreign owner's immutable source before queueing a job. Same-owner revalidation remains credential-free. Local conversion readiness uses the configured digest-pinned egress sidecar as well as the Codex image.

Unapproved generated runs remain owner-only. Explicit security approval restores ordinary task/run visibility rules; private tasks remain private. Grade completeness is independent of retention, so an owner's explicit graded purged-history request still returns audit rows. Public projections and benchmark run counts continue to exclude purged jobs.

Conversion admission requires the requested effort to appear in the selected model catalog, including models with no supported effort flag. Unsupported efforts refuse before credential refresh or queueing.

The Studio settings migration advanced the runtime readiness head to
`f8b52da03c69`, the completed-round ids migration (2026-10-08) to `c4e1d8a2f6b9`,
the round-identity migration (same day) to `a7d2c9e4b1f3`, and the round analyses
migration (same day) to `d7a3f19c2e40`. The Studio saved request document joins the validated whole-document
JSONB exceptions in the shared migration test; conversion retention guards remain
covered by their migration tests.
