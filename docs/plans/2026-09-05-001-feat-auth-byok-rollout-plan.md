---
title: "WorkOS, BYOK, and Secure Run Execution: Multi-PR Implementation Plan"
status: in-progress
date: 2026-09-05
scope: staged-implementation
---

# WorkOS, BYOK, and Secure Run Execution: Multi-PR Implementation Plan

## Purpose and authority

Document the complete path from the development identity stub to a production service
where each user signs in, saves private provider credentials, and authorizes their use
for specific tasks and benchmark runs. The user subsequently explicitly authorized
implementation on 2026-09-05. Work is staged in the separate managed worktree
`.worktrees/auth-workos-foundation`; no cloud/vendor changes have been made.

### Execution ledger

| Unit | Current evidence/status |
|---|---|
| PR00 | Implementation direction explicitly authorized after plan review. Earlier documentation-only restriction is superseded; open vendor/product decisions remain recorded below. |
| PR01 | Local backend adapter, durable principal repository, API/worker composition and current-account endpoint implemented; signed-token/database tests pass. Not deployed. |
| PR02–03 | Local AuthKit session, account display, sign-in/callback/logout and authenticated API bridge implemented. Unit/build checks and five built-app auth regressions pass. Real WorkOS login awaits test-application configuration. |
| PR04 | Partial preparation in GitHub PR #241: deletion reconciliation, subject tombstones and explicit owner mapping. Session revocation, recovery assurance and deployed cutover remain open. |
| PR06 | Prepared in GitHub PR #242: preserve original owned bindings and refuse implicit substitution. Local gate passed; review pending; dispatch-time authority remains separate. |
| PR11 | Partial preparation in GitHub PR #240: LiteLLM Cloud SQL connector/TLS enforcement and deletion protection, with mock-plan tests. CI and Codex review passed; no apply or restore drill performed. |
| PR05, PR07–10, PR12–16 | Not implemented. Do not infer production readiness from these preparation branches. |

GitHub PR #239 contains the initial PR01–03 implementation and these design documents.
PR #241 and the credential-retry branch depend on #239; #240 targets main independently.
All remain unmerged and undeployed at this ledger update.

Detailed current setup and acceptance limitations are in the implementation worktree's
`okf/runbooks/workos-auth-foundation.md`. This planning worktree remains distinct from
the implementation branch and is not evidence of merged code.

Origin documents:

- [Security specification](../../okf/architectures/auth-byok-run-security-spec.md)
- [User flows and screen sketches](../../okf/architectures/auth-byok-user-flows.md)
- [Decision and review ledger](../../okf/architectures/auth-byok-spec-review.md)

Conversation decisions take precedence over older proposals in those drafts:

1. WorkOS AuthKit and server-managed browser sessions come first. GE validates API
   identity and continues to own permissions and internal user IDs.
2. Reuse the existing launcher and Settings surfaces. Screen B is a gap review of the
   launcher, not a new launcher project.
3. Each run uses concrete, owner-authorized credentials for its required roles/providers.
   One selected credential per role does not mean one saved key per account.
4. No silent credential substitution. Advanced multi-credential fallback, in-place
   replacement approvals and remembered rules are deferred. Initially a different key
   requires explicit new-run setup; same-credential retries remain available when valid.
5. Keep LiteLLM and its existing hosting. A hosted database alone does not establish
   tenant isolation, recoverability, or correct upstream billing.
6. Google Secret Manager is the planning baseline for custody, pending the vault decision.
   WorkOS Vault/Pipes remain alternatives or later additions, not assumed purchases.
7. Public API-key support comes before subscription OAuth/native credential import.
   Existing experimental routes are not automatically approved for public use.

The latest explicit implementation request permits staged work without another approval
prompt. It does not invent two formally recorded user-review rounds or approve unresolved
funding, vendor configuration, owner migration or public deployment decisions.

## Inspected baseline and architectural fit

Source baseline: `09b9b264cdcf318b1ebda2ec6a3e2adebb2492f1`. Recheck main and these
paths when implementation starts. No deployed-state claim is derived from this snapshot.

| Surface | Existing anchor | Plan implication |
|---|---|---|
| Identity abstraction | `packages/ge-core/src/ge_core/ports/identity.py` | Keep `Principal`, `authenticate`, and `principal_for`; vendor details stay outside routes. |
| Adapter composition | `packages/ge-core/src/ge_core/adapters/factory.py` | OIDC/cloud secret branches are unbuilt; preserve central wiring and fail loudly. |
| User mapping | `services/api/src/ge_api/db/tables/identity.py` | Reuse users, external identities, active state and capability grants. |
| API authentication | `services/api/src/ge_api/deps.py` | Backend verification remains authoritative even behind Next.js. |
| Browser identity | `web/src/lib/identity.tsx`, `web/src/lib/identity-store.ts` | Replace production dev presets/localStorage authority with verified account data. |
| Browser transport | `web/src/data/client.ts`, `web/next.config.ts` | Direct fetch and optional rewrite exist; neither is yet an authenticated server bridge. |
| Credential lifecycle | `services/api/src/ge_api/services/credentials.py` | Preserve owner checks; fix retry substitution and external-store/DB lifecycle boundaries. |
| Credential storage | `packages/ge-core/src/ge_core/ports/secrets.py` | Support both `SecretStore` and gateway `ReservedSecretStore` semantics. |
| Run lineage | `services/api/src/ge_api/services/run_group_retries.py`, `services/api/src/ge_api/db/tables/jobs.py` | Extend existing bindings/attempts; do not introduce a second run-state model. |
| Worker delivery | `services/worker/src/ge_worker/service.py` | Resolve at dispatch using durable authority, independent of browser-session lifetime. |
| Gateway allocation | `packages/ge-core/src/ge_core/adapters/litellm_route_lifecycle.py` | Extend durable allocation/cleanup rather than creating another key manager. |
| Infrastructure | `infra/litellm/gcp/main.tf`, `infra/control-plane/modules/cloud-sql/main.tf` | Harden and test restoration of both databases and required encryption material. |

Database-backed principal lookup belongs behind an injected repository interface; do
not import `ge_api` tables into `ge_core`. The API composition supplies that repository
to the identity adapter; worker composition must also supply it for `principal_for`.

The following illustrates the intended approach for review, not implementation code:

```mermaid
flowchart LR
    Browser -->|login| AuthKit[WorkOS AuthKit]
    AuthKit -->|callback| Web[Next.js server session]
    Browser -->|same-origin requests| Web
    Web -->|user access token| API[GE API verifies identity and permissions]
    API --> DB[GE users, bindings and run authority]
    API -->|authorized registration| Vault[Managed credential store]
    DB --> Worker[Worker rechecks authority]
    Worker -->|authorized resolution| Vault
    Worker --> Gateway[Isolated LiteLLM route and runtime key]
    Gateway --> Provider[Selected user's provider credential]
```

No WorkOS administrative key, vault-wide capability, cloud service-account credential,
or LiteLLM master key enters an agent/grader sandbox. Native routes require a separate
review because a runtime that receives an upstream secret can read it.

## PR sequence and dependencies

These are proposed work units, not GitHub PR numbers. Each checkbox starts incomplete.
The first milestone is a real authenticated GE session; public BYOK waits for the
complete release gate. Infrastructure work may proceed after identity foundations,
but shared-file edits and migrations must be serialized by the implementing team.

| Unit | Outcome | Depends on |
|---|---|---|
| PR00 | Land reviewed design, decisions and acceptance ledger | Both design reviews |
| PR01 | Backend WorkOS verification and GE principal lookup | PR00 |
| PR02 | Next.js sign-in, callback, session and account menu | PR01 contract |
| PR03 | Authenticated browser/API transport including streams | PR01–02 |
| PR04 | Identity lifecycle, recovery assurance and dev-user cutover | PR01–03 |
| PR05 | Production CLI/automation identity | PR04 |
| PR06 | Remove implicit credential substitution | PR03–04 |
| PR07 | Durable credential version and cleanup model | PR04, PR06 |
| PR08 | Managed secret-store adapter and workload IAM | PR07; vault decision |
| PR09 | Production Settings credential lifecycle | PR03–04, PR08 |
| PR10 | Durable run authority and exact role/funding bindings | PR06–09 |
| PR11 | Gateway/database hardening and restore foundations | PR04; infrastructure decisions |
| PR12 | Owner-specific LiteLLM upstream routes and runtime keys | PR08, PR10–11 |
| PR13 | Worker/sandbox delivery, egress and leak prevention | PR10, PR12 |
| PR14 | End-to-end revocation, cancellation and cleanup | PR04, PR08, PR10, PR12–13 |
| PR15 | Existing-launcher gaps and run recovery UX | PR09–10, PR14 |
| PR16 | Integrated acceptance, migration and bounded beta | PR01–15 and release decisions |

PR05 may be omitted from the initial browser-only beta only by an explicit scope
decision that disables unsupported production CLI/automation access. PR11 can be
prepared alongside PR07–10 after PR04; PR12 still waits for both dependency branches.
Do not turn every row into a sprawling PR: split backend/infra deployment mechanics
when needed while preserving each unit's acceptance contract and release dependencies.

## Implementation units

### [ ] PR00 — Review and land the design baseline

**Outcome:** implementers share one approved scope and an honest decision ledger.
Files: the three origin OKF documents, this plan, `okf/README.md`, and generated OKF
graph artifacts. Review Settings, existing-launcher gaps, failure recovery, session
semantics and billing first; conduct the second review on the revised version.

Record which detailed consent requirements are deferred, the chosen login methods,
initial provider/harness support and vault choice. Resolve changes to ADR-0008's
automatic-substitution ruling with a new ADR; preserve historical ADR text. Associate
later PRs with that decision rather than quietly changing accepted behavior.

**Acceptance:** every open decision has a responsible role and a latest resolution
gate; documentation links validate; approval identifies a version. No application
tests or vendor provisioning are part of this unit.

### [ ] PR01 — Validate WorkOS identity on the backend

**Trace:** ID-01, ID-02, ID-05; T01, T21. Implement JWT verification and an injected
principal repository. Verify the pinned WorkOS token contract: trusted issuer/JWKS,
algorithm, expiry, environment/client binding, and audience where supplied. Unknown
keys refresh once under bounded concurrency and fail closed if unresolved.

Modify `packages/ge-core/src/ge_core/ports/identity.py`,
`packages/ge-core/src/ge_core/adapters/factory.py`, `packages/ge-core/src/ge_core/config.py`,
`services/api/src/ge_api/deps.py`, and `services/api/src/ge_api/main.py`.
Proposed new files: `packages/ge-core/src/ge_core/adapters/oidc_identity.py`,
`services/api/src/ge_api/services/identity.py`,
`services/api/tests/test_workos_identity.py`, and
`packages/ge-core/tests/test_oidc_identity.py`.

Use existing identity/user tables. Atomically provision minimal-privilege users from
verified identities; handle concurrent first login and email uniqueness conflicts
without account takeover. Never derive role or ownership from browser claims. Expose
an authenticated account response for the UI through a small proposed identity router.

**Acceptance:** valid token resolves the correct active GE user; wrong signature,
issuer/client, expired token, absent token, suspended user and forged dev headers are
denied. `principal_for` returns durable permissions without inventing a default user.
**Release:** adapter can merge disabled; it is not a public-launch milestone.

### [ ] PR02 — WorkOS sign-in and server-managed sessions

**Trace:** ID-03; user flow 1. Add the pinned AuthKit Next.js SDK and required peers
after the repository's 14-day release quarantine. Read installed Next.js guides before
choosing its middleware/proxy convention; do not copy an outdated filename blindly.

Modify `web/package.json`, `web/pnpm-lock.yaml`, `web/src/lib/identity.tsx` and the
existing app shell/account controls. Proposed new files:
`web/src/app/auth/callback/route.ts`, `web/src/lib/auth-session.ts`,
`web/src/lib/auth-session.test.ts`, and `web/e2e/auth.spec.ts`.
Use hosted AuthKit, server-side session handling and an allowlisted local return path.
Keep cookies Secure/HttpOnly in production with explicit lifetime/SameSite settings;
refresh/access tokens never become localStorage state. Show real account information;
remove production role switching without disrupting deliberate local fixtures.

**Acceptance:** sign-up/sign-in, canceled login, invalid/replayed callback, malicious
return path, expired session and logout behave safely. Returning to setup never launches
a job. WorkOS key/cookie encryption secrets stay server-only. Distinguish provider
session policy from browser-cookie lifetime. **Release:** private test environment only.

### [ ] PR03 — Authenticate every browser API transport

**Trace:** ID-02–03; T01, T12, T17. Implement a fixed-upstream same-origin server bridge,
not an arbitrary forwarding proxy. Forward only the server-resolved user access token;
strip incoming identity/admin headers. FastAPI still independently validates identity.
Explicitly enforce origin/CSRF for mutations; page middleware alone is insufficient.

Modify `web/next.config.ts`, `web/src/data/client.ts`, the sibling data clients,
`web/src/data/trial-stream.ts`, and API CORS/auth configuration. Proposed new files:
`web/src/app/api/ge/[...path]/route.ts`, `web/src/lib/api-transport.ts`, and
`web/src/lib/api-transport.test.ts`. Extend `web/src/data/client.test.ts`,
`web/src/data/trial-stream.test.ts`, `web/e2e/auth.spec.ts` and
`services/api/tests/test_workos_identity.py`.

Inventory fetches, SSE/reconnects, downloads, uploads and direct artifact links; migrate
all protected paths. Stream without accidental buffering; bound body size, duration and
upstream destination. Signed artifact URLs retain their own owner checks and expiry.

**Acceptance:** two authenticated users cannot read/mutate each other's private data;
forged headers/direct-origin calls cannot bypass API verification; streams reconnect
under current authority; uploads/downloads retain correct behavior. **Milestone:**
working login → account display → protected GE data → logout, with real test sessions.

### Production developer accounts (2026-09-07 requirement)

Dave retains the existing shared development account as his personal GE account,
including its owned data and approved privileges. Bind his verified WorkOS subject
to that existing internal user through the reviewed owner-mapping procedure before
cutover; do not claim it through matching email or a browser-supplied user ID.
Confirm the actual existing user ID and data ownership in the target database first.

Other developers sign in through WorkOS with separate internal users. Development
access is granted explicitly by an authorized administrator; ordinary sign-up never
grants it. Equivalent privileges do not copy Dave's identity, credentials or ownership.
Record which user performed privileged actions. Production continues to reject dev
headers and fixture API keys; local-only dev mode remains available for local testing.

Before implementing developer grants, confirm whether developer access means the
existing full admin role or a narrower set of development/testing capabilities. This
choice is pending; no additional production privileges are granted by this document.
Cutover acceptance must verify Dave's existing access, an independently provisioned
developer, an ordinary user without development privileges, credential ownership,
and removal of a developer's grants. Real WorkOS sign-in remains a release gate.

### [ ] PR04 — Session lifecycle, account assurance and identity cutover

**Trace:** ID-04–06; T11–12, T21, T23. Add verified/idempotent WorkOS event ingestion,
reconciliation and GE-local active-state enforcement. Events cannot grant privilege
or revive a locally suspended account; define precedence and tolerate duplicates and
out-of-order delivery. Ordinary logout does not cancel authorized jobs.

Modify `services/api/src/ge_api/services/identity.py`,
`services/api/src/ge_api/services/trial_stream_auth_cache.py`,
`services/worker/src/ge_worker/service.py` and production configuration checks.
Proposed new files: `services/api/src/ge_api/routers/identity_events.py`,
`services/api/scripts/migrate_workos_identities.py`, and
`services/api/tests/test_identity_lifecycle.py`. Extend
`services/api/tests/test_trial_stream_invalidation.py` and `web/e2e/auth.spec.ts`.

Provide a server-verified fresh-authentication contract for sensitive Settings actions.
Verify WorkOS's actual freshness/assurance claims; token refresh is not recent login.
Urgent disable/cancel needs existing owner authority but not a fresh-login challenge.
Explicitly map approved existing owners to verified identities with dry-run/conflict
reports. Never map every new login to `dev-contributor` or merge accounts by email.

**Acceptance:** recovery/linking cannot capture another owner's data; event loss is
reconciled; stale sessions cannot regain removed permission; concurrent mapping is
unique; shared deployments reject dev identity and fail closed on missing configuration.
**Release:** real owner migration requires a reviewed mapping and recovery procedure.

### [ ] PR05 — CLI and automation authentication

**Trace:** ID-03, ID-05. Inventory existing CLI identity flags and API-key behavior.
Choose a documented browser/device login flow supported by the pinned provider;
otherwise ship browser login with a loopback callback instead of inventing device OAuth.
For unattended use, provide revocable, expiring, narrowly scoped GE tokens stored as
hashes; provider keys and LiteLLM master keys are not GE login credentials.

Modify `cli/src/ge_cli/main.py`, API identity wiring and relevant existing CLI modules.
Proposed new files: `cli/src/ge_cli/auth.py`, `cli/tests/test_auth.py`,
`services/api/tests/test_automation_identity.py`; extend
`services/api/tests/test_cli_credentials.py`. Use the OS credential store or reviewed
restricted local storage; never print tokens into normal output or command arguments.

**Acceptance:** login/status/logout and revocation work; wrong scope, expired token,
suspended owner and leaked-token replay after revocation fail. No production dev-header
escape remains. **Release:** enable CLI only after its tests; browser beta may explicitly
exclude it, never silently retain unauthenticated compatibility.

### [ ] PR06 — Stop silent credential substitution

**Trace:** CONSENT-01, RUN-02; T02–05, T09, T22. Characterize the current retry behavior,
then require the original credential identity to remain runnable. A sole alternative
or newly selected default does not grant retry authority. Fail with actionable recovery
guidance before allocating replacement jobs, gateway keys or compute.

Modify `services/api/src/ge_api/services/credentials.py` and
`services/api/src/ge_api/services/run_group_retries.py`. Extend
`services/api/tests/test_credentials.py` and `services/api/tests/test_run_groups_api.py`,
including the existing tests that currently expect automatic substitution.

**Acceptance:** same-credential manual/automatic retry succeeds when authorized;
revoked/invalid source refuses even with a compatible default; admin cannot substitute
another owner's key; OAuth never falls through to API-key funding; retry scheduler
does not create an endless stream of blocked attempts. Preserve budgets and lineage.
**Release:** deliberate compatibility change with the new ADR and user-facing message;
rollback must not restore automatic credential switching.

### [ ] PR07 — Durable credential versions and lifecycle transactions

**Trace:** CR-01–06, VAULT-02–03, REV-01; T15–16, T20. Extend existing credential records
with immutable material-version provenance and durable cleanup intent. Pasting a new
API key creates a new credential identity; ordinary verified same-account OAuth refresh
may create a material version under the same identity. Do not enable new OAuth routes.

Modify `services/api/src/ge_api/db/tables/credentials.py`,
`services/api/src/ge_api/services/credentials.py`, `packages/ge-core/src/ge_core/ports/secrets.py`
and the existing reconciliation flow. Add one migration under
`services/api/migrations/versions/` after confirming the current migration head,
plus proposed `services/api/tests/test_credential_lifecycle.py`; extend
`services/api/tests/test_credentials.py`.

Separate durable disablement, runtime revocation and eventual material destruction.
Record external-write intent and reconcile orphan versions; do not delete material
that a rolled-back DB transaction still references. Lock refresh/revoke/GC consistently.
Backfill existing references as legacy, never falsely marking local files as cloud secrets.

**Acceptance:** injected failures at write/commit/delete boundaries are recoverable;
metadata reads never decrypt; historical version unknowns remain explicit; concurrent
refresh/revoke cannot resurrect material. **Release:** additive schema first; retain one
Alembic head and bounded backfill/rollback with no secret resurrection.

### [ ] PR08 — Managed Secret Manager backend and IAM

**Trace:** VAULT-01–05; T15, T17, T19. Implement version-pinned references, bounded
retries, typed missing/unavailable errors and idempotent destruction. Match gateway
reserved-allocation semantics including crash/replay of `reference_for`/`put_at`.
Reject foreign project/resource references; an opaque string is not authorization.

Modify `packages/ge-core/src/ge_core/adapters/factory.py`,
`packages/ge-core/src/ge_core/config.py` and the selected infrastructure module.
Proposed new files: `packages/ge-core/src/ge_core/adapters/gcp_secrets.py`,
`packages/ge-core/tests/test_gcp_secrets.py`,
`infra/control-plane/modules/byok-secrets/main.tf`, and
`services/api/scripts/migrate_credential_material.py`.

Use workload identity/ADC and narrowly scoped registration, resolution and cleanup
permissions. No user key values in Terraform state. Model active-version/access costs,
quotas, orphan cleanup and retention. Migrate only explicitly mapped owners' eligible
material with resumable metadata-only reports; no silent local-store fallback.

**Acceptance:** contract tests plus a bounded nonproduction IAM integration prove
authorized access, denied cross-resource access, retries and reserved-write races.
**Release:** choose vault backend before coding this adapter; if WorkOS Vault wins,
replace this unit's adapter/IAM specifics and preserve the same lifecycle contract.

### [ ] PR09 — Production credential management in existing Settings

**Trace:** CR-01–06, ID-04; user flows 2/5; T01, T17, T23. Reuse
`web/src/app/(app)/settings/credentials-settings-section.tsx`,
`web/src/modules/credential-vault/module.tsx`, `services/api/src/ge_api/routers/settings.py`
and `web/src/data/client.ts`. Extend `web/src/modules/credential-vault/module.test.tsx`,
`web/src/app/(app)/settings/settings-surface.test.tsx`,
`services/api/tests/test_credentials.py` and proposed `web/e2e/credentials.spec.ts`.

Show save/validation/unavailable/reconnect/disabled states accurately, safe hints,
last use and affected work. Fresh authentication protects authority-increasing actions;
save never starts a run. Default changes affect future preselection only. Disable
commits immediately but displays pending runtime cleanup until PR14 proves completion.

**Acceptance:** owner isolation for every mutation, no secret readback, no browser/log
leak, validation timeout distinct from invalid key, and safe return to existing setup.
**Release:** test accounts only until dispatch and revocation gates pass. Provider
connection options are allowlisted, not inferred from a generic OAuth capability.

### [ ] PR10 — Bind durable run authority, roles and spending scope

**Trace:** RUN-01–06, ID-05; T01–02, T08–11. Extend existing job/attempt bindings with
owner, credential, role, funding route, allowed retry scope and resolved-version use
evidence. User account state and run authority survive browser-session expiry but
remain revocable. Rehydrate principal at execution instead of carrying a browser JWT
in queue/Temporal history. Judge credential conflict checks stay intact.

Modify `services/api/src/ge_api/services/jobs.py`,
`services/api/src/ge_api/services/run_group_retries.py`,
`services/api/src/ge_api/db/tables/jobs.py` and existing submission schema/handlers.
Extend `services/api/tests/test_run_groups_api.py`,
`services/api/tests/test_task_credential_provenance.py` and proposed
`services/api/tests/test_run_authority.py`.

Every admitted benchmark cell has explicit compatible bindings. Group cost/retry
budgets cannot multiply with fan-out or reset on retry; atomically reserve/reconcile
shared allowances using existing accounting primitives. Preserve intended partial
admission semantics rather than silently skipping unsupported tasks.

**Acceptance:** foreign IDs fail before secret access; changes to defaults cannot
rebind queued jobs; duplicate submission grants no extra spend; absent/suspended owner
denies dispatch; cancellation races reconcile. **Release:** no public execution until
gateway routing and runtime isolation are proven.

### [ ] PR11 — Harden gateway administration and database recovery

**Trace:** GW-05–06; T13, T20. Inspect live configuration at implementation time; the
earlier research snapshot is not proof of current backup/encryption settings. Keep
LiteLLM hosting while restricting management endpoints and direct-origin bypass,
separating runtime/migration roles and protecting encryption-key material.

Modify `infra/litellm/gcp/main.tf`, `infra/litellm/bootstrap.py`,
`infra/control-plane/modules/cloud-sql/main.tf`, and
`okf/runbooks/platform-gateway-cloud-run.md`. Proposed verification files:
`infra/litellm/tests/test_security_config.py` and
`infra/litellm/tests/test_management_boundary.py` (nonproduction integration).

Plan backups, PITR, deletion protection, connector/IAM policy and independent recovery
of GE and LiteLLM databases. Determine current encryption settings before any salt/key
change; rehearsed migration is mandatory. Required secrets are versioned outside the DB
backup and recoverable by the designated operator.

**Acceptance:** untrusted/tenant callers cannot administer gateway routes or keys;
restore decrypts intended records in an isolated environment. Full revoked-state
reconciliation is completed in PR14/16 before restored services can accept traffic.
**Release:** infrastructure apply is an explicit deployment step with its own plan review.

### [ ] PR12 — Route each user's calls through their approved upstream key

**Trace:** GW-01–03; T07, T13–15. Extend the existing LiteLLM lifecycle with isolated
upstream deployments and per-attempt/per-role runtime keys. A user label or model
allowlist alone does not select the billing credential. No cross-owner load-balancing
or fallback pool; deny caller overrides of upstream keys, URLs and deployment identity.

Modify `packages/ge-core/src/ge_core/adapters/litellm_route_lifecycle.py`,
`packages/ge-core/src/ge_core/adapters/litellm_proxy.py`,
`packages/ge-core/src/ge_core/ports/gateway_route.py` and
`services/api/src/ge_api/db/tables/gateway_routes.py`. Extend
`packages/ge-core/tests/test_litellm_route_lifecycle.py`,
`packages/ge-core/tests/test_litellm_proxy.py`; add proposed
`services/api/tests/test_gateway_tenant_isolation.py`.

Record allocation intent before external minting, reconcile duplicate/crashed workers,
enforce bounded expiry/model/method/budget scope and inventory encrypted serving copies.
Check the pinned LiteLLM image supports the required dynamic route semantics before
selecting an API; public docs are not sufficient proof. Unsupported routing blocks release.

**Acceptance:** two users calling the same model yield provider-request evidence for
their respective keys, including failover/retry; role keys cannot cross routes or
administer anything; abandoned allocation/serving copies are reclaimed idempotently.
**Release:** synthetic/nonproduction routes until PR13–14 pass.

### [ ] PR13 — Deliver scoped credentials safely to workers and sandboxes

**Trace:** RUN-04–05, VAULT-04–05, GW-04; T13, T17–19. Integrate late resolution with
worker claims and exact immutable credential use evidence. Give agent/grader only
their own runtime access. Review GCP worker service-account credential delivery and
metadata access independently of the user-provider credential path.

Modify `services/worker/src/ge_worker/service.py`,
`packages/ge-core/src/ge_core/adapters/gcp_batch_runner.py`,
`packages/ge-core/src/ge_core/gcp_batch/credentials.py`,
`packages/ge-core/src/ge_core/credential_channel.py` and corresponding local runner
delivery. Extend `services/worker/tests/test_gcp_batch_lane.py`,
`packages/ge-core/tests/test_gcp_batch_runner.py`,
`packages/ge-core/tests/test_gcp_batch_egress.py`,
`packages/ge-core/tests/test_credential_channel.py`; add proposed
`services/worker/tests/test_credential_isolation.py`.

Keep secrets out of task bundles, CAS, persisted workflow payloads, container-control
metadata, logs and traces. Avoid putting cloud/WorkOS/vault-wide authority into workloads.
Gateway-only execution is initial public scope; direct/native exceptions need explicit
provider/harness approval, disclosure, restricted delivery and cleanup evidence.

**Acceptance:** adversarial task input cannot select arbitrary credential IDs or access
another role's key, provider overrides or metadata authority. Synthetic sentinel scans
cover the full launch/artifact path. Unavailable secrets block execution; mid-run failure
preserves actual costs/outcomes. **Release:** only individually proven routes enabled.

### [ ] PR14 — Revoke authority and reconcile running work end to end

**Trace:** REV-01–03, ID-05–06; T11–12, T15, T18, T20, T23. Connect disablement,
account suspension and run cancellation to durable admission denial, gateway revocation,
worker termination and eventual material cleanup. Maintain truthful pending states under
outage. Bound runtime authority even if cleanup messages are lost.

Modify `services/api/src/ge_api/services/credentials.py`,
`services/api/src/ge_api/services/run_group_retries.py`,
`services/worker/src/ge_worker/service.py`, existing cancellation handlers and gateway
lifecycle reconciliation. Extend proposed `services/api/tests/test_credential_lifecycle.py`,
`services/api/tests/test_run_authority.py`, `services/worker/tests/test_credential_isolation.py`
and existing stream invalidation tests.

Measure cross-replica invalidation, queued/claimed dispatch races, in-flight streams and
native termination. The spec's five-second healthy-service cutoff is a proposed measured
target, not a partition-proof guarantee. Already accepted provider calls may incur cost.
Record authoritative revocation evidence that survives/reconciles a database restore;
restored services stay closed until authority is reconciled.

**Acceptance:** new resolution denies after committed disablement; stale caches cannot
mint new access; cleanup is idempotent and recoverable; UI never claims global erasure
of a provider secret already copied to a process. Logout alone leaves authorized runs
working. **Release:** required before real external users can run with saved credentials.

### [ ] PR15 — Finish existing launcher and recovery flows

**Trace:** user flows 3–6; RUN-01–03, REV-03; T02, T10, T19, T22.
Audit the actual launcher against Screen B and change only missing information: selected
agent/judge credentials, payer, supported limits/estimates, missing-binding guidance and
native exposure where approved. Do not rebuild model/task selection or history surfaces.

Modify `web/src/components/run-setup.tsx`,
`web/src/app/(app)/runs/benchmark-run-launcher.tsx`,
`web/src/app/(app)/runs/run-groups-table.tsx`,
`web/src/app/(app)/settings/credentials-settings-section.tsx` and
`web/src/data/run-groups-client.ts`. Extend
`web/src/app/(app)/runs/run-groups-table.test.tsx`,
`web/src/data/run-groups-client.test.ts`,
`web/src/app/(app)/runs/benchmark-run-launcher.test.tsx`,
`web/src/app/(app)/tasks/[id]/workbench-run-setup.test.tsx`, `web/e2e/task-run.spec.ts` and
proposed `web/e2e/credentials.spec.ts`. Recheck the launcher composition before editing;
the existing screen has not been replaced by these sketches.

Recover failed work with the original credential when valid. A different key goes
through explicit new-run setup, visible task selection and cost review, preserving
source-run provenance. Do not bill again on reconnect/save or retry successful children
by default. Show disabled/stopping/canceled and pending usage honestly.

**Acceptance:** full browser journey from login to save to existing launcher to result,
plus missing/invalid key, partial benchmark failure, reconnect and cancellation. Existing
launcher behavior retains its regression coverage. **Release:** UX complete for beta;
advanced replacement selection/approval remains deferred.

### [ ] PR16 — Integrated security acceptance, cutover and bounded beta

**Trace:** all initial-scope requirements and tests below. Add proposed
`services/api/tests/test_auth_byok_acceptance.py`,
`web/e2e/auth-byok.spec.ts`, and `okf/runbooks/auth-byok-production-rollout.md`.
Retain a deployment evidence ledger with actual image/commit versions and dates,
not just checked boxes or unit-test summaries.

Exercise two real test identities and bounded synthetic/provider test credentials,
all supported roles/routes, concurrent fan-out, suspension/revocation, refresh/expiry,
network outage, quota exhaustion, leaked-token denial and restore. Test capacity and
cost of principal/JWKS caching, database connections, secret access and dynamic gateway
routes at an agreed beta target; do not invent a “millions of users” capacity claim.

Cutover: snapshot and rehearse recovery; inventory legacy owners/material; dry-run
mapping; pause admissions and drain/reconcile claims; migrate eligible references;
verify counts/ownership/version provenance; enable a small invited cohort. Broad signup
waits for incident ownership, retention policy, observed cost and recovery evidence.

**Acceptance:** no unsupported route exposed, no dev identity accepted in shared
deployment, no unexplained orphan secrets/keys, no cross-user use, truthful run outcomes,
and tested rollback. **Rollback:** close admission or revert to a compatible protected
revision; never restore dev auth, implicit substitution, revoked material or an obsolete
writable vault. Keep reconciliation active while execution is paused.

## Deferred extension PRs — not initial-release prerequisites

| Extension | Preconditions and bounded work | Required evidence |
|---|---|---|
| E01: supported provider OAuth | PR08–14; provider permission and selected integration contract. Extend `packages/ge-core/src/ge_core/credentials/oauth_refresh.py`, credential lifecycle and Settings. Tests: `packages/ge-core/tests/test_oauth_refresh.py`, lifecycle and browser connection tests. | Same-account/scope proof, cross-process refresh locking, runtime-vs-platform refresher ownership, rotated-refresh-token crash recovery or explicit reconnect, revocation races, no account fallback. |
| E02: explicit in-place replacement | PR06, PR10, PR14–15; renewed user request. Implement CONSENT-02–08 Settings previews, owner fresh-auth, atomic receipts and exact retry scope using existing retry lineage. Tests: credential/run-group suites and proposed `web/e2e/credential-replacement.spec.ts`. | T06–09, replay/expiry/stale-preview/worker-claim races; never a permanent fallback rule. |
| E03: shared/team credentials or WorkOS Vault/Pipes migration | Explicit product decision; new grants/domain review or proven provider-neutral store migration. Do not infer credential access from team membership. | Owner/executor/budget/revoker semantics, export/restore, pricing/limits, staged custody migration and cross-tenant tests. |

AuthKit is not assumed to include credential vaulting. Pipes/Relay keys that authorize
an environment must never become sandbox capabilities. Neither choosing WorkOS for
login nor a vendor's generic OAuth support clears E01's provider restrictions.

## Decisions and resolution gates

Open decisions do not prevent documenting the sequence. They block only their named
implementation/release gates; no executor should silently choose a payer or ownership
policy to keep a PR moving. The roles below are responsibilities to assign, not named
people who have accepted them.

| Decision | Planning assumption | Resolve by | Responsible role |
|---|---|---|---|
| Login methods and recovery/MFA policy | Hosted AuthKit; no enterprise SSO | PR02/04 | Product + security |
| Existing dev-user ownership | Explicit approved identity mapping; no email auto-link | PR04 cutover | Product + data owner |
| CLI in first beta | Include PR05 unless browser-only scope explicitly chosen | PR05/16 | Product |
| Vault backend | Secret Manager baseline; no custom crypto service | PR08 | Security + infrastructure |
| Judge payer and compute charging | No silent GE-funded fallback; show actual chosen funding | PR10/15 | Product |
| Enforced limits versus estimates | Reuse proven limits; label estimates and pending usage | PR10/15 | Product + billing/runtime |
| Native/provider support | Public API-key gateway routes first | PR09/13 | Security + provider owner |
| Session freshness/expiry | Five-minute freshness proposed; verify provider contract | PR04 | Security |
| Runtime-key TTL and cutoff | Bounded TTL; measure proposed five-second healthy cutoff | PR12/14 | Runtime + security |
| Audit/secret retention and deletion | Minimal secret-free evidence, separate destruction | PR07/08/16 | Product + security |
| Recovery objectives/incident owners | Isolated restore required; no invented RPO/RTO | PR11/16 | Infrastructure + operations |
| Beta load/cost ceilings | Bounded invited cohort and explicit paid-test budget | PR16 | Product + operations |

Execution-time discovery includes exact SDK versions satisfying quarantine, installed
Next.js proxy APIs, current migration head, pinned LiteLLM route behavior, current
launcher composition, workload IAM boundaries and measured latency/capacity. Record evidence
and adjust the affected unit before implementation relies on it.

## Requirement coverage and verification discipline

| Specification tests | Implementing units |
|---|---|
| T01–05, T09, T22: ownership, defaults and no substitution | PR01, PR03, PR06, PR09–10, PR15 |
| T06–08: replacement preview/receipt races | E02 deferred; initial release rejects substitution instead |
| T07/T08 shared idempotency and scope principles | PR10, PR12; do not wait for E02 to prevent duplicate spend |
| T10: benchmark roles and group budgets | PR10, PR15–16 |
| T11–12: session/run independence and revocation | PR04, PR10, PR14 |
| T13–14: runtime and upstream tenant isolation | PR11–13, PR16 |
| T15–16: external effects, refresh and crash recovery | PR07–08, PR12–14; new provider OAuth in E01 |
| T17–19: leakage, native termination and outages | PR03, PR08–09, PR13–16 |
| T20: restore without resurrecting authority | PR07, PR11, PR14, PR16 |
| T21/T23: recovery assurance and emergency disable | PR01, PR04, PR09, PR14 |

Every implementation PR needs focused tests with a unique test database, exact dependency
pins/quarantine, source-appropriate static checks, and updated OKF evidence. Run the
repository's classified pre-push gate once immediately before each push; CI owns the
complete suite. UI-bearing merges require the prescribed browser verification. Do not
weaken tests that currently encode a bug; deliberately replace obsolete expectations
with stronger assertions for the approved contract. Maintain one migration head and
serialize overlapping worktrees/shared-file edits.

Unit/contract tests use synthetic credentials. Real provider integration and infrastructure
tests use isolated test identities/resources and explicit cost bounds. A passing schema,
mock gateway or fake JWT does not prove a deployed WorkOS session, upstream payer,
revocation cutoff or recoverable encrypted database. Keep those acceptance classes separate.

## Planning review and external references

Author review 1 checked scope/order: WorkOS first, reuse existing launcher, owner mapping,
CLI exposure, deferred replacements, and vault/backend decisions. Author review 2 checked
dependency gaps and failure cases: authenticated streaming, reserved secret writes,
external rotation/commit races, direct-origin gateway access, cancellation, and restored
revocations. These are planning checks, not independent security review or completed user
review rounds. Application tests were not run during the original documentation-only planning pass.
Implementation verification is recorded in the execution ledger and foundation runbook.

References consulted on 2026-09-05; verify again against pinned versions when implementing:

- [WorkOS Next.js SDK](https://github.com/workos/authkit-nextjs): callback/session integration and server configuration.
- [WorkOS sessions](https://workos.com/docs/authkit/sessions): token verification and refresh contract.
- [WorkOS reauthentication](https://workos.com/docs/authkit/reauthentication): fresh-login flow for sensitive actions.
- [Secret Manager best practices](https://cloud.google.com/secret-manager/docs/best-practices): least privilege and explicit secret versions.
- [Secret Manager IAM](https://cloud.google.com/secret-manager/docs/access-control): split access and lifecycle permissions.
- [LiteLLM virtual keys](https://docs.litellm.ai/docs/proxy/virtual_keys): scoped gateway access; upstream tenant routing still needs implementation proof.

The plan intentionally contains no fixed vendor-price promise, provider-terms approval,
deployment credential values, invented migration revision, or completed implementation claim.
