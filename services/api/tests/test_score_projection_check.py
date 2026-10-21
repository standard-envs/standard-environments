"""`ge-ingest score-projection-check` reports drift and gates reader switches."""

import pytest
import sqlalchemy as sa
from harbor_dataset_test_support import session_scope_for
from test_custom_benchmark_rounds_api import _benchmark, _group, _trial
from test_score_projection import _sessions

from ge_api import cli as api_cli
from ge_api.cli import build_parser
from ge_api.db.tables import (
    ScoreRefreshQueue,
    TrialMetricProjection,
    TrialMetricValue,
    TrialOutcome,
)
from ge_api.services.score_projection import project_family
from ge_api.services.trace_metrics import (
    EXTRACTOR_VERSION,
    compact_trajectory,
    source_revision,
)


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


async def test_a_stored_metric_value_that_disagrees_or_is_missing_fails_the_check(
    session, users, monkeypatch, capsys
):
    """Stored metric values are compared with a fresh projection, row by row."""
    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    _job, trial = await _trial(
        session,
        await _group(session, benchmark, tasks),
        task,
        reward=0.5,
        cost=1.0,
        tokens=(10, 2, 3),
    )
    await project_family(session, task.org, task.name)
    await session.execute(sa.delete(ScoreRefreshQueue))
    family = f"{task.org}/{task.name}"
    assert await _run(session, monkeypatch, "--family", family) == 0
    capsys.readouterr()
    await session.execute(
        sa.update(TrialMetricValue)
        .where(
            TrialMetricValue.trial_id == trial.trial_id,
            TrialMetricValue.metric_key == "cost_usd",
        )
        .values(value=9.0)
    )
    await session.execute(
        sa.delete(TrialMetricValue).where(
            TrialMetricValue.trial_id == trial.trial_id,
            TrialMetricValue.metric_key == "input_tokens",
        )
    )
    assert await _run(session, monkeypatch, "--family", family) == 1
    out = capsys.readouterr().out
    assert (
        f"trial_metric_values {trial.trial_id}:cost_usd value: stored=9.0 expected=1.0"
        in out
    )
    assert (
        f"trial_metric_values {trial.trial_id}:input_tokens <row>: "
        "stored=False expected=True" in out
    )


@pytest.mark.parametrize(
    ("tool", "printed"),
    [
        ("mystery_tool", "mystery_tool"),
        ("osc\x1b]52;c;aGk=\x07", "osc\\x1b]52;c;aGk=\\x07"),
    ],
)
async def test_tool_names_without_a_class_row_are_listed_but_do_not_fail(
    session, users, monkeypatch, capsys, tool, printed
):
    """A new harness's tools show up as a data gap, counted by trials; a control
    character in a trace's tool name prints escaped, never raw to the terminal."""
    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    job, trial = await _trial(
        session, await _group(session, benchmark, tasks), task, reward=0.5
    )
    document = compact_trajectory(
        {
            "schema_version": "ATIF-v1.6",
            "agent": {"name": "codex"},
            "steps": [
                {
                    "step_id": i,
                    "source": "agent",
                    "tool_calls": [
                        {
                            "tool_call_id": f"c{i}",
                            "function_name": name,
                            "arguments": {},
                        }
                    ],
                }
                for i, name in enumerate(["apply_patch", tool], start=1)
            ],
        }
    )
    session.add(
        TrialMetricProjection(
            trial_id=trial.trial_id,
            source_revision=source_revision(trial, job),
            extractor_version=EXTRACTOR_VERSION,
            document=document,
        )
    )
    await session.flush()
    await project_family(session, task.org, task.name)
    await session.execute(sa.delete(ScoreRefreshQueue))
    assert await _run(session, monkeypatch, "--family", f"{task.org}/{task.name}") == 0
    out = capsys.readouterr().out
    assert f"unknown_tool harness=codex name={printed} trials=1" in out
    assert "apply_patch" not in out and "\x1b" not in out


async def test_requeue_queues_each_named_family_without_checking(
    session, users, monkeypatch, capsys
):
    """After a TOOL_CLASSES or registry edit, `--requeue` re-projects the families."""
    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    await _trial(session, await _group(session, benchmark, tasks), task, reward=0.5)
    await project_family(session, task.org, task.name)
    await session.execute(sa.delete(ScoreRefreshQueue))
    family = f"{task.org}/{task.name}"
    assert await _run(session, monkeypatch, "--family", family, "--requeue") == 0
    assert "requeued_families 1" in capsys.readouterr().out
    queued = await session.execute(
        sa.select(ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name)
    )
    assert set(queued.all()) == {(task.org, task.name)}


async def test_a_new_projection_version_requeues_every_family_once(session, users):
    """A worker running other projector code re-queues every run family, once."""
    from ge_api.db.tables import ProjectionVersion
    from ge_api.services import score_projection

    benchmark, tasks = await _benchmark(session, 2)
    group = await _group(session, benchmark, tasks)
    for task in tasks:
        await _trial(session, group, task, reward=0.5)
    await session.execute(sa.delete(ScoreRefreshQueue))
    sessions = _sessions(session)

    assert await score_projection.requeue_on_new_projection(sessions) is True
    queued = await session.execute(
        sa.select(ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name)
    )
    assert {tuple(r) for r in queued} >= {(t.org, t.name) for t in tasks}
    stored = await session.scalar(sa.select(ProjectionVersion.version))
    assert stored == score_projection.projection_version()

    await session.execute(sa.delete(ScoreRefreshQueue))
    assert await score_projection.requeue_on_new_projection(sessions) is False
    assert not (await session.execute(sa.select(ScoreRefreshQueue.queue_id))).all()

    await session.execute(sa.update(ProjectionVersion).values(version="older"))
    assert await score_projection.requeue_on_new_projection(sessions) is True


async def test_families_are_queued_before_the_start_up_refresh_finishes(session, users):
    """A new projector queues every family before it waits on the start-up trace
    refresh, so pages say "updating" while that refresh runs instead of showing the
    new columns' defaults as current."""
    import asyncio

    from ge_api.services import score_projection

    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=0.5)
    await session.execute(sa.delete(ScoreRefreshQueue))
    stop = asyncio.Event()
    queued_during_refresh: list[int] = []

    async def refresh() -> None:
        """Stand in for the trace refresh: record the queue, then stop the worker."""
        queued_during_refresh.append(
            await session.scalar(sa.select(sa.func.count(ScoreRefreshQueue.queue_id)))
        )
        stop.set()

    await score_projection.run_score_projection(
        _sessions(session), stop, after=refresh()
    )
    assert queued_during_refresh and queued_during_refresh[0] >= 1


async def test_a_drifted_metric_key_prints_with_control_characters_escaped(
    session, users, monkeypatch, capsys
):
    """A reward dimension named by a task author never reaches the terminal raw."""
    from unittest.mock import AsyncMock

    from ge_api.services import score_projection
    from ge_api.services.score_projection import ProjectionDifference

    drift = ProjectionDifference(
        "trial_metric_values", "t:reward:\x1b]52;c;aGk=\x07", "value", 1.0, 0.5
    )
    monkeypatch.setattr(
        score_projection, "projection_differences", AsyncMock(return_value=([drift], 0))
    )
    monkeypatch.setattr(
        score_projection, "unknown_tool_names", AsyncMock(return_value=[])
    )
    assert await _run(session, monkeypatch) == 1
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "t:reward:\\x1b]52;c;aGk=\\x07 value: stored=1.0 expected=0.5" in out
