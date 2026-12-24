---
type: adr
title: "ADR-0039: Compute charges post to the ledger from an organization's enrollment"
description: "A close hands itself to the registered accounting policy once, in its own transaction. An organization's charges_from is NULL until it is enrolled, and triggers refuse a time already past."
resource: "services/worker/src/ge_worker/metering.py"
tags: [adr, metering, ledger, organizations, billing]
timestamp: "2026-12-24T00:00:00Z"
status: stable
sources:
  - "services/worker/src/ge_worker/metering.py"
  - "services/api/migrations/versions/20261212_ledger_compute_charge.py"
  - "services/api/src/ge_api/db/tables/identity.py"
  - "services/api/src/ge_api/db/tables/ledger.py"
related:
  - "okf/architectures/compute-usage-metering.md"
  - "okf/architectures/organizations.md"
  - "okf/adrs/adr-0020-accounts-see-charges-not-cost.md"
  - "okf/adrs/adr-0043-organization-balance-and-grants.md"
  - "okf/adrs/adr-0047-stripe-usage-meter-delivery.md"
  - "okf/adrs/adr-0048-per-user-transfer-metering.md"
links:
  - "https://linear.app/standard-environments/issue/STA-831"
  - "https://linear.app/standard-environments/issue/STA-741"
---

# ADR-0039: Compute charges post to the ledger from an organization's enrollment

## Status

Accepted 2026-12-12 for [STA-831](https://linear.app/standard-environments/issue/STA-831). On
2026-12-24 (STA-1062) what an entry holds, which attempts are charged and the options not taken
moved out of this repository, to the build that takes payments and owns that code. This note keeps
the part that code here follows; with no policy registered a close posts nothing.

## Decision

1. **`record_close` calls the registered `ComputeAccounting` policy** in the close's transaction,
   only when that call inserted the close, so a repeated close does nothing twice. Every close and
   recovery path goes through it: the live meter, the terminal ack, the reconcile sweep, the Cloud
   Run jobs (plugin runs, Task QA, trace conversions) and the refinement jobs
   ([ADR-0092](adr-0092-refinement-job-admission.md)).
2. **`organizations.charges_from` is the enrollment boundary**, NULL for each new organization. Two
   triggers refuse an insert or a change that sets it before the clock at that write
   (`clock_timestamp()`, not the transaction start `now()`). Clearing it or rewriting the same value
   passes. So an enrollment can never reach back over work already launched.
3. **The boundary is a column here, not a row elsewhere.** Zero publishes only the `organizations`
   columns it lists, so `charges_from` reaches no browser.

## Consequences

The migration's downgrade is refused while an organization is enrolled or a charge is posted. The
`compute_charge` enum value stays.
