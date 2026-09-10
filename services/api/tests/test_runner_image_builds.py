"""233c-2: runner-image builds, keyed by the wanted contract digest."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import RunnerImageBuild
from ge_api.services.runner_image_builds import (
    build_status_note,
    claim_next_pending_build,
    ensure_runner_image_build,
    rebuilding_message,
    record_build_failed,
    record_build_succeeded,
)
from ge_core.ports.runner import RunStatus

DIGEST = "deadbeefcafef00d"


async def _count(session: AsyncSession, digest: str) -> int:
    return (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(RunnerImageBuild)
            .where(RunnerImageBuild.contract_digest == digest)
        )
    ) or 0


async def test_two_requests_for_one_digest_produce_one_build_job(
    session: AsyncSession, users: dict[str, str]
) -> None:
    """Red before: without the join check this inserts two rows."""
    first = await ensure_runner_image_build(
        session,
        contract_digest=DIGEST,
        executor="beast_ssh",
        requested_by=users["contributor"],
    )
    second = await ensure_runner_image_build(
        session,
        contract_digest=DIGEST,
        executor="beast_ssh",
        requested_by=users["contributor"],
    )

    assert first.id == second.id
    assert await _count(session, DIGEST) == 1


async def test_a_new_launch_after_a_failed_build_opens_a_fresh_row(
    session: AsyncSession,
) -> None:
    """The partial unique index only covers pending/running -- a failed
    build's digest is free again, unlike a plain UNIQUE(contract_digest)."""
    first = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )
    await record_build_failed(session, first, error="ssh: connection refused")

    second = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )

    assert second.id != first.id
    assert await _count(session, DIGEST) == 2


async def test_the_partial_unique_index_rejects_two_pending_rows_at_the_db_level(
    session: AsyncSession,
) -> None:
    """Proves the constraint itself, not just the app-level pre-check."""
    session.add(RunnerImageBuild(contract_digest=DIGEST, executor="beast_ssh"))
    await session.flush()
    session.add(RunnerImageBuild(contract_digest=DIGEST, executor="beast_ssh"))
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_build_status_note_names_a_build_in_progress(
    session: AsyncSession,
) -> None:
    build = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )

    note = await build_status_note(session, DIGEST)

    assert note == f" (rebuild in progress since {build.requested_at.isoformat()})"


async def test_build_status_note_names_the_last_failure(
    session: AsyncSession,
) -> None:
    build = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )
    await record_build_failed(session, build, error="exit 1: no space left on device")

    note = await build_status_note(session, DIGEST)

    assert note == (
        f" (last rebuild failed {build.finished_at.isoformat()}: "
        "exit 1: no space left on device)"
    )


async def test_build_status_note_is_none_with_no_history(
    session: AsyncSession,
) -> None:
    assert await build_status_note(session, "never-requested") is None


async def test_claim_next_pending_build_skips_non_pending_rows(
    session: AsyncSession,
) -> None:
    running = RunnerImageBuild(
        contract_digest="other-digest", executor="beast_ssh", status=RunStatus.RUNNING
    )
    session.add(running)
    await session.flush()

    assert await claim_next_pending_build(session) is None

    pending = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )

    claimed = await claim_next_pending_build(session)

    assert claimed is not None
    assert claimed.id == pending.id
    assert claimed.status is RunStatus.RUNNING
    assert claimed.started_at is not None
    # Claimed rows are running, not pending -- claiming again finds nothing.
    assert await claim_next_pending_build(session) is None


async def test_record_build_succeeded_stores_the_command_and_digest(
    session: AsyncSession,
) -> None:
    build = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )

    await record_build_succeeded(
        session,
        build,
        pushed_digest="ge/batch-runner@sha256:" + "a" * 64,
        argv=["uv", "run", "python", "scripts/build_batch_runner_image.py"],
        env_keys=["DOCKER_HOST"],
    )

    assert build.status is RunStatus.SUCCEEDED
    assert build.finished_at is not None
    assert build.pushed_digest == "ge/batch-runner@sha256:" + "a" * 64
    assert build.build_command == ("uv run python scripts/build_batch_runner_image.py")
    assert build.build_env_keys == ["DOCKER_HOST"]


def test_rebuilding_message_names_the_digest_and_start_time() -> None:
    build = RunnerImageBuild(contract_digest=DIGEST, executor="beast_ssh")
    build.requested_at = datetime(2026, 9, 9, tzinfo=UTC)

    message = rebuilding_message(build)

    assert message == (
        f"runner image is being rebuilt for contract {DIGEST}, "
        "started 2026-09-09T00:00:00+00:00"
    )
