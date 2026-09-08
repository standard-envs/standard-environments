---
type: research
title: "ALE Claw"
description: "Source evidence, compatibility requirements and integration status for ALE Claw."
tags:
  - agents
  - harbor
  - benchmark-native
status: draft
sources:
  - resource: "okf/agents/catalog.json"
  - resource: "https://github.com/rdi-berkeley/agents-last-exam/blob/75a3f866535946b67f9a57e4f158eb30ad50be8a/ale_run/agents/ale_claw/harness/agent_loop.py"
  - resource: "https://github.com/rdi-berkeley/agents-last-exam/blob/75a3f866535946b67f9a57e4f158eb30ad50be8a/ale_run/agents/ale_claw/harness/model/unified_loop.py"
generated:
  by: "process:benchmark-native-harness-survey"
  at: "2026-09-08T18:00:00Z"
stale_after: "2026-12-08T18:00:00Z"
related:
  - "okf/agents/README.md"
  - "okf/agents/integration.md"
depends_on: []
implements: []
supersedes: []
---

# ALE Claw

The local Agents Last Exam Git checkout is pinned at `75a3f866535946b67f9a57e4f158eb30ad50be8a`. The ALE Claw loop subclasses a CUA computer agent and maintains a mutable message history to compact context while a session continues. Memory flushing and transcript recording are part of the loop, with separate computer, filesystem and delegated tools.

The code license is Apache-2.0; task data has separate `LICENSE-DATA` terms. The source contains additional CLI harness integrations. Existing-agent launch wrappers are recorded by the inventory without automatically promoting them to distinct benchmark-authored loops.

Integration wave 4 requires a desktop observation/action bridge, computer lifecycle ownership, image retention and coordinate behavior, memory state, and cancellation that stops delegated work. Validate retained transcripts and component usage before enabling a supported task pairing. No Harbor runtime proof has been recorded.

## Catalog identities

| Identifier | Name | Status |
| --- | --- | --- |
| `ale-claw` | ALE Claw | discovered |

## Reviewed source entrypoints

- [harness/agent_loop.py](https://github.com/rdi-berkeley/agents-last-exam/blob/75a3f866535946b67f9a57e4f158eb30ad50be8a/ale_run/agents/ale_claw/harness/agent_loop.py)
- [model/unified_loop.py](https://github.com/rdi-berkeley/agents-last-exam/blob/75a3f866535946b67f9a57e4f158eb30ad50be8a/ale_run/agents/ale_claw/harness/model/unified_loop.py)
