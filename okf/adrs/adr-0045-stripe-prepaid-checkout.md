---
type: adr
title: "ADR-0045: Stripe Checkout funds prepaid organizations"
description: "The migration here creates the Stripe payment tables; a build that takes payments brings the Checkout, the webhook and the code that fills them."
resource: "services/api/migrations/versions/20261213_stripe_prepaid.py"
tags: [adr, billing, organizations, ledger, stripe]
timestamp: "2026-12-24T00:00:00Z"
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

## Status

Accepted 2026-12-13 for [STA-937](https://linear.app/standard-environments/issue/STA-937). On
2026-12-24 (STA-1062) how a payment, a refund and a dispute are settled moved out of this
repository, to the build that takes payments and owns that code. This note keeps the part that
code here follows; nothing here moves a prepaid balance.

## Decision

1. **The payment tables stay outside Zero.** The migration here creates them, and this repository has
   no class for them.
2. **This build takes no Stripe delivery.** It has no Checkout, confirmation or
   `POST /stripe/webhook` route and no web relay, so all of them answer 404. A build that takes
   payments supplies its own.

## Consequences

The migration can be downgraded while the Stripe tables and customer IDs are empty.
