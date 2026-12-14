---
type: adr
title: "ADR-0040: Run CLIs through a user’s API proxy"
description: "Each provider login binds its proxy URL and client key. The platform gateway issues a scoped key to each run."
resource: "services/api/src/ge_api/services/api_proxy.py"
tags: [adr, credentials, gateway, plugins]
timestamp: "2026-12-12"
status: stable
sources:
  - "services/api/src/ge_api/services/api_proxy.py"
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
Each credential has its own listing. The provider registry selects the family
and the upstream protocol. Claude uses Messages. The other families use the
OpenAI-compatible endpoint.

The user can also save a reusable, ephemeral Tailscale auth key once and link it
to several proxy credentials. The control plane needs a separate userspace node
for each saved network and destination so two owners can use overlapping addresses.
A host-wide Tailscale connection cannot enforce that separation. The gateway uses
the existing authenticated callback path to reach the API. The API reads the two
secrets and opens TLS through the selected node. A linked route never falls back
to host DNS. Public proxies still use the existing IP-pinned HTTPS path.

## Consequences

A trial or plugin role selects a specific credential and model. GE registers
that pair on the existing gateway. The sandbox receives the gateway address
and a scoped key, limiting access even if the proxy key serves many providers.
For public URLs the private LiteLLM callback connects to the IP the worker checked. Passing
the origin directly to LiteLLM would allow a later DNS answer to select a
private address. The existing gateway hook token authenticates this route.
A proxy can assert a vendor model ID without proving which model actually
answered. Evaluation configurations separate proxy agent and judge results
from vendor rounds under the `api-proxy` provider, including on regrade.
External reviewers already authenticate with the owner's SE key. Their orders
use the named route `/k/<credential>/<model>` with that key. The gateway
checks the requested model against the credential's listing. Neither type of
runner receives the proxy secret. A trial still needs a verified harness transport.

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
