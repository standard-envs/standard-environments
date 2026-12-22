---
type: research
title: "LiteLLM 1.97.0 Runtime Route Inventory"
description: "Route inventory used to define the public inference facade allowlist while keeping LiteLLM management IAM-only."
resource: "services/gateway-runtime/src/ge_gateway_runtime/main.py"
tags:
  - litellm
  - cloud-run
  - security
  - byok
timestamp: "2026-09-13T00:00:00Z"
status: draft
sources:
  - "infra/litellm/gcp/variables.tf"
  - "services/gateway-runtime/src/ge_gateway_runtime/main.py"
  - "infra/litellm/gcp/tests/security.tftest.hcl"
related:
  - "okf/adrs/adr-0007-platform-gateway-on-cloud-run.md"
  - "okf/runbooks/platform-gateway-cloud-run.md"
depends_on: []
---

# LiteLLM 1.97.0 Runtime Route Inventory

The OpenAPI document from the then-deployed, digest-pinned LiteLLM 1.97.0 image (the gateway is now pinned to 1.109.0) has
521 paths. Thirteen are health-prefixed and 150 begin with known management
families such as key, model, user, team, budget, spend, configuration,
credential, organization, files, batches, fine-tuning, vector-store, guardrail,
or MCP. A denylist would inherit every new or overlooked route as public, so the
runtime facade uses an allowlist.

## Public runtime contract

| Route | Methods | Reason |
| --- | --- | --- |
| `/chat/completions`, `/v1/chat/completions` | POST | OpenAI-compatible chat harnesses |
| `/completions`, `/v1/completions` | POST | Legacy completion harnesses |
| `/embeddings`, `/v1/embeddings` | POST | Embedding calls |
| `/responses`, `/v1/responses` | POST | Responses harnesses |
| `/responses/compact`, `/v1/responses/compact` | POST | Server-side Responses compaction |
| `/v1/messages`, `/v1/messages/count_tokens` | POST | Anthropic-compatible harnesses |
| `/v1/models`, `/v1/models/{id}` | GET | Model discovery for the scoped virtual key |

Raw paths with encoded `?`, `#`, dots or backslashes are refused; encoded slashes
remain valid for clients looking up a model ID such as `vendor/model`.

Response listing, retrieval, cancellation, and input-item routes are excluded.
They are not required by the supported harness contract and could create a
cross-job object-discovery surface when several routes share one upstream
provider account.

A named route (2026-11-09) is `/k/<saved key name>` before a route in this table. The facade
checks the rest of the path against the same allowlist plus the one route below, and it needs an SE key. See "One SE key
reaches every saved API key" in `okf/architectures/platform-gateway.md`.

One route is served only as a named route (`_NAMED_ONLY_EXACT`, 2026-12-22,
[ADR-0087](../adrs/adr-0087-classification-through-the-gateway.md)); without
`/k/<saved key name>` it answers 404:

| Route | Methods | Reason |
| --- | --- | --- |
| `/v1/systemone` | POST | Decisions models such as OpenRouter's Jev, which chat routes refuse |

LiteLLM 1.109.0 serves the same route as `/systemone`, and OpenAI's decisions format as
`/v1/decisions` and `/decisions`. None of those three is served.

## Private contract

The facade answers its own `/healthz` liveness check. Other routes are private, including
upstream health, docs/OpenAPI/UI, model
registration and inspection, key mint/revoke, users, teams, organizations,
budgets, global spend, usage logs, provider credentials, files, batches,
fine-tuning, vector stores, guardrails, and MCP administration. The facade
returns 404 before fetching a Cloud Run token or contacting LiteLLM.

The LiteLLM service itself has no `allUsers` invoker. The public facade service
account has `roles/run.invoker` on LiteLLM but receives no master key, provider
secret, Secret Manager role, Cloud SQL role, or volume. GE control-plane
principals need both Cloud Run IAM and the LiteLLM master key.
