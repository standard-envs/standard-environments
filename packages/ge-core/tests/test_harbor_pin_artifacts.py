"""Pins for harbor-patches#91 and #93, read from the installed Harbor so a replay
that loses a restored reward or artifact-path containment fails at the pin move."""

from __future__ import annotations

from pathlib import Path

import pytest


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
    from unittest.mock import AsyncMock, MagicMock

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
    import logging
    from unittest.mock import AsyncMock, MagicMock

    from harbor.models.trial.paths import EnvironmentPaths
    from harbor.trial.artifact_handler import ArtifactHandler

    artifacts_dir = tmp_path / "artifacts"
    mounted = artifacts_dir / "logs" / "artifacts"
    mounted.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (mounted / "evil").symlink_to(outside)
    environment = AsyncMock()
    environment.auto_mounting = False
    environment.is_path_mounted = MagicMock(return_value=False)
    environment.service_is_dir = AsyncMock(return_value=False)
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
