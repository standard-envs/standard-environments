---
type: research
title: "MCP Atlas reference harness"
description: "Source evidence, compatibility requirements and integration status for MCP Atlas reference harness."
tags:
  - agents
  - harbor
  - benchmark-native
status: draft
sources:
  - resource: "okf/agents/catalog.json"
  - resource: "https://github.com/scaleapi/mcp-atlas/blob/f24ba3fb0bfa484c86acb28431fad6d7282455f9/services/agent-harness/src/mcp-agent/agent-evals/agent-eval.ts"
  - resource: "https://github.com/scaleapi/mcp-atlas/blob/f24ba3fb0bfa484c86acb28431fad6d7282455f9/services/agent-harness/src/mcp-agent/handler.ts"
  - resource: "https://github.com/scaleapi/mcp-atlas/blob/f24ba3fb0bfa484c86acb28431fad6d7282455f9/services/agent-harness/src/mcp-agent/helpers/mcp-client/sandbox-client.ts"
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

# MCP Atlas reference harness

The acquired archive contains a TypeScript agent harness and a separate Python MCP sandbox service. The original [MCP Atlas repository](https://github.com/scaleapi/mcp-atlas) was checked on 2026-09-08. Acquisition metadata omits a commit SHA, so the reviewed harness pin was recovered by comparing GitHub's immutable tree at `f24ba3fb0bfa484c86acb28431fad6d7282455f9` with the local archive: all 20 tracked blobs under `services/agent-harness/` and `LICENSE` matched. This verifies the reviewed harness files, not the entire archive or sandbox service.

The agent endpoint is `/v2/mcp_eval/run_agent`. Its sandbox client resolves tool access through the environment service, rather than a plain list of direct MCP endpoints. The pinned source must preserve model options, enabled tools, loop limits, tool result caps and optional context compaction.

Integration wave 2 must package the Node.js harness with its lockfile, bridge the sandbox API to the task environment, and retain the native conversation plus Harbor artifacts. The `mcp-atlas-lhaw` checkout is recorded separately in the survey; its history cannot establish this archive's revision. Runtime proof remains pending.

## Catalog identities

| Identifier | Name | Status |
| --- | --- | --- |
| `mcp-atlas-reference` | MCP Atlas Reference | discovered |

## Reviewed source entrypoints

- [agent-evals/agent-eval.ts](https://github.com/scaleapi/mcp-atlas/blob/f24ba3fb0bfa484c86acb28431fad6d7282455f9/services/agent-harness/src/mcp-agent/agent-evals/agent-eval.ts)
- [mcp-agent/handler.ts](https://github.com/scaleapi/mcp-atlas/blob/f24ba3fb0bfa484c86acb28431fad6d7282455f9/services/agent-harness/src/mcp-agent/handler.ts)
- [mcp-client/sandbox-client.ts](https://github.com/scaleapi/mcp-atlas/blob/f24ba3fb0bfa484c86acb28431fad6d7282455f9/services/agent-harness/src/mcp-agent/helpers/mcp-client/sandbox-client.ts)
