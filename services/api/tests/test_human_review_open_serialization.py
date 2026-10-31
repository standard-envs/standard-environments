"""Admitted dataset-backed opens serialize on the existing common group row."""

import asyncio
from contextlib import suppress

import sqlalchemy as sa
import test_human_reviews as cohorts
from test_benchmark_sharing_authoring_locks import _wait_locked
from test_human_review_credential_renewal import (
    _request_sessions,  # noqa: F401
)
from test_human_review_credential_renewal import (
    session as credential_session,
)

from ge_api.db.tables import CanonicalDatasetTask, RunGroup
from ge_api.db.tables.human_reviews import HumanReviewCandidate, HumanReviewPresentation
from ge_api.services.human_reviews import open_human_review
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

session = credential_session


async def test_admitted_dataset_opens_reuse_one_mapping(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """The second admitted opener waits for the first commit and reuses its mapping."""
    original = cohorts._custom

    async def dataset_source(writer, actor, count=1):
        """Use the real fixture publication as the launch source."""
        benchmark, tasks, body = await original(writer, actor, count=count)
        dataset_id = await writer.scalar(
            sa.select(CanonicalDatasetTask.dataset_id).where(
                CanonicalDatasetTask.task_id == tasks[0].task_id
            )
        )
        assert dataset_id is not None
        for task in tasks:
            task.visibility = TaskVisibility.BENCHMARK
        body.pop("custom_benchmark_id")
        body["dataset_id"] = str(dataset_id)
        return benchmark, tasks, body

    monkeypatch.setattr(cohorts, "_custom", dataset_source)
    _, group_id, task_id, _ = await cohorts._cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    group = await session.get(RunGroup, group_id)
    assert group.custom_benchmark_id is None and group.dataset_id is not None
    await session.commit()
    prepared = await client.post(
        f"/run-groups/{group_id}/human-review/{task_id}/prepare",
        headers=as_user(cohorts.OWNER),
    )
    assert prepared.status_code == 200, prepared.text
    assert prepared.json()["state"] == "ready"
    from human_review_artifact_fixtures import review_session_factory

    factory = review_session_factory(session.bind)
    principal = Principal(user_id=cohorts.OWNER, role=Role.CONTRIBUTOR)
    pending = None
    entered = asyncio.Event()
    backend = []

    def waiting_group(connection, _cursor, statement, _parameters, _context, _many):
        """Capture the opener's group-lock backend without another query."""
        if "FROM run_groups" in statement and "FOR UPDATE" in statement:
            backend.append(connection.connection.driver_connection.get_server_pid())
            entered.set()

    async with factory() as first, factory() as second, factory() as observer:
        try:
            opened = await open_human_review(
                first,
                principal,
                group_id,
                task_id,
                secret_store=api_app.state.services.secrets,
            )
            sa.event.listen(
                session.bind.sync_engine, "before_cursor_execute", waiting_group
            )
            pending = asyncio.create_task(
                open_human_review(
                    second,
                    principal,
                    group_id,
                    task_id,
                    secret_store=api_app.state.services.secrets,
                )
            )
            await asyncio.wait_for(entered.wait(), 5)
            await _wait_locked(observer, backend[0], pending)
            assert not pending.done()
            await first.commit()
            reused = await asyncio.wait_for(pending, 5)
            await second.commit()
            assert opened.presentation_id == reused.presentation_id
            assert opened.candidates == reused.candidates
            assert (
                await observer.scalar(
                    sa.select(sa.func.count()).select_from(HumanReviewPresentation)
                )
                == 1
            )
            candidates = list(await observer.scalars(sa.select(HumanReviewCandidate)))
            assert len(candidates) == len(opened.candidates) == 2
            assert len({candidate.sample_id for candidate in candidates}) == 2
        finally:
            if sa.event.contains(
                session.bind.sync_engine, "before_cursor_execute", waiting_group
            ):
                sa.event.remove(
                    session.bind.sync_engine, "before_cursor_execute", waiting_group
                )
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await first.rollback()
            await second.rollback()
