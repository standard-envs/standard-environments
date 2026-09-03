---
type: research
title: "Research: Local Model Endpoints and Hugging Face Probes"
description: "Empirical probes of local LLM servers (LM Studio, Ollama) and Hugging Face Inference Providers with SSRF security boundaries."
resource: ".notes/Research/ticket-144-local-endpoint-hf-probe-matrix.md"
tags:
  - research
  - local-models
  - lm-studio
  - huggingface
  - ssrf-security
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - ".notes/Research/ticket-144-local-endpoint-hf-probe-matrix.md"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/architectures/oidc-byok-vaulting.md"
  - "okf/adrs/adr-0006-self-hosted-endpoints-via-platform-relay.md"
  - "okf/architectures/self-hosted-model-relay.md"
  - "okf/research/local-model-server-facts.md"
depends_on: []
implements: []
supersedes:
  - ".notes/Research/ticket-144-local-endpoint-hf-probe-matrix.md"
---

# Research: Local Model Endpoints and Hugging Face Probes

> **Superseded framing (2026-09-02).** The ticket's original premise — "the
> user pastes their LM Link URL" — does not hold: LM Link is a private
> Tailscale mesh that keeps consumers on `localhost:1234` and cannot reach
> the platform's workers. The build decision is ADR-0006: a platform-owned
> relay with allocated ports (plus public-HTTPS-only pasted URLs), every
> harness routed through the platform LiteLLM. Server facts now live in
> `local-model-server-facts.md`; the SSRF boundaries below are the ones the
> public-URL mode implements.

## Probe Objectives

Ticket 144 empirically evaluated compatibility, latency, parameter handling, and security boundaries when connecting General Environments to local model servers (LM Studio, Ollama, vLLM) and Hugging Face Inference Providers.

## Key Probe Findings

### 1. Local Endpoint Compatibility
- **LM Studio**: Clean OpenAI Chat Completions API emulation on `http://localhost:1234/v1`. Structured JSON schema outputs supported.
- **Ollama**: Supported via OpenAI compatibility endpoint (`/v1/chat/completions`). Required configuring `OLLAMA_NUM_PARALLEL` for concurrent evaluation steps.
- **RewardKit `LLMJudge` Parameter Handling**: Certain local models reject OpenAI-specific parameters such as `reasoning_effort` or `response_format: json_object`. The Model Gateway was updated to strip unsupported parameters based on the detected model backend.

### 2. Hugging Face Router Probing
- Probed Hugging Face Inference Endpoints across 12 open-weights models (e.g., Qwen2.5-Coder, Llama-3.1).
- Metering and credit usage headers were mapped into `ge-core` token usage statistics.

## SSRF Security Boundaries

Allowing users to specify arbitrary custom model endpoint URLs introduces Server-Side Request Forgery (SSRF) risks:

1. **Private IP Blocking**: The API gateway rejects endpoint URLs targeting loopback (`127.0.0.1`, `::1`), private RFC1918 ranges (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), and link-local cloud metadata addresses (`169.254.169.254`) unless the runner is in local developer mode.
2. **DNS Rebinding Protection**: Resolved IP addresses are verified before making egress HTTP requests.
