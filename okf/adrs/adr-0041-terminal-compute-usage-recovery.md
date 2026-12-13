---
type: adr
title: "ADR-0041: Recover terminal compute usage from a mark on the job"
description: "Transactional job marks let the shared reconcile find open usage for terminal jobs with no historical scan when idle."
resource: "services/worker/src/ge_worker/metering.py"
tags: [adr, metering, recovery]
timestamp: "2026-12-12"
status: stable
sources:
  - "services/api/migrations/versions/20261212_usage_close_marks.py"
  - "services/api/migrations/versions/20261212_usage_close_backfill.py"
  - "services/api/migrations/versions/20261213_usage_close_pending_stats.py"
  - "services/worker/src/ge_worker/metering.py"
related:
  - "okf/architectures/compute-usage-metering.md"
  - "okf/adrs/adr-0039-compute-charges-post-to-ledger.md"
links:
  - "https://linear.app/standard-environments/issue/STA-858"
---

# ADR-0041: Recover terminal compute usage from a mark on the job

On December 12 the idle reconcile read 26,658 closes and 26,345 job-attempt index
tuples per pass. The job already owns the terminal status, finish time and retry
outcome used by usage recovery.

Store the mark on the job and index marked rows. PostgreSQL derives the mark
when a job becomes terminal and when a job-attempt insert leaves an open attempt
at commit. Recovery and a late insert serialize on the job row. Recovery clears
the mark in the same savepoint as the final close, so failed writes leave work
for the next shared reconcile.

Install the additive schema and mark producers before backfilling existing
work, then collect column statistics (`ANALYZE job_submissions (usage_close_pending)`)
in a follow-up transactional revision so the planner has statistics for the partial
index. Older workers can continue writing the books during rollout. A mark left
by an older worker's direct close is cleared by the next recovery pass. The
existing close transaction owns the estimate and any enrolled organization's
ledger entry as specified in [ADR-0039](adr-0039-compute-charges-post-to-ledger.md).
