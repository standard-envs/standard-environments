---
type: architecture
title: "Draft User Flows: Sign-in, Credentials, and Runs"
description: "Product-first walkthroughs for personal BYOK execution, credential recovery, billing clarity, and cancellation before implementation."
status: draft
timestamp: "2026-10-11T17:38:32Z"
tags: [user-flows, security, byok, identity]
verified:
  - by: "claude/docker-auto-publish"
    at: "2026-10-12T17:00:00Z"
    details: "Dependency-only (Docker auto-publish, 2026-10-12): a note this change's dependency-only entries cascade from; the Docker lane's publish hold changed in sandbox.py, the jobs and run-groups routers and the worker's remap, and this note's own text was not changed."
    method: "Dependency-only: not read against the change; named only because a note it depends on gained an entry. The note was not re-read."
    status: unknown
  - by: "claude/batch-graded-in-place"
    at: "2026-10-12T00:52:43Z"
    details: "Attestation only (gcpbatch grades in place, 2026-10-12): auth-byok-run-security-spec.md, which this note depends on, changed only its verification record. Earlier: Email from the token (2026-10-08): Attestation only: required because auth-byok-run-security-spec.md was re-stamped; its text did not change (PrincipalRepository.resolve gained a keyword-only email argument used only to store users.email for display). This note's body was not re-read. Earlier: Attestation only (launch spend limit, 2026-10-06): a launch may state a per-task gateway spend limit; no claim in this note moves. Earlier: Runner preparation review: the related specification records automatic image preparation; the proposed sign-in, credential, launch and cancellation flows below are unchanged. Earlier: Review fix (2026-10-03): the rollout plan is named by its `.notes` path as text instead of a link, since `.notes` is absent from a portable checkout. Docs folded into okf (2026-10-03): the multi-PR rollout plan moved out of the repository to .notes/plans/2026-09-05-001-feat-auth-byok-rollout-plan.md; the source entry and the inline link follow it. No other text changed. Earlier: OKF sweep (2026-10-02): no text change. The spec's two corrected sentences (foundation work landed on main; non-owner operator retries follow may_spend_platform) have no counterpart in these flows. Earlier: Attestation only (in-app plugins, 2026-10-11): no text changes; the admin Plugins settings section picks one of the admin's own credentials through the existing credentials list. Earlier: Email from the token (2026-10-08): Attestation only: required because auth-byok-run-security-spec.md was re-stamped; its text did not change (PrincipalRepository.resolve gained a keyword-only email argument used only to store users.email for display). This note's body was not re-read. Earlier: Attestation only (launch spend limit, 2026-10-06): a launch may state a per-task gateway spend limit; no claim in this note moves. Earlier: Runner preparation review: the related specification records automatic image preparation; the proposed sign-in, credential, launch and cancellation flows below are unchanged. Earlier: Review fix (2026-10-03): the rollout plan is named by its `.notes` path as text instead of a link, since `.notes` is absent from a portable checkout. Docs folded into okf (2026-10-03): the multi-PR rollout plan moved out of the repository to .notes/plans/2026-09-05-001-feat-auth-byok-rollout-plan.md; the source entry and the inline link follow it. No other text changed. Earlier: OKF sweep (2026-10-02): no text change. The spec's two corrected sentences (foundation work landed on main; non-owner operator retries follow may_spend_platform) have no counterpart in these flows."
    method: "Searched the body for [[steps]], shared mode, sandbox columns, environment_kwargs and regrade; it names none of them. Earlier: Email from the token (2026-10-08): Attestation only: required because auth-byok-run-security-spec.md was re-stamped; its text did not change (PrincipalRepository.resolve gained a keyword-only email argument used only to store users.email for display). This note's body was not re-read. Earlier: Attestation only (launch spend limit, 2026-10-06): required because auth-byok-run-security-spec.md was re-attested; searched this body for budget, max_spend, spend limit, spend cap, per-run and 461 and read the one hit (per-run-group replacement credentials): no sentence describes a run's gateway budget. Earlier: Scoped attestation only: read the related runner-preparation annotation against JobSubmission and the flows below; no principal, credential, consent or launch-route fields changed, and this does not certify the draft flows as implemented. Earlier: Docs folded into okf (2026-10-03): attestation only for the body. Confirmed the plan file exists at the new .notes path. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Earlier: OKF sweep (2026-10-02): searched the flows for worktree, foundation lane, operator retry, non-owner and launched; the only hit is Flow 5's cancellation wording, which the spec change does not touch. Earlier: Attestation only (CLI model listing, 2026-10-02): config.py adds cli_model_listing_enabled, the worker gains the cli-model-listing sweep and credentials.py gains refresh_subscription_credential_if_due and publish_rotated_sign_in; the onboarding, replace and revoke flows keep their steps; read against the diff. Earlier: Searched for Settings, credential selection and plugin; the flows it maps are unchanged, and the new section only reads GET /settings/credentials. Not re-read otherwise. Earlier: Email from the token (2026-10-08): Attestation only: required because auth-byok-run-security-spec.md was re-stamped; its text did not change (PrincipalRepository.resolve gained a keyword-only email argument used only to store users.email for display). This note's body was not re-read. Earlier: Attestation only (launch spend limit, 2026-10-06): required because auth-byok-run-security-spec.md was re-attested; searched this body for budget, max_spend, spend limit, spend cap, per-run and 461 and read the one hit (per-run-group replacement credentials): no sentence describes a run's gateway budget. Earlier: Scoped attestation only: read the related runner-preparation annotation against JobSubmission and the flows below; no principal, credential, consent or launch-route fields changed, and this does not certify the draft flows as implemented. Earlier: Docs folded into okf (2026-10-03): attestation only for the body. Confirmed the plan file exists at the new .notes path. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Earlier: OKF sweep (2026-10-02): searched the flows for worktree, foundation lane, operator retry, non-owner and launched; the only hit is Flow 5's cancellation wording, which the spec change does not touch. Earlier: Attestation only (CLI model listing, 2026-10-02): config.py adds cli_model_listing_enabled, the worker gains the cli-model-listing sweep and credentials.py gains refresh_subscription_credential_if_due and publish_rotated_sign_in; the onboarding, replace and revoke flows keep their steps; read against the diff."
    status: pass
sources:
  - resource: ".notes/plans/2026-09-05-001-feat-auth-byok-rollout-plan.md"
  - resource: "okf/architectures/auth-byok-run-security-spec.md"
  - resource: "services/api/src/ge_api/services/credentials.py"
related:
  - "okf/architectures/auth-byok-run-security-spec.md"
  - "okf/architectures/auth-byok-spec-review.md"
depends_on: []
implements: []
supersedes: []
covers: []
---

# Draft User Flows: Sign-in, Credentials, and Runs

**Proposed UX for review, not implemented behavior.** On 2026-09-05 the user asked
to begin, then steered the next step to reviewing user flows first. No application
changes had been made. Start review here, then reconcile the detailed security spec.

The multi-PR implementation plan (`.notes/plans/2026-09-05-001-feat-auth-byok-rollout-plan.md`, in the owner's private notes)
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

1. A signed-out person sees only the sign-in page (since 2026-09-30); once signed in they browse tasks and benchmarks whatever their profile (since 2026-10-15).
2. Starting a run prompts sign-in when required. The pending task selection is retained.
3. Launching is a write, so an account without a first and last name is refused and sent to Settings → Profile by the banner and the API's message; LinkedIn is optional. Do not launch or create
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
3. Explain before saving: “Standard Environments will store this credential so it can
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
- **Cancel run** stops that run. **Cancel group** stops trials that have yet
  to start. Outside campaigns, it also stops separate Batch graders that have
  yet to start. Work already running can finish. While it drains the group reads
  "cancelling — queued trials stopped; N running trials finishing and grading".
  Retrying another slot keeps the original Batch grader's Cancel in effect.
- Account suspension, credential disablement and run cancellation remove authority;
  they do not silently move execution to the owner's keys or another user's key.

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

Every page asks a signed-out visitor to sign in; the visitor browsing of benchmarks that shipped on 2026-09-25 was removed on 2026-09-30. The page goes to `/auth/sign-in?returnTo=<path>`: a plain page saying access is by invitation, whose Continue button starts the WorkOS hosted form (email code, Google or GitHub) through `/auth/start` and returns to that path. Below the invitation line it says that signing in agrees to the Terms, with the Terms linked to the landing site's terms page (`TERMS_URL`, built from `LANDING_ORIGIN` in `web/src/lib/site.ts`). Only invited emails can register. The owner then grants Dev in Settings → People ([ADR-0010](../adrs/adr-0010-invite-only-hosted-dev.md)).

## Skill2Env owner flow (removed 2026-11-21)

Skill2Env was removed on 2026-11-21 (#2571). My Tasks lost its source preview and native Codex credential selector, and the tasks it already generated still open as private tasks, but a committed edit of one cannot run, because its launch needs a Skill2Env receipt that revalidation used to renew. See [Skill2Env private task conversion](skill2env-authoring.md).

## Check usage in Settings (2026-11-05, stored answers and admin keys 2026-11-11)

The credentials header has **Check usage** to the left of **Add credential**. One click asks every live credential how much plan window or credit is left and shows the answer on that row. Revoked rows are skipped. It is the provider's allowance, not the platform compute books. An Anthropic sign-in uses one Claude Agent SDK turn on the stored token; a sign-in whose weekly or five-hour window is used up reads "This plan's limit was hit." Codex and grok sign-ins are included: the server calls the usage route each CLI calls, and the browser still never sees the secret. Pairs with no read say so on the row instead of showing a number.

Since 2026-11-11 the server stores each click's answers, one per credential, and the page shows them on every later visit with the time they were checked. The next click replaces them; a click that fails keeps them. A credential whose secret was replaced in Edit shows no stored answer until the next click, even when the replacement landed while a click was running: after each click the page re-reads the stored answers instead of showing the click's own reply. When the stored answers fail to load, a notice above the list says so, the credentials still show, and Check usage reads them again. An OpenRouter row shows the account's **credits left** (bought minus used), beside that key's own spend and, when set, its own cap or the budget that blocks it first.

OpenAI reports no balance to any API key, only spend, and only to an **admin key**. Settings offers **Admin key** as a third kind under OpenAI. An admin key never runs a model: it is never offered for a run, judge or default, and its row reads "billing only". Its own row shows the organization's spend this month. An OpenAI API key's Add and Edit forms have an **admin key** dropdown that picks a stored admin key by name, and many API keys can share one (an agent key and a grader key, say). The Add form preselects the admin key when the provider has exactly one. An assigned key's row then shows its own spend this month, found by the key's last four characters in that admin key's organization. A key with none assigned is told to assign one; two org keys sharing a last four, a key in no active project of that organization (archived projects are not listed), and a revoked admin key each get their own sentence. Rotating an API key through Edit keeps its admin key. Anthropic has no admin-key reader yet, because no Anthropic admin key has been probed.

OpenAI gives no balance to any key type: on 2026-11-11 `GET /v1/dashboard/billing/credit_grants` answered all five stored OpenAI keys (2 admin, 3 project) with 403 "must be made with a session key". So an admin key's Add and Edit forms take an optional **balance on the billing page (USD)** and the day it was **read on** (today by default). Each Check usage click then shows **estimated left** on the admin row: that amount less the organization's spend from the next day on, never below zero, with a sentence naming the amount, the spend and the day it counts from. When the spend passes the amount, the sentence says the balance is used up and asks for a new one in Edit. Spend on the entered day itself is not subtracted. A read-on day after tomorrow gets no estimate either: the row says that day has not come yet. OpenAI keeps costs for the past year only, so a balance read more than a year ago gets no estimate and the row asks for a newer one. Saving a new amount or day hides the admin key's saved answer, so no estimate from the old figure is shown, even from a check that was still running when the edit was saved; clearing the amount removes the balance. The admin row names the entered balance between clicks, and the assigned API keys keep their own month spend.

## Task secrets in Settings (2026-10-29)

The Credentials section's Hugging Face entry also lists the variable tasks read it
as. The add form says the token is given to a task that declares `HF_TOKEN`, in that
task's own run only; the stored row shows "tasks: HF_TOKEN". A provider only a
`TASK_SECRETS` row names (option `delivery` `task`) reads instead that the token is
given only to a task that declares the variable. A run whose task needs a
token the user has not saved fails at launch with "A secret this task declares is not
saved; add it in Settings > Credentials", and running it again after saving works.
