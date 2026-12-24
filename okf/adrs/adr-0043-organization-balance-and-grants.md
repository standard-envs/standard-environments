---
type: adr
title: "ADR-0043: The ledger keeps each organization's balance, and grants credit by rule"
description: "The migrations here give each organization a billing row and let only ledger entries move its balance; no code here reads or writes either."
resource: "services/api/migrations/versions/20261213_organization_billing.py"
tags: [adr, ledger, organizations, billing]
timestamp: "2026-12-24T00:00:00Z"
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

Accepted 2026-12-13 for [STA-920](https://linear.app/standard-environments/issue/STA-920). On
2026-12-24 (STA-1062) how credit is granted, reversed and shown, and the options not taken moved
out of this repository, to the build that takes payments and owns that code. This note keeps the
part that code here follows; the tables stay because their applied migrations do.

## Decision

1. **A new organization needs no billing code.** A trigger on `organizations` adds its
   `organization_billing` row, so code here that creates an organization writes only the
   organization.
2. **Only the ledger moves a balance.** A deferred constraint trigger on `ledger_entries` applies
   each entry at commit, and two triggers on `organization_billing` refuse any other write of the
   balance.
3. **No code here grants, reverses, reads or shows credit.** A build that offers balances maps the
   tables and brings those routes.

## Consequences

The downgrade drops the billing rows and the rules, and keeps every ledger entry, so an upgrade
rebuilds the same balances.
