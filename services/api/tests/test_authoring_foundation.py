"""Durability contract for the bundle-native authoring foundation."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, IntegrityError

from ge_api.db.tables import DraftRevision, TaskDraft
from ge_api.services.bundles import ingest_bundle
from ge_core.ports.identity import Principal, Role

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)


@asynccontextmanager
async def _rejected(session, match: str):
    savepoint = await session.begin_nested()
    try:
        yield
        await session.flush()
        await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    except (IntegrityError, DBAPIError) as exc:
        assert match in str(exc).lower(), str(exc)
        await savepoint.rollback()
        return
    await savepoint.rollback()
    raise AssertionError("expected PostgreSQL to reject the write")


async def _seed(session, bundle_storage, bundle_dir: Path):
    task = (
        await ingest_bundle(
            session, bundle_storage, CONTRIBUTOR, bundle_dir, layered=False
        )
    ).task
    stored = await bundle_storage.put_dir_layered(bundle_dir)
    draft_id, revision_id = uuid4(), uuid4()
    draft = TaskDraft(
        draft_id=draft_id,
        contributor_id=task.contributor_id,
        org=task.org,
        name=task.name,
        base_task_id=task.task_id,
        current_revision_id=revision_id,
    )
    revision = DraftRevision(
        revision_id=revision_id,
        draft_id=draft_id,
        parent_revision_id=None,
        sequence=1,
        manifest_digest=stored.digest,
        harbor_digest=task.digest,
        created_by=task.contributor_id,
    )
    session.add_all([draft, revision])
    await session.flush()
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await session.execute(sa.text("SET CONSTRAINTS ALL DEFERRED"))
    return draft, revision


async def test_draft_persists_one_current_immutable_bundle_revision(
    session, users, bundle_storage, bundle_dir: Path
) -> None:
    draft, revision = await _seed(session, bundle_storage, bundle_dir)

    assert draft.current_revision_id == revision.revision_id
    assert revision.draft_id == draft.draft_id
    assert revision.parent_revision_id is None
    assert revision.sequence == 1
    assert await bundle_storage.get_bytes(revision.manifest_digest)


async def test_draft_revisions_are_append_only_in_postgres(
    session, users, bundle_storage, bundle_dir: Path
) -> None:
    _, revision = await _seed(session, bundle_storage, bundle_dir)

    async with _rejected(session, "append-only"):
        await session.execute(
            sa.update(DraftRevision)
            .where(DraftRevision.revision_id == revision.revision_id)
            .values(sequence=2)
        )


async def test_current_revision_cannot_belong_to_another_draft(
    session, users, bundle_storage, bundle_dir: Path
) -> None:
    draft, _ = await _seed(session, bundle_storage, bundle_dir)
    other_id, other_revision_id = uuid4(), uuid4()
    other = TaskDraft(
        draft_id=other_id,
        contributor_id=draft.contributor_id,
        org="other",
        name="draft",
        base_task_id=None,
        current_revision_id=other_revision_id,
    )
    other_revision = DraftRevision(
        revision_id=other_revision_id,
        draft_id=other_id,
        parent_revision_id=None,
        sequence=1,
        manifest_digest="sha256:" + "1" * 64,
        harbor_digest="sha256:" + "2" * 64,
        created_by=draft.contributor_id,
    )
    session.add_all([other, other_revision])
    await session.flush()

    async with _rejected(session, "current_revision_same_draft"):
        draft.current_revision_id = other_revision_id


async def test_revision_parent_cannot_cross_drafts(
    session, users, bundle_storage, bundle_dir: Path
) -> None:
    draft, _ = await _seed(session, bundle_storage, bundle_dir)
    other_id, other_revision_id = uuid4(), uuid4()
    other = TaskDraft(
        draft_id=other_id,
        contributor_id=draft.contributor_id,
        org="other",
        name="draft",
        base_task_id=None,
        current_revision_id=other_revision_id,
    )
    other_revision = DraftRevision(
        revision_id=other_revision_id,
        draft_id=other_id,
        parent_revision_id=None,
        sequence=1,
        manifest_digest="sha256:" + "3" * 64,
        harbor_digest="sha256:" + "4" * 64,
        created_by=draft.contributor_id,
    )
    session.add_all([other, other_revision])
    await session.flush()

    async with _rejected(session, "parent_same_draft"):
        session.add(
            DraftRevision(
                draft_id=draft.draft_id,
                parent_revision_id=other_revision_id,
                sequence=2,
                manifest_digest="sha256:" + "5" * 64,
                harbor_digest="sha256:" + "6" * 64,
                created_by=draft.contributor_id,
            )
        )


async def test_one_task_version_cannot_fork_two_authoring_drafts(
    session, users, bundle_storage, bundle_dir: Path
) -> None:
    draft, _ = await _seed(session, bundle_storage, bundle_dir)

    async with _rejected(session, "base_task_id"):
        session.add(
            TaskDraft(
                contributor_id=draft.contributor_id,
                org=draft.org,
                name=draft.name,
                base_task_id=draft.base_task_id,
                current_revision_id=uuid4(),
            )
        )


async def test_one_contributor_cannot_have_two_new_drafts_for_one_identity(
    session, users
) -> None:
    first_draft_id, first_revision_id = uuid4(), uuid4()
    first = TaskDraft(
        draft_id=first_draft_id,
        contributor_id=CONTRIBUTOR.user_id,
        org="acme",
        name="new-widget",
        base_task_id=None,
        current_revision_id=first_revision_id,
    )
    first_revision = DraftRevision(
        revision_id=first_revision_id,
        draft_id=first_draft_id,
        parent_revision_id=None,
        sequence=1,
        manifest_digest="sha256:" + "1" * 64,
        harbor_digest="sha256:" + "2" * 64,
        created_by=CONTRIBUTOR.user_id,
    )
    session.add_all([first, first_revision])
    await session.flush()

    second_draft_id, second_revision_id = uuid4(), uuid4()
    async with _rejected(session, "new_identity"):
        session.add_all(
            [
                TaskDraft(
                    draft_id=second_draft_id,
                    contributor_id=CONTRIBUTOR.user_id,
                    org="acme",
                    name="new-widget",
                    base_task_id=None,
                    current_revision_id=second_revision_id,
                ),
                DraftRevision(
                    revision_id=second_revision_id,
                    draft_id=second_draft_id,
                    parent_revision_id=None,
                    sequence=1,
                    manifest_digest="sha256:" + "3" * 64,
                    harbor_digest="sha256:" + "4" * 64,
                    created_by=CONTRIBUTOR.user_id,
                ),
            ]
        )
