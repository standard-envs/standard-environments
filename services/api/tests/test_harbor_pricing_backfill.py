"""Uncosted trials take the cost their Harbor adapter computes from stored tokens."""

from __future__ import annotations

import copy
import os
import subprocess
import sys
from datetime import UTC, datetime
from uuid import UUID

import litellm
import pytest

from ge_api.cli import build_parser
from ge_api.db.tables import CostAttribution, Trial
from ge_api.services.harbor_pricing_backfill import backfill_harbor_pricing
from ge_api.services.leaderboard_usage import aggregate_usage
from ge_core.harbor.trajectory_metrics import (
    RETAINED_METRICS_KEY,
    summarize_trajectories,
    with_measured_trial_cost,
)
from ge_core.models.market import CredentialSource
from ge_core.models.trial import CostMeasurementSource

ARGON_ID = UUID("0a0a0a0a-1111-4222-8333-444444444444")
UNPRICED_ID = UUID("0b0b0b0b-1111-4222-8333-444444444444")
COSTED_ID = UUID("0c0c0c0c-1111-4222-8333-444444444444")
NO_USAGE_ID = UUID("0d0d0d0d-1111-4222-8333-444444444444")
ZERO_RATE_ID = UUID("0e0e0e0e-1111-4222-8333-444444444444")
STALE_ID = UUID("0f0f0f0f-1111-4222-8333-444444444444")
PARTIAL_ID = UUID("0a0b0c0d-1111-4222-8333-444444444444")

# Trial 046fe6f2 (gemini-4-argon, agy 1.4.0, 2026-10-17) as ingestion stored it.
ARGON_TOKENS = (18_376_771, 17_218_461, 44_016)
_ARGON_RATES = {
    "input_cost_per_token": 2e-06,
    "output_cost_per_token": 1e-05,
    "cache_read_input_token_cost": 1e-07,
    "mode": "chat",
}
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
# Argon as LiteLLM's published map lists it (2026-10-17): provider prefixes only.
PUBLISHED_MAP = {
    "gemini/gemini-4-argon": dict(_ARGON_RATES, litellm_provider="gemini"),
    "vertex_ai/gemini-4-argon": dict(_ARGON_RATES, litellm_provider="vertex_ai"),
    # A free preview listed with zero rates, which ingestion records as no cost.
    "free-preview-zz9": {"input_cost_per_token": 0, "output_cost_per_token": 0},
}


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
        harbor_payload={RETAINED_METRICS_KEY: _ingested_summary(cost)},
    )


def _cost_complete(trial: Trial) -> bool:
    """Whether the leaderboard reads `trial`'s cost as known for its whole attempt."""
    usage = aggregate_usage(
        [
            {
                "counted_receipts": [
                    {
                        "receipt_trial_id": trial.trial_id,
                        "retained_metrics": trial.harbor_payload[RETAINED_METRICS_KEY],
                        "source_cost_usd": trial.cost_usd,
                    }
                ]
            }
        ]
    )
    return usage.cost_complete_attempts == 1


def test_operator_names_the_agent_and_can_preview() -> None:
    """The CLI takes an agent from the registry, a dry-run flag and a limit."""
    args = build_parser().parse_args(
        ["pricing-backfill", "--agent", "antigravity-cli", "--dry-run", "--limit", "3"]
    )
    assert (args.agent, args.dry_run, args.limit) == ("antigravity-cli", True, 3)


async def test_prefixed_only_model_is_priced_and_labelled_harbor_context(
    session, users
) -> None:
    """Argon prices from its prefixed listing; other rows stay untouched.
    The bundled LiteLLM map is the same object, with the same entries, afterwards."""
    bundled = litellm.model_cost
    bundled_entries = copy.deepcopy(bundled)
    session.add_all(
        [
            _trial(ARGON_ID, "gemini-4-argon"),
            _trial(UNPRICED_ID, "no-such-model-zz9"),
            _trial(COSTED_ID, "gemini-3.8-flash", cost=5.59),
            # A trial that failed before the agent spent tokens stores zeros, not usage.
            _trial(NO_USAGE_ID, "gemini-4-argon", tokens=(0, 0, 0)),
            _trial(ZERO_RATE_ID, "free-preview-zz9"),
        ]
    )
    await session.commit()

    preview = await backfill_harbor_pricing(
        session, agent_name="antigravity-cli", price_map=PUBLISHED_MAP, dry_run=True
    )
    assert (preview.scanned, preview.would_update, preview.skipped_unpriced) == (
        3,
        1,
        2,
    )
    assert (await session.get(Trial, ARGON_ID)).cost_usd is None

    applied = await backfill_harbor_pricing(
        session, agent_name="antigravity-cli", price_map=PUBLISHED_MAP
    )
    await session.commit()
    assert applied.updated == 1

    n_input, n_cache, n_output = ARGON_TOKENS
    expected = (n_input - n_cache) * 2e-06 + n_cache * 1e-07 + n_output * 1e-05
    argon = await session.get(Trial, ARGON_ID)
    assert argon.cost_usd == pytest.approx(expected)
    assert argon.cost_measurement_source is CostMeasurementSource.HARBOR_CONTEXT
    attribution = await session.get(CostAttribution, ARGON_ID)
    assert attribution.cost_usd == pytest.approx(expected)
    assert attribution.cost_measurement_source is CostMeasurementSource.HARBOR_CONTEXT
    summary = argon.harbor_payload[RETAINED_METRICS_KEY]
    assert summary["known_cost_usd"] == pytest.approx(expected)
    assert summary["cost_usd_covered_trajectories"] == 8
    assert summary["pricing_basis"] is None
    assert _cost_complete(argon)
    assert (await session.get(Trial, UNPRICED_ID)).cost_usd is None
    assert (await session.get(Trial, COSTED_ID)).cost_usd == 5.59
    assert (await session.get(Trial, NO_USAGE_ID)).cost_usd is None
    assert (await session.get(Trial, ZERO_RATE_ID)).cost_usd is None
    assert await session.get(CostAttribution, ZERO_RATE_ID) is None

    again = await backfill_harbor_pricing(
        session, agent_name="antigravity-cli", price_map=PUBLISHED_MAP
    )
    assert (again.scanned, again.updated) == (2, 0)
    # Argon is already in the bundled map (litellm 1.109.0, #2479), so its
    # absence does not show that the swap was restored. Identity misses an
    # in-place write; the copied entries catch that write. Review 2026-11-21.
    assert litellm.model_cost is bundled
    assert litellm.model_cost == bundled_entries


async def test_a_pricing_error_restores_the_bundled_map(
    session, users, monkeypatch
) -> None:
    """A pricing error still puts the bundled LiteLLM map back, unchanged."""
    bundled = litellm.model_cost
    bundled_entries = copy.deepcopy(bundled)
    session.add(_trial(ARGON_ID, "gemini-4-argon"))
    await session.commit()

    def explode(*_args: object, **_kwargs: object) -> None:
        """Stand in for a pricing failure after the map was swapped."""
        raise RuntimeError("pricing failed")

    monkeypatch.setattr(
        "ge_api.services.harbor_pricing_backfill.aggregate_cost_usd", explode
    )
    with pytest.raises(RuntimeError, match="pricing failed"):
        await backfill_harbor_pricing(
            session, agent_name="antigravity-cli", price_map=PUBLISHED_MAP
        )
    assert litellm.model_cost is bundled
    assert litellm.model_cost == bundled_entries


async def test_a_trial_priced_before_its_summary_was_kept_in_step_is_repaired(
    session, users
) -> None:
    """A rerun stamps a backfilled cost into a summary that still says unpriced; the
    preview counts it, writes nothing, and trials ingest costed are left alone."""
    stale = _trial(STALE_ID, "gemini-4-argon")
    stale.cost_usd = 4.4786261
    stale.cost_measurement_source = CostMeasurementSource.HARBOR_CONTEXT
    # Some agent logs carried a cost at ingest, so the summary's known cost is partial.
    partial = _trial(PARTIAL_ID, "gemini-4-argon")
    partial.cost_usd = 4.4786261
    partial.cost_measurement_source = CostMeasurementSource.HARBOR_CONTEXT
    partial.harbor_payload = {
        RETAINED_METRICS_KEY: {
            **partial.harbor_payload[RETAINED_METRICS_KEY],
            "known_cost_usd": 1.25,
            "cost_usd_covered_trajectories": 3,
        }
    }
    session.add_all([stale, partial, _trial(COSTED_ID, "gemini-3.8-flash", cost=5.59)])
    await session.commit()
    assert not _cost_complete(stale)
    assert not _cost_complete(partial)

    preview = await backfill_harbor_pricing(
        session, agent_name="antigravity-cli", price_map=PUBLISHED_MAP, dry_run=True
    )
    assert (preview.would_update, preview.summaries_repaired) == (0, 2)
    stale = await session.get(Trial, STALE_ID)
    assert stale.harbor_payload[RETAINED_METRICS_KEY]["known_cost_usd"] is None

    applied = await backfill_harbor_pricing(
        session, agent_name="antigravity-cli", price_map=PUBLISHED_MAP
    )
    await session.commit()
    assert (applied.updated, applied.summaries_repaired) == (0, 2)
    for trial in (stale, partial):
        await session.refresh(trial)
        assert trial.cost_usd == 4.4786261
        assert trial.harbor_payload[RETAINED_METRICS_KEY]["known_cost_usd"] == 4.4786261
        assert _cost_complete(trial)

    again = await backfill_harbor_pricing(
        session, agent_name="antigravity-cli", price_map=PUBLISHED_MAP
    )
    assert again.summaries_repaired == 0


async def test_limit_caps_repairs_and_pricing_together(session, users) -> None:
    """`--limit` bounds every trial a run changes: repairs first, then pricing."""
    trials = []
    for index, trial_id in enumerate((STALE_ID, PARTIAL_ID)):
        trial = _trial(trial_id, "gemini-4-argon")
        trial.cost_usd = 4.4786261
        trial.cost_measurement_source = CostMeasurementSource.HARBOR_CONTEXT
        trial.ingested_at = datetime(2026, 10, 17, index, tzinfo=UTC)
        trials.append(trial)
    session.add_all([*trials, _trial(ARGON_ID, "gemini-4-argon")])
    await session.commit()

    first = await backfill_harbor_pricing(
        session, agent_name="antigravity-cli", price_map=PUBLISHED_MAP, limit=1
    )
    await session.commit()
    assert (first.summaries_repaired, first.updated) == (1, 0)
    assert _cost_complete(await session.get(Trial, STALE_ID))
    assert not _cost_complete(await session.get(Trial, PARTIAL_ID))
    assert (await session.get(Trial, ARGON_ID)).cost_usd is None

    rest = await backfill_harbor_pricing(
        session, agent_name="antigravity-cli", price_map=PUBLISHED_MAP, limit=2
    )
    assert (rest.summaries_repaired, rest.updated) == (1, 1)


async def test_limit_counts_priced_trials_not_unpriceable_ones(session, users) -> None:
    """An older unpriceable trial must not fill `--limit` and hide a priceable one."""
    older = _trial(UNPRICED_ID, "no-such-model-zz9")
    older.ingested_at = datetime(2026, 8, 1, tzinfo=UTC)
    newer = _trial(ARGON_ID, "gemini-4-argon")
    newer.ingested_at = datetime(2026, 10, 17, tzinfo=UTC)
    session.add_all([older, newer])
    await session.commit()

    report = await backfill_harbor_pricing(
        session, agent_name="antigravity-cli", price_map=PUBLISHED_MAP, limit=1
    )
    await session.commit()

    assert report.updated == 1
    assert (await session.get(Trial, ARGON_ID)).cost_usd is not None


async def test_limit_stops_inspecting_once_reached(session, users) -> None:
    """With two priceable trials and `--limit 1`, only one is inspected and priced."""
    first = _trial(ARGON_ID, "gemini-4-argon")
    first.ingested_at = datetime(2026, 10, 16, tzinfo=UTC)
    second = _trial(ZERO_RATE_ID, "gemini-4-argon")
    second.ingested_at = datetime(2026, 10, 17, tzinfo=UTC)
    session.add_all([first, second])
    await session.commit()

    report = await backfill_harbor_pricing(
        session, agent_name="antigravity-cli", price_map=PUBLISHED_MAP, limit=1
    )

    assert (report.scanned, report.updated) == (1, 1)
    assert (await session.get(Trial, ZERO_RATE_ID)).cost_usd is None


def test_import_applies_litellm_policy_before_litellm_loads() -> None:
    """Importing the backfill sets LiteLLM's no-dotenv, offline-map policy first."""
    probe = (
        "import ge_api.services.harbor_pricing_backfill, os; e = os.environ; "
        "print(e.get('LITELLM_MODE'), e.get('LITELLM_LOCAL_MODEL_COST_MAP'))"
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("LITELLM_MODE", "LITELLM_LOCAL_MODEL_COST_MAP")
    }
    out = subprocess.run(
        [sys.executable, "-c", probe],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.split() == ["PRODUCTION", "true"]
