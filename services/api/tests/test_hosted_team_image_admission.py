"""Stored version checks for hosted team image preparation."""

import tomllib
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest

from ge_api.db.tables import Task
from ge_api.services import jobs
from ge_api.services.bundles import version_plugins
from ge_api.testing import WholeBundleGuard
from ge_cli_core.team import Experiment
from ge_core.harbor.team_contract import team_execution_contracts
from ge_core.layer_manifest import tree_entries
from ge_core.models.review import ReviewState
from ge_core.ports.storage import ObjectStorage


async def test_job_images_bind_the_admitted_archive_and_package(
    tmp_path: Path, bundle_storage: ObjectStorage
) -> None:
    """Read a layered package with a plugin stamp and check the selected Batch pins."""
    root = tmp_path / "source"
    for directory in ("team/launcher", "team/plugins/sample", "environment"):
        (root / directory).mkdir(parents=True)
    (root / "team/launcher/start.sh").write_text("exit 1\n")
    (root / "team/plugins/sample/manifest").write_text("sample")
    (root / "environment/Dockerfile").write_text("FROM task:1\n")
    task_pin = "registry.example/base@sha256:" + "1" * 64
    verifier_pin = "registry.example/verifier@sha256:" + "2" * 64
    raw = f"""
[task]
name = "sample/team"
[[metadata.team.members]]
name = "lead"
cli = "codex"
[[metadata.team.plugins]]
name = "sample"
source = "team/plugins/sample"
[metadata.ge]
image_policy = "on_demand"
[metadata.ge.build_network]
mode = "none"
[metadata.ge.source_images]
"task:1" = "{task_pin}"
"verifier:1" = "{verifier_pin}"
[verifier.environment]
docker_image = "verifier:1"
"""
    stamped = version_plugins(raw.encode(), tree_entries(root))
    (root / "task.toml").write_bytes(stamped)
    stored = await bundle_storage.put_dir_layered(root)
    fingerprint = stamped.decode().split("# se-team-package-sha256=")[1].splitlines()[0]
    (contract,) = team_execution_contracts(
        tomllib.loads(raw)["metadata"]["team"],
        Experiment(),
        contract_id=UUID(int=1),
        task_digest=stored.digest,
        package_fingerprint=fingerprint,
    )
    team = contract.descriptor()
    task = Mock(spec=Task, state=ReviewState.ACCEPTED, archive_digest=stored.digest)
    storage = WholeBundleGuard(bundle_storage)
    selected = {
        "task:1": task_pin.replace("registry.", "mirror."),
        "verifier:1": verifier_pin,
    }
    result = await jobs.hosted_team_images(
        storage, task, team, {**selected, "other": verifier_pin}
    )
    assert result == selected
    with pytest.raises(jobs.JobSubmissionRefused):
        await jobs.hosted_team_images(storage, task, team, {"task:1": task_pin})
    task.state = ReviewState.DRAFT
    with pytest.raises(jobs.JobSubmissionRefused):
        await jobs.hosted_team_images(storage, task, team, selected)
    assert (
        await jobs.hosted_team_images(
            storage, task, team, selected, trusted_runtime=True
        )
        == selected
    )
    task.state = ReviewState.ACCEPTED
    (root / "task.toml").write_bytes(b"# updated\n" + stamped)
    task.archive_digest = (await bundle_storage.put_dir_layered(root)).digest
    with pytest.raises(jobs.JobSubmissionRefused, match="archive"):
        await jobs.hosted_team_images(storage, task, team, selected)
