---
type: architecture
title: "Harbor candidate acceptance"
description: "Harbor candidate acceptance delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "packages/ge-core/src/ge_core/plugins/skill2env/engine.py"
verified:
  by: "codex/skill2env"
  at: "2026-10-05T18:34:01Z"
  method: "Final archive identity: read the new final-archive sentence against validate_candidates; a controlled audit chmod reached storage before the fix, and is now refused before storage. All 74 engine/contract/build-audit cases pass. Earlier: PR 680 follow-up: read the changed acceptance paragraphs against engine, contracts and BuildAuditor; controlled regressions reproduced 10 failures before the fix and 47 passing controls. The engine suite now passes 57 cases; a mutable-tag regression separately fails with per-variant resolvers. No live Harbor or cloud run is claimed. Earlier: Main restack fixtures (2026-10-05): read only the new fixture paragraph against authoritative_task_config, TaskPostChecker and BuildAuditor._resolve_base. Before correction, 14 focused cases failed and 34 controls passed; all 48 pass with a separate verifier Dockerfile, current registry config responses and the exact deterministic mismatch error. No production code or live Harbor execution changed. Earlier: Read engine and contracts against local boundary regressions using controlled audit rewards; live Harbor acceptance is deferred."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "packages/ge-core/tests/control_plane_allowlist.toml"
  - "packages/ge-core/src/ge_core/plugins/skill2env/engine.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/contracts.py"
  - "packages/ge-core/tests/plugins/skill2env/test_buildaudit.py"
  - "packages/ge-core/tests/plugins/skill2env/test_engine.py"
---

The creator emits bounded task variants. Trusted validation checks the exact candidate bytes, approves immutable base images, and runs Harbor Oracle and NOP. An accepted runtime receipt does not approve publication or establish verifier tamper resistance.

Generation observes creator futures in completion order so an unexpected failure in any variant cancels active creators before waiting; inventory results retain variant order. Each terminal creator workspace is removed after its candidate is staged, including skipped, rejected and terminal-error results. Generation disposes private CLI state on every exit. Candidate roots cannot supply a `.gitignore` that hides verifier bytes from Harbor identity. A storage adapter outage marks only the affected variant as infrastructure-failed and preserves validated sibling receipts. The generation phase alone receives native authentication; the separately launched validator checks request identity, source digest, immutable image policy and offline runtime settings.

Progress notifications are advisory: an unavailable observer logs a bounded warning without cancelling completed creator work. Revalidation compares both Harbor content and the canonical layered archive before calling Harbor, including executable modes omitted from the content hash. Refusal tests cover changed task and archive digests, enabled runtime networking and a missing Dockerfile; no rejected case reaches Harbor or receives a retained archive or evidence receipt.

Accepted evidence records Oracle/NOP and schema checks. It leaves `quality_check_passed` false because this authoring audit does not run Harbor analyze; public review still requires that separate check.

Revalidation reads the edited task’s build policy and refuses hosts outside the operator allowlist before calling Harbor. Approved subsets retain their exact task and archive digests.

The parent handoff permits up to eight independently bounded task trees plus a 64 KiB inventory, with aggregate entry and byte limits scaled to that count. Each task keeps the 10,000-entry and 128 MiB limits; links, special files and an oversized inventory are refused before audit. Sparse-file and reduced-count regression fixtures exercise these limits without running Harbor.

Revalidation requires every inspected base and external image reference to carry the same content digest as its approval before calling the auditor or storing an archive. Registry mirrors with equal digests remain accepted; different base or external COPY digests and unpinned aliases are refused. These refusal tests use controlled audit rewards and local storage; they do not establish cloud or live Harbor acceptance.

The controlled task fixture includes `tests/Dockerfile`, matching the separate verifier environment written by the authoritative config. The registry fixture supplies both raw manifest bytes and image configs for the same immutable reference. A digest mismatch must raise the deterministic `BuildAuditError` with its exact mismatch message, rather than the transient registry error.

Validation enforces the request’s task count and variant indexes, disables the separate verifier environment’s runtime network, and checks the finalized tree bounds before storage. Generation and validation accept both source fingerprint wire forms. Candidate variants share one image resolver so a changing registry tag cannot select different bytes within the request.

Exact-version revalidation checks the canonical archive again after auditing and before persistence, so executable-mode changes cannot create an unreceipted archive. The adapter’s returned digest is still checked for storage consistency.
