"""The dispatcher wake a transaction asks for fires on its outermost commit."""

import asyncio

import pytest

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget
from ge_api.db import session as db_session
from ge_api.db.session import wake_dispatcher_on_commit
from ge_api.db.tables import Analysis
from ge_api.db.tables.task_qa import TaskQaSession


@pytest.fixture
def wakes(monkeypatch) -> list[bool]:
    """Each dispatcher pass the session's commits ask for."""
    passes: list[bool] = []

    async def wake() -> None:
        """Record the dispatcher pass the commit asks for."""
        passes.append(True)

    monkeypatch.setattr(db_session, "_waker", wake)
    return passes


async def test_a_wake_asked_in_a_released_savepoint_waits_for_the_outer_commit(
    session, wakes
) -> None:
    """Releasing a savepoint is not a commit: a pass before it would miss the change."""
    await session.begin()
    async with session.begin_nested():
        wake_dispatcher_on_commit(session.sync_session)
    await asyncio.sleep(0)

    assert wakes == []
    await session.commit()
    await asyncio.sleep(0)
    assert wakes == [True]


async def test_a_rolled_back_sibling_savepoint_keeps_the_outer_wake(
    session, wakes
) -> None:
    """A later savepoint that rolls back drops its own work, not an earlier ask."""
    await session.begin()
    async with session.begin_nested():
        wake_dispatcher_on_commit(session.sync_session)
    sibling = await session.begin_nested()
    await sibling.rollback()
    await session.commit()
    await asyncio.sleep(0)

    assert wakes == [True]


def _analysis() -> Analysis:
    """A queued run-analysis launch, as `plugin_runs.py` inserts it."""
    return Analysis(
        target_kind=AnalysisTarget.JOBS,
        producer="run-analysis@0.3.0",
        submitted_by="dev-contributor",
        status=AnalysisStatus.QUEUED,
        agent="codex",
    )


def _qa_session() -> TaskQaSession:
    """A queued Task QA conversation, as `task_qa.py` inserts it."""
    return TaskQaSession(
        owner_id="dev-contributor", plugin="task-qa", plugin_version="1", model="m"
    )


@pytest.mark.parametrize(
    "make", [_analysis, _qa_session], ids=["plugin run", "task qa"]
)
async def test_a_new_queued_row_the_dispatcher_starts_wakes_it_on_commit(
    session, users, wakes, make
) -> None:
    """Both kinds waited for the 30 s pass; their commit now asks for one."""
    session.add(make())
    await session.commit()
    await asyncio.sleep(0)

    assert wakes == [True]


@pytest.mark.parametrize(
    "make", [_analysis, _qa_session], ids=["plugin run", "task qa"]
)
async def test_a_status_change_wakes_the_dispatcher_and_another_column_does_not(
    session, users, wakes, make
) -> None:
    """A cancel or relaunch moves `status`; editing the model is no work for it."""
    row = make()
    session.add(row)
    await session.commit()
    await asyncio.sleep(0)
    wakes.clear()

    row.model = "other-model"
    await session.commit()
    await asyncio.sleep(0)
    assert wakes == []

    row.status = AnalysisStatus.CANCELLED
    await session.commit()
    await asyncio.sleep(0)
    assert wakes == [True]


async def test_a_rolled_back_new_row_wakes_nothing(session, users, wakes) -> None:
    """The row never existed, so a pass for it would find nothing."""
    session.add(_analysis())
    await session.flush()
    await session.rollback()
    await asyncio.sleep(0)

    assert wakes == []
