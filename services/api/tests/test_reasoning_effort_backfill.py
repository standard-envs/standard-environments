"""Trials ingested before a CLI's default level was read get it from their logs."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import Trial
from ge_api.services import reasoning_effort_backfill as backfill
from ge_api.services.reasoning_effort_backfill import (
    _default_trials,
    logging_harnesses,
    needs_no_log,
    source_levels,
    unlogged_levels,
)
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts

SESSION = "agent/sessions/projects/-app/e85b428f-958b-4f06-8e9d-d535bfea8f92.jsonl"


def _log(tmp_path: Path, trial: Trial, lines: list[dict] | None) -> Path:
    """The trial's run folder on this host, with a session log of *lines* when given."""
    trial_dir = tmp_path / "jobs" / str(trial.job_id) / trial.trial_name
    (trial_dir / "agent").mkdir(parents=True)
    if lines is not None:
        log = trial_dir / SESSION
        log.parent.mkdir(parents=True)
        log.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    return trial_dir


def _resolver(folders: dict[UUID, Path], tmp_path: Path):
    """The folders by trial; a trial with none has no retained files."""

    async def resolve(trial_id: UUID) -> ResolvedTrialArtifacts | None:
        """The trial's artifacts on this host, if it kept any."""
        folder = folders.get(trial_id)
        if folder is None:
            return None
        return ResolvedTrialArtifacts(trial_id, folder, tmp_path, "claude-code")

    return resolve


@pytest.mark.parametrize("harness", ["opencode", "pi", "antigravity-cli"])
def test_a_harness_without_log_fields_is_never_selected(harness) -> None:
    """Only registry rows naming effort log fields are read."""
    assert harness not in logging_harnesses()


@pytest.mark.parametrize(
    ("retained", "harness", "unread"),
    [
        ([], "claude-code", True),
        (None, "pi", True),
        (None, "claude-code", False),
        (["high"], "pi", False),
    ],
)
def test_a_trial_takes_its_routes_level_unread_only_where_no_log_can_name_one(
    retained, harness, unread
) -> None:
    """Logs already read with no level, or a harness writing none: the route answers."""
    assert needs_no_log(retained, harness, logging_harnesses()) is unread


@pytest.mark.parametrize(
    ("source", "route", "levels"),
    [
        (["medium"], "high", {"medium"}),
        ([], "high", {"high"}),
        (None, "high", {"high"}),
        (None, None, set()),
    ],
)
def test_a_regrade_takes_its_sources_logged_levels_before_its_route(
    source: object, route: str | None, levels: set[str]
) -> None:
    """A source trial's logged levels win over the route's stated default."""
    assert unlogged_levels(source, route) == levels


def test_each_step_of_a_trial_keeps_the_level_of_its_own_log(tmp_path: Path) -> None:
    """A step whose log uses a later field counts beside one that uses the first."""
    steps = {
        "one": {
            "type": "api-request",
            "params": {"output_config": {"effort": "high"}},
        },
        "two": {"type": "assistant", "effort": "low"},
    }
    for step, line in steps.items():
        log = tmp_path / "t1" / "steps" / step / SESSION
        log.parent.mkdir(parents=True)
        log.write_text(json.dumps(line) + "\n")
    trial = ResolvedTrialArtifacts(uuid4(), tmp_path / "t1", tmp_path, "claude-code")
    assert backfill.logged_levels(trial, "claude-code") == {"high", "low"}


@pytest.fixture
def seat_effort_choices(monkeypatch: pytest.MonkeyPatch) -> None:
    """Load the agents with observed levels without importing unrelated adapters."""
    from ge_api.services.evaluation_config import accepted_reasoning_efforts

    def levels(harness: str) -> set[str]:
        """Use the real choices for Pi and Codex."""
        return (
            accepted_reasoning_efforts(harness) if harness in {"pi", "codex"} else set()
        )

    monkeypatch.setattr(backfill, "accepted_reasoning_efforts", levels)


@pytest.mark.usefixtures("seat_effort_choices")
def test_seat_selection_skips_unsupported_levels_and_keeps_cli_choices() -> None:
    """An observed CLI takes precedence over the plan when judging an effort."""
    from selected_reads_support import selected_rows

    from ge_api.db.tables import TrialTeamMember

    rows = [
        TrialTeamMember(
            trial_id=uuid4(),
            seat_name=name,
            planned_cli="pi",
            observed_cli=cli,
            observed_reasoning=level,
            lifecycle_status="completed",
        )
        for name, cli, level in (
            ("unknown", "pi", "unsupported"),
            ("default", "pi", "provider_default"),
            ("changed", "codex", "off"),
            ("planned", None, "off"),
            ("observed", "pi", "off"),
            ("common", "codex", "high"),
        )
    ]
    selected = sa.select(TrialTeamMember.seat_name).where(
        backfill._accepted_seat_level(TrialTeamMember.observed_reasoning)
    )
    assert set(selected_rows(selected, rows)) == {
        ("planned",),
        ("observed",),
        ("common",),
    }


def test_a_regrade_with_no_route_default_is_selected_for_its_sources_levels() -> None:
    """With no route default, a regrade whose own logs name no level is still selected
    when its source trial logged one, so the backfill can copy it."""
    where = sa.and_(*_default_trials(["pi"]))
    sql = str(where.compile(dialect=postgresql.dialect()))
    routed = sql.split("model_default_reasoning_effort", 1)[1]
    assert "retry_of_trial_id" in routed


def test_a_job_level_regrades_source_is_its_source_jobs_trial() -> None:
    """A regrade that retries no named trial takes its source agent job's trial."""
    sql = str(source_levels().compile(dialect=postgresql.dialect()))
    assert "source_agent_job_id" in sql


@pytest.mark.asyncio
async def test_a_regrade_reads_its_unbackfilled_sources_logs_before_its_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source not backfilled yet is read, so the regrade stores the source's level
    and not its route's default."""
    regrade, source = uuid4(), uuid4()
    row = SimpleNamespace(
        trial_id=regrade,
        agent_name="claude-code",
        evaluation_config_digest="sha256:x",
        retained=None,
        route="medium",
        source=None,
        source_trial=source,
        source_harness="claude-code",
        seats=None,
    )
    logs = {source: {"high"}, regrade: set()}

    async def read(_resolve, rows, _concurrency):
        """Each row's logged levels."""
        return [logs[r.trial_id] for r in rows]

    stored: list[list[str]] = []

    async def store(_session, _row, levels):
        """Keep what would be stored."""
        stored.append(levels)
        return False

    monkeypatch.setattr(backfill, "_read_page", read)
    monkeypatch.setattr(backfill, "_store", store)
    monkeypatch.setattr(backfill, "_commit_row", AsyncMock())
    session = AsyncMock()
    session.execute.side_effect = [
        MagicMock(all=MagicMock(return_value=[row])),
        MagicMock(all=MagicMock(return_value=[])),
    ]
    session.scalar.return_value = False

    await backfill.backfill_reasoning_efforts(session, AsyncMock())

    assert stored == [["high"]]


@pytest.mark.usefixtures("seat_effort_choices")
@pytest.mark.parametrize("grade", [False, True])
async def test_backfill_includes_observed_seats_beside_retained_logs(
    monkeypatch: pytest.MonkeyPatch,
    grade: bool,
) -> None:
    """A trial with logged effort can still lack its seats' observed levels."""
    row = SimpleNamespace(
        trial_id=uuid4(),
        agent_name="team-harness",
        evaluation_config_digest="sha256:" + "a" * 64,
        retained=["medium"] if grade else ["low"],
        route="medium",
        source=["medium"] if grade else None,
        run_logs=["low"] if grade else None,
        source_trial=uuid4() if grade else None,
        source_harness=None,
        seats=[
            ["codex", "medium", "codex", "high, xhigh"],
            ["claude", "max", None, None],
            ["codex", None, None, None],
        ],
    )
    session = AsyncMock()
    session.execute.side_effect = [
        MagicMock(all=MagicMock(return_value=[row])),
        MagicMock(all=MagicMock(return_value=[])),
    ]
    session.scalar.return_value = False
    written: set[str] = set()

    async def grow(_session, _digest, levels):
        """Collect the levels offered to the digest union."""
        written.update(levels)
        return False

    monkeypatch.setattr(backfill, "record_observed_efforts", grow)
    await backfill.backfill_reasoning_efforts(session, AsyncMock())
    assert written == {"low", "high", "xhigh"}
