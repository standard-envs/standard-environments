"""The optional workbench target follows the authorized job's exact task."""

from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI

from ge_api.db.tables import Task
from ge_api.deps import (
    get_artifact_storage,
    get_current_user,
    get_lane_output_storage,
    get_live_relay_store,
    get_session,
)
from ge_api.routers import jobs
from ge_api.schemas import JobSubmissionRead
from ge_api.services.run_outputs import job_output_reference
from ge_api.services.task_access import visible_to
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize(
    ("opt_in", "has_task", "readable"),
    [
        (False, True, True),
        (True, True, True),
        (True, True, False),
        (True, False, False),
    ],
)
async def test_job_detail_navigation(
    monkeypatch: pytest.MonkeyPatch, opt_in: bool, has_task: bool, readable: bool
) -> None:
    """Preserve status and exact job authorization, with one opt-in task lookup."""
    viewer = Principal(user_id="contributor", role=Role.CONTRIBUTOR)
    job_id = uuid4()
    task_id = uuid4() if has_task else None
    job = SimpleNamespace(job_id=job_id, task_id=task_id)
    existing = JobSubmissionRead(
        job_id=job_id, task_id=task_id, kind="harbor_run", status="pending"
    )
    authorize = AsyncMock(return_value=job)
    read = AsyncMock(return_value=existing)
    monkeypatch.setattr(jobs, "_readable_job", authorize)
    monkeypatch.setattr(jobs, "_read", read)
    session = AsyncMock()
    session.scalar.return_value = task_id if readable else None
    app = FastAPI()
    app.include_router(jobs.router)
    relay, artifacts, lanes = object(), object(), object()

    def current_user() -> Principal:
        """Use the actual scoped principal with a local route."""
        return viewer

    def session_for_request() -> AsyncMock:
        """Return the same database mock to the route."""
        return session

    def live_relays() -> object:
        """Provide the relay passed into the read helper."""
        return relay

    def artifact_storage() -> object:
        """Provide the storage a stored run folder is read from."""
        return artifacts

    def lane_outputs() -> object:
        """Provide the storage a lane's shipped folder is read from."""
        return lanes

    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_session] = session_for_request
    app.dependency_overrides[get_live_relay_store] = live_relays
    app.dependency_overrides[get_artifact_storage] = artifact_storage
    app.dependency_overrides[get_lane_output_storage] = lane_outputs

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        answer = await client.get(
            f"/jobs/{job_id}",
            params={"include_navigation_task": "true"} if opt_in else {},
        )

    assert answer.status_code == 200
    expected = existing.model_dump(mode="json")
    if opt_in:
        expected["navigation_task_id"] = str(task_id) if readable else None
    assert answer.json() == expected
    authorize.assert_awaited_once_with(session, viewer, job_id, board=True)
    read.assert_awaited_once_with(
        session, job, viewer, live_relay_store=relay, stored_output=ANY
    )
    stored = read.await_args.kwargs["stored_output"]
    assert (stored.func, stored.args) == (job_output_reference, (session, job))
    assert stored.keywords == {
        "default_storage": artifacts,
        "lane_output_storage": lanes,
    }
    if opt_in and has_task:
        session.scalar.assert_awaited_once()
        actual = session.scalar.await_args.args[0].compile()
        authorized = (
            sa.select(Task.task_id)
            .where(Task.task_id == task_id, visible_to(viewer))
            .compile()
        )
        assert str(actual) == str(authorized)
        assert actual.params == authorized.params
    else:
        session.scalar.assert_not_awaited()
