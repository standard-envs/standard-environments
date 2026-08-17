---
id: 209
title: Ledger postings and contributor compensation — the mechanism, not the numbers
spec: "§8.8, §8.1 (purchase), §8.2 (credit on acceptance), VISION_RFC §5"
depends_on: [204, 206]
estimate: M
---

## Context
`ledger_entries` is double-entry, append-only in the database
(`services/api/src/ge_api/db/tables/ledger.py:30`, trigger name at `:126`), grouped by
`transaction_id` so a purchase's payment, fee, and contributor credit can be read — and
reversed — together. Accounts are opaque strings (`user:<id>`, `platform:fees`,
`external:stripe`) so a new account type never needs a migration. `LedgerEntryKind` already
names all five events: `purchase`, `rfq_acceptance`, `contributor_credit`, `platform_fee`,
`payout`.

Nothing writes to it. There is no posting service, no balance query, no split configuration,
and no caller — 204's acceptance and 206's purchase both need one and neither can have it yet.

VISION_RFC §5 is deliberate about the economics: "Contributors are compensated per accepted
task, with the platform taking a share of the sale — the exact split is a design decision
we'll set with early participants, not in this document." So this ticket builds the mechanism
and **hard-refuses to pick numbers**: the split is configuration with no default that implies
a rate, and a posting attempted without a configured split is an error, not a silent 100/0.

## Scope
In:
- `services/ledger.py` with one entry point, `post(kind, transaction)`, taking a set of legs
  and refusing anything unbalanced. Sum of debits equals sum of credits per `transaction_id`,
  asserted in the service and in a test that tries to post a lopsided transaction.
- Split configuration in `ge_core.config` (`SplitSettings` alongside the existing
  `StorageSettings` / `MeterSettings` group): platform share, contributor share, and a
  component-author share for §8.4's "component and harness authors earn from what's built on
  their work". **No default values that constitute a rate** — unset means posting refuses with
  "no split configured", which is the honest behaviour for a number nobody has agreed.
- The three posting flows, each idempotent per its source row so a retried webhook or a
  double-clicked button cannot double-credit:
  - Purchase (206): buyer → platform, then platform → contributor and platform → fees.
  - RFQ acceptance (204): the obligation recorded at acceptance, with the
    `agreed_price_usd_cents` from the submission.
  - Payout: a stub kind that moves a contributor balance to `external:*` and settles nothing.
- Reversal: `reverse(entry_id, reason)` writing a compensating entry with
  `reverses_entry_id` set. A correction is never an edit — the trigger already makes that
  true; this gives it the supported path so nobody reaches for `UPDATE`.
- Balances and earnings as **derived reads**, never a stored column: contributor earnings,
  platform fees, and per-lab spend are `SUM` over entries. A cached balance is a second
  source of truth for money, which is the one place it is least affordable.
- `GET /earnings` (contributor: own; admin: any) returning credited, paid, and outstanding,
  each traceable to its entries.

Not in:
- Any payment processor. §8.8 says the ledger is designed so adding Stripe Connect later is an
  adapter, not a schema change; this ticket must not make that untrue, and must not implement
  it either.
- Setting the actual percentages. Config surface only.
- Metered run charges. `cost_attribution` (`db/tables/ledger.py:71`) records model spend and
  compute per trial and is a different flow — billing a contributor's self-testing balance
  (§5.5) is execution-wave work, not marketplace settlement.
- Tax, invoicing, currency other than USD cents.

## Spec gap
**Compensation has a trigger nobody has named.** VISION_RFC §5 says "acceptance, not effort,
is what gets paid" and also "everyone in the chain makes money only when a lab gets data it
accepts". Those are two different moments for a catalog-channel task: acceptance happens at
review, and a lab getting data happens at sale, possibly never. §8.2 says accepted RFQ tasks
"credit the contributor in the ledger" — clear for the RFQ channel — and §8.1 says nothing
equivalent for the catalog channel. This ticket implements: RFQ acceptance credits at
acceptance; catalog credits at sale. Both are defensible, the pair is inconsistent-looking,
and it should be stated in the spec rather than inferred from this code.

**Double-crediting is available and unaddressed.** A task delivered against an RFQ can later
be listed in the catalog and sold again, and nothing in the schema stops the same work being
paid twice under two license terms. Exclusive licensing would be the natural control and its
semantics are themselves undefined (205). Until both are settled, this ticket records the
listing's and RFQ's ids on the entries so the double-credit is at least *detectable*, and
adds a test that documents the hole.

## Acceptance
```
uv run pytest services/api/tests/test_ledger.py -q
```
passing, including:
- `test_unbalanced_transaction_is_refused`.
- `test_posting_without_configured_split_is_refused` — the no-default rule, asserted.
- `test_purchase_posts_buyer_platform_contributor_and_fee_legs_under_one_transaction`.
- `test_rfq_acceptance_credits_agreed_price`.
- `test_posting_is_idempotent_per_source_row` — the same purchase posted twice yields one
  transaction.
- `test_entries_are_append_only` — an `UPDATE` raises (the existing trigger,
  `LEDGER_APPEND_ONLY_TRIGGER`), and `reverse()` is the supported alternative.
- `test_reversal_nets_a_balance_to_zero`.
- `test_earnings_are_derived_not_stored` — asserts no balance column exists on `contributors`
  that this code writes.
- `test_rfq_delivered_task_later_sold_is_detectable` — the documented double-credit hole.

```
psql -U ge -d ge -c "select transaction_id, sum(case when debit_account like 'user:%' then -amount_usd_cents else amount_usd_cents end) from ledger_entries group by 1"
```
returns no unbalanced transaction after the suite runs.

## Notes
- Table and its constraints: `db/tables/ledger.py:30` — `amount_non_negative`,
  `accounts_differ`, `ref_type_and_id_together`, indexes on `transaction_id` and both account
  columns. `reverses_entry_id` at `:66`.
- Trigger constant and the argument for it living in the migration: `db/tables/ledger.py:119`.
- Domain enum: `packages/ge-core/src/ge_core/models/market.py:169` (`LedgerEntryKind`).
- Config pattern to follow: `packages/ge-core/src/ge_core/config.py:130` (`Settings`), with
  the nested settings groups above it and `GE_`-prefixed env vars.
- Contributor reputation counters already maintained at
  `services/api/src/ge_api/services/review.py:250` — reputation is counts, not money; do not
  let earnings leak into that table.
- Callers: 204 (`decide` acceptance path) and 206 (`purchase` route).
