---
type: adr
title: "ADR-0020: Accounts See What They Are Charged, Never Our Cost"
description: "No browser is sent what a run costs us. Zero sends whole rows, so a published table holds no cost, markup, machine or region."
resource: "services/api/migrations/versions/20261208_compute_charges.py"
tags:
  - adr
  - billing
  - compute-usage
  - organizations
timestamp: "2026-12-24T00:00:00Z"
status: stable
sources:
  - "services/api/migrations/versions/20261208_compute_charges.py"
  - "services/zero/src/queries.ts"
related:
  - "okf/adrs/adr-0090-sandboxes.md"
  - "okf/adrs/adr-0044-live-in-flight-charges.md"
  - "okf/adrs/adr-0048-per-user-transfer-metering.md"
  - "okf/architectures/compute-usage-metering.md"
  - "okf/architectures/organizations.md"
  - "okf/architectures/zero-display-sync.md"
  - "okf/adrs/adr-0014-private-means-organization.md"
depends_on:
  - "okf/architectures/compute-usage-metering.md"
---

# ADR-0020: Accounts See What They Are Charged, Never Our Cost

## Status

Accepted 2026-12-08 (STA-65). On 2026-12-24 (STA-1062) the charge rule, the routes and pages that
show charges, and the alternatives moved out of this repository, to the build that takes payments
and owns that code. This note keeps the part that code here follows; no code here fills or reads
the charge tables. On 2026-12-24 (STA-1569) that build began showing an account one amount over time,
in Settings → Usage, and kept the breakdown by run for the platform owner.

## Decision

1. **Nobody but the platform owner is sent our cost**, the markup, a price per second, the machine,
   its region, or when the machine began running and stopped.
2. **The rule holds per table, not per column.** Zero sends whole rows, so hiding a column on a
   page would still send it. The usage books and `compute_usage_active` hold those values and are
   never published. `compute_charge_totals` and `compute_charges`, which the migrations here
   create, hold none of them. The one time `compute_charges` holds is `launched_at`, when the
   run's first attempt was launched.
3. **One exception covers sandboxes** ([ADR-0090](adr-0090-sandboxes.md)). A person who may open a
   sandbox is sent its size, its hourly price running and stopped, which of the two is being
   charged and since when, when it started, stopped and ended, how long it has been stopped,
   the compute charges posted for it so far, the price of each GiB it sends, and what that
   data was charged. Our cost, the markup, the machine type and the region are still never sent.

## Consequences

- A new column on a published table reaches accounts once it is published, so none may hold a cost.
- Sandbox rows a person can read hold the two hourly prices, the price of a GiB sent, the times
  and the posted compute and data charges. The prices are the ones the sandbox launched at.
