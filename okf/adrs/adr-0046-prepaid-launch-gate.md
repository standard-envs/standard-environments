---
type: adr
title: "ADR-0046: One prepaid gate refuses new customer-paid work when an organization's balance is spent"
description: "Every billable entry point asks the registered launch check once, at admission, and stores the organization it answers; accepted work, chained rungs and platform-paid retries go on."
resource: "services/api/src/ge_api/services/launch_admission.py"
tags: [adr, organizations, billing, launch-gate]
timestamp: "2026-12-24T00:00:00Z"
status: stable
sources:
  - "services/api/src/ge_api/services/launch_admission.py"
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

Accepted 2026-12-13 for [STA-950](https://linear.app/standard-environments/issue/STA-950). On
2026-12-24 (STA-1062) the rule that decides when credit is spent moved out of this repository, to
the build that takes payments and owns that code. This note keeps the part that code here follows;
with no policy registered, `admit_launch` refuses nothing and returns the organization the caller
named, or else `launch_organization(user_id)`.

## Context

Fifteen entry points start billable work, each already checking the spend ceiling
(`enforce_ceiling`) at its own admission. Task QA sessions and trace conversions stored no
organization, so their compute attempts were filed under the owner's organization as of the
close, not as of the launch.

## Decision

1. **One question.** Launches and paid downloads call `admit_launch` through the
   [application registration](adr-0062-public-core-private-hosted-boundary.md). The registered
   `LaunchAdmission` policy returns the organization that pays, or raises `SpendRefused`. It
   only decides: one launch may ask it more than once, so it counts and reserves nothing. The
   payer checked is the payer billed: each caller stores what the policy returned as the new
   row's `organization_id`, or passes it to the children a fan-out queues, so nothing resolves
   `launch_organization` a second time after the check. Otherwise a member who switches
   organizations mid-request could be checked against one organization and billed to another.
2. **Where it runs.** Beside each existing `enforce_ceiling`, after any idempotent replay:
   jobs, run groups, comparisons, campaign launches and joins, agent and grading retries,
   operator run-group retries, additional gradings, the first validity-gate rung, Harbor
   checks, trial analysis, plugin runs (Analyze, refinements, triggers and Slack), Task QA
   when it starts a runtime, and trace uploads. A fan-out asks once for each payer:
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
4. **How it answers.** 402 with a message that names no amount, since the person asking may not
   be allowed to read the balance. A plugin run's refusal is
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
- **Holding an amount at admission.** Accepted work goes on, so the check is a point read and a
  launch or download admitted before the balance is spent finishes.
- **Gating in the worker at dequeue.** The person who asked would hear minutes later.
- **For sandbox compute.** Sandboxes lock the row and hold their time; saved-file downloads
  use the general download admission above. See [ADR-0090](adr-0090-sandboxes.md).

## Consequences

- Where the registered policy refuses, new work stops until an owner adds credit, while running
  work finishes.
- The two `ADD COLUMN ... REFERENCES` statements hold each table's lock while the new key
  is checked; production row counts were not measured.
- `JobService.submit` in the worker has no production caller and is not gated.
