"""Historical cost recovery only uses explicit retained ATIF measurements."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

from ge_api.cli import build_parser
from ge_api.db.tables import CostAttribution, Trial
from ge_api.services.cost_metrics_backfill import backfill_cost_metrics
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.models.market import CredentialSource
from ge_core.models.trial import CostMeasurementSource

COSTED_ID = UUID("11111111-2222-4333-8444-555555555555")
NO_COST_ID = UUID("66666666-7777-4888-8999-000000000000")
PRESERVED_TOKENS_ID = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")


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






def _write_summary(key: str, written: int) -> dict[str, object]:
    """One retained trajectory carrying the sealed write total *key* names."""
    return {
        "total_trajectories": 1,
        "trajectories": [
            {"name": "agent", "metrics": {"extra": {key: written}}},
        ],
    }


def _silent_summary() -> dict[str, object]:
    """A retained trajectory that reports tokens but no cache-write total."""
    return {
        "total_trajectories": 1,
        "trajectories": [{"name": "agent", "metrics": {"total_prompt_tokens": 10}}],
    }


def _cost_trial(
    trial_id: UUID,
    tmp_path: Path,
    *,
    summary: dict[str, object] | None,
    n_input: int = 5000,
    n_cache: int = 1000,
) -> Trial:
    """A trial whose retained summary is what ingestion stores, when it has one."""
    trial = _trial(trial_id, tmp_path / trial_id.hex)
    trial.n_input_tokens = n_input
    trial.n_cache_tokens = n_cache
    trial.n_output_tokens = 20
    if summary is not None:
        trial.harbor_payload = {RETAINED_METRICS_KEY: summary}
    return trial


def _attribution(trial: Trial, *, writes: int | None = None) -> CostAttribution:
    """A cost row for *trial*; *writes* is None when the column is still unknown."""
    return CostAttribution(
        trial_id=trial.trial_id,
        n_input_tokens=trial.n_input_tokens,
        n_cache_tokens=trial.n_cache_tokens,
        n_output_tokens=trial.n_output_tokens,
        n_cache_write_tokens=writes,
        credential_source=CredentialSource.UNKNOWN,
    )


SYNC_ID = UUID("12121212-3434-4545-8678-909090909090")
NULL_CODEX_ID = UUID("00000000-0000-4000-8000-000000000001")
NULL_CLAUDE_ID = UUID("00000000-0000-4000-8000-000000000002")
PRESERVED_WRITES_ID = UUID("00000000-0000-4000-8000-000000000003")
SILENT_ID = UUID("00000000-0000-4000-8000-000000000004")
NO_SUMMARY_ID = UUID("00000000-0000-4000-8000-000000000005")
OVER_ID = UUID("00000000-0000-4000-8000-000000000006")


















