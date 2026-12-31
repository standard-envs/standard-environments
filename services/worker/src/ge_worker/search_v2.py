"""Dispatch Search v2 builds and follow their exact Cloud Run executions."""

import asyncio
from dataclasses import dataclass
from time import time

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity
from temporalio.exceptions import ApplicationError

from ge_api.services.search_v2_sync import search_v2_build_owed
from ge_api.services.worker_wakes import worker_wakes
from ge_core.adapters.cloud_run_jobs import CloudRunJobs, ExecutionState
from ge_worker.activity_heartbeat import heartbeating

CHECK_FAILED = "SearchV2CheckFailed"
EXPIRED = "SearchV2ExecutionExpired"
BUILD_FAILED = "SearchV2BuildFailed"


def execution_subject(name: str) -> str:
    """The worker queue subject for a single Cloud Run execution."""
    return f"search-v2:execution:{name}"


@dataclass(frozen=True)
class BuildHandle:
    """Temporal retains the launch result across waiter restarts."""

    execution: str
    # Older Temporal histories include the retired manifest generation.
    target_content_generation: int | None = None


@dataclass
class SearchV2Activities:
    """Use the configured job for execution reads even after builds are disabled."""

    sessions: async_sessionmaker[AsyncSession]
    jobs: CloudRunJobs | None
    enabled: bool

    @activity.defn(name="search_v2_build")
    async def build(self, launch: bool = False) -> BuildHandle | None:
        """Launch once if owed, draining disabled and legacy no-argument requests."""
        if not launch or not self.enabled or self.jobs is None:
            return None
        async with heartbeating():
            try:
                async with self.sessions() as session:
                    if not await search_v2_build_owed(session):
                        return None
            except Exception as exc:
                raise ApplicationError(
                    "Search build check failed before launch", type=CHECK_FAILED
                ) from exc
            execution = await self.jobs.run_template()
            return BuildHandle(execution)

    @activity.defn(name="search_v2_wait")
    async def wait(self, handle: BuildHandle, deadline: float) -> bool:
        """After provider success, schedule another pass for outstanding projections."""
        async with heartbeating():
            await self._follow(handle.execution, deadline)
            async with self.sessions() as session:
                return await search_v2_build_owed(session)

    def _job(self) -> CloudRunJobs:
        """Require trusted coordinates for reads and cancellation after restart."""
        if self.jobs is None:
            raise ApplicationError(
                "Search build job coordinates unavailable", non_retryable=True
            )
        return self.jobs

    async def _follow(self, name: str, deadline: float) -> None:
        """Read on attachment, exact notification, reconnect or the one cutoff."""
        job = self._job()
        loop = asyncio.get_running_loop()
        # polling-allowed: lease-expiry SearchV2Activities._follow one fixed deadline
        cutoff = loop.time() + (deadline - time())
        with worker_wakes.subscription([execution_subject(name)]) as changed:
            while True:
                changed.clear()
                try:
                    view = await job.get(name)
                except Exception as exc:
                    if loop.time() < cutoff:
                        raise
                    raise ApplicationError(
                        "Search execution unreadable at deadline",
                        type=EXPIRED,
                        non_retryable=True,
                    ) from exc
                if view and view.state is ExecutionState.SUCCEEDED:
                    return
                if view and view.state is not ExecutionState.RUNNING:
                    raise ApplicationError(
                        f"Search execution {name} {view.state.value}",
                        type=BUILD_FAILED,
                        non_retryable=True,
                    )
                # A read spanning the cutoff also serves as the final read.
                if loop.time() >= cutoff:
                    raise ApplicationError(
                        f"Search execution {name} not settled by deadline",
                        type=EXPIRED,
                        non_retryable=True,
                    )
                try:
                    async with asyncio.timeout_at(cutoff):
                        await changed.wait()
                        while not worker_wakes.available:
                            changed.clear()
                            await changed.wait()
                except TimeoutError:
                    pass

    @activity.defn(name="search_v2_cancel")
    async def cancel(self, name: str) -> None:
        """Request exact cleanup when the workflow cancels or the pass expires."""
        async with heartbeating():
            await self._job().cancel(name)
