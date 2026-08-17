---
id: 402
title: Principals come from Postgres — provisioning, capabilities, API keys
spec: "§7 identity seam, §7.1 category B, §1.3, §6.2"
depends_on: [401]
estimate: L
---

## Context
This is the ticket the D2 promise actually costs. Every principal in the system today is a
literal in a Python module. `DevHeaderIdentity` builds its four fixtures at construction
(`dev_identity.py:32-44,63`) and `principal_for` is a dict lookup (`:93`). The `users`,
`user_capabilities`, `identities`, and `contributors` tables are modelled correctly and are
**written by nothing outside `testing.py`** — `services/api/src/ge_api/testing.py:131-142` is
the only INSERT into `users` in the repo.

That matters more than it sounds, because `tasks.contributor_id` is
`ForeignKey("users.user_id", ondelete="RESTRICT")` (`db/tables/tasks.py:107-112`), and the
same pattern repeats in `review.py:60`, `market.py:54,201,321`, and `grading.py:86`. The
first real person who signs in through 401's adapter and authors a task gets a foreign key
violation, because nobody ever created their row.

So the honest answer to "is adding auth later hard?" is: the *seam* saved us a refactor, and
this ticket is the work it did not save us. It is a table-backed principal store, a
provisioning policy, and an API-key store — none of which exist in any form.

## Scope
In:
- A `PrincipalStore` behind the port boundary: resolve `(provider, subject)` → `Principal`,
  loading role from `users` and capabilities from `user_capabilities`. `OidcIdentity` and
  `DevHeaderIdentity` both consume it; the fixtures become seed rows, not a dict.
- **Just-in-time provisioning, with an explicit policy.** A verified token for an unknown
  subject creates `users` + `identities` in one transaction. Decide and state in the PR: what
  role a new user gets (recommend `contributor`, `is_active = true`, zero capabilities), and
  whether provisioning is open or invite-gated. Do not default to open silently.
- Race safety: two concurrent first requests from the same subject must produce one user.
  `INSERT … ON CONFLICT DO NOTHING` on `identities`' composite key, then re-read.
- **API keys become a table.** `ge-sk-` keys are currently derived as
  `prefix + user_id` (`dev_identity.py:69-72`) and are guessable on purpose. Replace with an
  `api_keys` table storing a hash (argon2id or scrypt — never the key), `user_id`, label,
  `created_at`, `last_used_at`, `expires_at`, `revoked_at`. Issue and revoke endpoints.
- The port problem: `IdentityProvider.principal_for` and `authenticate` take no session
  (`ports/identity.py:86,94`), so a DB-backed provider must own its own sessionmaker. Pick
  one — inject a sessionmaker at construction (recommended; matches `JobService`) or widen the
  protocol — and say why in the PR. Do not reach for a global.
- Backfill: a migration seeding the four dev principals as real rows so local development and
  the existing test corpus keep working.

Not in:
- Token verification (401).
- Removing the dev header from the contract (403).
- Contributor standing, reputation, or the qualifying-contributor gate (§8.3, P3).
- Org/team membership. There is no tenant entity yet; see 411.

## Acceptance
```
uv run pytest services/api/tests/test_principal_store.py -q
```
covers: an unknown verified subject provisions exactly one user and one identity; two
concurrent authenticates for the same subject produce one `users` row (run them with
`asyncio.gather` against real Postgres, not mocked); a second provider subject can be linked
to an existing `user_id` and both resolve to the same principal; capabilities load from
`user_capabilities` and an admin passes `Principal.has` for a capability it was never granted.

```
uv run pytest services/api/tests/test_api_keys.py -q
```
covers: an issued key authenticates once and its plaintext is never stored (assert the column
does not contain the key); a revoked key 401s; an expired key 401s; `prefix + user_id` no
longer authenticates anything.

```
psql -U ge -d ge -c "insert into tasks (…, contributor_id) values (…, 'never-provisioned')"
```
still fails on the FK — that constraint is correct and stays. The regression test is that the
API path can no longer reach it: a request from a freshly-verified token authors a task and
succeeds end to end.

## Spec gap
§7 specifies the identity seam and §7.1 specifies the tables, but **no provisioning path is
specified anywhere** — not in the spec, not in the repo. The spec assumes users exist. It
should say who creates them, on what trigger, with what default role, and whether signup is
open. Amend §7 with the policy this ticket lands.

`api_keys` is also unspecified: §7 says "API-key auth (`rls-sk-` pattern) is ported for
CLI/CI use since it's already provider-independent", but §7.1 lists no table for it, and the
repo's implementation is a derivation from `user_id` with no storage at all.

## Notes
- Tables, already correct and unused by production code:
  `services/api/src/ge_api/db/tables/identity.py:36` (`User`), `:61` (`UserCapability`),
  `:83` (`Identity`), `:107` (`Contributor`).
- The only writer today: `services/api/src/ge_api/testing.py:119-155`.
- FKs that make provisioning load-bearing rather than tidy: `db/tables/tasks.py:107`,
  `review.py:60`, `review.py:111`, `market.py:54`, `market.py:201`, `market.py:321`,
  `grading.py:86` — all `RESTRICT`.
- `identity.py:86` names exactly the right reason the split exists (rl-studio put Clerk's
  subject *in* `user_id`). Keep that; it is the part of the design that pays off here.
