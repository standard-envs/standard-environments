from __future__ import annotations

import importlib.abc
import importlib.machinery
import importlib.util
import math
import os
import sys
from collections.abc import Sequence
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

import ge_core.live.cost as live_cost


class _FakeLitellm(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Serves an empty `litellm`, recording the `LITELLM_MODE` it is imported under."""

    def __init__(self) -> None:
        """Start with no imports seen."""
        self.modes: list[str | None] = []

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> importlib.machinery.ModuleSpec | None:
        """Claim only `litellm`; every other name resolves as usual."""
        if fullname != "litellm":
            return None
        return importlib.machinery.ModuleSpec(fullname, self)

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> ModuleType | None:
        """Take the default module object."""
        return None

    def exec_module(self, module: ModuleType) -> None:
        """Record the mode real litellm's import-time `load_dotenv()` would read."""
        self.modes.append(os.environ.get("LITELLM_MODE"))


def test_missing_token_breakdown_does_not_fabricate_zero() -> None:
    assert live_cost.estimate_live_cost("gpt-5-mini", {"total_tokens": 42}) is None


def test_pricing_catalog_failure_is_fail_closed(monkeypatch) -> None:
    """A failing lookup leaves the estimate unpriced."""
    model_cost = Mock()
    model_cost.get.side_effect = RuntimeError("pricing catalog unavailable")
    monkeypatch.setattr(
        live_cost, "litellm_module", lambda: SimpleNamespace(model_cost=model_cost)
    )

    assert (
        live_cost.estimate_live_cost(
            "gpt-5-mini",
            {"input_tokens": 10, "output_tokens": 2},
        )
        is None
    )
    model_cost.get.assert_called_once_with("gpt-5-mini")


def test_an_image_without_litellm_leaves_estimates_unpriced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The batch runner ships no litellm: a price lookup returns None, not an error."""
    monkeypatch.setitem(sys.modules, "litellm", None)
    usage = {"input_tokens": 1_900, "cached_input_tokens": 1_500, "output_tokens": 180}

    assert live_cost.litellm_module() is None
    assert live_cost.estimate_live_cost("openai/gpt-5-mini", usage) is None


def test_known_model_uses_pinned_prompt_cache_and_output_prices() -> None:
    estimate = live_cost.estimate_live_cost(
        "openai/gpt-5-mini",
        {
            "input_tokens": 1_900,
            "cached_input_tokens": 1_500,
            "output_tokens": 180,
        },
    )

    assert estimate == pytest.approx(0.0004975)


def test_custom_provider_cannot_borrow_a_bare_models_price() -> None:
    assert (
        live_cost.estimate_live_cost(
            "custom/gpt-5-mini",
            {"input_tokens": 1_900, "output_tokens": 180},
        )
        is None
    )


@pytest.mark.parametrize(
    "usage",
    [
        {"input_tokens": -1, "output_tokens": 2},
        {"input_tokens": 10, "output_tokens": True},
        {"input_tokens": 10.0, "output_tokens": 2},
        {"input_tokens": 10, "output_tokens": 2, "cached_input_tokens": 11},
    ],
)
def test_invalid_usage_is_unpriced(usage: dict) -> None:
    assert live_cost.estimate_live_cost("gpt-5-mini", usage) is None


@pytest.mark.parametrize(
    "priced_parts",
    [(math.nan, 0.0), (0.0, math.inf), (-0.01, 0.0), (True, 0.0)],
)
def test_invalid_pricing_output_is_unpriced(monkeypatch, priced_parts) -> None:
    monkeypatch.setattr(
        live_cost.litellm,
        "cost_per_token",
        lambda **_kwargs: priced_parts,
    )

    assert (
        live_cost.estimate_live_cost(
            "gpt-5-mini", {"input_tokens": 10, "output_tokens": 2}
        )
        is None
    )


def _writes(
    model: str, written: int, *, hour: int = 0, prompt: int | None = None
) -> float | None:
    """Price one step whose whole prompt was cache-written, as the projector counts
    it."""
    return live_cost.estimate_live_cost(
        model,
        {
            "input_tokens": prompt if prompt is not None else written,
            "output_tokens": 0,
            "cache_write_input_tokens": written,
            "cached_input_tokens": 0,
            "cache_write_1h_input_tokens": hour,
        },
    )


def test_cache_writes_are_charged_once() -> None:
    """10,000 tokens all written to cache cost the 5-minute write rate, not that plus
    input."""
    assert _writes("claude-sonnet-5-6", 10_000) == pytest.approx(0.025)


def test_a_model_without_a_one_hour_rate_is_unpriced(monkeypatch) -> None:
    """A 1-hour count for a bundled model whose entry has no 1-hour rate prices
    nothing."""
    entry = dict(live_cost.litellm.model_cost["claude-haiku-5-5"])
    entry.pop("cache_creation_input_token_cost_above_1hr", None)
    monkeypatch.setitem(live_cost.litellm.model_cost, "claude-haiku-5-5", entry)

    assert _writes("claude-haiku-5-5", 1_000, hour=1_000) is None


def test_a_long_prompt_keeps_its_higher_rate_when_written_for_an_hour() -> None:
    """150,000 tokens written to the 1-hour cache cost LiteLLM's own long-prompt
    answer."""
    assert _writes("claude-haiku-5-5", 150_000, hour=150_000, prompt=150_000) == (
        pytest.approx(0.15)
    )
    assert _writes("claude-haiku-5-5", 100_000, hour=100_000, prompt=150_000) == (
        pytest.approx(0.125)
    )


def test_a_one_hour_count_above_the_cache_writes_prices_nothing() -> None:
    """More 1-hour writes than cache writes has no price, on both branches."""
    assert _writes("claude-haiku-5-5", 100, hour=300) is None
    assert _writes("claude-sonnet-5-6", 100, hour=300) is None


def test_one_hour_cache_writes_use_their_own_rate() -> None:
    """10,000 tokens written for one hour cost the 1-hour rate the bundled list
    carries."""
    assert _writes("claude-haiku-5-5", 10_000, hour=10_000) == pytest.approx(0.002)


def test_a_region_prefix_keeps_the_lists_multiplier() -> None:
    """eu. is 1.1x, like us., eu., apac., jp. and au. on the bundled Sonnet 5.5
    entry."""
    assert _writes("eu.anthropic.claude-sonnet-5-6", 10_000) == pytest.approx(0.0275)


def test_an_inference_profile_arn_prices_its_model() -> None:
    """The profile id inside the ARN is priced, here the us. form at 1.1x."""
    assert _writes(
        "arn:aws:bedrock:us-east-1:123:inference-profile/us.anthropic.claude-sonnet-5-6",
        10_000,
    ) == pytest.approx(0.0275)


def test_current_claude_prices_by_kind_and_region() -> None:
    """Sonnet 5.6 is absent from the bundled list and priced from the published table,
    with the us. Bedrock form at 1.1x and a 1-hour cache write at its own rate."""
    # The projector's prompt count holds fresh, cached and written tokens together.
    usage = {
        "input_tokens": 2_000_000,
        "output_tokens": 1_000_000,
        "cache_write_input_tokens": 1_000_000,
        "cached_input_tokens": 500_000,
        "cache_write_1h_input_tokens": 400_000,
    }

    # 500k fresh input, 600k 5-minute writes, 400k 1-hour writes, 500k reads.
    assert live_cost.estimate_live_cost("claude-sonnet-5-6", usage) == pytest.approx(
        0.5 * 2 + 1 * 10 + 0.6 * 2.5 + 0.4 * 4 + 0.5 * 0.1
    )
    assert live_cost.estimate_live_cost(
        "us.anthropic.claude-sonnet-5-6", usage
    ) == pytest.approx((0.5 * 2 + 1 * 10 + 0.6 * 2.5 + 0.4 * 4 + 0.5 * 0.1) * 1.1)
    assert live_cost.estimate_live_cost(
        "global.anthropic.claude-opus-5-6", usage
    ) == pytest.approx(0.5 * 4 + 1 * 20 + 0.6 * 5 + 0.4 * 8 + 0.5 * 0.2)
    assert live_cost.estimate_live_cost(
        "arn:aws:bedrock:us-east-1:123:inference-profile/us.anthropic.claude-haiku-5-5",
        {"input_tokens": 1_000_000, "output_tokens": 0},
    ) == pytest.approx(0.55)


def test_bundled_price_wins_over_the_published_table(monkeypatch) -> None:
    """A model the bundled list prices keeps that price once the list gains it."""
    monkeypatch.setitem(
        live_cost._CURRENT_MODEL_PRICES, "gpt-5-mini", (9.0, 9.0, 9.0, 9.0, 9.0)
    )

    assert live_cost.estimate_live_cost(
        "gpt-5-mini", {"input_tokens": 1_000_000, "output_tokens": 0}
    ) == pytest.approx(0.25)


def test_an_anthropic_slash_name_uses_the_published_price() -> None:
    """anthropic/<model> gets the published price; another provider stays unpriced."""
    usage = {"input_tokens": 1_000_000, "output_tokens": 0}
    assert live_cost.estimate_live_cost(
        "anthropic/claude-sonnet-5-6", usage
    ) == pytest.approx(2.0)
    assert live_cost.estimate_live_cost("other/claude-sonnet-5-6", usage) is None


def test_the_bundled_list_wins_for_an_anthropic_slash_name(monkeypatch) -> None:
    """Once the bundled list has the model, anthropic/<model> takes its price."""
    monkeypatch.setitem(
        live_cost.litellm.model_cost,
        "claude-sonnet-5-6",
        {"input_cost_per_token": 9.0, "litellm_provider": "anthropic"},
    )

    assert live_cost.estimate_live_cost(
        "anthropic/claude-sonnet-5-6", {"input_tokens": 1_000, "output_tokens": 0}
    ) == pytest.approx(9_000)


def test_a_bedrock_slash_name_keeps_the_region_price() -> None:
    """bedrock/<region form> costs the same as the region form on its own."""
    usage = {"input_tokens": 1_000_000, "output_tokens": 0}
    assert live_cost.estimate_live_cost(
        "bedrock/us.anthropic.claude-sonnet-5-6", usage
    ) == live_cost.estimate_live_cost("us.anthropic.claude-sonnet-5-6", usage)


def test_gemini_api_neon_low_uses_published_price() -> None:
    """gemini-api://gemini-4-neon-low prices from the published Gemini 4 table."""
    usage = {
        "input_tokens": 1_000_000,
        "cached_input_tokens": 200_000,
        "output_tokens": 100_000,
    }
    # 800k fresh at $3/M, 100k output at $15/M, 200k cached at $0.15/M.
    assert live_cost.estimate_live_cost(
        "gemini-api://gemini-4-neon-low", usage
    ) == pytest.approx(2.4 + 1.5 + 0.03)
    assert live_cost.estimate_live_cost(
        "gemini-api://gemini-4-neon-xhigh", usage
    ) == pytest.approx(2.4 + 1.5 + 0.03)
    assert live_cost.estimate_live_cost("gemini/gemini-4-neon", usage) == pytest.approx(
        2.4 + 1.5 + 0.03
    )


def test_gemini_api_other_gemini_4_models_use_published_prices() -> None:
    """Carbon and Hydrogen price from Google's 2026-12-22 rates."""
    usage = {
        "input_tokens": 1_000_000,
        "cached_input_tokens": 500_000,
        "output_tokens": 100_000,
    }
    # Carbon: 500k fresh at $4/M, 100k out at $20/M, 500k cached at $0.20/M.
    assert live_cost.estimate_live_cost(
        "gemini-api://gemini-4-carbon-medium", usage
    ) == pytest.approx(2.0 + 2.0 + 0.1)
    # Hydrogen: 500k fresh at $1.50/M, 100k out at $7.50/M, 500k cached at $0.075/M.
    assert live_cost.estimate_live_cost(
        "gemini-api://gemini-4-hydrogen-high", usage
    ) == pytest.approx(0.75 + 0.75 + 0.0375)


@pytest.mark.parametrize("provider", ["gemini", "vertex_ai"])
def test_carbon_keeps_googles_price_over_the_bundled_promotion(provider: str) -> None:
    """The bundled list holds Carbon's ended $2/$10 promotion; Google charges $4/$20."""
    name = f"{provider}/gemini-4-carbon"
    assert live_cost.litellm.model_cost[name]["input_cost_per_token"] == 2e-06
    assert live_cost.estimate_live_cost(
        name, {"input_tokens": 1_000_000, "output_tokens": 100_000}
    ) == pytest.approx(4.0 + 2.0)


@pytest.mark.parametrize("model", ["neon", "carbon", "hydrogen"])
def test_vertex_gemini_4_cache_writes_are_unpriced(model: str) -> None:
    """Google prices no Gemini 4 cache write yet, on Vertex AI as on AI Studio."""
    assert _writes(f"vertex_ai/gemini-4-{model}", 1_000) is None


def test_gemini_api_argon_with_effort_uses_bundled_price() -> None:
    """Argon with an effort suffix falls back to the bundled gemini/gemini-4-argon."""
    usage = {
        "input_tokens": 1_000_000,
        "cached_input_tokens": 400_000,
        "output_tokens": 100_000,
    }
    # Bundled Argon (litellm 1.112.9): 600k @ $2/M, 100k @ $10/M, 400k @ $0.10/M.
    assert live_cost.estimate_live_cost(
        "gemini-api://gemini-4-argon-low", usage
    ) == pytest.approx(1.2 + 1.0 + 0.04)


def test_gemini_api_unknown_and_unsupported_suffix_are_unpriced() -> None:
    """Unknown Gemini models, unsupported suffixes, and leaked Claude names are None."""
    usage = {"input_tokens": 1_000, "output_tokens": 100}
    assert (
        live_cost.estimate_live_cost("gemini-api://gemini-unknown-low", usage) is None
    )
    assert live_cost.estimate_live_cost("gemini-api://gemini-4-neon-max", usage) is None
    assert live_cost.estimate_live_cost("gemini-api://claude-sonnet-5-6", usage) is None
    assert live_cost.estimate_live_cost("gemini/gemini-4-neon-low", usage) is None
    assert live_cost.estimate_live_cost("custom/gemini-4-neon", usage) is None


def test_gemini_api_effort_suffix_with_own_price_keeps_it(monkeypatch) -> None:
    """A -low name with its own entry keeps that price instead of stripping -low."""
    usage = {"input_tokens": 1_000_000, "output_tokens": 0}
    monkeypatch.setitem(
        live_cost._CURRENT_MODEL_PRICES,
        "gemini/gemini-4-neon-low",
        (9e-06, 9e-06, None, None, 9e-07),
    )
    assert live_cost.estimate_live_cost(
        "gemini-api://gemini-4-neon-low", usage
    ) == pytest.approx(9.0)

    monkeypatch.setitem(
        live_cost.litellm.model_cost,
        "gemini/gemini-4-argon-low",
        {"input_cost_per_token": 7e-06, "litellm_provider": "gemini"},
    )
    assert live_cost.estimate_live_cost(
        "gemini-api://gemini-4-argon-low", usage
    ) == pytest.approx(7.0)


def test_gemini_cache_writes_without_rate_are_unpriced() -> None:
    """Non-zero 5-min or 1-hr cache writes fail closed when write rates are None."""
    assert (
        live_cost.estimate_live_cost(
            "gemini-api://gemini-4-neon-low",
            {"input_tokens": 100, "output_tokens": 0, "cache_write_input_tokens": 10},
        )
        is None
    )
    assert (
        live_cost.estimate_live_cost(
            "gemini-api://gemini-4-neon-low",
            {
                "input_tokens": 100,
                "output_tokens": 0,
                "cache_write_input_tokens": 10,
                "cache_write_1h_input_tokens": 10,
            },
        )
        is None
    )


def test_cached_and_written_tokens_above_the_input_total_price_nothing() -> None:
    """Cached plus written tokens past the input total has no price, on both paths."""
    usage = {
        "input_tokens": 100,
        "output_tokens": 0,
        "cached_input_tokens": 60,
        "cache_write_input_tokens": 60,
    }
    assert live_cost.estimate_live_cost("claude-haiku-5-5", usage) is None
    assert live_cost.estimate_live_cost("claude-sonnet-5-6", usage) is None


def test_bare_name_priced_from_its_rows_provider() -> None:
    """A bare name takes its row's provider and matches the prefixed name."""
    usage = {
        "input_tokens": 12385,
        "output_tokens": 17,
        "cached_input_tokens": 12160,
        "cache_write_input_tokens": 0,
    }
    bare = live_cost.estimate_live_cost("deepseek-flash", usage)
    assert bare is not None
    assert bare == live_cost.estimate_live_cost("deepseek/deepseek-flash", usage)
    # gemini-pro-latest's row names gemini, and gemini/gemini-pro-latest is in the list.
    gemini = live_cost.estimate_live_cost("gemini-pro-latest", usage)
    assert gemini is not None
    assert gemini == live_cost.estimate_live_cost("gemini/gemini-pro-latest", usage)


def test_pricing_a_sign_in_provider_never_starts_one(monkeypatch) -> None:
    """A github_copilot or chatgpt name stays unpriced and starts no sign-in."""
    calls: list[str] = []

    def refuse(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        calls.append(type(self).__name__)
        raise AssertionError("sign-in reached")

    litellm = live_cost.litellm_module()
    assert litellm is not None
    monkeypatch.setattr(
        litellm.GithubCopilotConfig,
        "get_openai_compatible_provider_info",
        refuse,
    )
    monkeypatch.setattr(
        litellm.ChatGPTConfig,
        "get_openai_compatible_provider_info",
        refuse,
    )
    usage = {"input_tokens": 1000, "output_tokens": 100}
    assert (
        live_cost.estimate_live_cost("github_copilot/claude-haiku-5.5", usage) is None
    )
    assert live_cost.estimate_live_cost("chatgpt/gpt-6-sol", usage) is None
    assert calls == []


def test_unknown_model_is_unpriced() -> None:
    assert (
        live_cost.estimate_live_cost(
            "provider/model-that-is-not-priced",
            {"input_tokens": 10, "output_tokens": 2},
        )
        is None
    )


@pytest.mark.parametrize(
    ("operator_mode", "expected"), [(None, "PRODUCTION"), ("DEV", "DEV")]
)
def test_cost_disarms_litellm_dotenv_before_litellm_imports(
    monkeypatch: pytest.MonkeyPatch, operator_mode: str | None, expected: str
) -> None:
    """litellm in DEV mode runs load_dotenv() at import, reading a parent checkout's
    .env; cost.py sets PRODUCTION before that import unless the operator chose."""
    # Review note (shown invalid): the old subprocess test inherited the suite's
    # LITELLM_MODE, so it passed with this guard deleted, and a clean import of
    # ge_worker.service loads no litellm; that fresh import costs 4-9 s, over the
    # one-second limit (STA-332).
    environ = {k: v for k, v in os.environ.items() if k != "LITELLM_MODE"}
    if operator_mode is not None:
        environ["LITELLM_MODE"] = operator_mode
    fake = _FakeLitellm()
    monkeypatch.setattr(os, "environ", environ)
    monkeypatch.setattr(sys, "meta_path", [fake, *sys.meta_path])
    saved = sys.modules.pop("litellm", None)
    spec = importlib.util.spec_from_file_location("cost_under_test", live_cost.__file__)
    assert spec is not None and spec.loader is not None
    fresh = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(fresh)
        assert fresh.litellm_module() is not None
    finally:
        sys.modules.pop("litellm", None)
        if saved is not None:
            sys.modules["litellm"] = saved

    assert fake.modes == [expected]


@pytest.mark.parametrize("model", ["gpt-6.3-astra", "openai/gpt-6.3-astra"])
@pytest.mark.parametrize(
    ("prompt", "expected"), [(272_000, 2.244), (272_001, 4.388016)]
)
def test_astra_published_context_tier(model: str, prompt: int, expected: float) -> None:
    """The whole prompt pays its context tier, including cached and written tokens."""
    usage = {
        "input_tokens": prompt,
        "output_tokens": 5_000,
        "cached_input_tokens": 20_000,
        "cache_write_input_tokens": 10_000,
    }
    assert live_cost.estimate_live_cost(model, usage) == pytest.approx(expected)
    assert (
        live_cost.estimate_live_cost(model, {**usage, "cache_write_1h_input_tokens": 1})
        is None
    )


@pytest.mark.parametrize(
    "model",
    [
        "gemini/gemini-helium",
        "vertex_ai/gemini-helium",
        "gemini-api://gemini-helium-high",
    ],
)
def test_helium_published_rates(model: str) -> None:
    """Helium prices fresh, cached and output tokens but not cache writes."""
    usage = {
        "input_tokens": 1_000_000,
        "cached_input_tokens": 200_000,
        "output_tokens": 100_000,
    }
    assert live_cost.estimate_live_cost(model, usage) == pytest.approx(1.965)
    assert (
        live_cost.estimate_live_cost(model, {**usage, "cache_write_input_tokens": 1})
        is None
    )


def test_astra_fallback_does_not_override_bundled_or_other_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bundled OpenAI row wins, and unrelated providers cannot borrow its fallback."""
    usage = {"input_tokens": 1000, "output_tokens": 100}
    assert live_cost.estimate_live_cost("other/gpt-6.3-astra", usage) is None
    monkeypatch.setitem(
        live_cost.litellm.model_cost,
        "gpt-6.3-astra",
        {
            "input_cost_per_token": 1e-6,
            "output_cost_per_token": 2e-6,
            "litellm_provider": "openai",
            "mode": "chat",
        },
    )
    assert live_cost._resolve_price(
        live_cost.litellm.model_cost, "openai/gpt-6.3-astra"
    )[:2] == ("gpt-6.3-astra", None)


@pytest.mark.parametrize(
    "model",
    [
        "anthropic.gpt-6.3-astra",
        "anthropic/gpt-6.3-astra",
        "bedrock/gpt-6.3-astra",
        "us.anthropic.gpt-6.3-astra",
        "bedrock/us.anthropic.gpt-6.3-astra",
    ],
)
def test_astra_does_not_borrow_anthropic_or_bedrock_fallback(model: str) -> None:
    """Anthropic and Bedrock identities cannot borrow an OpenAI fallback price."""
    assert (
        live_cost.estimate_live_cost(
            model, {"input_tokens": 1000, "output_tokens": 100}
        )
        is None
    )


@pytest.mark.parametrize(
    "prefix",
    [
        "anthropic.",
        "us.anthropic.",
        "global.anthropic.",
        "anthropic/",
        "bedrock/",
        "bedrock/us.anthropic.",
    ],
)
@pytest.mark.parametrize(
    "qualified",
    ["openai/gpt-6.3-astra", "gemini/gemini-helium", "vertex_ai/gemini-helium"],
)
def test_anthropic_fallback_cannot_borrow_qualified_model_prices(
    prefix: str, qualified: str
) -> None:
    """Anthropic and Bedrock prefixes cannot borrow another provider's price."""
    assert (
        live_cost.estimate_live_cost(
            f"{prefix}{qualified}", {"input_tokens": 1000, "output_tokens": 100}
        )
        is None
    )
