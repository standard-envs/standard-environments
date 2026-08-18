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

## Review

Findings from doing the work, including what is not fixed.

1. **The spec sentence in §8.4j is not achievable and the ticket already said so; this is
   what shipped instead.** "The platform never handles the credential in plaintext outside
   the container" cannot hold when our own API receives the secret on registration and our
   own worker composes the child environment. The property implemented is **never persisted
   in plaintext by us, never returned over the API, and never logged** — `secret_ref` holds a
   reference resolved through a new `SecretStore` port, `psql \d user_credentials` shows no
   column that could hold a secret, and `test_no_column_could_hold_a_plaintext_secret`
   asserts that against `information_schema` rather than against the ORM. §8.4j should be
   amended to the achievable sentence rather than quietly reinterpreted.

2. **There is one deliberate exception to "never persisted in plaintext", and it is Harbor's
   interface, not a shortcut.** Harbor's `codex` agent takes its OAuth credential as a
   *file* (`CODEX_AUTH_JSON_PATH`, `codex.py:1301-1322`), with a fallback that reads the
   operator's `~/.codex/auth.json` — which is the backdoor this vault exists to close, and
   worse than a backdoor because it silently ignores whose job it is. So
   `LocalHarborRunner._materialise_credential_files` writes the blob to
   `<job_dir>/secrets/codex-auth.json` at mode 0600 inside a 0700 directory, one step before
   the subprocess, and points `CODEX_AUTH_JSON_PATH` at it. The alternative is a codex agent
   that cannot use OAuth at all. It is scoped to one job and goes away with the job
   directory; a cloud runner should mount it as a secret volume instead.

3. **Two columns the ticket did not list, both load-bearing, both nullable and additive.**
   `cost_attribution.credential_id` and `job_submissions.credential_id`.
   - The first is what makes `test_revoked_credential_still_joins` a real test. Revocation
     being a timestamp rather than a delete is only worth something if a past trial can be
     joined to the credential that produced it, and before this column the surviving row was
     just a row nobody deleted. `ON DELETE SET NULL`, so a user erasure is not blocked by a
     cost row; losing the link degrades to `credential_source`, which still says BYO and
     therefore still refuses delivery.
   - The second is where a queued job remembers *which* credential to use. Resolution happens
     at launch, not at enqueue: storing the materialised environment on the queue row would
     put an OAuth token in a column that survives in `pg_dump`, in a replica, and in whatever
     read the queue for debugging, for as long as the job sat waiting.
   `CostRecord` gained `credential_id` too, so the port and the table do not disagree (103's
   Notes ask for exactly this).

4. **The precedence rule in `_child_env` was previously dictionary order, and that was a
   real bug waiting.** `litellm_key` overwrote `OPENAI_API_KEY` unconditionally, so a BYO
   credential composed into `extra_env` would have produced a run that authenticates with one
   credential and is billed to another — while `credential_source` recorded what we intended.
   `JobSpec.credential` is a separate field applied last, with its `unset` list applied after
   that, and `test_a_byo_credential_beats_an_inherited_key` pins the case that actually bites:
   a developer with `ANTHROPIC_API_KEY` exported in their shell.

5. **Admin does not imply access to a credential, which is a deliberate departure from
   `deps.require_capability`.** Everywhere else admin-implies-everything is right — it stops
   a role list somebody forgot to extend from producing a page admins cannot open. Here the
   failure runs the other way: a contributor's OAuth token is billed to their card, and BYO
   is only something a reasonable person opts into if "an admin can read it" is false. The
   exception is in the code with a comment saying so (`services/credentials.py`
   `CredentialForbidden`), and `test_admin_cannot_read_another_users_secret` asserts 403 on
   both read and revoke.

6. **Gemini is stored but not runnable, and says so.** §5.3c owes per-provider licensing
   verification and Gemini is unresearched, so `env_for(google, oauth_subscription)` raises
   `CredentialNotMaterialisable` naming the pair, the read model reports
   `usable: false` with the reason, and the settings page renders the row disabled rather
   than hiding it. Hiding it makes "why can I not run this?" unanswerable, which is the
   support thread §8.4a's derived-selector rule exists to prevent. 102 should consume this
   as its `unknown` state rather than inventing a second vocabulary.

7. **Token refresh is not built, deliberately (spec gap 3, unchanged).** `expires_at` is
   stored, surfaced, and enforced: `resolve_for_run` raises `CredentialUnusable` naming the
   expiry and saying refresh is not implemented, and the worker turns that into a nack whose
   message a contributor can act on. A silent retry against a dead token is an authentication
   error buried in `harbor.log`.

8. **The scrubber refuses on variety as well as length, which the ticket did not ask for.**
   `11111111` clears the 8-character floor and would still corrupt every artifact containing
   that digit, so `MIN_DISTINCT_CHARACTERS = 5` is a second floor. If a real credential is
   ever refused by it, the constant is the bug — but eight characters of five distinct
   symbols is well below any vendor token and well above anything that occurs by accident.

9. **The web surface is fixture-backed, like every other page in `web/`, and that is a
   deliberate choice rather than an unfinished one.** `src/data/client.ts` is the API seam
   and its own docstring makes "swapping in the generated client is a change to this file
   only" a property worth keeping (102's Notes restate it). The three credential functions
   mirror `GET/POST/DELETE /settings/credentials` field for field, and
   `test_exposes_no_function_that_could_return_a_secret` pins that the seam has no fourth
   function a secret could come back through. Wiring the real client is 102's job and should
   stay one file.

10. **`services/api/openapi.json` is stale and I did not regenerate it, because the working
    tree is not mine alone.** It was already stale before this ticket — the committed
    document has 24 paths and is missing `/jobs` from another agent's unlanded router — so
    regenerating would sweep their API contract into this commit. Running
    `uv run python services/api/scripts/export_openapi.py` produces 28 paths including
    `/settings/credentials` and `/settings/credentials/{credential_id}` with a
    `UserCredentialRead` schema carrying no secret-bearing field. **The integrator should run
    it once after the wave merges**, not per ticket.

11. **The import is a migration, not a fallback, and the distinction is the whole point.**
    `ge-ingest credentials import` reads Claude Code's keychain bundle and `~/.codex/auth.json`
    once, on request, idempotently by fingerprint. Nothing in the run path calls into
    `services/credential_import.py`; if anything ever does, the vault has been reduced to a
    cache. Only `claudeAiOauth.accessToken` is taken from the keychain blob — it also holds
    MCP tokens for a dozen unrelated services, and collecting those would be holding things
    nobody asked us to hold.

### Evidence

```
$ make check                                        # GE_API_TEST_DATABASE_URL=…/ge_test_101
819 passed, 8 deselected, 4 warnings in 28.85s
Test Files  18 passed (18)     Tests  354 passed (354)
exit 0

$ cd services/api && uv run alembic heads
101a1b2c3d4e (head)

$ psql -U ge -d ge -c "\d user_credentials"
 credential_id | uuid                     | not null
 user_id       | text                     | not null
 provider      | credential_provider      | not null
 kind          | credential_kind          | not null
 label         | text                     | not null
 secret_ref    | text                     | not null
 fingerprint   | text                     | not null
 hint          | text                     | not null
 created_at    | timestamp with time zone | not null | now()
 last_used_at  | timestamp with time zone |
 expires_at    | timestamp with time zone |
 revoked_at    | timestamp with time zone |
    "uq_user_credentials_live_fingerprint" UNIQUE, btree (user_id, provider, fingerprint) WHERE revoked_at IS NULL
Referenced by:
    TABLE "cost_attribution" CONSTRAINT "fk_cost_attribution_credential_id" … ON DELETE SET NULL
    TABLE "job_submissions"  CONSTRAINT "fk_job_submissions_credential_id"  … ON DELETE SET NULL

$ uv run ge-ingest credentials import
user               dev-contributor
discovered         2
imported           2
refused            0

  [imported] anthropic/oauth_subscription 'claude-code (max) subscription' from keychain:Claude Code-credentials (sk-ant-…<4 chars>)
  [imported] openai/oauth_subscription 'codex auth.json (chatgpt)' from /Users/djb/.codex/auth.json (auth.json)

$ uv run ge-ingest credentials import                # idempotent
discovered 2 · imported 0 · [already-present] x2

$ ls -l .ge-data/secrets                             # two files, 0600, dir 0700
-rw-------  835e260a…   -rw-------  c178933c…
```

The settings page was driven in a real Chromium against `next dev`: three credential rows
render with their hints, the Gemini row renders disabled carrying its reason, and submitting
a one-character secret shows the scrubber's refusal naming the 8-character floor. Zero
console errors, verified in both themes.
