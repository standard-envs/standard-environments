"""Benchmark authorization changes serialize with committed task authoring writes."""

import asyncio
from uuid import uuid4

import sqlalchemy as sa

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.authoring import (
    create_or_resume_draft,
    write_draft_file,
)
from ge_api.services.benchmark_sharing import grant_benchmark, require_share_manager
from ge_api.services.bundles import ingest_bundle
from ge_api.services.custom_benchmarks import archive_custom_benchmark, set_member_order
from ge_api.services.private_versions import save_private_version
from ge_api.testing import write_bundle
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


async def _seed(factory, storage, path):
    """Commit a private task, edited draft and one benchmark Edit grant."""
    owner = Principal(user_id=f"owner-{uuid4().hex}", role=Role.CONTRIBUTOR)
    editor = Principal(user_id=f"editor-{uuid4().hex}", role=Role.CONTRIBUTOR)
    async with factory() as db:
        db.add_all(
            [
                User(user_id=owner.user_id, role=owner.role),
                User(
                    user_id=editor.user_id,
                    role=editor.role,
                    email=f"{editor.user_id}@example.com",
                ),
            ]
        )
        await db.flush()
        task = (
            await ingest_bundle(
                db,
                storage,
                owner,
                write_bundle(path, name=f"race/{uuid4().hex}"),
                layered=True,
            )
        ).task
        task.visibility = TaskVisibility.PRIVATE
        benchmark = CustomBenchmark(
            owner_id=owner.user_id,
            name="Concurrent edits",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        db.add(benchmark)
        await db.flush()
        db.add_all(
            [
                CustomBenchmarkTask(
                    benchmark_id=benchmark.benchmark_id,
                    task_id=task.task_id,
                    task_digest=task.digest,
                    ordinal=0,
                ),
                CustomBenchmarkShare(
                    benchmark_id=benchmark.benchmark_id,
                    user_id=editor.user_id,
                    granted_by=owner.user_id,
                    can_edit=True,
                ),
            ]
        )
        draft = await create_or_resume_draft(db, storage, owner, task.task_id)
        draft = await write_draft_file(
            db,
            storage,
            owner,
            draft.draft_id,
            "instruction.md",
            "Prepared edit before the race.\n",
            expected_revision=draft.current_revision_id,
        )
        await db.commit()
        return owner, editor, benchmark.benchmark_id, task.task_id, draft


async def _change(db, owner, editor, benchmark_id, task_id, change):
    """Use the same benchmark locks as grant, archive and member-removal routes."""
    if change == "revoke":
        await require_share_manager(db, owner, benchmark_id)
        await db.execute(
            sa.delete(CustomBenchmarkShare).where(
                CustomBenchmarkShare.benchmark_id == benchmark_id,
                CustomBenchmarkShare.user_id == editor.user_id,
            )
        )
    elif change == "downgrade":
        await grant_benchmark(
            db, owner, benchmark_id, f"{editor.user_id}@example.com", False
        )
    elif change == "archive":
        await archive_custom_benchmark(db, owner, benchmark_id)
    else:
        await set_member_order(db, owner, benchmark_id, [], [task_id])


async def _write(db, storage, editor, draft, operation):
    """Perform a file edit or mint a private version inside the caller's transaction."""
    if operation == "resume":
        return await create_or_resume_draft(db, storage, editor, draft.base_task_id)
    if operation == "save":
        return await save_private_version(
            db,
            storage,
            editor,
            draft.draft_id,
            expected_revision_id=draft.current_revision_id,
        )
    return await write_draft_file(
        db,
        storage,
        editor,
        draft.draft_id,
        "instruction.md",
        "This write must serialize with benchmark access.\n",
        expected_revision=draft.current_revision_id,
    )


# Review (Codex, Devin, Greptile, Custom Code Review #2319) invalid:
# PostgreSQL emits no lock-wait event; `_wait_locked` is the repo's 2 s bounded
# helper asserting `wait_event_type = 'Lock'` in `pg_stat_activity`, and
# `runtime_source` in `scripts/polling_guard/common.py` excludes `tests/`.
async def _wait_locked(observer, pid, pending):
    """Require an actual PostgreSQL lock wait rather than a scheduling delay."""
    for _ in range(200):
        waiting = await observer.scalar(
            sa.text(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid=:pid"
            ).bindparams(pid=pid)
        )
        if waiting == "Lock":
            return
        if pending.done():
            break
        await asyncio.sleep(0.01)
    raise AssertionError("competing transaction did not wait on a PostgreSQL lock")
