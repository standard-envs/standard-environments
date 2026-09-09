---
type: schema
title: "Schema: Agent Roster and Harness Interface Contract"
description: "JSON contract and Pydantic schema for the /agents endpoint response, harness metadata, and model route capabilities."
resource: "packages/ge-core/src/ge_core/models/agent_roster.py"
tags:
  - schema
  - agent-roster
  - harbor-harness
  - provider-routes
  - api-contract
timestamp: "2026-09-09T21:41:01Z"
status: stable
covers:
  - "services/api/src/ge_api/schemas.py"
sources:
  - "docs/harbor-harness-provider-matrix.md"
  - "services/api/openapi.json"
  - "packages/ge-core/src/ge_core/adapters/direct_openrouter_gateway.py"
  - "services/api/src/ge_api/routers/agents.py"
  - "services/api/src/ge_api/services/agents.py"
verified:
  by: "claude/lane-229d-admission"
  at: "2026-09-09T17:24:14Z"
  method: "229d follow-on: deployment-wide AWS RUNNING cap (AwsBatchSettings.max_running_jobs, test_aws_running_jobs_are_capped_deployment_wide), slot ceiling evaluated before matrix expansion (test_aws_ceiling_refuses_before_resolving_sandboxes_or_expanding_the_matrix), disk reservation from recorded image bytes, lanesUnknown gates Run, accepts_drafts lane registry column hides draft-refusing lanes; touched governed sources re-verified by their focused suites (330 passed) and web vitest (82 passed); then as before: ticket 403: services/api/openapi.json regenerated to drop the dev header from the contract; AgentModelCatalogRead/AgentRosterRead JSON shape unchanged; then as before: automated-schema-check plus source review; re-attested and extended for ticket 193, which changed WHAT sources a gateway_proven row's model_catalog/gateway_models choices -- the platform's live OpenRouter catalog now, not LiteLlmProxyClient.list_model_ids()'s frozen table -- without changing the AgentModelCatalogRead/AgentRosterRead JSON shape this contract documents"
  status: pass
stale_after: "2027-08-31"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/architectures/self-hosted-model-relay.md"
depends_on:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
implements:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
supersedes:
  - "docs/harbor-harness-provider-matrix.md"
---

# Schema: Agent Roster and Harness Interface Contract

## Contract Overview

`GET /agents` resolves every native harness in the pinned Harbor 0.22 runtime against the caller's
credential metadata and the retained harness registry. It returns availability,
an actionable refusal reason, a model catalog, and source-backed routing facts.

The shared vocabulary in `ge_core.models.agent_roster` includes:

- `AgentAvailability`: `available` or `unavailable`.
- `ModelCatalogState`: `runtime_default`, `credential_derived`,
  `gateway_proven`, or `unknown`.
- `HarnessRoutingClass`: shared, adapter, subscription, credentialless, or
  unproven routing.
- `HarnessRoutingMechanism`: direct LiteLLM, resolved model connection, agent
  environment, external CLI, credentialless, or undetermined.
- `NativeAgentDefinition`: the provider, credential kinds, catalog state, and
  optional pinned-Harbor model connection for one discovered harness.

The API schema adds caller-specific credential identifiers, bounded live model
metadata, and retained proof fields. A `gateway_proven` row's `model_catalog`
and `gateway_models` are the platform's own live OpenRouter catalog (ticket
193) -- credential-less, since the row's `catalog_public` fact says the list
endpoint needs none -- filtered only by the `openrouter/*` LiteLLM wildcard,
never LiteLLM's own `/v1/models` compiled table. Only when that live fetch
is not fresh or returns no models does the row fall back to its one retained
gateway-smoke model;
missing gateway lifecycle configuration, stale evidence, or a moved source
proof keeps the harness unavailable outright.

## Example Gateway-Proven Item

`GET /agents/catalog` returns `{schema_version: 1, items: [...]}` with stable
catalog IDs, origin (`harbor_native` or `benchmark_native`), upstream source and
revision, license evidence, benchmark associations, requirements, blockers,
documentation paths, and integration status. It uses the same identity dependency
as the roster, but does not consult caller credentials or authorize execution.

Roster entries gain additive `origin` and optional `catalog_id` fields. The
initial benchmark-native adapters are shown as unavailable with a retained-proof
reason. Catalog status and caller-specific launch availability are independent.
See the [catalog](../agents/README.md) for source records and maintenance.

Unavailable benchmark-native rows explicitly return `gateway_models: null` and
`self_hosted_models: null`. The endpoint excludes unset fields, so defaults alone
do not preserve these keys. Roster and self-hosted isolation tests cover this shape.

The roster remains paginated: callers must consume every page when building a
complete selector. The web client follows `limit` and `offset` until `total` is
reached and refuses inconsistent pages. Ten custom bindings extend the 41 native
Harbor rows beyond the default 50-item page; they must not disappear silently.

```json
{
  "name": "goose",
  "state": "available",
  "credential_provider": null,
  "credential_kinds": [],
  "satisfying_credential_id": null,
  "satisfying_credential_source": null,
  "reason": null,
  "model_catalog": {
    "state": "gateway_proven",
    "choices": ["inclusionai/ling-3.0-flash-fin:free"]
  },
  "routing": {
    "classification": "shared-routing",
    "routing_mechanism": "resolved_model_connection",
    "accepted_providers": ["anthropic", "openai"],
    "model_name_separator": "/",
    "credential_channel": "model_connection",
    "source_sha256": "retained-source-sha256",
    "gateway_smoke_proven": true,
    "gateway_smoke_model": "openrouter/inclusionai/ling-3.0-flash-fin:free",
    "evidence_freshness": "fresh",
    "evidence_error": null
  }
}
```

## Self-Hosted Fields (ticket 144)

`routing` gains two facts and the item gains one optional catalog:

```json
{
  "routing": {
    "self_hosted_smoke_proven": true,
    "self_hosted_smoke_model": "sh-1a2b3c4d-qwen-qwen3.8-27b-401ffb2c"
  },
  "self_hosted_models": {
    "state": "gateway_proven",
    "choices": ["sh-1a2b3c4d-qwen-qwen3.8-27b-401ffb2c", "sh-1a2b3c4d-gemma-4-2b-b6d59dc2"],
    "freshness": "fresh",
    "models": [
      {
        "provider_model_id": "sh-1a2b3c4d-qwen-qwen3.8-27b-401ffb2c",
        "harbor_model_name": "openai/sh-1a2b3c4d-qwen-qwen3.8-27b-401ffb2c",
        "display_name": "Qwen 3.8 27B · workstation",
        "context_length": 262144,
        "supported_parameters": ["tools", "reasoning"],
        "price": null,
        "is_free": true,
        "available": true
      }
    ]
  }
}
```

- `self_hosted_smoke_proven` is set by a retained proof whose `provider` is
  `self-hosted`; `self_hosted_smoke_model` is the alias of that proof and is
  evidence, not a restriction.
- `self_hosted_models` is present only when the harness is proven *and* the
  caller has a connected server with models; its `choices` are the aliases
  the run surface may submit as `provider_model_id` with `gateway: "litellm"`.
  It is caller-private: another user's roster never lists these aliases.
- `/judges/models` lists the `self-hosted` source with only certified
  aliases, `credential_required: false`, and `judge_route_prefix: "openai"`.

## OpenRouter Catalog Completeness and Search (ticket 169)

The direct OpenRouter gateway (`packages/ge-core/src/ge_core/adapters/direct_openrouter_gateway.py`)
used to sort the eligible provider catalog alphabetically and return only
`models[:512]`, silently dropping every model past that cutoff while still
reporting `provider_total` and `truncated`. It now retains every eligible row
up to a documented safety ceiling (`_CATALOG_SAFETY_CEILING`, 8192 as of 2026 --
well above OpenRouter's real catalog size). `model_catalog.truncated` at the
*adapter* is therefore always `false`: a ceiling breach fails the whole
catalog closed (`invalid_response`) rather than serving a silently partial
one.

**The roster response bounds what it embeds per row, independently of the
adapter (PR 236 review).** `list_agent_roster` (`services/api/src/ge_api/services/agents.py`)
retains the adapter's full snapshot for search and admission, but caps each
compatible harness row's embedded `model_catalog`/`gateway_models` page to
`_ROSTER_CATALOG_PAGE_SIZE` (200) entries -- copying the whole low-thousands
catalog into every row on `GET /agents` bloated the response before search was
even usable. `provider_total` on the roster's per-row catalog is the harness's
true compatible count (not the raw provider total), and `truncated` is `true`
once that count exceeds the page. A model past the page is never lost: it is
reachable via `GET /agents/openrouter/models`, and launch admission
(`prepare_run`) never reads the roster's embedded page at all -- it checks
Harbor-routing compatibility against a freshly fetched catalog, so a page
boundary can never make a real model unlaunchable.

`GET /agents/openrouter/models` is the server-owned search and pagination
surface over that same full snapshot -- for a picker that should not need to
load the whole catalog before the caller searches it. Query parameters:

- `q` (optional): case-insensitive substring match over `provider_model_id`
  and `display_name`; exact matches rank first, then prefix, then substring,
  alphabetical within a tier.
- `free_only` (optional, default `false`): keeps only models whose
  authoritative price fields are all zero.
- `limit` / `offset`: standard pagination, `limit` clamped server-side.

Response shape:

```json
{
  "items": [ /* AgentCatalogModelRead, the same per-model shape as model_catalog.models */ ],
  "total": 42,
  "limit": 20,
  "offset": 0,
  "provider_total": 611,
  "freshness": "fresh",
  "reason": null,
  "observed_at": "2026-09-05T18:00:00Z",
  "fresh_until": "2026-09-05T18:05:00Z",
  "stale_until": "2026-09-05T18:30:00Z"
}
```

`total` is the match count after `q`/`free_only`; `provider_total` is the
whole retained catalog regardless of filter, so a client can render "showing
X of Y matches (Z total models)". The endpoint is credential-scoped and
revocation-checked identically to `GET /agents` (a revoked credential mid-
request invalidates the result); it never authorizes a run by itself -- launch
admission still re-validates the exact selected model against a fresh
snapshot in `prepare_run`.
