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
timestamp: "2026-12-14T02:19:48Z"
status: stable
sources:
  - "packages/ge-core/src/ge_core/adapters/_vault_auth.py"
  - "web/src/lib/credential-catalog.ts"
verified:
  by: "claude/hf-compute-credential"
  at: "2026-10-07T15:30:18Z"
  details: "Compute credential review fixes (2026-10-07): the Compute credentials section now says a compute credential is left out of the spendless fallback, refused when named for the agent or judge on every submission route, and may be made the default of its path. Earlier: Compute credentials (2026-10-07): new section; COMPUTE_PROVIDERS adds huggingface as the first compute provider, env_for refuses every compute pair, registration and replacement check the token against the row's identity_url, and credential-options lists it with delivery compute. Earlier: Compaction switch (2026-10-07): attested only, no text changed. Earlier: Own-key routes (2026-10-05): attestation only; test_credentials.py's three own-key route fixtures now carry the canonical model and the login's entry name as production writes them, and credentials.py lists gateway_login_models.credential_secret_ref as a copied secret reference for store migration; no vaulting claim moves. Earlier: OKF sweep (2026-10-02): The implemented-boundary section and the deployment paragraph now say the main VM runs OIDC identity and the KMS vault; the stale 2026-09-05 date is dropped from the heading. Review fix (2026-10-03, round 4): the two main-VM sentences cite the environment template, not the running VM."
  method: "Compute credential review fixes (2026-10-07): read that section against _starts_machines, _assert_live, assert_usable_for_run, set_default_credential and candidate_credentials_for_agent in services/credentials.py and _named_judge_credential in services/jobs.py; six tests failed before those changes and pass after. Other sections were not re-read. Earlier: Compute credentials (2026-10-07): read the new section against models/compute_providers.py, env_for and usable_kinds_for in models/credential.py, _compute_identity_probes in credentials/live_probe.py, validate_credential_material and the credential-options route; ran test_compute_providers.py and the huggingface tests in test_credentials.py. The other sections were not re-read. Earlier: Compaction switch (2026-10-07): searched this note for the mapped files this change touched (credential_channel.py, local_runner.py, client.ts, hooks.ts and the touched test files) and for compaction, channel kwargs and intent-digest wording; it states nothing the change alters; the body was not re-read. Earlier: Own-key routes (2026-10-05): attestation only; read the vault, reference and migration passages against _SECRET_REFERENCE_COLUMNS, _SECRET_REFERENCE_COPIES and migrate_secret_store; the body names no copied-reference column list, and the key itself still lives only in the SecretStore and at the gateway. Earlier: OKF sweep (2026-10-02): Read the implemented-boundary and deployment-and-proof passages against infra/main-vm/env.example and the SecretStore factory in packages/ge-core/src/ge_core/adapters/factory.py. Review fix (2026-10-03, round 4): read them against infra/main-vm/env.example; the deployed deploy.env secret was not read. Earlier: Attestation only (stored CLI lists, cleanup, 2026-10-02): this layer removes the in-process CLI catalogs, the darwin CLI rows, mise clis and the cli:* capabilities, and bakes each listing CLI's newest release into the control-plane image; cli.py stops passing cli_home_root; vaulting is unchanged."
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/runbooks/workos-auth-foundation.md"
  - "okf/architectures/harbor-harness-matrix.md"
depends_on:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
implements:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
supersedes: []
covers:
  - "packages/ge-core/src/ge_core/models/credential.py"
  - "packages/ge-core/src/ge_core/models/compute_providers.py"
  - "packages/ge-core/src/ge_core/models/service_providers.py"
  - "packages/ge-core/src/ge_core/credentials/**/*.py"
  - "packages/ge-cli-core/src/ge_cli_core/credential_channel.py"
  - "packages/ge-core/src/ge_core/adapters/local_secrets.py"
  - "packages/ge-core/src/ge_core/ports/secrets.py"
  - "packages/ge-core/src/ge_core/gcp_batch/credentials.py"
  - "services/api/src/ge_api/services/credential*.py"
  - "services/api/tests/credential_vault_support.py"
  - "services/api/tests/test_credential_candidate_claims.py"
  - "services/api/tests/test_credential_refresh_decisions.py"
  - "services/api/src/ge_api/cli.py"
  - "services/api/src/ge_api/db/tables/credentials.py"
  - "web/src/modules/credential-vault/manifest.ts"
  - "web/src/modules/credential-vault/module.tsx"
  - "web/src/modules/credential-vault/balance-field.tsx"
  - "web/src/lib/credential-catalog.ts"
  - "web/src/lib/credential-patterns.mjs"
  - "web/src/app/(app)/settings/credentials-settings-section.tsx"
---

# Identity and BYOK Credential Vaulting

## Implemented boundary

The API uses a provider-independent `Principal` and authorization checks. Identity
backend selection and credential storage are separate concerns; the presence of
OIDC contracts is not proof that a deployment authenticates public users.

The WorkOS foundation supplies database-backed GE principal mapping and an authenticated
current-account endpoint. The RS256 token check, the AuthKit sessions and the browser's
server bridge under OIDC come from a build that signs people in (STA-1061). See the
[foundation runbook](../runbooks/workos-auth-foundation.md) for configuration and the
boundary between local test evidence and still-unverified real WorkOS onboarding.
The main VM's environment template, `infra/main-vm/env.example`, sets
`GE_IDENTITY__BACKEND=oidc` with the WorkOS client and issuer, and
`GE_SECRETS__BACKEND=kms`; this note did not read the deployed secret.

Credential rows hold owner, provider, kind, health, role/default metadata, and an
opaque secret reference. An owner has at most one live default per provider, whatever
its kind (`uq_user_credentials_live_default`): `set_default_credential` takes the mark
from the owner's other sign-ins, keys and proxies of that provider. The `SecretStore` factory implements two backends.
`FILE` uses `LocalFileSecretStore`: owner-only directories (0700), secret files
(0600), atomic replacement, and serialized writes/deletes, a plaintext store
protected by filesystem permissions. `KMS` uses `KmsSecretStore`
(`GE_SECRETS__KMS_KEY`, `GE_SECRETS__VAULT_BUCKET`): each secret is one object
under `secrets/<hex>` in the vault bucket, sealed with AES-256-GCM under a fresh
data key that Cloud KMS wraps (KMS encrypts at most 64 KiB, and a redaction
capture may be 1 MiB). Both layers bind the `kms:<hex>` reference as additional
authenticated data, so an object copied under another name never opens. Batch Secret Manager transport and Cloud Run
deployment secrets are separate integrations.

On Compute Engine, the vault's GCS and KMS HTTP sessions each have their own
credential. Requests sharing a cold or stale credential wait for one metadata
refresh, then send their HTTP requests in parallel. A 401 triggers the SDK's
refresh and retry. Requests rejected with the same token can reuse a successful
replacement. A refresh failure propagates, and the next preparation retries
before it can send another request with that credential.

`ge-ingest credentials migrate-store --from file|kms --to file|kms [--dry-run]`
moves the vault between backends: it copies every secret under the same hex,
reads each back, then rewrites every reference column (and the gateway route's
admitted copy) in one transaction, leaving the source as the rollback. It
refuses only when a live row's material is missing; a revoked credential, a
released route, a purged redaction context or a revoked endpoint had its
material destroyed on purpose, and it never copies material only such a row
names (a delete that failed must not revive a revoked secret). The orphan sweep (`credentials gc`) enumerates
the store, so it works on either. It tries every orphan, and when the store
refuses one it names that ref and exits 1. It keeps the refs only settings hold
(`settings_secret_refs`, empty since the Batch worker's key was retired for
impersonation, so that key's vault copy is now swept as an orphan). It matches refs
by their hex, not their backend prefix, so after a migration the file store's
rollback copy survives. Since 2026-12-07 (STA-576) the gateway cleanup runs the same check on a
secret a commit gave up, and a control worker outside a local environment runs it on the whole
vault at its start; no weekly sweep runs
([temporal-orchestration.md](temporal-orchestration.md), Gateway cleanup). A blob that only a revoked, released, purged or revoked-endpoint
row names is swept too (2026-11-21): the row's marker records that its material was
destroyed on purpose, and a revoke whose delete failed after its commit leaves exactly
that blob. A plugin run's released route is the exception and is kept
(`_SECRET_OWNER_REVIVABLE`): a resumed conversation rewrites its key at the same ref
and clears `released_at` only at its later commit, so a sweep in between would read the
row as retired and reap the new key.
`--limit` (zero or more; a negative one is refused) bounds one run's deletes; the registry lock, which blocks credentialed launch captures, is released before the first one. Only a missing
object is a missing secret: a key wrapped for another reference, a tampered body,
a KMS fault or a response failing Google's CRC32C checks raises, so a masking
path never reads a live secret as absent.

## CLI API proxy (STA-852)

Revision `a17ce025b84d` adds the nullable JSONB column
`user_credentials.proxy_capabilities` for model metadata. The current API
can keep writing just the model IDs. The migration leaves existing listings,
vault references and plugin routing flags unchanged.

The `api_proxy` kind pairs a provider with an HTTPS base and a vault key.
Save validates the destination and lists its models with the submitted key.
Changing the URL or network requires entering the client key again. A manual refresh reads
the stored secret and discards its result if a replacement or revoke wins.
The credential row holds the URL, model IDs, listing time, capabilities and optional tailnet ID.
Proxy discovery sends the pinned Codex version and saves only public model fields.
Refresh models replaces older mixed lists with models for the saved provider.
The API pairs visible slugs with the plain list's `owned_by` field when
needed. Older ID-only snapshots use the provider's family prefixes until
refresh. Check usage cannot read proxy quotas.
Only the URL and tailnet ID join the owner's Zero metadata. A composite foreign key
binds the link to an owner. Settings lists the owner's active network names and IDs, and
the day each key was saved (unknown for one saved before 2026-12-23).
Both create and replace check the submitted network name (120 characters)
and auth key (4,096 characters) before whitespace cleanup, locking or vault
writes. These limits apply only to the Tailscale form.
Replacing an auth key preserves the link. Removal requires unlinking or revoking
the live proxies first, and removing or changing each workflow's database connection
that uses the key (STA-1431); the refusal names those workflows. The secret registry
protects active network key references. It also holds each saved database's password
(`workflow_databases.secret_ref`); that table has no retired marker, because giving up a
connection deletes its row.
A listing retains the first 512 matching IDs within 500 characters including
the protocol prefix. The CLI reads its role's address and client key through
`proxy_material`. Private addresses use the [Tailscale path](platform-gateway.md).
The provider's OAuth tokens stay with the proxy. The private role payload
carries the endpoint in `CredentialMaterial.proxy_url` so the runner can
assign network access to the agent and verifier separately. In a mixed job,
`proxy_key_env` identifies the key already in that private payload. The
supervisor receives each CLI's own variables through its private role file.

## Selection and delivery

The credential model and channel registry determine supported provider/kind
combinations and role-specific material. Supported paths include API keys and
selected subscription bundles such as Codex auth JSON, Claude OAuth tokens,
Antigravity auth JSON and, since 2026-10-19, an xAI `grok login` session
(`~/.grok/auth.json`, provider `xai`). Registration refuses a grok session without
a refresh token; `env_for` hands grok-build a copy with `refresh_token` removed, so
only the platform rotates it, and the runner writes it as `GROK_AUTH_JSON_PATH`.
A Meta API key (provider `meta`, kind `api_key`, since 2026-11-20) or, since
2026-11-21, a `muse login` sign-in (kind `oauth_subscription`, the auth.json a Linux
sign-in writes to `~/.config/muse/auth.json`) drives muse-code. `env_for` hands a key
as `META_API_KEY` and a sign-in as `MUSE_AUTH_JSON`, which the runner writes owner-only
and names in `MUSE_AUTH_JSON_PATH` (`AGENT_CREDENTIAL_FILES`). Each kind unsets the
other's variables and `MUSE_CODE_BASE_URL`, so the CLI runs against its native endpoint
and no base-URL override is offered. Registration refuses a sign-in whose
`providers.meta` has no `mechanism` of `oauth` or no `access_token`
(`reject_wrong_muse_login`). It does not require `providers.meta.api_key`. Since
2026-11-28 a sign-in lists its models with that key, so a file without one saves but
its model list reads `credential_unusable` until the file is replaced
([muse-code-harness.md](muse-code-harness.md)). Registration stores the file's Unix-seconds `expires_at` as the
row's expiry (`SIGN_IN_EXPIRY`), over a stated one (see the refresh passage below); a
file without one keeps the stated expiry, or none. The platform cannot refresh it, so
once that passes
the row's health is expired and a run on it is refused by name. With a key and a
sign-in both saved and neither the default, auto-selection refuses as ambiguous. The
web catalog labels it "Meta" on saved rows and in the edit form, and gives it an auth.json
upload field and an API-key paste field with a "Meta dashboard API key" hint. The add form's
dropdown already read "Meta", from the API's `credential_options`. Before 2026-11-21
saved rows and the edit form showed the lower-case id and the hint was the generic
"Paste the credential". A web test checks the client's known-provider list and
descriptor table against the API's `CredentialProvider` enum, except `self_hosted`,
which is never a vault row. Since
2026-10-27 an in-app plugin run and a Task QA session hand their CLI the same value a trial
gets (`credential.agent_secret`), so a grok plugin run holds that copy too.
Provider support is specific; no universal OAuth path is implied. The runner
removes conflicting inherited credential variables before applying the selected
role's material.
Model listing is the other reader of subscription material: agy's catalog
writes the caller's own Antigravity token into a per-call 0700 home under
`Settings.cli_home_root` and removes it after the call, while codex's list runs
signed out ([harness matrix](harbor-harness-matrix.md), 2026-09-30). Since
2026-10-02 the main VM's listing sweep also seeds codex with the user's own sign-in
(refreshed first when due within an hour) and writes a sign-in the CLI rotated
back to the vault through `publish_rotated_sign_in`, as a new secret version. The listing
holds that credential's refresh lock across the CLI run, so a replace arriving
meanwhile waits for it: at most two 30-second runs (`--version`, then the listing).
Claude and Grok list without a CLI: their `models_api` listing rows call the
provider's model endpoint with the stored sign-in (Grok: the chat proxy's
`/v1/models` with the session's access token).

CheaperInference API keys are a control-plane-only exception: the vault accepts
the key for live validation and LiteLLM route creation, but the credential model
refuses to materialize it into a Harbor process environment. Harnesses spend
through the job-scoped gateway key instead of receiving the user's provider key.
**460:** the exception covers every provider whose keyed rows are all
`LITELLM_BYOK` (`gateway_only_credential_providers` in `model_providers.py`),
so DeepSeek keys are stored, probed against DeepSeek's `/models` at
registration, and refused by `env_for` exactly as CheaperInference's are.
Migration `460a1b2c3d4e` added the `deepseek` label to `credential_provider`.
Gradiated keys (STA-1082, migration `1082a1b2c3d4`) follow the same path, probed
against `https://api.gradiated.com/v1/models`.
A judge on any saved API key takes the same path. The key stays on the gateway and the
grader holds a job-scoped virtual key (Own-key judges in [platform gateway](platform-gateway.md)).

API registration, health checks, defaults, revocation, and run selection live in
`services/api/src/ge_api/services/credentials.py`; the settings UI consumes those
contracts. Secrets are resolved for execution rather than returned as ordinary
credential metadata. Agent and verifier roles must remain separately scoped;
see the [two-VM boundary](two-vm-gcp-batch.md) and the
[threat model](security-threat-model.md) for controls and outstanding risks.

Saving a secret, new or edited, first removes the whitespace a paste adds
(`without_stray_whitespace` in `ge_cli_core/scrubber.py`): all of it from a single token, only
the ends of a JSON sign-in blob. Every way in uses it: the credential and self-hosted
endpoint request schemas through `CredentialSecret` in `schemas.py`, and the CLI import
through `discover()`, ahead of its dedupe fingerprint. A line break left in a key reaches
the provider's auth header and the call fails. A row saved before 2026-11-08 keeps its
stored value until its secret is edited.

**Editing in place.** `PATCH /settings/credentials/{id}` takes `label`, `secret`,
or both. A new secret goes through the checks registration applies: the
kill switch, the scrubber floor, the kind-path and Antigravity refusals, the
duplicate check (excluding the row itself), and the live probe; resubmitting
the stored secret (same fingerprint) skips them as a no-op. A changed one then goes
through `replace_credential_secret`, which swaps `secret_ref`, `fingerprint`,
`hint` and `expires_at` under the admission lock (as revoke takes it), then the
refresh lock, then the registry lock. The
id, default flag and history stay. `DELETE /settings/credentials/{id}` commits the revoke
first (`revoke_credential` no longer deletes the blob), then deletes the blob. If that fails it logs
`secret cleanup pending` and asks the gateway cleanup, which retries the delete. A second `DELETE`
on the revoked row also removes the blob. Replacing the secret, or revoking the row, also takes that
credential out of its model-list groups (`forget_sign_in` on `user_cli_models`,
[ADR-0012](../adrs/adr-0012-user-model-lists-on-main-vm.md)), and revoking a kind's last live
sign-in drops that group's lists. A direct-provider API key has its own entry, which
revoking that key removes without removing another key's entry. A replaced secret, like a
new credential, then queues a
listing of each group it joins, tried with it first, since a different login may be refused
or see other models (2026-11-17), except for a gateway-only key (`cheaperinference`,
`deepseek`), whose mandatory registration or replacement catalog check stores its `*`
key's own list directly instead of queueing a second listing (2026-11-19, per-key
since T14b). If that mandatory check cannot return a usable list, the save is refused
before the secret is replaced, so the old key and its list remain. A replaced direct key keeps its old list until the new key lists, is
refused or returns no supported models; a provider timeout, rate limit, outage or
oversized response keeps it.
The PATCH handler commits and then deletes
the replaced blob, as the endpoint edit does; a failed delete is logged and left
for the gateway cleanup. A sign-in's refresh leaves the replaced blob to the gateway cleanup. A launch whose read raced that delete follows the row in
`resolve_for_run` (up to three replacements) and applies the health gate to each. Since 2026-12-07 (STA-576) the other readers follow it too: a plugin run's or a conversation's launch claims the credential again (`claimed_secret`), and an external plugin order, a CLI model listing, a sign-in's usage check and the log maskers read the row again (`read_current_secret`). Since 2026-12-09 the log maskers read a credential list's refs together and read each missing one's row again one at a time (`current_secrets`). A launch stamps the row's
`last_used_at` at most once per five minutes (`LAST_USED_WINDOW`): it writes only when the stored time is missing or older.
A stamp whose committed time is recent asks for no row lock of its own, and one whose committed time is due can wait behind a launch holding the row; a gateway launch (`resolve_gateway_api_key`) still holds the row `FOR UPDATE` for its whole transaction. The plugin-run and conversation launches, which read the vault after their stamp, first take the credential's admission scope shared, refuse a credential that is no longer usable and read back its current `secret_ref` (`claim_credential_use`), so a revoke or edit in flight commits before they read and they read the replaced blob, not the one they captured earlier. If that replacement is a refreshable sign-in due inside the launch's `preflight_lead`, the claim refuses it (`CredentialUnusable`, "start it again") and the next attempt refreshes it (a plugin run in the batch before its first transaction, a conversation in its first transaction); the claim takes no lock beyond the shared admission scope and calls no provider. Provider and kind cannot be
edited. A revoked row refuses a new secret; a label-only rename of it is allowed,
as the rename endpoint always allowed it. The settings Edit button is behind the
vault module's `allowEdit` flag, which the settings layout turns on. Since 2026-11-17 a
live row carries **Refresh models**, including a billing-only key; only keys with
a listable CLI or direct API group queue a listing. The button calls
`POST /settings/credentials/{id}/models/refresh` and shows the CLIs it queued, "No stored
list to refresh." in warning color when it queued none, or the refusal in error color,
and nothing when the module's host no-ops the write. An empty queue also re-reads
credentials so a row revoked elsewhere updates; a revoked row hides both statuses. Vault
action buttons keep visible border and fill styling. Both vault
forms cap the label at the server's 120 characters, and the PATCH contract
publishes `label` and `secret` as optional strings, not nullable ones.

**Credential display health (STA-215).** Registration, rename, secret replacement,
refresh, CLI expiry backfill, explicit revoke and probe refusal store display
health, the reason when a credential cannot run, and its next actual state change.
The control worker waits for the earliest indexed deadline or a committed change
and repairs due rows on startup and reconnect. At startup it also reconciles
affected rows with the current support and refresh registries. An older writer can
change a health input without updating the display generation. In that case
the database clears the stale answer, sets its deadline to now and notifies the
worker at commit. The worker locks each due row and checks its latest metadata
before writing. A valid dated credential starts warning 24 hours before expiry.
An expired refreshable sign-in still shows expiring soon and remains eligible
for launch-time refresh. Revoked credentials stay revoked. Deadline writes use
only metadata. Settings REST, launch and retry still evaluate health from current
metadata.

**Vault reads over Zero (STA-223).** The owner sees live credential metadata and
stored health in Settings, Plugins and the run launchers. Each query uses the
verified viewer, including for operators. The Zero publication keeps fingerprints,
secret references, display generations and usage versions off the replica. The
deployment options and safe display facts come from the same settings and
registry as REST. A disconnected browser or one that cannot parse a replica
response falls back to REST. When an older writer leaves health pending, the
page waits for the repair up to the Zero deadline before falling back. Settings
Credentials waits for requested options and saved usage on its initial load,
including when REST answers after fallback, and for its lazy credential module to draw before
its `page_load` mark. A ready empty list completes the read.
Build-time panels registered in `EXTRA_CREDENTIAL_PANELS` (`credentials-extensions.tsx`,
validated for unique ids by `composeCredentialPanels` in `credentials-panels.ts`)
render each panel's `Body` component below the core card, outside the vault
loading/error branch and `page_load` mark, leaving empty markup unchanged when none are
visible. Panels are filtered by `sectionVisibleTo` against viewer capabilities using
`SettingsAudience` (`all`, `write`, `admin`, `owner`).

**Saved key names (2026-11-09).** A saved key's `label` is its address on the gateway
(`/k/<name>`, `platform-gateway.md`), so `POST` and `PATCH` refuse anything but lowercase letters,
digits and underscores (422), and a name another of that person's live rows holds (409, partial
unique index `uq_user_credentials_live_label`). Two people can use one name, and a revoked row's name
is free again. A blank name takes the provider's display name, numbered when taken, and
`credential import` names its rows the same way. A revoked row keeps the name it had. Both vault forms
check the format before sending.

**Gateway lines and their guide button (2026-11-14, #1795).** A live row whose provider has a gateway
route shows its `export` lines under "call models on this key with an SE key", and under them a
button, "How to call models", that opens the API keys guide at its Call models section. The module asks
its host through the `ui.openGuide` action (`web/src/modules/types.ts`) and the settings host opens the
reader with `docs.select`, so the page is not reloaded. REST and Zero omit the
gateway environment lines when the configured URL has an invalid explicit port. The guide
covers the address, header, model and level, one `curl` per protocol, and each refusal.

Because an edit can swap the blob mid-run, the worker's live-preview and
terminal scrubbers also include the job's captured redaction values (the
secrets injected at launch) for runs launched before 2026-09-29, so a shapeless
key replaced mid-run is still masked; later runs keep no copy and mask the
current blob plus token patterns. If a recorded capture cannot be read, the live preview is skipped
and terminal ingest raises into its retry rather than scrub for the current
key alone; a revoked or purged capture still falls back to the vault.

## Compute credentials

A compute credential starts a run's machines on the user's own account. It is
stored in the same vault and table as a model credential, under a provider
declared in `COMPUTE_PROVIDERS` (`models/compute_providers.py`); the first row is
`huggingface`, which accepts an access token as kind `api_key`. A second machine
provider is another row.

It is never delivered to an agent or judge: `env_for` raises
`CredentialNotMaterialisable` for every compute provider and kind, the same
refusal a gateway-only key gets, and `usable_kinds_for` reads the kinds from the
row. Role selection matches a credential to a harness's provider, and no harness
names a compute provider. Two paths do not match by provider, and both exclude
compute credentials (`_starts_machines` in `services/credentials.py`): the
fallback that gives an agent that spends nothing (`nop`, `oracle`) the user's
single credential, and a credential named by id for the agent or the judge, which
`assert_usable_for_run` refuses with "is a compute credential" on every
submission route (exact targets and gateway routes included, through
`_named_judge_credential` in `services/jobs.py`). In the judge role it also
refuses a credential no judge row takes (`serves_judge`) with "cannot judge this
run": Cursor, Meta and xAI always, Google beside a named judge selector only.
Making one the default is allowed: that route checks ownership and
health only.

The token is checked when it is saved and when its secret is replaced. The live
probe registry builds one bearer read per row from its `identity_url`
(`https://huggingface.co/api/whoami-v2`). A 401 or 403 refuses the save with
422 and "Hugging Face rejected this token", and nothing is stored; any other
non-2xx answer or a network fault is 503 "validation is temporarily
unavailable". The check proves identity only: the recorded token that started
Jobs lists no Jobs permission in that response, so whether a token may start
one is not read from it. A kind the row does not list is refused with 422 before any
request leaves. `GET /settings/credential-options` lists compute providers with
`delivery: "compute"`, which is how the Settings vault offers them; for that
delivery the add form says the secret is used to start a run's machines on the
user's own account, not that it is injected into runs, and the vault's funding
notice adds that a compute credential is billed by its own provider.

No lane uses this credential yet, revoking it cancels no machines, and there is
no on-demand re-check of a stored token.

## Service credentials (STA-1644)

A service credential authenticates an external service and never runs models,
starts machines, acts as a default, or enters a job environment. It lives in
`user_credentials` under a provider declared in `SERVICE_PROVIDERS`
(`models/service_providers.py`), with `delivery: "service"` in
`GET /settings/credential-options` (`build_credential_options`). The first row
is `linear` (`CredentialProvider.LINEAR`, migration `e7c4b2a9d108`), accepting
`api_key` only.

`env_for` raises `CredentialNotMaterialisable` for every kind on a service
provider, and `reject_kind_without_a_path` refuses kinds outside the row before
registration and before `discover_proxy` in `_validate_registration_material`.
Save and secret replacement reject secrets with non-ASCII, whitespace, or control
characters before sending HTTP (`require_header_safe_secret`, HTTP 422), then
probe `https://api.linear.app/graphql` with a read-only
`query ViewerIdentity { viewer { id } }` POST, raw `Authorization` header, and
`follow_redirects=False` (`_graphql_viewer_probe` in `live_probe.py`). Confirmed
HTTP 401 or 403 returns `ProbeVerdict.REJECTED` (HTTP 422,
`"Linear rejected this API key"`). Any other non-2xx status
(including 3xx redirects and 429), invalid JSON, non-object JSON, non-empty
GraphQL `errors` (including partial errors alongside `data`), missing or blank
`data.viewer.id`, or network error returns `ProbeVerdict.UNAVAILABLE`
(HTTP 503, `"Linear validation is temporarily unavailable"`) without echoing
provider response bodies.

Model picks, defaults and job environments exclude service credentials: `assert_usable_for_run`, `select_credentials_for_job`,
`candidate_credentials_for_agent`, and `rerun_credential` skip or refuse them;
`set_default_credential` raises `CredentialUnusable` (HTTP 409); `login_parts`
returns `()` and `resolve_start_env` refuses them with `TaskSecretMissing`;
`plugin_runs._check_route` refuses them even when `agent is None` and
`picks_through_gateway` returns `False` while preserving existing compute and
model behavior for `agent is None`. `UNSUPPORTED_USAGE` marks `(linear, api_key)`
unsupported with no HTTP call. On the web, `CredentialVault` hides
`Make default` and shows service-specific help copy, and `TeamSeatPicker`
excludes service, compute, task, and admin credentials, falling back to
`PROVIDER_DESCRIPTORS` delivery metadata when deployment options are missing or
stale. No guessed Linear token prefix regex is added to
`sensitive-key-policy.json`; saved keys are scrubbed by exact value through
`live_secrets` / `current_secrets`.

Workflow refinement stores its optional Linear key choice as a vault UUID in
`user_plugin_credentials`. Settings checks the caller owns a usable key for
the manifest's service. Replacing vault material keeps the UUID. Choosing
**None** removes the selection row. [ADR-0103](../adrs/adr-0103-plugin-service-credential-choices.md)
covers the card's access and unavailable state.

When the initial plan supplies Linear references, [admission](../adrs/adr-0092-refinement-job-admission.md)
copies the selected credential UUID and vault version to the round if the key belongs
to the owner, matches the Linear provider and kind, and has runnable health.
Changing or removing the key leaves that pair intact. The version is for comparison
only. Vault migration rewrites its prefix through `_SECRET_REFERENCE_COPIES`. The
copy neither keeps key material alive nor supplies a key to a job.

For a [scoped issue request](../adrs/adr-0092-refinement-job-admission.md), the app
matches the live choice against both values. It calls `SecretStore.get` on the
matching credential's reference and never follows a replacement. It sends the raw
key in the Authorization header to the registry's Linear GraphQL endpoint with
redirects disabled. The app scrubs returned issue text with the key and returns
fixed errors for provider failures.

## Task secrets (2026-10-29)

The saved Hugging Face token also serves tasks. `TASK_SECRETS` (`models/task_secrets.py`)
maps a provider to the host variables a task reads it as; the first row is
`huggingface` to `HF_TOKEN`, so one saved token starts a run's machines and fills a
task's `${HF_TOKEN}`. `env_for` still refuses it for the agent and judge roles. A
second secret is a row here, a member of `CredentialProvider` and its
`ALTER TYPE credential_provider` migration line. A row's kinds count as usable for its
provider (`usable_kinds_for` reads `task_secret_kinds`), and a provider no model or
compute row names still gets a Settings option, with `delivery` `task`; the vault's
add form explains when a task can use the token.

On Docker, GKE and GCP Batch, the worker checks required names left after
launcher overrides against the [raw judge rule](../adrs/adr-0066-grader-credential-boundary.md).
A refusal stops the launch before the token read or usage stamp. Stored Start
Sheets (`GET /tasks/{task_id}/start-sheet`, upload `ingest_response`) run the
same `raw_judge_credential_admitted_for_job` check, and pre-upload Start Sheet
previews (`POST /bundles/start-sheet`) check `contributor_authored_lineage`
against the newest stored `Task.forked_from_digest` for the qualified
`(org, name)` (across all contributors for admins; filtered to
`Task.contributor_id == user_id` for non-admins so another user's private fork
is not revealed), returning `TASK_SECRET_REFUSAL` as the `Missing` fix with
zero credential lookups.

`resolve_task_secrets` reads the submitter's live, runnable rows of the registry's
kinds and picks the default or the only one (`task_secret_choice`, which reads no
secret); none, or several with no default, raises `TaskSecretMissing` naming Settings. It also returns the credential ids it picked,
and the worker adds them to the locked pre-submit revocation fence
(`_capture_log_redaction_context`), so a token revoked after it was resolved is
refused before `submit` like an agent or judge key. `GET /settings/credential-options` lists
`task_secret_env` for each option, and the vault shows "tasks: HF_TOKEN" on the row.
The token reaches only the verifier or environment of the submitter's own run that
requires the variable. Live previews mask it
by the `huggingface-token` shape in `sensitive-key-policy.json`; ingest masks every
live secret of the user. Live previews (`replaceShape` in `credential-patterns.mjs`) and
the Python scrubber (`linear_shapes.LinearShape`) try the `oauth-jwt` and `private-key` shapes
only where a match can start. Hostile text then masks in linear time, with the same
matches (2026-11-21: 256 KiB of `eyJ-` had taken 17 s in the browser).

## Logins for a package's own start.sh (STA-1585, 2026-12-24)

A `start_sh` launch names each line of its `.env` itself: a saved credential's id and
which part of it (`key` or `address`), or a plain value (`StartEnv` in
`ge_core/models/start_env.py`). The job row and the phase manifest hold ids and plain
values, never a secret. A login picked in the team panel is such an id too: submit writes an
agent's (`agent_login_env`), and the page the judge's, from the entries the API offers
(`judge_login_env`). The worker's `resolve_start_env` reads each id through
`_runnable_secret` for the person who submitted the job, so someone else's id, a
removed login and a revoked or expired one raise `TaskSecretMissing` naming the line.
`login_parts` says what a login can fill: an API proxy its address and its key, another
login its key or token, and an admin key or a sign-in kept as a file (`sign_in_is_file`)
nothing. Each value is cleaned as a save cleans it (`without_stray_whitespace`), since a key
saved before 2026-11-08 can end in a line break. A break the cleaning leaves, inside a JSON
secret, and a NUL are refused by the name they were picked for: `.env` holds one line a name,
and a shell drops a NUL.

A log can so show a login in another text than the saved one: cleaned, or escaped when its
`.env` line does not hold it as it is (`env_quoted`: an apostrophe beside `\`, `"`, `$` or a
backtick). `login_texts` in `ge_core/models/start_env.py` names those texts, and both lists of
exact values that mask such a run add them: `current_secrets`, for what the API and the worker
mask, and `run_phase` on the machine, for the live steps and the log tail it publishes.

A public proxy gives its saved address and key. A proxy on a private network gives the
platform's `/api/cli-proxy/<credential id>` and a key signed for this job
(`ProxyUse("start_sh", ...)`), which opens any model that proxy serves while the job runs
([ADR-0040](../adrs/adr-0040-cli-api-proxy.md#the-key-of-a-startsh-run-and-geminis-own-path-2026-12-24-sta-1585)). Resolved
values join `task_secrets`, so they travel, are masked and are fenced against a late
revoke as the saved token above is. A plain value stays out of `task_secrets`: masking
a word such as `claude-code` would blank it everywhere in the run's logs. No agent or
judge role names these logins, so the live preview and the ingest ask
`_takes_unbound_logins` and mask such a run by the submitter's saved secrets, not by
shape alone.

## Provider allowance (2026-11-05)

Settings → Credentials offers **Check usage** in the header when a live credential
exists, on the settings layout only. One click calls `POST /settings/credentials/usage`.
The handler loads the caller's live credentials, reads allowance for the pairs
that have a reader, returns that allowance, and upserts it into
`credential_usage_reads`. In Settings, Zero reads the current safe usage answer
beside the owner's credential. The REST fallback uses the same private usage
version guard. A replacement, entered-balance change, or maintenance edit to
the provider or kind clears the old answer and fences a check already in flight.
Restoring an earlier entered balance requires another check. Within one input
version, the stored answer keeps the latest recorded check start time. A platform
OAuth refresh keeps the fingerprint and the answer. Revoked rows are skipped.
A provider that fails stays in the list as `unavailable` and does not drop the others.
A database failure while a sign-in is refreshed or loaded can fail the whole check; that
answer comes once every other read has ended (`gather_to_end`), because those reads use
the request's session (STA-1547).

An allowance save takes the secret registry lock in shared mode, then the
authenticated owner's usage lock, then its credential rows. Saves for different
owners can proceed together. Credential edits and unscoped usage writes take the
registry lock in exclusive mode before credential rows. A cascaded usage delete
already holds its parent row and skips the registry lock.

During a rolling deployment, if a credential's inputs changed, a result from an
older API appears only in the immediate check response. Check again once the
updated API is serving to save the new result.

**Stored-list and catalog refresh (2026-11-18).** The settings layout also turns on `allowModelsRefresh` and `allowCatalogRefresh`. Each live row has **Refresh models** (`POST /settings/credentials/{id}/models/refresh`). The row names each queued harness and version, or says there is no stored list to refresh. A revoked row has no button. The click does not wait for the listing. **Refresh catalog** is shown only to an admin, between Check usage and Add credential, and calls `POST /settings/credentials/catalogs/refresh` with no provider. The page names every catalog id the server cleared. The same call also fetches each public provider list (OpenRouter) and each direct provider list that has a platform key (OpenAI, Anthropic, Google) and stores it for every picker; when the provider does not answer, the page shows the reason and the stored list stays. A call that names an unknown provider answers 404. A call that names a provider that is not a gateway provider and has no stored list or cache answers 409 (`claude-code`, whose list is the user's own, is one); a named gateway provider with no LiteLLM wired answers 502. The launcher card does not offer Refresh models. The self-hosted **Refresh models** button probes that server and is a different control.

Readers, in `packages/ge-core/src/ge_core/credentials/usage.py`: an Anthropic OAuth sign-in uses one Claude Agent SDK turn (`claude-agent-sdk==0.2.169`) with the stored token as `CLAUDE_CODE_OAUTH_TOKEN` and no other Claude login. That turn is a model request on the stored sign-in. `RateLimitEvent.utilization` is the fraction already used for `five_hour`, `seven_day`, `seven_day_opus`, `seven_day_sonnet`, `seven_day_overage_included` (week · Fable), or `overage`, and the row shows percent left. A line break pasted into the token is removed before the turn. A turn that includes no fraction says the plan did not report a window. A rejected window stays noted when another window did report. A later status for the same window that omits the fraction drops that window's earlier percent. When that event carries `unifiedWindows`, those per-window fractions are the chips. When that rejection still has pay-as-you-go allowed (`overage_status`), the row says pay-as-you-go is still available instead of only that the plan limit was hit. A plan whose window is used up sends its `rejected` event and then ends the turn with a 429 `ResultError`; the reader keeps the events it already has, so the row says the plan's limit was hit (measured on two production sign-ins, 2026-11-11). An SDK failure that is not an authentication refusal and comes before any event says the provider did not answer. The turn drives `process_query` and closes that generator, so an early stop does not leave the CLI running. An OpenRouter inference key uses `GET /api/v1/key` and `GET /api/v1/credits` together. `/credits` answers an ordinary inference key (probed 2026-11-11; the earlier note that it needs a management key was wrong): `total_credits` minus `total_usage`, rounded down to the cent, is the row's "credits left". `/key`'s `usage` is what that key has spent; its `limit_remaining` becomes a sentence about the key's own cap, and `effective_budget`, when present, one about the budget that blocks the key first ("This key's budget has 4 USD left."). When `/credits` fails the row falls back to the `/key` read alone. A CheaperInference key uses `GET /v1/account/balance` (`available_usd` still spendable) and `GET /v1/usage/daily` (settled spend over the preceding 30 days). The balance call needs `account:read` and the spend call needs `usage:read`. A DeepSeek key uses `GET /user/balance`. A Codex or grok sign-in is refreshed if it is expired when its own read starts, so an earlier refresh cannot leave it to be sent expired. An OpenAI OAuth sign-in is a Codex `auth.json`: the click calls the same route Codex CLI 0.166.0 calls, `GET https://chatgpt.com/backend-api/wham/usage`, with the access token and `ChatGPT-Account-Id`. Its `used_percent` is percent already used. An xAI OAuth sign-in is a grok session: the click calls the same route grok CLI 1.0.77 calls, `GET https://cli-chat-proxy.grok.com/v1/billing?format=credits`, with the session bearer and `X-XAI-Token-Auth: xai-grok-cli`. `creditUsagePercent` is percent already used. A standard OpenAI API key reports no balance: OpenAI's `/v1/dashboard/billing/credit_grants` answers 403 "must be made with a session key (browser)" even to an admin key. Anthropic API keys, Hugging Face, Gemini, and Antigravity have no reader on the material the vault stores either. Each comes back as `unsupported` with a fixed reason. Every money chip stops at the cent (2026-11-11): an amount left rounds down so it never overstates, and a spend rounds to the nearest cent.

**Admin keys (2026-11-11).** `CredentialKind.ADMIN_KEY` (`admin_key`) is a vault credential that reads billing and never runs a model: OpenAI answers an admin key's `GET /v1/models` with 403 and a chat call with 401 ("Missing scopes: model.request"). `env_for` has no path for it, so `health_of` reports `unsupported` and every run, judge, plugin, default and listing path that gates on runnable health leaves it out; `unusable_reason` names it as an admin key. Settings offers the kind only where `USAGE_READERS` has an `admin_key` row (`ADMIN_KEY_PROVIDERS`, OpenAI today), and registration refuses it for any other provider. The OpenAI reader calls `GET /v1/organization/costs` from the first of the month (UTC) with `group_by=api_key_id` and `limit=31`, sums every bucket to the cent for the admin row's "spent this month", and refuses a costs page that claims more pages. It then lists `GET /v1/organization/projects` and each project's `/api_keys`, following `last_id` while `has_more`, and maps each key's `redacted_value` last four characters to its spend; two keys sharing a last four get no spend.

`user_credentials.admin_credential_id` (nullable, `ON DELETE SET NULL`) assigns an API key the admin key it reads spend through. `POST /settings/credentials` and `PATCH /settings/credentials/{id}` accept it, and a PATCH with null removes it. The server answers 422 when the key being assigned is not an API key, or when the chosen credential belongs to another user (reported as not found), is not an admin key, is for another provider, or is revoked. Assignment takes the secret-registry lock before the key's row, the order rename and secret replacement use, so an edit that assigns and renames cannot deadlock against either. During a click each admin key is read once; each live API key assigned to it then gets the spend whose last four match its stored `hint`, or a sentence saying its admin key was revoked, it is in no active project under that admin key (archived projects are not listed, since none existed to probe), or its last four is shared.

**Entered balance (2026-11-11).** `user_credentials.stated_balance` (NUMERIC, USD) and `stated_balance_on` (DATE) hold a balance the owner copied from the provider's billing page, because OpenAI answers `GET /v1/dashboard/billing/credit_grants` only to a browser session key and refuses admin and project keys alike (403, "key type: secret"). Create and PATCH take both together (422 for one alone or a negative amount; both null clear it), and only a credential with a `SPEND_SINCE_READERS` row (the OpenAI admin key) may hold one; any other gets 422. Each `credential_usage_reads` row also records the balance and day its estimate used, and `stored_usage_reports` returns a row only while they still match the credential's, the way `fingerprint` ties a read to its secret. So an edit hides the old answer, including one a check already in flight writes after the edit commits. During a click, `read_usage` gets the credential's `StatedBalance`. When the usage read is OK, the spend-since reader sums `GET /v1/organization/costs` from the UTC start of the day after `stated_balance_on`, at `limit=180`, following `next_page` as `page` while `has_more` (a 75-day window came back as one page at that limit). OpenAI refuses a start more than a year back (400 "Usage and cost data are available for the past year", probed 2026-11-11), so `_OPENAI_COST_HISTORY` (365 days) answers an older balance with a sentence asking for a newer one instead of calling, a read is at most three pages, and a cursor already followed ends the read, and skips the call when that day is still ahead. The form sends the owner's local date, so a read-on day one past UTC today is accepted (east of UTC that is today); a later day gets "has not come yet" in place of an estimate, with no call. `stated_balance_read` sets the balance chip to `max(0, amount - spend)` rounded down, labelled "estimated left", and adds a sentence; a failed spend read keeps the month read and says the estimate failed. A test holds that every `admin_key` reader has a spend-since row, which is why the web offers the balance on every admin key.

## Refresh and known limits

`test_credential_candidate_claims.py` exercises candidate and rerun compatibility, claim and preflight decisions, usage stamps and reference/name metadata. It uses synthetic rows, the shared Vault predicates and projections, and recorded lock and write requests; no actual credential material, provider, secret store or PostgreSQL locking is tested.

`test_credential_refresh_decisions.py` exercises refresh staging/publication, independent transaction and preflight decisions using synthetic row metadata and modeled provider verdicts. The shared Vault fake returns requested single-column projections from its committed rows, using the same statement filters as entity reads. The tests record lock, reread and publication order; they do not establish actual PostgreSQL locking, provider authentication or credential-store behavior.

[ADR-0008](../adrs/adr-0008-platform-owned-subscription-refresh.md) records the
platform-owned refresh decision (Codex and, since 2026-10-19, Grok, each a
`SUBSCRIPTION_REFRESH` row), submit and use-time refresh, and dedicated login
requirement. Since 2026-11-26 the web catalog's Codex sign-in hint names
`~/.codex-platform/auth.json` from a separate codex login, as the Grok hint names a separate
grok login. Before, it named `~/.codex/auth.json`, the file the user's own CLI refreshes.
Since 2026-11-27 `ge-ingest credentials import` reads `~/.codex-platform/auth.json` too
(`CODEX_AUTH_FILE`, defined since 2026-12-01 in `credential_files.py` beside the importer's
other two paths), where it read `~/.codex/auth.json` before.
When the platform file has no `OPENAI_API_KEY`, it takes one from `~/.codex/auth.json`
(`CODEX_KEY_FILE`), since no refresh revokes a key, but never that file's sign-in, and it
reads that file only then. It reads each file as UTF-8 whatever the host locale. Since
2026-11-27 it reports `unreadable`, with the reason, for a Codex or Claude credentials file
it cannot read, decode as UTF-8 or parse as a JSON object, and for a Claude keychain entry
that is not UTF-8 or not a JSON object. The other files still import, and the command exits
2, as it does for a refused credential, also under `--dry-run`. Before, such a file or entry
counted as absent, a keychain entry that was not UTF-8 could abort the import, and the
command exited 0, or 1 with "no importable credentials found" when it found nothing else. A
host without `security`, or a keychain with no Claude entry (`security` exit 44), counts as
absent. Any other failed keychain lookup, such as a locked keychain, a refused prompt or a
timeout, falls back to Claude's credentials file too. Unless that file yields a Claude
sign-in, the failed lookup is reported `unreadable` with `security`'s error, beside the file's
own `unreadable` row when the file cannot be read. Before, a file that parsed but held no
sign-in hid the failed lookup and the command exited 0. Since 2026-11-27 a keychain entry
that holds no Claude sign-in falls back to the file as a failed lookup does, where before it
kept the file's sign-in from being imported. `security -w` prints an entry holding a
non-ASCII byte as hex digits, which the import now decodes before parsing; before, such an
entry was reported `not valid JSON`. An entry `security` finds but prints empty is reported
`not valid JSON` unless the file yields a sign-in; before, it counted as absent. An `expiresAt` that Python's `datetime` cannot hold,
such as NaN or one far out of range, leaves the sign-in without an expiry, where before the
error stopped the whole import. The summary's `discovered` count leaves out what
could not be read, which it counts on its own `unreadable` line; before, `discovered`
counted those rows too. When no Codex sign-in comes
back, because the platform file is missing, unreadable or holds none, the import prints a
line naming that file and, unless a sign-in is already saved, pointing to the platform login
CONTRIBUTING.md shows. A run that finds nothing names all three files it read.
Since 2026-12-01 a test in any suite cannot read those files from its own process on
the machine running it (STA-141). The autouse `credential_guard` fixture in `ge_api.testing`,
which the root `conftest.py` imports for every suite, arms one audit hook per process.
The hook takes the three paths from `credential_files.py`, which loads no database code,
so building it in every suite adds no SQLAlchemy session listeners. While a test runs, the hook refuses to open anything in the folders holding
the three files, by the path a test names or the one it resolves to, so a symlink kept
anywhere else is refused too. It also refuses any other hard link to one of the three
files, wherever that link is kept, checking the path as the kernel will open it, so a
`link/..` route to the hard link is refused as well. Moving or hard-linking a file out
of those folders, or into them (`os.rename`, `os.replace`, `os.link`), is refused too,
so a moved credentials file cannot be opened elsewhere. A path relative to a `dir_fd`
is out of its reach, since Python's `open` audit event does not carry the `dir_fd`; the
guard is there for tests that reach real credentials by accident, through the import's
own paths, which never pass one. It refuses to start the
`security` binary that the test process's starting `PATH` resolves to, under any name,
link or hard link it is run by, before anything is read. Both checks match a name in
another case only when the volume opens it as the same folder or file, as a macOS
volume does; a case-sensitive volume keeps `~/.CLAUDE` apart and it is not refused.
Since `posix_spawn` and `posix_spawnp` raise one audit event, a bare `security` under
it is looked up both in the working folder and on `PATH`. A relative program or `PATH` entry is
resolved in the folder the child runs in: the `cwd` passed to `subprocess`, or else the
test's own folder. The test then fails even if the
code under test swallowed the refusal. The hook sees only the test's own Python process:
a child process the test starts, such as `cat` or a shell, opens files it never sees.
Before, a test that patched the keychain but not the file read the real
`~/.claude/.credentials.json`, and its failure printed the token. An expired access token on a refreshable sign-in reports
`expiring_soon` until use refreshes it; other expired credentials remain expired. Since 2026-10-23 a sign-in saved without an expiry records its access
token's own (`register_credential` reads it with the row's `expiry`), so a fresh sign-in
is not refreshed at once. Since 2026-11-21 the file's own expiry (`_row_expiry`, the
refresh row's reader or `SIGN_IN_EXPIRY`) also wins over an `expires_at` the save states,
as a secret replace already did; before, a stated expiry won over the file's. Refresh transaction rollback and concurrent secret collection
remain explicit follow-up work in private Ticket 174; an accepted ADR does not
prove those races are resolved.

The [platform gateway](platform-gateway.md) supplies per-job virtual keys.
Job-scoped usage cannot always identify which trial or phase made a request;
[outcome classification](run-outcome-classification.md) records the conservative
behavior, with attribution policy retained in private Ticket 177.

## Deployment and proof

This reconciliation inspected factory, store, credential model, and service
source. It did not register credentials, execute a refresh, or validate a deployed
identity service. The main VM's environment template sets OIDC identity and the KMS vault
(`infra/main-vm/env.example`). This reconciliation did not exercise that
deployment; the KMS store's
request and response shapes were recorded live against `ge-dev-vault` on 2026-09-28;
[control-plane architecture](gcp-control-plane.md) tracks hosting evidence.
