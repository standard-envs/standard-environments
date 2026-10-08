---
type: architecture
title: "Skill2Env security acceptance"
description: "Skill2Env security acceptance delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "okf/architectures/security-threat-model.md"
verified:
  by: "claude/self-service-api-keys"
  at: "2026-10-08T20:30:00Z"
  method: "Self-service keys (2026-10-08): searched this note for TM-01 and API key; nothing it states rests on the TM-01 mitigation text. Earlier: API-key bridge (2026-10-08): searched this note for TM-01, bridge and API key; nothing it states rests on the TM-01 mitigation text. Earlier: On-demand agent hosts (2026-10-08): searched this note for agent network, installer and host claims; it states none that the new sentence changes. Earlier: Email from the token (2026-10-08): Attestation only: required because security-threat-model.md was re-stamped; its text did not change (PrincipalRepository.resolve gained a keyword-only email argument used only to store users.email for display). This note's body was not re-read. Earlier: Compaction switch (2026-10-07): security-threat-model.md changed only in its verified block (an attestation, no body text), checked with git diff; nothing in this note follows from it and the body was not re-read. Earlier: Attestation only (self-hosted names, 2026-10-06): no note text changes; security-threat-model.md TM-10 gained one sentence on the self-hosted namespace. Searched the body for TM-10, route confusion, alias and self-hosted; nothing depends on that row. The body was not otherwise re-read. Earlier: Attestation only (threat-model evidence row, second edit, 2026-10-06): no note text changes. Searched the body again for evidence, attest, isolation, verifier files and Docker lane; the only hits are Skill2Env receipt and preview-token tests. The body was not otherwise re-read. Earlier: Attestation only (threat-model evidence row, 2026-10-06): no note text changes. Searched the body for evidence, attest, isolation, Docker lane, leaderboard and cohort; the two hits are Skill2Env receipt and preview-token tests, not the Harbor evidence stamp. The body was not otherwise re-read. Earlier: Read the changed receipt mutation and local-admission fixture against the production receipt contract and readiness settings; earlier sections retain their prior evidence. Both existing cases failed individually on fresh owned databases before the fixture corrections; 77 review and portfolio tests passed afterward with unchanged assertions. Hosted acceptance remains pending."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "services/api/tests/test_skill2env_review.py"
---

Focused API tests exercise foreign-owner refusals, receipt/version mismatch, private lineage, sharing/purge races and credential handling. Passing runtime or security tests grants no publication approval. Executable solver probes sharing grader process state remain a limitation requiring a later independent publication review.

Persisted-preview tests mint a reviewer token before 257 separately committed contributor previews, retain the contributor five-token bound, then consume that original reviewer token once. The sharing/purge race waits for PostgreSQL to report the exact purge backend blocked by the sharing backend with a job-table row-share lock before committing sharing evidence. The pending purge task is cancelled and joined on every exit. Failed revalidation tests preserve diagnostic outcomes and leave runtime authority unchanged.

Security regressions cover every receipt acceptance field, mismatched recovery identities, unsupported model effort, conflicting idempotency intent and active-owner refusal. Direct listing and RFQ inserts and updates cannot expose an unapproved generated task. Renamed draft-revision successors retain lineage; rollback refuses existing origins and removes both guard functions only for an unused schema.

The upload streaming regression explicitly configures enabled local Docker with local storage. It rejects any eager `Request.body()` call and checks that the oversized first chunk returns 413 without requesting the next chunk. Its existing assertions verify a bounded disk archive and spool cleanup after success, parser refusal or oversized input. Local-only admission remains enforced before streaming or persistence; companion intake tests retain disabled, hosted, GCP and shared-storage refusals without side effects. Both parameterized generation-admission backend cases remain mocked; these tests do not launch a cloud job or establish hosted readiness.

The receipt regression changes `quality_check_passed` to `true`, refusing an attestation for a quality rung the converter did not run. The production private-draft receipt correctly records `false`; writing `false` again does not tamper with it. The admission fixtures reuse the configured estate with production-shaped service-account names and an immutable egress sidecar image, retaining the successful submission, replay, cancellation and owner-boundary assertions.

On the merged API base, deliberate eager-body, global-quota and skipped-post-lock-recheck mutations each fail their strengthened regression. Distinct transactions give preview requests distinct database timestamps, matching production requests. The migration refusal assertion uses the current records-or-previews guard message; no migration or runtime code changes here.

Successor insertion is checked before any version-link update; the separate linked-successor case retains that path. Withdrawal requires a non-null first timestamp before retry equality. Revalidation checks the archive digest in both its frozen request and companion pin. Disabling insertion lineage, omitting the timestamp, or corrupting either archive pin independently fails its regression.

Exact runtime receipts now permit private generated source tasks on both Docker
and GCP Batch, for standalone and grouped owner submissions. Admission still
requires the stored task ID and digest, validation timestamp and evidence digest.
Missing validation or evidence refuses before registry work. These execution
checks do not set security approval, accepted state or public visibility. Hosted
acceptance remains pending.

Supplied-project API cases exercise Docker and GCP Batch admission with the production frozen-request envelope. They check repository and commit persistence, changed-commit idempotency refusal, and replay of legacy JSON options that omitted the new fields. These mocked admission cases do not establish hosted execution or publication approval.
