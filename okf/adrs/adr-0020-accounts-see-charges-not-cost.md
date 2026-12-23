---
type: adr
title: "ADR-0020: Accounts See What They Are Charged, Never Our Cost"
description: "An account sees its own charges and an owner sees their shared organization's, from tables that hold no cost; a charge uses the rate fixed when the run launched."
resource: "services/api/migrations/versions/20261208_compute_charges.py"
tags:
  - adr
  - billing
  - compute-usage
  - organizations
timestamp: "2026-12-22T00:00:00Z"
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

Accepted. PR #3771 implements the tables, API and live sync. STA-701 adds Settings → Charges and the actual charge column on the owner’s Compute usage page. STA-931 ([ADR-0044](adr-0044-live-in-flight-charges.md)) adds server-computed live in-flight integer-cent reads without replicating rates, cost, or timestamps to browsers. Since STA-1061 slice 1.7 this repository has no `/charges` or `/organizations/{organization_id}/charges` route: the tables and the Zero queries stay, and a build that serves charges brings routes that keep the rules below. Since slice 1.8 the service that wrote and read the charge rows is gone too, so nothing in this repository fills the tables, and since slice 1.11 the charge rule itself (`charge_cents`) is code of the build that charges.

## Date

2026-12-08

## Context

Settings → Compute usage shows only the platform owner what runs cost. Accounts need to see
what they are charged, and an organization's owners need to see what it is charged. Our cost
and our markup stay private.

The usage rows hold our cost, and live sync sends whole rows. Hiding a column on the page
would still send it to the browser.

## Decision

1. **Who sees what.** An account sees its own charges. An owner of a shared organization also
   sees that organization's, by person. A plain member sees only their own. The platform owner
   keeps the full breakdown.
2. **Charges have their own tables, with no cost in them.** Nobody but the platform owner is
   sent our cost, the markup, a price per second, the machine, its region, or when it started
   and stopped.
   One exception covers sandboxes ([ADR-0090](adr-0090-sandboxes.md)). A person who may open a
   sandbox is sent its size, its hourly price running and stopped, which of the two is being
   charged and since when, when it started, stopped and ended, how long it has been stopped,
   and the compute charges posted for it so far. Our cost, the markup, the machine type and
   the region are still never sent.
3. **A charge uses the rate fixed when the run launched**, times the seconds it ran, in whole
   cents. Runs launched before 2026-12-08 are left out, because they carry an older markup.
   For currently running attempts ([ADR-0044](adr-0044-live-in-flight-charges.md)), the server
   evaluates the same fixed launch rate against elapsed running seconds on demand and sends
   only whole integer cents (`GET /charges/in-flight` and `in_flight_cents` on the charge
   endpoints of a build that serves them), never replicating `compute_usage_active`, rates, cost, markup, or `running_at`.
   For per-user transfer charges ([ADR-0048](adr-0048-per-user-transfer-metering.md)), each
   transfer fixes its GCP list-price rate × markup when recorded in exact micro-dollars, and
   `sync_charges` projects one monthly whole-cent row (`subject_kind='transfer_month'`) per
   `(month, organization_id, user_id, feature)` into `compute_charges` and `compute_charge_totals`
   with zero cost, markup, rate, or byte columns exposed.
4. **Each run's charge is shown**, with its retries added together.

## Alternatives considered

- **Cost in cents times the markup**, as the owner's page shows. The amounts would give the
  markup away: whole cents times 1.25, rounded, never come to 2, 7 or 12. A new markup would
  also change charges people had already seen.
- **Monthly totals only.** An account with one run in the month could still work back from its
  total.
- **A permission key on the rows.** Every change of owner would have to update a key. Matching
  the owner's own membership row needs nothing kept in step.

## Consequences

- Someone can still estimate the markup. We price from Google's public list prices, so a person
  who times their own run can divide its charge by the list price. This shows our price, and
  not our bill.
- The owner's "at the markup" amount and an account's charge can differ, so the owner's reads
  also carry the charge.
- A new column on either table reaches accounts once it is published, so none may hold a cost.
- Sandbox rows a person can read hold the two hourly prices, the times and the posted compute
  charges, and never cost, markup, machine type or region. The prices are the ones the sandbox
  launched at.
