---
type: adr
title: "ADR-0039: Compute charges post to the ledger from an organization's enrollment"
description: "Each close of a user-paid, priced attempt posts one compute_charge ledger entry, but only for an organization enrolled at or before the attempt's launch; enrollment can never reach into the past."
resource: "services/worker/src/ge_worker/metering.py"
tags: [adr, metering, ledger, organizations, billing]
timestamp: "2026-12-12"
status: stable
sources:
  - "services/worker/src/ge_worker/metering.py"
  - "services/api/migrations/versions/20261212_ledger_compute_charge.py"
  - "services/api/src/ge_api/db/tables/identity.py"
  - "services/api/src/ge_api/db/tables/ledger.py"
related:
  - "okf/architectures/compute-usage-metering.md"
  - "okf/architectures/organizations.md"
  - "okf/adrs/adr-0020-accounts-see-charges-not-cost.md"
  - "okf/adrs/adr-0043-organization-balance-and-grants.md"
  - "okf/adrs/adr-0047-stripe-usage-meter-delivery.md"
  - "okf/adrs/adr-0048-per-user-transfer-metering.md"
links:
  - "https://linear.app/standard-environments/issue/STA-831"
  - "https://linear.app/standard-environments/issue/STA-741"
---

# ADR-0039: Compute charges post to the ledger from an organization's enrollment

## Status

Accepted for [STA-831](https://linear.app/standard-environments/issue/STA-831),
the first of five charging specs. It follows the decisions recorded on
[STA-741](https://linear.app/standard-environments/issue/STA-741) on 2026-12-12:
charging starts only for organizations enrolled explicitly, from a launch date
still to come, and charges already shown, the 2026-12-08 figures and backfills
never become debts.

## Context

Settings → Charges shows a charge for each closed, user-paid attempt launched
since 2026-12-08, from `charge_cents` and the rate fixed at launch (ADR-0020).
Nothing wrote `ledger_entries`: on 2026-12-12 production held no ledger rows,
9 personal organizations and 1 internal one (read-only counts). Balances,
grants and the launch gate in the later specs need a durable record of what
each organization owes, written once per close.

## Decision

1. A close posts one `compute_charge` entry when the user pays for it, it
   launched with a charge rate, it is filed under an organization whose
   `charges_from` is set and at or before its launch, and `charge_cents` gives
   more than 0. The amount is that `charge_cents`, the figure Settings →
   Charges shows. The entry debits `organization:<id>`, credits
   `platform:compute`, and names the attempt as its `ref_id` and its
   `transaction_id`, so a later reversal can share the transaction.
2. The `ComputeAccounting` policy writes it when `record_close` calls it, in the
   close's transaction, only when that call inserted the close. With no policy
   registered a close posts nothing (STA-1061 slice 1.6), and `charge_cents` is that
   build's code (slice 1.11). Every close and recovery path goes through it: the live
   meter, the terminal ack, the reconcile sweep, the Cloud Run jobs (plugin
   runs, Task QA, trace conversions), the refinement jobs
   ([ADR-0092](adr-0092-refinement-job-admission.md)) and the usage backfill.
3. `organizations.charges_from` (timestamptz) is the enrollment boundary, NULL
   for every organization today and for each new one. Two triggers refuse an
   insert or a change that sets it before the clock at that write
   (`clock_timestamp()`, not the transaction start `now()`); clearing it or rewriting the
   same value passes. So enrollment names a time ahead of the write: `now()`,
   `statement_timestamp()` and `clock_timestamp()` itself all read as past by
   the trigger's own clock. An attempt launched before enrollment is never charged,
   so no charge already shown and no backfilled history becomes a debt. A
   backfill that recovers a close missed after enrollment does post it,
   because that attempt launched after the boundary.
4. Since ADR-0043 each entry moves its organization's stored balance, which
   only that organization's owners read. ADR-0047 adds a separate Stripe
   enrollment. When it covers the launch, the same close also queues the
   entry's cents for delivery to Stripe's meter. Since
   [ADR-0048](adr-0048-per-user-transfer-metering.md), per-user transfer
   charges share this same `organizations.charges_from` enrollment boundary and
   post whole-cent `transfer_charge` entries (`debit_account='organization:<id>'`,
   `credit_account='platform:transfer'`) whenever an enrolled organization's
   `transfer_ledger_watermarks.unposted_micros` reaches 1 cent.

## Options not taken

- A separate `organization_billing` table. It is a second row and a join per
  close; the column is one read, and Zero publishes only the `organizations`
  columns it lists, so `charges_from` reaches no browser.
- The boundary by convention only. Today it is set by hand in SQL, and one
  mistyped past date would turn shown charges into debts.
- A unique index on the entry's reference. The close's primary key already
  makes the post happen once, and a later reversal shares the reference.
- Entries of 0 cents. No money moves.

## Consequences

- Production writes no entry until an organization is enrolled, by SQL until a
  later spec adds a route.
- A boundary can be moved only to a time ahead of the write, or cleared, which
  only leaves attempts uncharged; a time already past, `now()` included, is
  refused even when later than the old boundary, so a waiver for past attempts
  is a reversing entry.
- The migration's downgrade is refused while an organization is enrolled or a
  charge is posted; the `compute_charge` enum value stays.
