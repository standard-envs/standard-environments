---
type: architecture
title: "Harbor candidate acceptance"
description: "Harbor candidate acceptance delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "packages/ge-core/src/ge_core/plugins/skill2env/engine.py"
verified:
  by: "claude/code-review-history"
  at: "2026-10-09T20:40:10Z"
  method: "Attestation only (code-review run-folder row, 2026-10-09): control_plane_allowlist.toml gains one [[outside]] row for .code-review/src/review_core/launcher/run.py, which names /tmp only to refuse it as the review's run folder; searched the body for code-review, code review, /tmp, temp folder and outside rows: no sentence names this file or row (skill2env-02's one 'code review' hit is an unrelated restack passage). Earlier: Scoped private-creation correction: read only the changed creation, receipt and execution passages against engine.py, both phase runtimes, TaskPostChecker, the importer and sandbox admission. The affected Skill2Env core/API/worker suite passes 1,445 checks with two deselected; seven-source-file mypy and Ruff pass. A local existing-task packaging check preserves the python-dotenv task recipes and its 42-file project archive, without trial rewards. Fresh authoring and hosted creation remain pending. Earlier evidence: Attestation only (allow-list row name, 2026-10-06): control_plane_allowlist.toml's row for skill2env/local_runtime.py names _run_phase, the function that calls materialise_bundle, where it named run_phase; searched the body for run_phase, allow-list, control-plane and materialis: hits only on the operator's host allowlist and the phase runtime's trial runner; no sentence names the row's function. Earlier: PR 681: read shared validation CPU/RAM constants and creator allocation against settings/runtime. Candidate acceptance and per-task bounds remain unchanged. All 1464 affected checks pass with one Docker case excluded. The real local fake-login filesystem and private-network controls pass separately; no new Harbor conversion, model call or cloud acceptance is claimed."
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

The creator emits bounded task variants with agent/world and separate grader Dockerfiles. New creations retain structurally checked bytes and immutable image dependencies as private drafts, without Oracle/NOP trials or a validation timestamp. Explicit revalidation runs Oracle/NOP on the exact version. Neither receipt approves publication or establishes verifier tamper resistance.

Before retention, every authored world is built through the ordinary source builder and probed offline for its effective execution user, including creations without a project. The host preserves explicit user/group overrides or the observed image default for Harbor native-login ownership; nonexistent overrides fail before retention. Supplied projects also receive the existing Git compatibility checks. Non-project receipts record the user and build journal under `world_identity`, while supplied-project receipts retain `project_world`. Exact-version revalidation restores the admitted config after probing and does not rewrite an existing task version.

Creator memory limits and the fixed Harbor validation CPU/RAM limits live in the lightweight contracts module shared by settings and phase execution. This allocation check adds no Harbor import to readiness and changes neither candidate acceptance nor its task-size bounds.

Generation observes creator futures in completion order so an unexpected failure in any variant cancels active creators before waiting; inventory results retain variant order. Each terminal creator workspace is removed after its candidate is staged, including skipped, rejected and terminal-error results. Generation disposes private CLI state on every exit. Candidate roots cannot supply a `.gitignore` that hides verifier bytes from Harbor identity. A storage adapter outage marks only the affected variant as infrastructure-failed and preserves validated sibling receipts. The generation phase alone receives native authentication; the separately launched validator checks request identity, source digest, immutable image policy and offline runtime settings.

Progress notifications are advisory: an unavailable observer logs a bounded warning without cancelling completed creator work. Revalidation compares both Harbor content and the canonical layered archive before calling Harbor, including executable modes omitted from the content hash. Refusal tests cover changed task and archive digests, enabled runtime networking and a missing Dockerfile; no rejected case reaches Harbor or receives a retained archive or evidence receipt.

Private creation permits shared starting data in the world and grader without applying the byte-identical grading-copy gate; explicit validation retains that gate. Credential and private-source provenance checks remain active. Creation evidence records structural checks and explicitly leaves runtime validation false, without reward fields. Requested validation evidence records Oracle/NOP and schema checks. It leaves `quality_check_passed` false because this authoring audit does not run Harbor analyze; public review still requires that separate check.

Revalidation reads the edited task’s build policy and refuses hosts outside the operator allowlist before calling Harbor. Approved subsets retain their exact task and archive digests.

The parent handoff permits up to eight independently bounded task trees plus a 64 KiB inventory, with aggregate entry and byte limits scaled to that count. Each task keeps the 10,000-entry and 128 MiB limits; links, special files and an oversized inventory are refused before audit. Sparse-file and reduced-count regression fixtures exercise these limits without running Harbor.

Revalidation requires every inspected base and external image reference to carry the same content digest as its approval before calling the auditor or storing an archive. Registry mirrors with equal digests remain accepted; different base or external COPY digests and unpinned aliases are refused. These refusal tests use controlled audit rewards and local storage; they do not establish cloud or live Harbor acceptance.

The controlled task fixture includes `tests/Dockerfile`, matching the separate verifier environment written by the authoritative config. The registry fixture supplies both raw manifest bytes and image configs for the same immutable reference. A digest mismatch must raise the deterministic `BuildAuditError` with its exact mismatch message, rather than the transient registry error.

Validation enforces the request’s task count and variant indexes, disables the separate verifier environment’s runtime network, and checks the finalized tree bounds before storage. Generation and validation accept both source fingerprint wire forms. Candidate variants share one image resolver so a changing registry tag cannot select different bytes within the request.

Exact-version revalidation checks the canonical archive again after auditing and before persistence, so executable-mode changes cannot create an unreceipted archive. The adapter’s returned digest is still checked for storage consistency.

Generation rechecks task bounds after authoring `task.toml` and passes the admitted task cap to workflow analysis. Validation refuses equal or nested candidate paths before any audit and permits only one candidate for exact-version revalidation. The real auditor preserves the retained task’s equal-digest mirror approvals, so an unavailable selected mirror cannot pass by testing a different registry. These regressions use controlled registry and trial adapters; no live Harbor execution is claimed.

The shared auditor resolver permits at most 16 distinct image dependencies per candidate lookup, refusing excess references before any registry command. This bound applies to preparation and exact-version auditing; repeated references still reuse the digest cache. Multi-stage fixtures include internal COPY references so every declared stage is part of the inspected build.

Creation validates the creator’s realized archetype and verifier against the sampled primary and fallback choices before authoring or checking the task. Retained metadata records those realized values and the sampled presentation axes. Validation preserves the recognized `postcheck_failed` inventory code; unknown diagnostics become the bounded `creation_failed` code.

The phase runtime injects `SecuredHarborTrialRunner`, which selects GE’s `SourceDockerEnvironment` without the upstream runner’s offline Compose overlay. Its `TaskImageBuilder` reads the recorded build-network policy for both role builds. The legacy offline runner does not establish allowlist behavior, and the validator has no implicit auditor fallback.

Validation runs tree scans, source-bundle loading, Harbor content hashing and deterministic postchecks in worker threads, sequentially, so bounded candidate I/O does not block event-loop heartbeats. Nine regressions require an actual loop callback while each operation is pending, including exact-version revalidation. The pinned Harbor Packager reads only the root `.gitignore`; nested ignore files cannot alter its filtering rules.
