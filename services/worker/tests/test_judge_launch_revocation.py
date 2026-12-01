"""Concurrent own-key judge launch and credential revocation ordering."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa
from harbor_fixtures import job_result, rung_trial
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)
from test_job_submission import (
    CONTRIBUTOR,
    FakeRunner,
    RecordingGatewayRoutes,
    _own_key_price,
    _saved_key,
    _smoke_proven_gateway_registry,
)

from ge_api.db.tables import Contributor, JobSubmission, User, UserCredential
from ge_api.services.bundles import ingest_bundle
from ge_api.services.credentials import revoke_credential
from ge_api.services.jobs import submit_task_job
from ge_api.testing import write_bundle
from ge_core.adapters.factory import build_services
from ge_core.config import Settings
from ge_core.models.credential import CredentialProvider
from ge_core.models.user import ContributorStatus
from ge_core.ports.gateway_route import (
    GatewayRoute,
    GatewayRouteRequest,
    GatewayRuntime,
)
from ge_core.ports.identity import Role
from ge_core.ports.model_gateway import ModelTarget
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage
from ge_core.run_plugins import JUDGE_ROLE, role_route_id
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings
from ge_worker.testing import drive

_LOCK_SETTLE_SECONDS = 0.5


async def wait_until_blocked_or_done(
    engine: AsyncEngine,
    blocker_pid: int,
    waiter: asyncio.Task[object],
    *,
    lock_sql: str = "PG_ADVISORY_XACT_LOCK",
    lock_param: str | None = "credential-admission",
) -> bool:
    """Wait once for *waiter* itself to dispatch its contested *lock_sql* statement and
    enter Postgres's lock wait, then read `pg_blocking_pids` once (zero polling)."""
    locking_sent = asyncio.Event()
    needle = lock_sql.upper()

    def on_execute(
        _conn: object,
        _cursor: object,
        statement: str,
        parameters: object,
        *_rest: object,
    ) -> None:
        """Fire only when *waiter*'s own task sends the target locking SQL."""
        if asyncio.current_task() is not waiter or needle not in statement.upper():
            return
        if lock_param is None:
            locking_sent.set()
            return
        values = (
            parameters.values()
            if isinstance(parameters, Mapping)
            else parameters
            if isinstance(parameters, (tuple, list))
            else ()
        )
        if any(lock_param in str(val) for val in values):
            locking_sent.set()

    sa.event.listen(engine.sync_engine, "before_cursor_execute", on_execute)
    sent_task = asyncio.create_task(locking_sent.wait())
    try:
        await asyncio.wait({waiter, sent_task}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", on_execute)
        sent_task.cancel()
        await asyncio.gather(sent_task, return_exceptions=True)
    if waiter.done():
        return False
    done, _ = await asyncio.wait({waiter}, timeout=_LOCK_SETTLE_SECONDS)
    if done:
        return False
    async with engine.connect() as probe:
        blocked = bool(
            await probe.scalar(
                sa.text(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                    "WHERE :pid = ANY(pg_blocking_pids(pid)))"
                ),
                {"pid": blocker_pid},
            )
        )
        await probe.rollback()
    if not blocked:
        raise AssertionError(
            f"waiter neither finished nor blocked on backend {blocker_pid}"
        )
    return True


async def _setup_judge_launch(
    isolated_engine: AsyncEngine,
    bundle_storage: ObjectStorage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    share_agent_credential: bool,
    lifecycle: RecordingGatewayRoutes,
) -> tuple[async_sessionmaker[AsyncSession], JobService, JobSubmission, UserCredential]:
    """Seed one queued own-key judge job whose agent may share the credential."""
    _own_key_price(monkeypatch)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    agent_name = "claude-code" if share_agent_credential else "goose"
    async with factory() as setup:
        setup.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
        await setup.flush()
        setup.add(
            Contributor(
                user_id="dev-contributor",
                handle="dev-contributor",
                status=ContributorStatus.ACTIVE,
            )
        )
        await setup.flush()
        ingested = await ingest_bundle(
            setup,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / f"judge-race-bundle-{share_agent_credential}"),
            layered=True,
        )
        runner = FakeRunner(
            job_result(
                [rung_trial(agent_name, 0.0, task_name=ingested.task.qualified_name)]
            )
        )
        runner.status_value = RunStatus.RUNNING
        settings = Settings(
            data_dir=tmp_path / f"judge-race-data-{share_agent_credential}",
            cheaperinference_byok_enabled=True,
        )
        services = replace(
            build_services(settings),
            storage=bundle_storage,
            runner=runner,
            gateway_route_lifecycle=lifecycle,
        )
        service = JobService(factory, services, WorkerSettings(max_attempts=2))
        judge = await _saved_key(setup, service, CredentialProvider.ANTHROPIC)
        job = await submit_task_job(
            setup,
            ingested.task,
            meter=service._services.meter,
            model_catalogs=[],
            agents=["claude-code"] if share_agent_credential else [],
            targets=(
                None
                if share_agent_credential
                else [ModelTarget("goose", "openai/gpt-4.1")]
            ),
            submitted_by="dev-contributor",
            platform_gateway=None if share_agent_credential else lifecycle,
            harness_registry=_smoke_proven_gateway_registry(),
            credential_id=judge.credential_id if share_agent_credential else None,
            judge_credential_id=judge.credential_id,
            env={"REWARDKIT_JUDGE": "openai/byok/anthropic/claude-opus-5-5"},
            cheaperinference_byok_enabled=True,
            may_spend_owner_keys=True,
        )
        await setup.commit()
    return factory, service, job, judge


async def test_revoking_an_own_key_judge_during_launch_waits_for_route_commit(
    isolated_engine: AsyncEngine,
    bundle_storage: ObjectStorage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Revoking an own-key judge login while its route is uncommitted blocks on the
    shared admission lock, so its snapshot cancels the job once launch commits."""
    launch_paused = asyncio.Event()
    resume_launch = asyncio.Event()
    launch_pid: list[int] = []
    judge_route_id: UUID | None = None

    class PausingRoutes(RecordingGatewayRoutes):
        """Pause judge-key minting while `PluginRunGatewayRoute` is uncommitted."""

        async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute:
            """Hold on the judge route until `pg_blocking_pids` sees revoke waiting."""
            if request.job_id == judge_route_id:
                launch_paused.set()
                await resume_launch.wait()
            return await super().prepare(request)

    factory, service, job, judge = await _setup_judge_launch(
        isolated_engine,
        bundle_storage,
        tmp_path,
        monkeypatch,
        share_agent_credential=False,
        lifecycle=PausingRoutes(),
    )
    judge_route_id = role_route_id(job.job_id, JUDGE_ROLE)
    real_judge_runtime = service._judge_gateway_runtime

    async def record_pid_and_prepare(
        session: AsyncSession,
        target: JobSubmission,
        credential_id: UUID | None,
        selector: str | None,
        *,
        beside_agent_mint: bool,
    ) -> GatewayRuntime | None:
        """Capture the launch backend PID on the open transaction before `prepare`."""
        pid = await session.scalar(sa.text("SELECT pg_backend_pid()"))
        assert isinstance(pid, int)
        launch_pid.append(pid)
        return await real_judge_runtime(
            session,
            target,
            credential_id,
            selector,
            beside_agent_mint=beside_agent_mint,
        )

    monkeypatch.setattr(service, "_judge_gateway_runtime", record_pid_and_prepare)
    shared_admission_locks = 0

    def count_shared_admission(
        _conn: object, _cursor: object, statement: str, *_rest: object
    ) -> None:
        """Count shared credential-admission locks taken during judge launch."""
        nonlocal shared_admission_locks
        if "PG_ADVISORY_XACT_LOCK_SHARED" in statement.upper():
            shared_admission_locks += 1

    sa.event.listen(
        isolated_engine.sync_engine, "before_cursor_execute", count_shared_admission
    )

    async def revoke() -> None:
        """Revoke the judge login on a second session while launch holds its route."""
        async with factory() as revoker, revoker.begin():
            await revoke_credential(
                revoker,
                credential_id=judge.credential_id,
                user_id="dev-contributor",
            )

    launch_task = asyncio.create_task(drive(service))
    revoke_task: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(launch_paused.wait(), timeout=15)
        revoke_task = asyncio.create_task(revoke())
        blocked = await asyncio.wait_for(
            wait_until_blocked_or_done(isolated_engine, launch_pid[0], revoke_task),
            timeout=15,
        )
        resume_launch.set()
        await asyncio.wait_for(asyncio.gather(launch_task, revoke_task), timeout=15)
    finally:
        resume_launch.set()
        for task in (launch_task, revoke_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(t for t in (launch_task, revoke_task) if t is not None),
            return_exceptions=True,
        )
        sa.event.remove(
            isolated_engine.sync_engine,
            "before_cursor_execute",
            count_shared_admission,
        )
    assert blocked
    assert shared_admission_locks == 1
    async with factory() as check:
        persisted = await check.get_one(JobSubmission, job.job_id)
    assert persisted.cancel_requested_at is not None


async def test_revoking_a_shared_agent_and_judge_login_during_launch_does_not_deadlock(
    isolated_engine: AsyncEngine,
    bundle_storage: ObjectStorage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When agent and own-key judge share one credential, `claim_and_launch` locks
    admission before `UserCredential FOR UPDATE` so revoke cannot deadlock."""
    launch_paused = asyncio.Event()
    resume_launch = asyncio.Event()
    launch_pid: list[int] = []
    factory, service, job, judge = await _setup_judge_launch(
        isolated_engine,
        bundle_storage,
        tmp_path,
        monkeypatch,
        share_agent_credential=True,
        lifecycle=RecordingGatewayRoutes(),
    )
    real_task_secrets = service._task_secrets

    async def pause_after_agent_lock(
        session: AsyncSession, target: JobSubmission, names: set[str]
    ) -> tuple[dict[str, str], set[UUID]]:
        """Hold after `resolve_job_credentials` locked the shared credential row."""
        pid = await session.scalar(sa.text("SELECT pg_backend_pid()"))
        assert isinstance(pid, int)
        launch_pid.append(pid)
        launch_paused.set()
        await resume_launch.wait()
        return await real_task_secrets(session, target, names)

    monkeypatch.setattr(service, "_task_secrets", pause_after_agent_lock)

    async def revoke() -> None:
        """Revoke the shared login on a second session once launch holds its locks."""
        async with factory() as revoker, revoker.begin():
            await revoke_credential(
                revoker,
                credential_id=judge.credential_id,
                user_id="dev-contributor",
            )

    launch_task = asyncio.create_task(drive(service))
    revoke_task: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(launch_paused.wait(), timeout=15)
        revoke_task = asyncio.create_task(revoke())
        blocked = await asyncio.wait_for(
            wait_until_blocked_or_done(isolated_engine, launch_pid[0], revoke_task),
            timeout=15,
        )
        resume_launch.set()
        await asyncio.wait_for(asyncio.gather(launch_task, revoke_task), timeout=15)
    finally:
        resume_launch.set()
        for task in (launch_task, revoke_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(t for t in (launch_task, revoke_task) if t is not None),
            return_exceptions=True,
        )
    assert blocked
    async with factory() as check:
        persisted = await check.get_one(JobSubmission, job.job_id)
    assert persisted.cancel_requested_at is not None


async def test_wait_until_blocked_or_done_waits_for_target_lock_on_waiter_task(
    isolated_engine: AsyncEngine,
) -> None:
    """`wait_until_blocked_or_done` ignores unrelated sessions and earlier uncontended
    locks even when a slow intermediate query exceeds the settle window."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    release_holder = asyncio.Event()
    holder_ready = asyncio.Event()
    holder_pid: list[int] = []

    async def hold_target() -> None:
        """Hold the contested advisory lock until the assertion completes."""
        async with factory() as session, session.begin():
            pid = await session.scalar(sa.text("SELECT pg_backend_pid()"))
            assert isinstance(pid, int)
            holder_pid.append(pid)
            await session.execute(
                sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
                {"scope": "target-scope"},
            )
            holder_ready.set()
            await release_holder.wait()

    async def bystander_lock() -> None:
        """Issue an unrelated `target-scope` lock on a different asyncio task."""
        async with factory() as bystander, bystander.begin():
            await bystander.execute(
                sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
                {"scope": "target-scope-bystander"},
            )

    async def slow_waiter() -> None:
        """Take an uncontended lock, run a >250ms query, then block on target."""
        await asyncio.create_task(bystander_lock())
        async with factory() as session, session.begin():
            await session.execute(
                sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
                {"scope": "uncontended-first"},
            )
            await session.execute(sa.text("SELECT pg_sleep(0.35)"))
            await session.execute(
                sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
                {"scope": "target-scope"},
            )

    holder_task = asyncio.create_task(hold_target())
    waiter_task: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(holder_ready.wait(), timeout=5)
        waiter_task = asyncio.create_task(slow_waiter())
        blocked = await asyncio.wait_for(
            wait_until_blocked_or_done(
                isolated_engine,
                holder_pid[0],
                waiter_task,
                lock_param="target-scope",
            ),
            timeout=5,
        )
        assert blocked
        release_holder.set()
        await asyncio.wait_for(asyncio.gather(holder_task, waiter_task), timeout=5)
    finally:
        release_holder.set()
        for task in (holder_task, waiter_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(t for t in (holder_task, waiter_task) if t is not None),
            return_exceptions=True,
        )
