---
type: research
title: "Identity and BYOK Specification Review Ledger"
description: "Open decisions and two pending user review rounds for the draft identity, credential custody, and run authorization specification."
status: draft
timestamp: "2026-10-03T00:57:05Z"
tags: [security, byok, specification, review]
verified:
  by: "claude/cli-model-lists"
  at: "2026-10-03T01:25:03Z"
  details: "Earlier: Stale-claim repair (2026-10-02): searched the ledger for retry, substitution, vault, KMS and OIDC after the spec baseline was corrected; read D01-D03 and Pass 1 against credentials.reresolve_for_retry and factory.build_secret_store. U11 (2026-10-02): searched for the worker key, worker credential, service-account key and vault-held platform credentials; no hit; the BYOK flows it describes are untouched by the impersonation change. Attestation only (user_cli_models, 2026-10-02): replace_credential_secret and revoke_credential now also call drop_credential_listings, which deletes only that credential's stored CLI model lists; the review findings here do not concern stored lists; read against the credentials.py diff, so no claim here moved. Earlier: Local WorkOS platform-spend correction (2026-10-01): re-read the companion draft funding and review-status claims against the amended security spec; local OIDC now requires the owner for platform spend, personal-credential selection is unchanged, and no pending design review is marked complete. Earlier: Harness release sync (2026-09-30): companion of the run security spec, whose attestation moved but whose text did not; the added JobService.sync_harness_releases reads npm and writes harness_releases only, and nothing here describes either. Earlier: Run-group cancel drains (2026-09-30): required by the security spec's edit; re-read D06, D07 and the urgent disable/cancel paragraph: they concern emergency paths (suspension, disablement, job cancel), which still remove authority; the group-cancel exception is recorded in the spec's section 10; nothing here changed. Earlier: Self-hosted alias quant (2026-09-30): companion of auth-byok-run-security-spec, touched because run_group_retries.py _clone_gateway_route now also copies the frozen self-hosted reasoning facts; re-read the retry and credential-selection passages here, which that change leaves as they were. Attestation only. Earlier: Invite friends (2026-09-25): read the new specification section against ports/identity.py, platform_spend.py and deps.require_owner. Earlier: Runner code per job (2026-09-23): reviewed because okf/architectures/auth-byok-run-security-spec.md, which this note depends on, was restamped for the runner-code change; nothing this note documents changed. Earlier: ticket 472 (2026-09-22): auth-byok-run-security-spec.md was restamped only (its mapped service.py changed in `_recheck_image_publish`, unrelated to BYOK); re-read this note against it, no body change on either side. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: re-attested with auth-byok-run-security-spec (that doc's only touch was a note re-attestation for an unrelated service.py change); 420: re-attested with auth-byok-run-security-spec; the CheaperInference sync cadence change carries no credential material and does not widen plaintext custody or touch these pages' subject matter; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. 422: re-attested with auth-byok-run-security-spec (pending_image_publish_* columns on job_submissions carry no credential material); then as before: PR348 late security review dependency re-attestation: the BYOK boundary preserves optional cache prices and refuses stale queued snapshots without widening plaintext custody. No open decision below changed. Local WorkOS platform-spend correction (2026-10-01): re-read the companion draft funding and review-status claims against the amended security spec; local OIDC now requires the owner for platform spend, personal-credential selection is unchanged, and no pending design review is marked complete. Earlier: The specification gained a dev-role and owner-only-actions section implemented by the invite-friends change (ADR-0010); this ledger records it without marking the full review complete."
  method: "Attestation only (CLI model listing, 2026-10-02): config.py adds cli_model_listing_enabled, the worker gains the cli-model-listing sweep and credentials.py gains refresh_subscription_credential_if_due and publish_rotated_sign_in; the review findings here do not concern the sweep; read against the diff."
  status: pass
sources:
  - resource: "docs/plans/2026-09-05-001-feat-auth-byok-rollout-plan.md"
  - resource: "okf/architectures/auth-byok-run-security-spec.md"
  - resource: "services/api/src/ge_api/services/credentials.py"
related:
  - "okf/architectures/auth-byok-user-flows.md"
  - "okf/architectures/auth-byok-run-security-spec.md"
depends_on: []
implements: []
supersedes: []
---

# Identity and BYOK Specification Review Ledger

The [specification](auth-byok-run-security-spec.md) is a review-only draft v0.1.
No application, database, cloud, or vendor configuration changes are authorized by
this document. Automated document validation does not certify security or deployment.

**2026-09-05 follow-up:** the user deferred multiple-credential handling, asked to
begin, then selected user-flow review as the next step before coding. Review the
[user flows](auth-byok-user-flows.md) first. No application changes were made. The
initial proposed recovery for a different key is explicit new-run setup; the detailed
replacement-consent system is deferred. This does not mark either full review complete.

## Review sequence

The user subsequently agreed to WorkOS-first integration and requested a comprehensive
[multi-PR plan](../../docs/plans/2026-09-05-001-feat-auth-byok-rollout-plan.md), explicitly
for documentation. Its PR00–PR16 sequence and deferred extensions do not authorize
implementation or mark these design-review rounds complete.

- [ ] User round 1: walk through registration, launch, credential failure, Settings
  confirmation, native exposure, cancellation, and who pays for each role.
- [ ] Incorporate decisions into a versioned draft and resolve material open questions.
- [ ] User round 2: re-read the revised specification, acceptance scenarios, migration,
  provider restrictions, operational ownership, and remaining tradeoffs.
- [ ] Record approval of a specific version before implementation begins.

Neither round is completed by silence, an earlier request to implement a different
plan, or the drafting assistant's checks below.

Ticket 211's batched graded-result reader was rechecked against this ledger. It
returns persisted agent and judge credential-source categories such as platform,
BYO OAuth, or BYO API key, but no credential identifiers or secret material. The
read creates no paid work and changes none of the pending decisions or approval
gates below.

## Decisions requiring review

| ID | Proposed position | Decision/evidence still needed |
|---|---|---|
| D01 | Multiple-credential fallback and in-place replacement flows are deferred. Never substitute silently. | User deferred the advanced case; review explicit new-run recovery in user flow 4. Saving/defaulting a key never authorizes reuse for old work. |
| D02 | WorkOS AuthKit for identity; personal credential ownership in V1. | Confirm login methods, recovery/MFA policy and whether shared organization credentials are needed at launch. |
| D03 | Secret Manager is the baseline vault; preserve the store abstraction. (Shipped instead: the KMS envelope store behind `SecretStore`, PR #522.) | Compare verified WorkOS Vault pricing/limits/export and choose one authoritative backend. |
| D04 | API-key execution is the initial public route. | Provider-by-provider permission and technical proof before enabling subscription OAuth or native credential custody. |
| D05 | User-visible agent/judge funding and separate role credentials. | Decide judge payer options and product cost ceilings; preserve existing role-conflict checks. |
| D06 | Fresh authentication within five minutes for authority-increasing credential actions; preview expires in ten minutes. | Confirm UX and supported WorkOS assurance contract; emergency disable/cancel stays available. |
| D07 | Normal logout does not cancel submitted work; suspension/disable/cancel removes run authority. | Confirm product behavior and verify bounds across workers, caches, and streaming connections. |
| D08 | Five-second healthy-service gateway cutoff is a proposed acceptance target. | Measure pinned gateway behavior; specify expiry and partition policy before any customer promise. |
| D09 | Keep current LiteLLM hosting and harden it before public BYOK. | Backup/PITR, restore, encryption-key migration, owner-specific upstream routing and management isolation evidence. |
| D10 | Retain minimal secret-free audit evidence; separate disablement and material destruction. | Assign incident owners, retention/deletion policy, recovery time and recovery point objectives. |
| D11 | No blanket raw credential exposure in benchmark sandboxes. | Approve supported native routes individually, disclosure text, delivery/cleanup mechanism and egress controls. |

## Drafting checks — not user approval

Two author self-review passes were performed on 2026-09-05. These are not independent
security review or evidence that the acceptance suite has been implemented/passed.

**Pass 1: authority and user intent.** Traced the current retry selector: alternatives
are already saved, same-owner/provider/kind credentials; preferred selection does not
switch OAuth to API keys. Checked binding identity versus material refresh, Settings
preview scope, admin restrictions and default changes. Added an explicit exception
allowing urgent disable/cancel without step-up authentication, while prohibiting
authority-increasing use of that exception. Preserved current agent/judge conflict
checks rather than implicitly expanding permitted funding configurations.

**Pass 2: failure and provenance.** Walked double confirmation, stale previews, worker
claim races, revocation after approval, OAuth rotation/DB crash, duplicate external
provisioning and restore scenarios against the written requirements. Clarified that
an outage after a run starts cannot undo incurred cost. Added source-run provenance
for explicit configuration changes and an acceptance scenario for urgent disablement.
The draft requires integration evidence for these cases; none is claimed here.

## Implementation readiness

**Staged implementation authorized on 2026-09-05.** The user's subsequent explicit
request to implement supersedes the earlier documentation-only restriction. WorkOS
foundation work is isolated in `.worktrees/auth-workos-foundation`; real-provider
configuration and applicable vendor, provider, funding and operational decisions remain
open. This is not public-deployment approval or a claim of two formal review rounds.
The implementation plan's execution ledger records progress; T01–T23 define future evidence.

**2026-09-25 follow-up:** the specification's new "Dev role and owner-only actions" section is implemented by the invite-friends change ([ADR-0010](../adrs/adr-0010-invite-only-hosted-dev.md)). This does not mark the full review complete.
