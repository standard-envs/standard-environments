"""Benchmark View access cannot become execution authority through a private fork."""

from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from test_forks_api import FORKER, NEW_BENCHMARK, STRANGER, _fork, _parent, _task_count

from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, TaskShare
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility


async def _shared_parent(session, storage, tmp_path, *, edit=False, archived=False):
    """Persist a private accepted source shared only through its benchmark."""
    parent = await _parent(session, storage, tmp_path, "shared-parent")
    parent.visibility = TaskVisibility.PRIVATE
    benchmark = CustomBenchmark(
        owner_id=FORKER,
        name="Shared fork source",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
        archived_at=datetime.now(UTC) if archived else None,
    )
    session.add(benchmark)
    await session.flush()
    session.add_all(
        [
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=0,
                task_id=parent.task_id,
                task_digest=parent.digest,
            ),
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=STRANGER,
                granted_by=FORKER,
                can_edit=edit,
            ),
        ]
    )
    await session.flush()
    return parent


@pytest.mark.parametrize(
    "authority,allowed",
    [
        ("view", False),
        ("edit", True),
        ("archived_edit", False),
        ("archived_task_share", True),
        ("public", True),
        ("owner", True),
        ("admin", True),
    ],
)
async def test_fork_source_requires_execution_authority(
    client, session, users, bundle_storage, tmp_path, authority, allowed
):
    """Existing independent rights survive while View and archived Edit cannot fork."""
    parent = await _shared_parent(
        session,
        bundle_storage,
        tmp_path,
        edit=authority in {"edit", "archived_edit"},
        archived=authority.startswith("archived"),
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
    if authority == "archived_task_share":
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
    readable = await client.get(f"/tasks/{parent.task_id}", headers=as_user(actor))
    assert readable.status_code == 200, readable.text
    before = await _task_count(session)
    response = await _fork(client, [parent.task_id], user=actor)
    assert response.status_code == (201 if allowed else 404), response.text
    assert await _task_count(session) == before + int(allowed)
    if allowed:
        assert response.json()["forks"][0]["visibility"] == "private"


async def test_bulk_fork_rejection_creates_neither_copy_nor_benchmark(
    client, session, users, bundle_storage, tmp_path
):
    """A mixed public/View-only batch is refused before writing any destination."""
    private = await _shared_parent(session, bundle_storage, tmp_path)
    public = await _parent(session, bundle_storage, tmp_path, "public-parent")
    public.visibility = TaskVisibility.BENCHMARK
    await session.flush()
    before = await _task_count(session)
    response = await _fork(
        client,
        [public.task_id, private.task_id],
        user=STRANGER,
        new_benchmark=NEW_BENCHMARK,
    )
    assert response.status_code == 404, response.text
    assert await _task_count(session) == before
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(CustomBenchmark)
            .where(CustomBenchmark.owner_id == STRANGER)
        )
        == 0
    )


async def test_bulk_same_stem_sources_reserve_distinct_fork_names(
    client, session, users, bundle_storage, tmp_path
):
    """Planning identity locks retains distinct destinations for equal source names."""
    from ge_api.services.bundles import ingest_bundle
    from ge_api.testing import write_bundle
    from ge_core.ports.identity import Principal, Role

    sources = []
    principal = Principal(user_id=FORKER, role=Role.CONTRIBUTOR)
    for org in ["one", "two"]:
        result = await ingest_bundle(
            session,
            bundle_storage,
            principal,
            write_bundle(tmp_path / org, name=f"{org}/common"),
            layered=True,
        )
        sources.append(result.task.task_id)
    response = await _fork(client, sources)
    assert response.status_code == 201, response.text
    assert {task["name"] for task in response.json()["forks"]} == {
        "common-fork",
        "common-fork-2",
    }
