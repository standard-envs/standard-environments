"""`ge-ingest score-projection-check` reports drift and gates reader switches."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import _benchmark, _group, _trial
from harbor_dataset_test_support import session_scope_for
from sqlalchemy.ext.asyncio import AsyncSession
from test_score_projection import _commit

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


async def test_requeue_reprojects_each_named_family(
    session, users, monkeypatch, capsys
):
    """After a TOOL_CLASSES or registry edit, `--requeue` queues each family in its own
    transaction, whose commit re-projects it and repairs the stored rows."""
    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    _job, trial = await _trial(
        session, await _group(session, benchmark, tasks), task, reward=0.5
    )
    await project_family(session, task.org, task.name)
    await session.execute(sa.delete(ScoreRefreshQueue))
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id == trial.trial_id)
        .values(score_reward=0.1)
    )
    family = f"{task.org}/{task.name}"
    assert await _run(session, monkeypatch, "--family", family, "--requeue") == 0
    assert "requeued_families 1" in capsys.readouterr().out
    queued = await session.execute(
        sa.select(ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name)
    )
    assert set(queued.all()) == {(task.org, task.name)}
    await _commit(session)
    assert not (await session.execute(sa.select(ScoreRefreshQueue.queue_id))).all()
    stored = await session.scalar(
        sa.select(TrialOutcome.score_reward)
        .where(TrialOutcome.trial_id == trial.trial_id)
        .execution_options(populate_existing=True)
    )
    assert stored == 0.5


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
    monkeypatch.setattr(
        score_projection, "harbor_run_families", AsyncMock(return_value=[("o", "n")])
    )
    assert await _run(session, monkeypatch) == 1
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "t:reward:\\x1b]52;c;aGk=\\x07 value: stored=1.0 expected=0.5" in out


async def test_each_family_is_compared_in_its_own_transaction(
    session, users, monkeypatch
):
    """A long check holds one family's read at a time, so a migration's DDL waits on
    one family rather than the whole run (2026-11-15: a 30-minute check)."""
    from ge_api.services import score_projection

    benchmark, tasks = await _benchmark(session, 2)
    group = await _group(session, benchmark, tasks)
    for task in tasks:
        await _trial(session, group, task, reward=0.5)
        await project_family(session, task.org, task.name)
    await session.execute(sa.delete(ScoreRefreshQueue))
    scopes: list[list[tuple[str, str]]] = []
    inner = session_scope_for(session)

    @asynccontextmanager
    async def counted() -> AsyncIterator[AsyncSession]:
        """Open the test session's scope, noting which families it compares."""
        scopes.append([])
        async with inner() as scoped:
            yield scoped

    compare = score_projection.projection_differences

    async def noted(scoped, families=None):
        """Note the families compared in the scope that is open now."""
        scopes[-1].extend(families or [])
        return await compare(scoped, families)

    monkeypatch.setattr(score_projection, "projection_differences", noted)
    monkeypatch.setattr(api_cli, "session_scope", counted)
    names = sorted((task.org, task.name) for task in tasks)
    argv = [arg for org, name in names for arg in ("--family", f"{org}/{name}")]
    args = build_parser().parse_args(["score-projection-check", *argv])

    assert await api_cli._run_score_projection_check(args) == 0
    assert [scope for scope in scopes if scope] == [[family] for family in names]
