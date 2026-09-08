---
type: research
title: "Handbook OpenHands"
description: "Source evidence, compatibility requirements and integration status for Handbook OpenHands."
tags:
  - agents
  - harbor
  - benchmark-native
status: draft
sources:
  - resource: "okf/agents/catalog.json"
  - resource: "https://github.com/surge-ai/handbook/blob/86505865fefe4c0565298ec7380498beb87a9049/agent_harness/src/agent_harness/openhands_agent.py"
  - resource: "https://github.com/surge-ai/handbook/blob/86505865fefe4c0565298ec7380498beb87a9049/agent_harness/src/agent_harness/openhands_runner.py"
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

# Handbook OpenHands

The acquired source metadata pins `surge-ai/handbook` to `86505865fefe4c0565298ec7380498beb87a9049`. Its `OpenHandsAgent` already implements Harbor `BaseAgent` and drives the runner using environment exec/upload/download operations. It is a benchmark-specific OpenHands integration, distinct from Harbor's built-in OpenHands agent.

The source explicitly targets single-container Handbook tasks. It expects `/app/openhands-runner/openhands_runner.py`, an isolated OpenHands SDK environment, and `/app/scripts/start.sh` for the in-container Syntara MCP proxy. Importing the adapter alone cannot establish those prerequisites.

Integration wave 1 must package the pinned source, probe these prerequisites, retain proxy and runner logs, and preserve tool-call limits and forwarded model parameters. Verify credential delivery through GE's selected route and cancellation through Harbor. No representative GE runtime proof has been recorded.

## Catalog identities

| Identifier | Name | Status |
| --- | --- | --- |
| `handbook-openhands` | Handbook OpenHands | adapting |

## Reviewed source entrypoints

- [agent_harness/openhands_agent.py](https://github.com/surge-ai/handbook/blob/86505865fefe4c0565298ec7380498beb87a9049/agent_harness/src/agent_harness/openhands_agent.py)
- [agent_harness/openhands_runner.py](https://github.com/surge-ai/handbook/blob/86505865fefe4c0565298ec7380498beb87a9049/agent_harness/src/agent_harness/openhands_runner.py)
