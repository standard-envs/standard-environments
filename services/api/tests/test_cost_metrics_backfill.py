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
    from ge_api.db.tables import TrialTeamMember

    regrade_members = [
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="alpha",
            observed_cli="codex",
            lifecycle_status="completed",
            trajectory_path="agent/alpha/trajectory.json",
        ),
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="beta",
            observed_cli="codex",
            lifecycle_status="completed",
            trajectory_path="agent/beta/trajectory.json",
        ),
    ]
    session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[regrade_trial], regrade_members]),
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


def _write_seat_trace(
    trial_dir: Path, seat: str, cost: float, *, step: str | None = None
) -> None:
    """Write one priced seat ATIF trajectory under root or stepped agent dir."""
    base = trial_dir / "steps" / step / "agent" if step else trial_dir / "agent"
    path = base / seat / "trajectory.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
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


def _team_trial(
    trial_id: UUID,
    trial_dir: Path,
    *,
    agent_name: str = "custom-swarm",
    payload: dict[str, object] | None = None,
    cost_usd: float | None = None,
    cost_source: CostMeasurementSource | None = None,
) -> Trial:
    """Build a Trial fixture for offline cost backfill coverage checks."""
    return Trial(
        trial_id=trial_id,
        trial_name=trial_dir.name,
        trial_uri=trial_dir.as_uri(),
        task_name="acme/team",
        agent_name=agent_name,
        cost_usd=cost_usd,
        cost_measurement_source=cost_source,
        n_input_tokens=None,
        n_cache_tokens=None,
        n_output_tokens=None,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload=payload or {},
    )


async def test_cost_backfill_refuses_partial_regrade_missing_persisted_seat(
    tmp_path: Path,
) -> None:
    """Missing persisted beta blocks partial alpha cost on custom and team regrades."""
    from types import SimpleNamespace
    from typing import cast
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.db.tables import TrialTeamMember
    from ge_api.services.cost_metrics_backfill import backfill_cost_metrics
    from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY

    for agent_name in ("custom-swarm", "team-harness"):
        for with_retained in (False, True):
            tdir = tmp_path / f"{agent_name}_{with_retained}"
            _write_seat_trace(tdir, "alpha", 0.25)
            payload: dict[str, object] = {
                "config": {"source_trial": {"path": "jobs/src/t0"}}
            }
            if with_retained:
                payload[RETAINED_METRICS_KEY] = {
                    "total_trajectories": 2,
                    "observed_trajectories": 1,
                    "known_cost_usd": 0.25,
                    "trajectories": [
                        {"name": "alpha", "metrics": {"total_cost_usd": 0.25}}
                    ],
                }
            trial = _team_trial(COSTED_ID, tdir, agent_name=agent_name, payload=payload)
            members = [
                TrialTeamMember(
                    trial_id=COSTED_ID,
                    seat_name="alpha",
                    observed_cli="codex",
                    lifecycle_status="completed",
                    trajectory_path="agent/alpha/trajectory.json",
                ),
                TrialTeamMember(
                    trial_id=COSTED_ID,
                    seat_name="beta",
                    observed_cli="codex",
                    lifecycle_status="completed",
                    trajectory_path=None,
                ),
            ]
            session = SimpleNamespace(
                scalars=AsyncMock(side_effect=[[trial], members]),
                get=AsyncMock(return_value=None),
                add=lambda _row: None,
            )
            report = await backfill_cost_metrics(
                cast(AsyncSession, session), agent_name=agent_name
            )
            assert report.updated == 0
            assert report.skipped_no_cost == 1
            assert trial.cost_usd is None


async def test_cost_backfill_distinguishes_planned_usage_traces_and_raw_exit(
    tmp_path: Path,
) -> None:
    """Planned-only and unstarted exits skip; usage or trace requires disk trace."""
    from types import SimpleNamespace
    from typing import cast
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.db.tables import TrialTeamMember
    from ge_api.services.cost_metrics_backfill import backfill_cost_metrics

    # 1. Planned-only, unassigned, script, and unstarted exits do not block.
    ok_dir = tmp_path / "planned_and_exits"
    _write_seat_trace(ok_dir, "alpha", 0.15)
    hub = ok_dir / "agent" / "hub"
    hub.mkdir(parents=True, exist_ok=True)
    (hub / "lifecycle.json").write_text(
        json.dumps(
            {
                "seats": {
                    "alpha": {"cli": "codex", "exit": 0},
                    "never_started": {"cli": "codex", "exit": "not_started"},
                    "missing_cli": {"cli": "codex", "exit": "not_installed"},
                }
            }
        ),
        encoding="utf-8",
    )
    ok_trial = _team_trial(COSTED_ID, ok_dir)
    ok_members = [
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="alpha",
            observed_cli="codex",
            lifecycle_status="completed",
            trajectory_path="agent/alpha/trajectory.json",
        ),
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="planned_only",
            planned_cli="codex",
            lifecycle_status="unknown",
        ),
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="idle",
            planned_cli="codex",
            lifecycle_status="unassigned",
            assigned=False,
            assignment_count=0,
        ),
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="watch",
            observed_cli="script",
            lifecycle_status="completed",
        ),
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="never_started",
            observed_cli="codex",
            lifecycle_status="unknown",
        ),
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="missing_cli",
            observed_cli="codex",
            lifecycle_status="unknown",
        ),
    ]
    session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[ok_trial], ok_members]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    ok_report = await backfill_cost_metrics(
        cast(AsyncSession, session), agent_name="custom-swarm"
    )
    assert ok_report.updated == 1
    assert ok_trial.cost_usd == 0.15

    # 2. Actual usage on a seat without a disk trace blocks backfill.
    usage_dir = tmp_path / "actual_usage_only"
    _write_seat_trace(usage_dir, "alpha", 0.15)
    usage_trial = _team_trial(COSTED_ID, usage_dir)
    usage_members = [
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="alpha",
            observed_cli="codex",
            lifecycle_status="completed",
            trajectory_path="agent/alpha/trajectory.json",
        ),
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="beta",
            lifecycle_status="unknown",
            n_input_tokens=500,
        ),
    ]
    usage_session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[usage_trial], usage_members]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    usage_report = await backfill_cost_metrics(
        cast(AsyncSession, usage_session), agent_name="custom-swarm"
    )
    assert usage_report.updated == 0
    assert usage_trial.cost_usd is None

    # 3. Persisted trajectory_path on a seat without a disk trace blocks backfill.
    trace_dir = tmp_path / "persisted_trace_missing"
    _write_seat_trace(trace_dir, "alpha", 0.15)
    trace_trial = _team_trial(COSTED_ID, trace_dir)
    trace_members = [
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="alpha",
            observed_cli="codex",
            lifecycle_status="completed",
            trajectory_path="agent/alpha/trajectory.json",
        ),
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="beta",
            lifecycle_status="startup_failed",
            trajectory_path="agent/beta/trajectory.json",
        ),
    ]
    trace_session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[trace_trial], trace_members]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    trace_report = await backfill_cost_metrics(
        cast(AsyncSession, trace_session), agent_name="custom-swarm"
    )
    assert trace_report.updated == 0
    assert trace_trial.cost_usd is None

    # 4. Payload raw exit=not_started skips; mixed step exits still block.
    payload_exit_dir = tmp_path / "payload_exit"
    _write_seat_trace(payload_exit_dir, "alpha", 0.15)
    payload_exit_trial = _team_trial(
        COSTED_ID,
        payload_exit_dir,
        payload={
            "agent_result": {
                "metadata": {"team": {"seats": {"beta": {"exit": "not_started"}}}}
            }
        },
    )
    beta_unknown = [
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="alpha",
            observed_cli="codex",
            lifecycle_status="completed",
        ),
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="beta",
            observed_cli="codex",
            lifecycle_status="unknown",
        ),
    ]
    payload_exit_session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[payload_exit_trial], beta_unknown]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    assert (
        await backfill_cost_metrics(
            cast(AsyncSession, payload_exit_session), agent_name="custom-swarm"
        )
    ).updated == 1
    assert payload_exit_trial.cost_usd == 0.15

    mixed_exit_dir = tmp_path / "mixed_exit"
    _write_seat_trace(mixed_exit_dir, "alpha", 0.15, step="s1")
    for step_name, raw_exit in (("s1", 0), ("s2", "not_started")):
        step_hub = mixed_exit_dir / "steps" / step_name / "agent" / "hub"
        step_hub.mkdir(parents=True, exist_ok=True)
        (step_hub / "lifecycle.json").write_text(
            json.dumps({"seats": {"beta": {"cli": "codex", "exit": raw_exit}}}),
            encoding="utf-8",
        )
    mixed_exit_trial = _team_trial(COSTED_ID, mixed_exit_dir)
    mixed_exit_session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[mixed_exit_trial], beta_unknown]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    assert (
        await backfill_cost_metrics(
            cast(AsyncSession, mixed_exit_session), agent_name="custom-swarm"
        )
    ).updated == 0
    assert mixed_exit_trial.cost_usd is None


async def test_cost_backfill_guards_retained_identities_and_root_fallback(
    tmp_path: Path,
) -> None:
    """Block equal-count swaps, missing repeated step seats, and root fallback."""
    from types import SimpleNamespace
    from typing import cast
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.db.tables import TrialTeamMember
    from ge_api.services.cost_metrics_backfill import backfill_cost_metrics
    from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY

    # 1. Equal count (2) but unrelated seat gamma replaces beta from retained summary.
    swap_dir = tmp_path / "equal_count_swap"
    _write_seat_trace(swap_dir, "alpha", 0.10)
    _write_seat_trace(swap_dir, "gamma", 0.10)
    swap_trial = _team_trial(
        COSTED_ID,
        swap_dir,
        agent_name="team-harness",
        payload={
            RETAINED_METRICS_KEY: {
                "total_trajectories": 2,
                "observed_trajectories": 2,
                "trajectories": [{"name": "alpha"}, {"name": "beta"}],
            }
        },
    )
    swap_session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[swap_trial], []]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    swap_report = await backfill_cost_metrics(
        cast(AsyncSession, swap_session), agent_name="team-harness"
    )
    assert swap_report.updated == 0
    assert swap_trial.cost_usd is None

    # 2. Repeated seat across steps: retained expects s1+s2; disk has s1+s3.
    step_bad = tmp_path / "repeated_seat_wrong_step"
    _write_seat_trace(step_bad, "alpha", 0.10, step="s1")
    _write_seat_trace(step_bad, "alpha", 0.10, step="s3")
    step_retained = {
        RETAINED_METRICS_KEY: {
            "total_trajectories": 2,
            "observed_trajectories": 2,
            "trajectories": [{"name": "s1/alpha"}, {"name": "s2/alpha"}],
        }
    }
    alpha_member = [
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="alpha",
            observed_cli="codex",
            lifecycle_status="completed",
            trajectory_path="steps/s2/agent/alpha/trajectory.json",
        )
    ]
    step_bad_trial = _team_trial(COSTED_ID, step_bad, payload=step_retained)
    step_bad_session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[step_bad_trial], alpha_member]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    assert (
        await backfill_cost_metrics(
            cast(AsyncSession, step_bad_session), agent_name="custom-swarm"
        )
    ).updated == 0
    assert step_bad_trial.cost_usd is None

    # 3. Repeated seat across steps with both s1/alpha and s2/alpha succeeds.
    step_ok = tmp_path / "repeated_seat_ok"
    _write_seat_trace(step_ok, "alpha", 0.10, step="s1")
    _write_seat_trace(step_ok, "alpha", 0.15, step="s2")
    step_ok_trial = _team_trial(COSTED_ID, step_ok, payload=step_retained)
    step_ok_session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[step_ok_trial], alpha_member]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    assert (
        await backfill_cost_metrics(
            cast(AsyncSession, step_ok_session), agent_name="custom-swarm"
        )
    ).updated == 1
    assert step_ok_trial.cost_usd == 0.25

    # 4. Root agent/trajectory.json in dir named "alpha" cannot cover seat "alpha".
    root_dir = tmp_path / "alpha"
    _trajectory(root_dir, {"total_cost_usd": 0.40})
    root_trial = _team_trial(COSTED_ID, root_dir)
    root_members = [
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="alpha",
            observed_cli="codex",
            lifecycle_status="completed",
        )
    ]
    root_session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[root_trial], root_members]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    assert (
        await backfill_cost_metrics(
            cast(AsyncSession, root_session), agent_name="custom-swarm"
        )
    ).updated == 0
    assert root_trial.cost_usd is None


async def test_cost_backfill_recovered_vs_unknown_inventory_and_zero_cost(
    tmp_path: Path,
) -> None:
    """Reject unknown missing inventory, allow recovered, preserve zero semantics."""
    from types import SimpleNamespace
    from typing import cast
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.db.tables import TrialTeamMember
    from ge_api.services.cost_metrics_backfill import backfill_cost_metrics
    from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY

    # 1. Unknown inventory: missing_trajectory_inventory=True, no members or roster.
    unk_dir = tmp_path / "genuinely_unknown"
    _write_seat_trace(unk_dir, "alpha", 0.30)
    unk_trial = _team_trial(
        COSTED_ID,
        unk_dir,
        agent_name="team-harness",
        payload={
            RETAINED_METRICS_KEY: {
                "total_trajectories": 0,
                "observed_trajectories": 0,
                "missing_trajectory_inventory": True,
            }
        },
    )
    unk_session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[unk_trial], []]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    assert (
        await backfill_cost_metrics(
            cast(AsyncSession, unk_session), agent_name="team-harness"
        )
    ).updated == 0
    assert unk_trial.cost_usd is None

    # 2. Recovered: missing_trajectory_inventory=True with persisted alpha+beta.
    rec_dir = tmp_path / "recovered"
    _write_seat_trace(rec_dir, "alpha", 0.12)
    _write_seat_trace(rec_dir, "beta", 0.08)
    rec_trial = _team_trial(
        COSTED_ID,
        rec_dir,
        payload={
            RETAINED_METRICS_KEY: {
                "total_trajectories": 0,
                "observed_trajectories": 0,
                "missing_trajectory_inventory": True,
            }
        },
    )
    rec_members = [
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="alpha",
            observed_cli="codex",
            lifecycle_status="completed",
        ),
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="beta",
            observed_cli="codex",
            lifecycle_status="completed",
        ),
    ]
    rec_session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[rec_trial], rec_members]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    assert (
        await backfill_cost_metrics(
            cast(AsyncSession, rec_session), agent_name="custom-swarm"
        )
    ).updated == 1
    assert rec_trial.cost_usd == 0.2

    # 3. Genuine zero kept; false-zero HARBOR_CONTEXT replaced; higher known blocks.
    zero_dir = tmp_path / "zero_cost"
    _write_seat_trace(zero_dir, "alpha", 0.0)
    _write_seat_trace(zero_dir, "beta", 0.0)
    zero_trial = _team_trial(COSTED_ID, zero_dir)
    zero_session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[zero_trial], rec_members]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    assert (
        await backfill_cost_metrics(
            cast(AsyncSession, zero_session), agent_name="custom-swarm"
        )
    ).updated == 1
    assert zero_trial.cost_usd == 0.0
    assert (
        zero_trial.cost_measurement_source is CostMeasurementSource.ATIF_FINAL_METRICS
    )

    higher_known_trial = _team_trial(
        COSTED_ID,
        zero_dir,
        payload={RETAINED_METRICS_KEY: {"known_cost_usd": 0.5}},
    )
    higher_session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[higher_known_trial], rec_members]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    assert (
        await backfill_cost_metrics(
            cast(AsyncSession, higher_session), agent_name="custom-swarm"
        )
    ).updated == 0
    assert higher_known_trial.cost_usd is None

    false_zero_trial = _team_trial(
        COSTED_ID,
        rec_dir,
        cost_usd=0.0,
        cost_source=CostMeasurementSource.HARBOR_CONTEXT,
    )
    false_zero_session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[false_zero_trial], rec_members]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    assert (
        await backfill_cost_metrics(
            cast(AsyncSession, false_zero_session), agent_name="custom-swarm"
        )
    ).updated == 1
    assert false_zero_trial.cost_usd == 0.2
    assert (
        false_zero_trial.cost_measurement_source
        is CostMeasurementSource.ATIF_FINAL_METRICS
    )


async def test_team_member_inventory_uses_single_any_array_bind_past_32767() -> None:
    """Batch inventory query binds one UUID array even past asyncpg's 32767 limit."""
    from types import SimpleNamespace
    from typing import Any, cast
    from unittest.mock import AsyncMock

    from sqlalchemy.dialects import postgresql
    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.db.tables import TrialTeamMember
    from ge_api.services.trial_artifacts import team_member_inventory

    many_ids = [UUID(int=i + 1) for i in range(32_768)]
    row = TrialTeamMember(
        trial_id=many_ids[0], seat_name="alpha", lifecycle_status="completed"
    )
    captured: list[Any] = []

    async def capture_scalars(stmt: Any) -> list[TrialTeamMember]:
        """Record the compiled SQLAlchemy query and return one persisted seat."""
        captured.append(stmt)
        return [row]

    session = SimpleNamespace(scalars=AsyncMock(side_effect=capture_scalars))
    inv = await team_member_inventory(cast(AsyncSession, session), many_ids)
    assert inv == {many_ids[0]: (row,)}
    assert len(captured) == 1
    compiled = captured[0].compile(dialect=postgresql.dialect())
    assert "ANY (" in str(compiled)
    assert len(compiled.params) == 1
    assert len(next(iter(compiled.params.values()))) == 32_768


async def test_cost_backfill_handles_unhashable_exits_and_tricky_path_names(
    tmp_path: Path,
) -> None:
    """List/dict exits never raise TypeError; path parity holds for agent/steps."""
    from types import SimpleNamespace
    from typing import cast
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.db.tables import TrialTeamMember
    from ge_api.services.cost_metrics_backfill import backfill_cost_metrics
    from ge_api.services.retained_agent_metadata import (
        TeamTraceCoverage,
        collect_retained_agent_metrics,
        collect_team_trace_coverage,
    )
    from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY

    assert "summary" not in TeamTraceCoverage.__slots__

    # 1. List/dict raw exit in payload does not raise TypeError and still blocks.
    for idx, bad_exit in enumerate((["not_started"], {"kind": "not_started"})):
        tdir = tmp_path / f"bad_exit_{idx}"
        _write_seat_trace(tdir, "alpha", 0.20)
        trial = _team_trial(
            COSTED_ID,
            tdir,
            payload={
                "agent_result": {
                    "metadata": {
                        "team": {"seats": {"beta": {"cli": "codex", "exit": bad_exit}}}
                    }
                }
            },
        )
        members = [
            TrialTeamMember(
                trial_id=COSTED_ID,
                seat_name="alpha",
                observed_cli="codex",
                lifecycle_status="completed",
            ),
            TrialTeamMember(
                trial_id=COSTED_ID,
                seat_name="beta",
                observed_cli="codex",
                lifecycle_status="unknown",
            ),
        ]
        session = SimpleNamespace(
            scalars=AsyncMock(side_effect=[[trial], members]),
            get=AsyncMock(return_value=None),
            add=lambda _row: None,
        )
        report = await backfill_cost_metrics(
            cast(AsyncSession, session), agent_name="custom-swarm"
        )
        assert report.updated == 0
        assert trial.cost_usd is None

    # 2. Root-only agent/trajectory.json inside a trial dir named "agent" is refused.
    root_named_agent = tmp_path / "agent"
    _trajectory(root_named_agent, {"total_cost_usd": 0.40})
    cov_root = collect_team_trace_coverage(root_named_agent, team=True)
    assert cov_root is not None
    assert cov_root.all_seat_traces is False
    assert cov_root.priced_seats == frozenset()
    assert cov_root.priced_paths == frozenset()
    assert cov_root.priced_count == 0
    agent_seat_member = [
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="agent",
            observed_cli="codex",
            lifecycle_status="completed",
            trajectory_path="agent/agent/trajectory.json",
        )
    ]
    root_agent_trial = _team_trial(COSTED_ID, root_named_agent)
    root_agent_session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[root_agent_trial], agent_seat_member]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    assert (
        await backfill_cost_metrics(
            cast(AsyncSession, root_agent_session), agent_name="custom-swarm"
        )
    ).updated == 0
    assert root_agent_trial.cost_usd is None

    # 3. Real seat named "agent" passes retention + cost coverage parity.
    real_seat_agent = tmp_path / "seat_named_agent"
    _write_seat_trace(real_seat_agent, "agent", 0.30)
    ret_seat = collect_retained_agent_metrics(real_seat_agent, team=True)
    cov_seat = collect_team_trace_coverage(real_seat_agent, team=True)
    assert ret_seat is not None and ret_seat["trajectories"][0]["name"] == "agent"
    assert cov_seat is not None
    assert cov_seat.all_seat_traces is True
    assert cov_seat.priced_seats == frozenset({"agent"})
    assert cov_seat.priced_origins == frozenset({"agent"})
    assert cov_seat.priced_paths == frozenset({"agent/agent/trajectory.json"})
    seat_agent_trial = _team_trial(
        COSTED_ID,
        real_seat_agent,
        payload={RETAINED_METRICS_KEY: ret_seat},
    )
    seat_agent_session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[seat_agent_trial], agent_seat_member]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    assert (
        await backfill_cost_metrics(
            cast(AsyncSession, seat_agent_session), agent_name="custom-swarm"
        )
    ).updated == 1
    assert seat_agent_trial.cost_usd == 0.30

    # 4. Real step named "agent" passes retention + cost coverage parity.
    step_named_agent = tmp_path / "step_named_agent"
    _write_seat_trace(step_named_agent, "alpha", 0.25, step="agent")
    ret_step = collect_retained_agent_metrics(step_named_agent, team=True)
    cov_step = collect_team_trace_coverage(step_named_agent, team=True)
    assert ret_step is not None and ret_step["trajectories"][0]["name"] == "agent/alpha"
    assert cov_step is not None
    assert cov_step.all_seat_traces is True
    assert cov_step.priced_origins == frozenset({"agent/alpha"})
    assert cov_step.priced_paths == frozenset(
        {"steps/agent/agent/alpha/trajectory.json"}
    )
    step_member = [
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="alpha",
            observed_cli="codex",
            lifecycle_status="completed",
            trajectory_path="steps/agent/agent/alpha/trajectory.json",
        )
    ]
    step_agent_trial = _team_trial(
        COSTED_ID, step_named_agent, payload={RETAINED_METRICS_KEY: ret_step}
    )
    step_agent_session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[step_agent_trial], step_member]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    assert (
        await backfill_cost_metrics(
            cast(AsyncSession, step_agent_session), agent_name="custom-swarm"
        )
    ).updated == 1
    assert step_agent_trial.cost_usd == 0.25

    # 5. Trial directory beneath a parent named "steps" keeps root seat origin/path.
    under_steps = tmp_path / "steps" / "trial_under_steps"
    _write_seat_trace(under_steps, "alpha", 0.18)
    ret_under = collect_retained_agent_metrics(under_steps, team=True)
    cov_under = collect_team_trace_coverage(under_steps, team=True)
    assert ret_under is not None and ret_under["trajectories"][0]["name"] == "alpha"
    assert cov_under is not None
    assert cov_under.all_seat_traces is True
    assert cov_under.priced_origins == frozenset({"alpha"})
    assert cov_under.priced_paths == frozenset({"agent/alpha/trajectory.json"})
    under_member = [
        TrialTeamMember(
            trial_id=COSTED_ID,
            seat_name="alpha",
            observed_cli="codex",
            lifecycle_status="completed",
            trajectory_path="agent/alpha/trajectory.json",
        )
    ]
    under_trial = _team_trial(
        COSTED_ID, under_steps, payload={RETAINED_METRICS_KEY: ret_under}
    )
    under_session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[under_trial], under_member]),
        get=AsyncMock(return_value=None),
        add=lambda _row: None,
    )
    assert (
        await backfill_cost_metrics(
            cast(AsyncSession, under_session), agent_name="custom-swarm"
        )
    ).updated == 1
    assert under_trial.cost_usd == 0.18
