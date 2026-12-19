---
type: adr
title: "ADR-0068: Reasoning effort on every gateway route"
description: "A gateway route takes a reasoning level on every provider in the registry, bounded by the picked model's catalog tiers; an own-key route reads those tiers from its key's listing."
resource: "packages/ge-core/src/ge_core/harbor/launch_options.py"
tags: [adr, gateway, reasoning-effort, launch-options, own-key]
status: stable
timestamp: "2026-12-19"
sources:
  - "packages/ge-core/src/ge_core/harbor/launch_options.py"
  - "services/api/src/ge_api/services/jobs.py"
  - "web/src/lib/launch-options.ts"
  - "infra/litellm/config.yaml"
related:
  - "okf/schemas/agent-roster.md"
  - "okf/architectures/harbor-harness-matrix.md"
---

# ADR-0068: Reasoning effort on every gateway route

Agreed in the session of 2026-12-19 and tracked in
[STA-1091](https://linear.app/standard-environments/issue/STA-1091), after codex on a DeepSeek
own-key route showed "This harness cannot set reasoning effort on the selected route." for
`deepseek/deepseek-flash`, a model whose catalog lists tiers.

## Decision

1. **Every registry provider takes the level.** `GATEWAY_OPTION_PROVIDERS[reasoning_effort]` is
   derived from `MODEL_PROVIDERS`: each row's credential provider (the name the page matches) and
   model prefix (the name admission matches). A new provider row needs no code edit.
2. **The model's tiers bound the value.** The page offers, and admission admits, only levels the
   picked model's fresh catalog row lists that the harness also accepts; a model with no tiers
   offers no control.
3. **An own-key route reads its key's listing.** `gateway_option_models` takes the route's
   credential and reads that key's listing (the one `admit_own_key_price` already read), since an
   own-key provider has no public catalog.
4. **A launch naming no level is not refused on an own-key route.** The tier-without-effort check
   still reads the credential-less catalog, which an own-key provider cannot serve, so a CLI or
   API launch without a level runs at the provider's default, as before.

## Why

Gateway effort (#896, 2026-10-13) listed `("openrouter",)` because OpenRouter was then the only
gateway provider. DeepSeek, Gradiated, CheaperInference and the own-key OpenAI and Anthropic rows
came later and never joined the list. The pinned LiteLLM (1.109.0) already carries the level
upstream on each of those routes (local echo probe, 2026-12-19): `deepseek/` sends
`reasoning_effort` with `thinking: enabled`, `openai/` passes `reasoning_effort` and Responses
`reasoning.effort` as sent, and `anthropic/` sets a thinking budget or `output_config.effort`.
So the gateway needs no change.
