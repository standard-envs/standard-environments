"""Different Studio aliases cannot erase a queued job's assigned load failure."""

from __future__ import annotations

import asyncio
import inspect
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_studio_lane_admission import _endpoint, _job

from ge_api.db.tables import EndpointModel, JobSubmission, User
from ge_api.services.worker_wakes import worker_wakes
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.config import Settings
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus
from ge_worker.service import JobService
from ge_worker.studio_admission import studio_admission_for_tick

_ALIAS_A = "sh-00000270-failed"
_ALIAS_B = "sh-00000270-other"


class _FailingStudio:
    """Attach each actual failed load's request id to its error."""

    def __init__(self) -> None:
        """Record requests independently of the worker's outcome representation."""
        self.loads: list[dict] = []

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Keep both aliases unloaded and fail each requested load deterministically."""
        if method == "POST" and url.endswith("/v1/load"):
            body = dict(kwargs["json_body"])
            self.loads.append(body)
            message = f"GPU memory exhausted for request {body['load_request_id']}"
            return HttpResponse(
                500, json.dumps({"error": {"message": message}}).encode()
            )
        assert method == "GET" and url.endswith("/v1/status")
        return HttpResponse(
            200,
            json.dumps(
                {
                    "active_model": None,
                    "model_identifier": None,
                    "parallel_slots": None,
                }
            ).encode(),
        )


class _PublicResolver:
    """Resolve fixture destinations without external DNS."""

    async def resolve(self, host: str) -> tuple[str, ...]:
        """Return a public address accepted by production validation."""
        del host
        return ("1.1.1.1",)


class _UnusedStore:
    """Refuse secret access for the fixture's keyless endpoint."""

    async def get(self, ref: str) -> str:
        """No API key is needed by either alias."""
        raise AssertionError(f"unexpected secret read: {ref}")


def _tasks(jobs) -> set[asyncio.Task]:
    """Read only task handles from main's old wrapper or B's direct task map."""
    return {
        task
        for tracked in jobs.values()
        if (task := tracked if isinstance(tracked, asyncio.Task) else tracked.task)
        is not None
    }


async def _pass_and_settle(
    session, factory, server, jobs, cache, *, candidate_ids=None
):
    """Run actual admission and its production failure consumer in one transaction."""
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtext(current_database()), :key)"),
        {"key": 0x474521},
    )
    compatibility = (
        {"refresh_cache": cache}
        if "refresh_cache" in inspect.signature(studio_admission_for_tick).parameters
        else {}
    )
    admission = await studio_admission_for_tick(
        session,
        store=_UnusedStore(),
        settings=Settings(_env_file=None),
        resolver=_PublicResolver(),
        transport=server,
        sessionmaker=factory,
        load_jobs=jobs,
        candidate_job_ids=candidate_ids,
        **compatibility,
    )
    consumption = (
        {"failure_claims": admission.failure_claims}
        if "failure_claims"
        in inspect.signature(JobService._fail_studio_load_losses).parameters
        else {}
    )
    await JobService._fail_studio_load_losses(
        SimpleNamespace(_studio_wait_logged={}),
        session,
        admission.load_failures,
        **consumption,
    )
    return admission


async def _seed_and_fail_a(session, factory, server, jobs, cache):
    """Produce A's failure through a committed worker load before adding B's job."""
    session.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
    await session.flush()
    endpoint, model = await _endpoint(
        session,
        {"contributor": "dev-contributor"},
        label="studio-cross-alias",
        alias=_ALIAS_A,
        parallel_slots=None,
        loaded=False,
    )
    model.quantization = "Q4_K_M"
    model.context_length = 4096
    session.add(
        EndpointModel(
            endpoint_id=endpoint.endpoint_id,
            model_id=f"unsloth/{_ALIAS_B}",
            display_name=_ALIAS_B,
            gateway_alias=_ALIAS_B,
            loaded=False,
            parallel_slots=None,
            context_length=4096,
            quantization="Q4_K_M",
            seen_at=datetime.now(UTC),
        )
    )
    first = _job(status=RunStatus.PENDING, alias=_ALIAS_A, environment="docker")
    session.add(first)
    await session.commit()
    initial = await _pass_and_settle(session, factory, server, jobs, cache)
    assert initial.blocked_job_ids == [first.job_id]
    assert initial.load_failures == {}
    await session.commit()
    initial_tasks = _tasks(jobs)
    assert len(initial_tasks) == 1
    await asyncio.gather(*initial_tasks)
    assert len(server.loads) == 1
    assert server.loads[0]["model_path"] == f"unsloth/{_ALIAS_A}"
    return first, server.loads[0]["load_request_id"], initial_tasks


@pytest.fixture(autouse=True)
def _listener_available():
    """Allow B's real load task to subscribe, then restore listener availability."""
    worker_wakes.resync()
    try:
        yield
    finally:
        worker_wakes.disconnect()


async def test_another_alias_cannot_erase_a_matching_jobs_failed_load(
    isolated_engine,
) -> None:
    """A later alias cannot erase a failure already assigned to an earlier job."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    server, jobs, cache = _FailingStudio(), {}, {}
    known_tasks: set[asyncio.Task] = set()
    async with factory() as session:
        try:
            first, request_id, initial_tasks = await _seed_and_fail_a(
                session, factory, server, jobs, cache
            )
            known_tasks.update(initial_tasks)
            second = _job(
                status=RunStatus.PENDING, alias=_ALIAS_B, environment="docker"
            )
            now = datetime.now(UTC)
            first.available_at = now - timedelta(seconds=2)
            second.available_at = now - timedelta(seconds=1)
            session.add(second)
            await session.commit()
            first_id, second_id = first.job_id, second.job_id

            admission = await _pass_and_settle(session, factory, server, jobs, cache)
            known_tasks.update(_tasks(jobs))
            await session.commit()
            known_tasks.update(_tasks(jobs))
            if known_tasks:
                await asyncio.gather(*known_tasks)

            async with factory() as reader:
                failed = await reader.get(JobSubmission, first_id)
                queued = await reader.get(JobSubmission, second_id)
                assert failed is not None and failed.status is RunStatus.FAILED
                assert failed.failure_reason == "studio_load_failed"
                assert failed.failure_retryable is True
                assert f"GPU memory exhausted for request {request_id}" in (
                    failed.last_error or ""
                )
                assert queued is not None and queued.status is RunStatus.PENDING
                failed_count = await reader.scalar(
                    sa.select(sa.func.count())
                    .select_from(JobSubmission)
                    .where(
                        JobSubmission.job_id.in_([first_id, second_id]),
                        JobSubmission.status == RunStatus.FAILED,
                    )
                )
                assert failed_count == 1
            assert set(admission.load_failures) == {first_id}
            assert second_id in admission.blocked_job_ids
            assert admission.reservations == {}
        finally:
            known_tasks.update(_tasks(jobs))
            for task in known_tasks:
                if not task.done():
                    task.cancel()
            await session.rollback()
            await asyncio.gather(*known_tasks, return_exceptions=True)


@pytest.mark.parametrize("matching_job", ["cancelled", "filtered"])
async def test_another_alias_can_replace_failure_without_an_eligible_matching_job(
    isolated_engine, matching_job
) -> None:
    """Another alias can replace a failure with no eligible matching job."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    server, jobs, cache = _FailingStudio(), {}, {}
    known_tasks: set[asyncio.Task] = set()
    async with factory() as session:
        try:
            first, request_id, initial_tasks = await _seed_and_fail_a(
                session, factory, server, jobs, cache
            )
            known_tasks.update(initial_tasks)
            if matching_job == "cancelled":
                first.status = RunStatus.CANCELLED
            second = _job(
                status=RunStatus.PENDING, alias=_ALIAS_B, environment="docker"
            )
            session.add(second)
            await session.commit()
            candidate_ids: set[UUID] | None = (
                {second.job_id} if matching_job == "filtered" else None
            )

            admission = await _pass_and_settle(
                session, factory, server, jobs, cache, candidate_ids=candidate_ids
            )
            known_tasks.update(_tasks(jobs))
            assert admission.load_failures == {}
            assert admission.blocked_job_ids == [second.job_id]
            assert admission.wait_reasons[second.job_id] == (
                f"loading {_ALIAS_B} on studio-cross-alias"
            )
            await session.commit()
            known_tasks.update(_tasks(jobs))
            await asyncio.gather(*known_tasks)

            assert [body["model_path"] for body in server.loads] == [
                f"unsloth/{_ALIAS_A}",
                f"unsloth/{_ALIAS_B}",
            ]
            assert server.loads[1]["load_request_id"] != request_id
            async with factory() as reader:
                queued = await reader.get(JobSubmission, second.job_id)
                assert queued is not None and queued.status is RunStatus.PENDING
        finally:
            known_tasks.update(_tasks(jobs))
            for task in known_tasks:
                if not task.done():
                    task.cancel()
            await session.rollback()
            await asyncio.gather(*known_tasks, return_exceptions=True)
