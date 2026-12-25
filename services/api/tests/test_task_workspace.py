"""Public contract for reading an immutable task as an authoring workspace."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

# Load the judge projector's first RewardKit import during collection so the
# nested workspace test measures projection separately from package startup.
import rewardkit.agents as _rewardkit_agents  # noqa: F401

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


@pytest.fixture
def nested_judges(tmp_path: Path) -> Path:
    """Build two distinct judge inputs with a shared local id in one step."""
    (tmp_path / "task.toml").write_text('[task]\nname="local/nested"\n')
    (tmp_path / "instruction.md").write_text("Review the result.")
    for name, weight in (("alpha", 2), ("beta", 3)):
        folder = tmp_path / "steps/review/tests/rubric" / name
        folder.mkdir(parents=True)
        (folder / "judge.toml").write_text(
            f'[judge]\n[[criterion]]\nid="shared"\ndescription="{name}"\nweight={weight}\n'
        )
    return tmp_path


def test_nested_judges_match_the_draft_and_still_require_the_digest(
    nested_judges: Path,
) -> None:
    """Task and draft return the same rows and preserve the immutable source check."""
    from ge_api.services import draft_workspace
    from ge_api.services.authoring import AuthoringTreeEntry, AuthoringValidationError
    from ge_api.services.bundles import harbor_content_digest

    root = nested_judges
    instruction, config, projected = task_workspace_service._project_workspace(
        root, harbor_content_digest(root)
    )
    tree = tuple(
        AuthoringTreeEntry(
            file.relative_to(root).as_posix(),
            file.is_dir(),
            None if file.is_dir() else "sha256:" + "1" * 64,
            None if file.is_dir() else file.stat().st_size,
        )
        for file in sorted(root.rglob("*"))
    )
    paths = draft_workspace._criterion_paths(tree)
    _, draft = draft_workspace._project(
        config, [(p, (root / p).read_text()) for p in paths]
    )
    assert instruction == "Review the result."
    assert projected == draft
    for projection in (projected, draft):
        assert [
            (c.id, c.path, c.dimension, c.statement, c.weight, c.editable)
            for c in projection.criteria
        ] == [
            (
                "shared",
                "steps/review/tests/rubric/alpha/judge.toml",
                "review/alpha",
                "alpha",
                2,
                False,
            ),
            (
                "shared",
                "steps/review/tests/rubric/beta/judge.toml",
                "review/beta",
                "beta",
                3,
                False,
            ),
        ]
    with pytest.raises(AuthoringValidationError, match="Harbor digest"):
        task_workspace_service._project_workspace(root, "sha256:" + "0" * 64)


@pytest.mark.parametrize("outcome", ["recovered", "withdrawn", "changed"])
async def test_failed_display_rechecks_access_and_source_before_storing(
    nested_judges: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """Only a still-visible and current task can recover its failed projection."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from ge_api.services import task_workspace as service
    from ge_api.services.authoring import AuthoringNotFound, AuthoringStorageUnavailable
    from ge_api.services.bundles import harbor_content_digest
    from ge_core.ports.identity import Principal, Role

    task = SimpleNamespace(
        task_id=uuid4(),
        digest=harbor_content_digest(nested_judges),
        archive_digest="sha256:" + "2" * 64,
        superseded_by_task_id=None,
    )
    current = task
    if outcome == "changed":
        current = SimpleNamespace(
            digest="sha256:" + "3" * 64, archive_digest=task.archive_digest
        )
    session = AsyncMock()
    session.scalar.side_effect = [task, None if outcome == "withdrawn" else current]
    session.get.side_effect = [SimpleNamespace(state="failed", document=None), None]
    bundle = MagicMock()
    bundle.return_value.__aenter__.return_value = SimpleNamespace(root=nested_judges)
    monkeypatch.setattr(service, "open_bundle", bundle)
    caps = SimpleNamespace(can_run=False, can_run_gate=False, can_save_private=False)
    monkeypatch.setattr(service, "read_task_capabilities", AsyncMock(return_value=caps))
    monkeypatch.setattr(service, "may_edit", AsyncMock(return_value=False))
    principal = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
    pending = service.read_task_workspace(session, AsyncMock(), principal, task.task_id)
    if outcome == "recovered":
        workspace = await pending
        assert not workspace.can_run and not workspace.can_edit
        assert [row.statement for row in workspace.criteria.criteria] == [
            "alpha",
            "beta",
        ]
        session.execute.assert_awaited_once()
    else:
        with pytest.raises(
            AuthoringNotFound if outcome == "withdrawn" else AuthoringStorageUnavailable
        ):
            await pending
        session.execute.assert_not_awaited()


@pytest.mark.parametrize(
    ("task_toml", "expected"),
    [
        ('[metadata.ge]\nlive_log = "agent/team.log"\n', "agent/team.log"),
        ('[metadata.ge]\nlive_log = "team.log"\n', None),
        ('version = "1.0"\n', None),
        ("[metadata.ge\n", None),
    ],
    ids=["named", "no plain file name", "not named", "does not parse"],
)
async def test_the_workspace_read_says_which_log_the_task_names(
    monkeypatch: pytest.MonkeyPatch, task_toml: str, expected: str | None
) -> None:
    """The task page shows a Live log tab for exactly the file a run streams."""
    from ge_api.routers import authoring
    from ge_api.schemas import TaskRead
    from ge_api.services.task_workspace import TaskWorkspace

    workspace = TaskWorkspace(
        task=MagicMock(),
        validity_gate=None,
        instruction="Do it.",
        task_toml=task_toml,
        criteria={"aggregation": "weighted_mean", "criteria": []},
        can_edit=False,
    )
    for name, answer in (
        ("load_task_workspace", workspace),
        ("serialize_task", TaskRead.model_construct()),
        ("authored_task_run_status", "not_run"),
        ("read_task_validity_gate", None),
    ):
        monkeypatch.setattr(authoring, name, AsyncMock(return_value=answer))

    read = await authoring.read_task_workspace(
        MagicMock(), MagicMock(), MagicMock(), MagicMock(), uuid4()
    )

    assert read.live_log == expected
