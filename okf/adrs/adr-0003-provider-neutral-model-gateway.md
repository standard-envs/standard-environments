---
type: adr
title: "ADR-0003: Provider-Neutral Model Gateway and Credential Isolation"
description: "Architectural Decision Record defining the provider-neutral model routing contract, separating OAuth subscription tokens from API keys and enforcing static gate verification."
resource: "packages/ge-core/src/ge_core/ports/model_gateway.py"
tags:
  - adr
  - model-gateway
  - provider-matrix
  - credential-isolation
  - openrouter
  - cheaperinference
  - oidc
timestamp: "2026-12-12T16:44:03Z"
status: stable
sources:
  - "packages/ge-core/src/ge_core/ports/model_gateway.py"
  - "packages/ge-core/src/ge_core/adapters/cheaperinference_catalog.py"
  - "packages/ge-cli-core/src/ge_cli_core/models/platform_gateway_providers.py"
verified:
  by: "claude/fold-docs-into-okf"
  at: "2026-10-03T18:32:42Z"
  method: "Docs folded into okf (2026-10-03): attestation only for the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Earlier: Attestation only (stored CLI lists, launcher, 2026-10-02): this layer adds ModelCatalog.listed_release and AgentModelCatalogRead.listed_release (openapi), and the launcher's per-release card reads, listing poll and refresh; the gateway port gains one optional catalog field; no gateway or routing claim moves."
  details: "Docs folded into okf (2026-10-03): the frontmatter no longer names docs/harbor-harness-provider-matrix.md as a source and superseded document, deleted with the docs/ tree. Body unchanged. Earlier: Attestation only (stored CLI lists, readers, 2026-10-02): this layer makes the codex, claude-code and agy catalog rows USER_LISTED (read from user_cli_models), adds the roster version query, the per-sign-in models refresh route and the listing reasons, and moves GE_HARNESS_VERSION_WINDOW's default to 10; the gateway decision and its routing rules are unchanged, read against the diff. Earlier: CLI subscription models (2026-09-30): mapped through a touched file; searched the body for refresh windows, catalog_refresh, enumeration_credential and the OAuth-borrows-the-key rule and read each hit against the change (one refresh constant, borrowed_catalog); nothing this note documents changed. Earlier: ticket 488 (2026-09-23): CatalogUnavailableReason gains listing_unsupported for a credential whose provider row names no catalog kind; the port's gateway contract this ADR decides is unchanged, re-read against ports/model_gateway.py. Earlier: PR 480 round 4 (2026-09-23): the per-million conversion shifts the exponent exactly instead of dividing, so a quote past the 28-digit context is not rounded before the bound; re-read against _per_token. Earlier: PR 480 round 3 (2026-09-23): the price bound is one function, bound_price, next to PRICE_FRACTIONAL_DIGITS; both adapters call it; re-read against ports/model_gateway.py. Earlier: PR 480 round 2 (2026-09-23): the quantizer rounds up (ROUND_CEILING) and the adapter that implements it, cheaperinference_catalog.py, is now a source; re-read against _per_token there and against PRICE_FRACTIONAL_DIGITS in model_gateway.py. Earlier: ticket 481 (2026-09-23): consequences note the 18-digit price bound and that a padded provider price is quantized rather than refused; read against model_gateway.py. Earlier: ticket 460 lane: decision 4's DeepSeek note now says a user's own DeepSeek key funds a run; only the judge route remains unbuilt. Read against model_providers.py and platform_gateway_providers.py. Earlier: ticket 460: deepseek added as a third PLATFORM_GATEWAY_PROVIDERS row (native litellm provider prefix, no openai wrapping); ge-core platform-gateway-providers and model-providers suites green, ruff and mypy clean. Earlier: Added a registry-driven platform provider boundary and verified OpenRouter and CheaperInference admission, live catalog registration, and a paid Cloud Run LiteLLM canary."
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/architectures/oidc-byok-vaulting.md"
  - "okf/schemas/agent-roster.md"
depends_on: []
implements: []
supersedes: []
covers:
  # Deleted with docs/ (2026-10-03); kept so a change at this path still maps here.
  - "docs/harbor-harness-provider-matrix.md"
---

# ADR-0003: Provider-Neutral Model Gateway and Credential Isolation

## Status
Accepted

## Date
2026-08-26

## Context
Harbor supports 40 autonomous agent harnesses (46 at the current pin, oracle and nop among them, in `HARBOR_PINNED_NATIVE_AGENT_NAMES`; the provider support table adds 12 benchmark agents for 58 rows), but each harness possesses divergent assumptions about model providers, authentication mechanisms, and model name formats. Furthermore, evaluating commercial models requires supporting multiple credential modalities:
- First-party API keys (OpenAI, Anthropic, Google Vertex).
- Virtual model aggregators (OpenRouter).
- Subscription OAuth tokens (OpenAI Codex `auth.json`, Claude Code OAuth tokens).

Directly coupling individual workers and harnesses to arbitrary vendor SDKs or passing unvetted environment variables into agent containers creates severe security vulnerabilities, credential leak risks, and high error rates from incompatible model identifier strings.

## Decision
We establish a **Provider-Neutral Model Gateway & Gating Architecture**:

1. **Typed Model Gateway Port (`ModelGateway`)**:
   - Defines a standardized interface for model routing, pricing lookups, and token metering (`packages/ge-core/src/ge_core/ports/model_gateway.py`).
2. **Strict Credential Channel Classification**:
   - `connection`: Structured configuration injection for harnesses supporting programmatic base URLs and keys (Codex, Claude Code, Aider, Goose).
   - `agent env`: Explicitly sanctioned container environment variable injection for supported agents. It is the route a key takes to the agent, not where the key comes from: DeerFlow and Grok-Build resolve theirs through a `model_connection`, and a gateway run hands it over in the row's `gateway_channel.api_key_env` (DeerFlow `OPENROUTER_API_KEY`, Grok-Build `OPENAI_API_KEY`).
   - `host env`: Prohibited. Reading from worker host `os.environ` is strictly blocked in production execution.
   - Each row of `PINNED_HARNESS_PROVIDER_SUPPORT` records the channel as a `KeyResolution` (`model_connection`, `harbor_env`, `scoped_env`, `os_environ`, `undetermined`; since 2026-08-25) and the source seam as a `HarnessRoutingMechanism` (since 2026-08-29). `os_environ` is the prohibited `host env`, and the platform never fills it; `undetermined` fails closed. The two fields are independent. All four `connection` harnesses read a `model_connection`: Codex and Claude Code as `external_cli` harnesses, Aider and Goose through `resolved_model_connection`. Twelve harnesses use `agent_env`; ten of them, DeerFlow and Grok-Build among them, also read a `model_connection`, `nemo-agent` reads `harbor_env` and `kimi-code` `scoped_env`.
3. **Static Model Gating**:
   - Every agent harness must have a verified provider gate in `ge_core/harbor/provider_support.py`.
   - Submitting jobs with unverified provider-harness combinations or incompatible model name formats (e.g. `:` vs `/`) fails closed at job validation time.
4. **Operator Provider Registry and Dynamic Rows**:
   - Platform-funded providers use a provider-qualified name. Unqualified legacy
     names remain OpenRouter; `cheaperinference/<model>` never aliases to it. An
     exact target (`ModelTarget`) holds an OpenRouter model by that unqualified
     name, also when a launch names it `openrouter/<id>` (2026-11-11), and a
     request names a target it refuses with a 422, never a 500.
     460 (#476) added `deepseek/<model>` as the third row in the same registry
     (`PLATFORM_GATEWAY_PROVIDERS`), after OpenRouter and CheaperInference (#338),
     proving a new provider is a row, not new code; a user's own DeepSeek key
     funds a run the same way (see `okf/architectures/platform-gateway.md`).
     Since 2026-11-10 (#1703) a DeepSeek key also judges, like every other
     own-key provider; no platform-funded DeepSeek judge is wired.
     STA-1082 (2026-12-18) added Gradiated the same way: an own-key row only,
     no platform-funded route, its listing priced from Gradiated's public catalog.
   - [ADR-0040](adr-0040-cli-api-proxy.md) adds per-user CLI proxy destinations
     behind the same gateway. BYOK models can be listed and run without a price.
     A missing token rate is stored as null.
   - Dynamic provider catalogs are stored as provider-tagged LiteLLM database
     rows. Rows reference a process environment variable and never contain the
     upstream API key value.
   - Catalog pricing is an estimate. Provider usage records remain authoritative
     when a marketplace route settles at a different price.

## Consequences

### Positive
- Prevents silent runtime failures during remote evaluations on GCP Batch.
- Protects user credentials and eliminates cross-tenant key leakage.
- Cleanly supports OpenRouter virtual models for capable harnesses (`grok-build`, `deerflow`, `trae-agent`).

### Negative
- New agent harnesses added to Harbor cannot be used immediately without defining an explicit provider gate and credential mapping in `ge-core`.

- Prices carry at most `PRICE_FRACTIONAL_DIGITS` (18) fractional digits, the route
  columns' scale; a provider that pads past it is quantized to that scale, rounding up
  so a stored price never undercounts the quoted one, not refused (481). The per-million
  shift is an exact exponent move, so a quote wider than the decimal context still rounds up.


## Implementation status — 2026-09-05

The current model-gateway port exposes provider-neutral catalog and route contracts; metering also has its own port. The active [gateway architecture](../architectures/platform-gateway.md), [harness matrix](../architectures/harbor-harness-matrix.md), and [credential architecture](../architectures/oidc-byok-vaulting.md) qualify the original decision. New routes require source and retained runtime evidence; provider neutrality is not a promise that every harness works with every model.
