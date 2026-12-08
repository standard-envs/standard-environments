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
depends_on:
  - "okf/architectures/compute-usage-metering.md"
---

# ADR-0019: Public Addresses Are in the Run Charge; the Database Stays in the Markup

## Status

Accepted. The address part is built in STA-66 (part of it). The database decision needs no code.

## Date

2026-12-08

## Context

A run's estimate priced cores, memory, disk and GPUs. Run machines have used their own public
addresses since 2026-11-10 (`gcpbatch.external_ip`), and Google bills each address by the hour:
$12.42 from 2026-11-11 to 2026-12-05, labelled by run, so it can be tied to a user. The database
($189.58 a month) cannot be tied to a user the same way: only API requests record who made them,
most page reads come from Zero's own copy, and the worker's use is not tied to a user.

## Decision

1. **A public address is one more priced part of a run's charge.** A machine launched with one is
   estimated at Google's list price for it, $0.005 an hour, or $0.0025 on Spot. The Catalog's first
   744 free hours a month are not passed on: we charge the list price.
2. **An address is charged only once the daily price sync has stored its price.** With no stored
   price the run is estimated without it and stays priced. The address is the one optional part;
   a missing core, memory, disk or GPU price still leaves a run unpriced.
3. **Past estimates do not change.** The rate is fixed at launch, so only machines launched after
   this ships carry the address.
4. **The database gets no charge of its own.** It stays in the 1.25 markup. Services like ours
   (Modal, E2B, Daytona) list no database charge, we cannot measure it per user fairly, and we pay
   for a fixed-size machine, so one user's extra reads do not change the bill. If a full month at
   1.25 shows the markup does not cover it, the next step to propose is a one-time charge when a
   run finishes, based on how much data it saved.
5. **Nothing else is charged yet.** Cloud NAT is not a run cost now that machines use their own
   addresses, a pushed task costs nothing, and pulls and outbound traffic stay in the markup.

## Consequences

Users see only what they are charged; our cost and the markup stay owner-only. Attempts priced
after the fact from their stored shape (`write_estimates`) and the history backfill have no
record of an address and stay as they were.
