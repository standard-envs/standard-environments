"""233c-2: enqueue-or-join a runner-image rebuild, keyed by contract digest.

The launch-path hook that triggers this (233c-2b) is a follow-on PR; this
module is exercised directly by its own tests and by the worker poller.
"""

from __future__ import annotations

import shlex
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import RunnerImageBuild
from ge_core.ports.runner import RunStatus

_ACTIVE_STATUSES = (RunStatus.PENDING, RunStatus.RUNNING)


async def _active_build(
    session: AsyncSession, contract_digest: str
) -> RunnerImageBuild | None:
    return await session.scalar(
        sa.select(RunnerImageBuild)
        .where(
            RunnerImageBuild.contract_digest == contract_digest,
            RunnerImageBuild.status.in_(_ACTIVE_STATUSES),
        )
        .order_by(RunnerImageBuild.requested_at.desc())
        .limit(1)
    )


async def _latest_failed_build(
    session: AsyncSession, contract_digest: str
) -> RunnerImageBuild | None:
    return await session.scalar(
        sa.select(RunnerImageBuild)
        .where(
            RunnerImageBuild.contract_digest == contract_digest,
            RunnerImageBuild.status == RunStatus.FAILED,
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
) -> RunnerImageBuild:
    """The pending/running row for `contract_digest`, or a new one.

    Race-safe via a savepoint: two concurrent callers both miss the
    `_active_build` read, both insert, and the partial unique index
    (migration `83da9f2883d8`) fails one of them -- that caller re-reads
    and joins the winner instead of raising.
    """
    existing = await _active_build(session, contract_digest)
    if existing is not None:
        return existing
    build = RunnerImageBuild(
        contract_digest=contract_digest, executor=executor, requested_by=requested_by
    )
    try:
        async with session.begin_nested():
            session.add(build)
            await session.flush()
    except IntegrityError:
        existing = await _active_build(session, contract_digest)
        if existing is None:
            raise
        return existing
    return build


def rebuilding_message(build: RunnerImageBuild) -> str:
    return (
        f"runner image is being rebuilt for contract {build.contract_digest}, "
        f"started {build.requested_at.isoformat()}"
    )


async def build_status_note(session: AsyncSession, contract_digest: str) -> str | None:
    """Appended to the `runner_image_behind_contract` readiness reason
    (233c-2 review adjustment 1) -- read-only, fails open like the rest of
    readiness by simply returning `None` on no news."""
    active = await _active_build(session, contract_digest)
    if active is not None:
        return f" (rebuild in progress since {active.requested_at.isoformat()})"
    failed = await _latest_failed_build(session, contract_digest)
    if failed is not None:
        finished = failed.finished_at.isoformat() if failed.finished_at else "unknown"
        return f" (last rebuild failed {finished}: {failed.error})"
    return None


async def claim_next_pending_build(session: AsyncSession) -> RunnerImageBuild | None:
    """FOR UPDATE SKIP LOCKED claim of the oldest pending row, for the worker
    poller -- deliberately outside the Harbor job-claim/lease path."""
    build = await session.scalar(
        sa.select(RunnerImageBuild)
        .where(RunnerImageBuild.status == RunStatus.PENDING)
        .order_by(RunnerImageBuild.requested_at.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if build is None:
        return None
    build.status = RunStatus.RUNNING
    build.started_at = datetime.now(UTC)
    await session.flush()
    return build


async def record_build_succeeded(
    session: AsyncSession,
    build: RunnerImageBuild,
    *,
    pushed_digest: str,
    argv: list[str],
    env_keys: list[str],
) -> None:
    build.status = RunStatus.SUCCEEDED
    build.finished_at = datetime.now(UTC)
    build.pushed_digest = pushed_digest
    build.build_command = shlex.join(argv)
    build.build_env_keys = env_keys
    await session.flush()


async def record_build_failed(
    session: AsyncSession,
    build: RunnerImageBuild,
    *,
    error: str,
    argv: list[str] | None = None,
    env_keys: list[str] | None = None,
) -> None:
    build.status = RunStatus.FAILED
    build.finished_at = datetime.now(UTC)
    build.error = error
    if argv is not None:
        build.build_command = shlex.join(argv)
    if env_keys is not None:
        build.build_env_keys = env_keys
    await session.flush()


__all__ = [
    "build_status_note",
    "claim_next_pending_build",
    "ensure_runner_image_build",
    "rebuilding_message",
    "record_build_failed",
    "record_build_succeeded",
]
