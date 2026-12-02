"""Public contract for reading an immutable task as an authoring workspace."""

from __future__ import annotations

from pathlib import Path

import pytest

from ge_api.services import task_workspace as task_workspace_service
from ge_api.testing import write_bundle


def test_a_symlinked_step_folder_is_refused_not_followed(tmp_path: Path) -> None:
    """A step folder that is a link would lead the criteria scan out of the task tree,
    so it is refused like a link under tests/."""
    from ge_api.services.authoring import AuthoringValidationError
    from ge_api.services.task_workspace import _criteria_sources

    outside = tmp_path / "outside" / "tests" / "recall"
    outside.mkdir(parents=True)
    (outside / "judge.toml").write_text('[judge]\n[[criterion]]\nname = "x"\n')
    root = tmp_path / "task"
    (root / "steps").mkdir(parents=True)
    (root / "steps" / "escape").symlink_to(
        tmp_path / "outside", target_is_directory=True
    )

    with pytest.raises(AuthoringValidationError, match="symbolic link"):
        _criteria_sources(root)


def test_a_rootless_multi_step_bundle_projects_its_first_declared_step(
    tmp_path: Path,
) -> None:
    from ge_api.services.bundles import harbor_content_digest

    root = write_bundle(tmp_path / "multi-step")
    (root / "instruction.md").unlink()
    toml = root / "task.toml"
    toml.write_text(toml.read_text() + '\n[[steps]]\nname = "a"\n')
    (root / "steps" / "a").mkdir(parents=True)
    (root / "steps" / "a" / "instruction.md").write_text("Step a.\n")

    instruction, _, _ = task_workspace_service._project_workspace(
        root, harbor_content_digest(root)
    )

    assert instruction == "Step a.\n"
