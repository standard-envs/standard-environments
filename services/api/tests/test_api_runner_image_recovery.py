"""Automatic image recovery remains provider-scoped and survives process restart."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from ge_api.services import run_group_lanes as lanes
from ge_api.services import runner_image_builds as builds
from ge_core.config import GcpBatchSettings, Settings
from ge_core.ports.runner import RunStatus


async def test_detection_joins_per_provider_and_respects_failure_backoff(session):
    kwargs = dict(contract_digest="contract", executor="beast_ssh")
    gcp = await builds.ensure_detected_runner_build(
        session, provider="gcpbatch", **kwargs
    )
    aws = await builds.ensure_detected_runner_build(
        session, provider="awsbatch", **kwargs
    )
    joined = await builds.ensure_detected_runner_build(
        session, provider="gcpbatch", **kwargs
    )
    assert gcp.id == joined.id
    assert aws.id != gcp.id
    gcp.status = RunStatus.FAILED
    gcp.finished_at = datetime.now(UTC)
    await session.flush()
    assert (
        await builds.ensure_detected_runner_build(
            session, provider="gcpbatch", **kwargs
        )
        is None
    )
    gcp.finished_at -= timedelta(minutes=6)
    retried = await builds.ensure_detected_runner_build(
        session, provider="gcpbatch", **kwargs
    )
    assert retried.id != gcp.id
    assert (
        await builds.ensure_detected_runner_build(
            session, provider="awsbatch", **kwargs
        )
    ).id == aws.id


async def test_succeeded_images_are_selected_by_provider(session):
    kwargs = dict(contract_digest="contract", executor="beast_ssh")
    gcp = await builds.ensure_runner_image_build(session, provider="gcpbatch", **kwargs)
    aws = await builds.ensure_runner_image_build(session, provider="awsbatch", **kwargs)
    gcp.status = RunStatus.SUCCEEDED
    gcp.finished_at = datetime.now(UTC)
    gcp.pushed_digest = "registry/ge/batch-runner@sha256:" + "a" * 64
    await session.flush()
    assert await builds.latest_succeeded_build(session, "contract", "awsbatch") is None
    assert (
        await builds.latest_succeeded_build(session, "contract", "gcpbatch")
    ).id == gcp.id
    assert aws.status is RunStatus.PENDING


async def test_new_process_adopts_the_retained_digest_once(session, monkeypatch):
    monkeypatch.setattr(lanes, "worker_runner_contract_digest", lambda: "contract")
    build = await builds.ensure_runner_image_build(
        session, contract_digest="contract", executor="beast_ssh"
    )
    build.status = RunStatus.SUCCEEDED
    build.finished_at = datetime.now(UTC)
    build.pushed_digest = "registry/ge/batch-runner@sha256:" + "a" * 64
    await session.flush()
    settings = Settings(
        gcpbatch=GcpBatchSettings(runner_image="registry/ge/batch-runner:main")
    )
    adopted = []
    runner = SimpleNamespace(
        contract_cache_marker=None, adopt_runner_image=adopted.append
    )
    for _ in range(2):
        await lanes._reset_if_rebuilt(
            runner, session, SimpleNamespace(settings=settings), "gcpbatch"
        )
    assert adopted == [build.pushed_digest]


@pytest.mark.parametrize(
    "reasons, expected",
    [
        ([], False),
        (["runner_image_behind_contract: schema"], True),
        (["runner_image_behind_contract: schema", "credentials missing"], False),
    ],
)
def test_only_image_incompatibility_is_automatically_repairable(reasons, expected):
    assert lanes.requires_runner_rebuild(reasons) is expected
