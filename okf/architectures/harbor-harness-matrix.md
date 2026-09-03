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
timestamp: "2026-09-02T14:00:00Z"
status: stable
sources:
  - "docs/harbor-harness-provider-matrix.md"
  - ".notes/tickets/functional/152-harbor-harness-provider-matrix.md"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-09-02T13:31:00Z"
  method: "source review and retained live gateway canary"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/oidc-byok-vaulting.md"
  - "okf/architectures/self-hosted-model-relay.md"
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

The per-harness route matrix with source, smoke, and blocker evidence lives in
`okf/research/harbor-gateway-route-matrix.md`; the retained proof ledger is
`okf/research/gateway-smokes.json`.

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
|    - claude-code     (OAuth or Anthropic-compatible gateway)            |
|    - aider           (connection, Multi-provider via LiteLLM)           |
|    - goose           (connection, Block Inc. Tool Execution Framework)  |
|                                                                         |
|  Specialized Provider Gated:                                            |
|    - qwen-coder      (DashScope / Qwen API key channel)                 |
|    - gemini-cli      (Google Vertex / AI Studio API channel)            |
|                                                                         |
|  Unverified in GE Sandboxes (Fail-Closed Gate):                         |
|    - codex           (OAuth or OpenAI-compatible gateway, fork d18be1ce) |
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

OpenRouter serves as the multi-model virtual gateway in General Environments. Four harnesses meet the dual criteria of **source-gate eligibility** and **safe credential injection** for an OpenRouter-backed route:

- **`deerflow`**: Injects `OPENROUTER_API_KEY` into container environment; standard `/` model separator.
- **`grok-build`**: Injects `OPENROUTER_API_KEY` with OpenRouter base URL; proven in S4 acceptance trials.
- **`trae-agent`**: Passes custom OpenAI-compatible endpoint configurations via connection settings.
- **`claude-code`**: Preserves its primary subscription-CLI identity while an alternative Anthropic-compatible LiteLLM route supplies `ANTHROPIC_BASE_URL` and a scoped gateway key. A retained canary proved exact model identity and reward through LiteLLM's `/v1/messages` endpoint.

Other harnesses targeting OpenRouter virtual models remain fail-closed until their exact pinned source and retained runtime evidence prove the route. In particular, the pinned Codex adapter keeps only the final slash-delimited model segment before `--model`. The registry and submission preflight expose that exact blocker while leaving Codex's native OAuth and OpenAI API-key route available.

## Self-Hosted Route (ticket 144, ADR-0006)

A second gateway route, proven per harness exactly like the OpenRouter one
and never inherited from it. A user's own server (LM Studio, Ollama, vLLM,
LiteLLM) is registered as platform-LiteLLM deployments under slash-free
aliases `sh-<endpoint8hex>-<slug>-<8hex>`, where the trailing digest is
`sha256(model_id)[:8]` and is present whenever the slug differs from the
model id; the alias shape sidesteps Codex's model-name truncation. `ge registry smoke-gateway --harness <name> --model
sh-…` retains a proof with `provider = "self-hosted"`, which sets
`routing.self_hosted_smoke_proven` on the roster row; any connected alias of
the caller is then admitted for that harness through
`HarnessRegistryView.self_hosted_plan`.

| Harness | Protocol through the gateway | Self-hosted proof |
|---------|------------------------------|-------------------|
| goose | OpenAI-compatible | retained 2026-09-02: ace-diy task 4 on `sh-695e164a-qwen-qwen3.8-27b-401f` (recorded under the 4-hex digest then in force; the same model resolves to `…-401ffb2c` today), three runs (`912ffa89…` 0.375, `c8d13f4e…` 0.625, `e1230fb4…` 0.875), judge through the same alias, jobs recorded with dates |
| claude-code | Anthropic-compatible (`/v1/messages`, translated by LiteLLM) | not yet retained |
| codex | OpenAI Responses (`/v1/responses`) with the slash-free alias | not yet retained |
| qwen-coder, aider, trae-agent, pi | OpenAI-compatible | not yet retained |

Until a proof is retained the roster offers no self-hosted alias for that
harness and the settings page says so; the launcher disables the harness
with its reason.
