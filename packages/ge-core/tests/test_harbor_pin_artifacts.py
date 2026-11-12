"""Pins for harbor-patches#91 and #93, read from the installed Harbor so a replay that
loses the restored-reward, manifest or containment rules fails at the pin move."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest


def _unmounted_environment() -> AsyncMock:
    """A mocked agent environment with nothing bind-mounted."""
    environment = AsyncMock()
    environment.auto_mounting = False
    environment.is_path_mounted = MagicMock(return_value=False)
    environment.service_is_dir = AsyncMock(return_value=False)
    return environment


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

    task_dir = tmp_path / "task"
    (task_dir / "environment").mkdir(parents=True)
    (task_dir / "tests").mkdir()
    (task_dir / "task.toml").write_text("[verifier]\ntimeout_sec = 10.0\n")
    (task_dir / "instruction.md").write_text("Do nothing.")
    (task_dir / "environment" / "Dockerfile").write_text("FROM ubuntu:24.04\n")
    (task_dir / "tests" / "test.sh").write_text("#!/bin/bash\n")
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
