---
type: adr
title: "ADR-0008: Subscription Tokens in the Vault Are Refreshed by the Platform"
description: "Architectural Decision Record: an imported OAuth subscription credential (Codex auth.json) is rotated by the platform against the provider's token endpoint, at submission and before use, under a login the operator's own CLI never shares; retries re-resolve a revoked credential to the user's current one."
resource: "services/api/src/ge_api/services/credentials.py"
tags:
  - adr
  - credentials
  - oauth
  - codex
  - refresh
  - retry
  - spec-5.3c
timestamp: "2026-12-14T00:59:32Z"
status: stable
sources:
  - "packages/ge-core/src/ge_core/credentials/oauth_refresh.py"
  - "services/api/src/ge_api/services/credentials.py"
  - "services/api/src/ge_api/services/run_group_retries.py"
  - "services/worker/src/ge_worker/service.py"
verified:
  - by: "claude/docker-auto-publish"
    at: "2026-10-12T17:00:00Z"
    details: "Dependency-only (Docker auto-publish, 2026-10-12): sandbox.py, the jobs and run-groups routers and the worker's image-publish remap changed so the Docker lane holds a job on the dataset publish; this note's own text was not changed."
    method: "Dependency-only: searched the body for image publish, ImagePublishPending, wait_reason, dataset-images publish and the Docker lane's image freeze; no passage was read against the change. The rest of the note was not read."
    status: unknown
  - by: "claude/batch-graded-in-place"
    at: "2026-10-12T00:51:47Z"
    details: "Attestation only (gcpbatch grades in place, 2026-10-12): run_group_retries.py's frozen agent replacement copies the new sandbox_graded_in_place column; searched the body for grader phase, regrade and sandbox columns, and its only grader-phase claim is ticket 182's capacity regrade, which a task graded in place never reaches. Earlier: Attestation only (regrade judge-only credential, 2026-10-10): select_credentials_for_job now returns after the judge when called with no agents, so a regrade or an agent retry's judge re-selection never selects an agent credential; Decision 4 already says a regrade keeps only the JUDGE credential because the agent never runs, and nothing it states changed. Earlier: Compute credential (2026-10-07): attestation only. The diff's hunks in services/credentials.py add a compute token check at save, refuse a compute credential named for a run, and leave it out of automatic role selection; no refresh, preflight-refresh or re-resolve code changed. Earlier: Attestation only (launch spend limit, 2026-10-06): one optional launch field and its stored column; no claim in this note moves. Earlier: Own-key routes (2026-10-05): attestation only; credentials.py lists gateway_login_models.credential_secret_ref as a copied reference a store migration rewrites, which touches no subscription refresh code or claim. Earlier: Earlier: U11 (2026-10-02): searched this note for the worker key, worker credential, vault, phase_storage and lane_output_storage_for and read each hit against factory.gcp_worker_credentials, gcp_batch/credentials.worker_credentials, the five clients and job_logs/content_store_sweep signatures; rewrote the passages that named the vault key; test_factory_bundle_close_invokes_all_six_gcp_clients (impersonated, no vault read) and test_gcp_log_client_uses_the_impersonated_worker red then green. Attestation only (user_cli_models, 2026-10-02): replace_credential_secret and revoke_credential now also call drop_credential_listings, which deletes only that credential's stored CLI model lists; the refresh, lock and rotation decision here does not read stored lists; read against the credentials.py diff, so no claim here moved. Earlier: Harness release sync (2026-09-30): service.py gained JobService.sync_harness_releases, which only upserts harness_releases from npm; the subscription refresh path this ADR describes (refresh_credentials) is unchanged. Earlier: Run-group cancel drains (2026-09-30): mapped through the run-group services; searched the body for cancel and retry and found no claim about a group cancel or replacement gating; nothing this ADR records changed. Earlier: Self-hosted alias quant (2026-09-30): run_group_retries.py _clone_gateway_route also copies the frozen self-hosted reasoning facts (model_supports_reasoning, model_default_reasoning_effort); re-read the subscription refresh and retry re-resolution decisions against run_group_retries.py, unchanged. Attestation only. Earlier: Invite friends (2026-09-25): re-read Decision 4 and Consequences against run_group_retries.py's diff. Earlier: credential edit Devin round: attestation only, no body change. Earlier: Runner code per job (2026-09-23): reviewed against this note after a change to a file this concept is also mapped to (the runner image now carries only the toolchain; the 233c-2 rebuild queue, its settings, schema fields and job column are removed); nothing this note documents changed. Earlier: ticket 460 lane: credentials.py changed only validate_credential_material (probes any LITELLM_BYOK row's catalog) and resolve_gateway_api_key (accepts any gateway-only provider); run_group_retries.py changed only its BYOK retry refusal text. refresh_codex_auth_json, refresh_due, preflight_refresh and reresolve_for_retry were re-read and are unchanged, so nothing this ADR decides changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main after ticket 427 landed; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: service.py's only change here is a new pre-claim Studio-load-failure handler in the tick loop; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. 422 (PR pending): a submission whose only refusal is local-only images is held PENDING on the publish it started (pending_image_publish_* columns, migration 2a95a45b90ec); the worker polls the workflow per claim, remaps and launches in the same claim, fails on workflow failure or after 45 minutes; api sandbox/jobs/dataset-images suites 106 passed, worker job-submission and barrier suites 94 passed, HTTP-level hold tests for /jobs and /run-groups added; then as before: Combined PR347 refresh admission and PR348 CheaperInference cache-price routing. Refresh locking, durable rotations, vault-only gateway activation, and focused credential/core/API/worker checks passed. No live migration or deployment claimed. Earlier (main): ticket 472 (2026-09-22): service.py changed only in `_recheck_image_publish` (the publish ceiling is applied after the poll, to an in-flight publish only); re-read this note's mapped sections against that change, nothing it documents is affected. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main after ticket 427 landed; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: service.py's only change here is a new pre-claim Studio-load-failure handler in the tick loop; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. 422 (PR pending): a submission whose only refusal is local-only images is held PENDING on the publish it started (pending_image_publish_* columns, migration 2a95a45b90ec); the worker polls the workflow per claim, remaps and launches in the same claim, fails on workflow failure or after 45 minutes; api sandbox/jobs/dataset-images suites 106 passed, worker job-submission and barrier suites 94 passed, HTTP-level hold tests for /jobs and /run-groups added; then as before: Combined PR347 refresh admission and PR348 CheaperInference cache-price routing. Refresh locking, durable rotations, vault-only gateway activation, and focused credential/core/API/worker checks passed. No live migration or deployment claimed. run_group_retries.py gained an owner check on platform-funded operator retries; the subscription refresh and retry re-resolution this ADR records are unchanged. Earlier: Attestation only (in-app plugins, 2026-10-11): no text changes; the worker diff adds plugin_run preparation and filing. Earlier: Attestation only (regrade judge-only credential, 2026-10-10): select_credentials_for_job now returns after the judge when called with no agents, so a regrade or an agent retry's judge re-selection never selects an agent credential; Decision 4 already says a regrade keeps only the JUDGE credential because the agent never runs, and nothing it states changed. Earlier: Compute credential (2026-10-07): attestation only. The diff's hunks in services/credentials.py add a compute token check at save, refuse a compute credential named for a run, and leave it out of automatic role selection; no refresh, preflight-refresh or re-resolve code changed. Earlier: Attestation only (launch spend limit, 2026-10-06): one optional launch field and its stored column; no claim in this note moves. Earlier: Own-key routes (2026-10-05): attestation only; credentials.py lists gateway_login_models.credential_secret_ref as a copied reference a store migration rewrites, which touches no subscription refresh code or claim. Earlier: Earlier: U11 (2026-10-02): searched this note for the worker key, worker credential, vault, phase_storage and lane_output_storage_for and read each hit against factory.gcp_worker_credentials, gcp_batch/credentials.worker_credentials, the five clients and job_logs/content_store_sweep signatures; rewrote the passages that named the vault key; test_factory_bundle_close_invokes_all_six_gcp_clients (impersonated, no vault read) and test_gcp_log_client_uses_the_impersonated_worker red then green. Attestation only (user_cli_models, 2026-10-02): replace_credential_secret and revoke_credential now also call drop_credential_listings, which deletes only that credential's stored CLI model lists; the refresh, lock and rotation decision here does not read stored lists; read against the credentials.py diff, so no claim here moved. Earlier: Harness release sync (2026-09-30): service.py gained JobService.sync_harness_releases, which only upserts harness_releases from npm; the subscription refresh path this ADR describes (refresh_credentials) is unchanged. Earlier: Run-group cancel drains (2026-09-30): mapped through the run-group services; searched the body for cancel and retry and found no claim about a group cancel or replacement gating; nothing this ADR records changed. Earlier: Self-hosted alias quant (2026-09-30): run_group_retries.py _clone_gateway_route also copies the frozen self-hosted reasoning facts (model_supports_reasoning, model_default_reasoning_effort); re-read the subscription refresh and retry re-resolution decisions against run_group_retries.py, unchanged. Attestation only. Earlier: Invite friends (2026-09-25): re-read Decision 4 and Consequences against run_group_retries.py's diff. Earlier: credential edit Devin round: attestation only, no body change. Earlier: Runner code per job (2026-09-23): reviewed against this note after a change to a file this concept is also mapped to (the runner image now carries only the toolchain; the 233c-2 rebuild queue, its settings, schema fields and job column are removed); nothing this note documents changed. Earlier: ticket 460 lane: credentials.py changed only validate_credential_material (probes any LITELLM_BYOK row's catalog) and resolve_gateway_api_key (accepts any gateway-only provider); run_group_retries.py changed only its BYOK retry refusal text. refresh_codex_auth_json, refresh_due, preflight_refresh and reresolve_for_retry were re-read and are unchanged, so nothing this ADR decides changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main after ticket 427 landed; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: service.py's only change here is a new pre-claim Studio-load-failure handler in the tick loop; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. 422 (PR pending): a submission whose only refusal is local-only images is held PENDING on the publish it started (pending_image_publish_* columns, migration 2a95a45b90ec); the worker polls the workflow per claim, remaps and launches in the same claim, fails on workflow failure or after 45 minutes; api sandbox/jobs/dataset-images suites 106 passed, worker job-submission and barrier suites 94 passed, HTTP-level hold tests for /jobs and /run-groups added; then as before: Combined PR347 refresh admission and PR348 CheaperInference cache-price routing. Refresh locking, durable rotations, vault-only gateway activation, and focused credential/core/API/worker checks passed. No live migration or deployment claimed. Earlier (main): ticket 472 (2026-09-22): service.py changed only in `_recheck_image_publish` (the publish ceiling is applied after the poll, to an in-flight publish only); re-read this note's mapped sections against that change, nothing it documents is affected. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main after ticket 427 landed; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: service.py's only change here is a new pre-claim Studio-load-failure handler in the tick loop; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. 422 (PR pending): a submission whose only refusal is local-only images is held PENDING on the publish it started (pending_image_publish_* columns, migration 2a95a45b90ec); the worker polls the workflow per claim, remaps and launches in the same claim, fails on workflow failure or after 45 minutes; api sandbox/jobs/dataset-images suites 106 passed, worker job-submission and barrier suites 94 passed, HTTP-level hold tests for /jobs and /run-groups added; then as before: Combined PR347 refresh admission and PR348 CheaperInference cache-price routing. Refresh locking, durable rotations, vault-only gateway activation, and focused credential/core/API/worker checks passed. No live migration or deployment claimed. run_group_retries.py gained an owner check on platform-funded operator retries; the subscription refresh and retry re-resolution this ADR records are unchanged."
    method: "Searched the body for grader phase, regrade and sandbox columns (gcpbatch grades in place, 2026-10-12); nothing it records changes. Earlier: Attestation only (regrade judge-only credential, 2026-10-10): read Decision 4 against select_credentials_for_job's empty-agents return and retry_grading_job; the diff's credentials.py hunks are that return and one docstring line. The rest of the note was not re-read. Earlier: Compute credential (2026-10-07): read Decision 1 to 4 and the preflight paragraph against the diff of services/credentials.py; refresh_subscription_credential, preflight_refresh and reresolve_for_retry have no hunk. Alternatives and consequences were not re-read. Earlier: Attestation only (launch spend limit, 2026-10-06): RunGroupLaunchRequest gains the optional max_spend_per_run_usd, run_groups stores it, and a launch's child and replacement jobs take it as their gateway budget; searched the body for budget, cap, limit, spend, per-run and launch request and read each hit against the diff: none describes a run's gateway budget or lists the launch request's fields. Earlier: Own-key routes (2026-10-05): attestation only; the credentials.py diff is the two-line _SECRET_REFERENCE_COPIES change; read the Decision section's refresh, trigger and vault-reference steps against refresh_codex_auth_json and its callers, none of which the diff reaches; gateway_login_models holds only gateway-only API-key logins, never an OAuth subscription. Earlier: CLI model listing (2026-10-02): the refresh points name the sweep's pre-listing refresh and rotation write-back; read against credentials.py refresh_subscription_credential_if_due and publish_rotated_sign_in, and cli_model_listing._list_one; test_credentials and test_cli_model_listing red before, green after. Earlier: Searched this note for plugin, analysis, kinds and credential refresh; it names none of what changed. Not re-read otherwise. Earlier: Attestation only (regrade judge-only credential, 2026-10-10): read Decision 4 against select_credentials_for_job's empty-agents return and retry_grading_job; the diff's credentials.py hunks are that return and one docstring line. The rest of the note was not re-read. Earlier: Compute credential (2026-10-07): read Decision 1 to 4 and the preflight paragraph against the diff of services/credentials.py; refresh_subscription_credential, preflight_refresh and reresolve_for_retry have no hunk. Alternatives and consequences were not re-read. Earlier: Attestation only (launch spend limit, 2026-10-06): RunGroupLaunchRequest gains the optional max_spend_per_run_usd, run_groups stores it, and a launch's child and replacement jobs take it as their gateway budget; searched the body for budget, cap, limit, spend, per-run and launch request and read each hit against the diff: none describes a run's gateway budget or lists the launch request's fields. Earlier: Own-key routes (2026-10-05): attestation only; the credentials.py diff is the two-line _SECRET_REFERENCE_COPIES change; read the Decision section's refresh, trigger and vault-reference steps against refresh_codex_auth_json and its callers, none of which the diff reaches; gateway_login_models holds only gateway-only API-key logins, never an OAuth subscription. Earlier: CLI model listing (2026-10-02): the refresh points name the sweep's pre-listing refresh and rotation write-back; read against credentials.py refresh_subscription_credential_if_due and publish_rotated_sign_in, and cli_model_listing._list_one; test_credentials and test_cli_model_listing red before, green after."
    status: pass
related:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
  - "okf/architectures/oidc-byok-vaulting.md"
depends_on:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
---

# ADR-0008: Subscription Tokens in the Vault Are Refreshed by the Platform

## Status

Accepted. Closes SPEC 5.3c's open question (ticket 101 spec gap 3): refresh.

Decision 4 (automatic retry credential substitution) is superseded by
[ADR-0009](adr-0009-explicit-credential-retry.md). The historical decision below
is preserved; platform-owned same-identity refresh remains a separate decision.

## Date

2026-09-03

## Context

A Codex subscription credential is an imported copy of `~/.codex/auth.json`.
Codex rotates the refresh token on every refresh. The vault's copy therefore
dies the first time the operator's laptop CLI refreshes, regardless of the
access token's own expiry: on 2026-09-03 three gcpbatch trials ran their
agents to completion and then failed grading with
`401 Unauthorized: Provided authentication token is expired` from the Codex
judge, because the laptop had refreshed on 08-31 against a copy imported on
08-26. The platform's refusal text had said, honestly, that refresh was not
implemented and SPEC 5.3c had not decided whether to refresh, prompt, or fail.

Two shapes were on the table: re-read the laptop's `auth.json` before every
dispatch, or have the platform own the refresh under a login the laptop does
not touch.

## Decision

[CLI API proxy credentials](adr-0040-cli-api-proxy.md) leave OAuth refresh
with the user's proxy. GE uses the proxy client key on save, replacement
and manual refresh to store model IDs and capabilities together. These
operations do not ask the subscription worker to refresh an OAuth token.


1. **The platform refreshes.** `refresh_codex_auth_json` posts the stored
   refresh token to `https://auth.openai.com/oauth/token` under the OAuth client
   the sign-in names (its access token's `client_id`, else its id token's `aud`;
   since 2026-10-23, after Codex moved off the 0.153 id the code had fixed and
   OpenAI answered every refresh 401) and writes the rotated `access_token`, `refresh_token`, `id_token` and
   `last_refresh` back into the same `auth.json` shape the verifier and Harbor
   consume. The vault gets a new secret reference; the superseded material is
   deleted; `expires_at` is read from the new access token's `exp`.
   Since 2026-10-19 each refreshable `(provider, kind)` is a `SubscriptionRefresh`
   row in `SUBSCRIPTION_REFRESH` (`ge_core/credentials/oauth_refresh.py`): its
   refresher, its expiry reader, its preflight lead and whether its token must cover the declared run. Since
   2026-10-29 a row with `covers_run` (codex) is refreshed at launch until the token outlives
   the task's declared agent time plus its lead, so an 8 h agent phase never meets expiry;
   a refreshed codex token itself lasts at least 7 d 18 h (the freshest stored one on 2026-10-29), so a codex run longer than that would still meet expiry. grok's 6 h access token has no refresh in the trial copy, so a grok run past about 5 h will meet an expired token. The lane refuses neither launch (no task declares more than 24 h, and no grok run has failed this way), and both limits are an open question for the principal. The same lead covers a subscription judge: both phases' declared clocks plus overhead for each trial run in turn, counted by `shape.phase_seconds` and `shape.trial_waves` as the Batch run limit counts them, at one trial at a time because admission stamps the trials run at once only after this check.
   The second row is xAI: `refresh_grok_session` form-posts the session's
   single-use refresh token and public `oidc_client_id` to
   `https://auth.x.ai/oauth2/token` and writes the rotated `key`, `refresh_token`
   and `expires_at` back into the `grok login` file (shape probed live 2026-10-18,
   refresh exercised live 2026-10-19).
   A row may also have `take_back` (codex, 2026-12-22): a refinement job's CLI renewed the
   sign-in on another machine, so the platform renews it again with that refresh token and
   saves only the provider's answer
   ([ADR-0092](adr-0092-refinement-job-admission.md), decision 11).
2. **Refresh on use.** Submit rotates due Codex and Grok sign-ins, and job,
   plugin, conversation, model listing and usage launches refresh before use.
   A queued job retains submit's declared run duration in its configuration;
   older jobs without it use the provider's ordinary lead. Launches wait for
   the credential refresh lock, but do not refresh a sign-in held by another
   running native-auth job until that job ends. A creator's own claim does not
   prevent its launch refresh. An expired access token for a refreshable
   sign-in reports `expiring_soon`; a failed refresh of an expired token
   refuses the launch. A provider outage on a token still valid but short for
   the run keeps the existing warning and launch behavior. A provider refusal
   on an unknown expiry is logged and allows submit and ordinary job launch;
   plugin runs refuse a sign-in still due after refresh, and Task QA calls its
   refresher directly. While a refinement job's request has this sign-in renewed
   (decision 1's `take_back`), a launch that would refresh it is told what an
   outage tells it, and does the same: the saved token is spent already. A model
   listing does not start then, even when its token is not due.
   No clock refreshes
   an idle sign-in; one unused long enough may require a new login.
3. **The login is dedicated.** The operator signs the platform in once and
   imports that `auth.json`; the laptop CLI keeps its own session. Two copies
   refreshing one session is the failure this ADR exists to end.
4. **Retries re-resolve.** A run-group retry keeps each role's credential
   while it is runnable and otherwise substitutes the user's current default
   of the same provider and kind (`reresolve_for_retry`), refusing by name
   when none exists. Pinning the exact row made every retry after a
   re-registration fail on the revoked one. Ticket 182's grader-only regrade
   replacement (a `capacity_unavailable` failure in the grader phase) still
   calls `reresolve_for_retry` across every bound role, but keeps only the
   `JUDGE` credential on the replacement -- the agent never runs, so an
   agent-role credential has nothing to authorize.

Preflight stages provider calls before publication and commits successful rotations
in an owned transaction before raising a deferred refusal. A rejected submission
cannot roll back those rotations or commit unrelated caller writes. Only one
preflight per engine may acquire the extra connection; other due submissions
receive a retry-shortly refusal before nested checkout. Non-due credentials
bypass admission, so requests never queue behind refresh while holding pool leases.

A run group launch covers its longest declared run before it writes any job
(`CredentialPreflight.cover`, 2026-11-01). The rotation's `FOR UPDATE` on the credential
row waits on the key-share lock that an earlier job's `job_credentials` row holds in the
launch's own transaction, and the launch waits on the rotation. Before the cover, a longer
task part-way through a 254-task launch refreshed the sign-in mid-fan-out, and Postgres
ended the idle launch at its 10-minute idle-in-transaction timeout. The retry then found
the token fresh, which is why such a launch failed once and worked on the second click.

## Alternatives considered

- **Re-import from the laptop at dispatch.** Works only while the worker runs
  on the operator's machine and breaks the vault-only consumption rule that
  keeps run provenance honest. Rejected.
- **Prompt instead of refresh.** Turns a nightly benchmark into a pager.
  Rejected; the health check still prompts when refresh itself is refused.
- **Fail.** The status quo, and the reason three judged runs were void.

## Consequences

- Refresh and preflight share one code path and one health derivation;
  the settings page, the run path and the CLI keep giving the same answer.
- The token endpoint is a Codex constant recorded from the installed binary,
  and the client id is read from each stored sign-in (`codex_client_id`), as
  Decision 1 says; a Codex release that moves the endpoint turns every refresh
  into a logged refusal, not a silent expiry.
- Other subscription providers join by adding a `SUBSCRIPTION_REFRESH` row;
  `REFRESHABLE` and the preflight read the rows. Codex and Grok are
  refreshable today.
- A shared login stays fatal: the platform needs its own Codex login
  (a `~/.codex-platform` home signed in with the file credential store, as
  CONTRIBUTING.md shows) because the CLI's next refresh
  revokes whichever refresh token it did not mint. Grok is the same: sign the
  vault in with `HOME=~/.cache/grok-vault-login grok login` and upload that
  `~/.grok/auth.json`; grok deletes its own file when a refresh is refused.


## Diagnostic masking retention (2026-09-11)

PR347 copies injected masking inputs into SecretStore before job launch and adds
only opaque job-log references to the existing GC registry. These copies survive
normal rotation, but explicit credential revocation immediately invalidates
associated contexts, including inherited regrade copies. User erasure nulls the
credential association and also invalidates reads. Worker cleanup physically
deletes at most 32 invalidated copies per pass, retaining retry/completion state.
Durable invalidation prevents partial masking or legacy fallback during cleanup. The copies never supply execution or retry
credentials; the original binding and retry authorization rules still apply.
Job deletion releases the references for serialized garbage collection. Missing
or corrupt copies refuse the diagnostic read. This is read-time masking, not
capture-time sanitization of raw artifacts. See the retained-job-log section in
[run submission](../architectures/run-submission.md).

Since 2026-09-29 new runs keep no such copy; ADR-0009's
[diagnostic masking retention](adr-0009-explicit-credential-retry.md#diagnostic-masking-retention-2026-09-11)
records the pattern-based read scrubbing that replaced it and how older copies age out.

## Skill2Env integration (2026-10-01)

The Skill2Env creator rotated native Codex login state. After its VM stopped, the worker read the sealed generation-only Secret Manager channel and updated the admitted credential only if its vault bytes still matched the launch value. A concurrently replaced credential was preserved. The worker then destroyed the channel before validation; refreshed login state never entered task CAS or result manifests. Skill2Env was removed on 2026-11-21 (#2571).
