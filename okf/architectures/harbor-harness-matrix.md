---
type: architecture
title: "Harbor Harness and Provider Matrix Architecture"
description: "Registry authority, credential channels, and retained proof for Harbor model routing."
resource: "packages/ge-core/src/ge_core/harbor/provider_support.py"
tags:
  - architecture
  - harbor
  - agent-harness
  - provider-matrix
  - model-routing
  - openrouter
timestamp: "2026-09-09T19:02:45+00:00"
status: stable
sources:
  - "docs/harbor-harness-provider-matrix.md"
  - "okf/agents/integration.md"
verified:
  by: "codex/model-selection-harness-readiness"
  at: "2026-09-08T17:10:13+00:00"
  method: "pinned Harbor source inspection and isolated fresh registry discovery; model selection component tests; retained smoke evidence is historical, with no new live run"
  status: pass
stale_after: "2027-03-07"
related:
  - "okf/architectures/oidc-byok-vaulting.md"
  - "okf/architectures/self-hosted-model-relay.md"
  - "okf/schemas/agent-roster.md"
  - "okf/research/acceptance-trials.md"
depends_on:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
implements:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
supersedes:
  - "docs/harbor-harness-provider-matrix.md"
covers:
  - "services/api/src/ge_api/adapters/harbor_roster.py"
  - "web/src/lib/harness-routing.ts"
  - "packages/ge-core/src/ge_core/harbor/harness_registry.py"
  - "packages/ge-core/src/ge_core/harbor/provider_support.py"
  - "packages/ge-core/src/ge_core/harbor/pin.py"
  - "packages/ge-core/src/ge_core/models/agent_roster.py"
  - "services/api/src/ge_api/routers/agents.py"
  - "services/api/src/ge_api/services/model_catalogs.py"
  - "services/api/src/ge_api/services/agents.py"
  - "web/src/components/agent-selector.tsx"
  - "web/src/components/openrouter-model-combobox.tsx"
  - "packages/ge-core/src/ge_core/adapters/provider_http_catalogs.py"
  - "packages/ge-core/src/ge_core/adapters/model_catalogs.py"
  - "packages/ge-core/src/ge_core/models/model_providers.py"
  - "packages/ge-core/src/ge_core/models/model_shapes.py"
  - "services/api/src/ge_api/deps.py"
  - "services/api/src/ge_api/routers/settings.py"
  - "services/api/src/ge_api/settings.py"
---

# Harbor Harness and Provider Matrix Architecture

## Benchmark-native extension

Native worker enforcement now checks the deployment-owned profile, materialized
task tree and exact model before gateway activation; see the
[integration contract](../agents/integration.md#source-bound-gateway-routing).
API preflight now admits exact server-owned profiles against stored tasks and the
fresh platform model catalog, and persists their identity for the worker.
This does not qualify any new live pairing or enable the task-aware GUI selector.

The [agent catalog](../agents/README.md) records upstream benchmark implementations
separately from native Harbor factory entries. `GET /agents/catalog` combines
that maintained inventory with native discovery; its status is documentation,
not execution authority. The canonical JSON is packaged into the ge-core wheel.

`ge_core.harbor.custom_agents` owns the approved namespaced import bindings.
The Harbor process resolves these only after GE's immutable model-route checks,
retaining the public name in configuration and run identity. All ten
bindings (five Archipelago variants, Handbook OpenHands, Atlas and three EnterpriseOps strategies) remain unavailable
in the global roster; the new task-aware API path requires retained operator
profiles and gateway proof, neither of which is seeded by catalog records.
Changing catalog status cannot enable a run. Runtime recipes, required task
shapes, and outstanding evidence are described in the integration runbook.

The registry now projects those bindings alongside the unchanged 41-entry factory
inventory. Custom channels and runtime-package fingerprints come from the binding
declarations; snapshot reuse and route planning check source drift. Native gateway
proof additionally binds its exact model and API operation, with runtime identity
recorded before execution and checked when retaining a trial. The task-profile
gate and caller credentials remain separate required checks. This routing
extension does not enable the ten custom rows in the public selector.

The shared task-admission helpers now combine profile and gateway checks, derive
prebuilt task/Compose image identities, and validate frozen profile receipts.
API and worker consumers are still pending. These helpers alone neither prove
live image availability nor authorize a request; the
[integration runbook](../agents/integration.md) records that boundary explicitly.

## Implemented contract (source checked 2026-09-05)

Harbor's installed factory, pinned revision, provider declarations, and retained
smoke ledger determine available routes. The registry in `harness_registry.py`
binds its snapshot to those inputs. A handwritten harness count or table copied
from an older Harbor release is not current admission authority.

The registry distinguishes a source-supported route from retained runtime proof
and from an explicit blocker. Credential delivery channels and wire protocols
are separate facts: OpenAI-compatible, Anthropic-compatible, and Responses
transport cannot be inferred from a harness's native subscription login.
The API roster and agent selector consume the registry contract.
The API `agents.py` service combines credential health, provider compatibility,
retained gateway proof, and model availability into each caller's roster.
The Harbor roster adapter derives native definitions and credential/provider
compatibility from the pinned runtime. The frontend `harness-routing.ts` helper
uses the served roster and catalog freshness to determine offered models and
native, platform-gateway, or self-hosted route selection.

The API `model_catalogs.py` service supplies both agent and judge catalogs. It
selects runnable credentials by provider and skips live CLI enumeration when the
caller lacks a runnable subscription credential. After provider I/O, it rechecks
API-key credential health and removes catalog models if the credential was revoked.

**Direct-API-key catalogs (ticket 191), extended to OAuth (ticket 192).**
Three provider rows enumerate live over HTTP rather than a local CLI probe:
`claude-code` (`GET api.anthropic.com/v1/models`), `openai` (`GET
api.openai.com/v1/models`, feeds `qwen-coder`), and `google` (`GET
generativelanguage.googleapis.com/v1beta/models`, feeds `gemini-cli`).
`claude-code` no longer reads the local `claude /model` CLI: its catalog
resolves a runnable Anthropic credential independent of the credential the run
itself launches with -- an API key when the caller holds one (`x-api-key`),
otherwise (192) the caller's own OAuth subscription credential (`Authorization:
Bearer` plus `anthropic-beta: oauth-2025-04-20`), so an Anthropic API key is no
longer required anywhere in the path. `AnthropicModelsCatalog.SUPPORTS_OAUTH`
is the opt-in flag; `openai` and `google` have not reviewed the header shape
and still refuse a non-API-key credential with `platform_key_missing`. `openai`/
`google` are new `access_mode=API_KEY` rows with no `harness`, so the roster's
credential-path fallback (previously `settings.credential_model_catalogs`,
now empty by default) resolves them by `(credential_provider, kind)` instead.
Each source is TTL-cached (`GE_API_CATALOG_REFRESH_DAYS`, default 7) in
`ge_core.adapters.provider_http_catalogs`, with a `POST
/settings/credentials/catalogs/refresh` action to clear the cache early. A
provider with neither a platform key nor a caller credential returns an empty
catalog with `reason=platform_key_missing` (a supplied-but-unusable credential
stays `credential_unusable`), rendered by `harness-routing.ts`'s
`catalogUnavailableReasonLabel`. The refresh action is admin-only.

The [retained route matrix](../research/harbor-gateway-route-matrix.md) and
[gateway proof ledger](../research/gateway-smokes.json) contain dated evidence.
They do not prove an untested model, a changed harness revision, or a different
execution lane works. Refresh/proof commands are explicit operations; this
source reconciliation did not run them or make paid model calls.

## Bounded OpenRouter roster and combobox (ticket 169)

OpenRouter's full catalog is too large to embed in every roster response, so
the API serves it as a bounded, searchable page instead: `single_provider_catalog`
(`services/api/src/ge_api/services/model_catalogs.py`) fetches one caller's
OpenRouter catalog on demand, and the router applies `rank_and_filter_models`
to page and search that retained snapshot without re-hitting the provider per
keystroke.

`web/src/components/agent-selector.tsx` replaced the native `<select>` for the
OpenRouter target with `openrouter-model-combobox.tsx`: a searchable combobox
that merges the embedded roster snapshot with this live, paged search. A
merged row's route badges (`direct`, `platform`) reflect what each source
currently proves — a route drops from the badge set the moment a live check
reports it unavailable *or* stale, even if the model remains reachable
through the other route; a stale live response never OR-rescues a row back
to selectable. When both the embedded snapshot and a live result carry real
metadata for the same id, the later live option's pricing and capability
fields win, so a live re-check can still correct stale price or context-
length data even when the embedded copy already had a display name. The
combobox's own search input and free-only filter stay enabled whenever live
search is reachable, even if the embedded snapshot alone has nothing
selectable; only the absence of both live search and a selectable embedded
model disables picking entirely. A failed "Show more" page keeps every
already-loaded live item and offers a retry rather than falling back to the
embedded page.

## Historical proof and self-hosted routing

The following records retain their original dates and limitations. Consult the
current registry for admission rather than treating this prose as a live roster.

## Self-Hosted Route (ticket 144, ADR-0006)

A second gateway route, proven per harness exactly like the OpenRouter one
and never inherited from it. A user's own server (LM Studio, Ollama, vLLM,
LiteLLM) is registered as platform-LiteLLM deployments under slash-free
aliases `sh-<endpoint8hex>-<slug>-<8hex>`, where the trailing digest is
`sha256(model_id)[:8]` and is present whenever the slug differs from the
model id; the alias shape sidesteps Codex's model-name truncation. `ge registry smoke-gateway --harness <name> --model
sh-…` retains a proof with `provider = "self-hosted"`, which sets
`routing.self_hosted_smoke_proven` on the roster row; any connected alias of
the caller is then admitted for that harness through
`HarnessRegistryView.self_hosted_plan`.

| Harness | Protocol through the gateway | Self-hosted proof |
|---------|------------------------------|-------------------|
| goose | OpenAI-compatible | retained 2026-09-02: ace-diy task 4 on `sh-695e164a-qwen-qwen3.8-27b-401f` (recorded under the 4-hex digest then in force; the same model resolves to `…-401ffb2c` today), three runs (`912ffa89…` 0.375, `c8d13f4e…` 0.625, `e1230fb4…` 0.875), judge through the same alias, jobs recorded with dates |
| claude-code | Anthropic-compatible (`/v1/messages`, translated by LiteLLM) | not yet retained |
| codex | OpenAI Responses (`/v1/responses`) with the slash-free alias | not yet retained |
| qwen-coder, aider, trae-agent, pi | OpenAI-compatible | not yet retained |

Until a proof is retained the roster offers no self-hosted alias for that
harness and the settings page says so; the launcher disables the harness
with its reason.

## Model selection feedback

The model picker keeps a separate **Selected model** summary with the full model
name and ID. A live-only selection retains its last known display name while
other result pages load; current catalog names refresh it. The name cache resets
when the caller, harness, or selected ID changes and never supplies routing or
availability facts. Disabled options announce their effective catalog refusal
reason as well as rendering it visually. The selected result carries a checkmark and selected label; hovering
or moving keyboard focus uses a neutral highlight and does not change the target
until click or Enter. Search and Free only filter the results, while the summary
continues to show the actual target, including a paid target hidden by Free only.
Unavailable harness names stay compact in the native dropdown; the adjacent
**Harness compatibility** disclosure retains the server's full refusal and route
facts. These display changes do not change launch admission or credential routing.

Model route labels use the roster provider name. Unpriced native API-key models
say **metered by the provider**; other unpriced options say **pricing unavailable**
rather than assuming a subscription. A usable alternate route suppresses a
refusal left over from a failed route; disabled rows retain their current reason.
