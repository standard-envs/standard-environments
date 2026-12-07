"""Pins for harbor-patches#91, #93, #95, #96, #114 and #115, read from the installed
Harbor, so a replay that loses one of their rules fails at the pin move."""

from __future__ import annotations

import errno
import json
import logging
import os
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def test_installed_harbor_validates_and_forwards_blocked_hosts() -> None:
    """The installed pin accepts blocked hosts under public and passes them on."""
    from harbor.environments.docker.compose_env import ComposeInfraEnvVars
    from harbor.models.task.config import NetworkMode, NetworkPolicy

    policy = NetworkPolicy(
        network_mode=NetworkMode.PUBLIC, blocked_hosts=["huggingface.co"]
    )
    env = ComposeInfraEnvVars(
        main_image_name="image",
        context_dir="/task",
        egress_control_initial_blocked_hosts=" ".join(policy.blocked_hosts),
    )
    assert env.to_env_dict()["EGRESS_CONTROL_INITIAL_BLOCKED_HOSTS"] == "huggingface.co"
    with pytest.raises(ValueError):
        NetworkPolicy(network_mode=NetworkMode.NO_NETWORK, blocked_hosts=["pypi.org"])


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
    environment.writable_host_mount_paths = MagicMock(return_value=[mount.resolve()])

    def is_path_mounted(path: str, host_path: Path) -> bool:
        """Only a path under `/logs/artifacts` is mounted, at the same host path."""
        posix = PurePosixPath(path)
        return posix.is_relative_to("/logs/artifacts") and Path(host_path) == (
            mount.parent.parent / posix.relative_to("/")
        )

    environment.is_path_mounted = MagicMock(side_effect=is_path_mounted)
    return environment


def _recording_target() -> tuple[AsyncMock, dict[str, object]]:
    """A mocked verifier environment and what it was sent, by target path."""
    uploads: dict[str, object] = {}

    async def upload_file(*, source_path: Path, target_path: str) -> None:
        """Record the text of an uploaded file."""
        uploads[target_path] = Path(source_path).read_text()

    async def upload_dir(*, source_dir: Path, target_dir: str) -> None:
        """Record the text of every file in an uploaded directory."""
        uploads[target_dir] = {
            path.relative_to(source_dir).as_posix(): path.read_text()
            for path in Path(source_dir).rglob("*")
            if path.is_file()
        }

    target = AsyncMock()
    target.upload_file = AsyncMock(side_effect=upload_file)
    target.upload_dir = AsyncMock(side_effect=upload_dir)
    return target, uploads


@pytest.mark.parametrize("case", ["leaf", "parent", "fault"])
async def test_the_pin_skips_a_swapped_mounted_entry_and_fails_on_a_host_fault(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case: str,
) -> None:
    """A link swapped for the entry or its parent skips it, and a full disk fails the
    upload; the walk must have opened the swapped name, so an unrelated skip fails."""
    from harbor.environments import tar_transfer
    from harbor.models.trial.paths import EnvironmentPaths
    from harbor.trial.artifact_handler import ArtifactHandler

    if os.name == "nt":
        pytest.skip("Windows cannot read a path without following links")
    assert tar_transfer.SUPPORTS_NOFOLLOW_WALK
    artifacts_dir = tmp_path / "artifacts"
    mount = artifacts_dir / "logs" / "artifacts"
    entry = "sub/report.json" if case == "parent" else "report.json"
    (mount / entry).parent.mkdir(parents=True)
    (mount / entry).write_text("agent bytes")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "report.json").write_text("host secret")
    # The name swapped for a link, and what it points at. The mount itself is declared
    # last so the entry's own walk meets the swap first.
    swapped, link_to = (
        (mount / "sub", outside)
        if case == "parent"
        else (mount / "report.json", outside / "report.json")
    )
    real_open = tar_transfer._open_at
    opened: list[str] = []

    def open_at(dir_fd: int, name: str, flags: int) -> int:
        """Record each open, then swap the name for a link or fail it with ENOSPC."""
        opened.append(name)
        if name == swapped.name and case == "fault":
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        if name == swapped.name and not swapped.is_symlink():
            swapped.rename(swapped.with_name("moved"))
            swapped.symlink_to(link_to)
        return real_open(dir_fd, name, flags)

    monkeypatch.setattr(tar_transfer, "_open_at", open_at)
    target, uploads = _recording_target()
    handler = ArtifactHandler(
        artifacts=[f"/logs/artifacts/{entry}", "/logs/artifacts"],
        logger=logging.getLogger(__name__),
    )
    upload = handler.upload_artifacts(
        target,
        artifacts_dir,
        source_artifacts_dir=EnvironmentPaths().artifacts_dir,
        target_artifacts_dir=EnvironmentPaths().artifacts_dir,
        source_env=_mounted_environment(mount),
    )

    with caplog.at_level(logging.WARNING):
        if case == "fault":
            with pytest.raises(OSError) as raised:
                await upload
            assert raised.value.errno == errno.ENOSPC
        else:
            await upload
            assert "changed while it was being read" in caplog.text
    assert swapped.name in opened
    assert "host secret" not in str(uploads)


async def test_the_pin_sends_a_verifier_no_mounted_entry_where_the_host_cannot_walk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Without the no-follow walk (Windows) a mounted entry stays recorded `ok` but none
    of it is uploaded, on every platform; else the grader reads what the agent left."""
    from harbor.environments import tar_transfer
    from harbor.models.trial.paths import EnvironmentPaths
    from harbor.trial.artifact_handler import ArtifactHandler

    monkeypatch.setattr(tar_transfer, "SUPPORTS_NOFOLLOW_WALK", False)
    artifacts_dir = tmp_path / "artifacts"
    mount = artifacts_dir / "logs" / "artifacts"
    mount.mkdir(parents=True)
    (mount / "report.json").write_text("agent bytes")
    environment = _mounted_environment(mount)
    handler = ArtifactHandler(
        artifacts=["/logs/artifacts/report.json"], logger=logging.getLogger(__name__)
    )

    manifest = await handler.download_artifacts(
        environment,
        artifacts_dir,
        source_artifacts_dir=EnvironmentPaths().artifacts_dir,
    )
    target, uploads = _recording_target()
    with caplog.at_level(logging.WARNING):
        await handler.upload_artifacts(
            target,
            artifacts_dir,
            source_artifacts_dir=EnvironmentPaths().artifacts_dir,
            target_artifacts_dir=EnvironmentPaths().artifacts_dir,
            source_env=environment,
        )

    assert {e.source: e.status for e in manifest.entries}[
        "/logs/artifacts/report.json"
    ] == "ok"
    assert uploads == {}
    assert "cannot be read safely" in caplog.text


@pytest.mark.parametrize(
    ("artifacts", "planted", "declared"),
    [
        pytest.param(
            [
                {"source": "/app/out.json", "destination": "logs/artifacts/sub/o.json"},
                {"source": "/logs/artifacts"},
            ],
            "sub/o.json",
            "/app/out.json",
            id="destination-under-the-mount",
        ),
        pytest.param(
            [
                {"source": "/logs/artifacts", "destination": "agent-output"},
                {"source": "/logs/artifacts/sub/x.json", "service": "collector"},
            ],
            "sub/x.json",
            "/logs/artifacts/sub/x.json",
            id="sidecar-source-under-the-mount",
        ),
    ],
)
async def test_the_pin_refuses_an_entry_written_inside_the_agents_mount(
    tmp_path: Path,
    artifacts: list[dict[str, str]],
    planted: str,
    declared: str,
) -> None:
    """An entry whose copy would land in the agent's mount is recorded failed, written
    nothing, and never uploaded from what the agent left there; else fail."""
    from harbor.models.trial.config import ArtifactConfig
    from harbor.models.trial.paths import EnvironmentPaths
    from harbor.trial.artifact_handler import ArtifactHandler

    artifacts_dir = tmp_path / "artifacts"
    mount = artifacts_dir / "logs" / "artifacts"
    (mount / "sub").mkdir(parents=True)
    (mount / planted).write_text("agent bytes")
    environment = _mounted_environment(mount)
    handler = ArtifactHandler(
        artifacts=[ArtifactConfig(**entry) for entry in artifacts],
        logger=logging.getLogger(__name__),
    )

    manifest = await handler.download_artifacts(
        environment,
        artifacts_dir,
        source_artifacts_dir=EnvironmentPaths().artifacts_dir,
    )

    assert {e.source: e.status for e in manifest.entries}[declared] == "failed"
    fetched = [
        c.kwargs["source_path"]
        for c in environment.service_download_file.await_args_list
    ]
    assert declared not in fetched
    target, uploads = _recording_target()
    await handler.upload_artifacts(
        target,
        artifacts_dir,
        source_artifacts_dir=EnvironmentPaths().artifacts_dir,
        target_artifacts_dir=EnvironmentPaths().artifacts_dir,
        source_env=environment,
    )
    # Uploads are keyed by the entry's source path; only the mount's own copy may go.
    assert [key for key in uploads if key != "/logs/artifacts"] == []


async def test_the_pin_refuses_an_entry_written_inside_a_second_writable_bind_mount(
    tmp_path: Path,
) -> None:
    """A mount besides `/logs/artifacts` that the environment lists is refused as the
    agent's too: nothing is written into it or uploaded from it; else fail."""
    from harbor.models.trial.config import ArtifactConfig
    from harbor.models.trial.paths import EnvironmentPaths
    from harbor.trial.artifact_handler import ArtifactHandler

    artifacts_dir = tmp_path / "artifacts"
    mount = artifacts_dir / "logs" / "artifacts"
    extra = artifacts_dir / "scratch"
    mount.mkdir(parents=True)
    extra.mkdir()
    (extra / "out.json").write_text("agent bytes")
    environment = _mounted_environment(mount)
    environment.writable_host_mount_paths = MagicMock(
        return_value=[mount.resolve(), extra.resolve()]
    )
    handler = ArtifactHandler(
        artifacts=[
            ArtifactConfig(source="/app/out.json", destination="scratch/out.json")
        ],
        logger=logging.getLogger(__name__),
    )

    manifest = await handler.download_artifacts(
        environment,
        artifacts_dir,
        source_artifacts_dir=EnvironmentPaths().artifacts_dir,
    )

    assert {e.source: e.status for e in manifest.entries}["/app/out.json"] == "failed"
    environment.service_download_file.assert_not_awaited()
    assert (extra / "out.json").read_text() == "agent bytes"
    target, uploads = _recording_target()
    await handler.upload_artifacts(
        target,
        artifacts_dir,
        source_artifacts_dir=EnvironmentPaths().artifacts_dir,
        target_artifacts_dir=EnvironmentPaths().artifacts_dir,
        source_env=environment,
    )
    assert [key for key in uploads if key != "/logs/artifacts"] == []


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


def _source_environment(tmp_path: Path, **kwargs: object) -> Any:
    """A real SE Docker environment on a trial dir; no Docker call is made."""
    from harbor.models.task.config import EnvironmentConfig
    from harbor.models.trial.paths import TrialPaths

    from ge_core.harbor.source_environment import SourceDockerEnvironment

    paths = TrialPaths(tmp_path / "trial")
    paths.mkdir()
    return SourceDockerEnvironment(
        environment_dir=tmp_path,
        environment_name="pin",
        session_id="pin",
        trial_paths=paths,
        task_env_config=EnvironmentConfig(docker_image="ubuntu:24.04"),
        **kwargs,
    )


def test_the_pin_lists_the_writable_bind_mounts_of_an_se_docker_environment(
    tmp_path: Path,
) -> None:
    """The inherited discovery names writable bind sources and skips read-only ones."""
    from harbor.constants import MAIN_SERVICE_NAME

    data, frozen = tmp_path / "data", tmp_path / "frozen"
    environment = _source_environment(
        tmp_path,
        auto_mounting=True,
        mounts=[
            {"type": "bind", "source": str(data), "target": "/data"},
            {"type": "bind", "source": str(frozen), "target": "/f", "read_only": True},
        ],
    )
    paths = environment.trial_paths

    assert environment.writable_host_mount_paths() == [
        paths.agent_dir.resolve(),
        paths.verifier_dir.resolve(),
        paths.host_artifact_path(MAIN_SERVICE_NAME, "/logs/artifacts").resolve(),
        data.resolve(),
    ]


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="the hand-back needs a host uid")
@pytest.mark.parametrize("rootless", [False, True], ids=["rootful", "rootless"])
async def test_the_pin_hands_a_path_back_through_an_se_docker_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rootless: bool
) -> None:
    """The inherited hand-back chowns the one path to the host user; else fail."""
    environment = _source_environment(tmp_path)
    environment.service_exec = AsyncMock()
    monkeypatch.setattr(
        environment, "_is_rootless_docker", AsyncMock(return_value=rootless)
    )

    await environment.prepare_path_for_host("/logs/verifier")

    owner = "0:0" if rootless else f"{os.getuid()}:{os.getgid()}"
    environment.service_exec.assert_awaited_once_with(
        f"chown -R {owner} /logs/verifier", service=None, user="root"
    )


@pytest.mark.parametrize(
    "recorded",
    ["AgentTimeoutError", "NonZeroAgentExitCodeError", "AgentSetupTimeoutError", None],
)
async def test_the_pin_tells_a_collect_hook_the_agent_error(
    recorded: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Single- and multi-step trials hand each hook, on `main` and on a sidecar, the
    type of any error Harbor recorded for the agent run, or none (#114)."""
    from harbor.agents.installed.base import NonZeroAgentExitCodeError
    from harbor.models.task.config import VerifierCollectConfig
    from harbor.models.trial.result import ExceptionInfo
    from harbor.trial import multi_step
    from harbor.trial.errors import AgentSetupTimeoutError, AgentTimeoutError
    from harbor.trial.multi_step import MultiStepTrial
    from harbor.trial.single_step import SingleStepTrial
    from harbor.trial.trial import Trial

    kinds: dict[str, type[Exception]] = {
        "AgentTimeoutError": AgentTimeoutError,
        "NonZeroAgentExitCodeError": NonZeroAgentExitCodeError,
        "AgentSetupTimeoutError": AgentSetupTimeoutError,
    }
    error = (
        ExceptionInfo.from_exception(kinds[recorded]("the agent run failed"))
        if recorded
        else None
    )

    def trial() -> MagicMock:
        """A trial whose collect pass is Harbor's own, run on a mocked environment."""
        run = AsyncMock(return_value=MagicMock(return_code=0))
        environment = MagicMock(service_exec=run, stop_service=AsyncMock())
        made = MagicMock(agent_environment=environment)
        made._are_artifacts_collected = False
        made._collect_hooks_for.return_value = [
            VerifierCollectConfig(command="close", service="main"),
            VerifierCollectConfig(command="state", service="world"),
        ]
        made._artifact_handler = MagicMock(
            download_artifacts=AsyncMock(),
            sidecar_services=MagicMock(return_value=set()),
        )
        made._run_collect_hooks = partial(Trial._run_collect_hooks, made)
        made._collect_artifacts_phased = partial(Trial._collect_artifacts_phased, made)
        return made

    single = trial()
    single.result.exception_info = error
    await SingleStepTrial._collect_artifacts(single)

    multi = trial()
    step_result = MagicMock(exception_info=None, agent_skipped=False)

    async def run_agent(*_args: object, **_kwargs: object) -> None:
        """Record the agent's error on its step, as `_run_step_agent` does."""
        step_result.exception_info = error

    awaited = ("_prepare_step", "_upload_agent_logs", "_record_container_state")
    for name in (*awaited, "_run_step_verifier"):
        setattr(multi, name, AsyncMock())
    multi._run_step_agent = run_agent
    multi._collect_step_artifacts = partial(
        MultiStepTrial._collect_step_artifacts, multi
    )
    monkeypatch.setattr(
        multi_step, "resolve_step_verifier_mode", MagicMock(return_value=None)
    )
    await MultiStepTrial._run_step(multi, MagicMock(), step_result, index=1, total=1)

    expected = {"HARBOR_AGENT_EXCEPTION": recorded} if recorded else None
    for made in (single, multi):
        calls = made.agent_environment.service_exec.await_args_list
        assert [(call.kwargs["service"], call.kwargs["env"]) for call in calls] == [
            ("main", expected),
            ("world", expected),
        ]


async def test_the_pin_streams_a_docker_folder_into_the_host_with_no_archive(
    tmp_path: Path,
) -> None:
    """A Docker folder download pipes `tar cf -` from the container into the host, so
    neither disk holds an archive copy of it (#115, the full boot disk of STA-170)."""
    from harbor.constants import MAIN_SERVICE_NAME
    from harbor.environments.base import ExecResult
    from harbor.environments.docker.docker import DockerEnvironment
    from harbor.models.task.config import EnvironmentConfig
    from harbor.models.trial.paths import TrialPaths

    (tmp_path / "environment").mkdir()
    (tmp_path / "environment" / "Dockerfile").write_text("FROM ubuntu:24.04\n")
    trial_paths = TrialPaths(trial_dir=tmp_path / "trial")
    trial_paths.mkdir()
    with patch.object(
        DockerEnvironment, "_detect_windows_containers", return_value=False
    ):
        environment = DockerEnvironment(
            environment_dir=tmp_path / "environment",
            environment_name="pin",
            session_id="pin__stream",
            trial_paths=trial_paths,
            task_env_config=EnvironmentConfig(docker_image="ubuntu:24.04"),
        )
    archive_path = AsyncMock(
        return_value=ExecResult(stdout="", stderr="", return_code=0)
    )
    commands: list[list[str]] = []

    def invocation(command: list[str]) -> tuple[list[str], dict[str, str], None]:
        """Run the compose command's `tar` part on this machine instead."""
        commands.append(command)
        return command[command.index("tar") :], dict(os.environ), None

    source = tmp_path / "app"
    (source / "node_modules").mkdir(parents=True)
    (source / "node_modules" / "dep.js").write_text("dep")
    (source / "keep.txt").write_text("kept")

    # `patch.object` raises on a missing attribute, so a Harbor rename of either
    # private hook fails this test at the pin move.
    with (
        patch.object(environment, "_run_docker_compose_command", archive_path),
        patch.object(environment, "_docker_compose_invocation", invocation),
    ):
        await environment.download_dir_with_exclusions(
            source_dir=str(source),
            target_dir=tmp_path / "out",
            exclude=["./node_modules"],
        )

    assert (tmp_path / "out" / "keep.txt").read_text() == "kept"
    assert not (tmp_path / "out" / "node_modules").exists()
    command = commands[0]
    tar = command.index("tar")
    assert command[0] == "exec" and "-T" in command[:tar]
    assert command[tar - 1] == MAIN_SERVICE_NAME
    assert command[tar : tar + 3] == ["tar", "cf", "-"]
    archive_path.assert_not_awaited()


@pytest.mark.parametrize("chained", [False, True], ids=["disk-full", "raised-from"])
async def test_the_pin_never_copies_a_folder_whole_after_a_full_disk(
    tmp_path: Path, chained: bool
) -> None:
    """After a full disk (`ENOSPC`, bare or chained) the folder is recorded as failed:
    a whole copy moves more than the stripped one that just filled the disk (#115)."""
    from harbor.models.trial.paths import EnvironmentPaths
    from harbor.trial.artifact_handler import ArtifactHandler

    error: Exception = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
    if chained:
        wrapper = RuntimeError("tar")
        wrapper.__cause__ = error
        error = wrapper
    environment = _unmounted_environment()
    environment.service_is_dir = AsyncMock(return_value=True)
    environment.service_download_dir_with_exclusions.side_effect = error
    handler = ArtifactHandler(artifacts=["/app"], logger=logging.getLogger(__name__))

    manifest = await handler.download_artifacts(
        environment,
        tmp_path / "artifacts",
        source_artifacts_dir=EnvironmentPaths().artifacts_dir,
    )

    whole = [
        call
        for call in environment.service_download_dir.await_args_list
        if call.kwargs.get("source_dir") == "/app"
    ]
    assert whole == []
    assert {entry.source: entry.status for entry in manifest.entries}[
        "/app"
    ] == "failed"


async def test_the_pin_still_copies_a_folder_whole_when_the_pack_fails_otherwise(
    tmp_path: Path,
) -> None:
    """A pack that fails for another cause, such as an image without `tar`, still falls
    back to a whole copy, so the folder is collected (#115 kept that path)."""
    from harbor.models.trial.paths import EnvironmentPaths
    from harbor.trial.artifact_handler import ArtifactHandler

    environment = _unmounted_environment()
    environment.service_is_dir = AsyncMock(return_value=True)
    environment.service_download_dir_with_exclusions.side_effect = RuntimeError(
        "tar: not found"
    )
    handler = ArtifactHandler(artifacts=["/app"], logger=logging.getLogger(__name__))

    manifest = await handler.download_artifacts(
        environment,
        tmp_path / "artifacts",
        source_artifacts_dir=EnvironmentPaths().artifacts_dir,
    )

    whole = [
        call
        for call in environment.service_download_dir.await_args_list
        if call.kwargs.get("source_dir") == "/app"
    ]
    assert len(whole) == 1
    assert {entry.source: entry.status for entry in manifest.entries}["/app"] == "ok"


@pytest.mark.parametrize("filename", ["reward.txt", "reward.json"])
def test_the_pin_turns_non_utf8_reward_files_into_verifier_output_parse_error(
    tmp_path: Path, filename: str
) -> None:
    """Non-UTF-8 verifier outputs raise VerifierOutputParseError (#134) and GE treats
    that error as a non-retryable, uncounted verifier failure."""
    from harbor.models.task.task import Task
    from harbor.models.trial.paths import TrialPaths
    from harbor.verifier.verifier import Verifier, VerifierOutputParseError

    from ge_core.harbor.attempt_outcome import (
        VERIFIER_NOT_SCORED,
        grading_exception_reason,
    )
    from ge_core.harbor.error_policy import retry_can_help, reward_counts

    task_dir = _write_task(tmp_path)
    paths = TrialPaths(trial_dir=tmp_path / "trial")
    paths.mkdir()
    (paths.verifier_dir / filename).write_bytes(b"\xff\xfe\x00invalid-utf8")
    verifier = Verifier(
        task=Task(task_dir),
        trial_paths=paths,
        environment=_unmounted_environment(),
    )

    with pytest.raises(VerifierOutputParseError):
        if filename.endswith(".json"):
            verifier._parse_reward_json()
        else:
            verifier._parse_reward_text()

    name = VerifierOutputParseError.__name__
    assert grading_exception_reason(name) == VERIFIER_NOT_SCORED
    assert retry_can_help(name) is False
    assert reward_counts(name) is False
