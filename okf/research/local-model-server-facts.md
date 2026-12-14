---
type: research
title: "Research: Local Model Server Facts"
description: "Verified interface facts for the self-hosted servers the platform probes and routes to, including llama.cpp runtimes launched by Unsloth Studio: ports, authentication, model schemas, metadata, dialects, and loading behaviour."
resource: "packages/ge-core/src/ge_core/adapters/self_hosted_probe.py"
tags:
  - research
  - local-models
  - lm-studio
  - ollama
  - vllm
  - litellm
  - llama-cpp
  - unsloth
  - self-hosted
timestamp: "2026-10-07T12:42:31Z"
status: stable
sources:
  - "packages/ge-core/src/ge_core/adapters/self_hosted_probe.py"
  - "packages/ge-core/tests/test_self_hosted_probe.py"
  - "okf/research/ticket-144-local-endpoint-hf-probes.md"
verified:
  by: "claude/worktree-local-round-completion-settings"
  at: "2026-10-07T12:42:31Z"
  details: "Studio load settings (2026-10-07): added the four load-setting keys to the /v1/status row, the measured table of what status reports for a load that sets them, leaves them out and clears them, that load_request_fields always sends the argument list, and the ten-reply comparison of which settings change replies. Earlier: Self-hosted reasoning (2026-10-06): added what Studio's /v1/status states about reasoning style, that an idle status names a style without reasoning, and which per-request fields stopped the Nemotron build from thinking."
  method: "Studio load settings (2026-10-07): ran .notes/plans/probes/2026-10-07-studio-load-settings/probe.py against the principal's Studio (seven loads, six reply passes) and read the new passages against its recorded load_*.json, status_*.json and reply_match_counts.json, and against load_settings.py and the two new fixtures with test_load_settings.py. The rest of the note was not re-read. Earlier: Self-hosted reasoning (2026-10-06): read that paragraph against v1_status.json, props.json, reasoning_switch.json and reasoning_delivery.json in .notes/plans/probes/2026-10-06-unsloth-reasoning/ and the fixtures under packages/ge-core/tests/fixtures/studio_control/; the rest of the note was not re-read. Earlier: Field help (2026-10-05): the n_parallel sentence is replaced by a live measurement on the local Studio (loads at 1, 2 and 4 slots reading llama-server /slots and its command line, then two concurrent prompts under and over the window); the earlier sentence said the window is split and had no recorded probe. Only that paragraph was re-read. Earlier: Self-hosted alias quant (2026-09-30): Studio /v1/status row gains reasoning_style, reasoning_effort_levels and reasoning_always_on from the recorded v1_status_loaded.json (#410), with the no-default finding; the probe test's loaded fixture is now that recorded body instead of a schema-derived one. No live probe ran (Studio and LM Studio were down); the LM Studio section is unchanged. Earlier: studio-load layer 1: added /v1/load, /v1/unload, /v1/load-progress facts from the recorded 2026-09-15 Studio bodies; then as before: Studio API section added from recorded 2026-09-15 bodies; then as before: docs review and parser fixtures plus live LM Studio and keyless Unsloth llama.cpp probes"
  status: pass
stale_after: "2027-09-10"
related:
  - "okf/research/relay-and-tunnel-options.md"
  - "okf/architectures/self-hosted-model-relay.md"
  - "okf/runbooks/connect-self-hosted-server.md"
depends_on: []
implements: []
supersedes: []
---

# Research: Local Model Server Facts

What the platform relies on when it detects, lists, and routes to a user's own
model server. Every fact here is either exercised by `self_hosted_probe.py`
and its tests, or was checked against the vendor documentation by the
ticket-144 research lane on 2026-09-02. Items marked *unverified* were not
exercised and must be treated as claims.

## Why this matters

The probe (`KIND_PROBES`) is an ordered table: the first server kind whose
detect path answers wins. The table is only as good as the facts below, so
when a vendor changes a path or a field, this file and the table change
together.

## Unsloth Studio and its llama.cpp runtime

A live Unsloth Studio session on 2026-09-10 exposed two distinct HTTP servers.
The Studio UI listened on port `8888` and required Studio authentication for
its `/api/inference/*` routes. The loaded model's llama.cpp server listened on
a separate, dynamically assigned localhost port. Its OpenAI-compatible routes
were keyless. A public tunnel must therefore target the llama.cpp port rather
than the Studio UI port when the platform should call the model without a
Studio token.

| Route | Safe facts observed | Platform use |
|------|---------------------|--------------|
| `GET /v1/models` | Served model id, loaded context, training context, parameter count, byte size, and GGUF type | Primary portable catalog; succeeds on generic OpenAI servers |
| `GET /props` | Model alias, GGUF format and quantization, modalities, chat-template capabilities, slot count, and llama.cpp build | Optional llama.cpp enrichment after the primary catalog succeeds |
| `GET /slots` | Per-slot context, processing state, and speculative-decoding flag | Optional runtime enrichment; the platform retains only slot count and whether speculative decoding is active |
| `GET /metrics` | Prompt/generation token totals, latency and throughput, cache use, busy slots, and speculative acceptance counters | Operational telemetry; not persisted as model identity metadata |

The observed model was served as
`unsloth/Qwen3.8-Flash-Next-GGUF`, while the selected build was
`UD-IQ1_M`. The quantization is a server-selected build property and is not a
suffix on the OpenAI model id. The probe may use the safe parent component of
the llama.cpp model path to recover that exact quantization, but it discards
the complete local path. Unsloth Studio may identify as vLLM and return several
cached models; `/props.model_alias` still identifies the loaded row. GGUF runs
are admitted only after that row has an exact quantization, and the selected
quantization is frozen on the job gateway route.

### Studio's own API (recorded 2026-09-15, Studio 2026.9.4)

Studio's UI backend publishes `/openapi.json` without a token and serves the
routes below under `Authorization: Bearer <Studio token>`. It answers
`/version` like vLLM, so the probe tries `/v1/status` first and reports the
kind `unsloth_studio`.

| Route | Safe facts observed | Platform use |
|------|---------------------|--------------|
| `GET /v1/models` | Every cached model with `loaded`, `quant` (`UD-IQ1_M`, `Q4_K_M`, absent for MLX builds), `display_name`, and `task` for speech models | Primary catalog; `quant` fills `quantization`, speech rows are dropped |
| `GET /v1/status` | `active_model`, `model_identifier`, `loaded`, `is_gguf`, `gguf_variant`, `parallel_slots`, `context_length`, `native_context_length`, `supports_tools`, `supports_reasoning`, `reasoning_style`, `reasoning_effort_levels`, `reasoning_always_on`, `speculative_type`, `gpu_memory_mode`, `cache_type_kv`, `requested_llama_extra_args`, `llama_cpp_installed_tag` | Enriches the loaded row only; empty when nothing is loaded. `reasoning_effort_levels` fills the row's `reasoning_efforts`; the last four are the load settings, read by `reported_load_settings` |
| `GET /api/hub/cached-gguf` | `repo_id`, `format_variant`, `runtime`, `size_bytes` (with local cache paths) | Not read; the probe never retains paths |
| `GET /props`, `/slots` | Not served by the Studio backend (401/404) | llama.cpp enrichment applies to the runtime port only |
| `POST /v1/load` | `{model_path, max_seq_length, n_parallel, gguf_variant, cache_type_kv, speculative_type, gpu_memory_mode, llama_extra_args, force_cancel_active, load_request_id}` in; loaded `context_length`, `native_context_length`, `parallel_slots`, `status`, `model`, `display_name` out | Fires in a background task; the platform never awaits it inline |
| `POST /v1/unload` | `{model_path, force_cancel_active}` in; `{status, model}` out, or `422` naming the missing field | Followed by the same `refresh_endpoint` probe as a manual refresh |
| `GET /v1/load-progress` | `{phase, bytes_loaded, bytes_total, fraction}`; `phase: null` and zeroed bytes when idle; the schema says "sampled on demand": `phase` is `mmap` or `ready`, `bytes_loaded` the llama-server's resident memory when asked | Read when the load form's progress route is asked, which the form does every 2 s while a load runs and its tab is visible (2026-11-07); for a load this process started it reads through the target its task resolved, else with `/v1/status`; stored nowhere and never read by the API on a clock. Studio streams only training, generation, export and run events, so no push exists to use |

Load settings, measured on 2026-10-07 against Studio with llama.cpp `b11443`
(`.notes/plans/probes/2026-10-07-studio-load-settings/`, one `load_*.json` and
`status_*.json` per load):

| Load sent | `cache_type_kv` | `speculative_type` | `gpu_memory_mode` | `requested_llama_extra_args` |
| --- | --- | --- | --- | --- |
| `q8_0`, `off`, `manual`, `["--top-k","1","--seed","42"]` | `q8_0` | `off` | `manual` | the list sent |
| the same model again with all four left out | `null` | `auto` | `auto` | the previous load's list |
| `null`, `auto`, `auto`, `[]` | `null` | `auto` | `auto` | `[]` |

Status reports each setting under the key shown, with the value the load asked
for. A reload that leaves out `llama_extra_args` keeps the previous load's; the
other three return to their defaults; an explicit empty list clears the arguments.
`load_request_fields` therefore always sends the list, empty when the model has
none. The first and third bodies are the parser fixtures
`v1_status_loaded_all_settings.json` and `v1_status_loaded_cleared.json`.

The same run compared ten replies at temperature 0, top-k 1 and a fixed seed, each
taken first after a fresh load of `unsloth/Qwen3.5-4B-GGUF` `UD-Q4_K_XL`. Three
reloads that changed only speculative decoding (`off`, `ngram`) or GPU memory mode
(`manual`) returned all ten unchanged; KV cache type `q8_0` changed one. A second
pass on an already-used load changed four, so a warm server is no baseline for a
cold one. This is one small model and ten prompts: it supports recording KV cache
type and extra arguments as part of a run's configuration and the other two as
speed only, and proves neither.

The loaded body recorded on 2026-09-16 (`v1_status_loaded.json`, the Qwen
`UD-IQ1_M` build) states `reasoning_effort_levels: ["low","medium","high","xhigh"]`
and no default effort field; the chat template defaults to `xhigh`, but the
platform reads no template, so the row's `default_reasoning_effort` stays null.
An idle status states `[]` with no active model, and `/v1/models` carries no
reasoning field, so an idle model keeps its last stated tiers.

`/v1/status` also states `reasoning_style` and `reasoning_always_on`, which the
platform stores since 2026-10-06. The Qwen body above has style
`enable_thinking_effort`; the Nemotron `UD-Q4_K_XL` build probed on 2026-10-06 has
`enable_thinking`, no effort levels and `reasoning_always_on: false`. An idle status
states `supports_reasoning: false` with style `enable_thinking`, so the style alone
does not mean a model reasons. Sent straight to Studio, `enable_thinking: false`,
`reasoning_effort: "none"` and `thinking: {type: disabled}` each stopped the
Nemotron build from thinking on `/v1/chat/completions`, and `thinking` disabled
did on Studio's own `/v1/messages`; `reasoning_effort` low or high changed nothing. A plain llama.cpp
`/props` states `supports_reasoning_effort` only and no style.

Load blocks server-side until the model is resident: a 30 second client
timeout fired on a large model, 240 seconds succeeded. `max_seq_length: 0`
tells the backend to size its own window and is never sent by the platform.
`n_parallel` sets how many slots share one context window; it does not give
each slot a share. Measured 2026-10-05 on Qwen3.5-4B with `max_seq_length`
8192: Studio started llama-server with `-c 8192 --parallel N --kv-unified`,
and `/slots` reported `n_ctx` 8192 on every slot at 1, 2 and 4 slots. With 2
slots, two 331-token prompts decoded at the same moment, two 5,231-token
prompts both completed but never at the same moment, and one 9,012-token
prompt was refused as over the 8192-token window. A
Studio tunnel with its token is therefore sufficient; the runtime-port tunnel
remains an option when the Studio token must not leave the machine.

## LM Studio

| Fact | Value | Status |
|------|-------|--------|
| Default port | `1234` | verified (live, 2026-09-02) |
| Bind wider than loopback | `lms server start --bind 0.0.0.0` (also the "Serve on Local Network" toggle) | docs |
| Authentication | Optional bearer token; `Authorization: Bearer <token>`. `/v1/messages` also accepts `x-api-key`. Off by default — `/v1/models` answered 200 without a header on the research box. | docs + live |
| OpenAI endpoints | `/v1/models`, `/v1/chat/completions`, `/v1/completions`, `/v1/embeddings`, `/v1/responses` | docs |
| Anthropic endpoint | `POST /v1/messages` with tools and streaming | docs |
| Native model list | `GET /api/v1/models` → `{"models": [...]}`; items carry `type`, `publisher`, `key`, `display_name`, `architecture`, `quantization{name,bits_per_weight}`, `size_bytes`, `params_string`, `format`, `max_context_length`, `loaded_instances[]`, `capabilities{vision, trained_for_tool_use, reasoning{allowed_options, default}}` | verified (live) |
| Model ids | `publisher/slug`, optionally `@quant` | docs + live (`qwen/qwen3.8-27b`, `meta/muse-glimmer`) |
| One key per downloaded build | The list repeats a key once per build (a GGUF and an MLX download of `qwen/qwen3.8-27b` both appear as `qwen/qwen3.8-27b`); the OpenAI route serves the key. The probe merges duplicates and keeps the loaded build's facts. | verified (live) |
| Thinking models | With `reasoning_effort: medium` and no `max_tokens`, `qwen/qwen3.8-27b` returned the strict-schema JSON and was certified; with a 256-token cap it returned reasoning only and empty `content`. | verified (live) |
| Unloadable model | A model that cannot load answers `400 Failed to load model "<key>"` on first use (JIT) | verified (live, `meta/muse-glimmer`) |
| Loading | JIT loading loads a model on first request; Auto-Evict (default on) keeps one JIT-loaded model resident, so a run that alternates models thrashes unless Auto-Evict is off | docs |
| LM Link | A private Tailscale-backed mesh between devices the user enrols. Consumers keep pointing at `localhost:1234`; it is **not** a public URL and cannot reach the platform's workers. | docs |
| `reasoning_effort` | Rejected by some models through the OpenAI route; a thinking model returned empty `content` to a strict JSON-schema request. The judge certification probe exists because of this. | ticket-144 probes |

The probe treats `loaded_instances` as the tri-state `loaded` fact and maps
`capabilities.vision` and `capabilities.trained_for_tool_use` to their flags.
`supports_reasoning` is `bool(capabilities.reasoning.allowed_options)`, so a
`reasoning` object offering no options reads as no reasoning support, and a
missing `reasoning` object leaves the flag unknown.

## Ollama

| Fact | Value | Status |
|------|-------|--------|
| Default port | `11434` | docs |
| Bind wider than loopback | `OLLAMA_HOST=0.0.0.0` (systemd installs need a drop-in override) | docs |
| Authentication | None built in; an `Authorization` header is accepted and ignored | docs |
| Native model list | `GET /api/tags` → `{"models": [{"name", "model", "size", "details{family, parameter_size, quantization_level}"}]}` | docs; parser tested against a fixture |
| OpenAI endpoints | `/v1/models`, `/v1/chat/completions` | docs |
| Anthropic endpoint | `POST /v1/messages` (key accepted, not validated) | docs |
| Model ids | `name:tag` (`llama3.1:8b`) | docs |
| Concurrency | `OLLAMA_NUM_PARALLEL` bounds concurrent requests; default is low | ticket-144 probes |

Ollama reports no capability facts, so its models carry `null` for tools,
vision, and reasoning; the UI renders nothing for those rather than "no".

## vLLM

| Fact | Value | Status |
|------|-------|--------|
| Detection | `GET /version` → `{"version": "..."}` | docs |
| Model list | `GET /v1/models` (OpenAI shape) | docs |
| Authentication | `--api-key` guards `/v1`, `/v2`, and `/inference` only; `/version` and `/health` stay open | docs |
| Anthropic endpoint | Not served (unverified for newest releases) | unverified |

## LiteLLM (a user's own proxy)

| Fact | Value | Status |
|------|-------|--------|
| Detection | `GET /health/liveliness` → `"I'm alive!"` | pinned source, 1.97.0 |
| Model list | `GET /v1/models` | pinned source |
| Authentication | Master or virtual key as bearer | pinned source |
| Anthropic endpoint | `/v1/messages` served for any backend | pinned source |

## Platform LiteLLM (the gateway itself, pinned 1.100.4)

- `general_settings.store_model_in_db: true` enables `/model/new`,
  `/model/update`, `/model/delete`, and `/model/info`.
- Each deployment may set `litellm_params.drop_params: true`, which strips
  parameters the upstream rejects (the `reasoning_effort` case).
- `model_info.input_cost_per_token` and `output_cost_per_token` may be `0`;
  spend is then measured as zero rather than unknown.
- `/key/generate` accepts `models: [...]`, so a virtual key can be scoped to
  exactly the agent alias and the judge alias.
- `/v1/responses` and `/v1/messages` are served for any deployment, which is
  what lets Codex (Responses API) and Claude Code (Messages API) reach an
  OpenAI-only upstream.

## CLIProxyAPI

On 2026-12-13, the same key returned IDs from `GET /v1/models` and a Codex
listing from `GET /v1/models?client_version=0.159.2` on v8.1.14. The latter
included visibility, context, input types and reasoning levels across providers.
The shared HTTPS transport preserves the query when dialing a verified IP.
The self-hosted probe continues to use the plain endpoint.

## Generic OpenAI-compatible

The last row of the probe table: `GET /v1/models` with the OpenAI list shape.
A server that answers this and nothing kind-specific is `openai_compatible`.
A malformed 200 here is reported as `invalid_response`, never as "unavailable".
