---
type: adr
title: "ADR-0046: One prepaid gate refuses new customer-paid work when an organization's balance is spent"
description: "Every billable entry point reads its payer's organization once, at admission, and refuses new work for an enrolled prepaid organization whose balance less its running work is spent; accepted work, chained rungs and platform-paid retries go on, and Task QA sessions and trace groups keep the organization they were admitted under."
resource: "services/api/src/ge_api/services/launch_gate.py"
tags: [adr, organizations, billing, launch-gate]
timestamp: "2026-12-13"
status: stable
sources:
  - "services/api/src/ge_api/services/launch_admission.py"
  - "services/api/src/ge_api/services/launch_gate.py"
  - "services/api/src/ge_api/services/compute_charges.py"
  - "services/api/migrations/versions/20261213_launch_gate_attribution.py"
  - "services/api/src/ge_api/services/plugin_runs.py"
  - "services/api/src/ge_api/services/run_group_retries.py"
  - "services/api/src/ge_api/services/task_qa.py"
  - "services/api/src/ge_api/services/trace_upload_finalize.py"
related:
  - "okf/adrs/adr-0043-organization-balance-and-grants.md"
  - "okf/adrs/adr-0044-live-in-flight-charges.md"
  - "okf/adrs/adr-0039-compute-charges-post-to-ledger.md"
  - "okf/adrs/adr-0020-accounts-see-charges-not-cost.md"
  - "okf/architectures/organizations.md"
  - "okf/architectures/compute-usage-metering.md"
links:
  - "https://linear.app/standard-environments/issue/STA-950"
  - "https://linear.app/standard-environments/issue/STA-741"
  - "https://linear.app/standard-environments/issue/STA-66"
---

# ADR-0046: One prepaid gate refuses new customer-paid work when an organization's balance is spent

## Status

Accepted for [STA-950](https://linear.app/standard-environments/issue/STA-950), the fourth
of the charging specs. [STA-741](https://linear.app/standard-environments/issue/STA-741)
decision 3 (2026-12-12) asked that new customer-paid work be refused at admission once a
prepaid organization's credit is gone, and that work already accepted go on. The team's
orchestrator approved the plan below on 2026-12-13, as recorded on STA-950. The principal's
2026-12-13 comment on [STA-66](https://linear.app/standard-environments/issue/STA-66) asked
that use be charged as resources are being used, so the gate counts running work too.

Since STA-1061 slice 1.6 this repository's own default never refuses a launch or a download for
lack of credit: with no policy registered, `admit_launch` returns the organization the caller
named, or else `launch_organization(user_id)`. The rule below is what a build that charges
registers as its `launch_admission` policy. `services/launch_gate.py` still holds this
repository's earlier copy of that rule, which only its own test calls.

## Context

Since [ADR-0043](adr-0043-organization-balance-and-grants.md) each organization has a
`prepaid` plan and a balance that only ledger entries move, and nothing refuses a launch:
the balance may fall below zero. Fifteen entry points start billable work, each already
checking the spend ceiling (`enforce_ceiling`) at its own admission. Task QA sessions and
trace conversions stored no organization, so their compute attempts were filed under the
owner's organization as of the close, not as of the launch. Since
[ADR-0044](adr-0044-live-in-flight-charges.md), `compute_usage_active` holds every open
attempt and `in_flight_charges` prices its running time; the balance moves only at close.

## Decision

1. **One rule.** Launches and paid downloads call `admit_launch` through the
   [application registration](adr-0062-public-core-private-hosted-boundary.md).
   The policy (`require_prepaid_launch_balance` in `services/launch_gate.py` is the earlier copy)
   reads the organization's `charges_from`, plan and balance in one statement, keyed by the
   organization a caller names or else `launch_organization(user_id)`. When the organization
   is enrolled (`charges_from` at or before now) and its plan is `prepaid`, it also reads
   that organization's running work (`in_flight_charges`), counting only attempts launched
   at or after `charges_from`, since the ledger debits no earlier one. It refuses with
   `SpendRefused` when the balance less that running charge is at or below 0 cents. An
   organization with no billing row, another plan, a later enrollment or no organization at
   all is allowed after the first read alone. It returns the organization it read, or the
   one named when that one is not found. The payer checked is the payer billed: each
   caller stores what the gate returned as the new row's `organization_id`, or passes it
   to the children a fan-out queues, so nothing resolves `launch_organization` a second
   time after the check. Otherwise a member who switches organizations mid-request could
   be checked against one organization and billed to another.
2. **Where it runs.** Beside each existing `enforce_ceiling`, after any idempotent replay:
   jobs, run groups, comparisons, campaign launches and joins, agent and grading retries,
   operator run-group retries, additional gradings, the first validity-gate rung, Harbor
   checks, trial analysis, plugin runs (Analyze, refinements, triggers and Slack), Task QA
   when it starts a runtime, and trace uploads. A fan-out reads each payer's balance once:
   a group passes the organization it read and `balance_checked=True` to its children, an
   added judge passes `retry_grading_job` the organization read for each one it named
   (`checked_organizations`), and an operator retry passes `balance_checked=True` and then
   gates the organizations its replacements stored.
3. **What goes on.** A chained gate rung (an oracle after its nop, the quality check),
   Spot and placement replacements, and an automatic retry the platform pays for
   (`payer_for(FAILED, failure_reason)` is `Payer.PLATFORM`) are accepted work and are not
   gated. An automatic retry the customer pays for is, and a refusal ends it as
   `replacement_refused`. The payer is the failed attempt's, read before a local
   regrade's retry switches to the agent run it clones. Work that is not gated keeps the
   organization it was admitted under: an oracle rung its nop's, the quality check the
   oracle's, and a platform-paid automatic retry the failed attempt's, so no ungated row is
   left for the insert trigger to file under an organization nobody checked. A retry's own
   fallback organization is read by `retry_organization`, not by the trigger. A retry or rerun someone presses
   is new work and is gated whatever caused the failure.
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
- **Holding each launch's estimated cost at admission.** A review (Codex Security, PR #3968)
  asked to reserve a fan-out's estimate and settle it at close. Running work is already
  subtracted as it accrues; holding the cost of work not yet run would refuse work STA-741
  decision 3 accepts, and the repo's Code rule 14 adds no refusal the principal did not ask
  for. A group admitted with credit left runs every child and may take the balance below zero.
- **Gating in the worker at dequeue.** The person who asked would hear minutes later.
- **For sandboxes.** Sandboxes lock the row and hold their time, see [ADR-0090](adr-0090-sandboxes.md).

## Consequences

- Deploying this refuses nothing: no organization is enrolled (ADR-0043).
- Once one is, its members' new work stops when the balance less its running work reaches
  0 cents, until an owner adds credit, while running work finishes and may take the balance
  below zero.
- An enrolled prepaid organization's launch makes a second read, of `compute_usage_active`
  by its `organization_id` index; any other organization's launch makes only the first.
- The two `ADD COLUMN ... REFERENCES` statements hold each table's lock while the new key
  is checked; production row counts were not measured.
- `JobService.submit` in the worker has no production caller and is not gated.
