from __future__ import annotations

import math
import sys

import pytest

import ge_core.live.cost as live_cost


def test_missing_token_breakdown_does_not_fabricate_zero() -> None:
    assert live_cost.estimate_live_cost("gpt-5-mini", {"total_tokens": 42}) is None


def test_pricing_catalog_failure_is_fail_closed(monkeypatch) -> None:
    class BrokenCatalog:
        def get(self, _model: str):
            raise RuntimeError("pricing catalog unavailable")

    monkeypatch.setattr(live_cost.litellm, "model_cost", BrokenCatalog())

    assert (
        live_cost.estimate_live_cost(
            "gpt-5-mini",
            {"input_tokens": 10, "output_tokens": 2},
        )
        is None
    )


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


def test_unknown_model_is_unpriced() -> None:
    assert (
        live_cost.estimate_live_cost(
            "provider/model-that-is-not-priced",
            {"input_tokens": 10, "output_tokens": 2},
        )
        is None
    )


def test_importing_the_worker_does_not_load_a_dotenv_into_the_process() -> None:
    """litellm in DEV mode runs load_dotenv() at import, and from a worktree the
    file it finds is the parent checkout's .env — which flipped every later
    Settings() to GCS and leaked a real API key into the suite's environment.
    Config is the only reader of .env; the import may add only litellm's own knobs and
    the GRPC_VERBOSITY default ge_core.grpc_logging sets on purpose (#585)."""
    import subprocess
    import sys

    probe = (
        "import os\n"
        "pre = set(os.environ)\n"
        "import ge_worker.service\n"
        "added = set(os.environ) - pre\n"
        "own = ('LITELLM', 'TIKTOKEN')\n"
        "bad = [k for k in added if not k.startswith(own) and k != 'GRPC_VERBOSITY']\n"
        "print('\\n'.join(sorted(bad)))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "", (
        f"importing ge_worker.service injected env vars: {result.stdout.split()}"
    )
