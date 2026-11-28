"""A definition holds one unfinished run: a start re-drives it or names it in a 409."""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_dataset_pipelines_api import _finish_run
from test_dataset_pipelines_start_cancel_api import (
    ScriptedClient,
    _admitted_definition_id,
    _closed,
    _lost,
    _worker_starts,
)

from ge_api.db.tables import DatasetPipelineDefinition, DatasetPipelineRun
from ge_api.services.dataset_pipelines import (
    PipelineCancellationDispatchFailed,
    PipelineRunActive,
    PipelineWorkflowDispatchFailed,
    PipelineWorkflowRefused,
    request_cancel,
    start_run,
)
from ge_api.testing import seed_dev_users


async def _runs(session: AsyncSession) -> set[UUID]:
    """Every run's id."""
    return set(await session.scalars(sa.select(DatasetPipelineRun.run_id)))


async def _queued_run_with_no_code(session: AsyncSession, admin: str) -> UUID:
    """The run two unanswered starts leave: queued, unstarted, unfinished, no code."""
    definition_id = await _admitted_definition_id(session)
    with pytest.raises(PipelineWorkflowDispatchFailed) as failed:
        await start_run(
            session,
            ScriptedClient(starts=[_lost(), _lost()]),
            definition_id=definition_id,
            requested_by=admin,
        )
    assert failed.value.run_id is not None
    return failed.value.run_id


async def test_a_started_run_blocks_the_next_start_and_is_named(session, users) -> None:
    """A second start while the first run is under way inserts nothing, sends no
    start, and names the run that holds the definition."""
    definition_id = await _admitted_definition_id(session)
    first = await start_run(
        session,
        ScriptedClient(starts=[None]),
        definition_id=definition_id,
        requested_by=users["admin"],
    )
    await _worker_starts(session, first.run_id)
    client = ScriptedClient()

    with pytest.raises(PipelineRunActive) as active:
        await start_run(
            session, client, definition_id=definition_id, requested_by=users["admin"]
        )

    assert active.value.run_id == first.run_id
    assert client.calls == []
    assert await _runs(session) == {first.run_id}


async def test_a_finished_run_leaves_the_definition_free(session, users) -> None:
    """Once the run has finished, the next start inserts and starts its own run."""
    definition_id = await _admitted_definition_id(session)
    first = await start_run(
        session,
        ScriptedClient(starts=[None]),
        definition_id=definition_id,
        requested_by=users["admin"],
    )
    await _finish_run(session, first.run_id, status="failed")

    second = await start_run(
        session,
        ScriptedClient(starts=[None]),
        definition_id=definition_id,
        requested_by=users["admin"],
    )

    assert second.run_id != first.run_id
    assert await _runs(session) == {first.run_id, second.run_id}


async def test_a_retry_re_drives_the_queued_run_with_no_code(session, users) -> None:
    """A start finding the same unstarted run queued sends that run's own start and
    returns it, so the run two unanswered starts left is resolved by a retry."""
    run_id = await _queued_run_with_no_code(session, users["admin"])
    started: list[UUID] = []

    async def record(started_run: UUID) -> None:
        """Note which run the start was sent for."""
        started.append(started_run)

    run = await start_run(
        session,
        ScriptedClient(starts=[None], on_start=record),
        definition_id=(await session.get(DatasetPipelineRun, run_id)).definition_id,
        requested_by=users["admin"],
    )

    assert run.run_id == run_id
    assert started == [run_id]
    assert await _runs(session) == {run_id}
    await session.refresh(run)
    assert (run.status, run.finished_at, run.error_code) == ("queued", None, None)


async def test_an_unstarted_run_asked_for_differently_is_named(session, users) -> None:
    """A queued run is re-driven only by the same request: a different force_add
    gets the 409 with that run's id and no start."""
    run_id = await _queued_run_with_no_code(session, users["admin"])
    client = ScriptedClient()

    with pytest.raises(PipelineRunActive) as active:
        await start_run(
            session,
            client,
            definition_id=(await session.get(DatasetPipelineRun, run_id)).definition_id,
            requested_by=users["admin"],
            force_add=True,
        )

    assert active.value.run_id == run_id
    assert client.calls == []


async def test_an_unstarted_run_of_an_older_conversion_is_named(session, users) -> None:
    """A queued run whose conversion identity no longer matches the definition is
    not re-driven with the new definition: the start gets the 409."""
    run_id = await _queued_run_with_no_code(session, users["admin"])
    definition_id = (await session.get(DatasetPipelineRun, run_id)).definition_id
    definition = await session.get(DatasetPipelineDefinition, definition_id)
    definition.source_revision = "b" * 40
    await session.commit()
    client = ScriptedClient()

    with pytest.raises(PipelineRunActive) as active:
        await start_run(
            session, client, definition_id=definition_id, requested_by=users["admin"]
        )

    assert active.value.run_id == run_id
    assert client.calls == []


async def test_an_unstarted_run_being_cancelled_is_named(session, users) -> None:
    """A run whose cancel is recorded is left to that cancel, never started again."""
    run_id = await _queued_run_with_no_code(session, users["admin"])
    await session.execute(
        sa.update(DatasetPipelineRun)
        .where(DatasetPipelineRun.run_id == run_id)
        .values(status="cancel_requested")
    )
    await session.commit()
    client = ScriptedClient()

    with pytest.raises(PipelineRunActive) as active:
        await start_run(
            session,
            client,
            definition_id=(await session.get(DatasetPipelineRun, run_id)).definition_id,
            requested_by=users["admin"],
        )

    assert active.value.run_id == run_id
    assert client.calls == []


async def test_another_requesters_retry_is_named(session, users) -> None:
    """A queued run is re-driven only for its own requester, whose spending rights
    the worker checks; anyone else gets the 409 and no start."""
    run_id = await _queued_run_with_no_code(session, users["admin"])
    client = ScriptedClient()

    with pytest.raises(PipelineRunActive) as active:
        await start_run(
            session,
            client,
            definition_id=(await session.get(DatasetPipelineRun, run_id)).definition_id,
            requested_by=users["dev"],
        )

    assert active.value.run_id == run_id
    assert client.calls == []


async def test_a_refused_re_drive_leaves_the_run_queued(session, users) -> None:
    """An earlier start may have landed, so a refusal of the re-drive writes nothing:
    the run stays queued with no code and the caller gets the dispatch failure."""
    run_id = await _queued_run_with_no_code(session, users["admin"])
    client = ScriptedClient(starts=[PipelineWorkflowRefused("permission denied")])

    with pytest.raises(PipelineWorkflowDispatchFailed) as failed:
        await start_run(
            session,
            client,
            definition_id=(await session.get(DatasetPipelineRun, run_id)).definition_id,
            requested_by=users["admin"],
        )

    run = await session.get(DatasetPipelineRun, run_id)
    await session.refresh(run)
    assert failed.value.run_id == run_id
    assert client.calls == ["start"]
    assert (run.status, run.error_code, run.finished_at) == ("queued", None, None)


async def test_a_re_drive_finding_its_execution_closed_names_the_run(
    session, users
) -> None:
    """A closed execution that left the row unfinished will never run it: the retry
    gets the 409 naming it, which a cancel then finishes, not an accepted start."""
    run_id = await _queued_run_with_no_code(session, users["admin"])

    with pytest.raises(PipelineRunActive) as active:
        await start_run(
            session,
            ScriptedClient(starts=[_closed()]),
            definition_id=(await session.get(DatasetPipelineRun, run_id)).definition_id,
            requested_by=users["admin"],
        )

    assert active.value.run_id == run_id


async def test_a_re_drive_closed_after_its_worker_finished_returns_the_run(
    session, users
) -> None:
    """A run its worker finished while the re-drive asked Temporal is returned as it
    finished, not named in a 409 it no longer holds."""
    run_id = await _queued_run_with_no_code(session, users["admin"])

    async def worker_finishes(started_run: UUID) -> None:
        """The worker's finishing write lands while the start is in flight."""
        await _finish_run(
            session,
            started_run,
            status="succeeded",
            stage="complete",
            started_at=sa.func.now(),
        )

    run = await start_run(
        session,
        ScriptedClient(starts=[_closed()], on_start=worker_finishes),
        definition_id=(await session.get(DatasetPipelineRun, run_id)).definition_id,
        requested_by=users["admin"],
    )

    assert run.run_id == run_id
    assert (run.status, run.stage) == ("succeeded", "complete")
    assert run.finished_at is not None


async def test_a_re_drive_answered_under_another_id_cancels_it_and_writes_nothing(
    session, users
) -> None:
    """A re-drive whose start reports another workflow cancels that stray and leaves
    the run queued, since an earlier start under the run's id may have landed."""
    run_id = await _queued_run_with_no_code(session, users["admin"])

    class Stray(ScriptedClient):
        """Answers the start under a workflow id that is not the run's."""

        async def start(self, *, run_id, definition_id, definition) -> str:
            """Report a start under a stray id."""
            await super().start(
                run_id=run_id, definition_id=definition_id, definition=definition
            )
            return "dataset-publish-stray"

    client = Stray(starts=[None], cancels=[None])

    with pytest.raises(PipelineWorkflowDispatchFailed):
        await start_run(
            session,
            client,
            definition_id=(await session.get(DatasetPipelineRun, run_id)).definition_id,
            requested_by=users["admin"],
        )

    run = await session.get(DatasetPipelineRun, run_id)
    await session.refresh(run)
    assert client.calls == ["start", "cancel"]
    assert (run.status, run.error_code, run.finished_at) == ("queued", None, None)


async def test_a_re_drive_whose_cancel_of_the_stray_fails_still_names_the_run(
    session, users
) -> None:
    """A stray whose cancel fails leaves the run's dispatch failure, with its id, as the
    answer, and the run stays queued."""
    run_id = await _queued_run_with_no_code(session, users["admin"])

    class Stray(ScriptedClient):
        """Answers the start under a workflow id that is not the run's."""

        async def start(self, *, run_id, definition_id, definition) -> str:
            """Report a start under a stray id."""
            await super().start(
                run_id=run_id, definition_id=definition_id, definition=definition
            )
            return "dataset-publish-stray"

    client = Stray(starts=[None], cancels=[_lost()])

    with pytest.raises(PipelineWorkflowDispatchFailed) as failed:
        await start_run(
            session,
            client,
            definition_id=(await session.get(DatasetPipelineRun, run_id)).definition_id,
            requested_by=users["admin"],
        )

    run = await session.get(DatasetPipelineRun, run_id)
    await session.refresh(run)
    assert failed.value.run_id == run_id
    assert client.calls == ["start", "cancel"]
    assert (run.status, run.error_code, run.finished_at) == ("queued", None, None)


async def test_a_re_drive_the_worker_starts_while_it_fails_returns_the_run(
    session, users
) -> None:
    """A re-drive whose reply is lost after the worker started the run returns the run,
    with no dispatch error, as the first start does."""
    run_id = await _queued_run_with_no_code(session, users["admin"])

    async def worker_starts(started_run: UUID) -> None:
        """The worker's first stage write lands while the start is in flight."""
        await _worker_starts(session, started_run)

    run = await start_run(
        session,
        ScriptedClient(starts=[_lost()], on_start=worker_starts),
        definition_id=(await session.get(DatasetPipelineRun, run_id)).definition_id,
        requested_by=users["admin"],
    )

    await session.refresh(run)
    assert run.run_id == run_id
    assert (run.status, run.stage, run.finished_at) == ("running", "prepare", None)


async def test_no_transaction_is_open_while_a_re_drive_asks_temporal(
    session, users
) -> None:
    """The re-drive's start runs with no database transaction open."""
    run_id = await _queued_run_with_no_code(session, users["admin"])
    client = ScriptedClient(starts=[None], session=session)

    await start_run(
        session,
        client,
        definition_id=(await session.get(DatasetPipelineRun, run_id)).definition_id,
        requested_by=users["admin"],
    )

    assert client.open_at_call == [False]


def _insert_reached(engine) -> asyncio.Event:
    """An event set when a run insert reaches the database to wait on an open one."""
    inserting = asyncio.Event()

    def reached(conn, cursor, statement, parameters, context, many) -> None:
        """Mark the insert."""
        del conn, cursor, parameters, context, many
        if statement.startswith("INSERT INTO dataset_pipeline_runs"):
            inserting.set()

    sa.event.listen(engine.sync_engine, "before_cursor_execute", reached)
    return inserting


async def test_a_start_racing_an_uncommitted_run_is_named(isolated_engine) -> None:
    """A start whose insert meets another session's uncommitted run waits for it,
    inserts nothing, and names that run."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup:
        await seed_dev_users(setup)
        definition_id = await _admitted_definition_id(setup)
        await setup.commit()
    async with factory() as holder, factory() as racer:
        holder_run = uuid4()
        holder.add(
            DatasetPipelineRun(
                run_id=holder_run,
                definition_id=definition_id,
                workflow_id=f"dataset-publish-{holder_run}",
                requested_by="dev-admin",
                conversion_identity="sha256:" + "a" * 64,
                status="running",
                stage="prepare",
                started_at=sa.func.now(),
            )
        )
        await holder.flush()
        inserting = _insert_reached(isolated_engine)
        racing = asyncio.create_task(
            start_run(
                racer,
                ScriptedClient(),
                definition_id=definition_id,
                requested_by="dev-admin",
            )
        )
        await inserting.wait()
        await holder.commit()

        with pytest.raises(PipelineRunActive) as active:
            await racing

        assert active.value.run_id == holder_run
        assert await _runs(racer) == {holder_run}


async def test_a_start_racing_an_uncommitted_queued_run_re_drives_it(
    isolated_engine,
) -> None:
    """A start whose insert waits on another start's uncommitted queued run, asked for
    the same way, inserts nothing and re-drives that run once it commits."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup:
        await seed_dev_users(setup)
        definition_id = await _admitted_definition_id(setup)
        earlier = await start_run(
            setup,
            ScriptedClient(starts=[None]),
            definition_id=definition_id,
            requested_by="dev-admin",
        )
        await _finish_run(setup, earlier.run_id, status="failed")
    async with factory() as holder, factory() as racer:
        holder_run = uuid4()
        holder.add(
            DatasetPipelineRun(
                run_id=holder_run,
                definition_id=definition_id,
                workflow_id=f"dataset-publish-{holder_run}",
                requested_by="dev-admin",
                force_add=False,
                conversion_identity=earlier.conversion_identity,
                status="queued",
                stage="queued",
            )
        )
        await holder.flush()
        inserting = _insert_reached(isolated_engine)
        client = ScriptedClient(starts=[None])
        racing = asyncio.create_task(
            start_run(
                racer, client, definition_id=definition_id, requested_by="dev-admin"
            )
        )
        await inserting.wait()
        await holder.commit()

        run = await racing

        assert run.run_id == holder_run
        assert client.calls == ["start"]
        assert await _runs(racer) == {earlier.run_id, holder_run}


async def test_a_run_finishing_between_the_conflict_and_its_read_is_named_once(
    isolated_engine,
) -> None:
    """A start whose insert conflicts with a run that finishes before the conflict is
    read names that run, and the next start inserts its own."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup:
        await seed_dev_users(setup)
        definition_id = await _admitted_definition_id(setup)
        holder = await start_run(
            setup,
            ScriptedClient(starts=[None]),
            definition_id=definition_id,
            requested_by="dev-admin",
        )
        await _worker_starts(setup, holder.run_id)
    finisher = sa.create_engine(
        isolated_engine.url.set(drivername="postgresql+psycopg"),
        poolclass=sa.pool.NullPool,
    )
    finished: list[UUID] = []

    def finish_after_conflict(conn, cursor, statement, parameters, context, many):
        """Commit the holder's finish once the racing insert has conflicted."""
        del conn, parameters, context, many
        conflicted = statement.startswith("INSERT INTO dataset_pipeline_runs")
        if conflicted and cursor.rowcount == 0 and not finished:
            with finisher.begin() as connection:
                connection.execute(
                    sa.text(
                        "UPDATE dataset_pipeline_runs SET status = 'succeeded',"
                        " stage = 'complete', finished_at = now() WHERE run_id = :run"
                    ),
                    {"run": holder.run_id},
                )
            finished.append(holder.run_id)

    sa.event.listen(
        isolated_engine.sync_engine, "after_cursor_execute", finish_after_conflict
    )
    try:
        async with factory() as racer:
            with pytest.raises(PipelineRunActive) as active:
                await start_run(
                    racer,
                    ScriptedClient(),
                    definition_id=definition_id,
                    requested_by="dev-admin",
                )
            second = await start_run(
                racer,
                ScriptedClient(starts=[None]),
                definition_id=definition_id,
                requested_by="dev-admin",
            )

            assert finished == [holder.run_id]
            assert active.value.run_id == holder.run_id
            assert second.run_id != holder.run_id
            assert await _runs(racer) == {holder.run_id, second.run_id}
    finally:
        sa.event.remove(
            isolated_engine.sync_engine, "after_cursor_execute", finish_after_conflict
        )
        finisher.dispose()


async def test_the_route_answers_409_with_the_unfinished_runs_id(
    api_app, session, users
) -> None:
    """The start route turns the refusal into 409 `pipeline_run_active` with the id."""
    definition_id = await _admitted_definition_id(session)
    first = await start_run(
        session,
        ScriptedClient(starts=[None]),
        definition_id=definition_id,
        requested_by=users["admin"],
    )
    await _worker_starts(session, first.run_id)
    api_app.state.dataset_workflow_client = ScriptedClient()
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        response = await client.post(
            f"/dataset-pipelines/{definition_id}/runs",
            headers={"X-Dev-User": users["admin"]},
        )

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "pipeline_run_active",
        "run_id": str(first.run_id),
    }


async def _started_run_id(session: AsyncSession, admin: str) -> UUID:
    """A run its worker has started, which holds its definition."""
    run = await start_run(
        session,
        ScriptedClient(starts=[None]),
        definition_id=await _admitted_definition_id(session),
        requested_by=admin,
    )
    await _worker_starts(session, run.run_id)
    return run.run_id


async def _row(session: AsyncSession, run_id: UUID) -> DatasetPipelineRun:
    """The run as stored now."""
    run = await session.get(DatasetPipelineRun, run_id)
    assert run is not None
    await session.refresh(run)
    return run


async def test_a_cancel_finding_its_execution_cancelled_finishes_the_run(
    session, users
) -> None:
    """An execution that closed cancelled with the row unfinished writes nothing more:
    the cancel finishes the run `cancelled`, and the next start inserts its own run."""
    run_id = await _started_run_id(session, users["admin"])
    client = ScriptedClient(cancels=[None], closes=["canceled"])

    await request_cancel(session, client, run_id=run_id)

    run = await _row(session, run_id)
    assert client.calls == ["cancel", "closed_status"]
    assert (run.status, run.stage, run.error_code) == ("cancelled", "complete", None)
    assert run.finished_at is not None
    following = await start_run(
        session,
        ScriptedClient(starts=[None]),
        definition_id=run.definition_id,
        requested_by=users["admin"],
    )
    assert following.run_id != run_id


@pytest.mark.parametrize("closed", ["failed", "terminated", "timed_out", "completed"])
async def test_a_cancel_finding_its_execution_closed_otherwise_fails_the_run(
    session, users, closed
) -> None:
    """Any other close is recorded as it happened: the run fails with a code naming the
    close status, never a blanket `cancelled`."""
    run_id = await _started_run_id(session, users["admin"])

    await request_cancel(
        session, ScriptedClient(cancels=[None], closes=[closed]), run_id=run_id
    )

    run = await _row(session, run_id)
    assert (run.status, run.error_code) == ("failed", f"workflow_{closed}")
    assert run.finished_at is not None


async def test_a_cancel_of_a_running_execution_leaves_the_run_to_its_worker(
    session, users
) -> None:
    """While the execution runs, its worker finishes the row, not the cancel."""
    run_id = await _started_run_id(session, users["admin"])
    client = ScriptedClient(cancels=[None], closes=[None])

    await request_cancel(session, client, run_id=run_id)

    run = await _row(session, run_id)
    assert client.calls == ["cancel", "closed_status"]
    assert (run.status, run.finished_at, run.error_code) == (
        "cancel_requested",
        None,
        None,
    )


async def test_a_cancel_never_overwrites_a_run_finished_meanwhile(
    session, users
) -> None:
    """A run its worker finished before the describe answered keeps its result."""
    run_id = await _started_run_id(session, users["admin"])

    async def finish(finished_run: UUID) -> None:
        """Commit the worker's success while the cancel is in flight."""
        await _finish_run(session, finished_run, status="succeeded", stage="complete")

    client = ScriptedClient(cancels=[None], closes=["completed"], on_cancel=finish)

    await request_cancel(session, client, run_id=run_id)

    run = await _row(session, run_id)
    assert client.calls == ["cancel", "closed_status"]
    assert (run.status, run.stage, run.error_code) == ("succeeded", "complete", None)


async def test_a_failed_describe_is_the_cancel_error_and_starts_nothing(
    session, users
) -> None:
    """A describe that fails answers as a failed cancel, with no retry and no start."""
    run_id = await _started_run_id(session, users["admin"])
    client = ScriptedClient(cancels=[None], closes=[_lost()])

    with pytest.raises(PipelineCancellationDispatchFailed):
        await request_cancel(session, client, run_id=run_id)

    run = await _row(session, run_id)
    assert client.calls == ["cancel", "closed_status"]
    assert (run.status, run.finished_at, run.error_code) == (
        "cancel_requested",
        None,
        "cancellation_dispatch_failed",
    )
