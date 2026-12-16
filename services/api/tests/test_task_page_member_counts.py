"""Dataset-scoped task searches attach counts only to their authorized page."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.sql import visitors

from ge_api.db.tables import Task
from ge_api.routers import tasks
from ge_api.schemas import TaskRead
from ge_core.ports.identity import Principal, Role

DATASET = UUID("11111111-1111-4111-8111-111111111111")
VIEWER = Principal(user_id="alice", role=Role.CONTRIBUTOR)


@pytest.fixture
def page_dependencies(monkeypatch):
    """Provide a one-use SQL page and the normal task serialization boundary."""
    rows = [
        SimpleNamespace(task_id=UUID(int=1), org="one", name="same"),
        SimpleNamespace(task_id=UUID(int=2), org="two", name="same"),
        SimpleNamespace(task_id=UUID(int=3), org="three", name="empty"),
    ]
    reads = [
        TaskRead(
            task_id=row.task_id,
            org=row.org,
            name=row.name,
            version=1,
            digest=f"digest-{row.task_id}",
            archive_digest=None,
            state="accepted",
            provenance="benchmark_reference",
            visibility="benchmark",
            contributor_id="alice",
            forked_from_digest="parent-digest",
            title=row.name,
            summary=None,
            domain="code",
            category="fix",
            difficulty=None,
            tags=[],
            profile_version=None,
            task_format_version=None,
            has_structured_prompt=True,
            has_golden_trajectory=True,
            app_slugs=[],
            created_at=datetime(2026, 12, 5, tzinfo=UTC),
            superseded_by_task_id=None,
            source_benchmark="source",
            fork_origin={"version": 2, "latest_version": 4, "can_update": True},
            run_readiness={"runnable": True, "admission": "accepted"},
        )
        for row in rows
    ]
    session = AsyncMock()
    session.scalar.return_value = 91
    session.scalars.return_value = iter(rows)
    serialize = AsyncMock(return_value=reads)
    counts = AsyncMock(return_value={("one", "same"): (7, 19), ("two", "same"): (0, 0)})
    monkeypatch.setattr(tasks, "task_reads", serialize)
    monkeypatch.setattr(tasks, "graded_counts", counts, raising=False)
    monkeypatch.setattr(
        tasks, "visible_to", lambda _: Task.contributor_id == "visible-user"
    )
    return SimpleNamespace(
        session=session, rows=rows, reads=reads, serialize=serialize, counts=counts
    )


@pytest.mark.anyio
async def test_counts_attach_exact_families_and_zero_to_visible_page(page_dependencies):
    """Counts retain organization keys, zero families, and existing serialized facts."""
    deps = page_dependencies
    page = await tasks.list_tasks(
        VIEWER,
        deps.session,
        SimpleNamespace(max_page_size=500),
        dataset_id=DATASET,
        include_member_counts=True,
    )

    assert [item.member_counts.model_dump() for item in page.items] == [
        {"run_count": 7, "graded_trial_count": 19},
        {"run_count": 0, "graded_trial_count": 0},
        {"run_count": 0, "graded_trial_count": 0},
    ]
    deps.counts.assert_awaited_once_with(deps.session, VIEWER, deps.rows)
    deps.serialize.assert_awaited_once_with(deps.session, deps.rows, principal=VIEWER)
    assert page.total == 91
    assert page.items[0].source_benchmark == "source"
    assert page.items[0].fork_origin.model_dump() == {
        "version": 2,
        "latest_version": 4,
        "can_update": True,
    }
    assert page.items[0].run_readiness.admission == "accepted"
    assert deps.session.scalar.await_count == deps.session.scalars.await_count == 1
    deps.session.execute.assert_not_awaited()


@pytest.mark.anyio
async def test_counts_keep_search_membership_visibility_order_and_page(
    page_dependencies, monkeypatch
):
    """The count input is the same filtered window the existing search returns."""
    deps = page_dependencies
    matching = AsyncMock(return_value=[UUID(int=1), UUID(int=2)])
    monkeypatch.setattr(tasks, "matching_task_ids", matching)
    page = await tasks.list_tasks(
        VIEWER,
        deps.session,
        SimpleNamespace(max_page_size=500),
        dataset_id=DATASET,
        include_member_counts=True,
        q="visible task",
        domain="code",
        category="fix",
        limit=3,
        offset=8,
    )

    count_query = deps.session.scalar.await_args.args[0]
    query = deps.session.scalars.await_args.args[0]
    assert str(count_query.whereclause) == str(query.whereclause)
    sql = str(query)
    assert "canonical_dataset_tasks" in sql
    assert "canonical_dataset_tasks.task_digest = tasks.digest" in sql
    assert "tasks.title" in sql and "tasks.name" in sql
    assert "tasks.domain =" in sql and "tasks.category =" in sql
    assert "tasks.contributor_id =" in sql
    assert "ORDER BY tasks.created_at DESC, tasks.task_id DESC" in sql
    params = query.compile().params
    assert DATASET in params.values() and "visible-user" in params.values()
    assert "code" in params.values() and "fix" in params.values()
    assert "superseded_by_task_id IS NULL" not in sql
    assert query._limit_clause.value == page.limit == 3
    assert query._offset_clause.value == page.offset == 8
    matching.assert_awaited_once()
    deps.counts.assert_awaited_once_with(deps.session, VIEWER, deps.rows)


@pytest.mark.anyio
async def test_private_task_search_requires_every_literal_pinned_word(
    page_dependencies, monkeypatch
):
    """Count and page match every literal piece on the same non-benchmark task."""
    deps = page_dependencies
    hits = [UUID(int=9)]
    matching = AsyncMock(return_value=hits)
    monkeypatch.setattr(tasks, "matching_task_ids", matching)
    await tasks.list_tasks(
        VIEWER, deps.session, SimpleNamespace(max_page_size=500), q="ΑΣ\x00İ a%_/\\ ΑΣ"
    )

    matching.assert_awaited_once_with(
        tasks.CatalogQuery(("ας", "i\u0307", "a%_/\\"), tasks.SearchScope.TASK_LIST)
    )
    for call in (deps.session.scalar, deps.session.scalars):
        statement = call.await_args.args[0]
        assert statement.compile().params["text_task_ids"] == hits
        private = sa.and_(
            Task.visibility != tasks.TaskVisibility.BENCHMARK,
            Task.search_text.contains("ας", escape="/"),
            Task.search_text.contains("i\u0307", escape="/"),
            Task.search_text.contains("a/%/_//\\", escape="/"),
        )
        assert any(
            node.compare(private) for node in visitors.iterate(statement.whereclause)
        )
    assert "tasks.search_text" not in str(statement).partition("FROM")[0]


@pytest.mark.anyio
async def test_separator_only_task_search_skips_the_index(
    page_dependencies, monkeypatch
):
    """Separators leave both queries unfiltered by text."""
    matching = AsyncMock()
    monkeypatch.setattr(tasks, "matching_task_ids", matching)
    session = page_dependencies.session
    await tasks.list_tasks(
        VIEWER, session, SimpleNamespace(max_page_size=500), q="\x00 \x85"
    )

    matching.assert_not_awaited()
    for call in (session.scalar, session.scalars):
        assert "search_text" not in str(call.await_args.args[0].whereclause)


@pytest.mark.anyio
@pytest.mark.parametrize("dataset_id", [None, DATASET])
async def test_default_page_reads_no_counts(page_dependencies, dataset_id):
    """Both existing list scopes leave the optional field empty without a count read."""
    deps = page_dependencies
    page = await tasks.list_tasks(
        VIEWER,
        deps.session,
        SimpleNamespace(max_page_size=500),
        dataset_id=dataset_id,
    )

    assert [item.member_counts for item in page.items] == [None, None, None]
    deps.counts.assert_not_awaited()
    deps.serialize.assert_awaited_once()


@pytest.mark.anyio
async def test_count_opt_in_without_dataset_is_rejected_before_reads(page_dependencies):
    """An opt-in cannot turn an unscoped catalog search into a count batch."""
    deps = page_dependencies
    with pytest.raises(HTTPException) as error:
        await tasks.list_tasks(
            VIEWER,
            deps.session,
            SimpleNamespace(max_page_size=500),
            include_member_counts=True,
        )

    assert error.value.status_code == 422
    assert error.value.detail == "include_member_counts requires dataset_id"
    deps.session.scalar.assert_not_awaited()
    deps.session.scalars.assert_not_awaited()
    deps.serialize.assert_not_awaited()
    deps.counts.assert_not_awaited()


@pytest.mark.anyio
async def test_empty_dataset_page_reads_no_counts(page_dependencies):
    """An empty authorized page needs no count query or membership reread."""
    deps = page_dependencies
    deps.session.scalars.return_value = iter([])
    deps.serialize.return_value = []
    page = await tasks.list_tasks(
        VIEWER,
        deps.session,
        SimpleNamespace(max_page_size=500),
        dataset_id=DATASET,
        include_member_counts=True,
    )

    assert page.items == []
    deps.counts.assert_not_awaited()
    deps.serialize.assert_awaited_once_with(deps.session, [], principal=VIEWER)
    deps.session.execute.assert_not_awaited()
