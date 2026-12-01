"""Draft forks require execution authority and share the bulk-fork lock protocol."""

import asyncio
from contextlib import suppress

import pytest
import sqlalchemy as sa
from benchmark_sharing_authoring_locks_support import _change, _seed, _wait_locked
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_benchmark_sharing_forks import _shared_parent
from test_forks_api import FORKER, STRANGER

from ge_api.db.tables import Task, TaskDraft, TaskShare
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.authoring import (
    AuthoringConflict,
    AuthoringNotFound,
    create_or_resume_fork_draft,
)
from ge_api.services.bundles import lock_task_identity
from ge_api.services.forks import fork_for_user
from ge_api.services.orgs import fork_org
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility


@pytest.mark.parametrize(
    "authority,allowed",
    [
        ("view", False),
        ("edit", True),
        ("archived_edit", False),
        ("direct_share", True),
        ("public", True),
        ("owner", True),
        ("admin", True),
    ],
)
async def test_draft_fork_requires_execution_authority(
    client, session, users, bundle_storage, tmp_path, authority, allowed
):
    """View sources cannot become runnable drafts; independent rights remain."""
    parent = await _shared_parent(
        session,
        bundle_storage,
        tmp_path,
        edit=authority in {"edit", "archived_edit"},
        archived=authority == "archived_edit",
    )
    actor = (
        FORKER
        if authority == "owner"
        else "dev-admin"
        if authority == "admin"
        else STRANGER
    )
    if authority == "public":
        parent.visibility = TaskVisibility.BENCHMARK
    if authority == "direct_share":
        parent.visibility = TaskVisibility.SHARED
        session.add(
            TaskShare(
                task_id=parent.task_id,
                user_id=STRANGER,
                granted_by=FORKER,
                can_edit=False,
            )
        )
    await session.flush()
    response = await client.post(
        f"/tasks/{parent.task_id}/fork", headers=as_user(actor), json={"name": "copy"}
    )
    assert response.status_code == (201 if allowed else 404), response.text
    assert await session.scalar(
        sa.select(sa.func.count())
        .select_from(TaskDraft)
        .where(TaskDraft.contributor_id == actor)
    ) == int(allowed)


async def test_existing_fork_draft_cannot_resume_after_downgrade(
    client, session, users, bundle_storage, tmp_path
):
    """A prior successful fork does not bypass current source execution permission."""
    parent = await _shared_parent(session, bundle_storage, tmp_path, edit=True)
    path = f"/tasks/{parent.task_id}/fork"
    response = await client.post(path, headers=as_user(STRANGER), json={"name": "copy"})
    assert response.status_code == 201, response.text
    await session.execute(sa.update(CustomBenchmarkShare).values(can_edit=False))
    response = await client.post(path, headers=as_user(STRANGER), json={"name": "copy"})
    assert response.status_code == 404, response.text


@pytest.mark.parametrize("fork_first", [False, True])
async def test_draft_fork_serializes_with_grant_downgrade(
    isolated_engine, bundle_storage, tmp_path, fork_first
):
    """The fork commits before a downgrade, or sees it and creates no runnable draft."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner, editor, benchmark_id, task_id, _ = await _seed(
        factory, bundle_storage, tmp_path / "source"
    )
    pending = None
    async with factory() as changer, factory() as forker, factory() as observer:
        try:
            if fork_first:
                await create_or_resume_fork_draft(
                    forker, bundle_storage, editor, task_id, name="copy"
                )
                pid = await changer.scalar(sa.text("SELECT pg_backend_pid()"))
                pending = asyncio.create_task(
                    _change(changer, owner, editor, benchmark_id, task_id, "downgrade")
                )
                await _wait_locked(observer, pid, pending)
                await forker.commit()
                await asyncio.wait_for(pending, 5)
                await changer.commit()
            else:
                await _change(
                    changer, owner, editor, benchmark_id, task_id, "downgrade"
                )
                pid = await forker.scalar(sa.text("SELECT pg_backend_pid()"))
                pending = asyncio.create_task(
                    create_or_resume_fork_draft(
                        forker, bundle_storage, editor, task_id, name="copy"
                    )
                )
                await _wait_locked(observer, pid, pending)
                await changer.commit()
                with pytest.raises(AuthoringNotFound):
                    await asyncio.wait_for(pending, 5)
                await forker.rollback()
                assert (
                    await observer.scalar(
                        sa.select(sa.func.count())
                        .select_from(TaskDraft)
                        .where(TaskDraft.contributor_id == editor.user_id)
                    )
                    == 0
                )
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await forker.rollback()
            await changer.rollback()


async def test_draft_and_bulk_fork_lock_identities_before_source_rows(
    isolated_engine, bundle_storage, tmp_path
):
    """A bulk fork holding identities can read source rows while a draft waits."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    _, editor, _, task_id, _ = await _seed(factory, bundle_storage, tmp_path / "source")
    pending = None
    async with factory() as bulk, factory() as draft, factory() as observer:
        try:
            parent = await bulk.get(Task, task_id)
            org = await fork_org(bulk, editor.user_id, parent.org)
            name = f"{parent.name}-fork"
            for identity in sorted({(parent.org, parent.name), (org, name)}):
                await lock_task_identity(bulk, *identity)
            pid = await draft.scalar(sa.text("SELECT pg_backend_pid()"))
            pending = asyncio.create_task(
                create_or_resume_fork_draft(
                    draft, bundle_storage, editor, task_id, org=org, name=name
                )
            )
            await _wait_locked(observer, pid, pending)
            await bulk.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
            result = await fork_for_user(bulk, bundle_storage, editor, [task_id])
            assert len(result.forks) == 1
            await bulk.commit()
            with pytest.raises(AuthoringConflict):
                await asyncio.wait_for(pending, 5)
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await draft.rollback()
            await bulk.rollback()
