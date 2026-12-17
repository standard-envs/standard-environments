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
timestamp: "2026-12-14T02:19:48Z"
status: stable
sources:
  - "packages/ge-core/src/ge_core/harbor/provider_support.py"
  - "packages/ge-core/src/ge_core/harbor/harness_registry.py"
verified:
  - by: "claude/agent-compaction-switch"
    at: "2026-10-07T12:30:18Z"
    method: "Compaction switch (2026-10-07): provider_support.py gained a compaction field on its rows and three accessors; read this note's sentences that cite the file (the rows are re-checked by rederive_harness_provider_support; no per-module digests are kept) against it, and the change touches neither the gate symbols, source fragments, routes nor digests the note describes; the rest of the body was not re-read. Earlier: Proof admission (2026-09-30): read against harness_registry._apply_gateway_smoke_proofs; test_pin_bump_keeps_a_retained_gateway_smoke_proven_and_launchable red before, green after; the committed ledger proves the same 39 harnesses at 92832cdd."
    status: pass
  - by: "codex/harbor-analysis-review"
    at: "2026-10-12T14:47:12.731302+00:00"
    method: "Dependency-only: searched this note for self-hosted, smoke and alias after self_hosted_plan accepted legacy alias shapes. Historical platform proof rows and their live evidence were not re-read or rerun."
    status: unknown
stale_after: "2027-09-02"
related:
  - "okf/architectures/harbor-harness-matrix.md"
depends_on: []
implements: []
supersedes: []
---

# Harbor gateway route matrix (Ticket 152)

[CLI API proxy credentials](../adrs/adr-0040-cli-api-proxy.md) reuse the
pinned client settings for the URL, key and model protocol. Their model
requests bypass the platform gateway. The historical gateway results below
do not establish live proxy support.

## Historical baseline (before harness enablement)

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
| antigravity-cli | Antigravity OAuth token file | platform LiteLLM, openai_compatible | `AGY_LLM_GATEWAY_API_KEY` + `AGY_LLM_GATEWAY_URL` | gateway model | `installed/antigravity_cli.py:1947-1978` | requires retained smoke | Set `AGY_LLM_GATEWAY_WIRE_PROTOCOL=openai`. |
| antigravity-sdk | native CLI credential | none | — | — | `installed/antigravity_sdk.py:210` | n/a | antigravity-sdk requires GEMINI_API_KEY and keeps only the final model segment against Google's fixed Gemini endpoint. |
| rovodev-cli | native CLI credential | none | — | — | `installed/rovodev_cli.py:627` | n/a | rovodev-cli authenticates to Atlassian with ROVODEV_USER_API_TOKEN from the process environment and ignores the model name; there is no endpoint seam. |
| goose | `['anthropic', 'databricks', 'google', 'openai', 'tetrate']` key via model_connection | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/goose.py:695` | proven: trial `65e0257c-c31f-4d3b-8c5f-6d6fa8b82bf8`, digest `sha256:05ad691854a4…` | none |
| grok-build | `['anthropic', 'openai', 'openrouter']` key via harbor_env | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL`, kwargs `grok_config` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/grok_build.py:335` | proven: trial `9e83bd8e-c377-4f39-9eee-6db332d41446`, digest `sha256:132b6042cff0…` | none |
| hermes | `['anthropic', 'kimi', 'minimax', 'minimax-cn', 'openai', 'openrouter', 'zai']` key via os_environ | none | — | — | `installed/hermes.py:370` | n/a | hermes reads OPENROUTER_API_KEY and OPENAI_BASE_URL from the process environment, which the platform credential channel never populates. |
| junie | `['anthropic', 'google', 'openai', 'openrouter', 'xai']` key via harbor_env | none | — | — | `installed/junie.py:573` | n/a | junie selects a provider by name and reads that provider's key; it exposes no base-URL seam, so the gateway cannot replace the provider endpoint. |
| kimi-code | `['openrouter']` key via scoped_env | platform LiteLLM, openai_compatible | `KIMI_MODEL_API_KEY` + `KIMI_MODEL_BASE_URL` | Harbor model `openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `inclusionai/ling-3.0-flash-fin:free` | `installed/kimi_code.py:34` | proven: trial `1b10794b-eed8-40f4-90d3-b2382730de01`, digest `sha256:19b0252b24ee…` | none |
| kimi-cli | `['anthropic', 'gemini', 'google', 'kimi', 'moonshot', 'openai', 'openrouter']` key via os_environ | none | — | — | `installed/kimi_cli.py:173` | n/a | kimi-cli reads its provider key from the process environment, which the platform credential channel never populates. |
| langgraph | native CLI credential | none | — | — | `installed/langgraph.py:171` | n/a | langgraph runs the agent's own LangGraph project (its project_path), which a trial launch does not supply; there is no generic gateway route. |
| deerflow | `['anthropic', 'deepseek', 'gemini', 'google', 'openai', 'openrouter']` key via harbor_env | platform LiteLLM, openai_compatible | `OPENROUTER_API_KEY` + `OPENROUTER_BASE_URL`, kwargs `openrouter_base_url` | Harbor model `openrouter/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/deerflow.py:205` | proven: trial `416090a0-2ead-43a6-a65d-187af2ccfe5f`, digest `sha256:b7de52fc845d…` | none |
| mini-swe-agent | `['openai']` key via model_connection | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/mini_swe_agent.py:476` | proven: trial `9ec7f7a9-6ec9-4473-be2e-ee1f0409a603`, digest `sha256:368a0142a89c…` | none |
| nemo-agent | `['openai']` key via harbor_env | platform LiteLLM, openai_compatible | `LITELLM_API_KEY` + `LITELLM_BASE_URL`, kwargs `llm_type` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/nemo_agent.py:132` | proven: trial `aef48d6e-02da-4018-bb00-e71f8c381d31`, digest `sha256:07e7a09603bf…` | none |
| swe-agent | `['openai']` key via model_connection | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL` | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/swe_agent.py:438` | unproven | smoke failed at pinned d18be1ce (Harbor 0.22.0): the pinned swe-agent adapter hands an unexpanded repo path (`git.exc.NoSuchPathError: /app/$(pwd)`) to SWE-agent before any model call; adapter defect, not a gateway defect |
| opencode | `['openai']` key via model_connection | platform LiteLLM, openai_compatible | `OPENAI_API_KEY` + `OPENAI_BASE_URL` (since Harbor `490fd982` a custom OpenAI base URL reaches opencode as Chat Completions under an `openai-chat` id; its `openai` id is Responses-only, and LiteLLM's Responses bridge for Anthropic broke opencode's text parts, 2026-10-23; since `c1212726` a step whose stream finished survives opencode's spurious exit 1) | Harbor model `openai/openrouter/inclusionai/ling-3.0-flash-fin:free`; reported `openrouter/inclusionai/ling-3.0-flash-fin:free` | `installed/opencode.py:469` | proven: trial `4c6656a0-5b21-4374-ab2e-3bd3792599d1`, digest `sha256:520ee0046b19…` | none |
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

Canary model: `openrouter/inclusionai/ling-3.0-flash-fin:free`. Proof ledger: `okf/research/gateway-smokes-d18be1ce-historical.json`.


## Historical blocker inventory (before this follow-up)

A fresh isolated `ge registry refresh-harnesses --output /tmp/harnesses.json --force` discovered 41 harnesses at the installed and declared Harbor pin
`d18be1ce740308cb3a6dbd6098b78ecef029988c`. Seventeen carry retained gateway proofs, matching the 17 unique harnesses in
`gateway-smokes-d18be1ce-historical.json`.
This was source/registry inspection, not a new live run. The failed-smoke results
above remain historical evidence; their implicated adapter code was present
at that pin. Refreshing the registry alone cannot turn these failures into proof.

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

Adapter changes belong in Harbor first. Since 2026-09-30 a Harbor pin bump keeps
every retained proof: its recorded Harbor source and harness digest are provenance,
and admission matches only the harness and its wire protocol (principal ruling).
Run one trusted canary when a harness gains a route or its protocol changes,
through `se registry smoke-gateway --harness <name> --task <trusted-task> --model <exact-gateway-model> --timeout-seconds 300`. When the fork moves to a new
upstream release, run one per gateway-routed harness before the pin pull request
("When upstream's release moves" in `okf/runbooks/harbor-update.md`): the proofs
stay admitted either way, so only a real trial shows a route the release broke.
`cli/example/gateway-smoke-hello` is a trusted task with no MCP
server. This requires the configured
platform gateway and a working Docker execution environment. Retain the resulting
trial proof, refresh the registry, and verify `/agents` and launch admission agree.
A smoke failure remains unavailable; do not manufacture a ledger entry or route a
caller's credentials through shared host environment variables to bypass it.
`se registry smoke-gateway` refuses to retain a proof unless `exception_info` is
null, verifier `reward == 1.0` (with `reward_valid` not false), and token usage is
positive in `agent_result` or a single pre-revocation LiteLLM `key_usage` read.


## Historical follow-up: 72b1ef55 source fixes and acceptance

Harbor patch PR: https://github.com/davidbzyk/harbor-patches/pull/6.
That campaign used `72b1ef55bd6bc82e03989b8b033f8cfccb4cb6ca`; it is no longer the GE dependency pin.
The historical table above describes the previous pin only. Current admission
comes from the installed source and `gateway-smokes.json`, never from the table.

| Harnesses | Implemented change / remaining requirement |
| --- | --- |
| Hermes, Kimi CLI, Cline | Scoped credentials and endpoint routing; Hermes explicitly binds custom endpoint key environment; Cline keeps `:free` model suffixes and configures its auth endpoint. |
| Terminus 2, DSPy RLM, Computer 1 | Main model clients receive scoped key/base URL; DSPy also resolves its submodel separately and isolates concurrent LM context. Computer 1 requires a vision-capable model and desktop task; its Nex free browser canary passed. |
| SWE-agent, MiMo, OpenHands | Correct workspace path and gateway cost handling, compatible Responses SDK, and compatible CLI installation respectively. |
| NeMo | Discovers task MCP tools through NAT MCP clients; corrected nested provider routing. No invented default shell tool. |
| OpenClaw | Node 24 installation and runtime commands. |
| Kimi Code | Bounded output token request; the prior full-context output request was rejected once input was included. |
| Antigravity SDK, Gemini CLI | Native Google credential/catalog mapping; usable Google credentials and live native acceptance remain necessary. |
| Copilot, Cursor, Rovo Dev | Scoped credential precedence repaired in Harbor. GE native vendor credential custody, catalog discovery, and account-backed acceptance remain outstanding. |
| Cortex Code, Devin, FX | Native Snowflake, Devin, and Vercel credentials/control planes are required; an OpenRouter key does not provide them. |
| ACP, LangGraph, Eve | Task-supplied agent/project configuration determines the model and tools. Generic gateway admission cannot prove those contracts. |
| Oracle, nop | Intentional validity-gate probes, not model-selectable coding harnesses. |

The MCP canary uses the task-owned `write_csv` tool and a separate artifact
verifier. Some harnesses configure MCP clients natively; others can invoke an
MCP client through their task terminal. Aider's editing interface is not a
generic MCP client. MCP task support and successful model routing are distinct
claims. Failed or zero-artifact canaries are retained as failures, not readiness.

Earlier Computer 1 attempts hit provider throttling (20 free requests/minute)
or a 12-image history limit. Nex N2.5 Pro free subsequently completed the browser
canary, including a real click and matching random confirmation code.


## Historical accepted routes at 72b1ef55

26 harnesses have fresh successful canaries, including 9 additional
gateway harnesses compared with the historical baseline. 22 canaries exercised
MCP tools; Aider, Deerflow, and Trae used CSV editing canaries, and Computer 1 used the
browser/vision canary. Every accepted trial scored 1.0 on its narrow canary.
These results establish integration, not general benchmark quality or support
for every catalog model. All runs used local Docker and free OpenRouter models.

The [acceptance manifest](harness-enablement-evidence/manifest.json) lists exact
models, trial digests, artifact and trace hashes. The [historical proof ledger](gateway-smokes-72b1ef55-historical.json)
preserves that campaign; retained failed experiments do not become current proofs.

The MCP marker lives in the agent workspace and can be forged. Its verifier
checks output artifacts, not tamper-proof tool provenance; accepting MCP support
also requires inspecting the retained tool calls/client invocations. Moving the
marker inside the same task container would not create an isolation boundary.
The canary is an integration check, not an adversarial MCP-use benchmark.

| Harness | Canary | Model | Retained trial |
| --- | --- | --- | --- |
| aider | CSV editing | Ling Flash Fin free | [9239cce6-fc7d-450b-80b4-c39d9f768f82](harness-enablement-evidence/aider/result.json) |
| claude-code | MCP | Ling Flash Fin free | [8847caa1-07ba-4273-8ab6-9a9e78177aee](harness-enablement-evidence/claude-code/result.json) |
| cline-cli | MCP | Ling Flash Fin free | [11721d2d-a098-49db-bff6-16685b6645c3](harness-enablement-evidence/cline-cli/result.json) |
| codex | MCP | Ling Flash Fin free | [b21094a4-f773-444c-a8bf-5e36a36fe2bd](harness-enablement-evidence/codex/result.json) |
| computer-1 | Browser / vision | Nex N2.5 Pro free | [6c849d7e-cfd8-46c7-8019-c7588d7a00f8](harness-enablement-evidence/computer-1/result.json) |
| deerflow | CSV editing | Ling Flash Fin free | [a3227197-d071-462e-aa31-eb52fb94d4ed](harness-enablement-evidence/deerflow/result.json) |
| dspy-rlm | MCP | Nex N2.5 Pro free | [81eb60ad-5f5f-4959-b6e7-29c8f1cadada](harness-enablement-evidence/dspy-rlm/result.json) |
| goose | MCP | Ling Flash Fin free | [01b044e3-0b38-4602-8767-8025ed3f04c5](harness-enablement-evidence/goose/result.json) |
| grok-build | MCP | Ling Flash Fin free | [d67e7211-8e95-4af0-8906-a696a48c24c7](harness-enablement-evidence/grok-build/result.json) |
| hermes | MCP | Ling Flash Fin free | [d8fa1fd9-bd13-460a-9d6b-624837797213](harness-enablement-evidence/hermes/result.json) |
| kimi-cli | MCP | Ling Flash Fin free | [ab1f721c-4852-4826-a1da-929c1c425966](harness-enablement-evidence/kimi-cli/result.json) |
| kimi-code | MCP | Ling Flash Fin free | [f445f3df-5732-4f2b-8513-e232067eb9c9](harness-enablement-evidence/kimi-code/result.json) |
| mcode | MCP | Ling Flash Fin free | [a852b318-b67b-49c9-b9ef-9acbad397ddd](harness-enablement-evidence/mcode/result.json) |
| mimo | MCP | Ling Flash Fin free | [73afb332-b9bd-4a0e-ac91-b3c624d8b121](harness-enablement-evidence/mimo/result.json) |
| mini-swe-agent | MCP | Ling Flash Fin free | [2c525003-f453-4de4-b849-c27d2d3f84d4](harness-enablement-evidence/mini-swe-agent/result.json) |
| nemo-agent | MCP | Ling Flash Fin free | [8ba211c7-2d4d-45ae-9021-585f141ca5d3](harness-enablement-evidence/nemo-agent/result.json) |
| openclaw | MCP | Ling Flash Fin free | [771f2f0e-903f-4865-8329-23e8abe64e48](harness-enablement-evidence/openclaw/result.json) |
| opencode | MCP | Ling Flash Fin free | [86a66589-3731-4953-9f7f-227cc02adafa](harness-enablement-evidence/opencode/result.json) |
| openhands | MCP | Ling Flash Fin free | [6293858a-df6f-4f89-a415-d5139835576e](harness-enablement-evidence/openhands/result.json) |
| openhands-sdk | MCP | Ling Flash Fin free | [a729f3d6-e7d4-49f4-a245-52bde1021caf](harness-enablement-evidence/openhands-sdk/result.json) |
| pi | MCP | Ling Flash Fin free | [f5d5bc80-569c-41a4-a3b3-fe1e61f319be](harness-enablement-evidence/pi/result.json) |
| qwen-coder | MCP | Ling Flash Fin free | [878b3e96-a831-417a-8946-34c30447a1ac](harness-enablement-evidence/qwen-coder/result.json) |
| swe-agent | MCP | Ling Flash Fin free | [c831acdb-4ae2-433a-b18e-0c7e853630d8](harness-enablement-evidence/swe-agent/result.json) |
| terminus-2 | MCP | Ling Flash Fin free | [f3a7c1fd-5294-4eff-9410-71b294e31c07](harness-enablement-evidence/terminus-2/result.json) |
| trae-agent | CSV editing | Ling Flash Fin free | [a7b6ce4b-d415-4927-a4e7-c12a6516cbff](harness-enablement-evidence/trae-agent/result.json) |
| vibe | MCP | Ling Flash Fin free | [075997c8-5c59-4869-81af-cd318b23331b](harness-enablement-evidence/vibe/result.json) |

Aider, Deerflow, and Trae did not complete the final MCP canary; their CSV results do not
certify MCP support. DSPy needed a model compatible with its response-format
fallback. SWE-agent's Nex attempt failed on tool argument formatting; its Ling
MCP canary passed after the task connection details were supplied. Model quality
and supported response formats remain distinct from credential routing.

Validation: 658 focused Harbor adapter tests; 295 GE routing/runner/roster tests
before the final ledger change, followed by 154 focused checks on the final pin.
The Batch runner image was built locally and exercised DSPy's Deno interpreter.
No database migration or cloud deployment is part of this change. Deployments
must install the updated lockfile and rebuild/update the Batch runner image.


## Reviewed wheel acceptance at 104d81c8 (2026-09-09)

At the time, GE pinned Harbor and RewardKit to `104d81c8e098c5604a10f609503c6536d19f7516`.
27 exact-pin local Docker canaries passed with reward 1.0 and no trial exception.
The [current proof ledger](gateway-smokes.json) is admission input keyed by harness
and wire protocol; the Harbor source each proof records is provenance, so these
proofs stay valid across later pins (2026-09-30). These are narrow integration results, not
general benchmark scores or certification of every model in the catalog.

The [manifest](wheel-104d81c8-evidence/manifest.json) retains result and artifact
hashes; raw traces and supporting artifacts are retained in its hash-verified
[archive](wheel-104d81c8-evidence/traces-and-artifacts.tar.gz). [Trace inspection](wheel-104d81c8-evidence/trace-review.json) distinguishes
22 MCP call/response or client-invocation traces, OpenClaw's weaker successful-tool
runtime summary, three CSV editing canaries, and one browser/vision canary.
OpenClaw's CLI returned a logical session key instead of a transcript path;
exporting that raw transcript remains a Harbor follow-up. Its result/CSV and
successful-tool receipt passed, but this campaign cannot claim a matched raw MCP
request/response for that route. The workspace marker is not tamper-proof evidence.

Hermes first exceeded its 360-second installer deadline, then passed a fresh retry.
SWE-agent looped on Ling with empty model responses; that attempt was stopped and
its key revoked. Its accepted proof uses Nex N2.5 Pro free. Failure records remain
in the campaign workspace and are excluded from the successful proof ledger.
All scoped canary keys were restricted to the exact free model and revoked.

| Harness | Canary | Exact model | Retained trial |
| --- | --- | --- | --- |
| aider | CSV editing | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [854b7b26-22ed-4b8b-9f5f-15d3cb2c1bfa](wheel-104d81c8-evidence/aider/result.json) |
| claude-code | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [636354ff-fb3b-4ce1-9ad0-7be120e48783](wheel-104d81c8-evidence/claude-code/result.json) |
| cline-cli | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [854a22b0-8147-41b2-9fbb-8090949a12dc](wheel-104d81c8-evidence/cline-cli/result.json) |
| codex | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [39327285-a3fd-444d-9df5-8b34299a86bf](wheel-104d81c8-evidence/codex/result.json) |
| computer-1 | Browser / vision | `openrouter/nex-agi/nex-n2.5-pro:free` | [e146cabb-c3e1-4aaa-a3d4-90b8b8afcca6](wheel-104d81c8-evidence/computer-1/result.json) |
| copilot-cli | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [0d082b97-b95c-47a8-9bd2-7865c7c3994f](wheel-104d81c8-evidence/copilot-cli/result.json) |
| deerflow | CSV editing | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [895d4cad-b5b9-49a0-a95a-117d7e5c7f88](wheel-104d81c8-evidence/deerflow/result.json) |
| dspy-rlm | MCP | `openrouter/nex-agi/nex-n2.5-pro:free` | [5af68a8c-f4b3-496d-9d5d-7c77fbaf14f3](wheel-104d81c8-evidence/dspy-rlm/result.json) |
| goose | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [de9edef3-27c9-498c-ade4-ac21ea695d56](wheel-104d81c8-evidence/goose/result.json) |
| grok-build | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [869f2545-ec60-4e09-8a10-695ba9c6dce0](wheel-104d81c8-evidence/grok-build/result.json) |
| hermes | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [205a5d57-8b09-41eb-9cc3-a7bf1590a570](wheel-104d81c8-evidence/hermes/result.json) |
| kimi-cli | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [1e761d45-ad85-40ad-a2e4-1980e385e2eb](wheel-104d81c8-evidence/kimi-cli/result.json) |
| kimi-code | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [d82af2d6-7a84-45e9-85bf-e5b738bff226](wheel-104d81c8-evidence/kimi-code/result.json) |
| mcode | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [e1a77379-678c-4804-999c-7831aa6eddf4](wheel-104d81c8-evidence/mcode/result.json) |
| mimo | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [6a9d7c00-bf2f-44cf-9500-4e41bb5550e9](wheel-104d81c8-evidence/mimo/result.json) |
| mini-swe-agent | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [52e92b2c-d6b1-47a3-882e-de8abae2798b](wheel-104d81c8-evidence/mini-swe-agent/result.json) |
| nemo-agent | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [a729a200-6a0e-40c0-9076-c2284cf87f42](wheel-104d81c8-evidence/nemo-agent/result.json) |
| openclaw | MCP runtime summary | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [16c33b9d-16dd-47a9-9453-fe9afbe38b33](wheel-104d81c8-evidence/openclaw/result.json) |
| opencode | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [f2bc0668-810b-40a3-b684-357e5d709996](wheel-104d81c8-evidence/opencode/result.json) |
| openhands | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [e0b8e2a6-acbc-46da-82ac-06948bb9e7df](wheel-104d81c8-evidence/openhands/result.json) |
| openhands-sdk | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [ce46b888-807f-4c98-837e-cd028cd1973b](wheel-104d81c8-evidence/openhands-sdk/result.json) |
| pi | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [c92db25d-a7dd-4980-a89c-63d4264dd891](wheel-104d81c8-evidence/pi/result.json) |
| qwen-coder | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [b7200b6b-b7f1-46a2-a1d0-3c2d4d10d8e7](wheel-104d81c8-evidence/qwen-coder/result.json) |
| swe-agent | MCP | `openrouter/nex-agi/nex-n2.5-pro:free` | [9838462c-2679-4a96-b84d-aece3d7f069e](wheel-104d81c8-evidence/swe-agent/result.json) |
| terminus-2 | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [1c12e6bd-02de-4cbc-a26d-8e52764091d5](wheel-104d81c8-evidence/terminus-2/result.json) |
| trae-agent | CSV editing | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [34269f11-1b2c-4d54-9268-48059eb5acc5](wheel-104d81c8-evidence/trae-agent/result.json) |
| vibe | MCP | `openrouter/inclusionai/ling-3.0-flash-fin:free` | [fb147388-5361-4087-91db-99f7b8cdf178](wheel-104d81c8-evidence/vibe/result.json) |

Local wheels and all three images were built and inspected. Publication, API/worker restart, task verifier refresh, and cloud acceptance remain separate release steps; see the [wheel receipt](wheel-104d81c8-evidence/README.md). No database migration is added.

## CheaperInference transport canary — 2026-09-10

This provider onboarding does not replace the per-harness evidence above. It
reuses each successful OpenAI-compatible gateway proof with the qualified model
`cheaperinference/gpt-4.1-nano`. A paid Cloud Run LiteLLM canary returned the
exact requested `OK`, with 11 prompt tokens and 2 completion tokens. The
provider settled $0.000001; LiteLLM recorded an estimated $0.000001615. No
Harbor task trial or cloud lane acceptance is claimed for this model yet.

## 2026-11-07: langgraph through the gateway, as a plugin harness

The `langgraph` row above ("there is no generic gateway route") and the
`acp`, `langgraph`, `eve` follow-up row describe the adapter before two harbor-patches commits
(`okf/architectures/harbor-fork-chain.md`, "2026-11-07 langgraph gateway patches"). With them
the adapter carries a passthrough model connection: a run config's `ANTHROPIC_API_KEY` and
`ANTHROPIC_BASE_URL`, or `OPENAI_API_KEY` and `OPENAI_BASE_URL`, reach the graph, and the
model is addressed as `anthropic:<alias>` or `openai:<alias>`. As an in-app plugin harness it
needs no row here: `pinned_clis.toml` names `ANTHROPIC_API_KEY` as its key variable and the
run's sandbox gets only `ANTHROPIC_BASE_URL` (`okf/architectures/run-submission.md`, "In-app
plugin runs"). Which API keys the gateway admits for it is the any-key rule of the alert
triage plan's layer 1, not this row's; the proxy, not the harness, translates between the
Anthropic protocol and a key's own provider. No retained trial proves the route. The 0.25 pin
move (2026-11-11) left the row as it was: the graph is the agent's own `project_path`, which a
trial launch does not supply, so the row stays blocked for trials. Settings › Plugins offers
langgraph by the plugin rule instead (`GET /agents?plugin_picks=true`,
`okf/architectures/run-analysis-plugin.md`, "Roles").

## 2026-11-11: route mappings at the Harbor 0.25 pin

Harbor 0.25 parses model names with LiteLLM in place of each adapter's own prefix split, and
three gateway mappings in the tables above no longer hold at pin `9aa40e3f`:

| Harness | Mapping before | Mapping at 0.25 | Why |
|---|---|---|---|
| aider | Harbor model `openai/openai/<alias>` | `openai/<alias>` | the adapter no longer drops a segment |
| nemo-agent | Harbor model `openai/openai/<alias>`, kwargs `llm_type` | `openai/<alias>`, kwargs `llm_type` | the same |
| grok-build | kwargs `grok_config` | kwargs `model_api_format=openai_chat_completions` | Harbor keeps a `grok_config` overlay as the user's own entry and no longer completes it; Grok's OpenAI default is the Responses API, and the gateway serves Chat Completions |

Three more mappings broke at `9aa40e3f` and the fork restores them at `526f8804`
(harbor-patches#88), so the tables above hold for them unchanged: claude-code and kimi-code
receive the gateway model whole where 0.25 dropped its first segment, and goose's
`OPENAI_BASE_URL` reaches it as `OPENAI_HOST` without the `/v1`.

goose and openclaw newly accept OpenRouter models in Harbor's source. Ten rows read their key
through the model connection (`key_resolution` `model_connection`) where the tables say
`harbor_env`; both deliver the run's scoped key.

The three earlier mappings stay on their rows as `earlier_gateway_channels`, so a run
recorded under one still resolves.

None of these is proven by a smoke run at this pin. `test_harness_launch_snapshot.py` records
what each installed agent starts its CLI with for these mappings, with no container; an
agent whose run needs its install (DeerFlow) is installed against the same stand-in first.
