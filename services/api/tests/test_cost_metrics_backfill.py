"""Historical cost recovery only uses explicit retained ATIF measurements."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

from ge_api.cli import build_parser
from ge_api.db.tables import CostAttribution, Trial
from ge_api.services.cost_metrics_backfill import backfill_cost_metrics
from ge_core.models.market import CredentialSource
from ge_core.models.trial import CostMeasurementSource

COSTED_ID = UUID("11111111-2222-4333-8444-555555555555")
NO_COST_ID = UUID("66666666-7777-4888-8999-000000000000")
PRESERVED_TOKENS_ID = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")


def test_operator_must_name_the_agent_and_can_preview() -> None:
    args = build_parser().parse_args(
        ["cost-backfill", "--agent", "antigravity-cli", "--dry-run", "--limit", "2"]
    )
    assert args.agent == "antigravity-cli"
    assert args.dry_run is True
    assert args.limit == 2


def _trajectory(trial_dir: Path, metrics: dict[str, object]) -> None:
    agent_dir = trial_dir / "agent"
    agent_dir.mkdir(parents=True)
    agent_dir.joinpath("trajectory.json").write_text(
        json.dumps({"schema_version": "ATIF-v1.7", "final_metrics": metrics}),
        encoding="utf-8",
    )


def _trial(trial_id: UUID, trial_dir: Path) -> Trial:
    return Trial(
        trial_id=trial_id,
        trial_name=trial_dir.name,
        trial_uri=trial_dir.as_uri(),
        task_name="acme/widget",
        agent_name="antigravity-cli",
        cost_usd=0.0,
        cost_measurement_source=CostMeasurementSource.HARBOR_CONTEXT,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )


async def test_backfill_is_selective_dry_runnable_and_idempotent(
    session, users, tmp_path
) -> None:
    costed_dir = tmp_path / "costed"
    no_cost_dir = tmp_path / "no-cost"
    _trajectory(
        costed_dir,
        {
            "total_cost_usd": 0.73,
            "total_prompt_tokens": 120,
            "total_cached_tokens": 40,
            "total_completion_tokens": 30,
        },
    )
    _trajectory(no_cost_dir, {"total_prompt_tokens": 999})
    session.add_all([_trial(COSTED_ID, costed_dir), _trial(NO_COST_ID, no_cost_dir)])
    await session.commit()

    preview = await backfill_cost_metrics(
        session, agent_name="antigravity-cli", dry_run=True
    )
    assert preview.would_update == 1
    assert preview.skipped_no_cost == 1
    assert (await session.get(Trial, COSTED_ID)).cost_usd == 0.0

    applied = await backfill_cost_metrics(session, agent_name="antigravity-cli")
    await session.commit()
    assert applied.updated == 1
    assert applied.skipped_no_cost == 1

    costed = await session.get(Trial, COSTED_ID)
    assert costed.cost_usd == 0.73
    assert costed.cost_measurement_source is CostMeasurementSource.ATIF_FINAL_METRICS
    assert (costed.n_input_tokens, costed.n_cache_tokens, costed.n_output_tokens) == (
        120,
        40,
        30,
    )
    attribution = await session.get(CostAttribution, COSTED_ID)
    assert attribution.cost_usd == 0.73
    assert (
        attribution.cost_measurement_source is CostMeasurementSource.ATIF_FINAL_METRICS
    )

    no_cost = await session.get(Trial, NO_COST_ID)
    assert no_cost.cost_usd == 0.0
    assert no_cost.cost_measurement_source is CostMeasurementSource.HARBOR_CONTEXT
    assert no_cost.n_input_tokens is None
    assert await session.get(CostAttribution, NO_COST_ID) is None

    repeated = await backfill_cost_metrics(session, agent_name="antigravity-cli")
    assert repeated.updated == 0
    assert repeated.already_current == 1
    assert repeated.skipped_no_cost == 1


async def test_backfill_preserves_harbor_tokens_missing_from_atif(
    session, users, tmp_path
) -> None:
    trial_dir = tmp_path / "preserved-tokens"
    _trajectory(
        trial_dir,
        {
            "total_cost_usd": 0.42,
            "total_completion_tokens": 9,
        },
    )
    trial = _trial(PRESERVED_TOKENS_ID, trial_dir)
    trial.n_input_tokens = 321
    trial.n_cache_tokens = 44
    session.add(trial)
    await session.commit()

    report = await backfill_cost_metrics(session, agent_name="antigravity-cli")
    await session.commit()

    assert report.updated == 1
    updated = await session.get(Trial, PRESERVED_TOKENS_ID)
    assert (
        updated.n_input_tokens,
        updated.n_cache_tokens,
        updated.n_output_tokens,
    ) == (321, 44, 9)
    attribution = await session.get(CostAttribution, PRESERVED_TOKENS_ID)
    assert (
        attribution.n_input_tokens,
        attribution.n_cache_tokens,
        attribution.n_output_tokens,
    ) == (321, 44, 9)
