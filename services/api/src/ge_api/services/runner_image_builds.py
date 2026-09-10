"""233c-2: enqueue-or-join a runner-image rebuild keyed by contract digest;
the launch-path hook that triggers it is 233c-2b."""

from __future__ import annotations

import logging
import shlex
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, RunnerImageBuild
from ge_core.ports.runner import RunStatus

logger = logging.getLogger(__name__)

_ACTIVE_STATUSES = (RunStatus.PENDING, RunStatus.RUNNING)
_TERMINAL_STATUSES = (RunStatus.SUCCEEDED, RunStatus.FAILED)


async def _active_build(
    session: AsyncSession, contract_digest: str, provider: str = "gcpbatch"
) -> RunnerImageBuild | None:
    return await session.scalar(
        sa.select(RunnerImageBuild)
        .where(
            RunnerImageBuild.contract_digest == contract_digest,
            RunnerImageBuild.provider == provider,
            RunnerImageBuild.status.in_(_ACTIVE_STATUSES),
        )
        .order_by(RunnerImageBuild.requested_at.desc())
        .limit(1)
    )


async def _latest_terminal_build(
    session: AsyncSession, contract_digest: str, provider: str = "gcpbatch"
) -> RunnerImageBuild | None:
    """233c-2 review finding 7: the *latest* succeeded-or-failed row by
    `finished_at` -- a stale failure must not outrank a later success."""
    return await session.scalar(
        sa.select(RunnerImageBuild)
        .where(
            RunnerImageBuild.contract_digest == contract_digest,
            RunnerImageBuild.provider == provider,
            RunnerImageBuild.status.in_(_TERMINAL_STATUSES),
        )
        .order_by(RunnerImageBuild.finished_at.desc())
        .limit(1)
    )


async def ensure_runner_image_build(
    session: AsyncSession,
    *,
    contract_digest: str,
    executor: str,
    requested_by: str | None = None,
    provider: str = "gcpbatch",
) -> RunnerImageBuild:
    """The pending/running row for `contract_digest`, or a new one; a concurrent
    loser of the partial unique index re-reads and joins the winner."""
    existing = await _active_build(session, contract_digest, provider)
    if existing is not None:
        return existing
    build = RunnerImageBuild(
        contract_digest=contract_digest,
        executor=executor,
        requested_by=requested_by,
        provider=provider,
    )
    try:
        async with session.begin_nested():
            session.add(build)
            await session.flush()
    except IntegrityError:
        existing = await _active_build(session, contract_digest, provider)
        if existing is None:
            raise
        return existing
    return build


def rebuilding_message(build: RunnerImageBuild) -> str:
    return (
        f"runner image is being rebuilt for contract {build.contract_digest}, "
        f"started {build.requested_at.isoformat()}"
    )


async def build_status_note(
    session: AsyncSession, contract_digest: str, provider: str = "gcpbatch"
) -> str | None:
    """Note appended to the `runner_image_behind_contract` readiness reason;
    read-only, `None` when there is no build news."""
    active = await _active_build(session, contract_digest, provider)
    if active is not None:
        return f" (rebuild in progress since {active.requested_at.isoformat()})"
    terminal = await _latest_terminal_build(session, contract_digest, provider)
    if terminal is not None and terminal.status is RunStatus.FAILED:
        finished = (
            terminal.finished_at.isoformat() if terminal.finished_at else "unknown"
        )
        # Round 1 #10: never echo the raw error (hosts, paths) to readers.
        short_id = str(terminal.id)[:8]
        return f" (last rebuild failed {finished}, build {short_id}; see worker logs)"
    return None


CLAIM_LOCK_KEY = "runner_image_builds:claim"


async def _finish_running_build(
    session: AsyncSession, build: RunnerImageBuild, values: dict[str, object]
) -> bool:
    """Round 2 fencing: apply only while the row is still RUNNING, so a worker
    whose lease was swept cannot overwrite the recovery state."""
    result = await session.execute(
        sa.update(RunnerImageBuild)
        .where(
            RunnerImageBuild.id == build.id,
            RunnerImageBuild.status == RunStatus.RUNNING,
        )
        .values(**values)
    )
    await session.flush()
    await session.refresh(build)
    return bool(cast(CursorResult[Any], result).rowcount)


async def claim_next_pending_build(
    session: AsyncSession, *, executors: Sequence[str]
) -> RunnerImageBuild | None:
    """Oldest pending row this worker's `executors` can run, or `None` while
    *any* row is running -- concurrent builds all push the mutable `:main` tag."""
    # Round 2: the count and the SKIP LOCKED select are two statements; the
    # transaction-scoped advisory lock makes them one claim across workers.
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": CLAIM_LOCK_KEY},
    )
    any_running = await session.scalar(
        sa.select(sa.func.count())
        .select_from(RunnerImageBuild)
        .where(RunnerImageBuild.status == RunStatus.RUNNING)
    )
    if any_running:
        return None
    build = await session.scalar(
        sa.select(RunnerImageBuild)
        .where(
            RunnerImageBuild.status == RunStatus.PENDING,
            RunnerImageBuild.executor.in_(executors),
        )
        .order_by(RunnerImageBuild.requested_at.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if build is None:
        return None
    now = datetime.now(UTC)
    build.status = RunStatus.RUNNING
    build.started_at = now
    build.heartbeat_at = now
    await session.flush()
    return build


async def refresh_heartbeat(session: AsyncSession, build_id: UUID) -> None:
    """233c-2 review finding 2: called every ~30s by the running build's own
    background task, on its own session -- proves the worker is still alive."""
    await session.execute(
        sa.update(RunnerImageBuild)
        .where(RunnerImageBuild.id == build_id)
        .values(heartbeat_at=datetime.now(UTC))
    )
    await session.commit()


async def sweep_stale_running_builds(
    session: AsyncSession, *, lease_seconds: float
) -> int:
    """One conditional UPDATE (round 3 #1): a heartbeat that lands between a
    read and the write can no longer be expired; only rows still stale fail."""
    cutoff = datetime.now(UTC) - timedelta(seconds=lease_seconds)
    result = await session.execute(
        sa.update(RunnerImageBuild)
        .where(
            RunnerImageBuild.status == RunStatus.RUNNING,
            RunnerImageBuild.heartbeat_at < cutoff,
        )
        .values(
            status=RunStatus.FAILED, finished_at=datetime.now(UTC), error="worker lost"
        )
        .returning(
            RunnerImageBuild.id,
            RunnerImageBuild.contract_digest,
            RunnerImageBuild.provider,
        )
    )
    swept = result.all()
    for (
        _build_id,
        digest,
        provider,
    ) in swept:  # 233c-2b: waiting jobs learn the build died
        await fail_jobs_awaiting_build(
            session, contract_digest=digest, provider=provider
        )
    await session.flush()
    return len(swept)


async def latest_succeeded_finished_at(
    session: AsyncSession, contract_digest: str, provider: str = "gcpbatch"
) -> datetime | None:
    """When the newest successful build for `contract_digest` finished (round 3 #2)."""
    return await session.scalar(
        sa.select(sa.func.max(RunnerImageBuild.finished_at)).where(
            RunnerImageBuild.contract_digest == contract_digest,
            RunnerImageBuild.provider == provider,
            RunnerImageBuild.status == RunStatus.SUCCEEDED,
        )
    )


async def latest_succeeded_build(
    session: AsyncSession, contract_digest: str, provider: str
) -> RunnerImageBuild | None:
    return await session.scalar(
        sa.select(RunnerImageBuild)
        .where(
            RunnerImageBuild.contract_digest == contract_digest,
            RunnerImageBuild.provider == provider,
            RunnerImageBuild.status == RunStatus.SUCCEEDED,
        )
        .order_by(RunnerImageBuild.finished_at.desc())
        .limit(1)
    )


async def ensure_detected_runner_build(
    session: AsyncSession, *, contract_digest: str, provider: str, executor: str
) -> RunnerImageBuild | None:
    """Detection permits three attempts per contract, five minutes apart."""
    active = await _active_build(session, contract_digest, provider)
    if active is not None:
        return active
    failed = list(
        await session.scalars(
            sa.select(RunnerImageBuild)
            .where(
                RunnerImageBuild.contract_digest == contract_digest,
                RunnerImageBuild.provider == provider,
                RunnerImageBuild.status == RunStatus.FAILED,
            )
            .order_by(RunnerImageBuild.finished_at.desc())
        )
    )
    if len(failed) >= 3 or (
        failed
        and failed[0].finished_at is not None
        and failed[0].finished_at > datetime.now(UTC) - timedelta(minutes=5)
    ):
        return None
    return await ensure_runner_image_build(
        session, contract_digest=contract_digest, provider=provider, executor=executor
    )


async def record_build_succeeded(
    session: AsyncSession,
    build: RunnerImageBuild,
    *,
    pushed_digest: str,
    argv: list[str],
    env_keys: list[str],
) -> bool:
    return await _finish_running_build(
        session,
        build,
        {
            "status": RunStatus.SUCCEEDED,
            "finished_at": datetime.now(UTC),
            "pushed_digest": pushed_digest,
            "build_command": shlex.join(argv),
            "build_env_keys": env_keys,
        },
    )


async def fail_jobs_awaiting_build(
    session: AsyncSession, *, contract_digest: str, provider: str = "gcpbatch"
) -> int:
    """233c-2b: a build that will never succeed must not leave its admission-
    gated jobs queued forever -- fails every PENDING one, non-retryable."""
    now = datetime.now(UTC)
    jobs = (
        await session.scalars(
            sa.select(JobSubmission)
            .where(
                JobSubmission.runner_contract_digest == contract_digest,
                JobSubmission.environment == provider,
                JobSubmission.status == RunStatus.PENDING,
                JobSubmission.terminal_status.is_(None),
                JobSubmission.cancel_requested_at.is_(None),
            )
            .with_for_update()
        )
    ).all()
    for job in jobs:
        job.status = RunStatus.FAILED
        job.finished_at = now
        job.last_error = "runner image build failed; see runner-image build logs"
        job.failure_stage = "agent"
        job.failure_reason = "runner_image_build_failed"
        job.failure_retryable = False
    await session.flush()
    return len(jobs)


async def record_build_failed(
    session: AsyncSession,
    build: RunnerImageBuild,
    *,
    error: str,
    argv: list[str] | None = None,
    env_keys: list[str] | None = None,
) -> bool:
    values: dict[str, object] = {
        "status": RunStatus.FAILED,
        "finished_at": datetime.now(UTC),
        "error": error,
    }
    if argv is not None:
        values["build_command"] = shlex.join(argv)
    if env_keys is not None:
        values["build_env_keys"] = env_keys
    finished = await _finish_running_build(session, build, values)
    if finished:
        # A later successful build for this digest must not resurrect these --
        # only a fresh launch (a new PENDING row) opens a new admission wait.
        failed = await fail_jobs_awaiting_build(
            session, contract_digest=build.contract_digest, provider=build.provider
        )
        if failed:
            logger.info(
                "runner image build %s failed: %s waiting job(s) failed",
                build.id,
                failed,
            )
    return finished


__all__ = [
    "build_status_note",
    "latest_succeeded_finished_at",
    "claim_next_pending_build",
    "ensure_runner_image_build",
    "fail_jobs_awaiting_build",
    "rebuilding_message",
    "record_build_failed",
    "record_build_succeeded",
    "refresh_heartbeat",
    "sweep_stale_running_builds",
]
