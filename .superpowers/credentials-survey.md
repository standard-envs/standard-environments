---
okf_summary_path: okf/architectures/oidc-byok-vaulting.md
---

> **OKF summary:** [`okf/architectures/oidc-byok-vaulting.md`](../okf/architectures/oidc-byok-vaulting.md)
> This legacy document remains the complete reference until migration is verified.

# Survey — credential entry in the GUI

Branch `feat/ui-credentials`, base `f2f192d` (origin/main, includes the merged
browser and PR 80's API). Paths relative to the worktree root.

## Headline: a credential GUI already exists, and it is incomplete

Ticket 101 shipped a working vault. The principal's ask is not "build one" —
it is that what exists does not yet let a user enter every credential the
platform accepts, and throws away the status the API already computes.

## 1. What exists today

**API — four routes, `services/api/src/ge_api/routers/settings.py`:**

| Route | Shape |
|---|---|
| `GET /settings/credentials?include_revoked=` | `list[UserCredentialRead]`, not paginated |
| `POST /settings/credentials` | 201; 422 on a short secret naming the scrubber; 409 on conflict |
| `GET /settings/credentials/{id}` | owner only; 403 for anyone else, admin included |
| `DELETE /settings/credentials/{id}` | revokes, returns the revoked row (not 204) |

One rule runs through all of them: every operation is scoped to the caller,
**and admin is not an exception** — the router says so explicitly, and there is
no route anywhere that returns a secret.

`UserCredentialRead` carries: `credential_id`, `provider`, `kind`, `label`,
`fingerprint`, `hint`, `credential_source`, **`health`**, `usable`,
`unusable_reason`, `created_at`, `last_used_at`, **`expires_at`**, `revoked_at`.

**`CredentialHealth`** (`packages/ge-core/src/ge_core/models/credential.py:142`)
is derived on every read, never stored, and has six values: `valid`,
`expiring_soon`, `expired`, `revoked`, `unsupported`, `unknown`.
`RUNNABLE_HEALTH` is `{valid, expiring_soon, unknown}` — the docstring notes
that the point of five values rather than a boolean is that two of them are
"not a reason to refuse a run, and both are a reason to say something on the
settings page."

**Web — the surface is `/settings`:**

- `web/src/app/(app)/settings/settings-surface.tsx` (71 ln) — thin host,
  `useVault(identity.userId)` → `ModuleHost` with `settingsLayout`.
- `web/src/modules/credential-vault/module.tsx` (382 ln) — the real UI: list
  with masked `hint`, provider/kind chips, unusable-with-reason, revoke, and an
  add form (provider select, kind select, label, secret **textarea**).
- `web/src/data/client.ts` — `fetchCredentials`, `addCredential`,
  `revokeCredential`. `useVault` in `hooks.ts:1095` deliberately avoids
  `useMutation`, because TanStack retains mutation variables and that would put
  a write-only secret into an inspectable cache.

The S4 acceptance vaulted an OpenRouter key through exactly this path:
`POST /settings/credentials` with `provider: "openrouter"`, `kind: "api_key"`,
which is the one provider whose `credential_kinds` the roster pins to
`API_KEY` only (`services/agents.py:302`).

## 2. Gaps between what exists and what the brief asks for

1. **`health` is parsed and then dropped.** `credentialWireSchema` in
   `client.ts` reads `health: z.string().min(1)`, but `credentialFromWire`
   (line 764) never maps it and the `Credential` contract has no such field.
   The API computes six-state health on every read and **none of it reaches the
   screen.** This is the brief's "show expiry state if the API exposes it" —
   it does expose it.
2. **`expiresAt` is mapped but never rendered.** The row shows created and
   last-used only.
3. **No file upload.** The secret is a textarea. The form's own hint for
   OpenAI OAuth already says *"Contents of ~/.codex/auth.json"* — the UI knows
   the secret is a file and still makes you paste it.
4. **The provider/kind catalog is hardcoded in three places**:
   `contracts/index.ts` (the union type), `module.tsx`
   (`ALL_PROVIDERS`/`PROVIDER_LABEL`/`PROVIDER_GLYPH`/`SECRET_HINT`), and
   `client.ts` (`credentialProviderWireSchema`). See §3.
5. **`include_revoked` is never used.** The API can return revoked rows for
   provenance; the UI cannot show them.
6. **A short secret never reaches the server.** The form returns early below 8
   characters with its own message, so a server 422 for a *short* input is
   unreachable. Errors that do arrive render in a small `<p>`.

## 3. Is a provider/kind catalog exposed? — Partly, and better than expected

There is **no** `GET /credentials/providers` catalog endpoint. But
`GET /agents` already advertises the pairing: `AgentRosterRead` carries
`credential_provider` and `credential_kinds` per harness, and
`services/agents.py:165` builds a row for **every** `native_agent_definitions()`
entry regardless of what the caller has stored. So the roster is a real,
caller-independent answer to "which provider/kind pairs are worth entering",
available today.

That makes the form derivable rather than hardcoded, and it is the switch
rather than the migration: when a provider is added server-side and wired to a
harness definition, the form gains the row with no web change.

**One landmine.** `credentialProviderWireSchema` is a strict
`z.enum(["anthropic","openai","google","openrouter"])` used inside
`agentRosterWireSchema`. A provider the server adds would fail that parse and
**break the whole agents page** rather than appear. Widening it is a
prerequisite for the derivation above.

## 4. `antigravity` — not a provider yet

`antigravity-cli` and `antigravity-sdk` exist today as **agent** names
(`models/agent_roster.py:43-44`, `harbor/provider_support.py:587`), both at
`GateKind.UNDETERMINED`. `CredentialProvider`
(`models/credential.py:68`) has exactly four members and antigravity is not
among them. So on today's main the API would refuse
`provider: "antigravity"`, and offering it in the form would be offering a
row the server rejects.

PR 83 (open, not merged) adds the provider plus a 422 naming the wrong-file
mistake and the minting command.

## 5. API gaps to report

1. **No credential-provider catalog endpoint.** `GET /agents` is a good proxy
   but it answers "what do harnesses need", not "what will
   `POST /settings/credentials` accept" — and those can differ. A
   `GET /settings/credentials/providers` returning provider, kinds, secret
   shape (`paste` vs `file`), and a hint would remove the last hardcoded table.
2. **Secret shape is not advertised.** Nothing tells the client that
   `openai/oauth_subscription` is a JSON file while `openrouter/api_key` is a
   line of text. The UI has to know it, so it is a table in the web app.
3. **`health` has no machine-readable expiry horizon.** `expiring_soon` is
   computed server-side against a threshold the client cannot see, so the UI
   can say "expiring soon" but not "in 6 days" without recomputing from
   `expires_at` and guessing the same threshold.
