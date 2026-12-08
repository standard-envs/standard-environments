"""Prompt listing and instruction recovery decisions: what a diff lists, which old
draft a retained instruction names, and which text an editor opens."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.prompt_workspace_schemas import PromptRecoveryPrecondition
from ge_api.services import prompt_instruction_recovery as recovery
from ge_api.services import prompt_task_listing as listing
from ge_api.services.authoring import (
    AuthoringError,
    AuthoringNotFound,
    AuthoringValidationError,
)
from ge_api.services.prompt_discovery import WorkspaceInvalid, WorkspaceRefused
from ge_api.services.prompt_instruction_recovery import (
    RetainedInstruction,
    authoring_refusals,
    require_recovery_identity,
)
from ge_api.services.prompt_task_listing import InstructionLocation
from ge_core.layer_manifest import LayerEntry
from ge_core.ports.identity import Principal, Role


def _base(import_id=None):
    """A repository benchmark and the import its workspace sits on."""
    return SimpleNamespace(
        benchmark=SimpleNamespace(benchmark_id=uuid4()),
        link=SimpleNamespace(),
        source=SimpleNamespace(),
        imported=SimpleNamespace(
            import_id=import_id or uuid4(), commit_sha="a" * 40, manifest_path=None
        ),
        can_edit=True,
    )


def test_instruction_paths_expand_under_their_task_folder() -> None:
    """A task's declared or retained instruction paths carry their folder, so a bulk
    edit names every file of every selected task."""
    assert listing.project_instruction_paths(
        "tasks/alpha", ["instruction.md", "steps/review/instruction.md"]
    ) == ["tasks/alpha/instruction.md", "tasks/alpha/steps/review/instruction.md"]
    assert listing.project_instruction_paths("tasks/alpha", []) == []


def test_a_draft_diff_lists_added_removed_and_changed_files_only() -> None:
    """A file whose entry moved lists once, an unchanged file never, and a folder
    entry lists not at all, so a draft's changes are files an edit can open."""
    before = (
        LayerEntry("same.md", "sha256:" + "1" * 64, 3, mode=0o644),
        LayerEntry("moved.md", "sha256:" + "2" * 64, 3, mode=0o644),
        LayerEntry("gone.md", "sha256:" + "3" * 64, 3, mode=0o644),
        LayerEntry("folder", directory=True),
        LayerEntry("mode.md", "sha256:" + "4" * 64, 3, mode=0o644),
    )
    after = (
        LayerEntry("same.md", "sha256:" + "1" * 64, 3, mode=0o644),
        LayerEntry("moved.md", "sha256:" + "9" * 64, 4, mode=0o644),
        LayerEntry("added.md", "sha256:" + "5" * 64, 3, mode=0o644),
        LayerEntry("mode.md", "sha256:" + "4" * 64, 3, mode=0o755),
    )

    assert listing._changed_files(before, after) == [
        "added.md",
        "gone.md",
        "mode.md",
        "moved.md",
    ]


async def test_no_workspace_has_no_drafts_and_reads_nothing() -> None:
    """A benchmark without a workspace has no edited tasks and reads none."""
    session = AsyncMock()
    assert await listing.workspace_drafts(session, None) == []
    assert session.scalars.await_count == 0


def _workspace(import_id):
    """A stored prompt workspace on *import_id*."""
    from ge_api.db.tables import PromptWorkspace

    return PromptWorkspace(
        workspace_id=uuid4(), benchmark_id=uuid4(), import_id=import_id
    )


async def _retained(monkeypatch, path: str, *, workspace, changed, rows, base=None):
    """A retained instruction for *path* on *base*, the old changes as *changed*."""
    session = AsyncMock()
    session.scalars.return_value = rows

    async def retained_instruction_changes(*_args, **_kwargs):
        """The old draft's changed files and its revision."""
        return changed, uuid4()

    monkeypatch.setattr(
        recovery, "retained_instruction_changes", retained_instruction_changes
    )
    return await recovery.retained_instruction(
        session,
        object(),
        SimpleNamespace(),
        base if base is not None else _base(),
        path,
        workspace=workspace,
    )


async def test_a_retained_instruction_names_only_an_exact_old_instruction_path(
    monkeypatch,
) -> None:
    """Recovery exists only for an `instruction.md` the stale workspace changed: a
    current import, another file, or another folder's draft holds none."""
    stale = _workspace(uuid4())
    assert (
        await _retained(
            monkeypatch, "tasks/a/task.toml", workspace=stale, changed=[], rows=[]
        )
        is None
    )
    assert (
        await _retained(
            monkeypatch, "tasks/a/instruction.md", workspace=None, changed=[], rows=[]
        )
        is None
    )
    base = _base()
    fresh = _workspace(base.imported.import_id)
    row = SimpleNamespace(path="tasks/a", task_id=uuid4(), draft_id=uuid4())
    assert (
        await _retained(
            monkeypatch,
            "tasks/a/instruction.md",
            workspace=fresh,
            changed=["instruction.md"],
            rows=[row],
            base=base,
        )
        is None
    )

    task_id = uuid4()
    row = SimpleNamespace(path="tasks/a", task_id=task_id, draft_id=uuid4())
    found = await _retained(
        monkeypatch,
        "tasks/a/instruction.md",
        workspace=stale,
        changed=["instruction.md"],
        rows=[row],
    )
    assert isinstance(found, RetainedInstruction)
    assert found.location == InstructionLocation("tasks/a", task_id, "instruction.md")

    row = SimpleNamespace(path="tasks/a", task_id=task_id, draft_id=uuid4())
    assert (
        await _retained(
            monkeypatch,
            "tasks/a/instruction.md",
            workspace=stale,
            changed=["task.toml"],
            rows=[row],
        )
        is None
    )


def test_authoring_failures_read_as_the_workspaces_own_refusals() -> None:
    """A validation failure is invalid input and any other authoring failure a
    refusal, so an editor sees the workspace's error shape."""
    with pytest.raises(WorkspaceInvalid, match="too long"), authoring_refusals():
        raise AuthoringValidationError("too long")
    with pytest.raises(WorkspaceRefused, match="storage down"), authoring_refusals():
        raise AuthoringError("storage down")
    with authoring_refusals():
        pass


def test_a_recovery_precondition_must_name_the_exact_retained_draft() -> None:
    """Recovery requires its identity headers, and they must name the retained
    draft and revision exactly; a stale or missing pair is refused."""
    draft_id, revision_id = uuid4(), uuid4()
    retained = RetainedInstruction(
        _workspace(uuid4()),
        InstructionLocation("tasks/a", uuid4(), "instruction.md"),
        draft_id,
        revision_id,
    )
    ok = PromptRecoveryPrecondition(draft_id=draft_id, revision_id=revision_id)

    require_recovery_identity(retained, ok)
    require_recovery_identity(None, None)
    with pytest.raises(WorkspaceRefused, match="requires its draft and revision"):
        require_recovery_identity(retained, None)
    with pytest.raises(WorkspaceRefused, match="changed"):
        require_recovery_identity(None, ok)
    with pytest.raises(WorkspaceRefused, match="changed"):
        require_recovery_identity(
            retained,
            PromptRecoveryPrecondition(draft_id=uuid4(), revision_id=revision_id),
        )
    with pytest.raises(WorkspaceRefused, match="changed"):
        require_recovery_identity(
            retained,
            PromptRecoveryPrecondition(draft_id=draft_id, revision_id=uuid4()),
        )


async def test_committed_instruction_text_needs_a_bundle_and_reports_a_missing_file(
    monkeypatch,
) -> None:
    """A task version with no bundle is refused; a bundle without the file reads as
    missing, and one holding it returns its text."""

    async def missing(*_args, **_kwargs):
        """The bundle has no such file."""
        raise AuthoringNotFound("no file")

    async def present(*_args, **_kwargs):
        """The bundle's text."""
        return "Review the diff.\n"

    no_bundle = SimpleNamespace(task_id=uuid4(), archive_digest=None)
    with pytest.raises(WorkspaceRefused, match="no stored bundle"):
        await recovery.committed_instruction_text(object(), no_bundle, "instruction.md")

    monkeypatch.setattr(recovery, "read_bundle_text", missing)
    stored = SimpleNamespace(task_id=uuid4(), archive_digest="sha256:" + "1" * 64)
    assert (
        await recovery.committed_instruction_text(object(), stored, "task.toml") is None
    )
    monkeypatch.setattr(recovery, "read_bundle_text", present)
    assert (
        await recovery.committed_instruction_text(object(), stored, "instruction.md")
        == "Review the diff.\n"
    )


async def test_base_instruction_text_refuses_a_task_version_without_the_file(
    monkeypatch,
) -> None:
    """A committed instruction the bundle does not hold is refused, not read empty."""

    async def missing(*_args, **_kwargs):
        """The committed file is missing."""
        return None

    monkeypatch.setattr(recovery, "committed_instruction_text", missing)
    with pytest.raises(WorkspaceRefused, match="has no file instruction.md"):
        await recovery.base_instruction_text(
            object(), SimpleNamespace(task_id=uuid4(), archive_digest="d")
        )


def _file(content: str):
    """A draft file read with *content*."""
    return SimpleNamespace(content=content)


async def test_instruction_text_reads_the_draft_then_the_committed_file(
    monkeypatch,
) -> None:
    """No edit reads the committed file; an edit reads its draft revision, and only
    a deletion of this same task opens as empty when asked."""
    session = AsyncMock()
    workspace = _workspace(uuid4())
    task_id, other_task = uuid4(), uuid4()
    row = SimpleNamespace(task_id=task_id, draft_id=uuid4())

    async def base(*_args, **_kwargs):
        """The committed instruction."""
        return "committed\n"

    monkeypatch.setattr(recovery, "base_instruction_text", base)
    assert (
        await recovery.instruction_text(
            session, object(), SimpleNamespace(), None, "tasks/a", task_id
        )
        == "committed\n"
    )
    session.get.return_value = None
    assert (
        await recovery.instruction_text(
            session, object(), SimpleNamespace(), workspace, "tasks/a", task_id
        )
        == "committed\n"
    )

    async def draft(*_args, **_kwargs):
        """A draft the caller may read."""
        return SimpleNamespace(current_revision_id=uuid4())

    session.get.return_value = row
    session.get_one.return_value = SimpleNamespace(revision_id=uuid4())
    monkeypatch.setattr(recovery, "get_draft", draft)

    async def read(*_args, **_kwargs):
        """The revision's file."""
        return _file("edited\n")

    monkeypatch.setattr(recovery, "read_draft_revision_file", read)
    assert (
        await recovery.instruction_text(
            session, object(), SimpleNamespace(), workspace, "tasks/a", task_id
        )
        == "edited\n"
    )

    async def deleted(*_args, **_kwargs):
        """The revision deleted its instruction."""
        raise AuthoringNotFound("missing")

    monkeypatch.setattr(recovery, "read_draft_revision_file", deleted)
    assert (
        await recovery.instruction_text(
            session,
            object(),
            SimpleNamespace(),
            workspace,
            "tasks/a",
            task_id,
            missing_as_empty=True,
        )
        == ""
    )
    with pytest.raises(WorkspaceRefused, match="missing"):
        await recovery.instruction_text(
            session, object(), SimpleNamespace(), workspace, "tasks/a", other_task
        )
    with pytest.raises(WorkspaceRefused, match="missing"):
        await recovery.instruction_text(
            session,
            object(),
            SimpleNamespace(),
            workspace,
            "tasks/a",
            other_task,
            missing_as_empty=True,
        )


async def test_read_retained_instruction_returns_empty_for_a_retained_deletion(
    monkeypatch,
) -> None:
    """A retained revision that deleted its instruction reads empty, and one holding
    it returns the old bytes."""
    session = AsyncMock()
    session.get_one.return_value = SimpleNamespace(revision_id=uuid4())
    retained = RetainedInstruction(
        _workspace(uuid4()),
        InstructionLocation("tasks/a", uuid4(), "instruction.md"),
        uuid4(),
        uuid4(),
    )

    async def deleted(*_args, **_kwargs):
        """The revision deleted the file."""
        raise AuthoringNotFound("missing")

    monkeypatch.setattr(recovery, "read_draft_revision_file", deleted)
    assert await recovery.read_retained_instruction(session, object(), retained) == ""

    async def present(*_args, **_kwargs):
        """The revision's old text."""
        return _file("old\n")

    monkeypatch.setattr(recovery, "read_draft_revision_file", present)
    assert (
        await recovery.read_retained_instruction(session, object(), retained) == "old\n"
    )


async def test_a_workspace_on_the_current_import_offers_no_retained_instruction() -> (
    None
):
    """A workspace already on the benchmark's import has nothing stale to recover, so
    no draft is read for a path the current import declares."""
    session = AsyncMock()
    base = _base()
    workspace = _workspace(base.imported.import_id)

    found = await recovery.retained_instruction(
        session,
        object(),
        SimpleNamespace(),
        base,
        "tasks/a/instruction.md",
        workspace=workspace,
    )

    assert found is None
    assert session.scalars.await_count == 0


async def test_a_listing_leaves_out_a_task_hidden_from_the_reader(monkeypatch) -> None:
    """A member's earlier private task inside the organization's benchmark drops out of
    a teammate's Prompts, and the benchmark's other tasks still list."""
    team, earlier = uuid4(), uuid4()
    session = AsyncMock()
    session.execute.return_value = [(team, "sha256:" + "1" * 64)]

    async def project(_storage, batch, _drafts, _revisions, _digests, _budget):
        """Each projected member's folder."""
        return [row[0] for row in batch], []

    monkeypatch.setattr(listing, "_project_task_batch", project)
    tasks, unlisted = await listing.list_prompt_tasks(
        session,
        object(),
        Principal(user_id="ben", role=Role.CONTRIBUTOR),
        [("tasks/earlier", earlier, "ana", "e"), ("tasks/team", team, "ana", "t")],
        {},
    )

    assert (tasks, unlisted) == (["tasks/team"], [])
