---
type: adr
title: "ADR-0043: The ledger keeps each organization's balance, and grants credit by rule"
description: "Each organization has a prepaid plan and a balance that only ledger entries move; a personal organization gets the stored starter amount once when it is enrolled, pilots are funded on purpose, and an entry is reversed at most once, by its mirror."
resource: "services/api/migrations/versions/20261213_organization_billing.py"
tags: [adr, ledger, organizations, billing]
timestamp: "2026-12-13"
status: stable
sources:
  - "services/api/migrations/versions/20261213_organization_billing.py"
  - "services/api/src/ge_api/db/tables/identity.py"
  - "services/api/src/ge_api/db/tables/ledger.py"
  - "services/api/src/ge_api/services/organizations.py"
related:
  - "okf/adrs/adr-0039-compute-charges-post-to-ledger.md"
  - "okf/adrs/adr-0020-accounts-see-charges-not-cost.md"
  - "okf/architectures/organizations.md"
  - "okf/architectures/compute-usage-metering.md"
links:
  - "https://linear.app/standard-environments/issue/STA-920"
  - "https://linear.app/standard-environments/issue/STA-741"
---

# ADR-0043: The ledger keeps each organization's balance, and grants credit by rule

## Status

Accepted for [STA-920](https://linear.app/standard-environments/issue/STA-920), the second
of the five charging specs. It follows the decisions recorded on
[STA-741](https://linear.app/standard-environments/issue/STA-741) on 2026-12-12: prepaid USD
first, a one-time starter grant for personal organizations, shared pilots funded on purpose,
no grant on join or leave, no expiry, and refunds and disputes reversed once. The starter
amount is stored, and nothing is granted until it is set. The choices below were recorded on
STA-920 on 2026-12-13.

## Context

Since ADR-0039 a close posts a `compute_charge` entry for an enrolled organization, and
nothing reads the entries. The launch gate (spec 4) needs a balance to read per launch, and
Stripe top-ups (spec 3) need somewhere to credit. On 2026-12-13 production held 11
organizations, none enrolled, and no ledger entries (STA-917's read-only count).

## Decision

1. **Plan and balance.** Each organization has one `organization_billing` row: `plan`
   (`organization_billing_plan`, only `prepaid` for now) and `balance_cents`, the credits less
   the debits on `organization:<id>`. A trigger on `organizations` adds the row with the
   organization; the migration added one for each existing organization, summed from the
   ledger. The balance may fall below zero: work already running goes on, and since
   [ADR-0046](adr-0046-prepaid-launch-gate.md) new work stops once the balance less running
   work reaches 0 cents.
2. **Only the ledger moves a balance.** A deferred constraint trigger on `ledger_entries`
   applies each entry at commit, to the credited and the debited organization. An entry that
   names an organization with no row fails its commit. Two triggers on `organization_billing`
   refuse an insert with a balance other than 0, or a change to it, unless another trigger
   made it (`pg_trigger_depth()`). The plan stays writable.
3. **Starter grant.** `starter_grant` holds one amount, or no row. When a `personal`
   organization is enrolled (`charges_from` goes from NULL to a time, on insert or update),
   a trigger posts a `starter_grant` entry of that amount from `platform:grants`, unless the
   organization has had one before, reversed or not. With no row, nothing is posted, and an
   organization enrolled then does not get one later. Joining, leaving and moving an enrolled
   boundary post nothing, and nothing expires.
4. **Shared pilots** are funded on purpose, as SQL, as enrollment is:

   ```sql
   INSERT INTO ledger_entries
     (kind, amount_usd_cents, debit_account, credit_account, transaction_id, memo)
   VALUES ('credit_grant', <cents>, 'platform:grants', 'organization:<id>',
           gen_random_uuid(), '<why>');
   ```

5. **Reversed once.** A unique index allows one entry per `reverses_entry_id`, and a trigger
   refuses a reversal unless it has its entry's kind and amount with the accounts swapped, and
   that entry is not itself a reversal. A withdrawn grant and a waived charge use this
   mirror. [ADR-0045](adr-0045-stripe-prepaid-checkout.md) records processor refunds and
   disputes as separate transactions within the original Checkout's ledger group.

   ```sql
   INSERT INTO ledger_entries (kind, amount_usd_cents, debit_account, credit_account,
                               transaction_id, reverses_entry_id, memo)
   SELECT kind, amount_usd_cents, credit_account, debit_account, transaction_id,
          entry_id, '<why>'
     FROM ledger_entries WHERE entry_id = '<entry>';
   ```

6. **Who reads it.** `GET /organizations/{organization_id}/balance` sends the plan and the
   balance to an owner of a personal or shared organization. This repository has no such
   route since STA-1061 slice 1.7; a build that offers balances brings it, with this rule. A
   plain member gets 403, because the balance sums teammates' charges (ADR-0020), and so does
   anyone asking about the internal organization; someone outside gets 404. No cost, markup
   or rate is read.

## Options not taken

- **Columns on `organizations`.** Every charge would rewrite the row that membership changes
  lock, and Zero replicates that table.
- **A sum on each read.** The gate reads the balance per launch, and the sum grows with every
  close.
- **A trigger that takes effect at once.** A recovery pass closes many attempts in one
  transaction and reads metadata between them; it would hold each charged organization's row
  until its commit, and a live close of that organization would wait.
- **Starter grants by hand, or at first sign-in.** Enrollment is when an organization starts
  paying, and a trigger catches it whether SQL or a later route sets it.
- **A unique index for one starter grant.** A new enum value cannot be used in the revision
  that adds it, so the trigger checks for an earlier grant while the enrolling write holds the
  organization's row.
- **Admin routes for the platform's own acts.** No page would call them yet; enrollment,
  the amount, pilot funding and reversals are SQL until one does.

## Consequences

- Deploying this charges nobody and grants nothing: no organization is enrolled and no
  amount is stored.
- Dave decides who gets the starter grant by enrolling personal organizations while an
  amount is stored; changing the amount affects later enrollments only.
- Closes of one organization commit one after another, each holding the balance row only for
  its commit. Two transactions that charge the same two organizations in opposite orders can
  deadlock at commit, and Postgres cancels one.
- `TRUNCATE ledger_entries` fires no row trigger; the ledger is append-only and nothing
  truncates it.
- The downgrade drops the rows, the stored amount and the rules, and keeps every entry, so an
  upgrade rebuilds the same balances. The new kinds stay.
