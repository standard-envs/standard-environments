"""Instruction draft reads, writes and exact retained-recovery identities."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import DraftRevision, PromptWorkspace, PromptWorkspaceDraft, Task
from ge_api.prompt_workspace_schemas import PromptEditRead, PromptRecoveryPrecondition
from ge_api.services.authoring import (
    AuthoringError,
    AuthoringNotFound,
    AuthoringValidationError,
    create_or_resume_draft,
    delete_draft_file,
    get_draft,
    read_bundle_text,
    read_draft_file,
    read_draft_revision_file,
    write_draft_file,
)
from ge_api.services.prompt_discovery import (
    WorkspaceBase,
    WorkspaceInvalid,
    WorkspaceRefused,
)
from ge_api.services.prompt_task_listing import (
    INSTRUCTION_FILE,
    InstructionLocation,
    retained_instruction_changes,
    task_draft_changes,
)
from ge_api.services.task_tree import ManifestReadBudget
from ge_core.bundle import is_instruction_path
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage


@contextmanager
def authoring_refusals() -> Iterator[None]:
    """Read a draft error as the workspace's own: invalid input, or a refusal."""
    try:
        yield
    except AuthoringValidationError as exc:
        raise WorkspaceInvalid(str(exc)) from exc
    except AuthoringError as exc:
        raise WorkspaceRefused(str(exc)) from exc


@dataclass(frozen=True, slots=True)
class RetainedInstruction:
    """A locked workspace location bound to one immutable old draft revision."""

    workspace: PromptWorkspace
    location: InstructionLocation
    draft_id: UUID
    revision_id: UUID


def require_recovery_identity(
    retained: RetainedInstruction | None,
    expected: PromptRecoveryPrecondition | None,
) -> None:
    """Refuse stale recovery intent before any current-file fallback."""
    if retained is not None and expected is None:
        raise WorkspaceRefused(
            "Retained instruction recovery requires its draft and revision; reload"
        )
    if expected is not None and (
        retained is None
        or retained.draft_id != expected.draft_id
        or retained.revision_id != expected.revision_id
    ):
        raise WorkspaceRefused("Retained instruction changed; reload before continuing")


async def retained_instruction(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    base: WorkspaceBase,
    path: str,
    *,
    workspace: PromptWorkspace | None,
) -> RetainedInstruction | None:
    """Match only an exact changed legacy path on a locked stale workspace."""
    folder, _, name = path.rpartition("/")
    if name != INSTRUCTION_FILE:
        return None
    if workspace is None or workspace.import_id == base.imported.import_id:
        return None
    folders = [folder]
    parts = path.rsplit("/", 3)
    if len(parts) == 4 and parts[1] == "steps":
        folders.append(parts[0])
    rows = await session.scalars(
        sa.select(PromptWorkspaceDraft).where(
            PromptWorkspaceDraft.workspace_id == workspace.workspace_id,
            PromptWorkspaceDraft.path.in_(folders),
        )
    )
    for row in rows:
        relative = path.removeprefix(row.path + "/")
        if not is_instruction_path(relative):
            continue
        with authoring_refusals():
            paths, revision = await retained_instruction_changes(
                session, storage, principal, row, ManifestReadBudget()
            )
        if relative in paths:
            return RetainedInstruction(
                workspace,
                InstructionLocation(
                    folder=row.path, task_id=row.task_id, path=relative
                ),
                row.draft_id,
                revision,
            )
    return None


async def base_instruction_text(
    storage: ObjectStorage, task: Task, path: str = INSTRUCTION_FILE
) -> str:
    """A task version's committed instruction."""
    text = await committed_instruction_text(storage, task, path)
    if text is None:
        raise WorkspaceRefused(f"draft has no file {path}")
    return text


async def committed_instruction_text(
    storage: ObjectStorage, task: Task, path: str
) -> str | None:
    """Distinguish a missing committed instruction from an empty one."""
    if task.archive_digest is None:
        raise WorkspaceRefused(f"task {task.task_id} has no stored bundle")
    with authoring_refusals():
        try:
            return await read_bundle_text(storage, task.archive_digest, path)
        except AuthoringNotFound:
            return None


async def instruction_text(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    workspace: PromptWorkspace | None,
    folder: str,
    task_id: UUID,
    path: str = INSTRUCTION_FILE,
    *,
    missing_as_empty: bool = False,
) -> str:
    """Read draft or committed text; public editors can open a current deletion."""
    row = None
    if workspace is not None:
        row = await session.get(PromptWorkspaceDraft, (workspace.workspace_id, folder))
    if row is not None:
        with authoring_refusals():
            draft = await get_draft(session, principal, row.draft_id)
            revision = await session.get_one(DraftRevision, draft.current_revision_id)
            try:
                file = await read_draft_revision_file(storage, revision, path)
            except AuthoringNotFound:
                if not missing_as_empty or row.task_id != task_id:
                    raise
                return ""
        return file.content
    return await base_instruction_text(
        storage, await session.get_one(Task, task_id), path
    )


async def set_instruction(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    workspace: PromptWorkspace,
    folder: str,
    task_id: UUID,
    path: str,
    text: str | None,
    *,
    retained_revision: UUID | None = None,
) -> PromptWorkspaceDraft | None:
    """Set draft text, or remove a retained addition when *text* is None."""
    base_text = await committed_instruction_text(
        storage, await session.get_one(Task, task_id), path
    )
    row = await session.get(PromptWorkspaceDraft, (workspace.workspace_id, folder))
    if row is None and text == base_text:
        return None
    # Keep acquisition beside the no-op check: ordinary edits may create a draft,
    # retained edits must lock the linked revision. Both use one mutation/reconcile
    # path below; splitting acquisition would pass base/link state through wrappers.
    if retained_revision is None:
        draft = await create_or_resume_draft(session, storage, principal, task_id)
    else:
        assert row is not None and row.task_id == task_id
        draft = await get_draft(session, principal, row.draft_id, for_update=True)
        if draft.current_revision_id != retained_revision:
            raise WorkspaceRefused("Retained draft changed; reload before saving")
    try:
        current = await read_draft_file(
            session, storage, principal, draft.draft_id, path
        )
        current_text, current_revision = current.content, current.revision_id
    except AuthoringNotFound:
        if retained_revision is None:
            if row is None or row.task_id != task_id:
                raise
            await get_draft(session, principal, row.draft_id)
        current_text, current_revision = None, draft.current_revision_id
    if text is None:
        await delete_draft_file(
            session,
            storage,
            principal,
            draft.draft_id,
            path,
            expected_revision=current_revision,
            allow_missing_base_root=(
                path == INSTRUCTION_FILE
                and base_text is None
                and row is not None
                and row.task_id == task_id
            ),
        )
    elif current_text != text:
        await write_draft_file(
            session,
            storage,
            principal,
            draft.draft_id,
            path,
            text,
            expected_revision=current_revision,
        )
    _, changes = await task_draft_changes(session, storage, task_id, draft.draft_id)
    if not changes:
        if row is not None:
            await session.delete(row)
            await session.flush()
        return None
    if row is None:
        row = PromptWorkspaceDraft(
            workspace_id=workspace.workspace_id,
            path=folder,
            task_id=task_id,
            draft_id=draft.draft_id,
        )
        session.add(row)
    else:
        row.task_id, row.draft_id = task_id, draft.draft_id
    await session.flush()
    return row


async def save_retained_instruction(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    retained: RetainedInstruction,
    path: str,
    data: bytes,
) -> PromptEditRead:
    """Save exact old draft bytes and return their actual saved revision."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WorkspaceInvalid(f"{path} is not UTF-8 text") from exc
    with authoring_refusals():
        row = await set_instruction(
            session,
            storage,
            principal,
            retained.workspace,
            retained.location.folder,
            retained.location.task_id,
            retained.location.path,
            text,
            retained_revision=retained.revision_id,
        )
    saved_draft_id = row.draft_id if row else retained.draft_id
    return PromptEditRead(
        path=path,
        edited=row is not None,
        size=len(data),
        draft_id=saved_draft_id,
        revision_id=(
            await get_draft(session, principal, saved_draft_id)
        ).current_revision_id,
    )


async def discard_retained_instruction(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    retained: RetainedInstruction,
) -> None:
    """Restore committed old bytes while preserving other edits and identity checks."""
    location = retained.location
    text = await committed_instruction_text(
        storage, await session.get_one(Task, location.task_id), location.path
    )
    with authoring_refusals():
        await set_instruction(
            session,
            storage,
            principal,
            retained.workspace,
            location.folder,
            location.task_id,
            location.path,
            text,
            retained_revision=retained.revision_id,
        )


async def read_retained_instruction(
    session: AsyncSession,
    storage: ObjectStorage,
    retained: RetainedInstruction,
) -> str:
    """Read the authorized immutable old revision, including retained deletions."""
    with authoring_refusals():
        revision = await session.get_one(DraftRevision, retained.revision_id)
        try:
            file = await read_draft_revision_file(
                storage, revision, retained.location.path
            )
            return file.content
        except AuthoringNotFound:
            return ""
