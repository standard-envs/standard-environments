---
type: adr
title: "ADR-0042: Email on monthly organization spend"
description: "An organization's first crossing of a monthly spend threshold is one stored row and one email to the platform owner through Cloud Monitoring."
resource: "infra/control-plane/dev/alerting.tf"
status: stable
tags: [adr, metering, billing, alerting]
timestamp: "2026-12-13"
sources:
  - "services/api/migrations/versions/20261213_compute_spend_alerts.py"
  - "services/worker/src/ge_worker/settings.py"
  - "infra/control-plane/dev/alerting.tf"
related:
  - "okf/architectures/compute-usage-metering.md"
  - "okf/runbooks/main-vm.md"
links:
  - "https://linear.app/standard-environments/issue/STA-844"
  - "https://linear.app/standard-environments/issue/STA-833"
---

# ADR-0042: Email on monthly organization spend

## Status

Accepted 2026-12-13 ([STA-844](https://linear.app/standard-environments/issue/STA-844)). On
2026-12-24 (STA-1062) how the totals are added up, the threshold and who is left out moved out of
this repository, to the build that charges and owns that code. The table and the alert stay here. No
code here writes the table or logs the warning since STA-1061 slice 1.8, and the threshold's setting
left `WorkerSettings` in slice 1.17.

## Decision

1. **One row per crossing.** `compute_spend_alerts` is keyed by billing month, organization and
   threshold in cents. Code that finds a crossing inserts the row in the transaction that writes the
   totals, so PostgreSQL says which crossings are new.
2. **One warning per new row, after the commit.** Its text starts with
   `org spend threshold crossed month=`, names `organization=` and ends with `threshold=` and the
   cents. The `org_spend_threshold` metric in `alerting.tf` reads the three values from it.
3. **The alert matches the text and level, not the logger,** because each build can bring its own
   rebuild. Until 2026-12-23 the filter named this repository's module, which production no longer
   ran, so a crossing would have sent no email.
4. **It uses the existing channel.** Cloud Monitoring emails "GE dev alerts" when an incident opens.

## Consequences

A crash between the commit and the warning can lose the email. The row still prevents a repeat.
