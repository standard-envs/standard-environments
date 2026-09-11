# Architecture: CheaperInference BYOK through LiteLLM

## Decision

Implement CheaperInference BYOK as a second funding route through the existing
LiteLLM gateway. Keep the operator-funded `cheaperinference/<model>` route as
Platform. Add user-owned `cheaperinference/api_key` credentials, credential-scoped
catalog discovery, immutable price/admission snapshots, and one transient LiteLLM
model deployment plus virtual key per job.

“All harnesses” means every model-using harness with retained LiteLLM delivery
proof. It excludes `nop`, credentialless agents that make no model call, and
gateway-unproven adapters.

## Primary precedent

Reuse OpenRouter's credential registration, health, credential-scoped catalog,
fresh-model admission, conservative price snapshot, ceiling, provenance, retries,
and route-aware UI. Preserve the runtime difference:

- OpenRouter BYOK injects its provider credential into compatible Harbor agents.
- CheaperInference BYOK gives Harbor only a per-run LiteLLM virtual key and the
  LiteLLM URL. The upstream key never enters Harbor or runner manifests.

The self-hosted endpoint lifecycle is the precedent for dynamically adding and
deleting LiteLLM model registrations.

## Provider and credential model

Add `CredentialProvider.CHEAPERINFERENCE` and its display descriptor. It accepts
only `CredentialKind.API_KEY`.

Do not add `CI_API_KEY` to `env_for`. A CheaperInference credential is runnable
only through a new registry-declared LiteLLM BYOK delivery mode. Registration,
health, selection, and catalog discovery must recognize that delivery without
making raw-key materialization into a harness legal.

Add a provider row for CheaperInference with:

- live credential-scoped enumeration from `/v1/models`;
- run surface support;
- API-key access;
- LiteLLM BYOK delivery;
- canonical `cheaperinference/<model>` identities.

`GE_CHEAPERINFERENCE_BYOK_ENABLED` defaults false. When false, the API hides
the credential option and BYOK roster route, refuses new CheaperInference
credential custody and admission, and the worker refuses new route activation.
Already-active routes remain cleanup-capable.

Extract the bounded catalog normalization shared by scheduled platform sync and
BYOK discovery into one pure module. It owns response bounds, duplicate rejection,
secret-reflection rejection, model-ID validation, text/chat capability filtering,
price normalization, and zero-usable-model refusal.

## Settings and API

Add a server-authored credential-options response derived from the provider
registry. The Settings UI must not rely only on each harness's singular native
credential provider because one harness can have native and gateway funding paths.

CheaperInference appears as:

```json
{
  "provider": "cheaperinference",
  "label": "CheaperInference",
  "kinds": ["api_key"],
  "delivery": "litellm_byok"
}
```

`POST /settings/credentials` remains write-only. The submitted key receives a
bounded live `/models` probe before persistence. Authentication rejection is a
generic validation error; timeout, rate limit, and provider failure do not store
an unvalidated key. No provider body or reflected value enters errors.

The agent roster exposes additive route objects whose identity is provider model,
funding route, and credential ID. Platform and BYOK variants of the same canonical
model stay distinct. A BYOK launch sends both `gateway: "litellm"` and the selected
CheaperInference credential ID. Mixed providers, funding routes, credentials, or
models in one physical job are refused.

Because the current roster envelope repeats route data per harness, BYOK routes
embed only the bounded canonical choice IDs, not the full price/capability objects.
Admission still uses the full server-side credential catalog and immutable price.

## Admission and immutable route

Compose the existing OpenRouter adapter with a CheaperInference BYOK adapter
behind the `ModelGateway` seam. Provider dispatch stays behind that interface.

CheaperInference admission requires:

1. An owner-scoped, runnable API-key credential.
2. A fresh credential-scoped catalog containing the exact model and price.
3. Retained LiteLLM delivery proof for every selected harness.
4. One exact upstream model and funding route per physical job.
5. A conservative price estimate accepted by the user's ceiling.

Admission creates a route UUID and opaque deployment alias, freezes the canonical
model and price, and performs no LiteLLM mutation. External mutation remains in
the worker immediately before launch.

## Durable data

A migration adds `cheaperinference` to PostgreSQL `credential_provider`, adds a
LiteLLM-BYOK gateway kind, and extends the durable route metadata.

The route persists only:

- owner credential UUID and `byo_api_key` provenance;
- canonical provider/model identity;
- opaque deployment alias;
- catalog observation and price snapshot;
- virtual-key token ID and GE secret reference;
- bounded cleanup state.

No raw key, fingerprint, credential label, or virtual-key plaintext enters SQL.
Database checks reject every hybrid of Platform, direct OpenRouter, and
CheaperInference BYOK fields.

## Worker and LiteLLM lifecycle

Each job owns one deployment alias, one model registration, one virtual key, and
one reserved virtual-key secret. Per-credential registrations are rejected because
they keep user keys in LiteLLM indefinitely, require concurrency reference counts,
and let one job's cleanup affect another.

Preparation is deterministic and compensating:

1. Revalidate the lease, route identity, credential ownership/kind/health, and
   credential row under the existing serialization point.
2. Remove any residue under the job's deterministic model/key aliases.
3. Resolve the upstream key from `SecretStore` only in worker memory.
4. Register the opaque model alias at CheaperInference's OpenAI-compatible URL
   with frozen prices and bounded provenance metadata.
5. Mint a job-budgeted LiteLLM virtual key scoped only to that alias.
6. Store only that virtual key in the reserved gateway secret.
7. Give Harbor the virtual key, LiteLLM URL, and opaque runtime model alias.

If any step fails, revoke the key, delete the model, and delete the reserved
secret as applicable. Deterministic aliases make crash recovery idempotent.

Release reads usage while the key exists, revokes the key, deletes the transient
model registration, deletes the GE virtual-key secret, and marks the route released
only after all cleanup succeeds. Missing external objects count as success.
Partial failures remain eligible for the existing bounded sweeper and store only
scrubbed diagnostics.

Retries and replacement jobs never silently switch between BYOK and Platform or
between user credentials. Automatic replacement is refused for BYOK because it
cannot reuse an admission-time catalog/price snapshot safely. A user-submitted
new run receives a new route/deployment/key and revalidates the credential and
catalog.

## Metering and user-facing identity

Receipts retain `byo_api_key`, the user's credential UUID, provider
`cheaperinference`, canonical `cheaperinference/<model>`, the immutable catalog
price snapshot, and job-scoped LiteLLM usage. The opaque runtime alias is mapped
back before results are stored or returned. Provider-settled cost remains unknown
until usage reconciliation exists; GE does not present the proxy estimate as a
settled CheaperInference charge.

## UI

Add the CheaperInference descriptor (`CI`, API key, paste hint). Render Platform
and user-funded versions of the same model as separate choices. A BYOK selection
preserves gateway plus credential ID through model selection, multi-harness
compatibility, request construction, retries, and receipts. Deployment aliases
are never displayed.

## Security invariants

- The upstream key exists only in the TLS registration body, configured
  `SecretStore`, bounded in-process probe/preparation memory, and the active
  transient LiteLLM model configuration.
- LiteLLM control-plane calls require the master key and stored model credentials
  remain encrypted by the stable salt key.
- User virtual keys cannot list or mutate deployments and are scoped to one alias.
- Exceptions, logs, traces, rows, manifests, Harbor config, API responses, and
  artifacts contain neither upstream nor virtual-key plaintext.
- Revocation racing activation cannot create a new usable deployment after the
  credential becomes unrunnable.

Public enablement remains gated by OKF GW-05: the LiteLLM database must have
tested backup/PITR and deletion protection, and its current encryption-key
dependencies must survive an isolated restore rehearsal. This change must not
introduce a new random `LITELLM_SALT_KEY` over existing encrypted rows.

## Validation

Tests cover credential options and write-only registration, live probe status
mapping, catalog parity with platform sync, cross-user cache isolation, secret
reflection, fresh admission, every retained gateway-proven harness, route/funding
ambiguity, SQL coherence checks, migration parity, preparation compensation,
crash recovery, cleanup at each partial-failure point, retries, revocation races,
runner/manifest secret absence, canonical result identity, and distinct Platform
versus BYOK UI choices.

Live acceptance uses two low-value user keys, exercises an OpenAI channel and an
alternate retained gateway channel, verifies distinct transient aliases/keys, and
proves cleanup after completion and cancellation while the existing Platform
canary continues to work.

## Rejected alternatives

- Direct Harbor injection: fails broad harness support and exposes the raw key.
- Reusing the operator deployment: mixes funding, provenance, and users.
- One deployment per credential: long-lived duplicate custody and unsafe cleanup.
- Eager registration of every catalog model: copies secrets before a run exists.
- Raw key in a job row: violates the vault boundary.
- Optimistically enabling unproven harnesses: replaces evidence with hope.
