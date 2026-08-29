---
okf_summary_path: okf/architectures/oidc-byok-vaulting.md
---

> **OKF summary:** [`okf/architectures/oidc-byok-vaulting.md`](../okf/architectures/oidc-byok-vaulting.md)
> This legacy document remains the complete reference until migration is verified.

# Report — credential entry in the GUI

Branch `feat/ui-credentials` off `f2f192d` (origin/main). Three commits, not
pushed. Survey: `.superpowers/credentials-survey.md`.

## The finding that shaped the work

**A credential GUI already existed.** Ticket 101 shipped a working vault at
`/settings` — list, add, revoke, masked hints, unusable-with-reason. So this
was not "build one"; it was "find why it does not yet let a user enter every
credential the platform accepts". Rebuilding it would have been the defect.

Four things it was missing, all of them things the API already supports:

1. **`health` was parsed and thrown away.** `client.ts` read
   `health: z.string()` off the wire and `credentialFromWire` never mapped it;
   `Credential` had no such field. The server derives six states on every read
   (`valid`, `expiring_soon`, `expired`, `revoked`, `unsupported`, `unknown`)
   and **none reached the screen.**
2. **`expiresAt` was mapped and never rendered.**
3. **No file upload**, even though the form's own hint said *"Contents of
   ~/.codex/auth.json"* — it knew the secret was a file and still made you
   open it and copy it out.
4. **The provider list was hardcoded** in three places.

## What is built

- **Health and expiry on every row.** `CredentialHealth` added to the contract
  and mapped; a tone-coded chip per state plus an "expires in N days" line.
  `expiring_soon` and `unknown` are runnable (`RUNNABLE_HEALTH`), so they read
  as notable rather than broken — collapsing six states into one boolean at the
  last step would throw away the whole reason the server returns six.
- **Providers derived from the API, not a table.** `GET /agents` already
  advertises `credential_provider` + `credential_kinds` per harness for **every**
  native definition regardless of what the caller has stored
  (`services/agents.py:165`). `providerOptionsFromRoster` reads it. This is the
  switch rather than the migration: a provider added server-side and wired to a
  harness appears with no web change.
- **Unknown providers degrade instead of disappearing.** A provider with no
  descriptor renders under its own name with a generic paste field. An empty
  roster renders "the server advertises no credential-backed harness" — **not**
  a hardcoded fallback list, because offering a provider the server would refuse
  is worse than offering none.
- **File upload for token-file providers.** `openai/oauth_subscription` now
  offers a picker (`accept=application/json`); the file is read with
  `File.text()` in the browser straight into the secret field, and reaches
  exactly one request. Paste still works alongside it. Changing provider or
  kind clears the loaded file so a stale secret cannot be submitted against the
  wrong pair.
- **Refusals rendered verbatim and prominently.** The API's message goes into a
  bordered `role="alert"` at 12.5px, not small grey text — with any echo of the
  just-typed secret replaced by `[redacted]`.
- **Revoked credentials are viewable.** A "Show revoked (N)" toggle; a revoked
  row never offers a second Revoke.

## The one fragility I had to fix to get here

`credentialProviderWireSchema` was a strict
`z.enum(["anthropic","openai","google","openrouter"])` — and it is reached from
`agentRosterWireSchema`, not just the credential list. A provider added
server-side would have failed that parse and **taken the whole agents page
down** rather than showing up. It is now `z.string().min(1)`, with
`KnownCredentialProvider` kept for autocomplete and the descriptor table.
`health` uses `.catch("unknown")` for the same reason.

## Works today vs. activates on PR 83

**Today, against main:** everything above, for `anthropic`, `openai`, `google`,
and `openrouter` — the four members of `CredentialProvider`
(`models/credential.py:68`). OpenRouter is the S4-acceptance path and is
API-key-only on the server (`services/agents.py:302`); the form now offers only
`API key` for it rather than an OAuth pair the API would refuse.

**Only once PR 83 merges:** the **antigravity row**. Today `antigravity-cli`
and `antigravity-sdk` exist as *agent* names
(`models/agent_roster.py:43-44`) at `GateKind.UNDETERMINED`, and `antigravity`
is **not** a `CredentialProvider` — the API would refuse it. I deliberately did
**not** add it to a client-side list. When PR 83 adds the provider and wires it
to those harness definitions, the roster advertises it and the row appears with
no web change; a test pins exactly that
(`"offers a provider it ships no descriptor for, under the server's own name"`).
Two follow-ups when it lands: add an `antigravity` descriptor (label, glyph,
and `entry: "file"` if its secret is a bundle) so it gets a real hint instead of
"Paste the credential"; and confirm PR 83's 422 renders as expected — a test
already asserts a message of exactly that shape ("names the wrong file AND the
minting command") renders verbatim in the alert.

## API gaps

1. **No credential-provider catalog endpoint.** `GET /agents` is a good proxy
   but answers "what do harnesses need", not "what will
   `POST /settings/credentials` accept" — those can differ. A
   `GET /settings/credentials/providers` returning provider, kinds, secret
   shape, and hint would remove the last hardcoded table.
2. **Secret shape is not advertised.** Nothing tells the client that
   `openai/oauth_subscription` is a JSON file and `openrouter/api_key` is a line
   of text. That table lives in `lib/credential-catalog.ts` because it has to
   live somewhere; it belongs in gap 1.
3. **`health` carries no expiry horizon.** `expiring_soon` is computed against a
   server-side threshold the client cannot see, so the UI can say "expiring
   soon" *or* recompute days from `expires_at`, but cannot make them agree.
   The chip is always the server's word and the day count only informs the
   sentence beside it.

## Verification

Pinned Node 24 (`.nvmrc`). On Node 26 the pre-existing suite fails on
`window.localStorage`, unrelated to this branch.

```
$ ./node_modules/.bin/tsc --noEmit && ./node_modules/.bin/eslint
TYPE + LINT GREEN

$ ./node_modules/.bin/vitest run
 Test Files  41 passed (41)
      Tests  728 passed (728)
```

Base was 700 across 40 files; this branch adds **28 tests** — 16 in
`lib/credential-catalog.test.ts`, 12 in the vault module.

One of them caught a real bug in my own code: `Math.floor` on a negative rounds
*away* from zero, so a single expression reported a token that expired 25 hours
ago as "expired 2 days ago". Each side now floors its own magnitude.

## Concerns

- **The roster is a proxy, not the authority.** If a provider is accepted by
  `POST /settings/credentials` but wired to no harness, the form will not offer
  it. That is the safe direction (never offer what will be refused) but it is
  not the same question — gap 1 closes it properly.
- **The vault now depends on `GET /agents`.** `useVault` deliberately does not
  gate `isLoading` on the roster, so a slow or failing roster cannot hide
  credentials the user already stored; the form falls back to its empty state.
  Worth knowing that an agents outage makes *adding* unavailable while
  *listing* keeps working.
- **`ResourceMap` gained `agentRoster`**, which touches the shared module
  contract. Only the vault requires it, and `registry.test.ts`'s exhaustive key
  map was updated, so nothing else changes behaviour.
- **The 8-character precheck still short-circuits the server.** Deliberate — the
  message names the scrubber and the server refuses independently — but it does
  mean a server 422 for a *short* secret is unreachable from this form. Any
  other 422, PR 83's included, reaches the alert intact.
