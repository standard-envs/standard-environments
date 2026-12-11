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
