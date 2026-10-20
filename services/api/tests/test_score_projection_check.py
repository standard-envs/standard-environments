"""`ge-ingest score-projection-check` reports drift and gates reader switches."""

import sqlalchemy as sa
from harbor_dataset_test_support import session_scope_for
from test_custom_benchmark_rounds_api import _benchmark, _group, _trial

from ge_api import cli as api_cli
from ge_api.cli import build_parser
from ge_api.db.tables import ScoreRefreshQueue, TrialOutcome
from ge_api.services.score_projection import project_family


async def _run(session, monkeypatch, *argv: str) -> int:
    """Run the command against the test session."""
    monkeypatch.setattr(api_cli, "session_scope", session_scope_for(session))
    args = build_parser().parse_args(["score-projection-check", *argv])
    return await api_cli._run_score_projection_check(args)


async def test_clean_projection_exits_zero_and_drift_exits_one(
    session, users, monkeypatch, capsys
):
    """A stored value that disagrees with its source rows fails the check."""
    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    _job, trial = await _trial(
        session, await _group(session, benchmark, tasks), task, reward=0.5
    )
    await project_family(session, task.org, task.name)
    await session.execute(sa.delete(ScoreRefreshQueue))
    family = f"{task.org}/{task.name}"
    assert await _run(session, monkeypatch, "--family", family) == 0
    assert "differences 0 skipped_queued_families 0" in capsys.readouterr().out
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id == trial.trial_id)
        .values(eligible=False)
    )
    assert await _run(session, monkeypatch, "--family", family) == 1
    out = capsys.readouterr().out
    assert (
        f"trial_outcomes {trial.trial_id} eligible: stored=False expected=True" in out
    )


async def test_malformed_family_is_a_usage_error(session, monkeypatch, capsys):
    """A family must name both its org and its name."""
    assert await _run(session, monkeypatch, "--family", "no-slash") == 2
    assert "ORG/NAME" in capsys.readouterr().err


async def test_a_queued_family_fails_the_check(session, users, monkeypatch, capsys):
    """A family still waiting in the queue was not checked, so the gate fails."""
    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    await _trial(session, await _group(session, benchmark, tasks), task, reward=0.5)
    await project_family(session, task.org, task.name)
    assert await _run(session, monkeypatch, "--family", f"{task.org}/{task.name}") == 1
    assert "skipped_queued_families 1" in capsys.readouterr().out


async def test_an_unknown_family_is_a_usage_error(session, users, monkeypatch, capsys):
    """A typoed family names no task, so the check refuses instead of passing."""
    assert await _run(session, monkeypatch, "--family", "nobody/no-such-task") == 2
    assert "nobody/no-such-task" in capsys.readouterr().err
