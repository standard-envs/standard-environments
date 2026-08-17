---
id: 101
title: Credential vault — a contributor stores their own provider credentials
spec: "D14, D22, §5.3c, §8.4j"
depends_on: []
estimate: L
---

## Context
Every P1 surface that runs anything needs an answer to "whose money is this?". §5.3c makes
BYO credentials the onboarding lever — a domain expert will not top up a balance to find out
whether the platform is worth their time, but they will authenticate with a subscription
they already pay for. §8.4j names the store: one place in user settings holding OAuth tokens
and API keys per provider, OpenRouter-style.

Nothing exists. `grep -r credential_source` over the repo returns zero hits outside a P0
ticket, `JobSpec` carries exactly one credential field (`litellm_key`,
`packages/ge-core/src/ge_core/ports/runner.py:68`), and `LocalHarborRunner._child_env`
(`packages/ge-core/src/ge_core/adapters/local_runner.py:87`) maps that single key onto
`ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `LITELLM_KEY` for every run alike. There is no
notion of a credential belonging to a user.

This ticket is the store and the injection path. Deriving what a user may *run* from what
they stored is 102; enforcing what a `byo_*` trial is *eligible for* is 103.

## Scope
In:
- `user_credentials` — category B (§7.1), fully normalized, no jsonb:
  `(credential_id, user_id, provider, kind, label, secret_ref, fingerprint, created_at,
  last_used_at, expires_at, revoked_at)`. `provider` and `kind` are enums in `ge_core`
  (`kind ∈ {oauth_subscription, api_key}`), because these two values decide both billing
  tier and licensing posture and a free-text column here is a wrong answer that looks like
  an answer.
- **`secret_ref`, not `secret`.** The column holds a reference resolved through a new
  `SecretStore` port in `ge_core.ports` — local adapter writes to a mode-0600 file tree
  under `.ge-data/`, cloud adapter is a KMS/Secret Manager reference. Application code never
  imports the adapter (README rule); `ge_core.adapters.factory` is the wiring point.
- `fingerprint` — a salted hash prefix, so the UI can say "sk-ant-…4f2a" and a duplicate
  registration is detectable without ever reading the secret back into a response model.
  The secret is write-only over the API: there is no `GET` that returns it, ever.
- **A shape-based scrubber**, applied to every captured artifact (trial logs, trajectory,
  verifier output). §8.4j is explicit about why: Harbor's own scrubber string-replaces
  sensitive values everywhere, so a short value like `"1"` corrupts every artifact
  containing that digit. Ours keys on token *shape* (known provider prefixes plus a
  length/entropy floor) and **refuses to register a credential shorter than 8 characters**
  rather than silently accepting one that will wreck output.
- Injection at run time: extend `JobSpec` so a run carries the resolved env-var map for the
  selected agent, and `_child_env` composes it. Harbor already knows the per-agent variable
  names — `claude_code.py` declares `api_key_envs=("ANTHROPIC_API_KEY",
  "ANTHROPIC_AUTH_TOKEN")` and honours `CLAUDE_FORCE_OAUTH` +
  `CLAUDE_CODE_OAUTH_TOKEN`; `codex.py` defaults to `OPENAI_API_KEY` with opt-in
  `auth.json`. Read those, do not invent a mapping.
- Revocation is a timestamp, not a delete. A revoked credential must stay joinable from
  `cost_attribution` so a past trial's provenance survives the credential.
- API: `POST/GET/DELETE /settings/credentials` on the caller's own credentials only. Admin
  does **not** get a read path to another user's secret — admin-implies-everything
  (`services/api/src/ge_api/deps.py`) is the wrong default for this one resource, and the
  exception belongs in the code with a comment saying so.

Not in:
- The agent/model roster derived from these credentials (102).
- Delivery eligibility and the `byo_*` submission check (103).
- The agent-assisted authoring container (§8.4j is P2+); this ticket ships the vault it will
  later reuse, and nothing else from D22.
- Verifying each provider's subscription terms. §5.3c owes that research and Gemini is
  unresearched — the schema records what a user asserts, and 103 is where policy attaches.

## Acceptance
```
uv run pytest services/api/tests/test_credentials.py packages/ge-core/tests/test_secret_store.py -q
```
passes, including:
- `test_secret_is_never_returned` — `POST` then `GET /settings/credentials` returns
  fingerprint and metadata, and the response body contains no substring of the secret.
- `test_short_credential_is_refused` — registering a value under 8 characters returns 422
  naming the scrubber as the reason.
- `test_scrubber_keys_on_shape_not_substring` — an artifact containing the digit `1` and a
  registered token `sk-ant-…` comes back with the token masked and the digit intact. This is
  the regression for the exact failure §8.4j documents.
- `test_revoked_credential_still_joins` — revoke, then a `cost_attribution` row referencing
  it still resolves its provider and kind.
- `test_admin_cannot_read_another_users_secret` — 403, not 200-with-fingerprint.

```
psql -U ge -d ge -c "\d user_credentials"
```
shows `secret_ref` and `fingerprint` and **no** column that could hold a plaintext secret.

```
uv run pytest services/worker/tests/test_durability.py -q -k env
```
includes `test_agent_env_is_composed_from_the_users_credential`: a `JobSpec` for
`claude-code` with an `oauth_subscription` credential produces `CLAUDE_CODE_OAUTH_TOKEN` and
`CLAUDE_FORCE_OAUTH` in the child env and **no** `ANTHROPIC_API_KEY`.

## Notes
- Ports live in `packages/ge-core/src/ge_core/ports/`; `meter.py` is the model to copy for
  docstring register and for the local/cloud adapter pairing (`NoopCostMeter` /
  `LiteLlmCostMeter`, meter.py:113).
- `JobSpec` is `packages/ge-core/src/ge_core/ports/runner.py:56`; `extra_env` already exists
  at `:69` and is the obvious carrier — but note `_child_env`
  (`local_runner.py:87-95`) currently *overwrites* provider keys from `litellm_key`, so the
  precedence rule between a platform key and a BYO credential has to be explicit rather than
  dictionary-order.
- Harbor's per-agent credential handling: `src/harbor/agents/installed/claude_code.py` and
  `codex.py` in `/Users/djb/Projects/datasets/harbor`. The roster is large and each agent
  has its own path — §5.3c calls this "a UX and policy problem for us, not an engineering
  one", which is true only if we read their declarations instead of guessing.
- Identity/authorization helpers: `services/api/src/ge_api/deps.py` (`require_capability`,
  `CurrentUser`) and `packages/ge-core/src/ge_core/ports/identity.py:54` (`Principal`).

## Spec gap
1. **No data model.** §7.1 enumerates category B tables and `user_credentials` is not among
   them. The columns above are read off §8.4j's prose, not off the spec's schema.
2. **"The platform never handles the credential in plaintext outside the container"
   (§8.4j) is not achievable as written.** Our own API receives the secret on registration
   and our own worker composes the child env, so plaintext passes through platform memory at
   least twice. The honest property is *never persisted in plaintext and never logged*,
   which is what this ticket implements. The spec sentence should be amended rather than
   quietly reinterpreted.
3. **No expiry or refresh story for OAuth tokens.** Subscription tokens expire; the spec
   never says whether we refresh, prompt, or fail the run. This ticket stores `expires_at`
   and fails the run with a named error; refresh is unspecified and deliberately not built.
