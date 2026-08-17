---
id: 409
title: `credential_source` — BYO tiers, and the eligibility check that has no home
spec: "D14, §5.3c, §5.5, §8.4j"
depends_on: [408]
estimate: M
---

## Context
§5.3c settles the credential model in three tiers — platform-metered, BYO subscription, BYO
API key — and states the rule that makes it safe: **BYO is self-testing only.** RFQ
deliveries, catalog sample generation, and every benchmark run stay platform-metered, and
"the run record's `credential_source` enforces this — a trial with `byo_*` provenance is
ineligible for delivery or benchmark inclusion, checked at submission rather than trusted."

`credential_source` does not exist. `rg -n credential_source` over the whole repo returns
nothing; `cost_attribution` has `litellm_key` and no provenance column
(`db/tables/ledger.py:96-117`). The P0 README already flagged this as spec gap 3 and said 013
would add the column and that "the check has no home yet". The column is still absent, and so
is the home.

This is not a cloud port swap. It is the policy half of metering, and it belongs in this wave
because the moment runs cost real money, the difference between "who paid for this trial" and
"can we sell what it produced" becomes a legal question rather than a bookkeeping one.

## Scope
In:
- `credential_source` on `cost_attribution` and on the trial record: an enum
  (`platform | byo_subscription | byo_api_key`), not free text, not nullable once backfilled.
  Category B — real column, real enum (§7.1).
- A credential vault per §8.4j's rules, applied to run submission as well as authoring:
  injected at container start as env vars, never baked into an image, never written to a
  bundle, never persisted in a trajectory.
- **Scrubbing that keys on shape, not substring.** §8.4j is explicit that Harbor's own scrubber
  string-replaces sensitive values everywhere, so a short value like `"1"` corrupts every
  artifact containing that digit. Refuse to register any credential under ~8 characters, and
  scrub by token pattern. Test both halves.
- The eligibility check, given a home at last: a trial with `byo_*` provenance cannot be
  attached to an RFQ delivery, a catalog sample, or a benchmark suite. Enforced in the service
  layer with a database constraint behind it — a UI-only check is not a check.
- Per-agent credential plumbing, which Harbor already implements and we only have to select:
  `CLAUDE_FORCE_OAUTH` + `CLAUDE_CODE_OAUTH_TOKEN` for `claude_code`, `auth.json` injection for
  `codex` (§5.3c, verified in Harbor's `agents/installed/`). Our job is choosing which env vars
  the run gets, not writing an integration.
- Compute-only metering for BYO tiers: record tokens and compute, mark spend externally borne,
  skip the platform margin (§5.3c).

Not in:
- The authoring container itself (D22/§8.4j is P2+). This ticket covers credentials for
  *runs*; the same vault serves both, and building it here is why the later ticket is small.
- Provider licensing verification. §5.3c owes direct confirmation of each provider's
  subscription terms and lists Gemini as unresearched. That is a legal task, not an
  engineering one — but the eligibility gate must be *able* to express a per-provider
  restriction, so model it as data rather than an `if`.

## Acceptance
```
uv run pytest services/api/tests/test_credential_source.py -q
```
covers: a platform-metered trial is deliverable; a `byo_subscription` trial is refused at RFQ
delivery with a message naming the reason; the same trial is refused at benchmark-suite
inclusion; the refusal holds when the service layer is bypassed and the row is inserted
directly (the constraint fires).

```
uv run pytest packages/ge-core/tests/test_scrubber.py -q
```
covers: an 8-character-plus token is redacted from a trajectory; a 1-character value is
**refused at registration** rather than redacted; a trajectory containing the digit `1` is
unchanged.

```
psql -U ge -d ge -c "select credential_source, count(*) from cost_attribution group by 1"
```
returns rows with no nulls after the backfill migration.

## Spec gap
Two, both inherited from P0's list and neither closed:

1. §5.3c says the check happens "at submission" but no submission path is specified. §4 lists
   `ng task submit` with no server contract, and the P0 README deliberately left it out of that
   wave. Somebody has to own it; this ticket proposes the service layer plus a constraint, and
   the spec should record where.
2. §7.1 lists `cost_attribution` under category B but does not enumerate its columns, so
   `credential_source` was specified in prose (§5.3c) and never landed in the schema sketch.
   Amend §7.1.

## Notes
- `services/api/src/ge_api/db/tables/ledger.py:96-117` — `cost_attribution` as it stands.
- `services/api/src/ge_api/services/results.py:145,198,218,298` and
  `services/worker/src/ge_worker/store.py:61` — every place `litellm_key` is threaded, which is
  exactly where `credential_source` needs to travel beside it.
- `packages/ge-core/src/ge_core/adapters/local_runner.py:87-96` — where a BYO credential would
  be injected, and where 408 is already changing the env handling. Coordinate; do not land two
  competing rewrites of `_child_env`.
- P0 README "Gaps found in the spec", item 3, is this ticket's ancestor.
