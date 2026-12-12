---
type: architecture
title: "Draft Specification: Identity, BYOK, and Run Credential Security"
description: "Review-only specification for production identity, private user credentials, explicit run authorization and replacement consent, vault custody, and LiteLLM isolation."
status: draft
timestamp: "2026-10-12T03:00:00Z"
tags:
  - specification
  - security
  - identity
  - byok
  - credentials
  - consent
verified:
  - by: "claude/docker-auto-publish"
    at: "2026-10-12T17:00:00Z"
    details: "Dependency-only (Docker auto-publish, 2026-10-12): sandbox.py, the jobs and run-groups routers and the worker's image-publish remap changed so the Docker lane holds a job on the dataset publish; this note's own text was not changed."
    method: "Dependency-only: searched the body for image publish, ImagePublishPending, wait_reason, dataset-images publish and the Docker lane's image freeze; no passage was read against the change. The rest of the note was not read."
    status: unknown
  - by: "claude/in-app-plugins"
    at: "2026-10-12T03:00:00Z"
    details: "In-app plugins (2026-10-11): new section on the admin's credential a plugin run spends: the launch switch decides who may, the save takes only the admin's own, the per-run secret and sandbox, and the rotation check. Rewritten for the redesign: a plugin run is no job. Earlier: Email from the token (2026-10-08): Attestation only: no note text changes; PrincipalRepository.resolve gains a keyword-only email used only to store users.email for display. Earlier: Attestation only (launch spend limit, 2026-10-06): one optional launch field and its stored column; no claim in this note moves. Earlier: Runner preparation fields (2026-10-03): JobSubmission adds image proof, exact run and hold fields; its historical runner_image_workflow_id field stores the composite preparation identity. Scope is these job-field changes. Earlier: Review fix (2026-10-03): the rollout plan is named by its `.notes` path as text instead of a link, since `.notes` is absent from a portable checkout. Docs folded into okf (2026-10-03): the multi-PR rollout plan moved out of the repository to .notes/plans/2026-09-05-001-feat-auth-byok-rollout-plan.md; the source entry and the inline link follow it. No other text changed. Earlier: OKF sweep (2026-10-02): The implementation-lane sentence now says the foundation landed on main, and the dev-role retry sentence says the local exception is a dev_header fixture, not any local environment. Earlier: Attestation only (gcpbatch grades in place, 2026-10-12): a new job_submissions sandbox column and its copies on reruns; no credential or BYOK rule changes. Earlier: Email from the token (2026-10-08): Attestation only: no note text changes; PrincipalRepository.resolve gains a keyword-only email used only to store users.email for display. Earlier: Attestation only (launch spend limit, 2026-10-06): one optional launch field and its stored column; no claim in this note moves. Earlier: Runner preparation fields (2026-10-03): JobSubmission adds image proof, exact run and hold fields; its historical runner_image_workflow_id field stores the composite preparation identity. Scope is these job-field changes. Earlier: Review fix (2026-10-03): the rollout plan is named by its `.notes` path as text instead of a link, since `.notes` is absent from a portable checkout. Docs folded into okf (2026-10-03): the multi-PR rollout plan moved out of the repository to .notes/plans/2026-09-05-001-feat-auth-byok-rollout-plan.md; the source entry and the inline link follow it. No other text changed. Earlier: OKF sweep (2026-10-02): The implementation-lane sentence now says the foundation landed on main, and the dev-role retry sentence says the local exception is a dev_header fixture, not any local environment."
    method: "Read it against save_settings' read_credential (user_id is the saving admin), launch_plugin_run, ge_worker.plugin_runs (ensure_secret accessor, the finally delete), plugin_exec.sandboxed and cli_listing.rotation_of; the rest of the body was not re-read. Earlier: Email from the token (2026-10-08): Attestation only: read ID-01 and T21 against the change; accounts stay keyed by (provider, subject), and no authority check reads users.email (searched services/api/src for User.email). The rest of the note was not re-read. Earlier: Attestation only (launch spend limit, 2026-10-06): RunGroupLaunchRequest gains the optional max_spend_per_run_usd, run_groups stores it, and a launch's child and replacement jobs take it as their gateway budget; searched the body for budget, cap, limit, spend, per-run and launch request and read each hit against the diff: none describes a run's gateway budget or lists the launch request's fields. Earlier: Read the added JobSubmission fields and their composite-identity comment against the policy and publication call sites. Temporal calls still use the request workflow ID; the diff changes no principal, credential, vault, route or consent fields. This is a scoped attestation only; the draft security specification is otherwise unchanged. Earlier: Docs folded into okf (2026-10-03): attestation only for the body. Confirmed the plan file exists at the new .notes path. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Earlier: OKF sweep (2026-10-02): Read the status paragraph and the dev role section against services/api/src/ge_api/services/run_group_retries.py and services/api/src/ge_api/services/platform_spend.py. Earlier: Attestation only (CLI model listing, 2026-10-02): config.py adds cli_model_listing_enabled, the worker gains the cli-model-listing sweep and credentials.py gains refresh_subscription_credential_if_due and publish_rotated_sign_in; the run-security controls here are unchanged; read against the diff. Earlier: Searched the body for [[steps]], shared mode, sandbox columns, environment_kwargs and regrade; it names none of them. Earlier: Email from the token (2026-10-08): Attestation only: read ID-01 and T21 against the change; accounts stay keyed by (provider, subject), and no authority check reads users.email (searched services/api/src for User.email). The rest of the note was not re-read. Earlier: Attestation only (launch spend limit, 2026-10-06): RunGroupLaunchRequest gains the optional max_spend_per_run_usd, run_groups stores it, and a launch's child and replacement jobs take it as their gateway budget; searched the body for budget, cap, limit, spend, per-run and launch request and read each hit against the diff: none describes a run's gateway budget or lists the launch request's fields. Earlier: Read the added JobSubmission fields and their composite-identity comment against the policy and publication call sites. Temporal calls still use the request workflow ID; the diff changes no principal, credential, vault, route or consent fields. This is a scoped attestation only; the draft security specification is otherwise unchanged. Earlier: Docs folded into okf (2026-10-03): attestation only for the body. Confirmed the plan file exists at the new .notes path. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Earlier: OKF sweep (2026-10-02): Read the status paragraph and the dev role section against services/api/src/ge_api/services/run_group_retries.py and services/api/src/ge_api/services/platform_spend.py. Earlier: Attestation only (CLI model listing, 2026-10-02): config.py adds cli_model_listing_enabled, the worker gains the cli-model-listing sweep and credentials.py gains refresh_subscription_credential_if_due and publish_rotated_sign_in; the run-security controls here are unchanged; read against the diff."
    status: pass
sources:
  - resource: "packages/ge-core/src/ge_core/ports/identity.py"
  - resource: "packages/ge-core/src/ge_core/ports/secrets.py"
  - resource: "services/api/src/ge_api/services/credentials.py"
  - resource: "services/api/src/ge_api/services/run_group_retries.py"
  - resource: "services/api/src/ge_api/db/tables/credentials.py"
  - resource: "services/api/src/ge_api/db/tables/jobs.py"
  - resource: "services/worker/src/ge_worker/service.py"
  - resource: "infra/litellm/gcp/main.tf"
  - resource: "https://workos.com/docs/vault"
  - resource: "https://workos.com/docs/pipes"
stale_after: "2027-01-01T00:00:00Z"
related:
  - "okf/architectures/auth-byok-user-flows.md"
  - "okf/architectures/auth-byok-spec-review.md"
  - "okf/architectures/oidc-byok-vaulting.md"
  - "okf/architectures/security-threat-model.md"
  - "okf/architectures/platform-gateway.md"
  - "okf/architectures/gcp-control-plane.md"
depends_on:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
implements: []
supersedes: []
covers: []
---

# Draft Specification: Identity, BYOK, and Run Credential Security

## 1. Status and review contract

The multi-PR implementation plan (`.notes/plans/2026-09-05-001-feat-auth-byok-rollout-plan.md`, in the owner's private notes)
documents WorkOS-first delivery, dependencies, acceptance and rollout for the complete
initial scope. It is documentation only; advanced replacement flows remain deferred.

**Design baseline v0.1. Staged implementation subsequently authorized by the user;
public deployment remains gated by acceptance evidence and open decisions.**
Start with the [user flows](auth-byok-user-flows.md). The 2026-09-05 follow-up defers
multiple-credential fallback and asks for flows before implementation. The replacement
preview/receipt design below is retained for future review, not initial delivery scope.
The initial proposal refuses silent substitution and uses explicit new-run setup when
a different key is needed. The WorkOS foundation implementation landed on main (see the
[foundation runbook](../runbooks/workos-auth-foundation.md)); this document is the design.
The user requested a comprehensive specification and two reviews before execution.
Existing accepted ADRs continue to govern until the conflicting changes proposed
here are explicitly approved. This draft does not silently supersede them.

The batched graded-run reader adds no credential identifier or secret material to
its response and does not create or replace runs. It applies the existing task and
run visibility rules for the authenticated principal. Evaluation identities expose
the coarse agent and optional judge `credential_source` categories, but no credential
identifier, provider account detail, routing endpoint, or secret material.

Confirmed user direction:

- WorkOS is acceptable for application authentication; enterprise SSO is not required.
- Each user supplies credentials for that user's specific task/benchmark runs.
- Replacing a selected credential requires explicit confirmation surfaced in Settings.
- Review the complete design twice before application/infrastructure implementation.

All numeric defaults, exact UI behavior, schema additions, and rollout choices below
are proposals for those reviews. Open decisions and review evidence are in the
[review ledger](auth-byok-spec-review.md). In particular, per-run-group replacement
consent remains a future proposal. The user's subsequent decision to defer multiple-
credential handling supersedes the earlier question about remembered fallback rules.

Success means a user can add a supported credential, select it for a run, understand
which account pays for agent and judge calls, and revoke its future use. No other user,
run, or role can obtain access by supplying an identifier or changing a default.

### Implementation status (2026-11-02)

Checked against the code on `main` at `6ec76e209b`. Sections 4-11 are the design; this list says what the code has today.

Implemented:
- WorkOS OIDC token validation: `packages/ge-core/src/ge_core/adapters/oidc_identity.py` (JWKS from `api.workos.com/sso/jwks/<client id>`, one 5-second fetch deadline); account mapping in `services/api/src/ge_api/services/identity.py`.
- Dev header identity exists for local use only: `packages/ge-core/src/ge_core/adapters/dev_identity.py`.
- KMS-wrapped secret store: `packages/ge-core/src/ge_core/adapters/kms_secrets.py`.
- Run-group retries keep the original credential binding and refuse when it is unusable: `reresolve_for_retry` and `CredentialUnusable` in `services/api/src/ge_api/services/credentials.py`.
- Per-request credential replacement on a single-job retry: `AgentRetryRequest.credential_id` and `judge_credential_id` in `services/api/src/ge_api/schemas.py`, applied by `retry_agent_job` in `services/api/src/ge_api/services/jobs.py`.
- The owner's keys or a caller's own key per agent route: a route is the caller's own key exactly when it names a credential (`JobGatewayRoute.is_byok` on the API, `isByokRoute` on the web). The `funding_route` column (CHECK `funding_route_coherent`) and `AgentModelRouteRead.funding_route` in `services/api/src/ge_api/services/agents.py` are still written and sent, and a clone copies the source's value, but no decision reads it; a later release drops the column, the CHECK and the field (#1581).
- Credential use is recorded by `record_credential_use` in `services/api/src/ge_api/services/credentials.py`. The worker reaches it through `resolve_gateway_api_key` and `resolve_task_secrets` (`service.py`) and `claim_credential_use` (`plugin_runs.py`, `task_qa.py`).

Changed since this list (2026-11-16): `record_credential_use` writes `last_used_at` only when the stored time is missing or older than `LAST_USED_WINDOW` (five minutes), in the UPDATE's own WHERE, so a stamp that finds it recent asks for no row lock of its own, while one whose committed time is due can wait behind a transaction holding the row; `resolve_for_run`, `resolve_gateway_api_key` and `resolve_task_secrets` stamp through it too (`stamp_last_used` in `services/api/src/ge_api/services/last_used.py`, shared with platform API keys). A gateway launch still holds the row `FOR UPDATE` for its whole transaction (`_read_credential_for_update`), so it takes that lock whether or not its stamp writes. The worker launches that read the vault after their stamp (`plugin_runs.py`, `task_qa.py`) call `claim_credential_use` instead: it takes the credential's admission scope shared, so a revoke or edit in flight commits first and launches never queue on each other, refuses a credential whose health is no longer runnable before it stamps, and returns the row's current `secret_ref`, which the launch reads instead of the one it captured before waiting.

Planned, not in the code (no matching symbol found on 2026-11-02): the replacement receipt and its ten-minute preview (D06, section 7), the fresh-authentication check with a five-minute window on credential actions (ID-04), and credential-version or consent evidence tables (section 5).

## 2. Current baseline and required changes

Code baseline first inspected at `09b9b264cdcf318b1ebda2ec6a3e2adebb2492f1`; the
identity, retry and secret-store rows were re-read against `8e492d9ac` on
2026-10-02. These are source observations, not runtime acceptance.

| Existing behavior | Required production behavior |
|---|---|
| Identity factory builds development-header authentication (local only) or `OidcIdentity` with the API-key authenticator for OIDC deployments. | WorkOS adapter validates identity and resolves GE's internal active user. Shared deployments fail closed without production identity. |
| Credentials carry `user_id`, provider, kind, metadata, and opaque `secret_ref`. | Preserve ownership and reference separation; add version/use/consent evidence. |
| `job_credentials` binds one credential per job and agent/judge role. | Preserve role bindings; include child/attempt/payer/version provenance. |
| Worker resolves ownership and secret material immediately before execution. | Preserve late resolution; add durable run authority, suspension/revocation checks, and narrowly scoped delivery. |
| Run-group retries keep the original credential and refuse when it is not runnable, never picking another saved credential; a per-job agent or grading retry uses a credential only when the request names it. | A different credential identity requires an approved replacement receipt. |
| SecretStore has two backends: local mode-0600 files, and `KmsSecretStore` (KMS-wrapped data keys over a GCS vault bucket), which hosted deployments select. | Managed production secret storage, narrow workload access, tested lifecycle. |
| Gateway has a hosted independent database. | Prove private administration, encrypted credential recovery, scoped user-funded routes, and distributed revocation. |

### The exact existing retry rule

Run-group retries (`services/api/src/ge_api/services/run_group_retries.py`) call
`reresolve_for_retry` (`services/api/src/ge_api/services/credentials.py`), which
keeps each original credential binding. When a bound credential's health is not
runnable it raises `CredentialUnusable`. Saved credentials and defaults do not
authorize replacement; the user reconnects the credential in Settings or
explicitly selects one for a new run.

A per-job retry of a job outside a run group can carry a different credential, but only
one the request names. `POST /jobs/{job_id}/retry-agent` takes
`AgentRetryRequest.credential_id` and `judge_credential_id`, and `retry_agent_job`
prefers them over the source bindings; a run-group job refuses both and reruns on the
run's own credentials. The trial grading retry has no run-group rule: `retry_grading_job`
takes `GradingRetryRequest.judge_credential_id` for any trial it may regrade, grouped or
not. Without one, the graded job's own submitter inherits its judge key, unless the judge
rides the platform gateway.

Implicit substitution on retry is therefore gone, while explicit per-request
replacement exists without the approved replacement receipt this draft requires.

## 3. Scope, actors, and trust boundaries

V1 includes WorkOS login, individual credential ownership, task and benchmark-group
launches, agent/judge roles, production vault access, supported provider routes,
retry/replacement, revocation, auditing, and the gateway hardening needed for these.
Invited teams may exist, but V1 does not let membership authorize another person's
private keys. Shared organization credentials require a separately reviewed grant
model before activation. Enterprise SSO/SCIM, arbitrary user-defined OAuth servers,
and a public general-purpose secret-reading API are outside V1.

| Actor/component | Authority |
|---|---|
| Credential owner | Registers, labels, selects, disables, and explicitly authorizes replacement of personal credentials. |
| Run submitter | Uses only owned credentials in V1; selects task/model/role and accepts run cost/retry scope. |
| Platform operator/admin | Can stop runs and block credentials/users; cannot grant personal credential-use consent on their behalf. |
| FastAPI | Authenticates requests and authorizes domain actions; stores metadata and intent. |
| Trusted credential/route service | Resolves a committed authorized run binding to exactly the permitted credential and delivery channel. This can initially be a bounded worker module, not a new microservice. |
| Worker/orchestrator | Claims authorized work, checks its continued authority, reconciles completion/cancellation and cleanup. |
| Agent runtime | Untrusted. Gets only its run's limited model capability or specifically approved native material. |
| Grader runtime | Separate role and secret set; cannot inherit agent material by default. |
| WorkOS / vault / LiteLLM | External or platform services with separate authentication and lifecycle boundaries. |

```mermaid
flowchart LR
    U[User] --> W[WorkOS login]
    W --> A[GE API: identity and authorization]
    A --> D[GE DB: owner, run binding, consent, audit]
    A --> V[Managed vault: credential versions]
    D --> B[Worker: authorized credential resolution]
    B --> V
    B --> L[LiteLLM: isolated upstream route]
    B --> R[Agent: run-scoped access]
    B --> J[Grader: separate role-scoped access]
    R --> L
    J --> L
    L --> P[Selected owner's provider account]
```

Trust assumption: the authorized resolver and vault administrators can access
plaintext in memory. Encryption does not defeat their complete compromise. Minimize
that authority and audit it. An untrusted runtime cannot be promised confidentiality
for a raw token deliberately delivered into its own process.

## 4. Identity, sessions, and run authority

**ID-01.** Retain opaque GE user IDs and external `(issuer/provider, subject)` mappings.
Never accept user IDs, owner IDs, roles, or organization IDs from request bodies as
authentication evidence. Creating a WorkOS account grants minimum GE privileges.

**ID-02.** Validate the exact provider token contract: signature, allowed algorithms,
issuer, expiry, environment/client binding, and audience when that contract supplies
one. Trust only configured HTTPS JWKS sources. Key refresh is bounded and unknown
keys fail closed. Reject production development headers and predictable dev API keys.

**ID-03.** Browser session credentials use Secure, HttpOnly cookies and explicit
SameSite/origin/CSRF controls. Refresh tokens are handled server-side. The UI's
identity display and role selectors are never authorization inputs. Interactive CLI
uses a supported device flow; CI uses random, hashed-at-rest, expiring, scoped GE
credentials. Neither may reuse LiteLLM master keys or upstream provider keys as GE login.

**ID-04.** Proposed access-token maximum: five minutes where supported. Credential
changes and replacement approval require active authentication within five minutes,
using trusted authentication time rather than token issue/refresh time. MFA and
recovery assurance must be checked, including provider-specific exceptions. A real
user approval is never inferred from a valid session alone.

Emergency disablement/cancellation by an already authenticated, authorized owner
must remain available without a fresh-authentication challenge. This exception only
removes authority; it cannot reveal secrets, reconnect, or approve replacement.

**ID-05.** Submission creates durable run authority. Normal logout or browser-session
expiry does not cancel already authorized runs or their already permitted retries.
Account suspension, credential disablement, explicit run cancellation, or withdrawal
of run authority blocks new resolution. `principal_for` must rehydrate server-owned
active status and permissions; no fabricated default principal may authorize work.

**ID-06.** GE-local revocations are checked on new sensitive requests/resolutions.
Shared invalidation follows committed state. The live stream (`/live/stream`) checks a
resource at subscribe and revalidates owner and operator subjects on events, and Zero
reads a viewer's stored permission list again when it changes: the open tab mints a fresh token as its
`permissions_generation` moves, and zero-cache's own 300 s re-transform bounds a tab that does not. Provider-originated suspension events are
authenticated/idempotent and reconciled. Lost events may leave a window bounded by
the verified token/session policy; do not advertise universal instantaneous logout.

The implemented profile-completion gate (`require_complete_profile` in
`services/api/src/ge_api/deps.py`) applies to OIDC HTTP requests, API-key callers included.
An account without a first and last name can still read: `GET`, `HEAD` and `OPTIONS`; the
four `POST`s in `_READ_POSTS`, two lookups (`/runs/by-tasks`, `/custom-benchmarks/match`)
and two that mint read tokens (`/sync/token`, Zero's five-minute replica-only token, and
`/blog/draft-access`, an admin's or dev's twelve-hour draft token); and its identity and
Profile, which it can also save.
Every other write is refused with a 403. LinkedIn, GitHub and website are optional. This
gate does not alter `principal_for` authority for already queued work. Local development
fixtures are exempt. Profile fields do not grant roles or capabilities.

## 5. Credential model and registration

**CR-01.** A saved credential has an internal ID, owner, provider/kind, label, safe
display hint, supported usage, lifecycle status, health assessment, and an opaque
reference. Raw material is accepted only at the write/connect boundary and never
returned in a normal GE API response, log, task bundle, queue payload, or audit event.

**CR-02.** Register a pasted API key as a new credential identity. Relabeling is metadata
only. Changing the default affects future launcher preselection only. A different
API key creates a new identity even if it has the same label/provider or purported
billing account. This prevents secret overwrite from bypassing replacement approval.

**CR-03.** A supported OAuth refresh may create a new immutable material version of the
same credential identity, provided verified provider-account identity and granted
scope remain consistent. A different account, broader scope, or new login that cannot
be proved equivalent requires explicit reconnect/replacement approval. Manual import
must not be treated as a harmless automatic refresh.

**CR-04.** Settings shows safe metadata, health reason, default designation, last use,
and affected active/queued runs. Health distinguishes invalid/expired credentials
from a temporarily unavailable provider or vault. Metadata listing must not decrypt
the secret. A failed probe cannot silently choose another credential or start a billable
benchmark. Network validation uses allowlisted provider definitions and the canonical
SSRF-safe transport; no arbitrary token endpoint supplied by a user is contacted.

**CR-05.** Personal credentials are private to their owner in V1. Admin is not a secret
read/use exception. Organization visibility, shared benchmark access, and published
run results do not carry credential-use rights. Future organization grants must
distinguish owner, permitted executor, purpose, budget, and revoker.

**CR-06.** Credential disablement is durable and preserves provenance metadata. Material
destruction is a separate retryable operation. User erasure follows the existing
privacy policy and must not be blocked merely to retain credential links; retained
audit/evidence is redacted or pseudonymized as required by that policy.

## 6. Launch and benchmark fan-out

**RUN-01.** The launcher displays task/benchmark scope, harness/model, agent credential,
judge credential or explicit judge-funding route, child count, allowed attempts, and
estimated cost/ceiling. Safe labels identify personal/work credentials without claiming
a verified provider billing account when no such proof exists.

**RUN-02.** The server resolves any selected default to a concrete credential ID at
submission, checks ownership and role/harness compatibility, and records immutable
bindings for every child/attempt. A later default change does not rebind queued work.
For a mixed-provider benchmark matrix, each cell must have an explicit valid binding;
one user's generic “default key” is not a universal model credential.

**RUN-03.** Submission is idempotent. An accepted group must have complete authorized
credential bindings for all admitted children. Partial admission is permitted only
through the existing explicit product flow with its omitted children visible. Queue
and workflow history contain IDs and authority receipts, never raw secrets.

**RUN-04.** Immediately before dispatch, recheck the run's continued authority, current
user status, exact credential ownership/lifecycle, role support, and current secret
version. OAuth may refresh under the same identity. Record which material version
was resolved and which route/key was issued, without leaking those values.

**RUN-05.** A benchmark author cannot select a visitor's secret ID, override a payer,
request another owner's credentials through task metadata, or embed secret retrieval
instructions in a harness configuration. Only server-owned bindings select credentials.

**RUN-06.** Budgets cover the group, child attempts, and role-specific model calls.
Submitting 100 children cannot accidentally grant each the entire group allowance.
Existing retry admission/cost logic remains authoritative and must account for an
approved replacement without resetting consumed budget. Model/provider estimates
are labeled estimates; in-flight usage and external account activity can exceed them.

## 7. Settings replacement confirmation

### Default policy and UI

**CONSENT-01.** V1 draft default is **Ask before using a different saved credential**.
No automatic fallback switch is enabled. Setting a default, saving a new key, granting
automatic retries, or approving a benchmark once does not authorize a different key.

**CONSENT-02.** Settings exposes an “Affected runs” list when a credential is unusable.
The user selects a replacement and an exact run group (or standalone run). The
confirmation displays:

- Original and replacement credential labels, hints, provider, and type.
- The reason replacement is needed, affected agent/judge roles, and selected child count.
- Which attempts will be created and the remaining run/retry spending allowance.
- “These attempts will use [replacement label]. Provider charges may go to a different account.”
- “This does not change other runs or your default credential.”

The confirmation button is **Approve replacement and retry selected runs**. The
initial selection covers only eligible blocked/failed children shown in the preview;
running and successful attempts are excluded. Approval is not implicit on save,
checkbox preselection, navigation, timeout, or a generic “retry” button.

**CONSENT-03.** A run-detail action deep-links to the same Settings preview. The browser
does not carry secrets, owner authority, or a reusable approval in its URL. CLI must
use the same preview/approval semantics with a concrete explicit approval command;
noninteractive clients receive a typed confirmation-required response.

### Receipt and race behavior

**CONSENT-04.** Server-issued preview binds the authenticated owner, source and target
credential IDs, provider/kind, expected lifecycle revisions, group/run, exact source
attempt IDs, roles, budget/retry-policy revision, and intended retry request. It
expires after a proposed ten minutes. Ordinary verified same-identity OAuth refresh
does not invalidate it; credential revocation/replacement and scope/account change do.

**CONSENT-05.** Confirmation validates fresh authentication and all preview facts
again. If the eligible attempt set, budget policy, ownership, or credential lifecycle
changed, return a stale-preview conflict and require a fresh preview. Once confirmed,
persist approval receipt and new attempt intents atomically in one GE transaction.
External queue delivery uses the existing durable dispatch/reconciliation mechanism.

**CONSENT-06.** Approval is limited to this concrete retry request. Idempotent replay
returns the same attempts; it does not mint new authority. It is not a permanent
fallback from A to B and cannot be reused for another group. The resulting attempts
may use B for already authorized automatic retries within the original retry/budget
policy; any later change from B to C requires another approval.

**CONSENT-07.** Queued attempts whose original credential becomes unusable do not have
their historical binding mutated. Reconcile them to a visible credential-blocked
condition without dispatching compute, then create replacement attempts only through
the approved retry flow. A committed worker claim/resolution excludes that attempt
from the replacement preview; cancellation/reconciliation must finish before retry.

**CONSENT-08.** An operator can diagnose or cancel another user's work but cannot click
through personal-credential substitution on that user's behalf. No same-owner match
in a database query substitutes for the owner's explicit receipt.

### Compatibility table

| Situation | Behavior |
|---|---|
| Original credential still runnable | Keep it; normal approved retry rules apply. |
| Original unusable; no other saved compatible credential | Explain why; offer registration/reconnect; do not dispatch. |
| Exactly one compatible saved alternative | Suggest it, require confirmation. |
| Several alternatives, one default | Preselect the suggestion visibly, require confirmation. |
| Several alternatives, no default | Require selection and confirmation. |
| Same provider, OAuth source and API-key target | Not a credential replacement. Require an explicit new run configuration/route and cost review. |
| Different provider, owner, model, or funding route | Not a replacement; never implicit fallback. |
| Target revoked after approval, before dispatch | Block resolution. Approval does not override revocation. |

A new configuration records its changed harness/model/funding provenance and links
to the source run without overwriting it. Result comparisons must expose any changed
evaluation configuration; a credential replacement alone does not claim equivalent
provider billing identity or reproducible model behavior.
| Same-identity OAuth token refresh | Permitted lifecycle rotation, recorded by version; no billing-account substitution. |

## 8. Vault and OAuth lifecycle

**VAULT-01.** Choose one authoritative store per credential. The shipped hosted
backend is `KmsSecretStore` behind `SecretStore` (KMS envelope encryption over a GCS
vault bucket, PR #522), not the Secret Manager this draft first proposed; WorkOS
Vault is a candidate pending commercial and technical gates. WorkOS Pipes may own supported OAuth
connections without duplicating their refresh tokens in a second store. Backend
references are opaque and version-aware; no caller parses a cloud resource name.

**VAULT-02.** Registration and rotation span an external store and GE transaction.
Create new material immutably, then commit its reference. An interrupted write leaves
a recoverable orphan marked for delayed GC, not an untracked overwrite. GC checks
all live credential/use/route references under the existing registry coordination
before destroying material. Never delete old material before a rollback can recover.

**VAULT-03.** OAuth refresh serialization is per credential across all authorized
refreshers, including worker sweep and submit preflight. A native runtime independently
refreshing a copy is a second authority and must be prevented or explicitly reconciled.
Provider-side refresh is not transactional with GE: if the provider rotated before
a crash, recover the replacement when possible; otherwise mark reconnect-required,
without repeated use of the consumed refresh token or alternative-account fallback.

**VAULT-04.** Resolver IAM permits only necessary production operations. API metadata
readers, frontend, task authors, agent/grader workload identities, and unrelated
services do not receive project-wide vault access. Root/master vendor keys stay in
trusted services. Restrict and audit secret-bearing Terraform state and its history.

**VAULT-05.** Retrieval occurs only after binding authorization. Material remains in
trusted memory for a bounded operation; any caching is role/owner/version scoped and
participates in revocation. Production filesystem materialization must use the
approved ephemeral delivery channel, restrictive permissions, and reconciled cleanup.
OS/disk encryption is not evidence of tenant-safe application access.

**VAULT-06.** Provider OAuth availability and terms are a release gate. Imported
operator subscription sessions are not automatically supported public-user products.
Use documented API-key/registered OAuth integrations first. Native hosted CLI login
is a separately reviewed capability; do not implement a generic subscription-token
proxy merely because a refresh endpoint works.

## 9. User-funded LiteLLM and native delivery

**GW-01.** A virtual key must select an upstream route backed by the approved user's
credential/version. A model-name restriction and a `user_id` label alone do not prove
which account pays. Never put different users' upstream credentials into a shared
load-balancing/fallback model group accessible by the same route alias.

**GW-02.** Per-attempt, per-role runtime access is short-lived and restricted to exact
approved model deployments/routes, budgets, and methods. Runtime keys cannot administer
keys/models/users/teams, list other tenants' routes, or override upstream credentials,
base URLs, billing identities, or fallback targets through request parameters.

**GW-03.** Dynamic upstream provisioning must be idempotent and reference-counted or
attempt-scoped. Record allocation intent before the external effect, then reconcile
the external ID. Duplicate workers must not leak a second route/key. Keep the vault
as the lifecycle source even if LiteLLM must hold an encrypted serving copy; inventory
and revoke/destroy both copies. Provider-specific secret-manager references are used
only when proved in the pinned gateway version.

**GW-04.** Agent and grader receive separate role credentials. Direct/native routes
are allowed only where the harness/provider matrix and user-visible funding intent
support them. If a raw provider key is required, the runtime can read it; display that
exposure accurately. It cannot receive any general GE/vault/WorkOS administrative key.

Preserve the current agent/judge credential-conflict checks. Any future permission
to fund both roles from one upstream account needs a reviewed change with separately
scoped runtime access and explicit role budgets; it is not implied by this draft.

**GW-05.** Retain existing LiteLLM hosting. Before public BYOK: enable and test backups,
PITR and deletion protection; review connector enforcement; separate runtime/migration
permissions; protect management routes against direct-origin bypass; and rehearse
encryption-key migration/restoration. Do not set a new random `LITELLM_SALT_KEY` over
existing encrypted records without a tested migration.

**GW-06.** Test gateway revocation across replicas/caches and in-flight streams. Keep
usage metadata for cost accounting; exclude prompt/token/credential content from
logs/caches unless a separately approved data policy requires it. Restoring old DB
state must not resurrect revoked keys or authority: reconcile before serving traffic.

## 10. Revocation, cancellation, and failure semantics

| Event | New/queued work | Running work |
|---|---|---|
| Normal logout/session expiry | Previously authorized jobs retain authority; new submissions need login. | Continue within accepted run scope. |
| Credential disabled | New authorization/resolution denied immediately after committed disablement. | Revoke associated gateway access and initiate cancellation of affected active attempts. |
| Account suspended | Deny submission, retry approval, and credential resolution. | Withdraw run authority and initiate cancellation. |
| Vault/provider transient outage | Retry retrieval under bounded infrastructure policy; no secret/account fallback. | Preserve truthful state; do not classify infrastructure failure as a valid score. |
| Provider rejects a credential | Mark actionable health/reconnect condition; require approved replacement. | Stop further use and reconcile outcome. |
| Run cancellation | No new dispatch or resolution; reconcile claimed work. | Revoke keys, terminate execution, then clean material. |
| Run-group cancel | Unstarted attempts stop. Explicit Cancel outside a campaign also stops separate unstarted Batch graders. A cancelled group admits replacements after an authorized Retry reopens it. | Work that has started can finish under its existing authority. |

An owner uses group Cancel to stop work that has yet to start. `cancel_run_group`
sets `run_groups.cancel_requested_at` and stamps unstarted or failed jobs.
For live Batch jobs outside campaigns that can finish their agent, explicit Cancel
stores a grader-only request so the worker can check the grader's state and honor
the request after a group reopens. A job cancel, credential disablement, or account suspension can
terminate running execution through the paths above.

**REV-01.** Separate `disabled_at`, runtime-access revocation status, and material
destruction status. UI reports “Disabled; stopping N runs” until external cleanup
is confirmed. Deleting a vault item does not revoke a provider token already copied
to a process. Where upstream revocation is unavailable, explain that the owner may
also need to revoke it at the provider; never report global erasure as proven.

**REV-02.** Before committed disablement returns, all new resolver checks consult
durable state. Active gateway cutoff has a proposed acceptance target of five seconds
under healthy service conditions; benchmark it before promising this externally.
Network partitions produce a visible revocation-pending state and retries, not success.
Workloads receive bounded-lived keys so a failed cleanup cannot grant indefinite access.

**REV-03.** Credential-blocked/replacement-needed is an authorization condition, not a
score. Use the existing failure/outcome model with explicit reasons; do not introduce
a second contradictory run-status model. Missing credentials cannot be “complete, 0.”

## 11. Logical data and API contracts

These are additions to the existing domain model, not permission to create parallel
registries. Exact names can follow repository conventions during implementation,
but the semantics below must be preserved.

| Record | Required semantics |
|---|---|
| User/external identity | Stable internal identity and durable active state; provider mapping is separate. |
| Credential | Existing owner/provider/kind/label; lifecycle revision changes on disable/reconnect/scope-account change, not an ordinary OAuth refresh. |
| Credential material version | Immutable opaque reference, credential ID, created/superseded/destroyed state; no plaintext column. |
| Attempt credential binding/use | Concrete attempt/role/owner/credential, resolved version, run authority, source funding route, gateway allocation reference and usage evidence. |
| Replacement preview | Exact source set, target, policy/lifecycle revisions, expiry and authenticated owner; no reusable bearer grant. |
| Replacement approval | Actor, authentication freshness/assurance, preview digest, source/target, scope, consent timestamp, idempotency identity, resulting attempt IDs. |
| Audit/outbox | Transaction-linked events with stable IDs and dispatch/reconciliation evidence; at-least-once delivery handled idempotently. |

Retain existing Settings credential routes and metadata-only responses. Add a
replacement preview/confirm resource beneath the Settings credential surface, usable
from run detail and CLI. Existing run-group/agent/grading retry endpoints accept a
server-issued approval reference only when changing credential identity; no endpoint
may infer consent from a replacement ID alone.

Preview input: source credential, proposed replacement, group/standalone run, selected
source attempts and roles. Server derives owner and checks eligibility. Preview output:
safe labels/reasons, selected attempt set, funding/budget summary, expiry and preview ID.
Confirm input: preview ID plus idempotency key. Successful output: approval ID,
resulting attempt IDs, and status. Confirmation is authenticated and CSRF-protected.

Use existing error-envelope conventions with typed reasons: confirmation required,
no compatible replacement, stale preview, expired preview, insufficient fresh auth,
credential unavailable, access denied. A no-confirmation retry must not allocate
external resources. Foreign-owned object IDs receive the existing non-disclosing
access-denial behavior; errors contain no secret values or external vault handles.

Audit events cover registration, selection, resolution, refresh, replacement preview/
approval, disablement, runtime key mint/revoke, destruction, and denied access. Include
actor, owner, run/attempt/role, credential/version IDs, correlation/idempotency IDs and
outcome. Exclude raw tokens, request bodies, cookie/header values, full provider auth
errors, and secret-bearing URLs. Audit persistence must not depend solely on telemetry.

## 12. Acceptance suite

Each requirement below needs retained evidence at the implementing revision. A green
unit suite or correct schema does not replace the integration scenarios.

| Test ID | Scenario and expected result |
|---|---|
| T01 | User B submits user A's credential ID through launch, retry, Settings, CLI and batch child input: denied without secret retrieval. |
| T02 | Default changes after queueing: the job retains its original credential identity. |
| T03 | Original revoked and sole saved compatible key exists: retry requests confirmation and allocates nothing. |
| T04 | Original OAuth and only API-key alternative exists: no replacement suggestion/automatic kind switch. |
| T05 | Multiple alternatives/default/no-default combinations: deterministic suggestion; all require approval. |
| T06 | Stale/expired preview, changed budget, revoked target, changed source set: conflict and zero new attempts. |
| T07 | Double-click, network retry, concurrent confirmer: one approval/result set; no duplicate jobs, spend grants or route keys. |
| T08 | Valid approval applies only to its group/source attempts/roles; other owner/group/credential replays fail. |
| T09 | Settings changes and automatic retry opt-in cannot create substitution consent. Operator admin cannot grant it for another owner. |
| T10 | Mixed-model benchmark has complete per-cell agent/judge bindings; group budget cannot multiply with fan-out. |
| T11 | Logout permits existing authorized jobs; suspension blocks resolution and initiates cancellation. |
| T12 | Cross-replica stream/resource/session/key revocation meets measured bounds; lost notifications exercise TTL/reconciliation fallback. |
| T13 | Agent cannot access grader keys, another user's route, management endpoints, vault, cloud metadata authority, or provider overrides. |
| T14 | Two users run the same model concurrently: provider-request evidence proves each user's selected upstream credential is used, including failover. |
| T15 | Crash at vault-write/DB-commit/queue-dispatch/key-mint boundaries: reconcile without lost authority or leaked durable secrets. |
| T16 | Concurrent OAuth refresh, revoke-versus-refresh, runtime refresher, and crash after upstream rotation: recover or request reconnect; never substitute silently. |
| T17 | Synthetic secrets scanned across API/logs/traces/CAS/Temporal/container-control metadata: no leakage; intended native-runtime exposure explicitly bounded. |
| T18 | Disable during running native execution: status stays pending until termination; no claim that already copied material was cryptographically recalled. |
| T19 | Vault/gateway unavailable before dispatch: reject admission to execution without allocating new compute/model calls. An outage after execution starts stops further unauthorized use but cannot undo incurred cost; infrastructure failures never become valid benchmark scores. |
| T20 | Restore GE DB, gateway DB and required key material: revoked keys remain unusable and pending jobs are reconciled before traffic resumes. |
| T21 | Provider identity linking/recovery/MFA bypass tests: attacker cannot gain personal credential-use authority through unverified email or insufficient assurance. |
| T22 | Legacy retry callers without approval receipt: safe same-credential retry works; different-credential substitution fails explicitly. |
| T23 | Owner can urgently disable/cancel with an existing authorized session when fresh-authentication service is unavailable; the exception cannot reconnect, read secrets, or approve replacements. |

Run focused tests with a unique test database per worktree; obey exact dependency pins,
14-day quarantine, one Alembic head, and repository pre-push gates. No live customer
secrets are needed for destructive/race tests. Paid provider smoke tests need bounded
test credentials, declared cost ceilings, and honest retained evidence.

## 13. Migration and delivery gates

**Phase 0 — this draft.** Complete both user reviews, resolve ledger decisions, and
approve a versioned specification. No application code or infrastructure changes.

**Phase 1 — remove implicit substitution.** Require confirmation for new retry
requests that change credential identity; add preview/approval Settings flow and
idempotent evidence. Keep same-credential retries working. Record the changed behavior
against the prior refresh/retry ADR before rollout.

**Phase 2 — production identity and vault.** Implement WorkOS adapter and durable
principal checks; implement the selected managed store and immutable version lifecycle.
Migrate only eligible credentials through a controlled tool. Existing imported
subscription material stays outside public production until its provider gate passes.

**Phase 3 — user-funded routes and runtime isolation.** Add proven owner-specific
upstream routing, attempt/role-scoped runtime access, gateway hardening and cleanup.
Preserve Harbor as execution/grading authority; GE owns credential authorization.

**Phase 4 — integrated beta.** Invite a bounded cohort; rehearse revocation, outage,
restore, and cost controls. Enable broader signup only after acceptance evidence.

Migrations are additive first. Legacy credentials get metadata/version records with
their existing opaque references; never pretend a file reference is cloud material.
Historical secret versions that cannot be recovered are marked unknown, not invented.
Freeze new claims and drain/reconcile in-flight work during the cutover of authority.
Already explicitly bound retries may finish if still authorized; legacy automatic
substitution intents with no receipt cannot be grandfathered silently. Backfill cannot
invent consent. Rollback must never reactivate implicit substitution, dev identity,
revoked material, or the old writable store; pause admission if safe rollback is absent.

## 14. Vendor and operational decision gates

- WorkOS AuthKit: verify domain, passkey management/recovery, MFA exceptions, identity
  linking and export before production onboarding. No enterprise SSO purchase needed.
- WorkOS Vault: confirm prices, object/version operations, narrowly scoped backend
  authority, recovery/deletion/export and required key capacity. Its default 500 KEK
  ceiling must be resolved for per-user/tenant context. [Key context](https://workos.com/docs/vault/key-context)
- Pipes: validate multiple credentials/provider, API-key versus OAuth configuration,
  role and organization semantics. Relay early access uses an environment API key;
  never hand that key to a GE sandbox. [API-key providers](https://workos.com/docs/pipes/api-keys), [Relay](https://workos.com/docs/pipes/relay)
- Secret Manager: model active versions and access cost; monitor retention and use
  workload IAM. Reassess managed-vault economics before considering an independently
  reviewed envelope-encrypted vault. [Pricing](https://cloud.google.com/secret-manager/pricing)
- LiteLLM: validate behaviors against the pinned image, not only evolving public
  docs. Separate upstream routing from virtual-key labeling. [Virtual keys](https://docs.litellm.ai/docs/proxy/virtual_keys), [encryption](https://docs.litellm.ai/docs/proxy/security_encryption_faq)

Primary identity/credential references: [WorkOS sessions](https://workos.com/docs/authkit/sessions),
[reauthentication](https://workos.com/docs/authkit/reauthentication),
[Vault](https://workos.com/docs/vault), [Pipes](https://workos.com/docs/pipes),
[OWASP sessions](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html),
[Anthropic credential conditions](https://code.claude.com/docs/en/legal-and-compliance),
[Codex authentication](https://developers.openai.com/codex/auth).

Operational launch evidence must name owners for auth incidents, credential/provider
incidents, gateway billing/cancellation, backups and restoration. Alert on rejected
cross-owner access, refresh storms, pending revocations, orphan routes/material,
unexpected secret-version growth, authorization-event lag, and exhausted database
connections. Audit retention and recovery objectives remain explicit review decisions;
they must not be chosen silently by the implementer.

## Dev role and owner-only actions (2026-09-25)

The `dev` role (migration 470a1b2c3d4e) carries the owner's admin reach: `Principal.is_admin` is true for `admin` and `dev`. `Principal.is_owner` is true for `admin` alone and gates three things: launches and retries on the owner's keys (except local `dev_header` fixtures), invitations, and role changes (`deps.Owner`). Local OIDC logins require the owner to spend the owner's keys. People moves accounts only between `contributor` and `dev`; it refuses the owner's own row, `lab` accounts and a deleted identity. Each dev registers their own provider credentials; no route returns another user's secret.

Unless a local `dev_header` fixture is in use (`may_spend_owner_keys`), a non-owner operator-retries only run groups they launched: replacements run on the group submitter's credentials, so a dev's admin reach never spends another user's keys.

## Skill2Env integration (removed 2026-11-21)

Skill2Env was removed on 2026-11-21 (#2571), with its native Codex credential admission and its credential-free validation process. Its generated-task tables, privacy triggers and receipts remain until the tables are dropped, and the receipts still gate launches: `_require_generated_validation` in `sandbox.py` refuses a generated task version with no exact Skill2Env receipt, and with revalidation gone an edited version cannot get one. See [Skill2Env private task conversion](skill2env-authoring.md).

## In-app plugin runs spend the launcher's or an admin's credential (2026-10-11)

A plugin run is no job: its launcher is whoever pressed Analyze. Since 2026-11-08 the launch
switch also decides whose credential the run spends (`plugin_runs.launch_picks`). A plugin on
Everyone spends the launcher's own saved pick, kept in `user_plugin_picks`, and nobody runs on
anyone else's. A plugin on Admins only spends the credential on its settings row, which admins
and devs share. Either save refuses a credential that is not the saver's own
(`plugin_runs.save_own_pick`, `save_settings`). The worker copies the credential into a per-run secret
`ge-plugin-<analysis_id>` that only the plugin job's account reads, and deletes it when the run
ends; the CLI uses it inside a sandbox that sees no cloud credentials. A sign-in the CLI
refreshed comes back only if it keeps the account and carries a new refresh token
(`cli_listing.rotation_of`).

Since 2026-11-07 an API key on the settings row never enters the sandbox: every API-key run, of
any provider the gateway can call and for any CLI whose row takes a key, gets a gateway key
serving only the CLI's model (`plugin_runs.freeze_gateway_route`, `activate_gateway`), and the
run is refused where there is no gateway (`gateway_required`, `routed_env`). Only a sign-in, which
the CLI must hold itself, is still handed to the sandbox as before.

A CLI API proxy credential follows the same per-role isolation. GE sends its
client key to the gateway and to the user's HTTPS proxy. The sandbox
sees the GE URL and the scoped key. Public discovery pins the public address. At
activation the worker signs the URL, checked address and key together. The
gateway verifies the signature and connects to that IP with the original
TLS hostname. A linked Tailscale route binds the login and saved network instead.
The API authenticates the gateway and reads the active owner-scoped link for
each call. Only a peer advertised by that tailnet can receive the proxy request.
Neither discovery nor inference follows redirects.

A plugin that declares roles (2026-11-08) spends one saved credential per role, each of which a save
refuses unless it is the saver's own. Each role has its own gateway key and its own secret
(`ge-plugin-<analysis_id>-<role>` for roles after the first), and revoking any role's credential, or
suspending its payer, stops the run as the first role's does.
