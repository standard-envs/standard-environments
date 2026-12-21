---
type: adr
title: "ADR-0040: Run CLIs through a user’s API proxy"
description: "Each provider login binds its proxy URL and client key. The selected CLI uses that connection directly."
resource: "services/api/src/ge_api/services/api_proxy.py"
tags: [adr, credentials, gateway, plugins]
timestamp: "2026-12-12"
status: stable
sources:
  - "services/api/src/ge_api/services/api_proxy.py"
  - "services/api/src/ge_api/routers/cli_proxy.py"
  - "services/api/src/ge_api/services/jobs.py"
  - "services/api/src/ge_api/services/plugin_runs.py"
  - "services/worker/src/ge_worker/plugin_runs.py"
  - "services/api/migrations/versions/20261212_api_proxy.py"
related:
  - "okf/architectures/platform-gateway.md"
  - "okf/architectures/run-submission.md"
  - "okf/architectures/run-analysis-plugin.md"
links:
  - "https://linear.app/standard-environments/issue/STA-852"
---

# ADR-0040: Run CLIs through a user’s API proxy

## Decision

A person who already manages CLI logins behind a proxy can register one API
proxy credential per provider in Settings. The user controls the HTTPS
base URL and the proxy client key. OAuth subscriptions and direct keys keep
their existing credential types.

The vault stores the secret separately. When the user saves, replaces or refreshes a
credential, GE reads the model IDs from the proxy’s `/v1/models`.
Each credential has its own listing. GE matches visible CLI slugs to plain
model IDs when the versioned listing lacks ownership. A registered
`owned_by` provider determines the route even when another provider uses
the same model family. Without a recognized owner, GE uses the credential's
family prefixes. The provider registry selects the upstream protocol. Claude uses Messages. The other families use the
OpenAI-compatible endpoint.

The user can also save a reusable, ephemeral Tailscale auth key once and link it
to several proxy credentials. The control plane needs a separate userspace node
for each saved network and destination so two owners can use overlapping addresses.
A host-wide Tailscale connection cannot enforce that separation. The API uses
the selected node for discovery and private CLI requests. Public discovery
checks the destination and pins its address for the request.

## Consequences

The proxy already manages the provider login. A task, CLI judge or plugin role
selects it in place of the CLI login. Its model calls bypass LiteLLM. For a
public proxy, the CLI receives the saved base and client key. The proxy sets
the scope of that key, so use a dedicated key on trusted runners. A private
connection uses the app's streaming route with a key bound to the credential,
network, URL and vault version. Only the API opens the private connection.
Its signed grant covers the selected models while the task workflow, plugin
run or chat generation is active. External orders have no GE run row and
expire after the review workflow's hour. The public proxy accepts static client
keys, so the app cannot enforce this lifetime on a direct public connection.

An SE key authorizes the external reviewer to retrieve its order. The CLI uses
the connection in that order. A backend with network access can call the
proxy with the same base and client key. There is no named GE gateway route.

A proxy can report a model name without proving which model answered. Evaluation
configurations group proxy agent and judge results under the `api-proxy` provider,
including on regrade. Since 2026-12-21 the model keeps its own name in the record.
The proxied roles and the reported provider go in a separate `api_proxy` key that
counts toward the digest, so pages show `grok-4.7` and not a `proxy-agent/` name.

Proxy discovery asks for the pinned Codex version. GE saves the visible
models' supported effort levels, default, context and modalities. The picker
and task admission use that same snapshot. Older ID-only listings use the
matching CLI's vocabulary until the owner refreshes them.

Model prices describe usage. The compute ledger is independent of those
estimates. BYOK runs can proceed with expired or absent model rates. Keep
reported cost and token counts. Display may show the last known price. Admission
uses current quotes and leaves expired rates out of the estimate. Direct
OpenRouter compares the known subtotal to the ceiling even when other targets
have no quote. An absent rate is distinct from a published zero rate.

Downgrading requires retiring saved tailnets, proxy credentials and routes
the previous schema cannot represent. The migrations stop before discarding
those records or replacing unknown prices with invented amounts.
