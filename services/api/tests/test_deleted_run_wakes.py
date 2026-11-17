"""A benchmark delete that cascades away a live Task QA session tells its workflow once
the delete has committed, and a signal Temporal turns away is sent again."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
import sqlalchemy as sa
import test_custom_benchmark_delete_api as benchmarks
from test_custom_benchmark_delete_api import no_files as no_files

from ge_api.db import background
from ge_api.db import session as db_session
from ge_api.db.tables import CustomBenchmark
from ge_api.db.tables.task_qa import TaskQaSession

OWNER = benchmarks.OWNER
EXECUTION = "projects/p/locations/us-east1/jobs/ge-plugin-run/executions/run-1"


@pytest.fixture
def woken(monkeypatch) -> list[str]:
    """Each workflow id the process's commits signal."""
    ids: list[str] = []

    async def waker(workflow_id: str) -> None:
        """Record the workflow the commit tells."""
        ids.append(workflow_id)

    monkeypatch.setattr(db_session, "_run_waker", waker)
    return ids


def _chat(
    benchmark: CustomBenchmark,
    *,
    status: str,
    generation: int,
    execution: str | None = EXECUTION,
) -> TaskQaSession:
    """A Task QA session of *benchmark*, with its execution as the worker leaves one."""
    return TaskQaSession(
        owner_id=OWNER,
        benchmark_id=benchmark.benchmark_id,
        plugin_version="0.1.0",
        agent="codex",
        model="gpt-6-luna",
        status=status,
        generation=generation,
        execution=execution,
        context={},
    )


async def _stored(session, chat: TaskQaSession):
    """The session's id as the database holds it, or None once it is gone."""
    return await benchmarks._column(
        session, TaskQaSession.session_id, TaskQaSession.session_id == chat.session_id
    )


async def _delete(client, benchmark: CustomBenchmark):
    """Preview the delete, then confirm it with the previewed token."""
    preview = await benchmarks._preview(client, benchmark)
    assert preview.status_code == 200, preview.text
    return await benchmarks._confirm(client, benchmark, preview.json()["preview_token"])


async def test_deleting_a_benchmark_wakes_its_sessions_after_the_commit(
    client, session, users, woken
) -> None:
    """The cascade removes sessions no code deletes one by one, so the delete names
    each, idle ones too, whose workflow may not have read the idle status yet."""
    benchmark, _, _ = await benchmarks._seeded(session)
    live = _chat(benchmark, status="running", generation=2)
    idle = _chat(benchmark, status="idle", generation=1)
    session.add_all([live, idle])
    await session.commit()

    preview = await benchmarks._preview(client, benchmark)
    assert woken == []
    done = await benchmarks._confirm(client, benchmark, preview.json()["preview_token"])
    await asyncio.sleep(0)

    assert done.status_code == 200, done.text
    assert await _stored(session, live) is None
    assert sorted(woken) == sorted(
        [f"task-qa/{live.session_id}/2", f"task-qa/{idle.session_id}/1"]
    )


async def test_a_session_still_launching_is_told_when_its_benchmark_is_deleted(
    client, session, users, woken
) -> None:
    """A starting session has no `execution` yet, and its open workflow still has to
    learn the row is gone."""
    benchmark, _, _ = await benchmarks._seeded(session)
    launching = _chat(benchmark, status="starting", generation=1, execution=None)
    session.add(launching)
    await session.commit()

    done = await _delete(client, benchmark)
    await asyncio.sleep(0)

    assert done.status_code == 200, done.text
    assert woken == [f"task-qa/{launching.session_id}/1"]


async def test_a_benchmark_kept_for_a_run_still_going_keeps_its_sessions(
    client, session, users, woken
) -> None:
    """A delete that archives the benchmark removes no session, so none is told."""
    benchmark, _, _ = await benchmarks._seeded(session, running=True)
    live = _chat(benchmark, status="running", generation=1)
    session.add(live)
    await session.commit()

    done = await _delete(client, benchmark)
    await asyncio.sleep(0)

    assert done.json()["outcome"] == "archived"
    assert await _stored(session, live) is not None
    assert woken == []


async def test_a_rolled_back_delete_wakes_nothing(session, users, woken) -> None:
    """The ask belongs to the transaction: a rollback drops it, and the next commit of
    the same session sends nothing."""
    await session.execute(sa.text("SELECT 1"))
    db_session.wake_runs_on_commit(session.sync_session, ["task-qa/never/1"])
    await session.rollback()
    await session.execute(sa.text("SELECT 1"))
    await session.commit()
    await asyncio.sleep(0)

    assert woken == []


async def test_a_signal_that_fails_is_sent_again(session, users, monkeypatch) -> None:
    """A signal Temporal refuses is sent again by the process that committed the
    delete, on a doubling wait."""
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.0)
    sent: list[str] = []

    async def refuses_once(workflow_id: str) -> None:
        """Fail the first signal, as an unreachable Temporal does."""
        sent.append(workflow_id)
        if len(sent) == 1:
            raise ConnectionError("temporal down")

    monkeypatch.setattr(db_session, "_run_waker", refuses_once)
    workflow_id = f"task-qa/{uuid4()}/1"
    db_session.wake_runs_on_commit(session.sync_session, [workflow_id])
    await session.commit()
    # The first drain ends the failed signal, which starts the retry the second ends.
    await background.drain_beside()
    await background.drain_beside()

    assert sent == [workflow_id, workflow_id]
