"""The owner's save of an edited private task: its next version, as a draft.
No gate or review, since review is for publication and a private task has none."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import DraftRevision, Task, TaskDraft
from ge_api.services.authoring import (
    AuthoringConflict,
    AuthoringNotFound,
    AuthoringValidationError,
    _manifest_entries,
    _require_editable_revision,
    manifest_entries_at,
)
from ge_api.services.bundle_stream import UploadRefused

# Reviewed (2026-09-30): the save records the same gate row an ingest does, so it
# calls that writer rather than a copy; services here share underscored helpers
# across modules (ingest and cli_run_artifacts import results._read_trial_results).
from ge_api.services.bundles import _write_gate, lock_task_identity
from ge_api.services.custom_benchmarks import repoint_members
from ge_api.services.orgs import org_refusal
from ge_api.services.review import IllegalTransition, mint_task_from_revision
from ge_api.services.task_images import inherit_image_bindings
from ge_api.services.upload_secrets import check_written_files
from ge_core.layer_manifest import LayerEntry
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage


async def _follow(
    session: AsyncSession, principal: Principal, old: Task, new: Task
) -> None:
    """The author's live benchmarks move from *old* to *new*, which keeps the image
    bindings it still names, so a moved benchmark runs the digests it ran before."""
    # Reviewed (2026-09-30): a reference the base never bound stays unbound and runs
    # on the newest image of that name, on purpose; the principal: a task should
    # change when its image changes.
    await inherit_image_bindings(
        session,
        old.task_id,
        new.task_id,
        references=new.runtime_image_references or [],
    )
    await repoint_members(session, principal.user_id, old, new)


async def follow_pushed_version(
    session: AsyncSession, principal: Principal, pushed: Task
) -> None:
    """A push's new version, followed as a saved one is when the version it superseded
    is the pusher's own; call it in ingest's transaction, under its identity lock."""
    if pushed.version <= 1:
        return
    previous = await session.scalar(
        sa.select(Task).where(
            Task.org == pushed.org,
            Task.name == pushed.name,
            Task.version == pushed.version - 1,
            Task.superseded_by_task_id == pushed.task_id,
        )
    )
    if previous is not None and previous.contributor_id == principal.user_id:
        await _follow(session, principal, previous, pushed)


async def save_private_version(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    draft_id: UUID,
    *,
    expected_revision_id: UUID,
) -> Task:
    """Mints the draft's revision as the next private version, or a new draft's first.
    The owner's benchmarks holding the old version move to it."""
    owned = sa.select(TaskDraft).where(
        TaskDraft.draft_id == draft_id,
        TaskDraft.contributor_id == principal.user_id,
    )
    draft = await session.scalar(owned)
    if draft is None:
        raise AuthoringNotFound(f"no draft {draft_id}")
    base_task_id = draft.base_task_id
    forked_from_digest = draft.forked_from_digest if base_task_id is None else None
    # Scanned before the locks, since a revision and a task version never change; the
    # locked rechecks below refuse unless these are still the ones this save mints.
    unlocked_source = (
        await session.get(Task, base_task_id)
        if base_task_id is not None
        else await session.scalar(
            sa.select(Task).where(Task.digest == forked_from_digest)
        )
        if forked_from_digest is not None
        else None
    )
    scanned = await session.get(DraftRevision, expected_revision_id)
    if scanned is not None and scanned.draft_id == draft_id:
        try:
            await check_written_files(
                storage, await _changed_files(storage, unlocked_source, scanned)
            )
        except UploadRefused as exc:
            raise AuthoringValidationError(str(exc)) from exc
    base: Task | None = None
    fork_parent: Task | None = None
    if forked_from_digest is not None:
        # A fork draft locks its parent, then the identity, as resume and approval do.
        fork_parent = await session.scalar(
            sa.select(Task)
            .where(Task.digest == forked_from_digest)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        if fork_parent is None:
            raise AuthoringConflict("the task this draft forks is gone")
    # Lock order (approval follows it): identity, task, draft, benchmarks by id. The
    # task lock is NO KEY UPDATE, so a launch's job-row key check never waits on it.
    await lock_task_identity(session, draft.org, draft.name)
    if base_task_id is not None:
        base = await session.scalar(
            sa.select(Task)
            .where(Task.task_id == base_task_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    draft = await session.scalar(
        owned.with_for_update().execution_options(populate_existing=True)
    )
    if draft is None:
        raise AuthoringNotFound(f"no draft {draft_id}")
    if draft.base_task_id != base_task_id:
        raise AuthoringConflict(
            "draft moved on since it was read; reload before saving"
        )
    if draft.current_revision_id != expected_revision_id:
        raise AuthoringConflict(
            "draft changed since it was read; reload before saving",
            current_revision_id=draft.current_revision_id,
        )
    # A revision under review belongs to that review; its approval mints it.
    await _require_editable_revision(session, draft.current_revision_id)
    if base_task_id is not None and (
        base is None
        or base.contributor_id != principal.user_id
        or base.visibility is not TaskVisibility.PRIVATE
    ):
        raise AuthoringConflict(
            "only your own private task saves here; fork a shared task to edit it"
        )
    revision = await session.get(DraftRevision, draft.current_revision_id)
    if revision is None:
        raise AuthoringNotFound(f"no current revision for draft {draft_id}")
    if await session.scalar(
        sa.select(Task.task_id).where(
            Task.source_draft_revision_id == revision.revision_id
        )
    ):
        raise AuthoringConflict("this revision is already saved")
    if await session.scalar(
        sa.select(Task.task_id).where(Task.digest == revision.harbor_digest)
    ):
        raise AuthoringConflict(
            "nothing changed since a saved version; edit the draft before saving"
        )
    try:
        task, metadata = await mint_task_from_revision(
            session,
            storage,
            draft,
            revision,
            base_task=base,
            fork_parent=fork_parent,
            # Edited bytes are unreviewed, so source builds stay closed.
            state=ReviewState.DRAFT,
            refused_from=ReviewState.DRAFT,
        )
    except IllegalTransition as exc:
        raise AuthoringConflict(
            "the draft no longer matches its task"
            if base is not None
            else await _new_task_refusal(session, draft, fork_parent)
        ) from exc
    await _write_gate(session, task, metadata)
    if base is not None:
        await _follow(session, principal, base, task)
    elif fork_parent is not None:
        # As a one-step fork does: the fork runs the parent's pinned images it names.
        await inherit_image_bindings(
            session,
            fork_parent.task_id,
            task.task_id,
            references=task.runtime_image_references or [],
        )
    # The draft follows its newest version, so a further save mints the one after. A
    # fork draft's lineage is immutable, so its next edit starts from the saved task.
    if fork_parent is None:
        draft.base_task_id = task.task_id
    await session.flush()
    return task


async def _new_task_refusal(
    session: AsyncSession, draft: TaskDraft, fork_parent: Task | None
) -> str:
    """Why a draft with no base task could not mint: a taken name, the org's refusal,
    or files that no longer describe the draft's task."""
    if await session.scalar(
        sa.select(Task.task_id).where(Task.org == draft.org, Task.name == draft.name)
    ):
        return "this task name is taken; edit the saved task to change it further"
    refusal = await org_refusal(
        session,
        draft.contributor_id,
        draft.org,
        draft.name,
        fork=fork_parent is not None and fork_parent.org == draft.org,
    )
    if refusal is not None:
        return refusal
    return f"task.toml must describe {draft.org}/{draft.name} as a valid task"


async def _changed_files(
    storage: ObjectStorage, base: Task | None, revision: DraftRevision
) -> list[LayerEntry]:
    """The revision's files whose bytes *base* does not hold at that path: what the
    author introduced, since an inherited file passed its own upload's check."""
    entries = await _manifest_entries(storage, revision)
    inherited = (
        {}
        if base is None or base.archive_digest is None
        else {
            entry.path: entry.digest
            for entry in await manifest_entries_at(storage, base.archive_digest)
        }
    )
    return [
        entry
        for entry in entries
        if not entry.directory and inherited.get(entry.path) != entry.digest
    ]
