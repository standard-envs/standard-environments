"""Dataset image publishing (ticket 312): every path a local-only image can take."""

from __future__ import annotations

import asyncio
from pathlib import PurePosixPath

import pytest
import sqlalchemy as sa

from ge_api.db.tables.catalog import EnvironmentImage
from ge_api.services import dataset_images as di
from ge_api.services.dataset_images import (
    DatasetImagePublisher,
    HeartbeatingShell,
    ImagePublishError,
    ShellResult,
    SshShell,
    batch_registry,
    build_flag_for,
    registry_ref_for,
)
from ge_api.services.sandbox import _unmapped_reasons
from ge_api.settings import ApiSettings
from ge_core.config import Settings

REGISTRY = "us-east1-docker.pkg.dev/p/ge"
DIGEST = "sha256:" + "d" * 64
OK = ShellResult(0, "", "")
MISSING = ShellResult(1, "", "ERROR: manifest unknown: not found")


class FakeShell:
    """Answers each command by the first matching rule, and records the order."""

    def __init__(self, *rules: tuple[str, ShellResult | Exception]) -> None:
        self.rules = list(rules)
        self.commands: list[str] = []

    async def run(self, command: str, *, timeout: float = 600) -> ShellResult:
        self.commands.append(command)
        for needle, answer in self.rules:
            if needle in command:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        raise AssertionError(f"unexpected command: {command}")

    def ran(self, needle: str) -> bool:
        return any(needle in c for c in self.commands)


def publisher(build: FakeShell, registry: FakeShell) -> DatasetImagePublisher:
    return DatasetImagePublisher(
        registry=REGISTRY,
        catalog_root=PurePosixPath("/catalog"),
        build_shell=build,
        registry_shell=registry,
    )


def test_registry_ref_and_build_flag_follow_the_naming_convention() -> None:
    assert (
        registry_ref_for(REGISTRY, "ace-food-env:0.1.0")
        == f"{REGISTRY}/ace-food-env:0.1.0"
    )
    assert (
        registry_ref_for(REGISTRY, "ghcr.io/x/y-grader:2") == f"{REGISTRY}/y-grader:2"
    )
    assert build_flag_for("ace-food-env:0.1.0") == "--agent"
    assert build_flag_for("ace-food-grader:0.1.0") == "--grader"
    assert build_flag_for("prbench-world:1") == ""


def test_batch_registry_derives_from_the_runner_image() -> None:
    api = ApiSettings(image_registry=None)
    core = Settings(gcpbatch={"runner_image": f"{REGISTRY}/batch-runner@{DIGEST}"})
    assert batch_registry(api, core) == REGISTRY
    assert batch_registry(ApiSettings(image_registry="r/x/y"), core) == "r/x/y"
    with pytest.raises(ImagePublishError, match="image_registry_unset"):
        batch_registry(api, Settings(gcpbatch={"runner_image": None}))


async def test_mapped_image_touches_nothing() -> None:
    build, registry = FakeShell(), FakeShell()
    plan = await publisher(build, registry).plan("ds-env:1", "ds", mapped={"ds-env:1"})
    assert plan.action == "mapped"
    assert build.commands == [] and registry.commands == []


async def test_tag_already_in_registry_is_recorded_without_touching_the_host() -> None:
    build = FakeShell()
    registry = FakeShell(("imagetools inspect", ShellResult(0, DIGEST + "\n", "")))
    plan = await publisher(build, registry).plan("ds-env:1", "ds")
    assert plan.action == "record" and plan.digest == DIGEST
    assert build.commands == []


async def test_amd64_image_on_the_host_is_pushed() -> None:
    build = FakeShell(("docker image inspect", ShellResult(0, "amd64\n", "")))
    registry = FakeShell(("imagetools inspect", MISSING))
    plan = await publisher(build, registry).plan("ds-env:1", "ds")
    assert plan.action == "push"


async def test_arm64_image_on_the_host_is_refused_by_name() -> None:
    build = FakeShell(("docker image inspect", ShellResult(0, "arm64\n", "")))
    registry = FakeShell(("imagetools inspect", MISSING))
    with pytest.raises(ImagePublishError) as exc:
        await publisher(build, registry).plan("ds-env:1", "ds")
    assert exc.value.code == "image_wrong_arch"


async def test_only_a_build_script_means_build() -> None:
    build = FakeShell(
        ("docker image inspect", ShellResult(1, "", "No such image")),
        ("test -x /catalog/ds-dir/build.sh", OK),
    )
    registry = FakeShell(("imagetools inspect", MISSING))
    plan = await publisher(build, registry).plan("ds-env:1", "ds-dir")
    assert plan.action == "build" and plan.build_dir == "/catalog/ds-dir"


async def test_nothing_anywhere_is_unbuildable() -> None:
    build = FakeShell(
        ("docker image inspect", ShellResult(1, "", "No such image")),
        ("test -x", ShellResult(1, "", "")),
    )
    registry = FakeShell(("imagetools inspect", MISSING))
    with pytest.raises(ImagePublishError) as exc:
        await publisher(build, registry).plan("ds-env:1", "ds")
    assert exc.value.code == "image_unbuildable"
    assert "build.sh is missing" in exc.value.detail


async def test_registry_auth_failure_is_not_mistaken_for_a_missing_tag() -> None:
    registry = FakeShell(("imagetools inspect", ShellResult(1, "", "unauthorized")))
    with pytest.raises(ImagePublishError) as exc:
        await publisher(FakeShell(), registry).plan("ds-env:1", "ds")
    assert exc.value.code == "registry_unreachable"


async def test_ssh_exit_255_names_the_build_host(monkeypatch) -> None:
    async def down(argv: list[str], *, timeout: float) -> ShellResult:
        return ShellResult(255, "", "ssh: connect to host beast: No route")

    monkeypatch.setattr(di, "_run_argv", down)
    with pytest.raises(ImagePublishError) as exc:
        await SshShell("beast").run("true")
    assert exc.value.code == "build_host_unreachable"
    assert "beast" in exc.value.detail


async def test_build_then_push_then_record(session) -> None:
    build = FakeShell(
        ("./build.sh --agent", OK),
        ("docker tag", OK),
    )
    registry = FakeShell(("imagetools inspect", ShellResult(0, DIGEST, "")))
    pub = publisher(build, registry)
    plan = di.ImagePlan(
        "ds-env:1", "build", f"{REGISTRY}/ds-env:1", build_dir="/catalog/ds"
    )
    beats: list[str] = []
    outcome = await pub.apply(plan, session, heartbeat=beats.append)
    await session.flush()
    assert outcome.mapped == f"{REGISTRY}/ds-env@{DIGEST}"
    assert build.commands[0] == "cd /catalog/ds && ./build.sh --agent"
    assert build.commands[1].startswith("docker tag ds-env:1 ")
    assert beats == ["building ds-env:1", f"pushing {REGISTRY}/ds-env:1"]
    row = await session.scalar(
        sa.select(EnvironmentImage).where(EnvironmentImage.reference == "ds-env:1")
    )
    assert row is not None and row.resolved_digest == DIGEST
    assert row.registry_host == "us-east1-docker.pkg.dev"


async def test_recording_twice_is_one_row(session) -> None:
    for _ in range(2):
        await di.record_registry_image(
            session, "ds-env:1", f"{REGISTRY}/ds-env:1", DIGEST
        )
        await session.flush()
    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(EnvironmentImage)
        .where(EnvironmentImage.reference == "ds-env:1")
    )
    assert count == 1


async def test_failed_build_surfaces_its_tail(session) -> None:
    build = FakeShell(("./build.sh", ShellResult(1, "", "step 5\nerror: apt failed")))
    plan = di.ImagePlan("ds-env:1", "build", f"{REGISTRY}/ds-env:1", build_dir="/c/ds")
    with pytest.raises(ImagePublishError) as exc:
        await publisher(build, FakeShell()).apply(plan, session)
    assert exc.value.code == "image_build_failed"
    assert "apt failed" in exc.value.detail
    assert not build.ran("docker push")


async def test_push_that_leaves_no_manifest_is_not_recorded(session) -> None:
    build = FakeShell(("docker tag", OK))
    registry = FakeShell(("imagetools inspect", MISSING))
    plan = di.ImagePlan("ds-env:1", "push", f"{REGISTRY}/ds-env:1")
    with pytest.raises(ImagePublishError) as exc:
        await publisher(build, registry).apply(plan, session)
    assert exc.value.code == "image_push_unverified"
    rows = await session.scalar(
        sa.select(sa.func.count()).select_from(EnvironmentImage)
    )
    assert rows == 0


async def test_heartbeating_shell_reports_while_a_command_runs() -> None:
    class Slow:
        async def run(self, command: str, *, timeout: float = 600) -> ShellResult:
            await asyncio.sleep(0.05)
            return OK

    beats: list[str] = []
    result = await HeartbeatingShell(Slow(), beats.append, interval=0.01).run("x")
    assert result.ok and len(beats) >= 2


async def test_preflight_starts_the_publish_workflow_and_names_it() -> None:
    started: list[str] = []

    async def start(dataset: str) -> str:
        started.append(dataset)
        return f"dataset-images-{dataset}"

    reasons = await _unmapped_reasons(["ds-env:1", "ds-grader:1"], "ds", start)
    assert started == ["ds"]
    assert reasons[0].startswith("image 'ds-env:1' is local-only")
    assert reasons[-1] == (
        "publishing 'ds' images now (workflow dataset-images-ds); "
        "resubmit when it completes"
    )


async def test_preflight_without_a_publisher_points_at_the_cli() -> None:
    reasons = await _unmapped_reasons(["ds-env:1"], "ds", None)
    assert reasons[-1] == "run `ge-ingest dataset-images publish ds`"


async def test_preflight_survives_an_unreachable_publisher() -> None:
    async def down(dataset: str) -> str:
        raise ConnectionError("temporal 7233 refused")

    reasons = await _unmapped_reasons(["ds-env:1"], "ds", down)
    assert (
        "auto-publish unavailable: ConnectionError: temporal 7233 refused"
        in reasons[-1]
    )
