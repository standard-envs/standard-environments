---
id: 403
title: Get the dev header out of the API contract and the browser
spec: "D2, §6.1, §6.2, §7"
depends_on: [401, 402]
estimate: M
---

## Context
The identity seam kept the header out of *route logic* and then published it in the *API
contract*. `get_current_user` declares `x_dev_user: Annotated[str | None, Header()]` purely
so it appears in OpenAPI (`deps.py:107-111`, with a comment saying so), and it does:
`services/api/openapi.json` carries `"name": "x-dev-user"` on **20 of 22 operations**. The
frontend generates its types from that document, so the dev header is a parameter on every
generated client method. Deleting it is an API-contract change and a `mise openapi` regen —
which is exactly the class of change repo CLAUDE.md rule 5 says to warn about.

The browser side never connected at all. `web/src/lib/identity-store.ts:15-34` holds a
hardcoded preset table in `localStorage` with ids `usr_dev_contributor` / `usr_dev_lab` /
`usr_dev_admin`, which do not match the backend fixtures `dev-contributor` / `dev-lab` /
`dev-admin` (`dev_identity.py:32-44`). They have never had to match, because
`web/src/data/client.ts` resolves fixtures behind a `setTimeout` and issues no HTTP at all
(`client.ts:26-44`). So the web app has an identity system, a role switcher, and capability
gating that the server has never seen.

None of this is a criticism of the seam — it is the bill for D2, itemised.

## Scope
In:
- Remove the `x_dev_user` parameter from `get_current_user`; regenerate `openapi.json` via
  `mise openapi` (or this repo's equivalent) and regenerate the web types. The dev provider
  keeps reading the header from `request.headers` — it just stops being documented.
- Session handling in the web app: an auth callback route, token storage that is not
  `localStorage` for anything bearer-shaped, refresh, and a 401 → re-authenticate path in the
  query client.
- Replace `identity-store.ts`'s presets with the principal the server returns. Keep the role
  switcher **behind a build-time dev flag** — it is genuinely useful for testing capability
  gating (`identity.tsx:10-13` is right about that) and genuinely a privilege-escalation
  button in production.
- Reconcile the two id vocabularies. One set of dev principal ids, defined once, used by the
  backend fixtures, the web presets, and the test seeds.
- A `GET /me` route returning the resolved `Principal` so the client stops deriving identity
  locally. `capabilitiesFor` (`identity.tsx:31`) then maps a server principal instead of a
  preset.
- Wire `web/src/data/client.ts` to the generated client for the routes that exist. Fixtures
  stay for routes that do not.

Not in:
- Building screens. §6.4 gates real frontend work on the design phase; this is plumbing under
  whatever screens exist.
- The module contract (§6.3). `ModuleCapabilities` keeps its current shape — only its source
  changes.

## Acceptance
```
grep -c '"name": "x-dev-user"' services/api/openapi.json
```
prints `0`.

```
cd web && pnpm type-check
```
passes after regeneration — proving no frontend code depended on the parameter.

```
curl -s -H 'X-Dev-User: dev-admin' localhost:8000/me | jq -r .role
```
prints `admin` with `GE_IDENTITY__BACKEND=dev_header`, and the same request with
`GE_IDENTITY__BACKEND=oidc` returns 401.

```
cd web && pnpm test
```
includes a test that a 401 from the API triggers the re-authenticate path rather than
rendering an empty page, and a test that the role switcher is absent from a production build.

## Notes
- The declaration: `services/api/src/ge_api/deps.py:105-119`. Its comment is honest about the
  trade — it was declared *for* the generated client. That decision is what makes removing it
  a contract change rather than a deletion.
- Web identity: `web/src/lib/identity.tsx:31,45,56`, `web/src/lib/identity-store.ts:13-36`.
- Web API seam: `web/src/data/client.ts:1-13` documents the intent ("swapping in the generated
  client is a change to this file only") — this ticket is the test of that claim.
- Backwards compatibility: removing a documented parameter breaks any external caller sending
  it. Nothing external exists yet, which is why this is cheap **now** and expensive later.
  Land it in this wave.
