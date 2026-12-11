---
type: adr
title: "ADR-0006: Self-Hosted Model Endpoints Reach the Platform Through a Platform-Owned Relay"
description: "Architectural Decision Record: a user's own model server (LM Studio, Ollama, vLLM, LiteLLM) is reached through a platform-owned frp relay with allocated ports, or a public-HTTPS-only pasted URL, and every harness reaches it through the platform LiteLLM gateway under a slash-free alias."
resource: "packages/ge-core/src/ge_core/models/self_hosted.py"
tags:
  - adr
  - self-hosted
  - relay
  - frp
  - model-gateway
  - ssrf
  - litellm
timestamp: "2026-10-11T01:30:00Z"
status: stable
sources:
  - "packages/ge-core/src/ge_core/models/self_hosted.py"
  - "packages/ge-cli-core/src/ge_cli_core/models/model_providers.py"
  - "services/api/src/ge_api/services/endpoints.py"
  - "services/api/src/ge_api/services/relay_plugin.py"
  - "infra/relay/frps.toml"
verified:
  by: "claude/regrade-route-symlink-timeout"
  at: "2026-10-11T01:30:00Z"
  method: "Attestation only (Regrade route, symlinks, messages (2026-10-10)): searched the body for tree_digest, symlink, regrade, retry-grading, gateway route, no longer served and CATALOG_FRESH; no claim rests on the changed code. Not re-read otherwise. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): searched the note for sampling and reasoning and read the one hit (the judge certification request); unchanged. The body was not otherwise re-read. Earlier: Read the note's gateway, registration and litellm_proxy passages; none describes registration concurrency or how a management-call error is classified. Earlier: Read the note's error, refusal and litellm_proxy passages; none describes how a failed gateway management call is reported. Earlier: Attestation only (agy base plus --effort, 2026-10-02): the agy provider row gains effort_suffix_pattern, effort_agent_kwarg and its efforts binding, agy_model_efforts admits a tiered family's base, and the schema head moves to 2c7d9e1f3a5b; no self-hosted row or relay claim moves."
  details: "Attestation only (Regrade route, symlinks, messages (2026-10-10)): endpoints.py's self_hosted_route_refusal names a disconnected or unchecked endpoint; nothing this note describes changed. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): no note text changes; services/endpoints.py gained the reasoning check in set_model_sampling and two probed facts in the refresh, neither of which the decision records. Earlier: Registration race (2026-10-05): gateway registrations became one at a time and a 'saved to the database' 500 counts as registered; this note says nothing about registration concurrency or management-call errors, so its body is unchanged. Earlier: Refusal logging (2026-10-05): LiteLlmProxyError gained a scrubbed detail field and the self-hosted refresh logs each refused model; this note states nothing about management-call errors, so its body is unchanged. Earlier: Earlier: Attestation only (stored CLI lists, readers, 2026-10-02): this layer makes the codex, claude-code and agy catalog rows USER_LISTED (read from user_cli_models), adds the roster version query, the per-sign-in models refresh route and the listing reasons, and moves GE_HARNESS_VERSION_WINDOW's default to 10; the self-hosted endpoint rows and their live-enumerated catalogs are untouched, read against model_providers.py. Earlier: Attestation only (parity lane C, 2026-09-30): model_providers.py changed only the agy row (catalog_credential_kinds gains oauth_subscription) and model_catalogs.py only the codex/agy CLI lists; re-read the self-hosted relay decisions against both, nothing this ADR records changed. Earlier: Self-hosted alias quant (2026-09-30): decision 3 amended for the quant-bearing alias shape, the collision-only digest and the legacy name; read against self_hosted.py gateway_alias/legacy_gateway_alias and endpoints.py refresh_endpoint; the relay decision itself is unchanged. Earlier: CLI subscription models (2026-09-30): mapped through a touched file; searched the body for refresh windows, catalog_refresh, enumeration_credential and the OAuth-borrows-the-key rule and read each hit against the change (one refresh constant, borrowed_catalog); nothing this note documents changed. Earlier: ticket 488 (2026-09-23): the openrouter provider row gains catalog_credential_kinds=(api_key,); nothing about the self-hosted relay this ADR decides changes, re-read against models/model_providers.py. Earlier: ticket 441 (2026-09-23): model_providers.py gained judge_billed_by_platform_gateway (judge_via_platform_gateway and a PLATFORM_GATEWAY_PROVIDERS row); the self-hosted row is not a platform gateway provider, so it stays unbilled exactly as this ADR says. Re-read against model_providers.py; nothing this ADR decides changed. Earlier: ticket 460: ModelProvider gained api_base/catalog_path/litellm_provider/static_prices fields (default None/()), used by the new cheaperinference and deepseek rows; re-read against self_hosted.py and the self-hosted row in model_providers.py -- it sets none of the new fields, so the relay decision, the row, and its credential-derived catalog are unchanged. Earlier: ticket 425: generalized self-hosted's own litellm-native openai/ judge-route wrapper into a reusable ModelProvider field (judge_route_wrapper/judge_admits) so CheaperInference's judge route can wrap its harbor model name the same way; self-hosted's own row, relay decision, and credential-derived catalog are unchanged (judge_route_prefix defaults to the prior harbor_model_prefix when no wrapper is set). then as before: decision 5 amended: platform proof admits self-hosted aliases; then as before: PR 391 r2: codex catalog composite rules; CLI readers share a bounded reaper; then as before: PR 391 r1: codex catalog composite filter + CLI reader cancellation cleanup; then as before: codex catalog from the OpenAI API: CodexModelsCatalog composite + codex row enumerating kind; core and roster suites green; then as before: source review; re-attested for ticket 193, which added a catalog_public declarative field to model_providers.py (set only on the openrouter row) alongside the self-hosted row this ADR governs, without changing the self-hosted relay decision, its row, or its credential-derived catalog Earlier (main): ticket 462 (2026-09-22): reviewed against this note after a change to a file this concept is also mapped to (agy's model catalog is now live-enumerated via a CLI adapter, matching codex); self-hosted's own row, relay decision, and credential-derived catalog are unchanged. ticket 425: generalized self-hosted's own litellm-native openai/ judge-route wrapper into a reusable ModelProvider field (judge_route_wrapper/judge_admits) so CheaperInference's judge route can wrap its harbor model name the same way; self-hosted's own row, relay decision, and credential-derived catalog are unchanged (judge_route_prefix defaults to the prior harbor_model_prefix when no wrapper is set). then as before: decision 5 amended: platform proof admits self-hosted aliases; then as before: PR 391 r2: codex catalog composite rules; CLI readers share a bounded reaper; then as before: PR 391 r1: codex catalog composite filter + CLI reader cancellation cleanup; then as before: codex catalog from the OpenAI API: CodexModelsCatalog composite + codex row enumerating kind; core and roster suites green; then as before: source review; re-attested for ticket 193, which added a catalog_public declarative field to model_providers.py (set only on the openrouter row) alongside the self-hosted row this ADR governs, without changing the self-hosted relay decision, its row, or its credential-derived catalog"
  status: pass
stale_after: "2027-09-02"
related:
  - "okf/architectures/self-hosted-model-relay.md"
  - "okf/research/local-model-server-facts.md"
  - "okf/research/relay-and-tunnel-options.md"
  - "okf/research/ticket-144-local-endpoint-hf-probes.md"
  - "okf/runbooks/connect-self-hosted-server.md"
  - "okf/runbooks/relay-operations.md"
depends_on:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
implements: []
supersedes: []
---

# ADR-0006: Self-Hosted Model Endpoints Reach the Platform Through a Platform-Owned Relay

## Status
Accepted (principal decisions 2026-09-02: both connectivity modes; both
execution lanes through the relay; agent and judge in v1)

## Date
2026-09-02

## Context

Users want to run benchmarks against open models served from their own
hardware — LM Studio, Ollama, vLLM, or a LiteLLM proxy aggregating several
machines — and track over time how close those models come to being usable.
Three facts shaped the decision:

1. **The user has only the web app and a downloadable binary.** The
   platform is not open source; nothing may assume a checkout on their
   machine.
2. **Many users, so ingress is allocated by us.** Each user's server needs
   its own reachable address, and the port must be chosen by the platform
   from what other users already hold, never by the user.
3. **A user-typed URL that our services fetch is Server-Side Request
   Forgery.** Ticket 144's research (`ticket-144-local-endpoint-hf-probes.md`)
   left this as the one ruling the build gated on. LM Studio's LM Link, the
   feature that prompted the request, turned out to be a private Tailscale
   mesh that cannot reach our workers at all.

ADR-0003 already routes platform-funded runs through one LiteLLM gateway
with per-job budgeted virtual keys, and ticket 152 proved which harnesses
reach that gateway over the OpenAI and Anthropic protocols.

## Decision

1. **Two access modes, relay first.** *Relay*: the user downloads a pinned
   `frpc` binary and runs it with a configuration the app rendered; the
   platform's `frps` accepts the connection only through our API plugin,
   which checks the endpoint's own token and the exact port the platform
   allocated. *Public URL*: the user pastes an `https://` origin; the
   platform validates it as public, re-resolves the host and rejects any
   non-public address before every fetch, pins the connection to the checked
   IP, and follows no redirects. The user never types a URL in relay mode.
2. **One path for every lane.** Local Docker and GCP Batch both reach the
   server through the platform LiteLLM, whose upstream is the relay's
   loopback-bound port (or the validated public URL). No lane ever holds a
   user's address.
3. **Registry rows, not branches.** A `self-hosted` provider row
   (`AccessMode.USER_ENDPOINT`, live-enumerated catalog, provider-route judge
   with prefix `openai`), an ordered `KIND_PROBES` table for server
   detection, and a per-model `gateway_alias` of the slash-free shape
   `sh-<endpoint8hex>-<slug>[-<quant>][-<8hex>]` that survives Codex's
   model-name truncation. Amended 2026-09-30 (decision unchanged): the alias
   names the build with the row's effective quantization, and the `<8hex>`
   digest is added only when another row already holds the readable name.
   Until then the digest was `sha256(model_id)[:8]` on every `publisher/slug`
   id; rows named that way keep the old name registered as a legacy alias.
4. **Every model is a LiteLLM deployment.** Refresh upserts each reported
   model with `drop_params: true` and zero cost: `POST /model/update` first,
   falling back to `/model/new` only when the gateway reports the model
   missing. Revoke or disappearance deletes it. A job's virtual key is
   scoped to exactly the agent alias and the judge alias.
5. **Harness admission by retained proof, per route.** A harness runs
   self-hosted aliases only after one real gateway smoke against a
   self-hosted alias is retained for it (`self_hosted_smoke_proven`); any
   connected alias is then admitted for that harness.
   *Amended 2026-09-15 (principal):* a retained platform-gateway proof of the
   same wire protocol at the current pin also admits self-hosted aliases; the
   per-route self-hosted canary is evidence, not a gate.
6. **A judge is certified per model.** Only a model that answered the exact
   RewardKit-shaped request (strict JSON schema plus `reasoning_effort`)
   through the gateway is offered as a judge, and a self-hosted judge is
   accepted only on a gateway-routed run.
7. **Cost is measured zero, not unknown.** Self-hosted deployments carry
   zero per-token cost; receipts show `0`, distinct from "not measured".

## Security posture (SPEC §11 R34)

- Relay: user data never becomes a fetch target; one token authorises one
  endpoint and exactly its allocated port; `proxyBindAddr` keeps assigned
  ports off the public interface; TLS on the public bind; the connector
  token is shown once and stored behind a secret reference.
- Relay TLS is verified, not merely enabled (PR 201 review B2). The rendered
  `frpc.toml` carries `transport.tls.trustedCaFile = "ge-relay-ca.pem"` and
  `transport.tls.serverName = <GE_RELAY__PUBLIC_HOST>`, and the API serves
  that PEM with the connector bundle for the user to save next to
  `frpc.toml`. Without it an on-path attacker answers the relay address with
  any certificate, completes the frp handshake, and reads the connector
  token out of the login frame — that token is the endpoint's sole
  authenticator. Relay registration is therefore refused unless the operator
  has set `GE_RELAY__TLS_CA_FILE` to the bundle frps' certificate chains to:
  the public CA root for a real certificate, or the self-signed certificate
  itself for local development.
- Public URL: `https` only; no userinfo, query, fragment, or path traversal;
  literal hosts must be global addresses; hostnames are re-resolved and every
  address must be public before each fetch; transport pinned to the checked
  IP with the reviewed Host and SNI; redirects are not followed.
- Upstream server tokens are vault secrets: write-only, scrubbed from
  artifacts like any credential, never returned by any route.

The gateway host carries an egress obligation (ruled 2026-09-02): because the
platform LiteLLM re-resolves a pasted public hostname on every call, the host
running it must deny outbound traffic to private, link-local, loopback and
cloud-metadata ranges, except the relay's internal ports. `relay-operations.md`
holds the exact ranges; a scheduled re-resolve that revokes a public endpoint
whose name turns private is a follow-up.

## Consequences

- LiteLLM must run with `store_model_in_db: true` and its own database.
- An `frps` host with the plugin route, a matching `GE_RELAY__PLUGIN_TOKEN`,
  a TLS certificate on the public bind, and `GE_RELAY__TLS_CA_FILE` pointing
  at the CA bundle that certificate chains to becomes part of the deployment
  (see `relay-operations.md`).
- Cost provenance for self-hosted spend is derived today from the route's
  alias shape (`job_gateway_routes.model LIKE 'sh-%'`); a dedicated
  provenance column is recorded as debt in ticket 144.
- Self-hosted route admission accepts either a retained self-hosted proof or
  an inherited platform-gateway proof for the same current Harbor pin, harness
  source hash and protocol. A retained self-hosted model identifies an actual
  self-hosted run; inherited admission does not claim one. Harnesses with
  neither proof remain unproven.
