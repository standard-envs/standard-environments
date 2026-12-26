---
type: adr
title: "ADR-0068: Reasoning effort on every gateway route"
description: "A gateway route takes a reasoning level on every registry provider whose model list names tiers, bounded by those tiers; an own-key route with no public list reads its key's listing. A plugin's pick of a model with no tiers takes the harness's own levels."
resource: "packages/ge-core/src/ge_core/harbor/launch_options.py"
tags: [adr, gateway, reasoning-effort, launch-options, own-key]
status: stable
timestamp: "2026-12-22"
sources:
  - "packages/ge-core/src/ge_core/harbor/launch_options.py"
  - "services/api/src/ge_api/services/jobs.py"
  - "services/api/src/ge_api/services/endpoints.py"
  - "services/api/src/ge_api/services/team_submission.py"
  - "services/api/src/ge_api/services/harbor_checks.py"
  - "packages/ge-core/src/ge_core/adapters/provider_http_catalogs.py"
  - "services/api/src/ge_api/services/model_catalogs.py"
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

1. **Every registry provider may take the level.** `GATEWAY_OPTION_PROVIDERS[reasoning_effort]`
   lists the credential providers in `MODEL_PROVIDERS`. The picker matches `CatalogModel.provider`.
   Admission uses the gateway model's prefix for public and own-key routes and the catalog
   provider for a self-hosted deployment.
2. **The model's tiers bound the value.** The page offers, and admission admits, only levels the
   picked model's current catalog row lists that the harness also accepts. OpenRouter,
   CheaperInference, DeepSeek and Gradiated list tiers. OpenAI,
   Anthropic and Google key listings carry none, so those routes show no level until a tier
   source exists. A plugin's CLI pick is the exception since 2026-12-22: the plugin hands the
   level to the CLI itself and admission does not read it, so for a model with no tiers the card
   offers the harness's own list, with "Harness default" first. That covers a harness whose list
   is fixed (claude-code, opencode, pi). codex, antigravity-cli, grok-build and muse-code take
   their list from the model's row, so they still show no level there. The Harbor checks picker
   and trial launches keep the rule above.
3. **Listing rows name their provider.** Every provider HTTP listing sets
   `CatalogModel.provider`, so the page can match an own-key model to the provider list. A list
   stored before 2026-12-19 names none, and `StoredAccountCatalogs.read` fills in the key's
   provider.
4. **An own-key route falls back to its key's listing.** `gateway_option_models` reads the public
   list first, so OpenRouter is unchanged. When that list is not fresh it reads the listing
   `admit_own_key_price` kept on the `ModelAdmission`, and lists the key live only when nothing was
   kept. Runs and Harbor Checks both pass the route's credential.
5. **No new refusal.** The tier-without-effort check still reads the public list. A CLI or API
   launch must name a level when that list gives the model tiers (OpenRouter). A provider with no
   public list (DeepSeek, Gradiated) runs at its own default, as before.
6. **Self-hosted effort is optional** ([STA-1674](https://linear.app/standard-environments/issue/STA-1674)).
   Individual launches and team seats check an explicit level against the caller's live deployment
   by alias. Two servers can list different levels for the same model. The catalog provider is
   `self_hosted` and the routed model stays `self-hosted/<model>`. The server's thinking switch
   and default effort supply no extra choices.

## Why

Gateway effort (#896, 2026-10-13) listed `("openrouter",)` because OpenRouter was then the only
gateway provider. DeepSeek, Gradiated, CheaperInference and the own-key OpenAI and Anthropic rows
came later and never joined the list. The pinned LiteLLM (1.109.0) already carries the level
upstream on each of those routes (local echo probe, 2026-12-19): `deepseek/` sends
`reasoning_effort` with `thinking: enabled`, `openai/` passes `reasoning_effort` and Responses
`reasoning.effort` as sent, and `anthropic/` sets a thinking budget or `output_config.effort`.
So the gateway needs no change.
