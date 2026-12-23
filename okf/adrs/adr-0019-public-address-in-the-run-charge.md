---
type: adr
title: "ADR-0019: Public Addresses Are in the Run Charge; the Database Stays in the Markup"
description: "A run machine's public address is priced into the run's estimate and charge at Google's list price; the database gets no charge of its own."
resource: "packages/ge-core/src/ge_core/metering/pricing.py"
tags:
  - adr
  - billing
  - compute-usage
timestamp: "2026-12-08T17:00:00Z"
status: stable
sources:
  - "packages/ge-core/src/ge_core/metering/pricing.py"
  - "packages/ge-core/src/ge_core/ports/runner.py"
  - "packages/ge-core/src/ge_core/adapters/gcp_batch_runner.py"
  - "packages/ge-core/src/ge_core/adapters/batch_plugin_jobs.py"
  - "packages/ge-core/src/ge_core/adapters/cloud_run_jobs.py"
  - "services/worker/src/ge_worker/metering.py"
related:
  - "okf/architectures/compute-usage-metering.md"
  - "okf/adrs/adr-0048-per-user-transfer-metering.md"
depends_on:
  - "okf/architectures/compute-usage-metering.md"
---

# ADR-0019: Public Addresses Are in the Run Charge; the Database Stays in the Markup

## Status

Accepted. STA-66 builds the address part. The database decision needs no code. Since STA-1061
slice 1.11 the address price and the estimate are code of a build that prices usage; this
repository only tells that build's policy whether a machine was launched with a public address.

## Date

2026-12-08

## Context

A run's estimate priced cores, memory, disk and GPUs. Run machines have used their own public
addresses since 2026-11-10 (`gcpbatch.external_ip`). Google bills each address by the hour: our
cost was $12.42 from 2026-11-11 to 2026-12-05, labelled by run, so each charge can be tied to a
user.

The database cost $189.58 on the bill for 2026-11-06 to 2026-12-05, and it can be tied to a user
only in part. Only API requests record who made them. Most page reads come from Zero's own copy of
the data, and the worker's database use is not tied to a user.

## Decision

1. **A public address is one more priced part of a run's charge.** A machine launched with one is
   estimated at the Catalog's list price: $0.005 an hour, or $0.0025 on Spot. Google's first 744
   free hours a month are not passed on, so the price applies from the first hour.
2. **An address is charged only once the daily price sync has stored its price.** With no stored
   price the run is estimated without it and stays priced. The address is the one optional part;
   a missing core, memory, disk or GPU price still leaves a run unpriced.
3. **Past estimates do not change.** The rate is fixed at launch, so only machines launched after
   this ships carry the address.
4. **The database gets no charge of its own.** It stays in the 1.25 markup.
   - Hosted sandbox providers list no database charge.
   - We cannot measure database use per user fairly.
   - We pay for a fixed-size database machine, so one user's extra reads do not change the bill.
   - No full month has run at 1.25 yet. If one shows the markup does not cover the database, the
     next step to propose is a one-time charge when a run finishes, based on how much data it saved.
5. **Transfer metering amended (2026-12-13, [ADR-0048](adr-0048-per-user-transfer-metering.md)).**
   Per the principal's 2026-12-13 ruling on STA-66, pulls and outbound egress are no longer left in
   the markup: they are metered in `transfer_usage_events` and charged at GCP list price ×
   `compute_markups` (PR 1 foundation in STA-957; route wiring and Batch VM measurements in
   follow-up PRs). Local pushes remain `$0` (free GCP ingress), and Cloud SQL stays in the markup.

## Consequences

Users see only what they are charged; our cost and the markup stay owner-only. Attempts priced
after the fact from their stored shape and rebuilt history have no record
of an address, so they price without it.
