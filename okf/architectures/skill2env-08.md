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
  at: "2026-10-04T10:01:10Z"
  method: "Read review regressions and their fixture against local-only intake admission/configuration. The failing upload test reproduced alone on a fresh owned database, then passed after fixture correction; 88 review/intake tests and touched Ruff passed. Hosted acceptance is deferred."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "services/api/tests/test_skill2env_review.py"
---

Focused API tests exercise foreign-owner refusals, receipt/version mismatch, private lineage, sharing/purge races and credential handling. Passing runtime or security tests grants no publication approval. Executable solver probes sharing grader process state remain a limitation requiring a later independent publication review.

Persisted-preview tests exercise owner quotas, foreign/admin token refusal, concurrent confirms and sharing/purge serialization. Failed revalidation tests preserve diagnostic outcomes and leave runtime authority unchanged.

Security regressions cover every receipt acceptance field, mismatched recovery identities, unsupported model effort, conflicting idempotency intent and active-owner refusal. Direct listing and RFQ inserts and updates cannot expose an unapproved generated task. Renamed draft-revision successors retain lineage; rollback refuses existing origins and removes both guard functions only for an unused schema.

The upload streaming regression explicitly configures enabled local Docker with local storage. Its unchanged assertions verify a bounded disk archive, spool cleanup after success or parser refusal, and oversized-stream refusal. Local-only admission remains enforced before streaming or persistence; companion intake tests retain disabled, hosted, GCP and shared-storage refusals without side effects. Both parameterized generation-admission backend cases remain mocked; these tests do not launch a cloud job or establish hosted readiness.
