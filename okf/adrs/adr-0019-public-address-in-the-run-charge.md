---
type: adr
title: "ADR-0019: Public Addresses Are in the Run Charge; the Database Stays in the Markup"
description: "A launch records whether its machine has a public address, so a build that prices usage can include it; the database gets no charge of its own."
resource: "packages/ge-core/src/ge_core/metering/pricing.py"
tags:
  - adr
  - billing
  - compute-usage
timestamp: "2026-12-24T00:00:00Z"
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

Accepted 2026-12-08 (STA-66). On 2026-12-24 (STA-1062) the prices, the amounts and the reasoning
about the markup moved out of this repository, to the build that takes payments and owns that
code. This note keeps the part that code here follows; nothing here prices a machine.

## Decision

1. **A public address is part of what a launch records.** `GcpBatchSettings.external_ip` sets it
   for a Batch trial, `BatchPluginShape.external_ip` for a plugin run, and a refinement job's row
   holds its own. It reaches the registered `ComputeAccounting` policy in the `AttemptShape`, so
   that policy can price it. A Batch job is one task on one VM, so an attempt has one address for
   its whole run.
2. **Cloud Run lanes record none**, because they have no VM.
3. **The database gets no charge of its own.** Its use cannot be tied to a user fairly: only API
   requests record who made them, and most page reads come from Zero's own copy.

## Consequences

An attempt's stored row has no address column. A shape rebuilt from that row, and rebuilt history,
therefore carries no address.
