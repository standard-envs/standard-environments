"""233c-2: runner-image builds, keyed by the wanted contract digest."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, RunnerImageBuild
from ge_api.services.runner_image_builds import (
    build_status_note,
    claim_next_pending_build,
    ensure_runner_image_build,
    latest_succeeded_finished_at,
    rebuilding_message,
    record_build_failed,
    record_build_succeeded,
    record_published_image,
    refresh_heartbeat,
    sweep_stale_running_builds,
)
from ge_api.testing import as_user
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
    claimed = await claim_next_pending_build(session, executors=["beast_ssh"])
    assert claimed is not None and claimed.id == first.id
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
    claimed = await claim_next_pending_build(session, executors=["beast_ssh"])
    assert claimed is not None and claimed.id == build.id
    await record_build_failed(session, build, error="exit 1: no space left on device")

    note = await build_status_note(session, DIGEST)

    # Round 1 #10: the raw error (paths, hosts) stays on the row and in worker logs.
    assert note == (
        f" (last rebuild failed {build.finished_at.isoformat()}, "
        f"build {str(build.id)[:8]}; see worker logs)"
    )
    assert "no space left" not in note


async def test_build_status_note_is_none_with_no_history(
    session: AsyncSession,
) -> None:
    assert await build_status_note(session, "never-requested") is None


async def test_build_status_note_is_none_after_a_failure_is_later_fixed(
    session: AsyncSession,
) -> None:
    """233c-2 review finding 7: red before -- a stale failure must not
    outrank a later success for the same digest."""
    first = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )
    claimed = await claim_next_pending_build(session, executors=["beast_ssh"])
    assert claimed is not None and claimed.id == first.id
    await record_build_failed(session, first, error="ssh: connection refused")
    second = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )
    claimed = await claim_next_pending_build(session, executors=["beast_ssh"])
    assert claimed is not None and claimed.id == second.id
    await record_build_succeeded(
        session,
        second,
        pushed_digest="ge/batch-runner@sha256:" + "d" * 64,
        argv=["uv"],
        env_keys=[],
    )

    assert await build_status_note(session, DIGEST) is None


async def test_claim_next_pending_build_claims_the_oldest_allowed_row(
    session: AsyncSession,
) -> None:
    pending = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )

    claimed = await claim_next_pending_build(session, executors=["beast_ssh"])

    assert claimed is not None
    assert claimed.id == pending.id
    assert claimed.status is RunStatus.RUNNING
    assert claimed.started_at is not None
    assert claimed.heartbeat_at is not None
    # Claimed rows are running, not pending -- claiming again finds nothing.
    assert await claim_next_pending_build(session, executors=["beast_ssh"]) is None


async def test_claim_next_pending_build_refuses_while_any_row_is_running(
    session: AsyncSession,
) -> None:
    """233c-2 review finding 4: red before -- concurrent builds for different
    digests both push the mutable `:main` tag."""
    running = RunnerImageBuild(
        contract_digest="other-digest", executor="beast_ssh", status=RunStatus.RUNNING
    )
    session.add(running)
    await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )
    await session.flush()

    assert await claim_next_pending_build(session, executors=["beast_ssh"]) is None


async def test_claim_next_pending_build_skips_a_row_this_worker_cannot_run(
    session: AsyncSession,
) -> None:
    """233c-2 review finding 6: red before -- a worker with no SSH path to
    beast would still claim (and fail) a `beast_ssh` row."""
    await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )

    assert await claim_next_pending_build(session, executors=["cloud_build"]) is None


async def test_sweep_stale_running_builds_fails_a_lost_worker_but_not_a_fresh_one(
    session: AsyncSession,
) -> None:
    """233c-2 review finding 2: red before -- a crashed worker's row stays
    `running` forever and blocks every future claim."""
    stale = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )
    fresh = await ensure_runner_image_build(
        session, contract_digest="other-digest", executor="beast_ssh"
    )
    stale.status = RunStatus.RUNNING
    stale.heartbeat_at = datetime.now(UTC) - timedelta(seconds=200)
    fresh.status = RunStatus.RUNNING
    fresh.heartbeat_at = datetime.now(UTC)
    await session.flush()

    swept = await sweep_stale_running_builds(session, lease_seconds=120)

    assert swept == 1
    await session.refresh(stale)
    await session.refresh(fresh)
    assert stale.status is RunStatus.FAILED
    assert stale.error == "worker lost"
    assert fresh.status is RunStatus.RUNNING


async def test_refresh_heartbeat_updates_the_row(session: AsyncSession) -> None:
    build = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )
    await claim_next_pending_build(session, executors=["beast_ssh"])
    build.heartbeat_at = datetime.now(UTC) - timedelta(seconds=60)
    await session.flush()
    original = build.heartbeat_at

    await refresh_heartbeat(session, build.id)
    await session.refresh(build)

    assert build.heartbeat_at is not None
    assert original is not None and build.heartbeat_at > original


async def test_record_build_succeeded_stores_the_command_and_digest(
    session: AsyncSession,
) -> None:
    build = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )

    claimed = await claim_next_pending_build(session, executors=["beast_ssh"])

    assert claimed is not None and claimed.id == build.id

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


async def test_a_swept_build_cannot_be_completed_by_its_expired_worker(
    session: AsyncSession,
) -> None:
    """Round 2 fencing: the sweeper failed the row; the late result is discarded."""
    build = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )
    claimed = await claim_next_pending_build(session, executors=["beast_ssh"])
    assert claimed is not None
    build.heartbeat_at = datetime.now(UTC) - timedelta(seconds=3600)
    await session.flush()
    assert await sweep_stale_running_builds(session, lease_seconds=120) == 1

    recorded = await record_build_succeeded(
        session, build, pushed_digest="sha256:" + "a" * 64, argv=["x"], env_keys=[]
    )

    assert recorded is False
    await session.refresh(build)
    assert build.status is RunStatus.FAILED
    assert build.error == "worker lost"
    assert build.pushed_digest is None


async def test_claim_takes_the_advisory_lock(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 2: the running-count check and the claim are one locked step."""
    import ge_api.services.runner_image_builds as module

    statements: list[str] = []
    real_execute = session.execute

    async def spy(statement, *args, **kwargs):  # noqa: ANN001,ANN002,ANN003
        statements.append(str(statement))
        return await real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", spy)
    await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )
    await claim_next_pending_build(session, executors=["beast_ssh"])
    assert any("pg_advisory_xact_lock" in s for s in statements), statements
    assert module.CLAIM_LOCK_KEY == "runner_image_builds:claim"


async def test_sweep_is_one_conditional_update_on_the_heartbeat(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 3 #1: one conditional UPDATE; a heartbeat landing in between survives."""
    statements: list[str] = []
    real_execute = session.execute

    async def spy(statement, *args, **kwargs):  # noqa: ANN001,ANN002,ANN003
        statements.append(str(statement))
        return await real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", spy)
    await sweep_stale_running_builds(session, lease_seconds=120)
    updates = [s for s in statements if s.startswith("UPDATE runner_image_builds")]
    assert len(updates) == 1
    assert "heartbeat_at <" in updates[0]
    assert re.search(r"SET .*status", updates[0])


async def test_latest_succeeded_finished_at_ignores_failures(
    session: AsyncSession,
) -> None:
    build = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )
    assert await latest_succeeded_finished_at(session, DIGEST) is None
    claimed = await claim_next_pending_build(session, executors=["beast_ssh"])
    assert claimed is not None
    await record_build_failed(session, build, error="boom")
    assert await latest_succeeded_finished_at(session, DIGEST) is None
    second = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )
    assert await claim_next_pending_build(session, executors=["beast_ssh"]) is not None
    await record_build_succeeded(
        session, second, pushed_digest="sha256:" + "b" * 64, argv=["x"], env_keys=[]
    )
    assert await latest_succeeded_finished_at(session, DIGEST) == second.finished_at


def _pending_job(*, digest: str | None, now: datetime) -> JobSubmission:
    return JobSubmission(
        submitted_by="dev-contributor",
        status=RunStatus.PENDING,
        environment="gcpbatch",
        harbor_job_config={},
        attempts=0,
        max_attempts=3,
        available_at=now,
        runner_contract_digest=digest,
    )


async def test_record_build_failed_leaves_waiting_jobs_pending(
    session: AsyncSession, users: dict[str, str], client: httpx.AsyncClient
) -> None:
    """426: red before -- a failed build must not fail the jobs it was
    gating; they stay PENDING and the lane row names the failure instead."""
    build = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )
    build.status = RunStatus.RUNNING
    waiting = _pending_job(digest=DIGEST, now=datetime.now(UTC))
    session.add(waiting)
    await session.flush()

    diagnostic = "checkout failed on builder.internal at /srv/private/runner-checkout"
    await record_build_failed(session, build, error=diagnostic)

    await session.refresh(waiting)
    await session.refresh(build)
    assert waiting.status is RunStatus.PENDING
    assert waiting.failure_reason is None
    assert waiting.last_error is None
    assert build.error == diagnostic
    response = await client.get(
        f"/jobs/{waiting.job_id}", headers=as_user(users["contributor"])
    )
    assert response.status_code == 200
    assert response.json()["status"] == "pending"
    assert "builder.internal" not in response.text
    assert "/srv/private/runner-checkout" not in response.text

    note = await build_status_note(session, DIGEST)
    assert note is not None
    assert "last rebuild failed" in note

    # A later successful build for the same digest admits it normally --
    # nothing had to "resurrect" a job that was never failed.
    second = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )
    second.status = RunStatus.RUNNING
    await record_build_succeeded(
        session,
        second,
        pushed_digest="ge/batch-runner@sha256:" + "b" * 64,
        argv=["true"],
        env_keys=[],
    )
    await session.refresh(waiting)
    assert waiting.status is RunStatus.PENDING


async def test_sweep_stale_running_builds_leaves_waiting_jobs_pending(
    session: AsyncSession, users: dict[str, str]
) -> None:
    """426: the `worker lost` sweep is a build failure too -- it must not
    fail the jobs it was gating either."""
    build = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )
    build.status = RunStatus.RUNNING
    build.heartbeat_at = datetime.now(UTC) - timedelta(seconds=200)
    waiting = _pending_job(digest=DIGEST, now=datetime.now(UTC))
    session.add(waiting)
    await session.flush()

    await sweep_stale_running_builds(session, lease_seconds=120)

    await session.refresh(waiting)
    assert waiting.status is RunStatus.PENDING
    assert waiting.failure_reason is None


async def test_record_published_image_opens_the_claim_gate_once(
    session: AsyncSession, users: dict[str, str]
) -> None:
    """426 (Codex): red before -- a CI-published image left stamped jobs
    unclaimable because nothing recorded a SUCCEEDED build for the digest."""
    from ge_worker.store import claim_readiness_conditions

    now = datetime.now(UTC)
    waiting = _pending_job(digest=DIGEST, now=now)
    session.add(waiting)
    await session.flush()
    claimable = sa.select(JobSubmission.job_id).where(*claim_readiness_conditions(now))
    assert waiting.job_id not in set(await session.scalars(claimable))

    reference = "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "c" * 64
    assert (
        await record_published_image(
            session,
            contract_digest=DIGEST,
            provider="gcpbatch",
            pushed_digest=reference,
        )
        is True
    )
    assert waiting.job_id in set(await session.scalars(claimable))
    # Idempotent: the next reconcile pass must not add a second row.
    assert (
        await record_published_image(
            session,
            contract_digest=DIGEST,
            provider="gcpbatch",
            pushed_digest=reference,
        )
        is False
    )
    assert await _count(session, DIGEST) == 1
    row = await session.scalar(
        sa.select(RunnerImageBuild).where(RunnerImageBuild.contract_digest == DIGEST)
    )
    assert row is not None
    assert row.executor == "ci_published"
    assert row.pushed_digest == reference
    assert row.status is RunStatus.SUCCEEDED
