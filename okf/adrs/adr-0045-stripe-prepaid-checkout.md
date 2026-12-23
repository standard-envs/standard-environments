---
type: adr
title: "ADR-0045: Stripe Checkout funds prepaid organizations"
description: "A paid Checkout credits its organization once. Settled refunds and dispute withdrawals debit it once. A failed or canceled refund restores its debit."
resource: "services/api/migrations/versions/20261213_stripe_prepaid.py"
tags: [adr, billing, organizations, ledger, stripe]
timestamp: "2026-12-13"
status: stable
sources:
  - "services/api/migrations/versions/20261213_stripe_prepaid.py"
related:
  - "okf/adrs/adr-0043-organization-balance-and-grants.md"
  - "okf/architectures/organizations.md"
links:
  - "https://linear.app/standard-environments/issue/STA-937"
  - "https://linear.app/standard-environments/issue/STA-741"
---

# ADR-0045: Stripe Checkout funds prepaid organizations

## Decision

A personal or shared organization owner starts a USD Checkout with a signed-in
browser session and at least 500 whole cents. The API keeps one Stripe Customer
per organization. It creates the customer with a stable Stripe idempotency key
and stores the winning ID with a conditional write. Stripe hosts payment entry.
The API constructs both return links from its configured web origin.

An authorized client's confirmation and Stripe's signed delivery use the same fulfillment.
It verifies the local Checkout, organization metadata, customer, currency,
amount, and paid PaymentIntent. Stripe can deliver a refund or dispute first.
The API then looks up the Checkout by PaymentIntent and settles a matching local
Checkout before applying the debit. A single Checkout row lock serializes these
writes. The ledger entry, unique Stripe object key and completion state commit
together. Stripe's Checkout Session, Refund and Dispute IDs are the unique
economic keys. The delivery ID records which webhook posted the entry. Stripe HTTP runs between database transactions.

`top_up` credits the wallet from `external:stripe`. `refund` and `dispute` debit
it to that account. Disputes debit the wallet when Stripe withdraws funds.
A dispute win has no automatic credit. A failed or canceled refund mirrors its debit
once through `reverses_entry_id`. Its failure key suppresses late success.
All entries share the original Checkout's transaction and reference IDs.
ADR-0043's ledger trigger applies every movement at commit.

## Consequences

The customer ID and payment tables stay outside Zero, while `organization_billing`
(`organization_id`, `plan`, `balance_cents`) replicates live for organization owners via
`charges.balance` (`STA-951`), in a build that serves charges; this repository declares neither
since STA-1061 slice 1.14. Stripe retries failed deliveries. An authorized client can also
confirm a session after Stripe returns. The Settings → Charges Balance & Add credit control and
its ref-guarded one-shot return confirmation shipped in PR 3b (`STA-951`). Since STA-1061 slice 1.1 this repository has neither that control nor the `/api/stripe/webhook` web relay and its proxy exemption, so a public-only build takes no Stripe delivery through its web; a build that takes payments supplies its own. Since slice 1.5 its API has no Checkout, confirmation or `POST /stripe/webhook` route either, so a public-only build answers 404 on all three and nothing in it moves a prepaid balance. The tables and applied migration stay; since slice 1.16 a build that takes payments maps them and this repository has no class for them.
The migration can be downgraded while the Stripe tables and customer IDs are empty.
