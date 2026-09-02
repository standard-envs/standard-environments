---
okf_summary_path: okf/architectures/harbor-harness-matrix.md
---

> **OKF summary:** [`okf/architectures/harbor-harness-matrix.md`](../okf/architectures/harbor-harness-matrix.md)
> This legacy document remains the complete reference until migration is verified.

# Harbor harness/provider matrix

**Historical phase 1 inventory — 2026-08-28. No route is authorized by this document.**

This inventory describes the former Harbor 0.21 dependency tree. The checkout
now pins Harbor 0.22; its authoritative fail-closed source inventory is
`packages/ge-core/src/ge_core/harbor/provider_support.py`, re-derived in tests.
Ticket 152 owns the refreshed route-proof matrix and retained smokes.

The historical inventory measured:

- Harbor `0.22.0` and RewardKit `0.1.7` from
  `davidbzyk/harbor-patches@d18be1ce740308cb3a6dbd6098b78ecef029988c`
  (`packages/ge-core/pyproject.toml:63-66`, `uv.lock:1421-1452`).
- The pin moved to `d18be1ce` for Ticket 152's gateway matrix: Ticket 163's
  v0.22.0 patch stack (`7ab7e4e4`) plus one line in `agents/installed/codex.py`
  (keep the provider-qualified model after Harbor's leading prefix) and its test.
- Its native factory contains 40 entries
  (`src/harbor/agents/factory.py:24-72`). An isolated import probe loaded all
  40 agent classes with **zero class-load failures**. This proves importability
  in that probe environment, not CLI installation, authentication, launch, or
  successful task execution.

## Evidence vocabulary

- **Source-proven** means the claim is derived from the pinned adapter source.
  GE records the accepted-provider gate, key path, model separator, and source
  SHA for every row in
  `packages/ge-core/src/ge_core/harbor/provider_support.py:453-944`; a focused
  test re-derives those facts from the installed package.
- **Runtime-proven** means a retained run artifact demonstrates an actual task
  launch and completion. A class import or an `oracle`/`nop` trial is not
  provider-route proof.
- **Unverified** means the pinned source has no statically measured gate/key
  path, the GE credential channel cannot reach it, the required model-name
  shape is incompatible, or a real smoke artifact is absent. It does not mean
  “accepts any provider.” GE deliberately fails closed.

Credential channels below are `connection` (`MODEL_CONNECTION`, supplied by
GE through Harbor agent configuration), `agent env` (Harbor `_get_env` /
`_resolve_env`, also reachable from that configuration), `host env` (direct
`os.environ`, **not** populated by GE), and `?` (not statically established).
The GE exposure column is what `/agents` can currently represent, not every
capability a CLI might have outside GE.

The per-harness gateway route matrix (subscription route, alternate gateway
route, credential channel, model transformation, source evidence, smoke
evidence, remaining blocker) is generated from the pinned table at
`okf/research/harbor-gateway-route-matrix.md`.

## Complete pinned-native inventory

| Native harness | Source-proven accepted provider(s) | Model-name shape | Credential channel | Current GE `/agents` catalog/route | Load / real route proof |
|---|---|---|---|---|---|
| `oracle` | unverified; credentialless gate probe | no provider required | none | credentialless; catalog unknown | imported; no provider proof required |
| `nop` | unverified; credentialless gate probe | no provider required | none | credentialless; catalog unknown | imported; no provider proof required |
| `acp` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `terminus-2` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `claude-code` | `anthropic` | Harbor route is `anthropic/model`; custom-base source seam can preserve a full name | connection: `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN`; OAuth token is separate | Anthropic OAuth subscription or API key; four frozen-probed Claude choices | imported; existing Anthropic routes are represented; OpenRouter unverified |
| `copilot-cli` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `aider` | `anthropic`, `openai` | `provider/model` | connection | unavailable: GE has no provider/catalog mapping for this harness | imported; no real route artifact found |
| `cline-cli` | `anthropic`, `cline`, `gemini`, `google`, `openai`, `openrouter`, `xai` | **`provider:model`**, incompatible with GE's immutable `provider/model` routes | agent env | unavailable; catalog unknown | imported; OpenRouter is not GE-reachable with the current name shape |
| `codex` | `openai` | Harbor strips the prefix and passes the final segment to `--model` | connection: `OPENAI_API_KEY`; `auth.json` OAuth is separate | OpenAI OAuth subscription or API key; live-enumerated Codex catalog | imported; existing OpenAI routes represented; OpenRouter unverified |
| `cortex-code` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `cursor-cli` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `gemini-cli` | `google` | `provider/model` | connection | Google API key; runtime-default/no enumerated choices | imported; no retained task-run proof checked in this phase |
| `antigravity-cli` | no static provider gate; source requires `provider/model` and discards the prefix | `provider/model` | agent env, but actual access is a Google/Antigravity OAuth token file | Antigravity OAuth subscription only; frozen-probed AGY catalog | imported; prefix is not proof of a general provider route |
| `antigravity-sdk` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `rovodev-cli` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `goose` | `anthropic`, `databricks`, `google`, `openai`, `tetrate` | `provider/model` | connection | unavailable; no GE mapping; OpenRouter explicitly not in gate | imported; no OpenRouter route |
| `grok-build` | `anthropic`, `openai`, `openrouter` | `provider/model` | agent env: `OPENROUTER_API_KEY` for OpenRouter | conditional live OpenRouter catalog via API-key credential | imported; **real OpenRouter run proven** (artifact below) |
| `hermes` | `anthropic`, `kimi`, `minimax`, `minimax-cn`, `openai`, `openrouter`, `zai` | `provider/model` | **host env** | unavailable: GE's agent-config credential cannot reach direct `os.environ` | imported; OpenRouter gate alone is insufficient |
| `kimi-code` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `kimi-cli` | `anthropic`, `gemini`, `google`, `kimi`, `moonshot`, `openai`, `openrouter` | `provider/model` | **host env** | unavailable: GE's agent-config credential cannot reach direct `os.environ` | imported; OpenRouter gate alone is insufficient |
| `langgraph` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `deerflow` | `anthropic`, `deepseek`, `gemini`, `google`, `openai`, `openrouter` | `provider/model` | agent env | conditional live OpenRouter catalog via API-key credential | imported; no retained real OpenRouter run found |
| `mini-swe-agent` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `nemo-agent` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `swe-agent` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `opencode` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `mimo` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `mcode` | runtime gate through Harbor's provider registry; accepted set not statically established | `provider/model` | ? | unavailable; catalog unknown | imported; provider route unverified |
| `openclaw` | `anthropic`, `nvidia`, `openai` | `provider/model` | agent env | unavailable; GE has no provider/catalog mapping | imported; no real route artifact found |
| `openhands` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `openhands-sdk` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `pi` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `qwen-coder` | `openai` | `provider/model` | connection | OpenAI API key; runtime-default/no enumerated choices | imported; no retained task-run proof checked in this phase |
| `devin` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `trae-agent` | `anthropic`, `azure`, `doubao`, `gemini`, `google`, `ollama`, `openai`, `openrouter` | `provider/model` | connection | conditional live OpenRouter catalog via API-key credential | imported; no retained real OpenRouter run found |
| `computer-1` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `eve` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; any source mapping not captured by the pinned measured gate remains unoffered |
| `fx` | `vercel_ai_gateway` | `provider/model` | connection | unavailable: GE has no matching credential provider/catalog row | imported; no real route artifact found |
| `dspy-rlm` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |
| `vibe` | unverified | `provider/model` convention | ? | unavailable; catalog unknown | imported; no real provider run found |

The measured source gate accepts Harbor-shaped OpenRouter names for exactly
`deerflow`, `grok-build`, `hermes`, `kimi-cli`, and `trae-agent`. Only
`deerflow`, `grok-build`, and `trae-agent` also have a credential channel GE
can reach. `cline-cli` names OpenRouter in its map but expects `provider:model`,
so it is not reachable from GE's `provider/model` route contract. These are
independent conditions; none should be collapsed into “OpenRouter-compatible.”

## Credential and runtime boundaries

OAuth/subscription credentials, first-party API keys, and OpenRouter API keys
are different billing and authentication paths:

| Route | Credential sent | Catalog source | Current proof boundary |
|---|---|---|---|
| Codex CLI / OpenAI | `auth.json` OAuth subscription **or** `OPENAI_API_KEY`, selected explicitly | live-enumerated Codex CLI models | Existing GE route; not an OpenRouter route |
| Claude Code / Anthropic | `CLAUDE_CODE_OAUTH_TOKEN` with forced OAuth **or** Anthropic API key/token, with API-key precedence unless forced | provider catalog or retained gateway canary | Native route plus a separately selected, proven Anthropic-compatible LiteLLM route |
| Antigravity CLI | Antigravity OAuth token file | frozen-probed AGY choices | Existing GE route; not a general Google/OpenRouter route |
| OpenRouter | `OPENROUTER_API_KEY` in reachable Harbor agent env | credential-scoped live enumeration | Source-and-channel eligible for DeerFlow, Grok Build, and Trae Agent |

The retained acceptance artifact
`.notes/acceptance/p1-118-ticket113/FINDINGS-success.md:30-47,59-84` is the one
real OpenRouter route proof found in this repository. Job
`8bedb05f-14f5-492c-9efa-d3aa75e6e7be`, trial
`5618e0f6-63bb-4b9f-8962-4acb07685bbd`, and route
`90c2d0e4-dc9a-42d2-8e17-c89ffd3bb867` ran `grok-build` with
`openrouter/stealth/ox-alpha` through the real UI and real key, used MCP and
shell, completed, and received reward `1`. That proves this combination at the
recorded revision; it does not prove another harness or model.

`inclusionai/ling-3.0-flash-fin:free` is now the retained Phase 2 canary. Goose
trial `ef47fe3e-664f-49e4-be4e-7fd927ce08bd` and Claude Code trial
`5bfd193e-df57-49e9-b1cc-3223e90ca6ca` each retained verifier reward `1.0`
through LiteLLM. Each proof is harness-, source-, protocol-, and model-bound;
neither certifies Codex or another row.

## Codex and Claude Code override seams

### Codex

Pinned source fixes `MODEL_CONNECTION.default_provider` to `openai`, accepts a
native `config.toml`/inline config as a base, overlays `OPENAI_BASE_URL`, strips
the Harbor provider prefix, and invokes Codex with the bare final segment as
`--model` (`codex.py:36-51,1209-1258,1304-1402,1338-1442`). Current official
[Codex configuration reference](https://developers.openai.com/codex/config-reference)
also documents custom `model_provider` / `model_providers.<id>.base_url` /
`env_key` configuration and the Responses wire API.

Pins `501431bc` and `7ab7e4e4` could not preserve an OpenRouter identity: the
adapter kept only the final slash-delimited segment before `--model`. Fork commit `d18be1ce`
strips only Harbor's leading provider segment, so `openai/openrouter/<v>/<m>`
reaches Codex as `openrouter/<v>/<m>`. The retained registry now records Codex
as `openai_compatible` with that exact source evidence, and the gateway route is
offered only once `okf/research/gateway-smokes.json` holds its retained smoke.
Codex OAuth and OpenAI API-key launches remain separate, selectable routes.

### Claude Code

Pinned source fixes the connection to Anthropic and declares Anthropic key,
token, and base-URL variables (`claude_code.py:41-71`). Its launch code keeps a
full model name and sets all Claude aliases when `ANTHROPIC_BASE_URL` is custom;
the source explicitly mentions OpenRouter/self-hosted endpoints
(`claude_code.py:1588-1633,1679-1705`).

That endpoint seam is now proven through LiteLLM's native `/v1/messages` route.
The retained canary preserves the exact Ling model and reward `1.0`. Existing
Anthropic OAuth/API-key choices remain distinct and selectable; choosing the
gateway route explicitly records `gateway=litellm` rather than replacing them.

## Current `/agents` and selector behavior

`GET /agents` derives from the factory and retains an individual failed import
as an unavailable row with its exception type
(`services/api/src/ge_api/adapters/harbor_roster.py:133-231`). The endpoint's
default limit is 50, so today's 40 rows fit one default page
(`services/api/src/ge_api/routers/agents.py:16-35`). With no class-load failure
in the isolated probe, the roster source is complete. With a usable, fresh
OpenRouter credential, only the three source-and-channel-eligible harnesses
receive that live catalog. Codex, Claude Code, and AGY keep their separate
catalog routes (`packages/ge-core/src/ge_core/models/model_providers.py:143-223`).

Two selector implementations exist, but only one is mounted in current
production code:

1. `web/src/app/(app)/tasks/[id]/workbench.tsx:828-870` is the mounted task run
   selector. It removes `oracle`, `nop`, **and every unavailable row** before
   rendering. It is harness-first, has no provider labels/groups, and exposes
   model choice only after a harness is selected. It therefore hides the exact
   unsupported reason and makes OpenRouter discovery depend on knowing a
   compatible harness first.
2. `web/src/components/agent-selector.tsx:36-76,90-276` is an ordered run-target
   selector. It maps the full roster and disables rows with reasons, and its
   model list preserves availability metadata. Repository search finds no
   production import of this component (only its tests), so it currently
   exposes nothing to contributors. It is still harness-first and has no
   provider grouping/model-first compatibility search.

Thus `/agents` carries the server-authored visibility data, but the live
selector violates the ticket's complete-inventory contract and the dormant
selector does not solve provider/model discoverability.

## Phase 2 UX and data contract

Both selector implementations should consume one server-authored compatibility
view; no frontend harness/provider allowlist. For every factory row, that view
must preserve:

- harness and exact pinned Harbor revision/source proof;
- provider route and access mode;
- credential provider, kind, id, and source as distinct fields;
- model-name shape and catalog proof/freshness;
- availability plus one actionable reason naming the missing gate, credential
  channel, catalog, load, or smoke proof;
- retained proof reference for every newly admitted harness/provider route.

The shared selector behavior should:

- show all 40 rows (except gate probes only where the UI explicitly explains
  their separate action), with import failures and unsupported combinations
  visible but disabled;
- group/label choices by exact provider route and access mode, never silently
  preferring OpenRouter over OAuth or a first-party API key;
- allow model-first search: a query such as the planned Ling canary shows every
  **proven** compatible harness and visibly separates source-only candidates;
- record exact harness, provider, model, credential id, and credential source
  in the submitted immutable run target.

## Recommended Phase 2 slices

1. **Selector parity without new routes.** Introduce one server-derived view
   model, mount it in the task workbench, preserve unavailable reasons, add
   provider/access labels, and add model-first search. Keep all current route
   admissions unchanged.
2. **Existing OpenRouter candidates.** Run isolated real canary tasks for
   `deerflow` and `trae-agent` (and re-confirm `grok-build` if the revision or
   model changes), retaining route, credential-source, trajectory, terminal
   status, and grader evidence. Admit only each exact proven pair.
3. **Codex experiment.** Exercise the pinned config/provider seam in isolation
   with a distinct OpenRouter credential and explicit Codex provider config.
   If the CLI/wire path fails, design a distinct adapter rather than overloading
   the OpenAI-backed identity.
4. **Claude Code experiment.** Exercise the custom Anthropic-base seam in
   isolation with a distinct OpenRouter credential. Preserve and regression-test
   Anthropic OAuth/API-key precedence. Use a distinct adapter if the seam does
   not complete a real task.
5. **Public-seam TDD and retained evidence.** Make API, persistence, worker, and
   both selectors validate the same matrix, then retain one real run artifact
   for every newly admitted route.

## Reproducible evidence commands

Run from the repository worktree unless `$HARBOR` is used:

```sh
git rev-parse HEAD
rg -n 'harbor(-rewardkit)? @ git' packages/ge-core/pyproject.toml
rg -n 'name = "harbor"|name = "harbor-rewardkit"|d18be1ce' uv.lock

HARBOR=$(uv run python -c "import harbor, pathlib; print(pathlib.Path(harbor.__file__).parents[1])")
git -C "$HARBOR" rev-parse HEAD
sed -n '24,72p' "$HARBOR/src/harbor/agents/factory.py"

LITELLM_LOCAL_MODEL_COST_MAP=true uv run --isolated --package ge-api python - <<'PY'
from ge_api.adapters.harbor_roster import load_native_agent_definitions
rows = load_native_agent_definitions()
print("count", len(rows))
print("load failures", [(r.name, r.error) for r in rows if r.error])
print("fallbacks", [r.name for r in rows if r.discovery_fallback])
PY

uv run --isolated --package ge-api pytest \
  services/api/tests/test_agents_roster.py::test_pinned_provider_support_is_rederived_from_installed_harbor

rg -n 'AgentSelector|<AgentSelector' web/src --glob '!**/*.test.*'
git diff --check -- docs/harbor-harness-provider-matrix.md
```

Observed inventory result: `count 40`, `load failures []`, `fallbacks []`.
Unknowns remain unknown until the focused tests and real smoke slices above
produce the corresponding evidence; this document does not infer them from
API compatibility claims or from another adapter's success.
