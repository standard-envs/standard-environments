---
type: adr
title: "ADR-0101: Read workflow lanes from stored trace runs"
description: "The workflow lanes endpoint counts stored runs by lane and returns the newest run from each lane."
tags: [adr, workflows, traces]
timestamp: "2026-12-25"
status: stable
related:
  - "okf/adrs/adr-0079-live-agent-tracing.md"
  - "okf/architectures/trace-data.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1640"
  - "https://linear.app/standard-environments/issue/STA-1611"
  - "https://linear.app/standard-environments/issue/STA-1610"
---

# ADR-0101: Read workflow lanes from stored trace runs

## Context

The workflow's lanes sit between the workflow and its runs. The runs endpoint returns
50 runs by default. Counting that page undercounts busy lanes and can omit lanes whose
newest run falls on a later page. A lane's newest run can end while an older run is still open.

## Decision

Read the workflow's stored trace runs in one grouped statement for each lane's run count,
whether any run is open, and its newest run. Include active and ended runs. Share the run list's
newest-first order, authorization and run projection. Order lanes by
their newest run's activity. [Trace Data](../architectures/trace-data.md#live-workflow-runs-sta-1139)
defines these rules.

Use the workflow's existing folder notice for the lane read. Run starts, ends and reopens
send that notice. An ordinary batch in an existing run sends a run notice, so the open
run can update independently of the lane list.

## Consequences

A workflow's lane counts cover its stored run history. An open lane list can show the
previous counts and cost for an active run until its next read.
