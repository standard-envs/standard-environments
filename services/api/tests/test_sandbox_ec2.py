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
        "machine_type": "m7i-flex.xlarge",
        "disk_gb": 100,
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
    assert kwargs["machine_type"] == "m7i-flex.xlarge"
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

    def admission(settings: Ec2Settings, session: Any, **_: Any) -> list[str]:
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


async def test_an_admitted_ec2_job_reaches_the_lane_with_its_frozen_shape(
    session: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Codex PR 618: the job row must carry the instance type and disk admission froze,
    or the worker's `Ec2Lane.environment_kwargs` refuses every EC2 job."""
    from uuid import uuid4

    from ge_api.db.tables import JobSubmission
    from ge_api.services.jobs import sandbox_columns

    task = await _bundle(session, monkeypatch, tmp_path, "cpus = 2\nmemory_mb = 4096\n")
    environment, kwargs = await resolve_sandbox(
        SandboxSelection(provider="ec2"),
        settings=_settings(),
        storage=object(),
        task=task,
        session=session,
    )

    row = JobSubmission(
        job_id=uuid4(), environment=environment, **sandbox_columns(kwargs)
    )

    assert row.environment_kwargs == {
        "machine_type": "m7i-flex.xlarge",
        "disk_gb": 100,
        "images": {"x-env:1": f"{REPOSITORY}@{DIGEST}"},
    }


async def test_ec2_as_the_configured_runner_is_admitted_like_a_selection(
    session: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Codex PR 618: `GE_RUNNER__ENVIRONMENT=ec2` with no selection still freezes
    images and a size, or the lane refuses the job at launch."""
    task = await _bundle(session, monkeypatch, tmp_path, "")
    settings = Settings(ec2=CONFIGURED.model_dump(), runner={"environment": "ec2"})

    environment, kwargs = await resolve_sandbox(
        None, settings=settings, storage=object(), task=task, session=session
    )

    assert environment == "ec2"
    assert kwargs["machine_type"] == "m7i-flex.xlarge"
    assert kwargs["images"] == {"x-env:1": f"{REPOSITORY}@{DIGEST}"}


async def test_readiness_bounds_every_aws_call_below_its_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex PR 618: `wait_for` cannot stop the thread, so the STS and EC2 calls it
    runs carry their own short timeouts and a single attempt."""
    seen: dict[str, Any] = {}

    def federated(settings: Ec2Settings, **kwargs: Any) -> str:
        seen["sts"] = kwargs.get("sts_config")
        return "session"

    def admission(settings: Ec2Settings, session: Any, **kwargs: Any) -> list[str]:
        seen["session"] = session()
        seen["ec2"] = kwargs.get("client_config")
        return []

    monkeypatch.setattr("ge_core.aws_federation.session", federated)
    monkeypatch.setattr("ge_core.adapters.ec2_lane.ssh_admission_reasons", admission)
    services = SimpleNamespace(
        settings=SimpleNamespace(ec2=CONFIGURED), runner_for=lambda _: object()
    )

    assert await _ec2_reasons(services, object()) == []
    assert seen["session"] == "session"
    for config in (seen["sts"], seen["ec2"]):
        assert config.connect_timeout + config.read_timeout <= 4
        assert config.retries == {"total_max_attempts": 1}


async def test_a_run_group_on_an_unready_ec2_lane_is_refused_before_any_job() -> None:
    """Codex PR 618: run-group preflight ran readiness only for gcpbatch, so an EC2
    group persisted jobs on a lane that would refuse them at launch."""
    from ge_api.routers.run_groups import _preflight_lane
    from ge_api.services.run_groups import RunGroupRefused

    services = SimpleNamespace(
        settings=SimpleNamespace(
            runner=SimpleNamespace(lane_refusal=lambda _provider: None),
            ec2=Ec2Settings(),
        ),
        runner_for=lambda _: object(),
    )
    run = SimpleNamespace(sandbox=SimpleNamespace(provider="ec2"))

    with pytest.raises(RunGroupRefused, match="EC2 lane is not configured"):
        await _preflight_lane(object(), services, run)


async def test_an_ec2_group_of_differently_sized_tasks_is_one_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex PR 618: EC2 sizes each task itself, so `machine_type` and `disk_gb` vary
    per child; only caller-chosen kwargs must match across the group."""
    from ge_api.routers.run_groups import _resolve_sandboxes

    small = {"images": {}, "machine_type": "m7i-flex.large", "disk_gb": 100}
    large = {"images": {}, "machine_type": "m7i-flex.4xlarge", "disk_gb": 300}

    async def sized(*_args, **_kwargs):
        """Two tasks admitted onto different EC2 rows."""
        return [("ec2", small), ("ec2", large)]

    monkeypatch.setattr("ge_api.routers.run_groups.resolve_run_group_sandboxes", sized)
    tasks = [SimpleNamespace(task=object()), SimpleNamespace(task=object())]

    resolved = await _resolve_sandboxes(
        session=object(),
        principal=SimpleNamespace(is_admin=False),
        services=SimpleNamespace(settings=_settings(), storage=object()),
        image_publisher=None,
        image_liveness=None,
        run=SimpleNamespace(sandbox=SelectionStub(), gateway=None),
        prepared=SimpleNamespace(tasks=tasks),
    )

    assert resolved == [("ec2", small), ("ec2", large)]


class SelectionStub:
    """A run's sandbox selection; `_resolve_sandboxes` only forwards it."""

    provider = "ec2"


async def test_an_ec2_group_admits_its_tasks_concurrently(
    session: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Codex PR 618: a 500-task group read its bundles one by one; reads overlap now
    (bounded like the GCP path) while catalog queries share the one session in turn."""
    import asyncio

    task = await _bundle(session, monkeypatch, tmp_path, "")
    from ge_api.services import sandbox

    real = sandbox.admission_view
    in_flight = 0
    peak = 0

    @asynccontextmanager
    async def slow(storage: Any, digest: str):
        """A bundle read that takes a while, counting how many overlap."""
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.05)
        try:
            async with real(storage, digest) as root:
                yield root
        finally:
            in_flight -= 1

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", slow)
    tasks = [task, task, task]

    resolved = await resolve_run_group_sandboxes(
        SandboxSelection(provider="ec2"),
        settings=_settings(),
        tasks=tasks,
        session=session,
        storage=object(),
    )

    assert peak > 1
    assert [environment for environment, _ in resolved] == ["ec2"] * 3


async def test_concurrent_readiness_polls_share_one_aws_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex PR 618: every poll ran its own STS and EC2 calls on the shared executor;
    polls that overlap now share the one probe in flight, and none is kept after."""
    import asyncio
    import time as clock

    calls: list[float] = []

    def admission(settings: Ec2Settings, session: Any, **_: Any) -> list[str]:
        """A slow AWS answer, counting how many probes actually ran."""
        calls.append(clock.monotonic())
        clock.sleep(0.2)
        return []

    monkeypatch.setattr("ge_core.adapters.ec2_lane.ssh_admission_reasons", admission)
    services = SimpleNamespace(
        settings=SimpleNamespace(ec2=CONFIGURED), runner_for=lambda _: object()
    )

    answers = await asyncio.gather(
        *(_ec2_reasons(services, object()) for _ in range(5))
    )
    assert answers == [[]] * 5 and len(calls) == 1

    await _ec2_reasons(services, object())
    assert len(calls) == 2, "a finished probe is never reused"


async def test_a_refused_ec2_task_waits_out_its_siblings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex PR 618: one refusal must not leave sibling admissions running on the
    request's session after it unwinds; the first refusal is raised once all settle."""
    import asyncio

    settled: list[str] = []

    async def admit(task: Any, **_: Any) -> dict[str, Any]:
        """The first task is refused at once; the second finishes a moment later."""
        if task == "refused":
            raise JobSubmissionRefused("ec2 refused at submit: test")
        await asyncio.sleep(0.05)
        settled.append(task)
        return {}

    monkeypatch.setattr("ge_api.services.sandbox._ec2_sandbox", admit)

    with pytest.raises(JobSubmissionRefused, match="test"):
        await resolve_run_group_sandboxes(
            SandboxSelection(provider="ec2"),
            settings=_settings(),
            tasks=["refused", "slow"],
            session=object(),
            storage=object(),
        )

    assert settled == ["slow"]


async def test_an_ec2_task_built_from_source_is_refused(
    session: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Codex PR 618 security: Harbor would build the task's Dockerfile on the VM, whose
    group allows all egress, so its declared build network could not be enforced."""
    task = await _bundle(session, monkeypatch, tmp_path, "")
    approved = {"python:3.12": f"{REPOSITORY}@{DIGEST}"}
    monkeypatch.setattr(
        "ge_api.services.sandbox._admission_sources", lambda _root, _lane: object()
    )
    monkeypatch.setattr(
        "ge_api.services.sandbox._approved_sources", lambda *_a, **_k: dict(approved)
    )

    with pytest.raises(JobSubmissionRefused, match="build network"):
        await resolve_sandbox(
            SandboxSelection(provider="ec2"),
            settings=_settings(),
            storage=object(),
            task=task,
            session=session,
        )


async def test_an_ec2_task_whose_dockerfile_harbor_builds_from_a_recorded_base_runs(
    session: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A task Dockerfile is `FROM` a shared image plus `COPY` and `chmod`; its base is
    frozen to the registry digest, so EC2 admits it like the Docker lane does."""
    task = await _bundle(session, monkeypatch, tmp_path, "")
    root = tmp_path / "bundle"
    toml = (root / "task.toml").read_text().replace('docker_image = "x-env:1"\n', "")
    (root / "task.toml").write_text(toml)
    # The shape every apex task ships (tests/Dockerfile of ffdb0051 in prod).
    (root / "environment" / "Dockerfile").write_text(
        "FROM apex-agents-v1.1-grader:0.1.0\nCOPY . /tests/\n"
        "RUN chmod +x /tests/test.sh /tests/grade.py\n"
    )
    session.add(
        EnvironmentImage(
            reference="apex-agents-v1.1-grader:0.1.0",
            repository=REPOSITORY,
            tag="0.1.0",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest=DIGEST,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()

    environment, kwargs = await resolve_sandbox(
        SandboxSelection(provider="ec2"),
        settings=_settings(),
        storage=object(),
        task=task,
        session=session,
    )

    assert environment == "ec2"
    assert kwargs["images"] == {
        "apex-agents-v1.1-grader:0.1.0": f"{REPOSITORY}@{DIGEST}"
    }


async def test_an_ec2_task_with_a_compose_build_service_is_still_refused(
    session: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A Compose `build:` context's base is never scanned or frozen, so EC2 keeps
    refusing it while admitting role Dockerfiles, whose bases are frozen."""
    task = await _bundle(session, monkeypatch, tmp_path, "")
    (tmp_path / "bundle" / "environment" / "docker-compose.yaml").write_text(
        "services:\n  main:\n    image: x-env:1\n  sidecar:\n    build: ./sidecar\n"
    )

    with pytest.raises(JobSubmissionRefused, match="compose service sidecar"):
        await resolve_sandbox(
            SandboxSelection(provider="ec2"),
            settings=_settings(),
            storage=object(),
            task=task,
            session=session,
        )


async def test_a_pinned_public_image_is_refused_on_ec2_naming_the_mirror(
    session: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The docker lane stages a pinned public image; ec2 pulls central pins only,
    and its refusal says which lane needs the mirror."""
    pinned = "docker.io/acme/verifier@sha256:" + "e" * 64
    task = await _bundle(
        session,
        monkeypatch,
        tmp_path,
        f'[verifier.environment]\ndocker_image = "{pinned}"\n',
    )

    with pytest.raises(
        JobSubmissionRefused,
        match="ec2 lane requires; mirror it into the central registry",
    ):
        await resolve_sandbox(
            SandboxSelection(provider="ec2"),
            settings=_settings(),
            storage=object(),
            task=task,
            session=session,
        )
