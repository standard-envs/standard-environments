---
type: research
title: "Harbor gateway route matrix (Ticket 152)"
description: "One row per installed Harbor CLI adapter: which platform-gateway route is source-proven with a retained exact-model smoke, and which is blocked by a precise source-bound reason."
resource: "packages/ge-core/src/ge_core/harbor/provider_support.py"
tags:
  - research
  - harbor
  - gateway
  - harness-registry
timestamp: "2026-09-08T17:10:13+00:00"
status: stable
sources:
  - "packages/ge-core/src/ge_core/harbor/provider_support.py"
  - "packages/ge-core/src/ge_core/harbor/harness_registry.py"
verified:
  by: "codex/model-selection-harness-readiness"
  at: "2026-09-08T17:10:13+00:00"
  method: "pinned Harbor source inspection and isolated fresh registry discovery; model selection component tests; retained smoke evidence is historical, with no new live run"
  status: pass
stale_after: "2027-09-02"
related:
  - "okf/architectures/harbor-harness-matrix.md"
depends_on: []
implements: []
supersedes: []
---

# Harbor gateway route matrix (Ticket 152)

Pinned Harbor `https://github.com/davidbzyk/harbor-patches@d18be1ce740308cb3a6dbd6098b78ecef029988c`. One row per installed CLI adapter. Every route below is either
source-proven with a retained exact-model smoke, or blocked by one precise reason bound to
source fragments that `rederive_harness_provider_support` re-checks on every refresh.
Subscription/OAuth routes are separate, selectable, and never sent to LiteLLM.

| Harness | Subscription / native route | Alternate gateway route | Credential channel | Model transformation | Source evidence | Smoke evidence | Remaining blocker |
|---|---|---|---|---|---|---|---|
| acp | native CLI credential | none | — | — | `installed/acp.py:1588` | n/a | acp wraps a task-supplied ACP agent and forwards HARBOR_ACP_REQUESTED_MODEL to it; any gateway route belongs to that agent, not to Harbor's adapter. |
| claude-code | `CLAUDE_CODE_OAUTH_TOKEN` or Anthropic key | platform LiteLLM, anthropic_compatible | `ANTHROPIC_API_KEY` + `ANTHROPIC_BASE_URL` | Harbor model `openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `inclusionai/ling-3.0-flash-fin:free` | `installed/claude_code.py:57` | proven: trial `93a93c14-a814-4141-919d-98e0f8a469e6`, digest `sha256:cc4a4d5b9b05…` | none |
| copilot-cli | native CLI credential | none | — | — | `installed/copilot_cli.py:750` | n/a | copilot-cli authenticates with COPILOT_GITHUB_TOKEN read from the process environment and exposes no base-URL seam; the gateway cannot replace GitHub Copilot's control plane. |
| aider | `['anthropic', 'openai']` key via model_connection | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL`, `OPENAI_API_BASE={base_url}` | Harbor model `openai/openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openai/openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/aider.py:130` | proven: trial `94add6df-be0a-49dd-8c34-d0dd860b56e8`, digest `sha256:2b9dba2e82bc…` | none |
| cline-cli | `['anthropic', 'cline', 'gemini', 'google', 'openai', 'openrouter', 'xai']` key via harbor_env | none | — | — | `installed/cline/cline.py:950` | n/a | cline-cli parses provider:model with a colon and emits no base URL, so neither a Harbor provider/model route nor the gateway endpoint reaches it. |
| codex | Codex OAuth `auth.json` or `OPENAI_API_KEY` | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/codex.py:1403` | proven: trial `d19c89e9-e2a3-4cf8-a3a5-745b309be61d`, digest `sha256:0871b485a8eb…` | none |
| cortex-code | native CLI credential | none | — | — | `installed/cortex_code.py:699` | n/a | cortex-code authenticates to a Snowflake account through SNOWFLAKE_HOST and keeps only the final model segment; there is no LLM endpoint seam. |
| cursor-cli | native CLI credential | none | — | — | `installed/cursor_cli.py:863` | n/a | cursor-cli requires CURSOR_API_KEY from the process environment and exposes no base-URL seam; the gateway cannot replace Cursor's control plane. |
| gemini-cli | Google key / OAuth | none | — | — | `installed/gemini_cli.py:61` | n/a | gemini-cli speaks Gemini generateContent through GOOGLE_GEMINI_BASE_URL and keeps only the final model segment; the platform gateway exposes OpenAI and Anthropic surfaces only. |
| antigravity-cli | Antigravity OAuth token file | none | — | — | `installed/antigravity_cli.py:1228` | n/a | antigravity-cli authenticates with a Google OAuth token file, keeps only the final model segment, and exposes no base-URL seam. |
| antigravity-sdk | native CLI credential | none | — | — | `installed/antigravity_sdk.py:210` | n/a | antigravity-sdk requires GEMINI_API_KEY and keeps only the final model segment against Google's fixed Gemini endpoint. |
| rovodev-cli | native CLI credential | none | — | — | `installed/rovodev_cli.py:627` | n/a | rovodev-cli authenticates to Atlassian with ROVODEV_USER_API_TOKEN from the process environment and ignores the model name; there is no endpoint seam. |
| goose | `['anthropic', 'databricks', 'google', 'openai', 'tetrate']` key via model_connection | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/goose.py:695` | proven: trial `65e0257c-c31f-4d3b-8c5f-6d6fa8b82bf8`, digest `sha256:05ad691854a4…` | none |
| grok-build | `['anthropic', 'openai', 'openrouter']` key via harbor_env | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL`, kwargs `grok_config` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/grok_build.py:335` | proven: trial `9e83bd8e-c377-4f39-9eee-6db332d41446`, digest `sha256:132b6042cff0…` | none |
| hermes | `['anthropic', 'kimi', 'minimax', 'minimax-cn', 'openai', 'openrouter', 'zai']` key via os_environ | none | — | — | `installed/hermes.py:370` | n/a | hermes reads OPENROUTER_API_KEY and OPENAI_BASE_URL from the process environment, which the platform credential channel never populates. |
| junie | `['anthropic', 'google', 'openai', 'openrouter', 'xai']` key via harbor_env | none | — | — | `installed/junie.py:573` | n/a | junie selects a provider by name and reads that provider's key; it exposes no base-URL seam, so the gateway cannot replace the provider endpoint. |
| kimi-code | `['openrouter']` key via scoped_env | platform LiteLLM, openai_compatible | `KIMI_MODEL_API_KEY` + `KIMI_MODEL_BASE_URL` | Harbor model `openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `inclusionai/ling-3.0-flash-fin:free` | `installed/kimi_code.py:34` | proven: trial `1b10794b-eed8-40f4-90d3-b2382730de01`, digest `sha256:19b0252b24ee…` | none |
| kimi-cli | `['anthropic', 'gemini', 'google', 'kimi', 'moonshot', 'openai', 'openrouter']` key via os_environ | none | — | — | `installed/kimi_cli.py:173` | n/a | kimi-cli reads its provider key from the process environment, which the platform credential channel never populates. |
| langgraph | native CLI credential | none | — | — | `installed/langgraph.py:171` | n/a | langgraph runs a task-supplied LangGraph project and forwards no base URL; there is no generic gateway route. |
| deerflow | `['anthropic', 'deepseek', 'gemini', 'google', 'openai', 'openrouter']` key via harbor_env | platform LiteLLM, openai_compatible | `OPENROUTER_API_KEY` + `OPENROUTER_BASE_URL`, kwargs `openrouter_base_url` | Harbor model `openrouter/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/deerflow.py:205` | proven: trial `416090a0-2ead-43a6-a65d-187af2ccfe5f`, digest `sha256:b7de52fc845d…` | none |
| mini-swe-agent | `['openai']` key via model_connection | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/mini_swe_agent.py:476` | proven: trial `9ec7f7a9-6ec9-4473-be2e-ee1f0409a603`, digest `sha256:368a0142a89c…` | none |
| nemo-agent | `['openai']` key via harbor_env | platform LiteLLM, openai_compatible | `LITELLM_API_KEY` + `LITELLM_BASE_URL`, kwargs `llm_type` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/nemo_agent.py:132` | proven: trial `aef48d6e-02da-4018-bb00-e71f8c381d31`, digest `sha256:07e7a09603bf…` | none |
| swe-agent | `['openai']` key via model_connection | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/swe_agent.py:438` | unproven | smoke failed at pinned d18be1ce (Harbor 0.22.0): the pinned swe-agent adapter hands an unexpanded repo path (`git.exc.NoSuchPathError: /app/$(pwd)`) to SWE-agent before any model call; adapter defect, not a gateway defect |
| opencode | `['openai']` key via model_connection | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/opencode.py:469` | proven: trial `4c6656a0-5b21-4374-ab2e-3bd3792599d1`, digest `sha256:520ee0046b19…` | none |
| mimo | `['openai']` key via model_connection | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/mimo.py:406` | unproven | smoke failed at pinned d18be1ce (Harbor 0.22.0): the MiMo CLI calls provider.responses(), which the @ai-sdk/openai-compatible provider the adapter generates does not implement (`TypeError: Z.responses is not a function`); route reached the gateway but the CLI cannot complete a turn |
| mcode | `['openai']` key via model_connection | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/mcode.py:388` | proven: trial `44eda408-b7f3-4362-9890-c687bc76153d`, digest `sha256:0eae572d0774…` | none |
| openclaw | `['anthropic', 'nvidia', 'openai']` key via harbor_env | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL`, kwargs `thinking` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/openclaw.py:567` | proven: trial `a3170a2e-c61f-4efe-a691-f7e86f45b6fa`, digest `sha256:91d003e8df61…` | none |
| openhands | `['openai']` key via model_connection | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/openhands.py:61` | unproven | smoke failed at pinned d18be1ce (Harbor 0.22.0): the adapter's container install resolves an openhands-ai release whose layout has no `openhands.core` module (`ModuleNotFoundError: No module named 'openhands.core'`); adapter install defect, not a gateway defect |
| openhands-sdk | `['openai']` key via harbor_env | platform LiteLLM, openai_compatible | `LLM_API_KEY` + `LLM_BASE_URL` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/openhands_sdk.py:185` | proven: trial `0cefde66-c489-4cd5-a40c-14a7d0a751a6`, digest `sha256:b42a6ee4906c…` | none |
| pi | `['openai']` key via model_connection | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL`, kwargs `model_api` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/pi.py:113` | proven: trial `7075815f-6d45-49d3-a81b-c0469583a5fd`, digest `sha256:2692a7e26d42…` | none |
| qwen-coder | `['openai']` key via model_connection | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/qwen_code.py:331` | proven: trial `50160c44-4b86-4595-8b10-bd7e544f28cd`, digest `sha256:0233ed3eae11…` | none |
| devin | native CLI credential | none | — | — | `installed/devin.py:71` | n/a | devin is a hosted agent authenticated with DEVIN_API_KEY; DEVIN_API_SERVER_URL is its control plane and the model keeps only its final segment. |
| trae-agent | `['anthropic', 'azure', 'doubao', 'gemini', 'google', 'ollama', 'openai', 'openrouter']` key via model_connection | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/trae_agent.py:176` | proven: trial `d69dee01-16bd-493e-91fb-9836d5b33b50`, digest `sha256:5da50fc32562…` | none |
| eve | native CLI credential | none | — | — | `installed/eve.py:409` | n/a | eve hands HARBOR_MODEL to a task-supplied Eve project, which chooses its own provider and endpoint. |
| fx | `['vercel_ai_gateway']` key via model_connection | none | — | — | `installed/fx.py:116` | n/a | fx pins provider vercel_ai_gateway, whose pinned Harbor access declares no base-URL variable. |
| vibe | `['openai']` key via harbor_env | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL`, `VIBE_BACKEND=generic` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/vibe.py:322` | proven: trial `c789fb8b-4206-4e84-a496-5b4f8d4a29d5`, digest `sha256:4464b56ea495…` | none |

Canary model: `openrouter/inclusionai/ling-3.0-flash-fin:free`. Proof ledger: `okf/research/gateway-smokes.json`.


## Enablement follow-up (2026-09-08)

A fresh isolated `ge registry refresh-harnesses --output /tmp/harnesses.json
--force` discovered 41 harnesses at the installed and declared Harbor pin
`d18be1ce740308cb3a6dbd6098b78ecef029988c`. Seventeen carry retained gateway proofs, matching the 17 unique harnesses in
`gateway-smokes.json`.
This was source/registry inspection, not a new live run. The failed-smoke results
above remain historical evidence; their implicated adapter code is still present
at this pin. Refreshing the registry alone cannot turn these failures into proof.

| Harnesses | What is needed before enabling |
| --- | --- |
| `gemini-cli` | Add a usable Google API-key credential in Settings for its native route and verify model discovery. Its Gemini protocol does not use the existing OpenAI/Anthropic gateway routes. |
| `swe-agent` | Fix `installed/swe_agent.py`'s quoted fallback `--env.repo.path=$(pwd)`, which reaches SWE-agent as a literal path; then run a retained gateway smoke. |
| `mimo` | Fix the generated provider in `installed/mimo.py` so the CLI's Responses call has a supported implementation. The current `@ai-sdk/openai-compatible` configuration failed with `responses is not a function`; then prove the exact route. |
| `openhands` | Pin a compatible CLI installation or update the adapter entry point. Its default install remains unversioned `openhands-ai`, while the runner invokes `openhands.core.main`; the retained run failed because that module was absent. Then smoke-test the corrected adapter. `openhands-sdk` already has a separate proof. |
| `hermes`, `kimi-cli` | Patch Harbor to consume per-agent scoped credentials and base URL instead of host `os.environ`; declare the supported delivery channel, test isolation, and retain a smoke. `kimi-code` is already a separately proven adapter. |
| `terminus-2`, `computer-1` | These instantiate Harbor `LiteLLM` directly and accept `api_base`, but declare no `MODEL_CONNECTION`. Add an explicit scoped key/base-URL handoff and registry support, then prove it. Computer-1 also needs an appropriate computer environment and model. |
| `dspy-rlm` | Pass scoped credentials and endpoint to both DSPy main and submodel clients; the current adapter builds `dspy.LM` without that handoff. Add source-bound registry support and smoke evidence. |
| `cline-cli` | Reconcile its `provider:model` naming with Harbor and add a configurable provider endpoint; prove credential delivery before enabling. |
| `antigravity-sdk` | Add a native Google credential/catalog mapping and scoped `GEMINI_API_KEY` delivery. This adapter targets Google's fixed endpoint, not the existing gateway. |
| `copilot-cli`, `cursor-cli`, `rovodev-cli`, `cortex-code`, `devin` | Implement native vendor account/credential custody and scoped delivery, plus supported model discovery and launch acceptance. Their vendor control-plane URLs are not interchangeable with an LLM gateway URL. An OpenRouter key cannot enable these integrations. |
| `fx` | Add its native Vercel AI Gateway credential path or patch a supported endpoint override; the pinned provider declaration has no base-URL variable. |
| `acp`, `langgraph`, `eve` | Define the credential/model/endpoint contract for the task-supplied agent or project. A generic model selection does not establish those contracts. |
| `oracle`, `nop` | Intentional gate probes: use **Run gate** on a task rather than launching a benchmark model run. |

Adapter changes belong in Harbor first. After pinning a reviewed Harbor revision,
update the source-bound registry evidence and run one trusted canary per affected
harness through `ge registry smoke-gateway --harness <name> --task <trusted-task>
--model <exact-gateway-model> --timeout-seconds 300`. This requires the configured
platform gateway and a working Docker execution environment. Retain the resulting
trial proof, refresh the registry, and verify `/agents` and launch admission agree.
A smoke failure remains unavailable; do not manufacture a ledger entry or route a
caller's credentials through shared host environment variables to bypass it.
