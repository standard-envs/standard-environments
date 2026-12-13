---
type: adr
title: "ADR-0046: One prepaid gate refuses new customer-paid work when an organization's balance is spent"
description: "Every billable entry point reads its payer's organization once, at admission, and refuses new work for an enrolled prepaid organization with no credit left; accepted work, chained rungs and platform-paid retries go on, and Task QA sessions and trace groups keep the organization they were admitted under."
resource: "services/api/src/ge_api/services/launch_gate.py"
tags: [adr, organizations, billing, launch-gate]
timestamp: "2026-12-13"
status: stable
sources:
  - "services/api/src/ge_api/services/launch_gate.py"
  - "services/api/migrations/versions/20261213_launch_gate_attribution.py"
  - "services/api/src/ge_api/services/plugin_runs.py"
  - "services/api/src/ge_api/services/run_group_retries.py"
  - "services/api/src/ge_api/services/task_qa.py"
  - "services/api/src/ge_api/services/trace_upload_finalize.py"
related:
  - "okf/adrs/adr-0043-organization-balance-and-grants.md"
  - "okf/adrs/adr-0039-compute-charges-post-to-ledger.md"
  - "okf/adrs/adr-0020-accounts-see-charges-not-cost.md"
  - "okf/architectures/organizations.md"
  - "okf/architectures/compute-usage-metering.md"
links:
  - "https://linear.app/standard-environments/issue/STA-950"
  - "https://linear.app/standard-environments/issue/STA-741"
---

# ADR-0046: One prepaid gate refuses new customer-paid work when an organization's balance is spent

## Status

Accepted for [STA-950](https://linear.app/standard-environments/issue/STA-950), the fourth
of the charging specs. [STA-741](https://linear.app/standard-environments/issue/STA-741)
decision 3 (2026-12-12) asked that new customer-paid work be refused at admission once a
prepaid organization's credit is gone, and that work already accepted go on. The team's
orchestrator approved the plan below on 2026-12-13, as recorded on STA-950.

## Context

Since [ADR-0043](adr-0043-organization-balance-and-grants.md) each organization has a
`prepaid` plan and a balance that only ledger entries move, and nothing refuses a launch:
the balance may fall below zero. Fifteen entry points start billable work, each already
checking the spend ceiling (`enforce_ceiling`) at its own admission. Task QA sessions and
trace conversions stored no organization, so their compute attempts were filed under the
owner's organization as of the close, not as of the launch.

## Decision

1. **One rule, one read.** `require_prepaid_launch_balance` (`services/launch_gate.py`)
   reads the organization's `charges_from`, plan and balance in one statement, keyed by the
   organization a caller names or else `launch_organization(user_id)`. It refuses with
   `SpendRefused` when the organization is enrolled (`charges_from` at or before now), its
   plan is `prepaid` and its balance is at or below 0 cents. An organization with no billing
   row, a later enrollment or no organization at all is allowed. It returns the organization
   it read.
2. **Where it runs.** Beside each existing `enforce_ceiling`, after any idempotent replay:
   jobs, run groups, comparisons, campaign launches and joins, agent and grading retries,
   operator run-group retries, additional gradings, the first validity-gate rung, Harbor
   checks, trial analysis, plugin runs (Analyze, refinements, triggers and Slack), Task QA
   when it starts a runtime, and trace uploads. A group, a grading press or an operator
   retry reads each payer's balance once and passes `balance_checked=True` to its children.
3. **What goes on.** A chained gate rung (an oracle after its nop, the quality check),
   Spot and placement replacements, and an automatic retry the platform pays for
   (`payer_for(FAILED, failure_reason)` is `Payer.PLATFORM`) are accepted work and are not
   gated. An automatic retry the customer pays for is, and a refusal ends it as
   `replacement_refused`. A retry or rerun someone presses is new work and is gated
   whatever caused the failure.
4. **How it answers.** 402 with a message that names no amount, since a plain member may not
   read the balance (ADR-0043 decision 6, ADR-0020). A plugin run's refusal is
   `PluginRunRefused(code="balance_exhausted")`, so triggers and Slack handle it as any other
   refusal; the Analyze and refinement routes answer that code 402.
5. **Attribution.** `task_qa_sessions` and `trace_groups` get a nullable `organization_id`
   (foreign key, `ON DELETE RESTRICT`), written from what the gate returned when a Task QA
   runtime starts and when a trace upload is finalized. The worker hands it to the compute
   recorder, and `attempt_organization` reads it for `task_qa_session` and `trace_group`
   attempts, falling back to `launch_organization(user)` for rows from before.

## Options not taken

- **Fill triggers on the two tables.** Each has one writer, and a Task QA session takes a
  new organization each time it starts again, which a `BEFORE INSERT` trigger cannot do.
- **A backfill.** `attempt_organization` already falls back for a NULL column, so older
  rows are filed as before.
- **Locking the balance row.** The read takes no lock: a launch admitted beside a close
  that spends the last cent runs, and the balance goes below zero, as accepted work may.
- **Gating in the worker at dequeue.** The person who asked would hear minutes later.

## Consequences

- Deploying this refuses nothing: no organization is enrolled (ADR-0043).
- Once one is, its members' new work stops at 0 cents until an owner adds credit, while
  running work finishes and may take the balance below zero.
- The two `ADD COLUMN ... REFERENCES` statements hold each table's lock while the new key
  is checked; production row counts were not measured.
- `JobService.submit` in the worker has no production caller and is not gated.
