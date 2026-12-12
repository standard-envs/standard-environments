---
type: research
title: "Identity and BYOK Specification Review Ledger"
description: "Open decisions and two pending user review rounds for the draft identity, credential custody, and run authorization specification."
status: draft
timestamp: "2026-10-11T17:38:32Z"
tags: [security, byok, specification, review]
verified:
  - by: "claude/docker-auto-publish"
    at: "2026-10-12T17:00:00Z"
    details: "Dependency-only (Docker auto-publish, 2026-10-12): a note this change's dependency-only entries cascade from; the Docker lane's publish hold changed in sandbox.py, the jobs and run-groups routers and the worker's remap, and this note's own text was not changed."
    method: "Dependency-only: not read against the change; named only because a note it depends on gained an entry. The note was not re-read."
    status: unknown
  - by: "claude/batch-graded-in-place"
    at: "2026-10-12T00:52:43Z"
    details: "Attestation only (gcpbatch grades in place, 2026-10-12): auth-byok-run-security-spec.md, which this note depends on, changed only its verification record. Earlier: Email from the token (2026-10-08): Attestation only: required because auth-byok-run-security-spec.md was re-stamped; its text did not change (PrincipalRepository.resolve gained a keyword-only email argument used only to store users.email for display). This note's body was not re-read. Earlier: Attestation only (launch spend limit, 2026-10-06): a launch may state a per-task gateway spend limit; no claim in this note moves. Earlier: Runner preparation review: the related specification now records the job image-proof fields and configured-reference identity; the pending design-review rounds and decisions below are unchanged. Earlier: Review fix (2026-10-03): the rollout plan is named by its `.notes` path as text instead of a link, since `.notes` is absent from a portable checkout. Docs folded into okf (2026-10-03): the multi-PR rollout plan moved out of the repository to .notes/plans/2026-09-05-001-feat-auth-byok-rollout-plan.md; the source entry and the inline link follow it. No other text changed. Earlier: OKF sweep (2026-10-02): the implementation-readiness paragraph says the WorkOS foundation work landed on main; the worktree lane it named no longer exists. Earlier: Attestation only (in-app plugins, 2026-10-11): no text changes; its upstream spec gained a section on plugin runs spending an admin's credential. Earlier: Email from the token (2026-10-08): Attestation only: required because auth-byok-run-security-spec.md was re-stamped; its text did not change (PrincipalRepository.resolve gained a keyword-only email argument used only to store users.email for display). This note's body was not re-read. Earlier: Attestation only (launch spend limit, 2026-10-06): a launch may state a per-task gateway spend limit; no claim in this note moves. Earlier: Runner preparation review: the related specification now records the job image-proof fields and configured-reference identity; the pending design-review rounds and decisions below are unchanged. Earlier: Review fix (2026-10-03): the rollout plan is named by its `.notes` path as text instead of a link, since `.notes` is absent from a portable checkout. Docs folded into okf (2026-10-03): the multi-PR rollout plan moved out of the repository to .notes/plans/2026-09-05-001-feat-auth-byok-rollout-plan.md; the source entry and the inline link follow it. No other text changed. Earlier: OKF sweep (2026-10-02): the implementation-readiness paragraph says the WorkOS foundation work landed on main; the worktree lane it named no longer exists."
    method: "Searched the body for [[steps]], shared mode, sandbox columns, environment_kwargs and regrade; it names none of them. Earlier: Email from the token (2026-10-08): Attestation only: required because auth-byok-run-security-spec.md was re-stamped; its text did not change (PrincipalRepository.resolve gained a keyword-only email argument used only to store users.email for display). This note's body was not re-read. Earlier: Attestation only (launch spend limit, 2026-10-06): required because auth-byok-run-security-spec.md was re-attested; searched this body for budget, max_spend, spend limit, spend cap, per-run and 461 and read the one hit (per-run-group replacement credentials): no sentence describes a run's gateway budget. Earlier: Scoped attestation only: read the related runner-preparation annotation against JobSubmission and this ledger; it changes neither the identity and BYOK proposal nor the two pending user review rounds. Earlier: Docs folded into okf (2026-10-03): attestation only for the body. Confirmed the plan file exists at the new .notes path. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Earlier: OKF sweep (2026-10-02): searched the ledger for the two claims the spec changed (the foundation worktree lane and non-owner operator retries); read the implementation-readiness paragraph against the repo, where the WorkOS adapter and its runbook are on main and no such worktree exists. Earlier: Attestation only (CLI model listing, 2026-10-02): config.py adds cli_model_listing_enabled, the worker gains the cli-model-listing sweep and credentials.py gains refresh_subscription_credential_if_due and publish_rotated_sign_in; the review findings here do not concern the sweep; read against the diff. Earlier: Searched this review for submitter, owner credential and plugin; its findings concern V1 credential custody, which plugin runs keep (the job is submitted as the credential's owner). Not re-read otherwise. Earlier: Email from the token (2026-10-08): Attestation only: required because auth-byok-run-security-spec.md was re-stamped; its text did not change (PrincipalRepository.resolve gained a keyword-only email argument used only to store users.email for display). This note's body was not re-read. Earlier: Attestation only (launch spend limit, 2026-10-06): required because auth-byok-run-security-spec.md was re-attested; searched this body for budget, max_spend, spend limit, spend cap, per-run and 461 and read the one hit (per-run-group replacement credentials): no sentence describes a run's gateway budget. Earlier: Scoped attestation only: read the related runner-preparation annotation against JobSubmission and this ledger; it changes neither the identity and BYOK proposal nor the two pending user review rounds. Earlier: Docs folded into okf (2026-10-03): attestation only for the body. Confirmed the plan file exists at the new .notes path. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Earlier: OKF sweep (2026-10-02): searched the ledger for the two claims the spec changed (the foundation worktree lane and non-owner operator retries); read the implementation-readiness paragraph against the repo, where the WorkOS adapter and its runbook are on main and no such worktree exists. Earlier: Attestation only (CLI model listing, 2026-10-02): config.py adds cli_model_listing_enabled, the worker gains the cli-model-listing sweep and credentials.py gains refresh_subscription_credential_if_due and publish_rotated_sign_in; the review findings here do not concern the sweep; read against the diff."
    status: pass
sources:
  - resource: "okf/architectures/auth-byok-run-security-spec.md"
  - resource: "services/api/src/ge_api/services/credentials.py"
related:
  - "okf/architectures/auth-byok-user-flows.md"
  - "okf/architectures/auth-byok-run-security-spec.md"
depends_on: []
implements: []
supersedes: []
covers: []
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
multi-PR plan (`.notes/plans/2026-09-05-001-feat-auth-byok-rollout-plan.md`, in the owner's private notes), explicitly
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
foundation work was done in a `.worktrees/auth-workos-foundation` lane and has since
landed on main ([foundation runbook](../runbooks/workos-auth-foundation.md)); real-provider
configuration and applicable vendor, provider, funding and operational decisions remain
open. This is not public-deployment approval or a claim of two formal review rounds.
The implementation plan's execution ledger records progress; T01–T23 define future evidence.

**2026-09-25 follow-up:** the specification's new "Dev role and owner-only actions" section is implemented by the invite-friends change ([ADR-0010](../adrs/adr-0010-invite-only-hosted-dev.md)). This does not mark the full review complete.

The invite-only sign-in decision is superseded by the planned open sign-up cutover in [ADR-0035](../adrs/adr-0035-open-self-signup.md).

## Skill2Env owner flow (removed 2026-11-21)

Skill2Env was removed on 2026-11-21 (#2571), with its native generation credential channel and credential-free validation VM. Its generated-task tables, privacy triggers and receipts remain until the tables are dropped, and the receipts still gate launches: `_require_generated_validation` in `sandbox.py` refuses a generated task version with no exact Skill2Env receipt, which an edited version can no longer get. See [Skill2Env private task conversion](skill2env-authoring.md).
