"""Historical cost recovery only uses explicit retained ATIF measurements."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

from ge_api.cli import build_parser
from ge_api.db.tables import Trial
from ge_core.models.market import CredentialSource
from ge_core.models.trial import CostMeasurementSource

COSTED_ID = UUID("11111111-2222-4333-8444-555555555555")


async def test_cache_write_backfill_command_forwards_its_options(
    monkeypatch, capsys
) -> None:
    """The CLI passes its flags through and prints the report fields."""
    from contextlib import asynccontextmanager

    from ge_api.cli import _main
    from ge_api.services.cost_metrics_backfill import CacheWriteBackfillReport

    seen: dict[str, object] = {}

    @asynccontextmanager
    async def scope():
        """Yield a stand-in session so the command does not open a database."""
        yield object()

    async def fake_backfill(session, *, batch_size, sleep_seconds, dry_run):
        """Record the options the command forwarded."""
        seen["session"] = session
        seen["batch_size"] = batch_size
        seen["sleep_seconds"] = sleep_seconds
        seen["dry_run"] = dry_run
        return CacheWriteBackfillReport(
            scanned=3, would_update=2, updated=0, left_unknown=1
        )

    monkeypatch.setattr("ge_api.cli.session_scope", scope)
    monkeypatch.setattr("ge_api.cli.backfill_cache_write_tokens", fake_backfill)

    code = await _main(
        [
            "backfill-cache-write-tokens",
            "--batch-size",
            "10",
            "--sleep-seconds",
            "0",
            "--dry-run",
        ]
    )
    printed = capsys.readouterr().out

    assert code == 0
    assert seen["batch_size"] == 10
    assert seen["sleep_seconds"] == 0.0
    assert seen["dry_run"] is True
    assert "scanned" in printed and "3" in printed
    assert "would update" in printed and "left unknown" in printed


async def test_cache_write_backfill_command_rejects_bad_pacing(
    monkeypatch,
) -> None:
    """A non-positive batch or a negative sleep returns 2 and does not run."""

    async def fail_backfill(*args, **kwargs):
        """Fail the test if a rejected command reaches the service."""
        raise AssertionError("backfill must not run")

    monkeypatch.setattr("ge_api.cli.backfill_cache_write_tokens", fail_backfill)
    from ge_api.cli import _main

    assert await _main(["backfill-cache-write-tokens", "--batch-size", "0"]) == 2
    assert await _main(["backfill-cache-write-tokens", "--sleep-seconds", "-1"]) == 2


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


async def test_cost_backfill_uses_persisted_team_members_for_regrade_and_distrust(
    tmp_path: Path,
) -> None:
    """Cost backfill follows persisted `TrialTeamMember` rows, not raw payload."""
    from types import SimpleNamespace
    from typing import cast
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.services.cost_metrics_backfill import backfill_cost_metrics

    # 1. Regrade without seat metadata in result.json/payload, with persisted seat.
    regrade_dir = tmp_path / "custom_regrade"
    for seat, cost in (("alpha", 0.12), ("beta", 0.08)):
        p = regrade_dir / "agent" / seat / "trajectory.json"
        p.parent.mkdir(parents=True)
        p.write_text(
            json.dumps(
                {
                    "schema_version": "ATIF-v1.7",
                    "agent": {"name": "codex", "version": "0.1.0", "model_name": "m"},
                    "steps": [],
                    "final_metrics": {
                        "total_prompt_tokens": 100,
                        "total_cached_tokens": 0,
                        "total_completion_tokens": 20,
                        "total_cost_usd": cost,
                    },
                }
            ),
            encoding="utf-8",
        )
    (regrade_dir / "result.json").write_text(
        json.dumps(
            {
                "agent_info": {"name": "custom-swarm", "version": "1.0.0"},
                "agent_result": None,
                "config": {"source_trial": {"path": "jobs/src/t0"}},
            }
        ),
        encoding="utf-8",
    )
    regrade_trial = Trial(
        trial_id=COSTED_ID,
        trial_name="custom_regrade",
        trial_uri=regrade_dir.as_uri(),
        task_name="acme/team",
        agent_name="custom-swarm",
        cost_usd=None,
        cost_measurement_source=None,
        n_input_tokens=None,
        n_cache_tokens=None,
        n_output_tokens=None,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={"config": {"source_trial": {"path": "jobs/src/t0"}}},
    )
    session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[regrade_trial], [COSTED_ID]]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    report = await backfill_cost_metrics(
        cast(AsyncSession, session), agent_name="custom-swarm"
    )
    assert report.updated == 1
    assert regrade_trial.cost_usd == 0.2
    # Team tokens remain as ingest stored them (not overwritten by ATIF metrics).
    assert regrade_trial.n_input_tokens is None

    # 2. Distrusted sidecars: raw payload has seats, 0 persisted TrialTeamMember rows.
    distrust_dir = tmp_path / "custom_distrust"
    dp = distrust_dir / "agent" / "alpha" / "trajectory.json"
    dp.parent.mkdir(parents=True)
    dp.write_text(
        json.dumps(
            {
                "schema_version": "ATIF-v1.7",
                "final_metrics": {"total_cost_usd": 0.5},
            }
        ),
        encoding="utf-8",
    )
    raw_seats = {"agent_result": {"metadata": {"team": {"seats": {"alpha": {}}}}}}
    (distrust_dir / "result.json").write_text(
        json.dumps({"agent_info": {"name": "custom-swarm"}, **raw_seats}),
        encoding="utf-8",
    )
    distrust_trial = Trial(
        trial_id=UUID("22222222-2222-4333-8444-555555555555"),
        trial_name="custom_distrust",
        trial_uri=distrust_dir.as_uri(),
        task_name="acme/team",
        agent_name="custom-swarm",
        cost_usd=None,
        cost_measurement_source=None,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload=raw_seats,
    )
    distrust_session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[distrust_trial], []]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    distrust_report = await backfill_cost_metrics(
        cast(AsyncSession, distrust_session), agent_name="custom-swarm"
    )
    assert distrust_report.updated == 0
    assert distrust_report.skipped_unreadable == 1
    assert distrust_trial.cost_usd is None


async def test_trials_with_team_members_uses_single_any_array_bind_past_32767() -> None:
    """Batch membership queries bind one UUID array even past asyncpg's 32767 limit."""
    from types import SimpleNamespace
    from typing import Any, cast
    from unittest.mock import AsyncMock

    from sqlalchemy.dialects import postgresql
    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.services.trial_artifacts import trials_with_team_members

    many_ids = [UUID(int=i + 1) for i in range(32_768)]
    captured: list[Any] = []

    async def capture_scalars(stmt: Any) -> list[UUID]:
        """Record the compiled SQLAlchemy query and return the first id."""
        captured.append(stmt)
        return [many_ids[0]]

    session = SimpleNamespace(scalars=AsyncMock(side_effect=capture_scalars))
    found = await trials_with_team_members(cast(AsyncSession, session), many_ids)
    assert found == {many_ids[0]}
    assert len(captured) == 1
    compiled = captured[0].compile(dialect=postgresql.dialect())
    assert "ANY (" in str(compiled)
    assert len(compiled.params) == 1
    assert len(next(iter(compiled.params.values()))) == 32_768
