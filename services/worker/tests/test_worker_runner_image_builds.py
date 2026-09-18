"""233c-2: the worker poller runs runner-image builds off the Harbor path,
as a tracked background task so a slow build never blocks the tick loop.

The background task opens its own DB session from a real `async_sessionmaker`
bound to the shared `engine` -- the transactional, always-rolled-back `session`
fixture used elsewhere would be invisible to it (uncommitted, single
connection), so every test here uses `engine` and cleans up its own rows.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from ge_api.db.tables import RunnerImageBuild
from ge_api.services.runner_image_builds import ensure_runner_image_build
from ge_core.config import GcpBatchSettings, Settings
from ge_core.ports.runner import RunStatus
from ge_worker import runner_image_builds as poller_module
from ge_worker.runner_image_builds import advance_runner_image_builds
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

DIGEST = "feedface12345678"


class _FakeGcpRunner:
    def __init__(self) -> None:
        self.reset_calls = 0

    def reset_contract_cache(self) -> None:
        self.reset_calls += 1


class _FakeAwsRunner:
    def __init__(self) -> None:
        self.reset_calls = 0

    def reset_contract_cache(self) -> None:
        self.reset_calls += 1


class _Outcome:
    def __init__(self, *, pushed_digest=None, error=None) -> None:
        self.argv = ["uv", "run", "python", "scripts/build_batch_runner_image.py"]
        self.env_keys = ["DOCKER_HOST"]
        self.pushed_digest = pushed_digest
        self.error = error


@pytest.fixture(autouse=True)
def _fake_runner_types(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(poller_module, "GcpBatchRunner", _FakeGcpRunner)
    monkeypatch.setattr(poller_module, "AwsBatchRunner", _FakeAwsRunner)


def _services(gcp: object | None, aws: object | None) -> SimpleNamespace:
    runners = {"gcpbatch": gcp, "awsbatch": aws}
    settings = SimpleNamespace(runner_image_beast_build_enabled=True)
    return SimpleNamespace(settings=settings, runner_for=lambda env: runners.get(env))


async def _create_build(
    factory: async_sessionmaker, *, digest: str = DIGEST, executor: str = "beast_ssh"
) -> RunnerImageBuild:
    async with factory() as session:
        build = await ensure_runner_image_build(
            session, contract_digest=digest, executor=executor
        )
        await session.commit()
    return build


async def _reread(factory: async_sessionmaker, build_id) -> RunnerImageBuild:
    async with factory() as session:
        return await session.get(RunnerImageBuild, build_id)


async def _delete(engine: AsyncEngine, build_id) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            sa.delete(RunnerImageBuild).where(RunnerImageBuild.id == build_id)
        )


async def test_no_pending_build_touches_nothing(engine: AsyncEngine) -> None:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        touched, task = await advance_runner_image_builds(
            session,
            factory,
            _services(None, None),
            executors=["beast_ssh"],
            current_task=None,
        )
    assert (touched, task) == (0, None)


async def test_a_successful_build_records_the_digest_and_busts_both_caches(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Red before: without the poller the row stays pending forever."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    build = await _create_build(factory)

    async def fake_build(
        digest: str, settings: object, provider: str = "gcpbatch"
    ) -> _Outcome:
        assert digest == DIGEST
        return _Outcome(pushed_digest="ge/batch-runner@sha256:" + "c" * 64)

    monkeypatch.setitem(
        poller_module.RUNNER_IMAGE_BUILD_EXECUTORS,
        "beast_ssh",
        SimpleNamespace(name="beast_ssh", build=fake_build),
    )
    gcp, aws = _FakeGcpRunner(), _FakeAwsRunner()

    try:
        async with factory() as session:
            touched, task = await advance_runner_image_builds(
                session,
                factory,
                _services(gcp, aws),
                executors=["beast_ssh"],
                current_task=None,
            )
        assert touched == 1
        assert task is not None
        await task

        refreshed = await _reread(factory, build.id)
        assert refreshed.status is RunStatus.SUCCEEDED
        assert refreshed.pushed_digest == "ge/batch-runner@sha256:" + "c" * 64
        assert gcp.reset_calls == 1
        assert aws.reset_calls == 1
    finally:
        await _delete(engine, build.id)


async def test_a_failed_build_records_the_error_and_never_busts_caches(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    build = await _create_build(factory)

    async def fake_build(
        digest: str, settings: object, provider: str = "gcpbatch"
    ) -> _Outcome:
        return _Outcome(error="ssh: connection refused")

    monkeypatch.setitem(
        poller_module.RUNNER_IMAGE_BUILD_EXECUTORS,
        "beast_ssh",
        SimpleNamespace(name="beast_ssh", build=fake_build),
    )
    gcp, aws = _FakeGcpRunner(), _FakeAwsRunner()

    try:
        async with factory() as session:
            touched, task = await advance_runner_image_builds(
                session,
                factory,
                _services(gcp, aws),
                executors=["beast_ssh"],
                current_task=None,
            )
        assert touched == 1
        await task

        refreshed = await _reread(factory, build.id)
        assert refreshed.status is RunStatus.FAILED
        assert refreshed.error == "ssh: connection refused"
        assert gcp.reset_calls == 0
        assert aws.reset_calls == 0
    finally:
        await _delete(engine, build.id)


async def test_an_executor_exception_is_recorded_rather_than_raised(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    build = await _create_build(factory)

    async def fake_build(
        digest: str, settings: object, provider: str = "gcpbatch"
    ) -> _Outcome:
        raise RuntimeError("boom")

    monkeypatch.setitem(
        poller_module.RUNNER_IMAGE_BUILD_EXECUTORS,
        "beast_ssh",
        SimpleNamespace(name="beast_ssh", build=fake_build),
    )

    try:
        async with factory() as session:
            touched, task = await advance_runner_image_builds(
                session,
                factory,
                _services(None, None),
                executors=["beast_ssh"],
                current_task=None,
            )
        assert touched == 1
        await task

        refreshed = await _reread(factory, build.id)
        assert refreshed.status is RunStatus.FAILED
        assert "boom" in refreshed.error
    finally:
        await _delete(engine, build.id)


async def test_an_unknown_executor_fails_the_row_with_a_clear_error(
    engine: AsyncEngine,
) -> None:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    build = await _create_build(factory, executor="does_not_exist")

    try:
        async with factory() as session:
            touched, task = await advance_runner_image_builds(
                session,
                factory,
                _services(None, None),
                executors=["does_not_exist"],
                current_task=None,
            )
        assert touched == 1
        await task

        refreshed = await _reread(factory, build.id)
        assert refreshed.status is RunStatus.FAILED
        assert refreshed.error == "unknown runner image build executor: does_not_exist"
    finally:
        await _delete(engine, build.id)


async def test_advance_returns_a_task_without_awaiting_the_build(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """233c-2 review finding 1: red before -- the old poller awaited the
    build inline, so a slow build blocked everything else in the tick."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    build = await _create_build(factory)
    unblock = asyncio.Event()

    async def slow_build(
        digest: str, settings: object, provider: str = "gcpbatch"
    ) -> _Outcome:
        await unblock.wait()
        return _Outcome(pushed_digest="ge/batch-runner@sha256:" + "e" * 64)

    monkeypatch.setitem(
        poller_module.RUNNER_IMAGE_BUILD_EXECUTORS,
        "beast_ssh",
        SimpleNamespace(name="beast_ssh", build=slow_build),
    )

    try:
        started = time.monotonic()
        async with factory() as session:
            touched, task = await advance_runner_image_builds(
                session,
                factory,
                _services(None, None),
                executors=["beast_ssh"],
                current_task=None,
            )
        elapsed = time.monotonic() - started

        assert elapsed < 2.0
        assert touched == 1
        assert task is not None
        assert not task.done()

        # A second call while the build is running must not start a second one.
        async with factory() as session:
            touched_again, same_task = await advance_runner_image_builds(
                session,
                factory,
                _services(None, None),
                executors=["beast_ssh"],
                current_task=task,
            )
        assert touched_again == 0
        assert same_task is task

        unblock.set()
        await task

        refreshed = await _reread(factory, build.id)
        assert refreshed.status is RunStatus.SUCCEEDED
    finally:
        await _delete(engine, build.id)


async def test_tick_does_not_block_on_a_slow_runner_image_build(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """233c-2 review finding 1: the same guarantee at the `JobService.tick()`
    level -- the tick this build was claimed on returns immediately."""
    from ge_core.adapters.factory import build_services

    factory = async_sessionmaker(engine, expire_on_commit=False)
    build = await _create_build(factory)
    unblock = asyncio.Event()

    async def slow_build(
        digest: str, settings: object, provider: str = "gcpbatch"
    ) -> _Outcome:
        await unblock.wait()
        return _Outcome(pushed_digest="ge/batch-runner@sha256:" + "f" * 64)

    monkeypatch.setitem(
        poller_module.RUNNER_IMAGE_BUILD_EXECUTORS,
        "beast_ssh",
        SimpleNamespace(name="beast_ssh", build=slow_build),
    )
    settings = WorkerSettings(runner_image_build_executors=["beast_ssh"])
    services = build_services(Settings(gcpbatch=GcpBatchSettings()))
    worker = JobService(factory, services, settings)

    try:
        started = time.monotonic()
        await worker.tick()
        elapsed = time.monotonic() - started

        assert elapsed < 2.0
        assert worker._runner_image_build_task is not None
        assert not worker._runner_image_build_task.done()

        await worker.tick()  # must not start a second build
        assert not worker._runner_image_build_task.done()

        unblock.set()
        await worker._runner_image_build_task

        refreshed = await _reread(factory, build.id)
        assert refreshed.status is RunStatus.SUCCEEDED
    finally:
        await _delete(engine, build.id)


async def test_no_build_leaves_no_open_transaction(engine: AsyncEngine) -> None:
    """Round 3 #3: the claim's advisory lock must not outlive a no-build tick."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        touched, task = await advance_runner_image_builds(
            session,
            factory,
            _services(_FakeGcpRunner(), _FakeAwsRunner()),
            executors=["beast_ssh"],
            current_task=None,
        )
        assert (touched, task) == (0, None)
        assert not session.in_transaction()


async def test_no_session_is_held_while_the_executor_runs(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 3 #4: a 30-minute build must not pin a pooled connection."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    build = await _create_build(factory)
    open_sessions = [0]

    class _CountingCtx:
        def __init__(self) -> None:
            self._inner = factory()

        async def __aenter__(self):  # noqa: ANN204
            open_sessions[0] += 1
            return await self._inner.__aenter__()

        async def __aexit__(self, *exc):  # noqa: ANN002,ANN204
            open_sessions[0] -= 1
            return await self._inner.__aexit__(*exc)

    seen_during_build: list[int] = []

    async def probe_build(
        digest: str, settings: object, provider: str = "gcpbatch"
    ) -> _Outcome:
        seen_during_build.append(open_sessions[0])
        return _Outcome(pushed_digest="ge/batch-runner@sha256:" + "d" * 64)

    monkeypatch.setitem(
        poller_module.RUNNER_IMAGE_BUILD_EXECUTORS,
        "beast_ssh",
        SimpleNamespace(name="beast_ssh", build=probe_build),
    )
    try:
        async with factory() as session:
            claimed = await poller_module.claim_next_pending_build(
                session, executors=["beast_ssh"]
            )
            assert claimed is not None
            await session.commit()
        await poller_module._run_runner_image_build(
            lambda: _CountingCtx(),
            build.id,
            _services(_FakeGcpRunner(), _FakeAwsRunner()),
        )
        assert seen_during_build == [0]
        refreshed = await _reread(factory, build.id)
        assert refreshed.status is RunStatus.SUCCEEDED
    finally:
        await _delete(engine, build.id)


async def test_bounded_heartbeat_loss_stops_the_build(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 4: three failed heartbeats cancel the executor and fail the row."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    build = await _create_build(factory)
    cancelled = asyncio.Event()
    started = asyncio.Event()

    async def never_finishes(
        digest: str, settings: object, provider: str = "gcpbatch"
    ) -> _Outcome:
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("unreachable")

    async def broken_heartbeat(session, build_id):  # noqa: ANN001
        await started.wait()
        raise RuntimeError("db unreachable")

    monkeypatch.setitem(
        poller_module.RUNNER_IMAGE_BUILD_EXECUTORS,
        "beast_ssh",
        SimpleNamespace(name="beast_ssh", build=never_finishes),
    )
    monkeypatch.setattr(poller_module, "refresh_heartbeat", broken_heartbeat)
    monkeypatch.setattr(poller_module, "_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    try:
        async with factory() as session:
            assert await poller_module.claim_next_pending_build(
                session, executors=["beast_ssh"]
            )
            await session.commit()
        await asyncio.wait_for(
            poller_module._run_runner_image_build(
                factory, build.id, _services(_FakeGcpRunner(), _FakeAwsRunner())
            ),
            timeout=10,
        )
        assert cancelled.is_set()
        refreshed = await _reread(factory, build.id)
        assert refreshed.status is RunStatus.FAILED
        assert refreshed.error.startswith("heartbeat lost")
    finally:
        await _delete(engine, build.id)


async def test_a_transient_terminal_write_failure_is_retried(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 4: the success is persisted on the second attempt, not swept as lost."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    build = await _create_build(factory)
    attempts = [0]
    real = poller_module.record_build_succeeded

    async def flaky(session, b, **kwargs):  # noqa: ANN001,ANN003
        attempts[0] += 1
        if attempts[0] == 1:
            raise RuntimeError("connection reset")
        return await real(session, b, **kwargs)

    monkeypatch.setattr(poller_module, "record_build_succeeded", flaky)
    monkeypatch.setattr(poller_module, "_PERSIST_BACKOFF_SECONDS", 0.01)
    monkeypatch.setitem(
        poller_module.RUNNER_IMAGE_BUILD_EXECUTORS,
        "beast_ssh",
        SimpleNamespace(
            name="beast_ssh",
            build=lambda d, s, p: _outcome_coro("ge/batch-runner@sha256:" + "e" * 64),
        ),
    )
    try:
        async with factory() as session:
            assert await poller_module.claim_next_pending_build(
                session, executors=["beast_ssh"]
            )
            await session.commit()
        await poller_module._run_runner_image_build(
            factory, build.id, _services(_FakeGcpRunner(), _FakeAwsRunner())
        )
        assert attempts[0] == 2
        refreshed = await _reread(factory, build.id)
        assert refreshed.status is RunStatus.SUCCEEDED
    finally:
        await _delete(engine, build.id)


async def _outcome_coro(pushed: str) -> _Outcome:
    return _Outcome(pushed_digest=pushed)


async def test_background_detection_enqueues_both_providers_without_a_launch(
    engine, monkeypatch
):
    from ge_api.services.run_group_lanes import LaneStatus, lane_for

    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(poller_module, "worker_runner_contract_digest", lambda: DIGEST)

    async def stale(services, session):
        return [
            LaneStatus(lane_for(provider), ["runner_image_behind_contract: stale"])
            for provider in ("gcpbatch", "awsbatch")
        ]

    monkeypatch.setattr(poller_module, "lane_readiness", stale)
    services = SimpleNamespace(
        settings=SimpleNamespace(
            runner_image_build_executor="beast_ssh",
            runner_image_beast_build_enabled=True,
        )
    )
    ids = []
    try:
        async with factory() as session:
            await poller_module.reconcile_runner_images(session, services)
            await poller_module.reconcile_runner_images(session, services)
            rows = list(
                await session.scalars(
                    sa.select(RunnerImageBuild).where(
                        RunnerImageBuild.contract_digest == DIGEST
                    )
                )
            )
            ids = [row.id for row in rows]
            assert sorted(row.provider for row in rows) == ["awsbatch", "gcpbatch"]
            assert all(row.status is RunStatus.PENDING for row in rows)
    finally:
        for id in ids:
            await _delete(engine, id)


async def test_reconcile_never_queues_a_beast_build_when_ci_managed(
    engine, monkeypatch
):
    """426: red before -- with the beast fallback off, CI is the publisher
    and a behind-contract lane must never get a worker-initiated build."""
    from ge_api.services.run_group_lanes import LaneStatus, lane_for

    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(poller_module, "worker_runner_contract_digest", lambda: DIGEST)

    async def stale(services, session):
        return [LaneStatus(lane_for("gcpbatch"), ["runner_image_behind_contract: x"])]

    monkeypatch.setattr(poller_module, "lane_readiness", stale)
    services = SimpleNamespace(
        settings=SimpleNamespace(
            runner_image_build_executor="beast_ssh",
            runner_image_beast_build_enabled=False,
        )
    )
    rows: list[RunnerImageBuild] = []
    try:
        async with factory() as session:
            touched = await poller_module.reconcile_runner_images(session, services)
            rows = list(
                await session.scalars(
                    sa.select(RunnerImageBuild).where(
                        RunnerImageBuild.contract_digest == DIGEST
                    )
                )
            )
        assert touched == 0
        assert rows == []
    finally:
        # A future regression that starts queuing a build here must not
        # contaminate later tests sharing this digest.
        for row in rows:
            await _delete(engine, row.id)


class _VerifyingRunner:
    def __init__(self, verified: list[str]) -> None:
        self.verified = verified
        self.asked: list[str] = []

    async def verified_contract_images(self, contract: str) -> list[str]:
        self.asked.append(contract)
        return self.verified


async def test_reconcile_records_only_a_positively_verified_ci_image(
    engine, monkeypatch
):
    """426 (Codex r1, r2): red before -- a CI image was never recorded, then
    was recorded on a mere absence of mismatch; only a verified one counts."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(poller_module, "worker_runner_contract_digest", lambda: DIGEST)
    gcp_ref = "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "d" * 64
    gcp = _VerifyingRunner([gcp_ref])
    aws = _VerifyingRunner([])  # labels unreadable or another contract
    runners = {"gcpbatch": gcp, "awsbatch": aws}
    services = SimpleNamespace(
        settings=SimpleNamespace(
            runner_image_build_executor="beast_ssh",
            runner_image_beast_build_enabled=False,
        ),
        runner_for=lambda env: runners.get(env),
    )
    rows: list[RunnerImageBuild] = []
    try:
        async with factory() as session:
            touched = await poller_module.reconcile_runner_images(session, services)
            touched_again = await poller_module.reconcile_runner_images(
                session, services
            )
            # CodeRabbit: an idempotent pass still ends its read transaction.
            assert not session.in_transaction()
            rows = list(
                await session.scalars(
                    sa.select(RunnerImageBuild).where(
                        RunnerImageBuild.contract_digest == DIGEST
                    )
                )
            )
        assert (touched, touched_again) == (1, 0)
        assert gcp.asked == aws.asked == [DIGEST, DIGEST]
        assert [(r.provider, r.status, r.executor, r.pushed_digest) for r in rows] == [
            ("gcpbatch", RunStatus.SUCCEEDED, "ci_published", gcp_ref)
        ]
    finally:
        for row in rows:
            await _delete(engine, row.id)


async def test_advance_never_claims_a_pending_build_when_ci_managed(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """426 (Codex): red before -- a leftover pending row was still claimed
    and built by the worker although CI is the publisher."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    build = await _create_build(factory)

    async def must_not_build(digest: str, settings: object, provider: str = "gcpbatch"):
        raise AssertionError("no build may start while CI-managed")

    monkeypatch.setitem(
        poller_module.RUNNER_IMAGE_BUILD_EXECUTORS,
        "beast_ssh",
        SimpleNamespace(name="beast_ssh", build=must_not_build),
    )
    services = SimpleNamespace(
        settings=SimpleNamespace(runner_image_beast_build_enabled=False),
        runner_for=lambda env: None,
    )
    try:
        async with factory() as session:
            touched, task = await advance_runner_image_builds(
                session, factory, services, executors=["beast_ssh"], current_task=None
            )
        assert (touched, task) == (0, None)
        refreshed = await _reread(factory, build.id)
        assert refreshed.status is RunStatus.PENDING
    finally:
        await _delete(engine, build.id)


def test_a_verified_aws_image_is_adopted_over_the_pinned_region_image() -> None:
    """426 (Codex r2): red before -- AWS kept launching its pinned digest after
    a CI publish because nothing adopted the verified image."""
    pinned = "us-east1-docker.pkg.dev/proj/ge/aws-batch-runner@sha256:" + "a" * 64
    published = "us-east1-docker.pkg.dev/proj/ge/aws-batch-runner@sha256:" + "c" * 64
    adopted: list[str] = []
    runner = SimpleNamespace(
        regions={"us-east-2": SimpleNamespace(runner_image=pinned)},
        adopt_runner_image=adopted.append,
    )
    poller_module._adopt_pinned_image(runner, [published, pinned])
    poller_module._adopt_pinned_image(runner, [])
    assert adopted == [published]
    runner.regions["us-east-2"].runner_image = published
    poller_module._adopt_pinned_image(runner, [published])
    assert adopted == [published]
