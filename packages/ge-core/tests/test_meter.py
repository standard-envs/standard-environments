"""The pre-flight refusal (SPEC 5.5, 8.7 item 4).

Harbor reports spend afterwards. Refusing beforehand is the only moment we can
still say no, so these are the tests that protect the money.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.config import MeterSettings
from ge_core.models.market import CredentialSource
from ge_core.ports.meter import CostRecord, SpendCeiling, SpendRefused


def test_unlimited_ceiling_allows_anything() -> None:
    """The POC default: metering stubbed, nothing refused."""
    ceiling = SpendCeiling(user_id="u1")
    assert ceiling.check(estimated_usd=10_000.0).allowed


def test_per_job_ceiling_refuses_an_oversized_job() -> None:
    ceiling = SpendCeiling(user_id="u1", max_job_usd=5.0)

    decision = ceiling.check(estimated_usd=7.5)

    assert not decision.allowed
    assert "7.50" in (decision.reason or "")
    assert "5.00" in (decision.reason or "")


def test_per_job_ceiling_allows_at_the_boundary() -> None:
    assert SpendCeiling(user_id="u1", max_job_usd=5.0).check(estimated_usd=5.0).allowed


def test_balance_refuses_once_drawn_down() -> None:
    """Spend already recorded counts against the run about to start."""
    ceiling = SpendCeiling(user_id="u1", balance_usd=20.0)

    assert ceiling.check(estimated_usd=8.0, spent_usd=10.0).allowed
    refused = ceiling.check(estimated_usd=12.0, spent_usd=10.0)

    assert not refused.allowed
    assert refused.remaining_usd == 10.0


async def test_meter_refuses_when_the_account_is_over_budget() -> None:
    meter = NoopCostMeter(
        MeterSettings(default_max_job_usd=50.0, default_balance_usd=25.0)
    )

    await meter.record(
        CostRecord(trial_id=uuid4(), user_id="contributor-1", cost_usd=20.0)
    )

    allowed = await meter.check_ceiling(user_id="contributor-1", estimated_usd=4.0)
    refused = await meter.check_ceiling(user_id="contributor-1", estimated_usd=9.0)

    assert allowed.allowed
    assert not refused.allowed
    assert refused.reason is not None


async def test_meter_refuses_a_job_over_the_per_job_ceiling() -> None:
    meter = NoopCostMeter(MeterSettings(default_max_job_usd=5.0))

    decision = await meter.check_ceiling(user_id="contributor-1", estimated_usd=6.0)

    assert not decision.allowed


async def test_default_meter_allows_everything() -> None:
    """Local development must not need a balance to run a task."""
    decision = await NoopCostMeter().check_ceiling(
        user_id="anyone", estimated_usd=999.0
    )
    assert decision.allowed


async def test_per_user_ceilings_are_independent() -> None:
    meter = NoopCostMeter(MeterSettings(default_balance_usd=10.0))
    meter.set_ceiling(SpendCeiling(user_id="lab-1", balance_usd=1000.0))

    assert (await meter.check_ceiling(user_id="lab-1", estimated_usd=500.0)).allowed
    assert not (
        await meter.check_ceiling(user_id="contributor-1", estimated_usd=500.0)
    ).allowed


async def test_record_is_idempotent_per_trial() -> None:
    """A re-ingested trial must not bill the user twice."""
    meter = NoopCostMeter()
    trial_id = uuid4()

    for _ in range(3):
        await meter.record(
            CostRecord(trial_id=trial_id, user_id="u1", job_id=None, cost_usd=2.5)
        )

    assert await meter.total_spend(user_id="u1") == 2.5


async def test_spend_filters_by_job() -> None:
    meter = NoopCostMeter()
    job_id = uuid4()
    await meter.record(
        CostRecord(trial_id=uuid4(), user_id="u1", job_id=job_id, cost_usd=1.0)
    )
    await meter.record(
        CostRecord(trial_id=uuid4(), user_id="u1", job_id=uuid4(), cost_usd=4.0)
    )

    assert await meter.total_spend(job_id=job_id) == 1.0
    assert await meter.total_spend(user_id="u1") == 5.0


def test_cost_record_uses_harbor_field_names() -> None:
    """D11: extend Harbor's accounting, do not invent a parallel scheme.

    These four names are `JobStats`'s. Renaming one here silently breaks the
    join between our trial rows and Harbor's job stats.
    """
    fields = set(CostRecord.model_fields)
    assert {
        "n_input_tokens",
        "n_cache_tokens",
        "n_output_tokens",
        "cost_usd",
    } <= fields


def test_cost_record_carries_safe_credential_provenance() -> None:
    assert CostRecord(trial_id=uuid4()).credential_source is CredentialSource.UNKNOWN
    record = CostRecord(trial_id=uuid4(), credential_source=CredentialSource.BYO_OAUTH)
    assert record.credential_source is CredentialSource.BYO_OAUTH


def test_spend_refused_carries_the_decision() -> None:
    ceiling = SpendCeiling(user_id="u1", max_job_usd=1.0)
    decision = ceiling.check(estimated_usd=2.0)

    with pytest.raises(SpendRefused) as caught:
        raise SpendRefused(decision)

    assert caught.value.decision is decision
    assert str(caught.value) == decision.reason
