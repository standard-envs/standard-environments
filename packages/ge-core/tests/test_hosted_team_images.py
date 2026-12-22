"""Version-bound source selection for one hosted team attempt."""

import asyncio
import json
import shutil
import tomllib
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from ge_cli_core.repo_manifest import package_version
from ge_cli_core.team import Experiment
from ge_core.gcp_batch import runner
from ge_core.gcp_batch.manifest import BatchPhase, CasLocation, PhaseManifest
from ge_core.harbor import source_approval
from ge_core.harbor.image_build import TaskImageBuilder, TaskImageBuildError
from ge_core.harbor.image_sources import ImageSourceError
from ge_core.harbor.team_contract import team_execution_contracts
from ge_core.layer_manifest import digest_bytes, encode_layer_manifest, tree_entries
from ge_core.ports.runner import TeamExecutionDescriptor

TASK = "registry.example/task@sha256:" + "1" * 64
VERIFIER = "registry.example/grader@sha256:" + "2" * 64
LOCAL = "sha256:" + "3" * 64
PINS = {"work:1": TASK, "grade:1": VERIFIER}


def _package(
    root: Path,
    *,
    prebuilt_verifier: bool = False,
    allowlist: bool = False,
    dockerfile: str = "FROM work:1\n",
    step: str | None = None,
) -> TeamExecutionDescriptor:
    """Stamp a launcher package and freeze its two seats against the stored archive."""
    for directory in ("environment", "tests", "team/launcher"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    (root / "team/launcher/start.sh").write_text("exit 1\n")
    (root / "environment/Dockerfile").write_text(dockerfile)
    (root / "instruction.md").write_text("Work together.\n")
    declaration = f"""
[task]
name = "example/team"
[[metadata.team.members]]
name = "lead"
cli = "codex"
[[metadata.team.members]]
name = "worker"
cli = "codex"
start = "on_message"
[metadata.ge]
image_policy = "on_demand"
[metadata.ge.build_network]
mode = "none"
[metadata.ge.source_images]
"work:1" = "{TASK}"
"grade:1" = "{VERIFIER}"
[environment]
docker_image = "local-task:1"
[verifier]
environment_mode = "separate"
"""
    if allowlist:
        declaration = declaration.replace(
            'mode = "none"', 'mode = "allowlist"\nallowed_hosts = ["packages.example"]'
        )
    if prebuilt_verifier:
        declaration += '[verifier.environment]\ndocker_image = "grade:1"\n'
    else:
        (root / "tests/Dockerfile").write_text("FROM grade:1\n")
    if step:
        declaration += '[[steps]]\nname = "fallback"\n[[steps]]\nname = "review"\n'
        if step == "recipe":
            declaration = declaration.replace('docker_image = "local-task:1"\n', "")
            folder = root / "steps/review/tests"
            folder.mkdir(parents=True)
            (folder / "Dockerfile").write_text("FROM another-grader:1\n")
        else:
            declaration += (
                '[steps.verifier.environment]\ndocker_image = "another-grader:1"\n'
            )
    stamped = package_version(
        declaration.encode(),
        ((entry.path, entry.digest) for entry in tree_entries(root) if entry.digest),
    )
    (root / "task.toml").write_bytes(stamped)
    (contract,) = team_execution_contracts(
        tomllib.loads(declaration)["metadata"]["team"],
        Experiment(),
        contract_id=UUID(int=1),
        task_digest=digest_bytes(encode_layer_manifest(tree_entries(root))),
        package_fingerprint=stamped.decode().strip().rsplit("=", 1)[1],
    )
    return contract.descriptor()


@pytest.mark.parametrize("step", ["recipe", "prebuilt"])
def test_separate_step_verifier_cannot_disappear(tmp_path: Path, step: str) -> None:
    """A root fallback grader must not conceal a second step-specific grader."""
    team = _package(tmp_path, step=step)
    with pytest.raises(ImageSourceError, match="step verifier"):
        source_approval.approved_team_images(tmp_path, team.task_digest, team, PINS)


@pytest.mark.parametrize(
    "dockerfile",
    [
        "FROM --platform=linux/arm64 work:1\n",
        "ARG P=linux/arm64\nFROM --platform=$P work:1 AS Base\nFROM base\n",
        "FROM --platform=$UNKNOWN work:1\n",
        'FROM --platform="linux/arm64" work:1\n',
    ],
)
def test_wrong_team_output_platform(tmp_path: Path, dockerfile: str) -> None:
    """The output cannot override the requested architecture or leave it unknown."""
    team = _package(tmp_path, dockerfile=dockerfile)
    with pytest.raises(ImageSourceError, match="linux/amd64"):
        source_approval.approved_team_images(tmp_path, team.task_digest, team, PINS)


@pytest.mark.parametrize("platform", ["linux/amd64", "linux/arm64"])
def test_team_platform_follows_compose_target(tmp_path: Path, platform: str) -> None:
    """Check the output stage, leaving a foreign build tool stage alone."""
    (tmp_path / "environment").mkdir()
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    build:\n      context: .\n      target: output\n"
    )
    team = _package(
        tmp_path,
        dockerfile=(
            "FROM --platform=linux/arm64 work:1 AS tools\n"
            f"FROM --platform={platform} work:1 AS output\n"
            "COPY --from=tools /data /data\nFROM --platform=$TARGETPLATFORM work:1\n"
        ),
    )
    if platform == "linux/arm64":
        with pytest.raises(ImageSourceError, match="linux/amd64"):
            source_approval.approved_team_images(tmp_path, team.task_digest, team, PINS)
    else:
        selected = source_approval.approved_team_images(
            tmp_path, team.task_digest, team, PINS
        )
        assert selected.task_images == {"work:1": TASK}


def test_changed_archive_invalidates_identical_pins(tmp_path: Path) -> None:
    """A version edit outside both Dockerfiles invalidates the old approval."""
    team = _package(tmp_path)
    (tmp_path / "task.toml").write_bytes(
        b"# revised\n" + (tmp_path / "task.toml").read_bytes()
    )
    edited = digest_bytes(encode_layer_manifest(tree_entries(tmp_path)))
    assert edited != team.task_digest
    with pytest.raises(ImageSourceError, match="archive"):
        source_approval.approved_team_images(tmp_path, edited, team, PINS)


@pytest.mark.parametrize("prebuilt", [False, True])
def test_verifier_pins_stay_separate(tmp_path: Path, prebuilt: bool) -> None:
    """Both verifier forms select their own mirrored base and ignore platform pins."""
    team = _package(tmp_path, prebuilt_verifier=prebuilt)
    mirror = VERIFIER.replace("registry.example", "mirror.example")
    selected = {**PINS, "grade:1": mirror, "unrelated": TASK}
    result = source_approval.approved_team_images(
        tmp_path, team.task_digest, team, selected
    )
    assert result.task_images == {"work:1": TASK}
    assert result.verifier_images == {"grade:1": mirror}


@pytest.mark.parametrize(
    "change",
    ["fingerprint", "missing", "changed", "unapproved", "policy", "alias", "context"],
)
def test_invalid_team_sources(tmp_path: Path, change: str) -> None:
    """A stale package, unapproved dependency or different recipe cannot be selected."""
    team = _package(tmp_path)
    pins = dict(PINS)
    declaration = tmp_path / "task.toml"
    if change == "fingerprint":
        team = team.model_copy(update={"package_fingerprint": "f" * 64})
    elif change == "missing":
        del pins["grade:1"]
    elif change == "changed":
        pins["work:1"] = VERIFIER
    elif change == "unapproved":
        declaration.write_text(
            declaration.read_text().replace(f'"work:1" = "{TASK}"', "")
        )
    elif change == "policy":
        declaration.write_text(
            declaration.read_text().replace('image_policy = "on_demand"', "")
        )
    elif change == "alias":
        (tmp_path / "tests/Dockerfile").write_text("FROM local-task:1\n")
        declaration.write_text(
            declaration.read_text().replace(f'"grade:1" = "{VERIFIER}"', "")
        )
    else:
        (tmp_path / "environment/sub").mkdir()
        (tmp_path / "environment/sub/Dockerfile").write_text("FROM work:1\n")
        (tmp_path / "environment/docker-compose.yaml").write_text(
            "services:\n  main:\n    build: ./sub\n"
        )
    with pytest.raises(ImageSourceError):
        source_approval.approved_team_images(tmp_path, team.task_digest, team, pins)


@pytest.mark.parametrize(
    "outcome", ["success", "allowlist", "bad-id", "failure", "cancel", "cancel-cleanup"]
)
async def test_one_local_image_for_the_whole_team(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """Check build arguments, role isolation and cleanup around a fake daemon."""
    root = tmp_path / "package"
    team = _package(root, allowlist=outcome == "allowlist")
    manifest = PhaseManifest(
        schema_version=2,
        team_execution=team,
        phase=BatchPhase.AGENT,
        job_id=UUID(int=2),
        task_cas=CasLocation(project="test", bucket="test"),
        task_archive_digests=[team.task_digest],
        n_concurrent_trials=1,
        harbor_job_config={"tasks": [{"path": f"cas:{team.task_digest}"}]},
        images=PINS,
    )
    commands: list[tuple[str, ...]] = []

    async def materialise(digest: str, target: Path) -> None:
        """Supply only the frozen CAS object."""
        assert digest == team.task_digest
        shutil.copytree(root, target, dirs_exist_ok=True)

    async def docker(builder: TaskImageBuilder, *args: str, **kwargs: Any) -> str:
        """Capture the command and policy actually sent to Docker."""
        commands.append(args)
        if args[:2] == ("buildx", "build"):
            policy = json.loads((builder.root / "source-policy.json").read_text())
            assert TASK in str(policy) and VERIFIER not in str(policy)
            if outcome == "failure":
                raise TaskImageBuildError("recipe failed")
        if args[:2] == ("image", "inspect"):
            return "mutable:tag" if outcome == "bad-id" else LOCAL + "\n"
        if args[0] == "inspect":
            return json.dumps({builder.network.network: {"IPAddress": "172.18.0.2"}})
        if args[:2] == ("image", "rm") and outcome == "cancel-cleanup":
            raise TaskImageBuildError("daemon unavailable during cleanup")
        return LOCAL if args[:2] == ("image", "ls") else ""

    monkeypatch.setattr(TaskImageBuilder, "command", docker)
    storage = AsyncMock()
    storage.materialise_dir.side_effect = materialise
    work = tmp_path / "work"

    async def use_image() -> None:
        """Hold the same image through the attempt, even when interrupted."""
        async with runner.hosted_team_image(
            manifest, storage, work, timeout=10
        ) as images:
            assert images.image_id == LOCAL
            assert images.verifier_images == {"grade:1": VERIFIER}
            assert not any(cmd[:2] == ("image", "rm") for cmd in commands)
            if outcome in {"cancel", "cancel-cleanup"}:
                raise asyncio.CancelledError

    if outcome in {"success", "allowlist"}:
        await use_image()
    else:
        with pytest.raises(
            asyncio.CancelledError
            if outcome.startswith("cancel")
            else TaskImageBuildError
        ):
            await use_image()
    (build,) = [cmd for cmd in commands if cmd[:2] == ("buildx", "build")]
    assert build[build.index("--platform") + 1] == "linux/amd64"
    assert build.count("--output") == 1
    assert build[build.index("--output") + 1] == "type=docker"
    assert f"work:1=docker-image://{TASK}" in build
    assert Path(build[-1]).name == "environment"
    if outcome == "allowlist":
        assert build[build.index("--builder") + 1] != "default"
        assert any(cmd[:2] == ("buildx", "rm") for cmd in commands)
    else:
        assert Path(build[build.index("--file") + 1]) == Path(build[-1]) / "Dockerfile"
    assert not any(
        arg in {"push", "--push", "--cache-to", "save"} or arg.startswith("type=oci")
        for cmd in commands
        for arg in cmd
    )
    assert ("image", "rm", build[build.index("--tag") + 1]) in commands
