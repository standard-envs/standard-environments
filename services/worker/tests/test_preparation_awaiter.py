"""One shared verdict per image build: queued jobs read it instead of probing, and one
awaiter per build releases, fails or restarts every waiting row at once (U5)."""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from ge_api.db.tables import (
    JobSubmission,
    PreparationBuild,
)
from ge_core.ports.runner import RunStatus
from ge_core.runner_images import RunnerImageRequest
from ge_worker.workflows.payloads import AwaiterInput, AwaiterOutcome
from ge_worker.workflows.preparation_awaiter import (
    RESTART_BACKOFF,
    PreparationAwaiterWorkflow,
    awaiter_workflow_id,
)

DEPLOYMENT = "awaiter-test"
REPOSITORY = "registry.test/ge/runner"
DIGEST = REPOSITORY + "@sha256:" + "c" * 64


class FakeRunner:
    """A VM lane's runner as preparation uses it: the configured image is behind the
    contract until a build publishes `DIGEST`."""

    def __init__(self, request: RunnerImageRequest) -> None:
        """A runner behind the contract, answering with *request*."""
        self.request = request
        self.configured_reference = REPOSITORY + ":main"
        self.reasons = ["runner_image_behind_contract: old"]
        self.inspections: list[str | None] = []
        self.selected: str | None = None

    @property
    def runner_image_reference(self) -> str:
        """The shared tag the fake lane resolves."""
        return self.configured_reference

    def runner_image_request(self, provider: str) -> RunnerImageRequest:
        """The build request for this contract."""
        return self.request

    async def inspect_runner_image(
        self, reference: str | None = None
    ) -> tuple[list[str], str | None]:
        """Configured image: its reasons; a pinned digest: compatible as itself."""
        self.inspections.append(reference)
        if reference is None:
            return list(self.reasons), None if self.reasons else DIGEST
        return [], reference

    def for_runner_image(self, reference: str) -> FakeRunner:
        """This runner: the fake has one profile."""
        return self

    def select_runner_image(self, reference: str) -> None:
        """Record the image a job selected."""
        self.selected = reference


async def _jobs(
    sessions: async_sessionmaker,
    count: int,
    *,
    wait_reason: str | None = "runner_image",
) -> list[UUID]:
    """Queued gcpbatch rows owned by workflow run `run-1`, as admission leaves them."""
    ids = [uuid4() for _ in range(count)]
    async with sessions() as session:
        session.add_all(
            JobSubmission(
                job_id=job_id,
                kind="harbor_run",
                status=RunStatus.PENDING,
                environment="gcpbatch",
                harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
                max_attempts=3,
                deployment=DEPLOYMENT,
                workflow_run_id="run-1",
                wait_reason=wait_reason,
            )
            for job_id in ids
        )
        await session.commit()
    return ids


async def _rows(sessions: async_sessionmaker, ids: list[UUID]) -> list[JobSubmission]:
    """The job rows with these ids."""
    async with sessions() as session:
        return list(
            await session.scalars(
                sa.select(JobSubmission).where(JobSubmission.job_id.in_(ids))
            )
        )


async def _verdict(sessions: async_sessionmaker, workflow_id: str) -> PreparationBuild:
    """The stored verdict for *workflow_id*."""
    async with sessions() as session:
        row = await session.get(PreparationBuild, (DEPLOYMENT, workflow_id))
        assert row is not None
        return row


async def test_the_awaiter_restarts_once_after_its_backoff_then_settles() -> None:
    """The awaiter restarts after its backoff, then settles on the next outcome."""
    calls: list[tuple[str, Any]] = []
    outcomes = [
        AwaiterOutcome("restart", "Workflow timed out"),
        AwaiterOutcome("ready", DIGEST),
    ]

    @activity.defn(name="preparation_await")
    async def await_build(request: AwaiterInput) -> AwaiterOutcome:
        """Record the attempt and return the next outcome."""
        calls.append(
            ("await", (request.run_id, activity.info().current_attempt_scheduled_time))
        )
        return outcomes.pop(0)

    @activity.defn(name="preparation_restart")
    async def restart(request: AwaiterInput) -> str | None:
        """Record the restart and name the new run."""
        calls.append(("restart", request.outcome))
        return "run-2"

    @activity.defn(name="preparation_settle")
    async def settle(request: AwaiterInput) -> int:
        """Record the settled outcome."""
        calls.append(("settle", request.outcome))
        return 0

    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"awaiter-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[PreparationAwaiterWorkflow],
            activities=[await_build, restart, settle],
        ):
            result = await env.client.execute_workflow(
                PreparationAwaiterWorkflow.run,
                AwaiterInput(
                    workflow_id="runner-image/v2/x", kind="runner_image", run_id="run-1"
                ),
                id=awaiter_workflow_id(DEPLOYMENT, "runner-image/v2/x"),
                task_queue=queue,
            )
    assert result == "ready"
    assert [name for name, _ in calls] == ["await", "restart", "await", "settle"]
    (first_run, first_at), (second_run, second_at) = calls[0][1], calls[2][1]
    assert (first_run, second_run) == ("run-1", "run-2")
    assert second_at - first_at >= RESTART_BACKOFF
    assert calls[3][1] == AwaiterOutcome("ready", DIGEST)
