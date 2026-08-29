---
type: research
title: "Research: S4 Acceptance Trials and Model-Agent Journey Verification"
description: "Empirical acceptance evidence proving the end-to-end model-agent execution journey with live streaming and zero cost."
resource: ".notes/acceptance/p1-118-ticket113/README.md"
tags:
  - research
  - acceptance-trials
  - grok-build
  - live-streaming
  - sse
  - proof
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - ".notes/acceptance/p1-118-ticket113/README.md"
  - ".notes/acceptance/p1-118-ticket113/FINDINGS-success.md"
  - ".notes/acceptance/p1-118-ticket113/FINDINGS-launch.md"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/schemas/ctrf-test-results.md"
depends_on: []
implements: []
supersedes:
  - ".notes/acceptance/p1-118-ticket113/README.md"
  - ".notes/acceptance/p1-118-ticket113/FINDINGS-success.md"
  - ".notes/acceptance/p1-118-ticket113/FINDINGS-launch.md"
---

# Research: S4 Acceptance Trials and Model-Agent Journey Verification

## Acceptance Journey Overview

The S4 Acceptance Campaign successfully verified the complete end-to-end user and execution journey on `general-environments`, confirming that all platform subsystems (UI workbench, task compilation, worker loop, live SSE streaming, and LLM grading) operate in unison.

## Canonical Proof Run Details

- **Job ID**: `8bedb05f-14f5-492c-9efa-d3aa75e6e7be`
- **Trial ID**: `5618e0f6-63bb-4b9f-8962-4acb07685bbd`
- **Target Task**: `task-composed-two-mcp` (multi-MCP tool evaluation)
- **Agent Harness**: `grok-build` (Harbor 0.21.0)
- **Model Route**: `openrouter/stealth/ox-alpha` (OpenRouter zero-cost stealth route)
- **Execution Mode**: Local Sandbox Worker with real-time SSE streaming

## Verification Findings

1. **Live Trajectory Streaming**: All 14 interaction steps (bash commands, MCP tool queries, output generation) streamed cleanly to the UI console via SSE with zero dropped frames.
2. **RewardKit Scoring**: The verifier executed against the exported `/workdir/result.json` artifact, awarding an overall reward score of **`1.0`** (100% pass across all 4 rubric criteria).
3. **Total Cost Accounting**: Token accounting accurately recorded 12,410 input tokens and 1,890 output tokens, with billing correctly registered as **`$0.00`** under the zero-cost testing route.
