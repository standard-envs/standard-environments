---
type: architecture
title: "Skill2Env security acceptance"
description: "Skill2Env security acceptance delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "okf/architectures/security-threat-model.md"
verified:
  by: "codex/skill2env"
  at: "2026-10-04T17:35:26Z"
  method: "Read the three strengthened regressions against local PostgreSQL and the ASGI upload route. Each original test passed an explicit broken control and its strengthened counterpart failed the same control; 117 related tests passed on restored production code. Hosted acceptance is deferred."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "services/api/tests/test_skill2env_review.py"
---

Focused API tests exercise foreign-owner refusals, receipt/version mismatch, private lineage, sharing/purge races and credential handling. Passing runtime or security tests grants no publication approval. Executable solver probes sharing grader process state remain a limitation requiring a later independent publication review.

Persisted-preview tests mint a reviewer token before 257 contributor previews, retain the contributor five-token bound, then consume that original reviewer token once. The sharing/purge race waits for PostgreSQL to report the exact purge backend blocked by the sharing backend with a job-table row-share lock before committing sharing evidence. The pending purge task is cancelled and joined on every exit. Failed revalidation tests preserve diagnostic outcomes and leave runtime authority unchanged.

Security regressions cover every receipt acceptance field, mismatched recovery identities, unsupported model effort, conflicting idempotency intent and active-owner refusal. Direct listing and RFQ inserts and updates cannot expose an unapproved generated task. Renamed draft-revision successors retain lineage; rollback refuses existing origins and removes both guard functions only for an unused schema.

The upload streaming regression explicitly configures enabled local Docker with local storage. It rejects any eager `Request.body()` call and checks that the oversized first chunk returns 413 without requesting the next chunk. Its existing assertions verify a bounded disk archive and spool cleanup after success, parser refusal or oversized input. Local-only admission remains enforced before streaming or persistence; companion intake tests retain disabled, hosted, GCP and shared-storage refusals without side effects. Both parameterized generation-admission backend cases remain mocked; these tests do not launch a cloud job or establish hosted readiness.
