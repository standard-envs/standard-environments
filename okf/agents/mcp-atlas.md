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

The Harbor adapter in `ge_core.benchmark_agents.atlas:MCPAtlasAgent` invokes the pinned Node.js harness in the task environment. `install_atlas.sh` installs the immutable source and upstream npm lock; the build and actual native loop pass HTTP-fixture probes for tool execution and max-turn failure. The adapter retains native conversation/error logs and emits schema-checked Harbor ATIF without inventing missing token usage. The `mcp-atlas-lhaw` Python agent is a separate [discovery](discoveries.md), not a substitute source pin.

The task must supply its native sandbox API (`MCP_SANDBOX_URL`) and image identifier (`image` or `GE_ATLAS_IMAGE`), not merely a generic MCP endpoint. Explicit model credentials use `LLM_API_KEY` and `LLM_BASE_URL` (OpenAI aliases are accepted). The upstream client appends `/v1/chat/completions`; the adapter removes a trailing `/v1` from the supplied base. Optional `enabled_tools`, `system_prompt` and validated native `agent_options` preserve the native request contract.

Actual benchmark sandbox/grader trials and a retained task image/model pairing are pending. The pinned npm installation also reported 13 audit findings (1 low, 4 moderate, 8 high); source fidelity does not waive dependency review. This adapter stays unavailable in API submission.

## Catalog identities

| Identifier | Name | Status |
| --- | --- | --- |
| `mcp-atlas-reference` | MCP Atlas Reference | adapting; unavailable |

## Reviewed source entrypoints

- [agent-evals/agent-eval.ts](https://github.com/scaleapi/mcp-atlas/blob/f24ba3fb0bfa484c86acb28431fad6d7282455f9/services/agent-harness/src/mcp-agent/agent-evals/agent-eval.ts)
- [mcp-agent/handler.ts](https://github.com/scaleapi/mcp-atlas/blob/f24ba3fb0bfa484c86acb28431fad6d7282455f9/services/agent-harness/src/mcp-agent/handler.ts)
- [mcp-client/sandbox-client.ts](https://github.com/scaleapi/mcp-atlas/blob/f24ba3fb0bfa484c86acb28431fad6d7282455f9/services/agent-harness/src/mcp-agent/helpers/mcp-client/sandbox-client.ts)
