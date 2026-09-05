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
timestamp: "2026-09-05T18:48:12Z"
status: stable
sources:
  - "docs/harbor-harness-provider-matrix.md"
  - "services/api/openapi.json"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-09-05T18:48:12Z"
  method: "automated-schema-check; re-attested after ticket 170's trial-analysis-readiness endpoints, which do not touch /agents"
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

`GET /agents` resolves every native Harbor 0.21 harness against the caller's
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
metadata, and retained proof fields. A fresh exact gateway smoke can expose only
its proven model as `gateway_proven`; missing gateway lifecycle configuration,
stale evidence, or a moved source proof keeps the harness unavailable.

## Example Gateway-Proven Item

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
