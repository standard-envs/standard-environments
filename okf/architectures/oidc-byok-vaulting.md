---
type: architecture
title: "Identity and BYOK Credential Vaulting"
description: "Multi-tenant OIDC authentication, Bring-Your-Own-Key (BYOK) credential vaulting, and runtime token isolation architecture."
resource: "packages/ge-core/src/ge_core/models/credential.py"
tags:
  - architecture
  - security
  - oidc
  - byok
  - credentials
  - token-isolation
timestamp: "2026-10-02T13:00:00Z"
status: stable
sources:
  - ".notes/Research/sandbox-providers-and-byok.md"
  - ".notes/planning/138-agy-oauth-transport.md"
  - ".notes/tickets/PROGRESS.md"
  - ".notes/acceptance/p1-118-ticket113/README.md"
  - "web/src/lib/credential-catalog.ts"
verified:
  by: "claude/cli-model-lists"
  at: "2026-10-02T13:00:00Z"
  details: "Earlier: Attestation only (stored CLI lists, readers, 2026-10-02): this layer makes the codex, claude-code and agy catalog rows USER_LISTED (read from user_cli_models), adds the roster version query, the per-sign-in models refresh route and the listing reasons, and moves GE_HARNESS_VERSION_WINDOW's default to 10; test_credentials.py's cache-clear test moves from the claude-code row to the openai row, since CLI rows no longer cache; the vaulting and drop-on-revoke claims are unchanged, read against user_cli_models.py. Earlier: CLI model listing (2026-10-02): the listing paragraph adds the sweep's seeded codex and rotation write-back; read against credentials.py publish_rotated_sign_in and refresh_subscription_credential_if_due and cli_model_listing._list_one; test_credentials green. Earlier: user_cli_models (2026-10-02): replace and revoke drop the credential's stored CLI model lists; read against credentials.py replace_credential_secret, revoke_credential and services/user_cli_models.drop_credential_listings; test_credentials' replace and revoke listing tests red before, green after. Earlier: CLI homes (2026-09-30): Selection and delivery adds that agy's model list reads the caller's Antigravity token into a per-call home under Settings.cli_home_root and codex lists signed out; read against model_catalogs.py and pinned_clis.py, and cli.py's catalog builder call now passing cli_home_root. Earlier: Roster verdict split (2026-09-30): mapped through credential-catalog.ts, whose providerOptionsFromRoster now takes the verdict list; it still reads only credentialProvider and credentialKinds, which verdicts carry, so the provider/kind options this note describes are unchanged; re-read the provider/kind registry paragraphs against the diff. Earlier: Secret GC review (2026-09-30): collect_orphaned_secrets and credentials gc --limit refuse a negative limit, which [:limit] read as all but N; re-read against credentials.py and cli.py; test_a_negative_sweep_limit_is_refused_not_read_as_all_but_n red then green. Earlier: No per-run key copies (2026-09-29): captured redaction values now exist only for runs launched before the change. Secret GC schedule (2026-09-29): orphan sweep keeps settings refs from settings_secret_refs, matches refs by hex across backends, and takes a per-pass limit (credentials.py collect_orphaned_secrets, cli.py credentials gc --limit); test_credentials red then green. Earlier: PR 522 review round 5 (2026-09-28): migrate-store skips material only retired rows name and reports it; the API lifespan closes the secret store; test_cli_credentials_migrate and test_startup red then green. Earlier: PR 522 review round 4 (2026-09-28): every KMS failure other than a missing object raises; encrypt and decrypt verify CRC32C (request and response shapes recorded live against ge-dev-vault, added to the fixture); kms_key format validated; google-crc32c==1.8.0 declared directly (already locked); red then green in test_kms_secret_store. Earlier: PR 522 review round 3 (2026-09-28): KmsSecretStore is an envelope (AES-256-GCM data key wrapped by KMS) so secrets over KMS's 64 KiB limit store; a tampered body raises; cryptography==50.0.0 declared directly (already locked via google-auth); red then green in test_kms_secret_store and test_cli_credentials_migrate. Earlier: Review round (2026-09-28): KMS decrypt maps only INVALID_ARGUMENT to a missing secret; migrate-store's missing check skips revoked, released and purged rows; credentials gc keeps the configured worker key; the local named-object store now deletes an object named exactly by the prefix, as GCS does; each fix red then green in test_kms_secret_store and test_cli_credentials_migrate. Earlier: Main VM layer 1 (2026-09-28): the KMS backend is built (KmsSecretStore, AAD = reference, request/response shapes recorded live against ge-dev-vault) and credentials migrate-store moves the vault between backends with read-back before one reference rewrite; the orphan sweep enumerates the store; re-read against kms_secrets.py, factory.py, ports/secrets.py, local_secrets.py and services/credentials.py; ge-core test_kms_secret_store and API test_cli_credentials_migrate, test_credentials green. Earlier: credential edit: two sentences in Editing in place corrected. Earlier: PR 497 review round 9: the PATCH handler compares the submitted secret's fingerprint with the row before the rollout switch, shape, duplicate and probe checks, so resubmitting the stored secret is a no-op that cannot be refused by them. Re-read against routers/settings.py. Earlier: credential edit round 9: resubmit no-op clause added to the replacement-checks sentence. Earlier: PR 497 review round 6: resolve_for_run follows a moving secret_ref up to _REPLACEMENT_FOLLOWS (3) times, re-gating health each time, so back-to-back edits during a launch resolve the live secret. Re-read against credentials.py. Earlier: credential edit round 6: 'once' corrected to a bounded follow. Earlier: PR 497 review round 5: resolve_for_run recomputes credential_health after following a replaced secret_ref and refuses a non-runnable replacement, so an expired bundle saved mid-launch is refused as it would be for a launch after the edit. Re-read against credentials.py. Earlier: credential edit round 5: health-gate clause added to the reclaim sentence. Earlier: PR 497 review round 4: the PATCH handler commits then deletes the replaced blob (replace_credential_secret returns it, as update_endpoint does); resolve_for_run refreshes the row once when its read blob is gone; ge_worker _captured_redaction_materials returns None only on JobLogRedactionUncertified, so an unreadable capture raises through _credential_provenance into the terminal retry. Re-read against credentials.py, routers/settings.py and ge_worker/service.py. Earlier: credential edit round 4: blob-reclaim and ingest fail-closed sentences replace the leave-for-GC and vault-fallback ones. Earlier: CodeRabbit round on PR 497: the Editing-in-place paragraph now names the admission lock replace_credential_secret takes first (a470f256f), the 120-character label cap on both vault forms (MAX_CREDENTIAL_LABEL_LENGTH in contracts/index.ts), the non-nullable PATCH contract (SkipJsonSchema on UserCredentialUpdate), and that _live_preview_scrubber returns None when load_job_log_redaction_materials raises JobLogRedactionUnavailable while _credential_provenance keeps the vault fallback. Re-read against credentials.py, schemas.py, module.tsx and ge_worker/service.py. Earlier: credential edit round 2: three sentences in 'Editing in place' corrected or added. Earlier: Credential edit: PATCH /settings/credentials/{id} now accepts label and/or secret (UserCredentialUpdate, extra forbidden). A secret replace runs registration's refusals in registration's order, then replace_credential_secret swaps secret_ref, fingerprint, hint and expires_at (re-read from a Codex auth.json, otherwise cleared) under the refresh then registry locks, keeping id, default and history; the old blob is left for collect_orphaned_secrets as a refresh leaves it. The web vault gains an Edit form behind allowEdit (off by default, on in the settings layout). Re-read against credentials.py, routers/settings.py and credential-vault/module.tsx and ge_worker/service.py (scrubbers now add the job capture); services/api credential suites 162 passed, worker suite 852 passed, web modules/data suites 722 passed, ruff, mypy, tsc and eslint clean. Earlier: credential edit: body paragraph 'Editing in place' added under Selection and delivery; nothing else in this note changed. Earlier: PR 473 review follow-up added AGENT_CREDENTIAL_FILES as the single contract for each file-based OAuth credential's harness, blob variable, owner-only filename, path variable, and superseded env names. Local materialization is unchanged, while evaluation projection now recognizes only the matching BYO OAuth route and UUID/secrets/filename path shape; arbitrary contributor paths remain unresolved. Re-read against credential.py, local_runner.py, and evaluation_config.py; make check passed 8286 Python tests and 1799 web tests plus the production build. Earlier: ticket 460 lane: the control-plane-only exception now covers every provider whose keyed rows are all LITELLM_BYOK (gateway_only_credential_providers); DeepSeek keys are stored (migration 460a1b2c3d4e), probed against DeepSeek's /models at registration and refused by env_for. The paragraph saying DeepSeek could not be stored was replaced. Read against credential.py, model_providers.py and credentials.py. Earlier: ticket 460: env_for's CheaperInference-only materialization refusal generalized to a _LITELLM_BYOK_ONLY_PROVIDERS set (CredentialProvider.DEEPSEEK joins it); DeepSeek cannot yet be stored (no credential_provider enum migration). web credential-catalog.ts gained a deepseek PROVIDER_DESCRIPTORS entry (glyph, paste hint) -- the provider listing itself needed no web change. ge-core credential suite and web credential-vault suite green, ruff and mypy clean. Earlier: ticket 430: web credential-catalog.ts gains CREDENTIAL_SOURCE_LABEL for the launch-snapshot billing tier already in CredentialSource; ticket 429: reviewed against this note after a change to a file this concept is also mapped to (user-set max concurrency for subscription-routed run groups); nothing this note documents changed; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. settings vault re-supplies agentRoster to the self-hosted-servers module (348 regression); then as before: Re-attested for CheaperInference user BYOK: API keys are accepted as a vault credential kind but deliberately cannot materialize into Harbor; the API resolves them only into LiteLLM gateway routes. Credential, job, and run-group regressions plus the affected Python gate passed. CLI homes (2026-09-30): Selection and delivery adds that agy's model list reads the caller's Antigravity token into a per-call home under Settings.cli_home_root and codex lists signed out; read against model_catalogs.py and pinned_clis.py, and cli.py's catalog builder call now passing cli_home_root. Earlier: PR 497 CodeRabbit round: corrected two overclaims in Editing in place. A failed post-commit delete is only logged (routers/settings.py) and left for collect_orphaned_secrets; update_user_credential refuses a revoked row only for a secret replacement, and a label-only rename stays allowed as rename_credential always allowed (no revoked check in it on main). Re-read against routers/settings.py and services/credentials.py."
  method: "Attestation only (stored CLI lists, cleanup, 2026-10-02): this layer removes the in-process CLI catalogs, the darwin CLI rows, mise clis and the cli:* capabilities, and bakes each listing CLI's newest release into the control-plane image; cli.py stops passing cli_home_root; vaulting is unchanged."
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/runbooks/workos-auth-foundation.md"
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/research/sandbox-providers-and-byok.md"
depends_on:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
implements:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
supersedes:
  - ".notes/planning/138-agy-oauth-transport.md"
covers:
  - "packages/ge-core/src/ge_core/models/credential.py"
  - "packages/ge-core/src/ge_core/credentials/**/*.py"
  - "packages/ge-core/src/ge_core/credential_channel.py"
  - "packages/ge-core/src/ge_core/adapters/local_secrets.py"
  - "packages/ge-core/src/ge_core/ports/secrets.py"
  - "packages/ge-core/src/ge_core/gcp_batch/credentials.py"
  - "services/api/src/ge_api/services/credential*.py"
  - "services/api/src/ge_api/cli.py"
  - "services/api/tests/test_credentials.py"
  - "services/api/src/ge_api/db/tables/credentials.py"
  - "web/src/modules/credential-vault/manifest.ts"
  - "web/src/modules/credential-vault/module.tsx"
  - "web/src/lib/credential-catalog.ts"
  - "web/src/lib/credential-patterns.mjs"
  - "web/src/app/(app)/settings/credentials-settings-section.tsx"
---

# Identity and BYOK Credential Vaulting

## Implemented boundary (source checked 2026-09-05)

The API uses a provider-independent `Principal` and authorization checks. Identity
backend selection and credential storage are separate concerns; the presence of
OIDC contracts is not proof that a deployment authenticates public users.

The WorkOS foundation now supplies an RS256 identity adapter, database-backed GE
principal mapping and an authenticated current-account endpoint. The browser uses
AuthKit sessions and a fixed-upstream server bridge when OIDC is selected. See the
[foundation runbook](../runbooks/workos-auth-foundation.md) for configuration and the
boundary between local test evidence and still-unverified real WorkOS onboarding.

Credential rows hold owner, provider, kind, health, role/default metadata, and an
opaque secret reference. The `SecretStore` factory implements two backends.
`FILE` uses `LocalFileSecretStore`: owner-only directories (0700), secret files
(0600), atomic replacement, and serialized writes/deletes, a plaintext store
protected by filesystem permissions. `KMS` uses `KmsSecretStore`
(`GE_SECRETS__KMS_KEY`, `GE_SECRETS__VAULT_BUCKET`): each secret is one object
under `secrets/<hex>` in the vault bucket, sealed with AES-256-GCM under a fresh
data key that Cloud KMS wraps (KMS encrypts at most 64 KiB, and a redaction
capture may be 1 MiB). Both layers bind the `kms:<hex>` reference as additional
authenticated data, so an object copied under another name never opens. Batch Secret Manager transport and Cloud Run
deployment secrets are separate integrations.

`ge-ingest credentials migrate-store --from file|kms --to file|kms [--dry-run]`
moves the vault between backends: it copies every secret under the same hex,
reads each back, then rewrites every reference column (and the gateway route's
admitted copy) in one transaction, leaving the source as the rollback. It
refuses only when a live row's material is missing; a revoked credential, a
released route, a purged redaction context or a revoked endpoint had its
material destroyed on purpose, and it never copies material only such a row
names (a delete that failed must not revive a revoked secret). The orphan sweep (`credentials gc`) enumerates
the store, so it works on either, and keeps the refs only settings hold
(`settings_secret_refs`, empty since the Batch worker's key was retired for
impersonation, so that key's vault copy is now swept as an orphan). It matches refs
by their hex, not their backend prefix, so after a migration the file store's
rollback copy survives.
`--limit` (zero or more; a negative one is refused) bounds one pass, since the registry lock it holds blocks launch captures. Only a missing
object is a missing secret: a key wrapped for another reference, a tampered body,
a KMS fault or a response failing Google's CRC32C checks raises, so a masking
path never reads a live secret as absent.

## Selection and delivery

The credential model and channel registry determine supported provider/kind
combinations and role-specific material. Supported paths include API keys and
selected subscription bundles such as Codex auth JSON, Claude OAuth tokens, and
Antigravity auth JSON. Provider support is specific; no universal OAuth path is
implied. The runner removes conflicting inherited credential variables before
applying the selected role's material.
Model listing is the other reader of subscription material: agy's catalog
writes the caller's own Antigravity token into a per-call 0700 home under
`Settings.cli_home_root` and removes it after the call, while codex's list runs
signed out ([harness matrix](harbor-harness-matrix.md), 2026-09-30). Since
2026-10-02 the main VM's listing sweep also seeds codex with the user's own sign-in
(refreshed first when due within an hour) and writes a sign-in the CLI rotated
back to the vault through `publish_rotated_sign_in`, as a new secret version. The listing
holds that credential's refresh lock across the CLI run, so a replace arriving
meanwhile waits for it: at most two 30-second runs (`--version`, then the listing).

CheaperInference API keys are a control-plane-only exception: the vault accepts
the key for live validation and LiteLLM route creation, but the credential model
refuses to materialize it into a Harbor process environment. Harnesses spend
through the job-scoped gateway key instead of receiving the user's provider key.
**460:** the exception covers every provider whose keyed rows are all
`LITELLM_BYOK` (`gateway_only_credential_providers` in `model_providers.py`),
so DeepSeek keys are stored, probed against DeepSeek's `/models` at
registration, and refused by `env_for` exactly as CheaperInference's are.
Migration `460a1b2c3d4e` added the `deepseek` label to `credential_provider`.

API registration, health checks, defaults, revocation, and run selection live in
`services/api/src/ge_api/services/credentials.py`; the settings UI consumes those
contracts. Secrets are resolved for execution rather than returned as ordinary
credential metadata. Agent and verifier roles must remain separately scoped;
see the [two-VM boundary](two-vm-gcp-batch.md) and the
[threat model](security-threat-model.md) for controls and outstanding risks.

**Editing in place.** `PATCH /settings/credentials/{id}` takes `label`, `secret`,
or both. A new secret goes through the checks registration applies: the
kill switch, the scrubber floor, the kind-path and Antigravity refusals, the
duplicate check (excluding the row itself), and the live probe; resubmitting
the stored secret (same fingerprint) skips them as a no-op. A changed one then goes
through `replace_credential_secret`, which swaps `secret_ref`, `fingerprint`,
`hint` and `expires_at` under the admission lock (as revoke takes it), then the
refresh lock, then the registry lock. The
id, default flag and history stay. Replacing the secret, or revoking the row, also drops that
credential's stored CLI model lists (`drop_credential_listings` on `user_cli_models`),
since a different login may see different models. The PATCH handler commits and then deletes
the replaced blob, as the endpoint edit does; a failed delete is logged and left
for the `collect_orphaned_secrets` sweep. A launch whose read raced that delete follows the row in
`resolve_for_run` (up to three replacements) and applies the health gate to each. Provider and kind cannot be
edited. A revoked row refuses a new secret; a label-only rename of it is allowed,
as the rename endpoint always allowed it. The settings Edit button is behind the
vault module's `allowEdit` flag, which the settings layout turns on. Both vault
forms cap the label at the server's 120 characters, and the PATCH contract
publishes `label` and `secret` as optional strings, not nullable ones.
Because an edit can swap the blob mid-run, the worker's live-preview and
terminal scrubbers also include the job's captured redaction values (the
secrets injected at launch) for runs launched before 2026-09-29, so a shapeless
key replaced mid-run is still masked; later runs keep no copy and mask the
current blob plus token patterns. If a recorded capture cannot be read, the live preview is skipped
and terminal ingest raises into its retry rather than scrub for the current
key alone; a revoked or purged capture still falls back to the vault.

## Refresh and known limits

[ADR-0008](../adrs/adr-0008-platform-owned-subscription-refresh.md) records the
platform-owned Codex refresh decision, preflight and sweep triggers, and dedicated
login requirement. Refresh transaction rollback and concurrent secret collection
remain explicit follow-up work in private Ticket 174; an accepted ADR does not
prove those races are resolved.

The [platform gateway](platform-gateway.md) supplies per-job virtual keys.
Job-scoped usage cannot always identify which trial or phase made a request;
[outcome classification](run-outcome-classification.md) records the conservative
behavior, with attribution policy retained in private Ticket 177.

## Deployment and proof

This reconciliation inspected factory, store, credential model, and service
source. It did not register credentials, execute a refresh, or validate a deployed
identity service. Real WorkOS deployment remains separate work; the KMS store's
request and response shapes were recorded live against `ge-dev-vault` on 2026-09-28;
[control-plane architecture](gcp-control-plane.md) tracks hosting evidence.
