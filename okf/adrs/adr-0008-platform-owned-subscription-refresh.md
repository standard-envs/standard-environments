---
type: adr
title: "ADR-0008: Subscription Tokens in the Vault Are Refreshed by the Platform"
description: "Architectural Decision Record: an imported OAuth subscription credential (Codex auth.json) is rotated by the platform against the provider's token endpoint, on a worker sweep and as a submit preflight, under a login the operator's own CLI never shares; retries re-resolve a revoked credential to the user's current one."
resource: "services/api/src/ge_api/services/credentials.py"
tags:
  - adr
  - credentials
  - oauth
  - codex
  - refresh
  - retry
  - spec-5.3c
timestamp: "2026-09-11T17:38:18Z"
status: stable
sources:
  - "packages/ge-core/src/ge_core/credentials/oauth_refresh.py"
  - "services/api/src/ge_api/services/credentials.py"
  - "services/api/src/ge_api/services/run_group_retries.py"
  - "services/worker/src/ge_worker/service.py"
  - ".notes/tickets/functional/done/166-run-group-outcome-truth-and-drilldown.md"
verified:
  by: "controller"
  at: "2026-09-11T17:38:18Z"
  method: "PR345 round 1: docker submit refuses unresolved/ambiguous registry images, stages on_demand approved bases, single-job route freezes too; staging classifies timeouts/missing binary as LocalImageUnavailable and requires linux/amd64 (staging 15, local_runner 2, preflight 28, run_groups 135, worker regrade 1 tests green); then as before: Re-attested after the Docker lane learned to freeze and stage central-registry images; then as before: Re-attested after 233c-2a build-on-demand: runner_image_builds table, executor registry, worker poller, readiness rebuild note; then as before: 229d follow-on: deployment-wide AWS RUNNING cap (AwsBatchSettings.max_running_jobs, test_aws_running_jobs_are_capped_deployment_wide), slot ceiling evaluated before matrix expansion (test_aws_ceiling_refuses_before_resolving_sandboxes_or_expanding_the_matrix), disk reservation from recorded image bytes, lanesUnknown gates Run, accepts_drafts lane registry column hides draft-refusing lanes; touched governed sources re-verified by their focused suites (330 passed) and web vitest (82 passed); then as before: PR 262 round six: credentials.py touched only to make credential_requirements_for_agents public (rename); refresh behaviour unchanged; then as before: automated-schema-check plus the ticket-166 refresh, sweep, preflight and retry tests; re-attested after ticket 170 added read-only candidate-credential listing helpers, which touch no refresh, sweep, preflight, or retry path; re-attested again for ticket 182's grader-only regrade replacement, which narrows the replacement's credential set to JUDGE without changing reresolve_for_retry itself"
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

1. **The platform refreshes.** `refresh_codex_auth_json` posts the stored
   refresh token to `https://auth.openai.com/oauth/token` with the Codex CLI's
   public client id (`app_69a1d78e929881919bba0dbda1f6436d`, Codex 0.153) and
   writes the rotated `access_token`, `refresh_token`, `id_token` and
   `last_refresh` back into the same `auth.json` shape the verifier and Harbor
   consume. The vault gets a new secret reference; the superseded material is
   deleted; `expires_at` is read from the new access token's `exp`.
2. **Two triggers.** The worker sweeps every non-revoked
   `openai/oauth_subscription` credential once per reconcile pass and rotates
   any whose expiry is within `GE_WORKER_CREDENTIAL_REFRESH_LEAD_SECONDS`
   (default six hours) or unknown. Submit runs a preflight on the credentials
   the request names and rotates any expiring within one hour, so a run never
   launches on a token that dies mid-grade. A refusal from the provider is
   logged as "re-login required" and left to the ordinary health check to
   refuse the run by name; the platform never guesses.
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

## Alternatives considered

- **Re-import from the laptop at dispatch.** Works only while the worker runs
  on the operator's machine and breaks the vault-only consumption rule that
  keeps run provenance honest. Rejected.
- **Prompt instead of refresh.** Turns a nightly benchmark into a pager.
  Rejected; the health check still prompts when refresh itself is refused.
- **Fail.** The status quo, and the reason three judged runs were void.

## Consequences

- Refresh, sweep and preflight share one code path and one health derivation;
  the settings page, the run path and the CLI keep giving the same answer.
- The token endpoint and client id are Codex constants recorded from the
  installed binary; a Codex release that changes them turns every refresh
  into a logged refusal, not a silent expiry.
- Other subscription providers join by adding a `(provider, kind)` row to
  `REFRESHABLE` and a refresher; today only Codex is refreshable.
- The sweep is rate-limited by construction: a credential without a recorded
  expiry is read from its stored token first, the worker sweeps once per
  reconcile interval, and a provider refusal silences the sweep for six
  hours. The first version lacked all three and hit the token endpoint every
  two seconds for one revoked credential.
- A shared login stays fatal: the platform needs its own Codex login
  (`CODEX_HOME=~/.codex-platform codex login`) because the CLI's next refresh
  revokes whichever refresh token it did not mint.
