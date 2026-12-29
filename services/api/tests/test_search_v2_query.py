"""Rank synthetic search pairs with local storage and simulated PostgreSQL rows."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.search_v2_build import store_search_v2_snapshot
from ge_api.services.search_v2_projection import (
    BenchmarkMembershipEdge,
    BenchmarkSearchDoc,
    SearchSurface,
    SearchV2Snapshot,
    VisibilityScope,
    parse_assigned_taxonomy,
    project_task_doc,
)
from ge_api.services.search_v2_query import (
    BenchmarkHit,
    InvalidSearchCursor,
    SearchV2Page,
    SearchV2Query,
    TaskHit,
    query_search_v2,
)
from ge_api.services.search_v2_reader import SearchV2Holder
from ge_api.services.search_v2_revisions import SearchV2Revisions
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


def _parent(i: int, name: str, description: str = "") -> BenchmarkSearchDoc:
    """Build a canonical publication with a recognizable basename."""
    return BenchmarkSearchDoc(
        dataset_id=UUID(int=i),
        name=f"studio/{name}",
        organization="studio",
        basename=name,
        title=name,
        description=description,
        source_published_at=None,
        source_published_at_kind=None,
        source_published_at_source=None,
        signed_in_scored_run_count=1000 if i == 1 else 0,
        visibility_scope=VisibilityScope.PUBLIC_BENCHMARK,
    )


def _row(i: int, title: str, **changes: object) -> SimpleNamespace:
    """Build a task_snapshot_query row for the viewer."""
    row = SimpleNamespace(
        task_id=UUID(int=i),
        digest=f"sha256:{i:064x}",
        org="studio",
        name=f"sample-{i}",
        title=title,
        summary=None,
        domain=None,
        category=None,
        difficulty=None,
        tags=[],
        app_slugs=[],
        declared_agent_timeout_sec=None,
        declared_mcp_servers=None,
        visibility=TaskVisibility.BENCHMARK,
        state=ReviewState.ACCEPTED,
        superseded_by_task_id=None,
        document=None,
        assigned=None,
        is_community_member=False,
        is_returned_fork=False,
    )
    vars(row).update(changes)
    return row


@asynccontextmanager
async def _pair(
    root: Path,
    parents: tuple[BenchmarkSearchDoc, ...],
    rows: list[SimpleNamespace],
    edges: list[tuple[int, int]],
) -> AsyncIterator[SearchV2Holder]:
    """Publish real indexes with membership pins supplied by task position."""
    storage = LocalFileStorage(root / "cas")
    tasks = tuple(
        project_task_doc(
            row,
            metadata_document=row.document,
            assigned_taxonomy=parse_assigned_taxonomy(row.assigned),
        )
        for row in rows
    )
    pins = tuple(
        BenchmarkMembershipEdge(UUID(int=parent), *tasks[index].key, ordinal)
        for ordinal, (parent, index) in enumerate(edges)
    )
    _, digest = await store_search_v2_snapshot(
        SearchV2Snapshot(parents, tasks, pins),
        SearchV2Revisions(7, 3),
        storage,
        root / "build",
    )
    holder = SearchV2Holder(storage, root / "read")
    try:
        await holder.load(digest)
        yield holder
    finally:
        await holder.close()


def _sessions(
    parents: tuple[BenchmarkSearchDoc, ...],
    rows: list[SimpleNamespace],
    edges: list[tuple[int, int]],
    access: int = 3,
    medians: dict[int, float] | None = None,
) -> MagicMock:
    """Supply live publication IDs, exact visible pins and authorized task records."""
    sessions = MagicMock()
    session = MagicMock(spec=AsyncSession)
    sessions.return_value.__aenter__.return_value = session
    session.scalars.return_value = [p.dataset_id for p in parents]
    revision = MagicMock()
    revision.one.return_value = (7, access)
    pins = MagicMock()
    pins.all.return_value = [
        SimpleNamespace(
            dataset_id=UUID(int=parent),
            task_id=rows[index].task_id,
            task_digest=rows[index].digest,
            ordinal=i,
        )
        for i, (parent, index) in enumerate(edges)
    ]
    tasks = MagicMock()
    tasks.all.return_value = rows
    runtime = MagicMock()
    runtime.tuples.return_value = [
        (UUID(int=i), "studio", f"sample-{i}", 2, seconds, seconds, 0, None, None)
        for i, seconds in (medians or {}).items()
    ]

    def execute(statement: sa.Select[Any] | sa.TextClause) -> MagicMock | None:
        """Resolve each result independently of which optional reads ran."""
        if isinstance(statement, sa.TextClause):
            return None
        columns = statement.selected_columns
        if "task_digest" in columns:
            return pins
        if "document" in columns:
            return tasks
        if "start" in columns:
            return runtime
        return revision

    session.execute.side_effect = execute
    return sessions


async def test_title_tiers_precede_members_without_combining_tasks(
    tmp_path: Path,
) -> None:
    """A popular publication cannot source its two words from different tasks."""
    parents = (
        _parent(1, "split"),
        _parent(2, "tools"),
        _parent(3, "office", "terminal bench"),
        _parent(4, "bench for terminal"),
        _parent(5, "terminal-bench-v2"),
        _parent(6, "terminal_bench"),
    )
    rows = [_row(11, "terminal"), _row(12, "bench"), _row(13, "terminal bench")]
    edges = [(1, 0), (1, 1), (2, 2)]
    async with _pair(tmp_path, parents, rows, edges) as holder:
        page = await query_search_v2(
            holder,
            _sessions(parents, rows, edges),
            SearchV2Query(SearchSurface.BENCHMARK, q="TERMINAL bench"),
            principal=None,
            limit=10,
            signing_key=b"synthetic",
        )
    hits = [hit for hit in page.items if isinstance(hit, BenchmarkHit)]
    assert [hit.dataset_id.int for hit in hits] == [6, 5, 4, 3, 2]
    assert [hit.matching_task_count for hit in hits] == [0, 0, 0, 0, 1]
    assert page.total == 5
    assert [hit.reason.kind for hit in hits] == [
        "exact",
        "prefix",
        "coverage",
        "direct",
        "member",
    ]


def _tasks(page: SearchV2Page) -> list[TaskHit]:
    """Select the task rows for task-specific assertions."""
    return [hit for hit in page.items if isinstance(hit, TaskHit)]


@pytest.mark.parametrize("surface", list(SearchSurface))
async def test_buckets_equal_new_axis_totals(
    tmp_path: Path, surface: SearchSurface
) -> None:
    """Counting edges or joining an app to another task's MCP inflates buckets."""
    parents = (_parent(1, "slack"), _parent(2, "tools"), _parent(3, "slack news"))
    mcp = {"mcp": {"servers": [{"name": "slack"}]}}
    rows = [
        _row(10, "send", app_slugs=["slack"], declared_mcp_servers=3),
        _row(11, "read", document=mcp),
        _row(
            12,
            "post",
            app_slugs=["slack"],
            document=mcp,
            difficulty="easy",
            domain="legacy",
            assigned=["domain:finance_accounting"],
            category="Tool & API Use",
        ),
        _row(
            13,
            "notify",
            document={"judgment": {"software": ["pySlackBot"]}},
            declared_agent_timeout_sec=10,
        ),
        _row(14, "unrelated", app_slugs=["other"]),
    ]
    edges = [(1, 0), (1, 1), (2, 2), (2, 2), (2, 3), (2, 4)]
    async with _pair(tmp_path, parents, rows, edges) as holder:

        async def read(request: SearchV2Query) -> SearchV2Page:
            """Request one result so every count must precede pagination."""
            return await query_search_v2(
                holder,
                _sessions(
                    parents,
                    rows,
                    edges,
                    medians={12: 10},
                ),
                request,
                principal=None,
                limit=1,
                signing_key=b"synthetic",
            )

        query = SearchV2Query(surface, q="slack")
        page = await read(query)
        assert page.total == (3 if surface is SearchSurface.BENCHMARK else 4)
        assert len(page.items) == 1
        assert page.facets == {
            "apps": {"slack": 2},
            "mcps": {"slack": 2},
            "domains": {"finance_accounting": 1},
            "capabilities": {"tool_api_use": 1},
            "difficulty": {"easy": 1},
            "runtime": {10.0: 1},
        }
        for axis, buckets in page.facets.items():
            for value, count in buckets.items():
                filters: dict[str, Any] = (
                    {"min_runtime_sec": float(value), "max_runtime_sec": float(value)}
                    if axis == "runtime"
                    else {axis: (str(value),)}
                )
                selected = replace(query, **filters)
                assert (await read(selected)).total == count
        app = replace(query, apps=("slack", "other"))
        assert (await read(app)).facets["mcps"] == {"slack": 1}
        joint = replace(app, mcps=("slack",))
        assert (await read(joint)).total == 1
        assert (await read(replace(joint, max_runtime_sec=9.99))).total == 0
        assert (await read(replace(joint, min_runtime_sec=10.01))).total == 0
        if surface is SearchSurface.BENCHMARK:
            hit = (await read(joint)).items[0]
            assert isinstance(hit, BenchmarkHit)
            assert (
                hit.dataset_id.int,
                hit.matching_task_count,
                hit.visible_member_count,
            ) == (2, 1, 3)
            scoped = replace(
                joint, surface=SearchSurface.TASK, dataset_id=hit.dataset_id
            )
            assert [h.task_id.int for h in _tasks(await read(scoped))] == [12]


async def test_pinned_version_and_active_taxonomy(tmp_path: Path) -> None:
    """The pinned version remains searchable without inheriting a legacy domain."""
    parents = (_parent(1, "studio"),)
    rows = [
        _row(
            10,
            "first",
            assigned=["domain:finance_accounting"],
            domain="other",
            superseded_by_task_id=UUID(int=11),
        ),
        _row(11, "second", domain="finance_accounting"),
    ]
    async with _pair(tmp_path, parents, rows, [(1, 0)]) as holder:
        query = SearchV2Query(SearchSurface.TASK, q="finance")

        async def read(request: SearchV2Query) -> list[int]:
            """Read actual identities for global and scoped searches."""
            page = await query_search_v2(
                holder,
                _sessions(parents, rows, [(1, 0)]),
                request,
                principal=None,
                limit=5,
                signing_key=b"synthetic",
            )
            return [h.task_id.int for h in _tasks(page)]

        assert await read(query) == [11]
        pinned = replace(query, dataset_id=UUID(int=1))
        assert await read(pinned) == [10]
        assert await read(replace(pinned, domains=("other",))) == []
        assert await read(replace(pinned, dataset_id=UUID(int=2))) == []


async def test_phrase_order_and_cursor_binding(tmp_path: Path) -> None:
    """A phrase beats reversed words and tied scores continue on stable IDs."""
    rows = [_row(4, "box mail"), _row(3, "box mail"), _row(5, "mail box")]
    async with _pair(tmp_path, (), rows, []) as holder:
        query = SearchV2Query(SearchSurface.TASK, q="mail box")

        async def read(
            cursor: str | None = None,
            request: SearchV2Query = query,
            access: int = 3,
            principal: Principal | None = None,
        ) -> SearchV2Page:
            """Read a fresh request against the same immutable pair."""
            return await query_search_v2(
                holder,
                _sessions((), rows, [], access),
                request,
                principal=principal,
                limit=2,
                signing_key=b"synthetic",
                cursor=cursor,
            )

        page = await read()
        assert [h.task_id.int for h in _tasks(page)] == [5, 3]
        cursor = page.next_cursor
        assert cursor
        last = await read(cursor)
        assert [h.task_id.int for h in _tasks(last)] == [4]
        assert last.total == 3 and last.next_cursor is None
        with pytest.raises(InvalidSearchCursor):
            await read(cursor, access=4)
        with pytest.raises(InvalidSearchCursor):
            await read(cursor, request=replace(query, q="mail"))
        with pytest.raises(InvalidSearchCursor):
            await read(
                cursor, principal=Principal(user_id="viewer", role=Role.CONTRIBUTOR)
            )
        with pytest.raises(InvalidSearchCursor):
            await read(cursor + "!")
        rows.pop()
        with pytest.raises(InvalidSearchCursor):
            await read(cursor)


async def test_revocation_removes_evidence_and_share_denominator(
    tmp_path: Path,
) -> None:
    """A revoked match cannot keep a parent ahead through its score or fraction."""
    parents = (_parent(1, "near"), _parent(2, "far"))
    rows = [
        _row(11, "mail", app_slugs=["gone"]),
        _row(12, "mail"),
        _row(13, "other"),
        _row(14, "mail"),
        _row(15, "other"),
    ]
    edges = [(1, 0), (1, 1), (1, 2), (2, 3), (2, 4)]
    async with _pair(tmp_path, parents, rows, edges) as holder:
        request = SearchV2Query(SearchSurface.BENCHMARK, q="mail")
        first = await query_search_v2(
            holder,
            _sessions(parents, rows, edges),
            request,
            principal=None,
            limit=1,
            signing_key=b"synthetic",
        )
        hit = first.items[0] if first.items else None
        assert isinstance(hit, BenchmarkHit)
        assert (
            hit.dataset_id.int,
            hit.matching_task_count,
            hit.visible_member_count,
        ) == (1, 2, 3)
        assert first.facets["apps"] == {"gone": 1}
        visible = [rows[2], rows[3], rows[4]]
        live_edges = [(1, 0), (2, 1), (2, 2)]
        after = await query_search_v2(
            holder,
            _sessions(parents, visible, live_edges, 4),
            request,
            principal=None,
            limit=5,
            signing_key=b"synthetic",
        )
        assert after.total == 1 and not after.facets["apps"]
        assert (
            isinstance(after.items[0], BenchmarkHit)
            and after.items[0].dataset_id.int == 2
        )
        partial = await query_search_v2(
            holder,
            _sessions(parents, rows[1:], [(1, 0), (1, 1), (2, 2), (2, 3)], 4),
            request,
            principal=None,
            limit=5,
            signing_key=b"synthetic",
        )
        assert [
            (h.dataset_id.int, h.matching_task_count, h.visible_member_count)
            for h in partial.items
            if isinstance(h, BenchmarkHit)
        ] == [(1, 1, 2), (2, 1, 2)]
        assert not partial.facets["apps"]


@pytest.mark.parametrize("hidden", [False, True])
async def test_hidden_terms_do_not_change_authorized_scores(
    tmp_path: Path, hidden: bool
) -> None:
    """A hidden title cannot change the two visible records' BM25 statistics."""
    visible = [_row(10, "mail"), _row(11, "post", summary="mail")]
    rows = [*visible, _row(12, "mail mail mail")] if hidden else visible
    async with _pair(tmp_path, (), rows, []) as holder:
        page = await query_search_v2(
            holder,
            _sessions((), visible, []),
            SearchV2Query(SearchSurface.TASK, q="mail"),
            principal=None,
            limit=5,
            signing_key=b"synthetic",
        )
    hits = _tasks(page)
    assert [hit.task_id.int for hit in hits] == [10, 11]
    # Both terms have IDF ln(2). The title has average length, the summary twice it.
    assert [hit.score for hit in hits] == pytest.approx([5.54517744448, 0.49191090233])
    assert [hit.reason.fields for hit in hits] == [("title",), ("summary",)]


async def test_viewer_only_tasks_and_empty_text_filters(tmp_path: Path) -> None:
    """A read grant can add a task but cannot grant it canonical membership."""
    parents = (_parent(1, "tools"),)
    shared = _row(20, "prepare", app_slugs=["calendar"])
    community = _row(
        21,
        "team",
        visibility=TaskVisibility.PRIVATE,
        is_community_member=True,
        app_slugs=["mail"],
    )
    private = _row(22, "draft", visibility=TaskVisibility.PRIVATE, app_slugs=["mail"])
    viewer = Principal(user_id="a", role=Role.CONTRIBUTOR)
    async with _pair(tmp_path, parents, [shared, community], [(1, 0)]) as holder:

        async def read(
            query: SearchV2Query, rows: list[SimpleNamespace]
        ) -> SearchV2Page:
            """Read an authorized set without publishing private text to the pair."""
            return await query_search_v2(
                holder,
                _sessions(parents, rows, [(1, 0)], medians={22: 4}),
                query,
                principal=viewer,
                limit=10,
                signing_key=b"synthetic",
            )

        query = SearchV2Query(SearchSurface.TASK, apps=("mail", "calendar"))
        rows = [shared, community, private]
        page = await read(query, rows)
        assert [hit.task_id.int for hit in _tasks(page)] == [20, 21, 22]
        assert page.facets["apps"] == {"mail": 2, "calendar": 1}
        assert [hit.task_id.int for hit in _tasks(await read(query, rows[:2]))] == [
            20,
            21,
        ]
        assert (
            await read(
                replace(query, surface=SearchSurface.BENCHMARK, apps=("mail",)), rows
            )
        ).total == 0
        measured = _tasks(await read(replace(query, min_runtime_sec=0), rows))
        assert [hit.task_id.int for hit in measured] == [22]
        runtime = measured[0].runtime
        assert runtime and (
            runtime.median_seconds,
            runtime.timing,
            runtime.lineage,
        ) == (4, "agent", "studio/sample-22")
        assert (
            await read(replace(query, q="draft", apps=("calendar",)), rows)
        ).total == 0


async def test_direct_score_then_share_then_best_member(tmp_path: Path) -> None:
    """Prefer direct strength, then share over raw hits, then best score and ID."""
    parents = (
        _parent(1, "office", "mail in a much longer description"),
        _parent(2, "archive", "mail"),
        _parent(3, "mixed"),
        _parent(4, "summary"),
        _parent(5, "first"),
        _parent(6, "second"),
        _parent(7, "mail"),
    )
    rows = [
        _row(31, "mail"),
        _row(32, "mail"),
        _row(33, "send", summary="mail"),
        _row(34, "other"),
    ]
    edges = [(1, 0), (3, 0), (3, 1), (3, 3), (4, 2), (5, 1), (6, 0)]
    async with _pair(tmp_path, parents, rows, edges) as holder:
        page = await query_search_v2(
            holder,
            _sessions(parents[:-1], rows, edges),
            SearchV2Query(SearchSurface.BENCHMARK, q="mail"),
            principal=None,
            limit=10,
            signing_key=b"synthetic",
        )
    assert [
        hit.dataset_id.int for hit in page.items if isinstance(hit, BenchmarkHit)
    ] == [2, 1, 5, 6, 4, 3]
