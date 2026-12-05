"""Uncosted trials take the cost their Harbor adapter computes from stored tokens."""

from __future__ import annotations

import builtins
import contextlib
import importlib
import importlib.util
import os
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import httpx
import pytest

from ge_api.cli import build_parser
from ge_api.db.tables import CostAttribution, Trial
from ge_api.services import harbor_pricing_backfill as backfill
from ge_core.harbor.trajectory_metrics import (
    RETAINED_METRICS_KEY,
    summarize_trajectories,
    with_measured_trial_cost,
)
from ge_core.models.market import CredentialSource
from ge_core.models.trial import CostMeasurementSource

COSTED_ID = UUID("0c0c0c0c-1111-4222-8333-444444444444")
JOB_ID = UUID("0b0b0b0b-1111-4222-8333-444444444444")
USER_ID = "00000000-0000-4000-8000-000000000001"
MODEL = "fixture-model"
PUBLISHED_RATES = {
    MODEL: {
        "input_cost_per_token": 0.000001,
        "output_cost_per_token": 0.000002,
        "cache_read_input_token_cost": 0.0000002,
    }
}
# Published rates yield $1.158310 uncached, $3.4436922 cached, and $0.088032 output.
EXPECTED_PUBLISHED_COST = 4.6900342

# Trial 046fe6f2 (gemini-4-argon, agy 1.4.0, 2026-10-17) as ingestion stored it.
ARGON_TOKENS = (18_376_771, 17_218_461, 44_016)
# Trial 9d06a0b3's eight agent logs (prompt, cached, completion): tokens, no cost.
ARGON_TRAJECTORIES = (
    (4_369_476, 4_162_729, 8_121),
    (2_102_199, 1_951_447, 4_975),
    (1_870_707, 1_749_137, 5_534),
    (1_949_104, 1_820_846, 5_309),
    (2_240_441, 2_100_169, 5_490),
    (2_918_473, 2_682_540, 5_730),
    (2_871_200, 2_717_013, 8_619),
    (55_171, 34_580, 238),
)


def _ingested_summary(cost: float | None) -> dict:
    """The usage summary ingestion stores beside the trial: a measured cost covers
    every agent log, and an unpriced one carries the catalog's no-price note."""
    summary = summarize_trajectories(
        [{}] * len(ARGON_TRAJECTORIES),
        [
            {
                "total_prompt_tokens": prompt,
                "total_cached_tokens": cached,
                "total_completion_tokens": completion,
            }
            for prompt, cached, completion in ARGON_TRAJECTORIES
        ],
    )
    if cost is not None:
        return with_measured_trial_cost(summary, cost)
    return {
        **summary,
        "pricing_basis": (
            "No matching frozen or current advertised catalog price for retained usage"
        ),
    }


def _trial(
    trial_id: UUID,
    model: str,
    *,
    cost: float | None = None,
    tokens: tuple[int, int, int] = ARGON_TOKENS,
) -> Trial:
    """An antigravity-cli trial row shaped like ingestion writes it."""
    n_input, n_cache, n_output = tokens
    return Trial(
        trial_id=trial_id,
        trial_name=f"trial-{trial_id.hex[:6]}",
        job_id=JOB_ID,
        task_name="acme/widget",
        agent_name="antigravity-cli",
        model_name=model,
        n_input_tokens=n_input,
        n_cache_tokens=n_cache,
        n_output_tokens=n_output,
        cost_usd=cost,
        cost_measurement_source=(
            CostMeasurementSource.HARBOR_CONTEXT if cost is not None else None
        ),
        credential_source=CredentialSource.UNKNOWN,
        submitted_by=USER_ID,
        harbor_payload={RETAINED_METRICS_KEY: _ingested_summary(cost)},
    )


def _session(trials: list[Trial], stale: list[Trial] | None = None) -> AsyncMock:
    """Return query results for the trial scan and stale-summary repair."""
    session = AsyncMock()
    session.scalars = AsyncMock(side_effect=[trials, stale or []])
    session.get = AsyncMock(return_value=None)
    session.add = Mock()
    return session


async def _persist_payload(_session: object, trial: Trial, values: dict) -> bool:
    """Apply the key patch in memory as the persistence boundary would."""
    trial.harbor_payload.update(values)
    return True


def test_operator_names_the_agent_and_can_preview() -> None:
    """The CLI takes an agent from the registry, a dry-run flag and a limit."""
    args = build_parser().parse_args(
        ["pricing-backfill", "--agent", "antigravity-cli", "--dry-run", "--limit", "3"]
    )
    assert (args.agent, args.dry_run, args.limit) == ("antigravity-cli", True, 3)


def test_live_cost_policy_is_set_before_litellm_is_imported(monkeypatch) -> None:
    """Backfill import sets offline policy before its lazy LiteLLM import."""
    live = importlib.import_module("ge_core.live")
    cost_name = "ge_core.live.cost"
    old_cost = sys.modules.pop(cost_name, None)
    had_cost_attr = "cost" in vars(live)
    old_cost_attr = vars(live).pop("cost", None)
    policy_names = ("LITELLM_MODE", "LITELLM_LOCAL_MODEL_COST_MAP")
    old_policy = {name: os.environ.get(name) for name in policy_names}
    original_import = builtins.__import__
    attempts = []
    module_name = "ge_api.services._sta332_harbor_pricing_backfill"
    source = (
        Path(__file__).parents[1]
        / "src"
        / "ge_api"
        / "services"
        / "harbor_pricing_backfill.py"
    )

    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        """Verify policy before blocking a LiteLLM import."""
        if name == "litellm":
            attempts.append(name)
            assert os.environ.get("LITELLM_MODE") == "PRODUCTION"
            assert os.environ.get("LITELLM_LOCAL_MODEL_COST_MAP") == "true"
            raise ImportError("LiteLLM is replaced by this unit test")
        if name in {
            "harbor.utils.litellm_pricing",
            "harbor.agents.installed.antigravity_cli",
        }:
            with contextlib.suppress(ImportError):
                guarded_import("litellm", globals, locals, (), 0)
            module = types.ModuleType(name)
            module.__dict__["aggregate_cost_usd"] = None
            module.__dict__["PRICING_DECORATIONS"] = ()
            return module
        return original_import(name, globals, locals, fromlist, level)

    try:
        for name in policy_names:
            os.environ.pop(name, None)
        monkeypatch.setattr(builtins, "__import__", guarded_import)
        spec = importlib.util.spec_from_file_location(module_name, source)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        assert os.environ["LITELLM_MODE"] == "PRODUCTION"
        assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "true"
        assert attempts
    finally:
        sys.modules.pop(module_name, None)
        if old_cost is not None:
            sys.modules[cost_name] = old_cost
        else:
            sys.modules.pop(cost_name, None)
        if had_cost_attr:
            live.__dict__["cost"] = old_cost_attr
        else:
            vars(live).pop("cost", None)
        for name, value in old_policy.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def test_runner_price_map_rejects_http_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """A valid JSON body does not make an HTTP error response a price map."""
    url = "https://pricing.example.test/map.json"
    response = httpx.Response(
        503,
        json={MODEL: {"input_cost_per_token": 0.000001}},
        request=httpx.Request("GET", url),
    )
    monkeypatch.setattr(backfill.litellm, "model_cost_map_url", url)
    monkeypatch.setattr(backfill.httpx, "get", lambda *args, **kwargs: response)

    with pytest.raises(httpx.HTTPStatusError):
        backfill.fetch_runner_price_map()


async def test_zero_rate_is_unpriced_for_positive_token_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resolved zero-rate entry must not create a measured zero cost."""
    monkeypatch.setattr(backfill.litellm, "model_cost", {})
    trial = _trial(COSTED_ID, MODEL)
    session = _session([trial])
    monkeypatch.setattr(backfill, "patch_payload", _persist_payload)

    report = await backfill.backfill_harbor_pricing(
        session,
        agent_name="antigravity-cli",
        price_map={MODEL: {"input_cost_per_token": 0.0, "output_cost_per_token": 0.0}},
    )

    assert report.scanned == report.skipped_unpriced == 1
    assert report.updated == report.would_update == 0
    assert trial.cost_usd is None
    assert trial.cost_measurement_source is None


async def test_dry_run_reports_pricing_without_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A preview counts a priced trial without changing its stored values."""
    monkeypatch.setattr(backfill.litellm, "model_cost", {})
    trial = _trial(COSTED_ID, MODEL)
    before = dict(trial.harbor_payload[RETAINED_METRICS_KEY])
    session = _session([trial])
    monkeypatch.setattr(backfill, "patch_payload", _persist_payload)

    report = await backfill.backfill_harbor_pricing(
        session,
        agent_name="antigravity-cli",
        price_map=PUBLISHED_RATES,
        dry_run=True,
    )

    assert report.scanned == report.would_update == 1
    assert report.updated == 0
    assert trial.cost_usd is None
    assert trial.cost_measurement_source is None
    assert trial.harbor_payload[RETAINED_METRICS_KEY] == before
    session.add.assert_not_called()


async def test_summary_repairs_spend_the_limit_before_pricing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repaired retained summary uses one unit of the shared change limit."""
    monkeypatch.setattr(backfill.litellm, "model_cost", {})
    uncosted = _trial(COSTED_ID, MODEL)
    stale = _trial(UUID("1c0c0c0c-1111-4222-8333-444444444444"), MODEL, cost=1.25)
    stale.harbor_payload[RETAINED_METRICS_KEY]["known_cost_usd"] = None
    stale.harbor_payload[RETAINED_METRICS_KEY]["cost_usd_covered_trajectories"] = 0
    session = _session([uncosted], [stale])
    monkeypatch.setattr(backfill, "patch_payload", _persist_payload)

    report = await backfill.backfill_harbor_pricing(
        session,
        agent_name="antigravity-cli",
        price_map=PUBLISHED_RATES,
        limit=1,
    )

    assert report.summaries_repaired == 1
    assert report.scanned == report.would_update == report.updated == 0
    assert stale.harbor_payload[RETAINED_METRICS_KEY]["known_cost_usd"] == 1.25
    assert uncosted.cost_usd is None


async def test_dry_run_leaves_stale_summary_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preview counts stale positive-cost summaries without stamping them."""
    stale = _trial(UUID("2c0c0c0c-1111-4222-8333-444444444444"), MODEL, cost=1.25)
    summary = stale.harbor_payload[RETAINED_METRICS_KEY]
    summary["known_cost_usd"] = None
    summary["cost_usd_covered_trajectories"] = 0
    before = dict(summary)
    session = _session([], [stale])
    monkeypatch.setattr(backfill, "patch_payload", _persist_payload)

    report = await backfill.backfill_harbor_pricing(
        session,
        agent_name="antigravity-cli",
        price_map=PUBLISHED_RATES,
        dry_run=True,
    )

    assert report.summaries_repaired == 1
    assert report.scanned == report.would_update == report.updated == 0
    assert stale.harbor_payload[RETAINED_METRICS_KEY] == before
    session.get.assert_not_awaited()
    session.add.assert_not_called()


async def test_published_rates_stamp_trial_summary_and_attribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Published rates override the bundle and reach each stored cost record."""
    bundled = {
        MODEL: {
            "input_cost_per_token": 0.00001,
            "output_cost_per_token": 0.00002,
            "cache_read_input_token_cost": 0.000005,
        }
    }
    monkeypatch.setattr(backfill.litellm, "model_cost", bundled)
    trial = _trial(COSTED_ID, MODEL)
    session = _session([trial])
    monkeypatch.setattr(backfill, "patch_payload", _persist_payload)

    report = await backfill.backfill_harbor_pricing(
        session,
        agent_name="antigravity-cli",
        price_map=PUBLISHED_RATES,
    )
    assert backfill.litellm.model_cost is bundled
    summary = trial.harbor_payload[RETAINED_METRICS_KEY]
    assert report.updated == 1
    assert trial.cost_usd == pytest.approx(EXPECTED_PUBLISHED_COST)
    assert trial.cost_measurement_source is CostMeasurementSource.HARBOR_CONTEXT
    assert summary["known_cost_usd"] == pytest.approx(EXPECTED_PUBLISHED_COST)
    assert summary["cost_usd_covered_trajectories"] == summary["total_trajectories"]
    assert session.add.call_count == 1
    attribution = session.add.call_args.args[0]
    assert attribution.job_id == JOB_ID
    assert attribution.user_id == USER_ID
    assert attribution.model_name == MODEL
    assert attribution.cost_usd == pytest.approx(EXPECTED_PUBLISHED_COST)
    assert attribution.n_input_tokens == ARGON_TOKENS[0]
    assert attribution.n_cache_tokens == ARGON_TOKENS[1]
    assert attribution.n_output_tokens == ARGON_TOKENS[2]
    assert attribution.cost_measurement_source is CostMeasurementSource.HARBOR_CONTEXT


async def test_published_rates_update_existing_attribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An existing unpriced attribution receives Harbor's measured cost."""
    monkeypatch.setattr(backfill.litellm, "model_cost", {})
    trial = _trial(COSTED_ID, MODEL)
    attribution = CostAttribution(
        trial_id=trial.trial_id,
        job_id=JOB_ID,
        user_id=USER_ID,
        model_name=MODEL,
        n_input_tokens=ARGON_TOKENS[0],
        n_cache_tokens=ARGON_TOKENS[1],
        n_output_tokens=ARGON_TOKENS[2],
        cost_usd=None,
        cost_measurement_source=None,
        credential_source=trial.credential_source,
    )
    session = _session([trial])
    session.get.return_value = attribution
    monkeypatch.setattr(backfill, "patch_payload", _persist_payload)

    report = await backfill.backfill_harbor_pricing(
        session,
        agent_name="antigravity-cli",
        price_map=PUBLISHED_RATES,
    )

    assert report.updated == 1
    assert attribution.cost_usd == pytest.approx(EXPECTED_PUBLISHED_COST)
    assert attribution.cost_measurement_source is CostMeasurementSource.HARBOR_CONTEXT
    session.get.assert_awaited_once_with(CostAttribution, trial.trial_id)
    session.add.assert_not_called()


async def test_pricing_failure_restores_the_original_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The price map is restored by identity even when token pricing raises."""
    bundled = {}
    monkeypatch.setattr(backfill.litellm, "model_cost", bundled)
    monkeypatch.setattr(
        backfill,
        "aggregate_cost_usd",
        Mock(side_effect=ValueError("invalid token rate")),
    )
    session = _session([_trial(COSTED_ID, MODEL)])

    with pytest.raises(ValueError, match="invalid token rate"):
        await backfill.backfill_harbor_pricing(
            session,
            agent_name="antigravity-cli",
            price_map=PUBLISHED_RATES,
        )

    assert backfill.litellm.model_cost is bundled
