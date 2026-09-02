---
type: architecture
title: "Self-Hosted Model Relay Architecture"
description: "How a user's own model server becomes a platform gateway deployment: the frp relay with allocated ports, the endpoint lifecycle (create, probe, register, certify, revoke), the run path for agent and judge, and the tables behind it."
resource: "services/api/src/ge_api/services/endpoints.py"
tags:
  - architecture
  - self-hosted
  - relay
  - frp
  - litellm
  - model-gateway
  - lm-studio
timestamp: "2026-09-02T14:00:00Z"
status: stable
sources:
  - "services/api/src/ge_api/services/endpoints.py"
  - "services/api/src/ge_api/services/relay_slots.py"
  - "services/api/src/ge_api/services/relay_plugin.py"
  - "services/api/src/ge_api/db/tables/endpoints.py"
  - "packages/ge-core/src/ge_core/adapters/self_hosted_probe.py"
  - "packages/ge-core/src/ge_core/adapters/self_hosted_judge.py"
  - "packages/ge-core/src/ge_core/harbor/harness_registry.py"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-09-02T14:00:00Z"
  method: "automated-schema-check; ticket-144 unit and API suites; live relay and LM Studio probe on 2026-09-02"
  status: pass
stale_after: "2027-09-02"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/architectures/oidc-byok-vaulting.md"
  - "okf/schemas/agent-roster.md"
  - "okf/research/local-model-server-facts.md"
  - "okf/research/relay-and-tunnel-options.md"
  - "okf/runbooks/connect-self-hosted-server.md"
  - "okf/runbooks/relay-operations.md"
depends_on:
  - "okf/adrs/adr-0006-self-hosted-endpoints-via-platform-relay.md"
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
implements:
  - "okf/adrs/adr-0006-self-hosted-endpoints-via-platform-relay.md"
supersedes: []
---

# Self-Hosted Model Relay Architecture

## One path for every lane

```
user's machine: LM Studio :1234 ── frpc (downloaded; rendered frpc.toml) ──TLS──▶ frps (relay host, public :7000)
                                                                                    │ assigned port 2xxxx, bound on 127.0.0.1
platform LiteLLM ── deployment sh-<ep8>-<slug> · api_base http://relay-internal:2xxxx/v1 ──▶ frps
harness container (Docker lane or GCP Batch VM) ── OPENAI_BASE_URL / ANTHROPIC_BASE_URL + virtual key ──▶ LiteLLM
verifier container (RewardKit judge) ── OPENAI_BASE_URL + the same virtual key ──▶ LiteLLM
```

The user never types a URL in relay mode. LiteLLM's upstream is always our
relay host, so the SSRF question collapses to the operator-typed endpoint
pattern the OpenRouter route already uses. Pasted-URL mode is the only place
user data becomes a fetch target, and it carries the public-HTTPS-only rule.

## Components

| Component | Where | Role |
|-----------|-------|------|
| Provider row `self-hosted` | `ge_core/models/model_providers.py` | `AccessMode.USER_ENDPOINT`, live-enumerated catalog, run + judge surfaces, provider-route judge with prefix `openai`, admits `openai/sh-…` |
| Alias shapes | `ge_core/models/model_shapes.py` | `SELF_HOSTED_ALIAS_PATTERN` (`sh-<8hex>-<slug>`), `SELF_HOSTED_JUDGE_ROUTE_PATTERN` (`openai/sh-…`) |
| Relay settings | `ge_core/config.py` `RelaySettings` | `public_host` (unset disables relay mode), `public_port`, `internal_host`, `port_range`, `plugin_token` |
| Connector renderer | `ge_core/relay/connector_config.py` | Renders `frpc.toml` (TLS on, `loginFailExit`, `user` = first 8 hex of the endpoint id, `metadatas.token`, `localPort`, `remotePort`) and per-OS run commands |
| Release manifest | `ge_core/relay/release.py` + `infra/relay/frp-release.toml` | frp 0.71.0, six assets with sha256; the app renders download links from it |
| Plugin protocol | `ge_core/relay/plugin_protocol.py` | frp HTTP plugin request/response for `Login`, `NewProxy`, `CloseProxy`, `Ping` |
| Plugin route | `ge_api/routers/relay_plugin.py` → `services/relay_plugin.py` | `POST /relay/plugin/<token>`; constant-time token checks; decides every login and proxy |
| Slot allocator | `ge_api/services/relay_slots.py` | `SELECT … FOR UPDATE SKIP LOCKED` on the lowest free port in the configured range; release on revoke |
| Endpoint service | `ge_api/services/endpoints.py` | create, list, read, revoke, refresh (probe + register), certify judge, catalog projection |
| Probe | `ge_core/adapters/self_hosted_probe.py` | Ordered `KIND_PROBES`; pinned-IP transport, no redirects, 2 MiB cap; `/v1/messages` dialect check |
| Judge certification | `ge_core/adapters/self_hosted_judge.py` | The exact RewardKit-shaped request through the gateway under a scoped, immediately revoked key |
| LiteLLM client | `ge_core/adapters/litellm_proxy.py` | `add_model` / `delete_model` (`store_model_in_db`), `mint_scoped_key`, `extra_models` on route requests |
| Harness admission | `ge_core/harbor/harness_registry.py` | `self_hosted_smoke_proven` per harness from retained proofs; `self_hosted_plan(harnesses, alias)` |
| Web | `web/src/modules/self-hosted-servers/`, `web/src/lib/harness-routing.ts` | Settings module; launcher grouping; judge picker driven by `credential_required` and `judge_route_prefix` |

## Tables (migration `144a1b2c3d4e`, judge column `144b1c2d3e4f`)

- `model_endpoints` — `endpoint_id`, `user_id`, `label`, `access`
  (`relay` | `public_url`), `server_kind`, `public_url`,
  `connector_secret_ref`, `upstream_key_secret_ref`, `anthropic_dialect`,
  `status` (`pending` | `connected` | `disconnected` | `revoked`),
  `last_seen_at`, `last_probe_at`, `created_at`, `revoked_at`. Checks: relay
  rows have no URL and public rows have one; public URLs are `https://`;
  revoked rows carry `revoked_at`. Secrets are references only.
- `relay_slots` — `port` (primary key), `endpoint_id` (nullable, `SET NULL`),
  `assigned_at`, `released_at`; partial unique index on live assignments.
- `endpoint_models` — `(endpoint_id, model_id)`, `display_name`,
  `gateway_alias` (unique, regex-checked), tri-state `supports_tools` /
  `supports_vision` / `supports_reasoning`, `context_length`, `loaded`,
  `judge_certified_at`, `judge_certification_reason`, `seen_at`,
  `disappeared_at`.
- `job_gateway_routes.judge_model` — the certified judge alias a job's
  virtual key is also scoped to.
- The `job_submissions` env CHECK admits `REWARDKIT_JUDGE = openai/sh-…`
  alongside the OpenRouter shape (`ge_api/db/job_env_sql.py`).

## Endpoint lifecycle

1. **Create (relay)** — mint a connector token, store it behind a reference,
   allocate the lowest free slot, return the rendered `frpc.toml`, run
   commands, and digest-checked download list. Shown once. Status `pending`.
   **Create (public URL)** — `validate_public_base_url`; status `pending`.
2. **Connect** — `frps` calls the plugin: `Login` (token must match a live
   endpoint), `NewProxy` (must be `tcp`, exactly the allocated port, proxy
   name `<user>.models`) → `connected`; `CloseProxy` → `disconnected`; `Ping`
   and `Login` update `last_seen_at`.
3. **Refresh** — resolve the target (relay: `internal_host:port`; public:
   re-resolve, all addresses public), run the probe, upsert
   `endpoint_models`, register each model on LiteLLM
   (`model_name` = alias, `litellm_params.model = openai/<model_id>`,
   `api_base = <target>/v1`, `api_key` = upstream token or `"none"`,
   `drop_params = true`, costs `0.0`, `model_info` tagged with user and
   endpoint), delete models that disappeared.
4. **Certify judge** — mint a key scoped to the alias, send the
   RewardKit-shaped request (strict `{verdict, reason}` schema,
   `reasoning_effort: "medium"`, no `max_tokens`), revoke the key, record
   pass or the upstream's reason.
5. **Revoke** — delete every LiteLLM deployment, release the slot, delete
   the secrets, status `revoked`; the row stays for receipts.

## Run path

- A target whose `provider_model_id` is a self-hosted alias resolves to the
  platform gateway. The alias must belong to one of the caller's connected
  endpoints (`owned_alias_facts`) and the harness must hold a self-hosted
  proof (`registry.self_hosted_plan`). Protocol per harness comes from the
  proof registry (Goose, Codex, qwen-coder, aider, pi, trae → OpenAI-compatible;
  Claude Code → Anthropic-compatible, translated by LiteLLM).
- `REWARDKIT_JUDGE = openai/<alias>` is accepted only for a certified alias
  and only on a gateway-routed job; the worker passes it as `extra_models`
  when minting the key, and the verifier receives `OPENAI_BASE_URL` plus the
  key (`local_runner._credential_channels`).
- The roster (`/agents`) publishes `routing.self_hosted_smoke_proven` and
  `self_hosted_models` (state `gateway_proven`, choices = aliases) per
  harness; `/judges/models` lists the `self-hosted` source with certified
  aliases only, `credential_required: false`, `judge_route_prefix: "openai"`.

## Status of the live evidence (2026-09-02)

The whole chain below the harness ran for real on one Linux box: the API
with relay settings, LiteLLM 1.97.0 with `store_model_in_db` and its own
Postgres database, frps 0.71.0 (digest-verified) with the plugin route,
frpc 0.71.0 with the rendered `frpc.toml`, and LM Studio at
`127.0.0.1:1234` serving `qwen/qwen3.8-27b`.

| Step | Result |
|------|--------|
| `POST /settings/endpoints` (relay, port 1234) | `201`, slot `20000`, connector for six platforms, `frpc.toml` rendered |
| frpc login + `NewProxy` | plugin accepted; status `pending` → `connected`, `last_seen_at` set |
| `POST …/refresh` through `127.0.0.1:20000` | `server_kind: lmstudio`, `anthropic_dialect: true`, three LLMs with tools/vision/reasoning/context/loaded facts, embedding model excluded |
| LiteLLM `/model/info` | three `sh-06773e82-…` deployments, `api_base http://127.0.0.1:20000/v1`, `drop_params: true`, costs `0.0` |
| chat completion via a model-scoped virtual key | `200`, `model: sh-06773e82-qwen-qwen3.8-27b-401f`, usage reported |
| certify judge, unloadable model (`meta/muse-glimmer`) | not certified: `the gateway answered HTTP 400: … Failed to load model "meta/muse-glimmer"` |
| certify judge, loaded `qwen/qwen3.8-27b` | certified: `exact RewardKit-shaped structured output parsed`; `/judges/models` lists the alias under `self-hosted` |

Four defects surfaced only live and are fixed in the same change: frps
nests `user`/`metas` under `user` for `NewProxy`, `CloseProxy`, and `Ping`
(Login is flat); LiteLLM renders a missing model on `/model/delete` as
`{"error": {"message": …}}`, not `{"detail": …}`; LM Studio lists one key
per downloaded build (GGUF and MLX share it), which the parser now merges;
and a `max_tokens` cap on the certification call failed thinking models
that pinned RewardKit (no cap, `reasoning_effort: medium`) would grade
with.

Harness canary (same box, later the same day, Docker Engine 29 + Harbor
0.21.0): `ge registry smoke-gateway --task <ace-diy>/tasks/4 --harness goose
--model sh-695e164a-qwen-qwen3.8-27b-401f --judge sh-695e164a-qwen-qwen3.8-27b-401f`.
The `--judge` flag (added for this run) sets `REWARDKIT_JUDGE=openai/<alias>`
so the verifier grades through the same gateway alias.

| Step | Result |
|------|--------|
| goose 1.48.0 in `ace-diy-env:0.1.0`, `OPENAI_BASE_URL http://<host>:4000/v1` | one chat completion through LiteLLM to the relay to LM Studio; 7,440-byte `answer.md` written |
| verifier (`ace-diy-grader:0.1.0`, RewardKit) | five judge calls through `openai/sh-695e164a-qwen-qwen3.8-27b-401f`; `reward 0.375` (3 of 8 criteria, hurdle gate passed) |
| trial `912ffa89-4966-4e9f-aa51-9a201fb26bd6` | `exception_info: null`; 4 min 46 s wall clock; proof retained in `registry/gateway-smokes.json` with `provider: self-hosted` |
| `GET /agents` after the proof | `goose.routing.self_hosted_smoke_proven: true`; claude-code and codex still `false` |
| two more runs, same task and model | `c8d13f4e…` reward 0.625 and `e1230fb4…` reward 0.875 (7 of 8); the spread is the model's, the pipeline held |
| `--record-dir jobs/ace-diy --record-tag real-goose-lmstudio-qwen-relay` | all three jobs recorded under `jobs/ace-diy/2026-09-02__real-goose-lmstudio-qwen-relay/<start>` with `PROVENANCE.md`; `bin/jobs-index` lists them as `real` goose rows |

Two operating facts from the canary: LiteLLM must listen on an address the
task containers can route to (the LAN address, not loopback), and the judge
lane needs no credential because the verifier reaches the alias through
`OPENAI_BASE_URL` under the run's key. The remaining harnesses (claude-code,
codex, qwen-coder, aider, trae, pi) are still unproven and stay off the
self-hosted roster until their own canary is retained.

## Known shortcomings and follow-ups (2026-09-02)

Recorded with the principal's direction to document now and fix later.

| Shortcoming | Why it stands | Follow-up |
|---|---|---|
| The platform LiteLLM re-resolves a pasted public hostname on every call, after our checks (Devin, PR 201). | The gateway owns the model calls; it has no per-deployment pinned-IP transport. | The gateway host's egress policy is the control (R34 amended, `relay-operations.md`). Longer term: a gateway-less direct route for self-hosted servers, so the platform never fetches a user URL; or a patch to our self-hosted, open-source LiteLLM adding pinned egress per deployment. |
| Anthropic-dialect agents reach the server through the gateway's translation to OpenAI chat, even when the server answers `/v1/messages` natively (LM Studio, Ollama). | One deployment per model; LiteLLM picks deployments by name, not dialect. | A second deployment per model registered as an Anthropic provider, selected for Anthropic-dialect agents; or the direct route above. |
| An ambiguous create commit (server committed, client saw an error) keeps the secret material rather than destroying it; a failed post-revoke delete keeps the refs on the revoked row. | Destroying material on an unknown outcome could break a committed endpoint. | Pending deletions are retried on the user's next endpoint mutation (`sweep_pending_secret_deletions`); orphans from an ambiguous create need an operator sweep of refs without rows. |
| Only goose is proven on a self-hosted model. | Each agent needs its own retained canary. | claude-code, codex, qwen-coder, aider, trae, pi, in that order, with `--record-dir`. |
| The Anthropic-dialect chip is inferred from a 400/422 on an empty `POST /v1/messages`, verified for LM Studio only. | Ollama and vLLM statuses unverified. | Verify per server and replace the inference with per-kind facts. |
| Self-hosted spend provenance is derived from the alias prefix. | No provenance column yet. | A `CostRecord` provenance column (ticket 142 invariant). |
| Manual retries re-admit a frozen self-hosted alias (live, listed, owned, certified as a judge); run-group automatic replacements copy the frozen route as admitted (#182). | The frozen-replacement builder is synchronous and the group was admitted once. | Re-admit in `_clone_gateway_route` when the run-group retry path gains a session, or fail the attempt with a named reason. |
