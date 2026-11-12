"""Pins for harbor-patches#91, #93, #95 and #96, read from the installed Harbor so a
replay that loses the restored-reward, manifest, containment, verifier-dir or
mounted-read rules fails at the pin move."""

from __future__ import annotations

import errno
import json
import logging
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest


def _unmounted_environment() -> AsyncMock:
    """A mocked agent environment with nothing bind-mounted."""
    environment = AsyncMock()
    environment.auto_mounting = False
    environment.is_path_mounted = MagicMock(return_value=False)
    environment.writable_host_mount_paths = MagicMock(return_value=[])
    environment.service_is_dir = AsyncMock(return_value=False)
    return environment


def _write_task(tmp_path: Path) -> Path:
    """A minimal task directory with an empty test script."""
    task_dir = tmp_path / "task"
    (task_dir / "environment").mkdir(parents=True)
    (task_dir / "tests").mkdir()
    (task_dir / "task.toml").write_text("[verifier]\ntimeout_sec = 10.0\n")
    (task_dir / "instruction.md").write_text("Do nothing.")
    (task_dir / "environment" / "Dockerfile").write_text("FROM ubuntu:24.04\n")
    (task_dir / "tests" / "test.sh").write_text("#!/bin/bash\n")
    return task_dir


@pytest.mark.parametrize(
    ("restored", "removed"),
    [
        ([("/logs/verifier/reward.json", "grader")], {"reward.txt"}),
        ([("/logs/verifier/reward.json", "main")], {"reward.txt", "reward.json"}),
        (
            [("/logs/verifier/reward.json", "grader"), ("/logs/verifier", "main")],
            {"reward.txt", "reward.json"},
        ),
    ],
    ids=["sidecar-only", "main-service", "main-service-overlap"],
)
async def test_the_pin_keeps_a_reward_only_a_sidecar_restored(
    tmp_path: Path, restored: list[tuple[str, str]], removed: set[str]
) -> None:
    """0.25 deleted a sidecar-restored reward as stale and the trial ended NOT SCORED;
    fail on the pin move instead. The agent's own container never vouches for one."""
    from harbor.constants import MAIN_SERVICE_NAME
    from harbor.environments.base import ExecResult
    from harbor.models.task.config import TaskOS
    from harbor.models.task.task import Task
    from harbor.models.trial.paths import TrialPaths
    from harbor.trial.artifact_handler import RestoredArtifact, sidecar_only_paths
    from harbor.verifier.verifier import Verifier

    task_dir = _write_task(tmp_path)
    paths = TrialPaths(trial_dir=tmp_path / "trial")
    paths.mkdir()
    environment = MagicMock()
    environment.os = TaskOS.LINUX
    environment.is_path_mounted = MagicMock(return_value=False)
    environment.exec = AsyncMock(return_value=ExecResult(return_code=0))
    verifier = Verifier(
        task=Task(task_dir),
        trial_paths=paths,
        environment=environment,
        sidecar_artifact_paths=sidecar_only_paths(
            [
                RestoredArtifact(
                    path, MAIN_SERVICE_NAME if service == "main" else service
                )
                for path, service in restored
            ]
        ),
    )

    await verifier._remove_reward_files()

    ran = " ".join(call.kwargs["command"] for call in environment.exec.call_args_list)
    assert {name for name in ("reward.txt", "reward.json") if name in ran} == removed


async def test_the_pin_refuses_collection_through_a_link_the_agent_planted(
    tmp_path: Path,
) -> None:
    """A `//` source or a link planted in the mounted dir carried a host read or write
    out of the trial; fail on the pin move instead."""
    from harbor.models.trial.paths import EnvironmentPaths
    from harbor.trial.artifact_handler import ArtifactHandler

    artifacts_dir = tmp_path / "artifacts"
    mounted = artifacts_dir / "logs" / "artifacts"
    mounted.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (mounted / "evil").symlink_to(outside)
    environment = _unmounted_environment()
    handler = ArtifactHandler(
        artifacts=["/logs/artifacts/evil/out.txt", "//app/ok.txt"],
        logger=logging.getLogger(__name__),
    )

    manifest = await handler.download_artifacts(
        environment,
        artifacts_dir,
        source_artifacts_dir=EnvironmentPaths().artifacts_dir,
    )

    status = {entry.source: entry.status for entry in manifest.entries}
    assert status["/logs/artifacts/evil/out.txt"] == "failed"
    assert status["//app/ok.txt"] == "ok"
    written = [
        call.kwargs["target_path"]
        for call in environment.service_download_file.await_args_list
    ]
    assert artifacts_dir / "app" / "ok.txt" in written
    assert all(path.is_relative_to(artifacts_dir) for path in written)
    assert mounted / "evil" / "out.txt" not in written
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("stamped", [False, True], ids=["bare", "stamped"])
async def test_the_pin_trusts_only_a_manifest_row_its_own_collection_stamped(
    tmp_path: Path, stamped: bool
) -> None:
    """A row an agent could have written names no sidecar, so its reward is removed
    as stale; fail on the pin move instead."""
    from harbor.constants import MAIN_SERVICE_NAME
    from harbor.models.trial.artifact_manifest import PROVENANCE_VERSION
    from harbor.models.trial.config import ArtifactConfig
    from harbor.models.trial.paths import EnvironmentPaths
    from harbor.trial.artifact_handler import ArtifactHandler

    reward = "/logs/verifier/reward.json"
    artifacts_dir = tmp_path / "artifacts"
    (artifacts_dir / "logs" / "verifier").mkdir(parents=True)
    (artifacts_dir / "logs" / "verifier" / "reward.json").write_text('{"reward": 9}')
    row = {
        "source": reward,
        "destination": "artifacts/logs/verifier/reward.json",
        "type": "file",
        "status": "ok",
        "service": "collector",
        "exclude": [],
    }
    # The bare row names a sidecar and carries no provenance: a replay that trusted
    # `service` alone would label it collector, and the bare case would fail.
    if stamped:
        row["provenance"] = PROVENANCE_VERSION
    (artifacts_dir / "manifest.json").write_text(json.dumps([row]))
    environment = _unmounted_environment()
    handler = ArtifactHandler(
        artifacts=[ArtifactConfig(source=reward, service="collector")],
        logger=logging.getLogger(__name__),
    )

    restored = await handler.upload_artifacts(
        environment,
        artifacts_dir,
        source_artifacts_dir=EnvironmentPaths().artifacts_dir,
        target_artifacts_dir=EnvironmentPaths().artifacts_dir,
    )

    writer = "collector" if stamped else MAIN_SERVICE_NAME
    assert [(item.path, item.service) for item in restored] == [(reward, writer)]


@pytest.mark.parametrize(
    "destination", ["./manifest.json", "Manifest.JSON", "manifest.json/reward.txt"]
)
def test_the_pin_reserves_the_collection_manifest_from_a_destination(
    destination: str,
) -> None:
    """The manifest is a trust input, so a destination on it in any spelling, or below
    it, must not load; fail on the pin move instead."""
    from harbor.models.task.config import ArtifactConfig
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="reserved"):
        ArtifactConfig(source="/x", destination=destination)


@pytest.mark.parametrize("source", ["//manifest.json", "/MANIFEST.json"])
def test_the_pin_reserves_the_collection_manifest_from_a_source(source: str) -> None:
    """A source that maps onto the manifest with no destination must not load, and
    one with a destination still does; fail on the pin move instead."""
    from harbor.models.task.config import ArtifactConfig
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="reserved for the collection manifest"):
        ArtifactConfig(source=source)
    allowed = ArtifactConfig(source=source, destination="out/m.json")
    assert allowed.destination == "out/m.json"


def _mounted_environment(mount: Path) -> AsyncMock:
    """A mocked agent environment whose `/logs/artifacts` is a writable bind mount."""
    environment = _unmounted_environment()
    environment.auto_mounting = True
    environment.is_path_mounted = MagicMock(return_value=True)
    environment.writable_host_mount_paths = MagicMock(return_value=[mount.resolve()])
    return environment


@pytest.mark.parametrize("fault", [False, True], ids=["swap", "host-fault"])
async def test_the_pin_skips_a_swapped_mounted_entry_and_fails_on_a_host_fault(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fault: bool,
) -> None:
    """A swapped link skips a mounted entry and a full disk fails the upload, and the
    walk must have opened the entry, so an unrelated skip cannot pass; else fail."""
    from harbor.environments import tar_transfer
    from harbor.models.trial.paths import EnvironmentPaths
    from harbor.trial.artifact_handler import ArtifactHandler

    if os.name == "nt":
        pytest.skip("Windows cannot read a path without following links")
    assert tar_transfer.SUPPORTS_NOFOLLOW_WALK
    artifacts_dir = tmp_path / "artifacts"
    mount = artifacts_dir / "logs" / "artifacts"
    mount.mkdir(parents=True)
    (mount / "report.json").write_text("agent bytes")
    secret = tmp_path / "secret.json"
    secret.write_text("host secret")
    real_open = tar_transfer._open_at
    opened: list[str] = []

    def open_at(dir_fd: int, name: str, flags: int) -> int:
        """Record each open, then swap the entry for a link or fail it with ENOSPC."""
        opened.append(name)
        if name == "report.json" and fault:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        if name == "report.json" and not (mount / name).is_symlink():
            (mount / name).unlink()
            (mount / name).symlink_to(secret)
        return real_open(dir_fd, name, flags)

    monkeypatch.setattr(tar_transfer, "_open_at", open_at)
    uploaded: list[str] = []

    async def upload_file(*, source_path: Path, target_path: str) -> None:
        """Record the text of an uploaded file."""
        uploaded.append(Path(source_path).read_text())

    async def upload_dir(*, source_dir: Path, target_dir: str) -> None:
        """Record the text of every file in an uploaded directory."""
        files = (p for p in Path(source_dir).rglob("*") if p.is_file())
        uploaded.extend(path.read_text() for path in files)

    target = AsyncMock()
    target.upload_file = AsyncMock(side_effect=upload_file)
    target.upload_dir = AsyncMock(side_effect=upload_dir)
    handler = ArtifactHandler(
        artifacts=["/logs/artifacts/report.json"], logger=logging.getLogger(__name__)
    )
    upload = handler.upload_artifacts(
        target,
        artifacts_dir,
        source_artifacts_dir=EnvironmentPaths().artifacts_dir,
        target_artifacts_dir=EnvironmentPaths().artifacts_dir,
        source_env=_mounted_environment(mount),
    )

    with caplog.at_level(logging.WARNING):
        if fault:
            with pytest.raises(OSError) as raised:
                await upload
            assert raised.value.errno == errno.ENOSPC
        else:
            await upload
            assert "changed while it was being read" in caplog.text
    assert "report.json" in opened
    assert "host secret" not in uploaded


async def test_the_pin_hands_a_mounted_verifier_dir_back_before_the_reward_is_read(
    tmp_path: Path,
) -> None:
    """A test script can leave `/logs/verifier` root-owned and mode 700 (Terminal-Bench
    4.1), so the hand-back must follow the script and precede the reward read."""
    from harbor.environments.base import ExecResult
    from harbor.models.task.config import TaskOS
    from harbor.models.task.task import Task
    from harbor.models.trial.paths import TrialPaths
    from harbor.verifier.verifier import Verifier

    paths = TrialPaths(trial_dir=tmp_path / "trial")
    paths.mkdir()
    order: list[str] = []

    async def run(*args: str, **kwargs: str) -> ExecResult:
        """Record the run of the test script."""
        command = kwargs["command"] if "command" in kwargs else args[0]
        if "chmod" not in command and "/tests/test.sh" in command:
            order.append("script")
        return ExecResult(return_code=0)

    async def hand_back(path: str) -> None:
        """Record the hand-back; only then can the host read what the script wrote."""
        order.append(f"hand-back:{path}")
        paths.reward_text_path.write_text("1.0")

    environment = MagicMock()
    environment.os = TaskOS.LINUX
    environment.auto_mounting = True
    environment.is_path_mounted = MagicMock(return_value=True)
    environment.exec = AsyncMock(side_effect=run)
    environment.upload_dir = AsyncMock()
    environment.prepare_path_for_host = AsyncMock(side_effect=hand_back)

    result = await Verifier(
        task=Task(_write_task(tmp_path)), trial_paths=paths, environment=environment
    ).verify()

    assert result.rewards == {"reward": 1.0}
    assert order == ["script", "hand-back:/logs/verifier"]


def test_the_pin_hooks_are_inherited_by_every_ge_docker_environment() -> None:
    """A GE Docker environment that overrides a hook #95 or #96 rely on bypasses it."""
    from ge_core.harbor.guarded_environment import GuardedDockerEnvironment
    from ge_core.harbor.pinned_environment import PinnedDockerEnvironment
    from ge_core.harbor.source_environment import SourceDockerEnvironment

    hooks = {
        "is_path_mounted",
        "prepare_logs_for_host",
        "prepare_path_for_host",
        "writable_host_mount_paths",
    }
    for environment in (
        GuardedDockerEnvironment,
        PinnedDockerEnvironment,
        SourceDockerEnvironment,
    ):
        assert not hooks & set(vars(environment)), environment.__name__
