---
id: 401
title: OIDC identity provider — verify a real token, keep routes ignorant
spec: "D2, §7 identity seam, §1.3, §6.2"
depends_on: []
estimate: M
---

## Context
D2 bought a prototype with no auth on the promise that the seam makes a provider "a swap
rather than a refactor". The seam is real and it is well built: `IdentityProvider` takes
headers rather than a request, `Principal` carries no provider detail, `user_id` is opaque,
and `identities(provider, subject)` exists from day one. That part of the promise holds.

What does not hold is "one adapter and you are done". Three tickets pay that debt: this one
writes the token-verifying adapter, 402 gives it somewhere to look users up, and 403 gets
the dev header out of the API contract and the browser. Splitting them is not ceremony —
each is independently reviewable and 402 is the one with the schema risk.

This ticket is the narrow half: turn a bearer token into a `Principal`.

## Scope
In:
- `OidcIdentity` in `packages/ge-core/src/ge_core/adapters/oidc_identity.py`, satisfying
  `IdentityProvider` structurally like the other adapters (no inheritance).
- JWKS fetch with caching and rotation handling, `iss`/`aud`/`exp`/`nbf` validation against
  `IdentitySettings.oidc_issuer` / `oidc_audience`, and algorithm allowlisting (reject `none`
  and reject HMAC algs outright — a JWKS-keyed verifier that accepts HS256 is a forgery
  oracle).
- Wire `IdentityBackend.OIDC` in `build_identity_provider`, replacing the `NotImplementedError`.
- Keep the API-key path working unchanged. `ge-sk-` keys are provider-independent by design
  and the CLI depends on them; the OIDC adapter must accept both a bearer JWT and a bearer
  API key on the same header, and resolve the key through 402's store.
- Config: `oidc_jwks_url` (optional, discovered from the issuer otherwise), leeway seconds,
  and a `required_claims` list. Add them to `IdentitySettings` beside the two that exist.
- Fail closed. An unreachable JWKS endpoint returns `None` (401), never a fallback principal.

Not in:
- Choosing the provider. §10 item 6 parks that decision; this adapter must work against any
  compliant issuer, and the acceptance uses a local one.
- User provisioning, capability loading, or any database access — that is 402. This adapter
  resolves a token to `(provider, subject)` and asks a `PrincipalStore` for the rest.
- Login UI, session cookies, refresh flows — 403.

## Acceptance
```
uv run pytest packages/ge-core/tests/test_oidc_identity.py -q
```
covers, with a locally-generated keypair and a fake JWKS endpoint: a valid token resolves to
a `Principal`; a token signed by an unknown key is rejected; an expired token is rejected; a
token whose `aud` does not match is rejected; an `alg: none` token is rejected; an `HS256`
token signed with the public key as the secret is rejected; a JWKS fetch failure yields
`None` rather than a principal.

```
GE_IDENTITY__BACKEND=oidc GE_IDENTITY__OIDC_ISSUER=https://example.test \
  uv run python -c "from ge_core.adapters.factory import build_services; build_services()"
```
exits 0 — today it raises `NotImplementedError`.

```
GE_IDENTITY__BACKEND=oidc uv run python -c "
from ge_core.config import Settings; print(Settings().is_local)"
```
prints `False`, and a test asserts `DevHeaderIdentity` is unreachable whenever
`is_local` is `False`.

## Notes
- The seam that works: `packages/ge-core/src/ge_core/ports/identity.py:77` (`IdentityProvider`),
  `:54` (`Principal`), `services/api/src/ge_api/deps.py:105` (`get_current_user` — never reads
  the header value, only declares it).
- The refusal to replace: `packages/ge-core/src/ge_core/adapters/factory.py:56`.
- Settings to extend: `packages/ge-core/src/ge_core/config.py:82` (`IdentitySettings`,
  `oidc_issuer` and `oidc_audience` already stubbed at `:93`).
- **Leak this ticket closes, and one it cannot.** `DevHeaderIdentity` returns
  `dev_default_user_id` when no header is present (`adapters/dev_identity.py:89`, default
  `"dev-contributor"` at `config.py:89`), so an anonymous request today is authenticated as a
  contributor. `OidcIdentity` must have no equivalent. What it cannot close alone is where
  principals *come from*: `dev_identity.py:63` builds them from an in-process dict of four
  fixtures and never touches Postgres. That is 402.
