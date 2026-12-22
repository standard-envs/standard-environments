---
type: adr
title: "ADR-0040: Run CLIs through a user’s API proxy"
description: "Each provider login binds its proxy URL and client key. The selected CLI uses that connection directly."
resource: "services/api/src/ge_api/services/api_proxy.py"
tags: [adr, credentials, gateway, plugins]
timestamp: "2026-12-22"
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
including on regrade. Since 2026-12-21 the model keeps its own name in the record,
and the proxied roles and reported provider go in the provider value
(`api-proxy-agent-openai`), so pages show `grok-4.7` and not a `proxy-agent/` name.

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

## Hosted team proxy launch scope (2026-12-22, STA-1073)

For hosted team execution once worker materialization (Slice 11) and a
team-capable lane (`supports_team_harness`, [ADR-0080](adr-0080-hosted-team-harness-execution.md))
are enabled, `ProxyUse.team_seat` and `ProxyUse.team_judge` build dedicated
`ProxyUse(kind="team", ...)` grants from a frozen proxy binding, signing
`job_id`, `workflow_run_id`, `role` (`agent` or `judge`), `seat` (for agents),
one exact model slug, `channel`, and explicit `protocol` (`messages`,
`responses`, `chat_completions`, `openai`, or native `gemini`, pairing
`antigravity-cli` with `antigravity` and `gemini-cli` with `google`). No live
launch path invokes these helpers yet (`supports_team_harness` remains `False`).
`ProxyUse.job` refuses `team-harness` jobs so team launches cannot fall back to
a credential's full saved model list.

Team grants keep public proxy client keys inside mediation: `proxy_material`
uses `proxy_address(..., mediated=True)` and signs a JWT through `proxy_key`
even when `tailnet_id` is unset. At `/cli-proxy`, public proxy rows pre-reject
tokens whose unverified payload does not claim `kind="team"` before reading the
secret store; private proxies keep `peer_transport` leasing while public team
proxies resolve DNS with `public_address`, refuse non-public or mixed answers,
and pin the checked IP with `Host` and TLS SNI (`public_transport`).

Before and after spooling each request body, `/cli-proxy` checks that the
credential is live and unrotated, the job is `RUNNING` with matching
`workflow_run_id`, `submitted_by`, and no `cancel_requested_at`, the stored
`JobSeatCredential.binding` (for `agent`) or `JobCredential(JUDGE)` plus
`JobEnv` `REWARDKIT_JUDGE`/`REWARDKIT_MODEL` (for `judge`, matching the
credential's provider) matches the grant's credential, exact model, channel,
and protocol with no empty-list fallback and no prefix stripping, refuses
credential-bearing query parameters (`key`, `api_key`, `access_token`) on team
grants, rejects trailing non-whitespace bytes after the root JSON object, and
verifies the HTTP path matches the signed protocol: `/v1/messages` and
`/v1/messages/count_tokens` (`messages`), `/v1/responses` and
`/v1/responses/compact` (`responses`), `/v1/chat/completions`
(`chat_completions`, `openai`), or `POST /v1beta/models/{model}:{action}` for
`generateContent`, `streamGenerateContent`, and `countTokens` (`gemini`,
authenticating upstream with `x-goog-api-key` and allowing only the `alt` query
parameter). Ordinary single-agent, chat, analysis, and review callers keep
their existing proxy scope and direct-public behavior.
