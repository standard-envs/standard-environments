---
type: architecture
title: "Harbor Harness and Provider Matrix Architecture"
description: "Comprehensive architectural matrix and credential routing contract for the 40 native Harbor 0.21.0 agent harnesses."
resource: "packages/ge-core/src/ge_core/harbor/provider_support.py"
tags:
  - architecture
  - harbor
  - agent-harness
  - provider-matrix
  - model-routing
  - openrouter
timestamp: "2026-08-30T14:24:00Z"
status: stable
sources:
  - "docs/harbor-harness-provider-matrix.md"
  - ".notes/tickets/functional/152-harbor-harness-provider-matrix.md"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-30T14:24:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/oidc-byok-vaulting.md"
  - "okf/schemas/agent-roster.md"
  - "okf/research/acceptance-trials.md"
depends_on:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
implements:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
supersedes:
  - "docs/harbor-harness-provider-matrix.md"
---

# Harbor Harness and Provider Matrix Architecture

## Overview and Background

Harbor (version 0.21.0) provides a unified benchmark execution harness supporting 40 distinct autonomous software agents. However, each agent harness imposes unique assumptions regarding model name formats, authentication channels, environment variables, and supported model providers.

The `ge-core` provider support layer (`packages/ge-core/src/ge_core/harbor/provider_support.py`) establishes a formal gatekeeper and routing architecture that validates model-agent compatibility prior to launching sandbox trials.

## Harness Verification Taxonomy

Every agent harness in Harbor 0.21.0 is evaluated and classified across three rigorous tiers of verification:

1. **Source-Proven**: The harness possesses a measured static provider gate in `provider_support.py`, documented model separators (e.g. `/` vs `:`), verified credential paths, and pinned implementation SHA references.
2. **Runtime-Proven**: The harness has successfully executed in a live production environment with full trajectory streaming and retained trial artifacts (e.g., `grok-build` on OpenRouter `openrouter/stealth/ox-alpha`).
3. **Unverified / Unsupported**: The harness lacks static gating, expects unsupported environment configurations (e.g., direct host `os.environ` mutation), or fails model name canonicalization checks.

```
+-------------------------------------------------------------------------+
|                    HARBOR 0.21.0 AGENT HARNESS ROSTER                   |
|                                                                         |
|  Source-Proven & Runtime-Proven:                                        |
|    - deerflow        (agent env, OpenRouter / OpenAI / Anthropic)       |
|    - grok-build      (agent env, OpenRouter / xAI / OpenAI)             |
|    - trae-agent      (connection, OpenRouter / OpenAI / Anthropic)      |
|    - codex           (connection, OpenAI / Anthropic / Direct Keys)     |
|    - claude-code     (connection, Anthropic First-Party & OAuth)        |
|    - aider           (connection, Multi-provider via LiteLLM)           |
|    - goose           (connection, Block Inc. Tool Execution Framework)  |
|                                                                         |
|  Specialized Provider Gated:                                            |
|    - qwen-coder      (DashScope / Qwen API key channel)                 |
|    - gemini-cli      (Google Vertex / AI Studio API channel)            |
|                                                                         |
|  Unverified in GE Sandboxes (Fail-Closed Gate):                         |
|    - cline-cli       (expects provider:model formatted strings)         |
|    - hermes          (requires host os.environ bypass)                  |
|    - kimi-cli        (untested credential delivery channel)             |
+-------------------------------------------------------------------------+
```

## Credential Delivery Channels

The architecture categorizes agent auth mechanisms into three explicit delivery channels:

1. **`connection` Channel**: The agent harness accepts a structured `MODEL_CONNECTION` configuration dictionary defining endpoint base URLs, API keys, and model identifiers. Used by Codex, Claude Code, Aider, Goose, Qwen-Coder, and Trae-Agent.
2. **`agent env` Channel**: The agent expects environment variables injected directly into the agent container runtime via `_get_env` or `_resolve_env` (e.g., `OPENROUTER_API_KEY`, `ANTHROPIC_API_KEY`). Used by Cline, DeerFlow, and Grok-Build.
3. **`host env` Channel**: The agent attempts to read directly from the host operating system's `os.environ`. This channel is intentionally disabled and blocked in General Environments to preserve sandbox multi-tenancy and security boundaries.

## OpenRouter Routing Compatibility Gate

OpenRouter serves as the multi-model virtual gateway in General Environments. Exactly three harnesses meet the dual criteria of **source-gate eligibility** and **safe credential injection** for OpenRouter:

- **`deerflow`**: Injects `OPENROUTER_API_KEY` into container environment; standard `/` model separator.
- **`grok-build`**: Injects `OPENROUTER_API_KEY` with OpenRouter base URL; proven in S4 acceptance trials.
- **`trae-agent`**: Passes custom OpenAI-compatible endpoint configurations via connection settings.

All other harnesses targeting OpenRouter virtual models are rejected at job submission time with a descriptive `400 Bad Request` schema error, preventing silent failures in remote worker pools.
