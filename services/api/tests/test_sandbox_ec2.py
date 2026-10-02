"""The `ec2` lane's API side: its registry row and readiness, and admission freezing
images, the task's size and the smallest instance row that holds it."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from pydantic import ValidationError

from ge_api.db.tables.catalog import EnvironmentImage
from ge_api.schemas import SandboxSelection
from ge_api.services.jobs import JobSubmissionRefused
from ge_api.services.run_group_lanes import EXECUTION_LANES, _ec2_reasons
from ge_api.services.sandbox import resolve_run_group_sandboxes, resolve_sandbox
from ge_core.config import Ec2Settings, Settings
from ge_core.models.catalog import ImageDigestSource, ImageOrigin

BASE = """schema_version = "1.4"
[task]
name = "example/t"
version = "1.0.0"
description = "d"
authors = []
keywords = []
[metadata]
"""
DIGEST = "sha256:20abd174133d1b3cbd3378e594e9e26a51b405670337d53bf55fa03a352144e6"
REPOSITORY = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/x-env"
CONFIGURED = Ec2Settings(
    security_group_id="sg-0123456789abcdef0",
    role_arn="arn:aws:iam::076463784618:role/ge-ec2-worker",
    web_identity_audience="104729000000000000001",
    registry_puller="ge-registry-puller@p.iam.gserviceaccount.com",
)


def _settings(ec2: Ec2Settings = CONFIGURED) -> Settings:
    return Settings(ec2=ec2.model_dump())


async def _bundle(
    session: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, environment: str
) -> SimpleNamespace:
    """A stored task whose one image is mapped in the catalog, as ingest records it."""
    session.add(
        EnvironmentImage(
            reference="x-env:1",
            repository=REPOSITORY,
            tag="1",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest=DIGEST,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()
    root = tmp_path / "bundle"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text(
        BASE + '[environment]\ndocker_image = "x-env:1"\n' + environment
    )

    @asynccontextmanager
    async def materialised(_storage: Any, _digest: str):
        yield root

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    return SimpleNamespace(task_id=None, archive_digest="sha256:archive", org="example")


async def test_a_shared_mode_task_is_admitted_on_ec2_with_its_frozen_size(
    session: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """OQ2: EC2 is a host lane, so a shared-verifier task runs (gcpbatch refuses it)."""
    task = await _bundle(session, monkeypatch, tmp_path, "cpus = 2\nmemory_mb = 4096\n")

    [(environment, kwargs)] = await resolve_run_group_sandboxes(
        SandboxSelection(provider="ec2"),
        settings=_settings(),
        tasks=[task],
        session=session,
        storage=object(),
    )

    assert environment == "ec2"
    assert kwargs == {
        "images": {"x-env:1": f"{REPOSITORY}@{DIGEST}"},
        "resources": {
            "vcpus": 4,
            "memory_mib": 6144,
            "disk_gib": 100,
            "architecture": "x86_64",
        },
        "instance_type": "m7i-flex.xlarge",
    }


async def test_a_single_ec2_job_freezes_the_same_way(
    session: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    task = await _bundle(session, monkeypatch, tmp_path, "")

    environment, kwargs = await resolve_sandbox(
        SandboxSelection(provider="ec2"),
        settings=_settings(),
        storage=object(),
        task=task,
        session=session,
    )

    assert environment == "ec2"
    assert kwargs["instance_type"] == "m7i-flex.xlarge"
    assert kwargs["images"] == {"x-env:1": f"{REPOSITORY}@{DIGEST}"}


async def test_a_task_larger_than_every_size_row_is_refused(
    session: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    task = await _bundle(session, monkeypatch, tmp_path, "cpus = 64\n")

    with pytest.raises(JobSubmissionRefused, match="more than any GE_EC2"):
        await resolve_sandbox(
            SandboxSelection(provider="ec2"),
            settings=_settings(),
            storage=object(),
            task=task,
            session=session,
        )


async def test_an_unconfigured_lane_is_refused_naming_its_settings(
    session: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    task = await _bundle(session, monkeypatch, tmp_path, "")

    with pytest.raises(JobSubmissionRefused, match="set GE_EC2__SECURITY_GROUP_ID"):
        await resolve_sandbox(
            SandboxSelection(provider="ec2"),
            settings=_settings(Ec2Settings()),
            storage=object(),
            task=task,
            session=session,
        )


def test_ec2_is_a_registered_lane_that_takes_no_gcp_estate() -> None:
    assert "ec2" in {lane.provider for lane in EXECUTION_LANES}
    assert SandboxSelection(provider="ec2").kwargs() == {}
    with pytest.raises(ValidationError, match="takes no project"):
        SandboxSelection(provider="ec2", region="us-east-2")


async def test_readiness_names_missing_settings_then_a_missing_worker() -> None:
    def services(ec2: Ec2Settings, runner: object | None) -> SimpleNamespace:
        return SimpleNamespace(
            settings=SimpleNamespace(ec2=ec2), runner_for=lambda _: runner
        )

    assert await _ec2_reasons(services(Ec2Settings(), None), object()) == [
        "EC2 lane is not configured: set GE_EC2__SECURITY_GROUP_ID, GE_EC2__ROLE_ARN, "
        "GE_EC2__WEB_IDENTITY_AUDIENCE, GE_EC2__REGISTRY_PULLER"
    ]
    assert await _ec2_reasons(services(CONFIGURED, None), object()) == [
        "no worker serves EC2 jobs"
    ]


async def test_readiness_reports_the_ssh_admission_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []

    def admission(settings: Ec2Settings, session: Any) -> list[str]:
        calls.append(settings)
        return ["the EC2 trial group does not admit SSH from this host (1.2.3.4)"]

    monkeypatch.setattr("ge_core.adapters.ec2_lane.ssh_admission_reasons", admission)
    services = SimpleNamespace(
        settings=SimpleNamespace(ec2=CONFIGURED), runner_for=lambda _: object()
    )

    assert await _ec2_reasons(services, object()) == [
        "the EC2 trial group does not admit SSH from this host (1.2.3.4)"
    ]
    assert calls == [CONFIGURED]


async def test_the_root_volume_covers_the_recorded_image_bytes(
    session: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Review finding: the frozen digests are sized even for a task with no id yet, so
    a 200 GiB image never lands on the default 100 GiB disk."""
    task = await _bundle(session, monkeypatch, tmp_path, "")
    row = await session.scalar(
        sa.select(EnvironmentImage).where(EnvironmentImage.reference == "x-env:1")
    )
    row.size_bytes = 200 * 1024**3
    await session.flush()

    _, kwargs = await resolve_sandbox(
        SandboxSelection(provider="ec2"),
        settings=_settings(),
        storage=object(),
        task=task,
        session=session,
    )

    assert kwargs["resources"]["disk_gib"] == 420


async def test_a_task_asking_for_more_disk_than_the_cap_is_refused(
    session: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Review finding: a task author's `storage_mb` cannot buy a multi-TiB disk."""
    task = await _bundle(session, monkeypatch, tmp_path, "storage_mb = 4000000\n")

    with pytest.raises(JobSubmissionRefused, match="GE_EC2__MAX_DISK_GIB"):
        await resolve_sandbox(
            SandboxSelection(provider="ec2"),
            settings=_settings(),
            storage=object(),
            task=task,
            session=session,
        )


async def test_a_legacy_tarball_is_refused_by_name_on_ec2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review finding: the lane's refusal contract, not a raw `LegacyTarballBundle`."""
    from ge_core.bundle import LegacyTarballBundle

    @asynccontextmanager
    async def legacy(_storage: Any, _digest: str):
        raise LegacyTarballBundle("sha256:archive is a put_dir tarball")
        yield  # pragma: no cover

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", legacy)
    task = SimpleNamespace(task_id=None, archive_digest="sha256:archive", org="example")

    with pytest.raises(JobSubmissionRefused, match="ec2 refused at submit"):
        await resolve_sandbox(
            SandboxSelection(provider="ec2"),
            settings=_settings(),
            storage=object(),
            task=task,
            session=object(),
        )
