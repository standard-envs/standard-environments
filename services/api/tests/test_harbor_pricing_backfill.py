"""Uncosted trials take the cost their Harbor adapter computes from stored tokens."""

from __future__ import annotations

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
from ge_core.models.market import CredentialSource
from ge_core.models.trial import CostMeasurementSource

ARGON_ID = UUID("0a0a0a0a-1111-4222-8333-444444444444")
UNPRICED_ID = UUID("0b0b0b0b-1111-4222-8333-444444444444")
COSTED_ID = UUID("0c0c0c0c-1111-4222-8333-444444444444")
NO_USAGE_ID = UUID("0d0d0d0d-1111-4222-8333-444444444444")
ZERO_RATE_ID = UUID("0e0e0e0e-1111-4222-8333-444444444444")

# Trial 046fe6f2 (gemini-4-argon, agy 1.4.0, 2026-10-17) as ingestion stored it.
ARGON_TOKENS = (18_376_771, 17_218_461, 44_016)
_ARGON_RATES = {
    "input_cost_per_token": 2e-06,
    "output_cost_per_token": 1e-05,
    "cache_read_input_token_cost": 1e-07,
    "mode": "chat",
}
# Argon as LiteLLM's published map lists it (2026-10-17): provider prefixes only.
PUBLISHED_MAP = {
    "gemini/gemini-4-argon": dict(_ARGON_RATES, litellm_provider="gemini"),
    "vertex_ai/gemini-4-argon": dict(_ARGON_RATES, litellm_provider="vertex_ai"),
    # A free preview listed with zero rates, which ingestion records as no cost.
    "free-preview-zz9": {"input_cost_per_token": 0, "output_cost_per_token": 0},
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
        harbor_payload={},
    )


def test_operator_names_the_agent_and_can_preview() -> None:
    """The CLI takes an agent from the registry, a dry-run flag and a limit."""
    args = build_parser().parse_args(
        ["pricing-backfill", "--agent", "antigravity-cli", "--dry-run", "--limit", "3"]
    )
    assert (args.agent, args.dry_run, args.limit) == ("antigravity-cli", True, 3)


async def test_prefixed_only_model_is_priced_and_labelled_harbor_context(
    session, users
) -> None:
    """Argon prices from its prefixed listing; other rows stay untouched."""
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
    assert (await session.get(Trial, UNPRICED_ID)).cost_usd is None
    assert (await session.get(Trial, COSTED_ID)).cost_usd == 5.59
    assert (await session.get(Trial, NO_USAGE_ID)).cost_usd is None
    assert (await session.get(Trial, ZERO_RATE_ID)).cost_usd is None
    assert await session.get(CostAttribution, ZERO_RATE_ID) is None

    again = await backfill_harbor_pricing(
        session, agent_name="antigravity-cli", price_map=PUBLISHED_MAP
    )
    assert (again.scanned, again.updated) == (2, 0)
    assert "gemini/gemini-4-argon" not in litellm.model_cost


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
