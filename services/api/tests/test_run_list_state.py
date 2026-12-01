"""The record that a build of the stored run rows finished: written in the commit that
leaves no listed run stale, and by the consumer's pass or start."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from run_list_rows_support import _asked, _runs
from run_withheld_test_support import _asked as _waiting

from ge_api.db.tables import RunListRow, RunListState
from ge_api.services import run_list_rows as stored
from ge_api.testing import worker_sessions


async def test_a_build_is_recorded_only_once_no_listed_run_lacks_a_current_row(
    session, users
) -> None:
    """A run with no row, or a row of another shape, keeps the build unrecorded; the
    commit that leaves none records it, and a later run does not take it back."""
    (first, _t), (second, _u) = await _runs(session, 2)
    state = sa.select(RunListState.shape)
    await stored.record_built_shape(session)
    assert await session.scalar(state) is None

    await stored.store_runs(session, [first.job_id])
    await stored.record_built_shape(session)
    assert await session.scalar(state) is None

    await stored.store_runs(session, [second.job_id])
    await session.execute(
        sa.update(RunListRow)
        .where(RunListRow.job_id == second.job_id)
        .values(shape="sha256:older")
    )
    await stored.record_built_shape(session)
    assert await session.scalar(state) is None

    await stored.store_runs(session, [first.job_id, second.job_id])
    await session.execute(sa.update(RunListRow).values(shape=stored.SHAPE))
    await stored.record_built_shape(session)
    assert await session.scalar(state) == stored.SHAPE

    await _runs(session, 1)
    await stored.record_built_shape(session)
    assert await session.scalar(state) == stored.SHAPE


async def test_a_marker_of_an_older_shape_is_replaced_by_the_next_finished_build(
    session, users
) -> None:
    """After a deploy changes `SHAPE` the old marker holds until every row is rebuilt,
    and the build that finishes replaces it."""
    [(job, _trial)] = await _runs(session, 1)
    session.add(RunListState(shape="sha256:older"))
    await session.flush()
    await stored.record_built_shape(session)
    assert await session.scalar(sa.select(RunListState.shape)) == "sha256:older"

    await stored.store_runs(session, [job.job_id])
    await stored.record_built_shape(session)
    assert await session.scalar(sa.select(RunListState.shape)) == stored.SHAPE


async def test_the_consumer_records_the_build_at_a_pass_or_a_start_with_none_stale(
    session, users
) -> None:
    """Worker start asks for the stale rows and records no build while any is asked;
    the pass that answers them records it, and a start that finds none does."""
    await _runs(session, 2)
    factory, state = worker_sessions(session), sa.select(RunListState.shape)
    await _asked(session)

    await stored.ask_for_stale_rows(factory)
    assert len(await _asked(session)) == 2
    assert await session.scalar(state) is None

    await stored.ask_for_stale_rows(factory)
    assert await stored.drain_run_asks(factory) == (True, False)
    assert await session.scalar(state) == stored.SHAPE

    await session.execute(sa.delete(RunListState))
    await stored.ask_for_stale_rows(factory)
    assert await _asked(session) == set()
    assert await session.scalar(state) == stored.SHAPE


async def test_a_build_record_that_failed_is_written_by_the_next_pass_with_no_asks(
    session, users, monkeypatch
) -> None:
    """The record is written after the last batch commits and clears its asks; when
    that write fails, the retry finds no ask and still records the build."""
    await _runs(session, 2)
    factory, state = worker_sessions(session), sa.select(RunListState.shape)
    await _asked(session)
    await stored.ask_for_stale_rows(factory)
    record, attempts = stored.record_built_shape, []

    async def fails_once(db) -> None:
        """Fail the first write of the record, as a lost connection would."""
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("the record's transaction was lost")
        await record(db)

    monkeypatch.setattr(stored, "record_built_shape", fails_once)
    with pytest.raises(RuntimeError):
        await stored.drain_run_asks(factory)
    assert await _waiting(session) == set()
    assert await session.scalar(state) is None

    assert await stored.drain_run_asks(factory) == (False, False)
    assert await session.scalar(state) == stored.SHAPE


async def test_a_start_whose_key_write_fails_commits_none_of_its_asks(
    session, users, monkeypatch
) -> None:
    """Worker start is one commit: when its trial key write fails, the stale runs it
    asked for are not left for the retried start to ask for a second time."""
    await _runs(session, 2)
    factory = worker_sessions(session)
    await _asked(session)

    async def fails(db) -> None:
        """Fail the key write, as a statement the database refuses would."""
        raise RuntimeError("the key write was refused")

    monkeypatch.setattr(stored, "store_trial_keys", fails)
    with pytest.raises(RuntimeError):
        await stored.ask_for_stale_rows(factory)

    assert await _asked(session) == set()
