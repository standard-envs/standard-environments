---
type: adr
title: "ADR-0040: Run CLIs through a user’s API proxy"
description: "Each provider login binds its proxy URL and client key. The selected CLI uses that connection directly."
resource: "services/api/src/ge_api/services/api_proxy.py"
tags: [adr, credentials, gateway, plugins]
timestamp: "2026-12-24"
status: stable
sources:
  - "services/api/src/ge_api/services/api_proxy.py"
  - "services/api/src/ge_api/routers/cli_proxy.py"
  - "services/api/src/ge_api/services/tailnets.py"
  - "services/api/src/ge_api/services/jobs.py"
  - "services/api/src/ge_api/services/plugin_runs.py"
  - "services/worker/src/ge_worker/plugin_runs.py"
  - "services/api/migrations/versions/20261212_api_proxy.py"
related:
  - "okf/adrs/adr-0092-refinement-job-admission.md"
  - "okf/architectures/platform-gateway.md"
  - "okf/architectures/run-submission.md"
  - "okf/architectures/run-analysis-plugin.md"
links:
  - "https://linear.app/standard-environments/issue/STA-852"
  - "https://linear.app/standard-environments/issue/STA-1431"
  - "https://linear.app/standard-environments/issue/STA-1563"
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
run or chat generation is active. Refinement jobs use the same route with a grant of
their own kind, for one role's model, until the job ends or its access does
([ADR-0092](adr-0092-refinement-job-admission.md), decision 10). External orders
have no GE run row and expire after the review workflow's hour. The public proxy
accepts static client keys, so the app cannot enforce this lifetime on a direct
public connection.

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

## A team database over the same network (2026-12-23, STA-1431)

The saved Tailscale key also reaches a workflow's own Postgres
([ADR-0092](adr-0092-refinement-job-admission.md), decision 17). That is the one private
connection that something other than the API opens. The API joins the network once, to try
the connection before it is saved. Afterwards the refinement job joins it from its own
machine, with the owner's key, and reads the database there. For CLI proxies nothing
changes: only the API opens those connections, and no runner gets the network's key.

The API could have carried the rows instead. It would then run a job's queries on a
person's server and hold each connection open for as long as they take.

A job that holds the key can reach whatever that key may reach, so an owner should save one
whose tag opens the database's port and nothing else. Settings returns the day a key was
saved, because Tailscale ends a key after 90 days at most. A key that a saved connection
uses cannot be removed.

## Hosted team proxy launch scope (2026-12-22, STA-1073)

The worker uses `ProxyUse.team_seat` for a frozen seat binding and
`ProxyUse.team_judge` for the independent judge's saved selectors and key.
Both issue `ProxyUse(kind="team", ...)` grants. Each signature covers
`job_id`, `workflow_run_id`, `role` (`agent` or `judge`), `seat` (for agents),
one exact model slug, `channel`, and explicit `protocol` (`messages`,
`responses`, `chat_completions`, `openai`, or native `gemini`, pairing
`antigravity-cli` with `antigravity` and `gemini-cli` with `google`). Hosted team grants require an installed
Batch operator ([ADR-0080](adr-0080-hosted-team-harness-execution.md)).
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
their existing proxy scope and direct-public behavior. Since 2026-12-24 their keys for
a private proxy also work on the native Gemini path
([below](#the-key-of-a-startsh-run-and-geminis-own-path-2026-12-24-sta-1585)). So does
a refinement job's grant for a private proxy, for the role's one model only, because an
eval's Antigravity judge calls that path and names its model there.

## A model name sent without its level (2026-12-24, STA-1563)

Behind a gateway address, Antigravity's CLI takes the level off a model's name (agy 1.6.3
and 1.6.4). For `gemini-4-neon-high` it sends `gemini-4-neon` and `reasoning_effort: high`.
For an `-xhigh` name it sends no effort. A grant holds full names, so these calls got a 403.

`/cli-proxy` now puts the issued name back into a `/v1` body and sends the rest as it came.
It does so for a provider whose CLI row has an `effort_suffix_pattern`, today Antigravity's.
An exact issued name is matched first. Otherwise the sent name must be an issued name
without its last `-part`. When several match, `reasoning_effort` picks the one that ends in
it. With none sent, it is the one whose level the pattern does not know. A call that does
not come down to one model is refused. A public proxy key of an ordinary run skips this route.

Each 403 of `/cli-proxy` itself is logged at INFO as `cli proxy refused: check=...`, with what
is known by then of the credential, operation, launch, seat and issued models. A key is never
in it, nor the model name the caller sent, as a key can stand in its place.

## The key of a start.sh run, and Gemini's own path (2026-12-24, STA-1585)

A package's `start.sh` ([ADR-0098](adr-0098-launch-from-a-packages-start-sh.md)) starts a
team itself and picks each seat's model. A saved proxy login lists the models of one
provider. A private proxy's key therefore opened one provider's models for such a run, and
no native Gemini call, which `/cli-proxy` took from team and refinement grants alone.

The worker now signs that key with a kind of its own, `ProxyUse("start_sh", ...)`. Each
call must carry a signature made for this saved proxy, and its job must be `RUNNING`, be
launched with `start_sh`, have the same `workflow_run_id` and no `cancel_requested_at`. A
call with a body is checked again after the upload. The body names one plain model
(letters, digits, `.`, `_`, `:` and `-`, in parts joined by `/`), or the Gemini path does,
and that name goes to the proxy as sent. The key opens any model that this one proxy
serves until the run ends. That is no more than a public proxy login gives the same
launcher, which then holds the proxy's own key. A key signed as `job` with no model still opens the login's saved list.

`GET /v1/models` is passed on for this kind and answers 403 for every other, because the
list names models that their keys do not open. A CLI may ask for it when it starts.

The native Gemini path takes every kind of private key, each for the models it already
opens. Nothing technical had kept it to those two: the path, the `alt` query and the
`x-goog-api-key` header are checked and passed on in the same way. An ordinary Antigravity
run keeps calling `/v1/chat/completions`, where its gateway channel points it.
`gemini-cli` takes no proxy login.
