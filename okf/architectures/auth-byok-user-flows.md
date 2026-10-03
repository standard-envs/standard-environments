---
type: architecture
title: "Draft User Flows: Sign-in, Credentials, and Runs"
description: "Product-first walkthroughs for personal BYOK execution, credential recovery, billing clarity, and cancellation before implementation."
status: draft
timestamp: "2026-10-03T00:57:05Z"
tags: [user-flows, security, byok, identity]
verified:
  by: "claude/cli-model-lists"
  at: "2026-10-03T01:25:06Z"
  details: "Earlier: Stale-claim repair (2026-10-02): searched the flows for retry, substitution, replacement and vault after the spec baseline was corrected; read Flow 4 against credentials.reresolve_for_retry; the other flows describe proposals and stand. U11 (2026-10-02): searched for the worker key, worker credential, service-account key and vault-held platform credentials; no hit; the BYOK flows it describes are untouched by the impersonation change. Attestation only (user_cli_models, 2026-10-02): replace_credential_secret and revoke_credential now also call drop_credential_listings, which deletes only that credential's stored CLI model lists; the onboarding, replace and revoke flows here keep their steps; read against the credentials.py diff, so no claim here moved. Earlier: Local WorkOS platform-spend correction (2026-10-01): re-read the companion draft funding and review-status claims against the amended security spec; local OIDC now requires the owner for platform spend, personal-credential selection is unchanged, and no pending design review is marked complete. Earlier: Harness release sync (2026-09-30): companion of the run security spec, whose attestation moved but whose text did not; the added JobService.sync_harness_releases reads npm and writes harness_releases only, and nothing here describes either. Earlier: Run-group cancel drains (2026-09-30): Flow 6's Cancel group line now says it stops unstarted trials and lets launched ones finish and grade, shown as 'cancelling — N finishing'; re-read against run-groups-table.tsx and run_groups.cancel_run_group. Earlier: Self-hosted alias quant (2026-09-30): companion of auth-byok-run-security-spec, touched because run_group_retries.py _clone_gateway_route now also copies the frozen self-hosted reasoning facts; re-read the retry and credential-selection passages here, which that change leaves as they were. Attestation only. Earlier: Sign-in required (2026-09-30): read against (app)/layout.tsx, app/page.tsx and app/auth/sign-in/page.tsx (the Browse benchmarks link is gone). Earlier: Invite friends (2026-09-25): read against auth-config.ts isPublicPath/signInHref, (app)/layout.tsx, app/auth/sign-in/page.tsx, app/auth/start/route.ts and app-shell.tsx; web auth and benchmarks suites green; no real-provider sign-in claimed. Earlier: Runner code per job (2026-09-23): reviewed because okf/architectures/auth-byok-run-security-spec.md, which this note depends on, was restamped for the runner-code change; nothing this note documents changed. Earlier: ticket 472 (2026-09-22): auth-byok-run-security-spec.md was restamped only (its mapped service.py changed in `_recheck_image_publish`, unrelated to BYOK); re-read this note against it, no body change on either side. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: re-attested with auth-byok-run-security-spec (that doc's only touch was a note re-attestation for an unrelated service.py change); 420: re-attested with auth-byok-run-security-spec; the CheaperInference sync cadence change carries no credential material and does not widen plaintext custody or touch these pages' subject matter; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. 422: re-attested with auth-byok-run-security-spec (pending_image_publish_* columns on job_submissions carry no credential material); then as before: PR348 late security review dependency re-attestation: cache pricing, stale activation refusal, and canonical result identity changed behind existing flows. No proposed UX below changed. Local WorkOS platform-spend correction (2026-10-01): re-read the companion draft funding and review-status claims against the amended security spec; local OIDC now requires the owner for platform spend, personal-credential selection is unchanged, and no pending design review is marked complete. Earlier: Flow 1 step 1 and the invite-only section now say every page asks a signed-out visitor to sign in; visitor browsing was removed on 2026-09-30."
  method: "Attestation only (CLI model listing, 2026-10-02): config.py adds cli_model_listing_enabled, the worker gains the cli-model-listing sweep and credentials.py gains refresh_subscription_credential_if_due and publish_rotated_sign_in; the onboarding, replace and revoke flows keep their steps; read against the diff."
  status: pass
sources:
  - resource: "docs/plans/2026-09-05-001-feat-auth-byok-rollout-plan.md"
  - resource: "okf/architectures/auth-byok-run-security-spec.md"
  - resource: "services/api/src/ge_api/services/credentials.py"
related:
  - "okf/architectures/auth-byok-run-security-spec.md"
  - "okf/architectures/auth-byok-spec-review.md"
depends_on: []
implements: []
supersedes: []
---

# Draft User Flows: Sign-in, Credentials, and Runs

**Proposed UX for review, not implemented behavior.** On 2026-09-05 the user asked
to begin, then steered the next step to reviewing user flows first. No application
changes had been made. Start review here, then reconcile the detailed security spec.

The [multi-PR implementation plan](../../docs/plans/2026-09-05-001-feat-auth-byok-rollout-plan.md)
maps these flows to WorkOS, existing Settings/launcher changes, credential custody,
runtime isolation and release verification. Screen B reuses the existing launcher.

The benchmark detail page's bulk graded-result expansion is a read-only follow-up
surface, not a launch or credential flow. It does not select tasks, reuse a key, or
start paid work, so the proposed flows below remain unchanged.

## Initial scope

The simple case is one selected credential for each required role/provider in a run.
Do not build fallback chains, remembered replacement rules, bulk credential switching,
or shared team credentials yet. This does not impose a new limit of one saved key per
account, or assume one key can serve every provider. If a run needs an independent
judge credential, show that requirement before launch.

Use familiar product surfaces: sign-in, Settings → Credentials, the existing task or
benchmark launcher, a run detail page, and a group's failed-runs view. The screen
names and copy below are proposals, not claims about existing controls.

```mermaid
flowchart TD
    A[Sign in] --> B[Choose task or benchmark]
    B --> C{Required credentials ready?}
    C -- No --> D[Add credential in Settings]
    D --> C
    C -- Yes --> E[Review model, credentials, payer and run limits]
    E --> F[Start run]
    F --> G[Follow progress and results]
    G --> H{Credential problem?}
    H -- Yes --> I[Explain problem and stop affected work]
    I --> J[Reconnect or add a credential in Settings]
    J --> K[Explicitly review and start a new run]
    H -- No --> L[View result or cancel]
```

## Flow 1 — Sign in and return to the task

**Intent:** “I want to run this benchmark.”

1. A signed-out person sees only the sign-in page (since 2026-09-30); once signed in they browse tasks and benchmarks.
2. Starting a run prompts sign-in when required. The pending task selection is retained.
3. After sign-in, return to the launcher with that selection. Do not launch or create
   a paid operation simply because login succeeded.
4. If no usable credential is available, show “Add a credential to run this model”
   with **Add credential** and **Back** actions.

Cancellation or a failed sign-in leaves the run unsubmitted. Account recovery uses
the identity provider's supported flow. A returning user must regain their existing
account rather than having an unrelated identity silently linked by matching email.

**Review:** which login methods should be shown at launch? WorkOS is the chosen
direction; the exact methods and recovery UX remain to be selected.

## Flow 2 — Add a provider credential

**Intent:** “Use my provider account for model calls.”

1. In Settings → Credentials, choose a supported provider.
2. Enter a recognizable label and an API key in a concealed input. Use a provider
   connection flow only when that route has been explicitly supported and approved.
3. Explain before saving: “General Environments will store this credential so it can
   make authorized model calls for your runs. Provider charges use the account behind
   this credential.” Do not claim we can verify that billing account from the key.
4. **Save credential** stores it and shows the result: ready, needs attention, or
   verification temporarily unavailable. A timeout is not labeled an invalid key.
5. Show only provider, label, safe hint, status and relevant last-use information.
   Never display the saved secret in a details page or normal response.
6. **Return to run setup** restores the pending task selection. The user still reviews
   and starts the run explicitly.

Saving a credential does not start, retry, or rebind existing work. Validation should
not launch a benchmark; any proposed billable validation call needs its own UX decision.

**Review:** API-key entry is the initial proposed route. “Connect subscription” is
not a generic button until each provider's permissions and technical flow are proven.

## Flow 3 — Review and start a task or benchmark

**Intent:** “Run these tasks with this model and my credential.”

1. Choose the task(s), harness/model, and execution settings in the existing launcher.
2. Show the selected credential by provider and label. If only one compatible key
   exists, it may be visibly preselected; the launch review identifies it.
3. For graded work, show the judge's model and credential/funding route separately.
   An unavailable required credential blocks launch with a direct Settings action.
4. Summarize selected tasks, repetitions, retry allowance, model-call funding and
   execution charges. Distinguish a cost estimate from an enforced limit. Do not
   describe BYOK model calls as covering GE compute charges.
5. For a supported native harness that receives a raw key, disclose that exposure
   before launch. Do not promise the running agent cannot read a key it must receive.
6. **Start run** authorizes the displayed configuration. Show the accepted run/group
   and progress link; repeated clicks or network retries must not duplicate execution.

For a benchmark using multiple providers, identify every missing binding before
launch. Do not silently omit tasks or guess that one provider's key works for another.
Changing Settings afterward does not change the credential attached to this run.

**Review:** who funds judge calls, what execution charges appear, and which limits
can actually be enforced? These must be settled before finalizing the launch summary.

## Flow 4 — Credential fails before or during execution

**Intent:** “Tell me what happened and how to continue without unexpected charges.”

1. The run detail/group shows the affected work and an actionable reason, for example:
   “This run cannot use ‘Personal OpenAI’. Check the credential in Settings.”
2. Distinguish reconnect-required, revoked, insufficient access, and temporary service
   failure when the cause is known. Do not expose raw provider errors containing secrets.
3. No other saved credential is selected automatically. Do not retry an invalid key
   indefinitely. A bounded transient retry may keep the same authorized credential.
4. **Manage credential** opens Settings with safe context. Successful tasks remain
   successful; affected work is not presented as a valid score of zero.
5. Reconnecting the same supported identity may restore its usability. The user can
   then explicitly retry eligible work under the existing run/retry policy.
6. Pasting a different API key creates a new saved credential. For the initial scope,
   the user returns to a new run setup, selects it, reviews scope/cost and starts that
   new run. Saving it does not resume old work. A future “Use another credential and
   retry” flow will need its own explicit confirmation and preserved lineage.

If the outage began after execution started, show any incurred cost truthfully.
Stopping future use cannot undo provider requests already accepted.

**Proposed copy:** “No other credential was used. Reconnect this credential to retry,
or start a new run with a different credential.” Only show this statement when the
backend can substantiate it; run-group retries already refuse rather than
substituting (`reresolve_for_retry`), so it can for those.

## Flow 5 — Disable a credential and stop affected work

**Intent:** “Stop using this key.”

1. Settings shows the credential's affected queued and running work.
2. **Disable credential** makes the impact clear: new use is blocked and affected
   running work will be stopped. This must remain available to an authorized signed-in
   owner during a fresh-authentication service outage.
3. After disablement commits, show “Disabled — stopping N runs” while cleanup is
   pending. Do not show “all access revoked” merely because the Settings row changed.
4. When termination/runtime revocation is confirmed, update the affected run states.
   Unrelated runs and credentials remain unaffected.
5. Explain that disabling use in GE does not necessarily revoke the key at its provider.
   Provide the appropriate provider-management guidance when needed.

Material deletion is a separate lifecycle action. Its final retention/deletion copy
depends on the chosen vault and audit policy; no promise of immediate erasure from
backups belongs in this flow until that policy is defined.

## Flow 6 — Leave, return, or cancel

**Intent:** “Can I close the browser while my benchmark runs?”

- Closing the browser or ordinary sign-out leaves already authorized work running
  within its agreed scope and limits. State this near active-run sign-out if needed.
- Signing back in returns the owner to durable progress and results.
- **Cancel run** stops that run. **Cancel group** stops every trial that has not
  started and lets launched ones finish and grade, reporting "cancelling — N
  finishing" until they do. Signing out is not the cancellation control.
- Account suspension, credential disablement and run cancellation remove authority;
  they do not silently move execution to a platform-funded or another user's key.

## Review order and next deliverable

### Screen A — Settings: add a credential

```text
Add credential

Provider       [OpenAI                       v]
Label          [Personal OpenAI               ]
API key        [••••••••••••••••••••••••••••••]

This credential will be stored for your authorized runs.
Provider charges use the account behind this credential.

[Cancel]                         [Save credential]
```

On success, show the metadata card below. “Ready” is conditional on the supported
validation result; a saved but unverified credential has a distinct status. A pending
save disables repeat submission. Failure preserves the label/provider without echoing
the secret into error copy, analytics or a URL.

```text
Personal OpenAI                         Ready
OpenAI · API key · …[safe hint]

[Return to run setup]    [Disable credential]

Saving this credential has not started any runs.
```

### Screen B — Launcher: review before starting

```text
Review run

Tasks                 10 selected
Attempts              1 per task
Agent                 [selected harness and model]
Agent credential      Personal OpenAI · OpenAI
Judge                 [required judge, or Not required]
Judge funding         [explicit configured funding route]

Model charges         Your selected provider account(s)
Execution charges     [approved product pricing]
Estimated total       [estimate, or Estimate unavailable]
Retry allowance       [selected retry policy]
Enforced limits       [only limits actually supported]

[Back to setup]                         [Start run]
```

Bracketed values represent required design inputs, not text to ship. Do not enable
launch while a required credential/funding route is unresolved. If an estimate is
unavailable, the product must decide whether a verified limit suffices for launch;
neither “free” nor a fabricated zero is an acceptable substitute. With no judge, hide
its credential/funding controls and show “Not required” in the summary.

### Screen C — Run detail: credential needs attention

```text
Run needs attention

The selected credential “Personal OpenAI” is unavailable.
No other credential was used.

Completed tasks       [count]
Affected tasks        [count and status]
Cost incurred         [known amount, or usage pending]

[Manage credential]                     [View details]
```

The reason changes when known: “disabled,” “provider rejected this key,” or “provider
temporarily unavailable.” Do not label every service outage a bad credential. The
details retain completed results and distinguish failed, blocked, and stopping work.

After Settings recovery, show **Retry eligible work** only if the original credential
is usable and the retry policy allows it. Otherwise show **Set up a new run**, returning
to editable setup with a visible task selection and credential review. Neither action
on this screen saves a new secret or starts a replacement run without the next explicit
launch step. Preselect only the intended failed subset when that can be represented
accurately; otherwise require the user to select tasks again.

First walk through flows 2–4 together: save a key, start a benchmark, recover from a
credential problem. Resolve payer wording and the new-run recovery choice. Then review
sign-in/recovery, disablement and cancellation, including their failure states.

After agreement on these screen drafts, reconcile them with the detailed
specification's requirements and acceptance tests. The per-run-group replacement
preview/receipt system stays a future design, not a prerequisite for this initial UX.
No vendor provisioning or application implementation has been performed for these flows.

## Implemented: invite-only sign-in, required for every page (2026-09-25, 2026-09-30)

Every page asks a signed-out visitor to sign in; the visitor browsing of benchmarks that shipped on 2026-09-25 was removed on 2026-09-30. The page goes to `/auth/sign-in?returnTo=<path>`: a plain page saying access is by invitation, whose Continue button starts the WorkOS hosted form (email code, Google or GitHub) through `/auth/start` and returns to that path. Only invited emails can register. The owner then grants Dev in Settings → People ([ADR-0010](../adrs/adr-0010-invite-only-hosted-dev.md)).
