"""233c-2: the worker poller executes runner-image builds off the Harbor path."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import RunnerImageBuild
from ge_api.services.runner_image_builds import ensure_runner_image_build
from ge_core.ports.runner import RunStatus
from ge_worker import runner_image_builds as poller_module
from ge_worker.runner_image_builds import poll_runner_image_builds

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
    return SimpleNamespace(settings=object(), runner_for=lambda env: runners.get(env))


async def test_no_pending_build_touches_nothing(session: AsyncSession) -> None:
    assert await poll_runner_image_builds(session, _services(None, None)) == 0


async def test_a_successful_build_records_the_digest_and_busts_both_caches(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Red before: without the poller the row stays pending forever."""
    build = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )
    await session.commit()

    async def fake_build(digest: str, settings: object) -> _Outcome:
        assert digest == DIGEST
        return _Outcome(pushed_digest="ge/batch-runner@sha256:" + "c" * 64)

    monkeypatch.setitem(
        poller_module.RUNNER_IMAGE_BUILD_EXECUTORS,
        "beast_ssh",
        SimpleNamespace(name="beast_ssh", build=fake_build),
    )
    gcp, aws = _FakeGcpRunner(), _FakeAwsRunner()

    touched = await poll_runner_image_builds(session, _services(gcp, aws))

    assert touched == 1
    await session.refresh(build)
    assert build.status is RunStatus.SUCCEEDED
    assert build.pushed_digest == "ge/batch-runner@sha256:" + "c" * 64
    assert gcp.reset_calls == 1
    assert aws.reset_calls == 1


async def test_a_failed_build_records_the_error_and_never_busts_caches(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    build = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )
    await session.commit()

    async def fake_build(digest: str, settings: object) -> _Outcome:
        return _Outcome(error="ssh: connection refused")

    monkeypatch.setitem(
        poller_module.RUNNER_IMAGE_BUILD_EXECUTORS,
        "beast_ssh",
        SimpleNamespace(name="beast_ssh", build=fake_build),
    )
    gcp, aws = _FakeGcpRunner(), _FakeAwsRunner()

    touched = await poll_runner_image_builds(session, _services(gcp, aws))

    assert touched == 1
    await session.refresh(build)
    assert build.status is RunStatus.FAILED
    assert build.error == "ssh: connection refused"
    assert gcp.reset_calls == 0
    assert aws.reset_calls == 0


async def test_an_executor_exception_is_recorded_rather_than_raised(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    build = await ensure_runner_image_build(
        session, contract_digest=DIGEST, executor="beast_ssh"
    )
    await session.commit()

    async def fake_build(digest: str, settings: object) -> _Outcome:
        raise RuntimeError("boom")

    monkeypatch.setitem(
        poller_module.RUNNER_IMAGE_BUILD_EXECUTORS,
        "beast_ssh",
        SimpleNamespace(name="beast_ssh", build=fake_build),
    )

    touched = await poll_runner_image_builds(session, _services(None, None))

    assert touched == 1
    await session.refresh(build)
    assert build.status is RunStatus.FAILED
    assert "boom" in build.error


async def test_an_unknown_executor_fails_the_row_with_a_clear_error(
    session: AsyncSession,
) -> None:
    build = RunnerImageBuild(contract_digest=DIGEST, executor="does_not_exist")
    session.add(build)
    await session.commit()

    touched = await poll_runner_image_builds(session, _services(None, None))

    assert touched == 1
    await session.refresh(build)
    assert build.status is RunStatus.FAILED
    assert build.error == "unknown runner image build executor: does_not_exist"
