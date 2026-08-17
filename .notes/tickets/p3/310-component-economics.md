---
id: 310
title: Component economics — attribution, credit, and the paid flag
spec: "§8.4, §8.8, VISION_RFC §5, §7 item 2, §8.1"
depends_on: [201, 307]
estimate: M
---

## Context
The vision names a component economy as an expansion path (§7 item 2): "As the registry grows,
environment components and agent harnesses become products in their own right — open-source
with paid support, or licensed — creating income for builders who never write a single task."
It also states the principle the ledger has to honor: "Component and harness authors earn from
what's built on their work… everyone in the chain makes money only when a lab gets data it
accepts."

§8.4 carries a "free/open-source vs paid flag per component (paid mechanics post-prototype)",
and the schema is already there — `is_paid` and `price_usd_cents`
(`services/api/src/ge_api/db/tables/catalog.py:239`) plus a `paid_component_has_price`
constraint (`:204`). §8.8's ledger models `contributor_credit` and `platform_fee` with "split
percentages are config, not code".

What is missing is the join: nothing records which components a sold task was built on, so
"earn from what's built on your work" has no data behind it. That attribution edge is this
ticket, and it must exist before any payout logic — a payout computed from a missing join is
worse than no payout.

## Scope
In:
- **Component usage attribution.** When a task version is sealed (§5.3d), record which components
  it used — catalog apps, base image build context, reward-function components, harness —
  resolved to `(component_id, version)` and joined to the task **by digest**, the way diagnostics
  are (§8.4f). Attribution is a property of the bytes, not of a mutable name, so a later version
  that drops a component does not retroactively rewrite who contributed to the one that sold.
- **Credit entries on acceptance and sale.** Extend the ledger's existing kinds rather than
  inventing a parallel scheme: a sale or RFQ acceptance produces `contributor_credit` entries for
  the task author and for component authors per config, plus `platform_fee`. Entries are
  append-only and a correction is a reversing entry — the ledger model documents this
  (`packages/ge-core/src/ge_core/models/market.py:177`).
- **Split configuration, not split code.** §8.8 is explicit. Config names the shares; code reads
  them; changing a share is not a deploy of accounting logic.
- **Paid-component enforcement at resolution time.** An `is_paid` component may be installed and
  used only where an entitlement exists. Free is the default and the common case, and the check
  must be cheap enough not to sit on every build.
- **A contributor-facing earnings view** separating component-derived credit from task-derived
  credit. They answer different questions — "is my app useful" versus "are my tasks selling" —
  and the vision treats them as different businesses.
- **Zero-share is a valid configuration.** Open-source components with no price are the expected
  majority; record the attribution edge anyway, because usage count is the signal that tells a
  contributor their app matters, and it is the only reward most of them will get.

Not in:
- Payments and payouts. §8.8 keeps a processor out of the prototype and the ledger is designed so
  Stripe Connect is later an adapter, not a schema change. `payout` stays a stub.
- Pricing UI or price discovery.
- Task listing and purchase mechanics (P2, §8.1) — this adds the component leg to transactions
  that already flow.

## Acceptance
```
uv run pytest services/api/tests/test_component_economics.py -q
```
passes, including:
- `test_attribution_records_components_at_seal` — a sealed task version lists its components,
  joined by digest.
- `test_later_version_does_not_rewrite_prior_attribution`.
- `test_sale_produces_balanced_entries` — task author credit + component author credits +
  platform fee sum to the sale amount, and the double-entry balance holds.
- `test_split_change_is_config_only` — changing the configured share changes future entries and
  no past ones, with no code change in the test.
- `test_paid_component_without_entitlement_is_refused_at_resolution`.
- `test_free_component_still_records_usage`.
- `test_self_attribution_records_edge_without_credit` — see the spec gap.

```
psql -U ge -d ge -c "select kind, count(*), sum(amount_usd_cents) from ledger_entries group by 1"
```
after a simulated sale shows `contributor_credit` rows for both the task author and the
component author.

## Spec gap
**Nobody has said what a component's share is a share *of*.** §8.8's ledger and §8.1's listings
price a task; the vision says component authors "earn from what's built on their work" without
naming the base. Three readings give very different businesses: a share of each sale of a task
using the component, a share of the platform's take only, or a flat license fee at install.
Propose the first, deducted from the platform's take before the contributor's — so adding a
component never reduces the task author's income and therefore never discourages using one —
and write it into §8.8. This is a business decision and belongs to DJB, not to whoever
implements the ledger rows.

Second: **usage-based attribution has an obvious self-dealing surface** the spec does not
acknowledge. If credit follows component usage, a contributor can publish a trivial component
and use it in every task they author. Propose that self-attribution — component author and task
author being the same principal — records the edge but produces no credit entry, and put the
rule wherever the splits live so it is config-visible rather than buried.

## Notes
- `LedgerEntry` and `CostAttribution` are at `services/api/src/ge_api/db/tables/ledger.py:30`
  and `:71`; `LedgerEntryKind` at `packages/ge-core/src/ge_core/models/market.py:169`. All five
  kinds already exist — this ticket adds no new kind.
- `AccessGrant` (`db/tables/market.py:108`) carries provenance (`purchase | sample |
  rfq_delivery`) and is the model to imitate for entitlement: task-granular, with provenance,
  never a boolean.
- The `paid_component_has_price` and `price_non_negative` constraints already exist
  (`catalog.py:204-211`); do not re-check them in application code.
