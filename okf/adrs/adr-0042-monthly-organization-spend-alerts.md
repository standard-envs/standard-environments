---
type: adr
title: "ADR-0042: Email on monthly organization spend"
description: "The compute usage view rebuild records each organization's first threshold crossing and sends it to the platform owner through Cloud Monitoring."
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

Since STA-1061 slice 1.8 this repository has no compute usage rebuild and no consumer
to run it, so a public-only build records no crossing and logs no warning. A build that
charges registers its own, which works as described below. The table and the Cloud
Monitoring alert stay here. The threshold's setting left `WorkerSettings` in slice 1.17, and
that build defines it.

The compute usage rebuild sums existing charges across people and kinds of work
for each organization and billing month. A total above
`GE_WORKER_SPEND_ALERT_USD` (100 by default) qualifies for an alert. Skip the
platform's internal organization and attempts without an organization. The
first observation above a threshold can come from rebuilding a past month.

In the transaction that writes those totals, insert a `compute_spend_alerts`
row keyed by billing month, organization and threshold in cents. PostgreSQL
returns only new rows. After commit the worker logs one warning for each row.
Cloud Monitoring counts the warnings by those three keys and emails the
existing “GE dev alerts” channel when an incident opens. It matches the
warning's text and level, not the module that logged it, because a build can
register its own rebuild. Until 2026-12-23 the filter named this repository's
module, which production no longer ran, so a crossing would have sent no email.
A crash between commit and logging can lose the email. The row still prevents a
repeat.

The Cloud SQL usage consumer runs on the control worker with
`GE_WORKER_USAGE_CLOSE_ENABLED`. A local control worker using shared Cloud SQL
leaves the asks for that worker, since clearing an ask also consumes the
opportunity to alert. Isolated Postgres workers of that build rebuild their own views.
The feature reuses the existing close-driven wake and platform email channel.
