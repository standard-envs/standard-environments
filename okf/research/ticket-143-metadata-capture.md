---
type: research
title: "Research: Run and Trial Metadata Inventory and Capture Design"
description: "Design and inventory for capturing complete execution metadata from Harbor trials, ATIF trajectories, and RewardKit judges."
resource: ".notes/Research/ticket-143-metadata-capture-design.md"
tags:
  - research
  - metadata-capture
  - atif-trajectories
  - reward-details
  - projections
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - ".notes/Research/ticket-143-metadata-capture-design.md"
  - ".notes/Research/ticket-143-run-trial-metadata-inventory.md"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/schemas/ctrf-test-results.md"
  - "okf/architectures/content-addressed-storage.md"
depends_on: []
implements: []
supersedes:
  - ".notes/Research/ticket-143-metadata-capture-design.md"
  - ".notes/Research/ticket-143-run-trial-metadata-inventory.md"
---

# Research: Run and Trial Metadata Inventory and Capture Design

## Purpose and Scope

Ticket 143 audited and designed the metadata ingestion pipeline for evaluation runs, harmonizing output formats across Harbor (`TrialResult`), Agent Trajectory Interchange Format (ATIF `trajectory.json`), and RewardKit (`reward-details.json`).

## Metadata Sources Inventory

1. **Harbor Core Metadata**:
   - `trial.log`: Standard output and error streams from the agent container.
   - `config.json`: Pinned environment variables, resource limits, and agent configuration.
   - `result.json`: Top-level exit codes, execution duration, and agent harness metadata.
2. **ATIF Trajectory Records (`trajectory.json`)**:
   - Step-by-step agent thoughts, bash tool executions, file edits, and tool responses.
   - Token counts and latency breakdowns per step.
3. **RewardKit Grader Breakdown (`reward-details.json`)**:
   - Granular criteria scoring, rubric weights, LLM judge reasoning logs, and test assertions.

## Relational Projection vs CAS Blob Model

To maintain optimal PostgreSQL performance while enabling rich visual debugging:

```text
POSTGRES TRIAL TABLE (Indexed Relational Columns)
├── trial_id (UUID)
├── status (COMPLETED / FAILED / TIMED_OUT)
├── overall_reward (float)
├── total_steps (integer)
├── duration_ms (integer)
├── phase_setup_ms, phase_agent_ms, phase_grader_ms (integers)
└── cas_evidence_digest (sha256:...) ---> CAS STORAGE (Full JSON Payloads)
                                            ├── trajectory.json
                                            ├── reward-details.json
                                            └── trial.log
```
