---
type: adr
title: "ADR-0013: Self-Service CLI Keys Expire, Need OIDC and a Push-Capable Role"
description: "Users make their own `ge` CLI keys in Settings: browser session only, OIDC deployments only, push-capable roles only, every key expiring within a year (90 days unless chosen) except a workflow's, which lasts until revoked; the API caps each user at two uploads at once on routes that take deps.upload_slot (not a harness or MCP push, nor a live workflow batch), per process, which is the whole service while it runs as one process."
resource: "services/api/src/ge_api/services/api_keys.py"
tags:
  - adr
  - identity
  - security
  - api-keys
timestamp: "2026-10-12T11:52:41.771075+00:00"
status: stable
sources:
  - "services/api/src/ge_api/services/api_keys.py"
  - "services/api/src/ge_api/routers/settings.py"
  - "services/api/src/ge_api/deps.py"
  - "services/api/src/ge_api/schemas.py"
  - "web/src/app/(app)/settings/api-keys.tsx"
  - "web/src/lib/api-transport.ts"
  - "packages/ge-core/src/ge_core/adapters/factory.py"
  - "infra/main-vm/compose.yaml"
verified:
  - by: "claude/upload-targets-lock"
    at: "2026-10-12T11:52:41Z"
    details: "Target reads (2026-10-12): decision 6 (two uploads at once per user) still describes deps.upload_slot, whose behaviour is unchanged by the shared _hold_slot; the new target_slot is a separate counter for target reads, which are not streaming uploads."
    method: "Read decision 6 and the alternatives line on upload slots against deps.upload_slot, _hold_slot and target_slot: two slots per user id, 429, kept in the API process. The rest of the note was not re-read."
    status: pass
  - by: "claude/in-app-plugins"
    at: "2026-10-11T17:38:32Z"
    details: "Attestation only (in-app plugins, 2026-10-11): no text changes; in-app analysis now mints no key, and the settings router gains admin-only plugin routes."
    method: "Read the upload-route line naming analyses; publishing still takes the upload slot, the launch takes none, and no plugin route touches api_keys. Not re-read otherwise."
    status: pass
  - by: "claude/ge-analyze"
    at: "2026-10-11T02:00:00Z"
    method: "ge-analyze (2026-10-10): read the upload-slot sentence against routers/analyses.py and test_upload_slots.py."
    details: "ge-analyze (2026-10-10): the upload-slot list says analyses, now published to a round, run group or jobs through POST /analyses as well as the round route; both hold a slot (test_upload_slots)."
    status: pass
  - by: "claude/task-orgs"
    at: "2026-10-10T23:44:58Z"
    method: "Attestation only: schemas.py gained OrgRead and its request bodies, and openapi.json the /orgs routes; this ADR describes API key schemas and routes, which are unchanged."
    status: pass
  - by: "claude/self-service-api-keys"
    at: "2026-10-09T21:30:00Z"
    method: "Written with PR 791: each decision read against the code that enforces it (ApiKeyCreate, create_api_key with durable_keys_accepted and Contributor, issue_own_key's advisory lock and caps, list_own_keys, deps.upload_slot, the bridge's isUpload and body cap) and the tests that pin it in test_api_keys_self_service.py, test_api_keys.py, test_upload_slots.py, api-keys.test.tsx and api-transport.test.ts."
    details: "New ADR recording the self-service key decisions previously carried in code comments."
    status: pass
related:
  - "okf/runbooks/workos-auth-foundation.md"
  - "okf/runbooks/workos-identity-lifecycle.md"
  - "okf/architectures/security-threat-model.md"
  - "okf/adrs/adr-0010-invite-only-hosted-dev.md"
  - "okf/adrs/adr-0011-main-vm-hosting.md"
  - "okf/adrs/adr-0079-live-agent-tracing.md"
depends_on:
  - "okf/runbooks/workos-auth-foundation.md"
---

# ADR-0013: Self-Service CLI Keys Expire, Need OIDC and a Push-Capable Role

## Status

Accepted.

## Date

2026-10-09

## Context

The `ge` CLI (`ge auth`, `ge push`) authenticates with an API key. Until PR 791 only an
operator could issue one, with `ge-ingest users api-key issue` on the host. Users need to
make, see and revoke their own keys, and a key can do much of what its owner can, so a key
made too freely is the easiest way into an account. Three facts bound the design:

- WorkOS access tokens carry `sub`, `sid`, `iat` and `exp` only (the token check, which
  STA-1061 slice 1.17 left to a build that signs people in, requires exactly those).
  `iat` is when the token was last refreshed, not when the user signed in, so
  the API cannot tell a fresh sign-in from a long-lived or replayed session.
- The `dev_header` identity backend (local development) keeps its own guessable
  `<prefix><user>` keys and never reads the `api_keys` table (`factory.build_identity_provider`).
- Uploads stream into a reader of their own per API process (`bundle_stream.ARCHIVE_READERS`,
  bundle and source uploads; eight shared ones until 2026-10-29), and production runs one
  uvicorn process (`infra/main-vm/compose.yaml`).

## Decision

The profile-completion requirement also applies to key management and key-authenticated
application requests. In OIDC deployments an incomplete account must first save its first
name, last name and LinkedIn through Settings → Profile; `/identity/current` remains
available for CLI identity lookup. This applies to existing keys as well as new ones.

1. **Browser session only.** The Settings key routes refuse any request whose bearer carries
   the key prefix (403, `deps.require_session`), so a leaked key cannot make or revoke keys.
2. **Every key expires, except a workflow's.** A Settings key lasts 90 days unless the user picks 1 to 365;
   "never", 0 and anything past a year are refused (422). The operator CLI keeps its own
   optional expiry, and keys already issued keep theirs. A key made for a workflow (decision 8)
   has no expiry and lasts until it is revoked, so a workflow's live traces never stop on a
   date (2026-12-24); the create route ignores a number of days sent with a `workflow_id`.
   Migration `c3d58f1a7e40` cleared the date on the live workflow keys made for 90 days. Their
   model access through the gateway still ends on the old date, as LiteLLM keeps its own.
3. **OIDC deployments only.** On a `dev_header` deployment the create route refuses with 409,
   because that backend would never accept the key. The operator CLI already refused there.
4. **Push-capable roles only.** Creating a key needs the role `ge push` needs (contributor, or an
   admin); a lab account gets 403 and the page hides the create form. Listing and revoking
   stay open to every role, so anyone can revoke a key an operator issued them.
5. **Five keys an hour.** Counted under a per-user advisory lock, so concurrent creates cannot
   pass the limit (429). The ten-live-key cap was removed on 2026-11-09 because no incident or
   measurement required it. The list shows live keys only; every create and revoke stays in
   `api_key_events`.
6. **Two uploads at once per user.** `deps.upload_slot` holds one of two slots per user id on
   every streaming upload route (bundles, the start sheet of unsent files since STA-1574, skill overlays and analyses; Skill2Env sources
   until that route was removed on 2026-11-21),
   whatever key or session the user presents. The harness and MCP catalogue pushes are the
   exception: they take no slot since STA-489 (2026-12-12, no recorded incident). Live
   workflow batches (STA-1139) take none either, since one user's sessions send at once.
   State Pack uploads (STA-2092) stream to the refinement service without taking a slot. The web
   bridge does not add a concurrency count or a body-duration deadline in front of the slot
   (STA-499, 2026-12-12). The count lives in the API process, so it is service-wide only
   while the API runs as one process.

7. **The same key calls models (2026-11-09).** A key made after this date also reaches every API
   key its owner saved, through the gateway (`okf/architectures/platform-gateway.md`). The text
   exists only at creation, so a key made earlier must be made again to reach models. The operator
   CLI sets its keys up the same way. The Settings > API keys page names this use in one short line, and a
   "How to use a key" button opens the guide (2026-11-14, #1795). How to call a model with a key is
   written once, in the guide's Call models section. Key creation omits the gateway
   address when the configured URL has an invalid explicit port. **I have copied it** hides the
   new key and also resets the page's create request, which held it (2026-12-23, STA-1215).

8. **Optional workflow mapping (2026-12-22, STA-1138, ADR-0079).** `POST /settings/api-keys`
   accepts an optional `workflow_id` referencing a `trace_folders.folder_id` owned by the
   caller (verified under `FOR KEY SHARE`; unowned or missing ids return 404). A key maps
   to at most one workflow, set only at creation, while a workflow may have multiple keys.
   Deleting the workflow revokes its keys in the same transaction, each with its "revoked"
   event (2026-12-24, STA-1417); until then the key stayed active as an ordinary SE key. Of
   the live
   write routes (STA-1139), `POST /workflows/{workflow_id}/batches` accepts only a key
   mapped to that workflow (`key_opens_workflow`), and `POST /workflows/{workflow_id}/end`
   also accepts the owner's browser session.
   [State Pack uploads](adr-0132-eval-library-artifacts.md) accept a browser session
   or a live key with push access and no workflow mapping.
   `GET /settings/api-keys` returns rows selected by
   `_live_key_at` (`services/api/src/ge_api/services/api_keys.py:93-98, 255-272`):
   `revoked_at IS NULL` and (`expires_at IS NULL` or `expires_at > now`). Zero's
   `apiKeys.own` query (`services/zero/src/queries.ts:809-812`, `schema.ts:90-95`)
   includes owner rows with `workflow_id`, including revoked and expired rows, so workflow
   views filter by `workflow_id` without a separate folder key route.

## Alternatives considered

- **Fresh sign-in before issuance** (step-up: send the user back through WorkOS and accept the
  create only within minutes of it). This is the real answer to a replayed session minting a
  key. Deferred: the token has no `auth_time`, so the bridge would first have to record when
  each user last signed in. Decision 2 bounds the damage meanwhile: a replayed session can
  mint at most a key that dies within a year, or a workflow key, which only a revoke ends.
- **Accept stored keys on `dev_header`** by wrapping that backend in `ApiKeyIdentity`. Refused:
  its guessable `<prefix><user>` keys share the prefix and would be routed to the stored-key
  table, where they fail.
- **Shared upload-slot state** (a database or Redis lease per upload). Not needed while the API
  is one process; adding a second process means moving the slots to shared state (each
  upload has its own bundle reader since 2026-10-29).

## Consequences

- A key on a laptop stops working within a year at most, and users make a new one in Settings.
- A leaked workflow key works until its owner revokes it in Settings or deletes its workflow,
  which revokes it (decision 8).
- Local `dev_header` stacks cannot make Settings keys; the dev backend's own keys serve there.
- A second API process or replica, by workers or by scaling, must first move upload slots to
  shared state, or each process grants its own two slots per user.
- Step-up sign-in stays open; when WorkOS exposes `auth_time`, or the bridge records sign-in
  time, it can replace decision 2's bound.
