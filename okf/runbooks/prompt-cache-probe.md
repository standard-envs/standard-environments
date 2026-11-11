---
type: runbook
title: "Prompt cache probe"
description: "When to run scripts/cache_probe.py, what it costs, how to pin a provider, how to read each class, and which row to commit."
resource: "scripts/cache_probe.py"
tags:
  - runbook
  - prompt-cache
  - openrouter
timestamp: "2026-11-07T18:00:00Z"
status: stable
sources:
  - "scripts/cache_probe.py"
  - "packages/ge-core/tests/test_cache_probe.py"
related:
  - "okf/architectures/platform-gateway.md"
depends_on: []
implements: []
supersedes: []
covers:
  - "scripts/cache_probe.py"
  - "packages/ge-core/tests/test_cache_probe.py"
  - "packages/ge-core/tests/fixtures/cache_probe/**"
---

# Prompt cache probe

Run `scripts/cache_probe.py` when a provider or model family is new, when a model's cache-read share on the Analyze page drops, or before committing an override row. Nothing schedules it. It does not edit the marker table.

## Cost

About $0.01 per model per mode on cheap tiers. The default cap is $5 (`--budget`). When the catalog lists a token rate, the next call is priced before it is sent at 8,000 input tokens, using the higher of the input rate and the cache-write rate, and 64 output tokens. A call whose bound would meet the cap is not sent. A model with no rate still uses the previous call's cost. A rate counts only when both token prices are present. A response with no reported cost is priced from that rate, with cache-write tokens at the higher of the write and input rates, and every prompt token at that higher rate when the write count is missing. A response with no token counts, or a negative one, stops the probe instead of counting as free. `--out` is required, must not already hold `results.jsonl` or `index.json`, and is never `/tmp`.

## Command

```bash
uv run python scripts/cache_probe.py \
  --upstream openrouter \
  --models qwen/qwen3.7-flash,deepseek/deepseek-v4-flash \
  --pin-provider \
  --budget 5 \
  --gap-seconds 12 \
  --repeat 2 \
  --out <absolute directory>
```

`--upstream` is any provider with a `ProviderUpstream` row. A direct probe needs that provider's platform key in `.env`, which only `openrouter` and `cheaperinference` have; the others are probed through a saved key (below). Pass `--models a,b` or `--from-catalog cache-price` (every model that lists a cache price) or `--from-catalog cheapest` (each author's cheapest of those; a CheaperInference row with no provider is its own author). A repeated model id runs once. `--repeat` is at least 2. Keys are read from `.env` (`OPENROUTER_API_KEY`, `CI_API_KEY`) and are not printed. `--from-catalog` keeps each OpenRouter model's cache-write price on the recorded row. `--via-litellm URL` repeats each call through that gateway with `LITELLM_MASTER_KEY`, not the upstream key, and a failed comparison is reported. The direct call is recorded before the gateway call is sent, so a spent budget is not followed by another request.

## Through a saved key

```bash
GE_SE_KEY=<SE key> uv run python scripts/cache_probe.py \
  --upstream anthropic \
  --models claude-haiku-5-5 \
  --via-saved-key <saved key name> \
  --price-ceiling 1,5 \
  --out <absolute directory>
```

Every call goes to `<gateway>/k/<name>/v1/chat/completions` as an SE key's caller sends it, so this measures cache reads through a saved key for a client that marks nothing. A cache read on unmarked call 2 does not prove the hook added markers: CheaperInference, OpenAI and DeepSeek cache without them. To check the markers themselves, run the same probe against main's hook and compare, or record the provider request, as the wire check in `platform-gateway.md` "Prompt caching" did. `--gateway` defaults to `GE_METER__LITELLM_PUBLIC_BASE_URL`. The SE key is read from the `GE_SE_KEY` environment variable and never from `.env`. No catalog is read, so `--models` is required and `--from-catalog`, `--pin-provider` and `--via-litellm` are refused. The report lists call-2 cache-read shares per model, with the status of any call the gateway refused, and names no provider class and no override rows, because the gateway may have marked the unmarked call. The gateway reports no cost, so `--price-ceiling IN,OUT` (dollars per million tokens) prices the budget; set the input side at or above the model's cache-write rate. `index.json` records the address as `base`.

## Pin a provider

`--pin-provider` is required for an OpenRouter claim that a marker helped or hurt. It sets `provider.order` to the first live endpoint tag and `allow_fallbacks` to false. An unpinned OpenRouter run may show `explicit-only`, `marking-hurts`, or `usage-inflated` as not-a-claim labels, and it does not print those classes as override rows. CheaperInference has no provider pin. When every direct call 2 names one provider, that run can print those rows. The named provider is not a pin.

## Classes

Thresholds are `IMPLICIT_SHARE` (0.40), `EXPLICIT_FLOOR` (0.05), `EXPLICIT_MARKED_MIN` (0.40), `USAGE_INFLATION` (1.05), and `DOUBLE_COUNT` (1.5) in `scripts/cache_probe.py`.

| Class | Meaning |
| --- | --- |
| `implicit` | Unmarked call 2 reads at least 40% of the prompt. |
| `explicit-only` | Unmarked is under 5%, marked is at least 40%, and both modes share a provider, on at least two paired repeats. One repeat never gets this class. |
| `marking-hurts` | Unmarked is at least 40% and marked is under half of that on every repeat. One repeat never gets this class. |
| `flaky` | One mode flips between at least 40% and under 5% across repeats, or the drop is not on every repeat, or a cut-short run left too little to name another class (`explicit-only` needs two repeats; `implicit` and `neither` still apply on one; check `stopped_before_cap`). Not a row. |
| `neither` | Both modes stay under 5% on every repeat. Retest with a longer gap before trusting it. The default gap is 12 seconds; 3 seconds hides slow providers. |
| `provider-confound` | The two modes were served by different providers. Not a marker effect. |
| `error` | Any call was not HTTP 200. |
| `usage-inflated` | Markers on the system message and the last message return `prompt_tokens` more than 5% above unmarked. The probe retries with the system message only and names `system-only` when that placement stays within 5%, or says none did. |

Marked `prompt_tokens` at 1.5 times unmarked or more are flagged as double-counted.

## What to commit

Paste a printed row into the marker table by hand. Each row carries `evidence` and `probed_on`. `flaky` is never a row. A write-priced OpenRouter model the live predicate does not mark is named as a `cache_marker_models` row; that check is `test_every_write_priced_openrouter_model_in_the_fixture_gets_a_marker_row` on the recorded 2026-11-07 catalog fixture.
