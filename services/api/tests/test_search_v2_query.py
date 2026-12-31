"""Rank synthetic search pairs with local storage and simulated PostgreSQL rows."""

import sys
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
import tantivy
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task, TaskMetadataDocument
from ge_api.services.search_v2_build import store_search_v2_snapshot
from ge_api.services.search_v2_projection import (
    BenchmarkMembershipEdge,
    BenchmarkSearchDoc,
    SearchSurface,
    SearchV2Snapshot,
    VisibilityScope,
    parse_assigned_taxonomy,
    project_task_doc,
    task_ids_in_bands,
)
from ge_api.services.search_v2_query import (
    BenchmarkHit,
    InvalidSearchCursor,
    SearchV2Page,
    SearchV2Query,
    StaleSearchCursor,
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


def _metric(
    subject: SimpleNamespace | BenchmarkSearchDoc,
    band: str | None,
    seconds: float | None,
) -> SimpleNamespace:
    """Return a scored or timing-only row with the loader's selected columns."""
    if isinstance(subject, BenchmarkSearchDoc):
        row = SimpleNamespace(
            dataset_id=subject.dataset_id,
            scored_task_count=int(band is not None),
            total_task_count=1,
        )
    else:
        row = SimpleNamespace(task_id=subject.task_id, digest=subject.digest)
    mean = {"easy": 0.8, "medium": 0.5, "hard": 0.2}.get(band or "")
    row.source = "internal_ge"
    row.model_count = 2 if band else 0
    row.strongest_score = row.weakest_score = row.mean_score = mean
    row.difficulty_band = band
    row.typical_runtime_sec = seconds
    return row


def _sessions(
    parents: tuple[BenchmarkSearchDoc, ...],
    rows: list[SimpleNamespace],
    edges: list[tuple[int, int]],
    access: int = 3,
    medians: dict[int, float] | None = None,
    metrics: dict[str, list[SimpleNamespace]] | None = None,
    content: int = 7,
) -> MagicMock:
    """Supply live publication IDs, exact visible pins and authorized task records."""
    sessions = MagicMock()
    session = MagicMock(spec=AsyncSession)
    sessions.return_value.__aenter__.return_value = session
    current = {p.dataset_id for p in parents}
    memberships = {
        row.task_id: {UUID(int=p) for p, i in edges if rows[i].task_id == row.task_id}
        & current
        for row in rows
    }

    def scalars(statement: sa.Select[Any]) -> list[UUID]:
        """Supply the viewer's additional tasks or the current publications."""
        if "task_id" in statement.selected_columns:
            restricted = _uuid_arrays(statement)
            return [
                row.task_id
                for row in rows
                if row.visibility is TaskVisibility.PRIVATE
                and not row.is_community_member
                and (not restricted or row.task_id in restricted[0])
            ]
        return list(current.intersection(_uuid_arrays(statement)[0]))

    def execute(statement: sa.Select[Any] | sa.TextClause) -> MagicMock | None:
        """Restrict evidence and runtime rows to the requested IDs."""
        if isinstance(statement, sa.TextClause):
            return None
        result = MagicMock()
        columns = statement.selected_columns
        if "visible_count" in columns:
            result.tuples.return_value.all.return_value = [
                (parent, sum(parent in pins for pins in memberships.values()))
                for parent in _uuid_arrays(statement)[0]
            ]
        elif "typical_runtime_sec" in columns:
            audience = statement.compile().params["audience_1"]
            ids = _uuid_arrays(statement)[0]
            key = "dataset_id" if "dataset_id" in columns else "task_id"
            result.all.return_value = [
                row
                for row in (metrics or {}).get(audience, [])
                if getattr(row, key, None) in ids
            ]
        elif list(columns.keys()) == ["task_id"]:
            params = statement.compile().params
            bands = next(value for value in params.values() if isinstance(value, list))
            visible = {(row.task_id, row.digest) for row in rows}
            result.scalars.return_value = [
                row.task_id
                for row in (metrics or {}).get(params["audience_1"], [])
                if hasattr(row, "task_id")
                and (row.task_id, row.digest) in visible
                and row.difficulty_band is not None
                and row.difficulty_band.strip(params["btrim_1"]) in bands
            ]
        elif "benchmark_name" in columns:
            ids = _uuid_arrays(statement)[0]
            scope = {
                v for v in statement.compile().params.values() if isinstance(v, UUID)
            }
            labels = []
            for row in rows:
                if row.task_id not in ids:
                    continue
                eligible: list[BenchmarkSearchDoc | None] = [
                    parent
                    for parent in sorted(parents, key=lambda p: p.dataset_id)
                    if parent.dataset_id
                    in memberships[row.task_id] & (scope or current)
                ]
                for parent in eligible or [None]:
                    labels.append(
                        SimpleNamespace(
                            task_id=row.task_id,
                            task_digest=row.digest,
                            name=row.name,
                            title=row.title,
                            dataset_id=parent.dataset_id if parent else None,
                            benchmark_name=parent.name if parent else None,
                        )
                    )
            result.all.return_value = labels
        elif "task_id" in columns and "digest" in columns:
            ids = _uuid_arrays(statement)[0]
            scope = {
                v for v in statement.compile().params.values() if isinstance(v, UUID)
            }
            records = []
            for row in rows:
                if row.task_id not in ids:
                    continue
                if "dataset_ids" in columns:
                    pins = memberships[row.task_id] & (scope or current)
                    if pins:
                        records.append(
                            SimpleNamespace(**vars(row), dataset_ids=list(pins))
                        )
                elif row.superseded_by_task_id is None or not any(
                    isinstance(clause, sa.ColumnElement)
                    and clause.compare(Task.superseded_by_task_id.is_(None))
                    for clause in sa.sql.visitors.iterate(statement.whereclause)
                ):
                    records.append(row)
            names = columns.keys()
            result.all.return_value = [
                SimpleNamespace(**{name: getattr(row, name) for name in names})
                for row in records
            ]
        elif "start" in columns:
            ids = _uuid_arrays(statement)[0]
            result.tuples.return_value = [
                (
                    UUID(int=i),
                    "studio",
                    f"sample-{i}",
                    2,
                    seconds,
                    seconds,
                    0,
                    None,
                    None,
                )
                for i, seconds in (medians or {}).items()
                if UUID(int=i) in ids
            ]
        else:
            result.one.return_value = (content, access)
        return result

    session.scalars.side_effect = scalars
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
async def test_read_snapshot_skips_writer_commit_hooks(
    tmp_path: Path, surface: SearchSurface, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing a read-only page must not invoke score projection or other writers."""
    rows = [_row(10, "mail")]
    parents = (_parent(1, "tools"),)
    edges = [(1, 0)]
    session = AsyncSession()
    commits = []
    fake = _sessions(parents, rows, edges).return_value.__aenter__.return_value

    @sa.event.listens_for(session.sync_session, "before_commit")
    def record_commit(_: Any) -> None:
        """Observe the real transaction event even with SQL execution mocked."""
        commits.append(True)

    async def execute(statement: Any) -> Any:
        """Start the implicit transaction normally opened by the first SQL call."""
        if not session.in_transaction():
            await session.begin()
        return await fake.execute(statement)

    monkeypatch.setattr(session, "execute", execute)
    monkeypatch.setattr(session, "scalars", fake.scalars)
    async with _pair(tmp_path, parents, rows, edges) as holder:
        page = await query_search_v2(
            holder,
            MagicMock(return_value=session),
            SearchV2Query(surface, q="mail"),
            principal=None,
            limit=1,
            signing_key=b"synthetic",
        )
    assert page.total == 1
    assert not session.in_transaction()
    assert commits == []


def _assert_no_full_documents(sessions: MagicMock) -> None:
    """A live projection may read search fields without returning whole documents."""
    session = sessions.return_value.__aenter__.return_value
    for call in session.execute.await_args_list:
        if isinstance(statement := call.args[0], sa.Select):
            assert not any(
                column.shares_lineage(TaskMetadataDocument.document.expression)
                for column in statement.selected_columns
            )


async def test_band_query_filters_before_transferring_ids() -> None:
    """PostgreSQL should send IDs for the requested bands after Python-style strip."""
    session = MagicMock(spec=AsyncSession)
    session.execute.return_value = MagicMock()
    await task_ids_in_bands(session, None, ("hard", "medium", "", "bad\x00band"))
    statement = session.execute.await_args.args[0]
    compiled = statement.compile()
    sql = str(compiled)
    assert "btrim(task_search_metrics.difficulty_band," in sql
    assert "= ANY (" in sql
    assert "tasks.digest = task_search_metrics.digest" in sql
    assert list(statement.selected_columns.keys()) == ["task_id"]
    assert ["hard", "medium"] in compiled.params.values()
    assert set(compiled.params["btrim_1"]) == {
        chr(i) for i in range(sys.maxunicode + 1) if chr(i).isspace()
    }


@pytest.mark.parametrize(
    ("surface", "scope"),
    [
        (SearchSurface.TASK, None),
        (SearchSurface.BENCHMARK, None),
        (SearchSurface.TASK, UUID(int=1)),
    ],
)
@pytest.mark.parametrize("bands", [(), ("hard",)])
async def test_candidate_discovery_scope(
    tmp_path: Path, surface: SearchSurface, scope: UUID | None, bands: tuple[str, ...]
) -> None:
    """Constrain both ID reads before PostgreSQL transfers candidates to Python."""
    parents = (_parent(1, "tools"),)
    rows = [_row(10, "mail")]
    edges = [(1, 0)]
    sessions = _sessions(
        parents, rows, edges, metrics={"signed_in": [_metric(rows[0], "hard", 7)]}
    )
    async with _pair(tmp_path, parents, rows, edges) as holder:
        page = await query_search_v2(
            holder,
            sessions,
            SearchV2Query(surface, dataset_id=scope, empirical_difficulty=bands),
            principal=Principal(user_id="viewer", role=Role.CONTRIBUTOR),
            limit=1,
            signing_key=b"synthetic",
        )
    assert page.total == 1
    session = sessions.return_value.__aenter__.return_value
    discovery = [
        call.args[0]
        for call in session.execute.await_args_list + session.scalars.await_args_list
        if isinstance(call.args[0], sa.Select)
        and list(call.args[0].selected_columns.keys()) == ["task_id"]
    ]
    assert len(discovery) == (2 if bands else 1)
    for statement in discovery:
        compiled = statement.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        if surface is SearchSurface.TASK and scope is None:
            assert "tasks.superseded_by_task_id IS NULL" in sql
            assert "canonical_dataset_tasks" not in sql
            continue
        assert "tasks.superseded_by_task_id IS NULL" not in sql
        assert "tasks.task_id = canonical_dataset_tasks.task_id" in sql
        assert "tasks.digest = canonical_dataset_tasks.task_digest" in sql
        assert (
            "canonical_dataset_tasks.dataset_id IN "
            "(SELECT DISTINCT ON (canonical_dataset_publications.name)" in sql
        )
        if scope is not None:
            assert "canonical_dataset_tasks.dataset_id = " in sql
            assert scope in compiled.params.values()


@pytest.mark.parametrize("surface", list(SearchSurface))
async def test_narrow_live_bands_before_document_reads(
    tmp_path: Path, surface: SearchSurface, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A viewer's live bands narrow even an empty query before decoding shared hits."""
    parents = (_parent(1, "tools"),)
    shared = [_row(10, "one"), _row(11, "two"), _row(12, "three")]
    private = _row(13, "draft", visibility=TaskVisibility.PRIVATE)
    edges = [(1, 0), (1, 1), (1, 2)]
    hard = _metric(shared[0], "hard", None)
    hard.difficulty_band = " hard\t"
    metrics = {
        "signed_in": [
            hard,
            _metric(shared[1], "easy", 5),
            _metric(private, "medium", 8),
        ],
        "public": [_metric(shared[2], "hard", 3)],
    }
    sessions = _sessions(
        parents, [*shared, private], edges, metrics=metrics, medians={10: 10}
    )
    extracted = []
    original = tantivy.Searcher.doc

    def observe(
        searcher: tantivy.Searcher, address: tantivy.DocAddress
    ) -> tantivy.Document:
        """Record actual task extraction, excluding benchmark documents."""
        doc = original(searcher, address)
        if task_id := doc.get_first("task_id"):
            extracted.append(UUID(task_id).int)
        return doc

    async with _pair(tmp_path, parents, shared, edges) as holder:
        monkeypatch.setattr(tantivy.Searcher, "doc", observe)
        page = await query_search_v2(
            holder,
            sessions,
            SearchV2Query(surface, empirical_difficulty=("medium", "hard")),
            principal=Principal(user_id="viewer", role=Role.CONTRIBUTOR),
            limit=1,
            signing_key=b"synthetic",
        )
    if surface is SearchSurface.TASK:
        assert page.total == 2 and page.next_cursor
        assert page.facets["runtime"] == {10: 1, 8: 1}
        assert _tasks(page)[0].task_id.int == 10
    else:
        assert page.total == 1 and page.facets["runtime"] == {10: 1}
        hit = page.items[0]
        assert isinstance(hit, BenchmarkHit)
        assert (hit.matching_task_count, hit.visible_member_count) == (1, 3)
    assert extracted == [10]
    _assert_no_full_documents(sessions)


@pytest.mark.parametrize("surface", list(SearchSurface))
async def test_use_current_index_for_shared_evidence(
    tmp_path: Path, surface: SearchSurface
) -> None:
    """A fresh pair supplies scoring fields and exact facets until invalidated."""
    parents = (_parent(1, "tools"),)
    rows = [
        _row(
            10,
            "Send_Mail",
            document={
                "judgment": {"software": ["PySlackBot"]},
                "mcp": {"servers": [{"name": "Mixed-Case"}]},
            },
        )
    ]
    edges = [(1, 0)]
    sessions = _sessions(parents, rows, edges)
    query = SearchV2Query(surface, q="slack")
    async with _pair(tmp_path, parents, rows, edges) as holder:
        page = await query_search_v2(
            holder, sessions, query, principal=None, limit=1, signing_key=b"synthetic"
        )
        assert page.total == 1 and page.facets["mcps"] == {"Mixed-Case": 1}
        if surface is SearchSurface.TASK:
            hit = _tasks(page)[0]
            assert (hit.title, hit.reason.fields) == ("Send_Mail", ("software",))
        rows[0].document = None
        stale = _sessions(parents, rows, edges, content=8)
        changed = await query_search_v2(
            holder,
            stale,
            query,
            principal=None,
            limit=1,
            signing_key=b"synthetic",
        )
        assert changed.total == 0
    session = sessions.return_value.__aenter__.return_value
    for call in session.execute.await_args_list:
        if isinstance(statement := call.args[0], sa.Select):
            assert "document" not in statement.selected_columns
            if "benchmark_name" not in statement.selected_columns:
                assert "title" not in statement.selected_columns
    _assert_no_full_documents(stale)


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
            "empirical_difficulty": {},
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
        with pytest.raises(StaleSearchCursor):
            await read(cursor, access=4)
        with pytest.raises(StaleSearchCursor):
            await read(cursor, request=replace(query, q="mail"))
        with pytest.raises(StaleSearchCursor):
            await read(
                cursor, principal=Principal(user_id="viewer", role=Role.CONTRIBUTOR)
            )
        with pytest.raises(InvalidSearchCursor) as error:
            await read(cursor + "!")
        assert not isinstance(error.value, StaleSearchCursor)
        rows.pop()
        with pytest.raises(StaleSearchCursor):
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


@pytest.mark.parametrize("surface", list(SearchSurface))
async def test_empirical_member_buckets(tmp_path: Path, surface: SearchSurface) -> None:
    """Count distinct hits and require declared and observed bands on one member."""
    parents = (_parent(1, "first"), _parent(2, "second"))
    rows = [
        _row(10, "mail", difficulty="easy"),
        _row(11, "mail", difficulty="hard"),
        _row(12, "mail", difficulty="easy"),
        _row(13, "mail", declared_agent_timeout_sec=20),
    ]
    edges = [(1, 0), (1, 1), (2, 2), (2, 3)]
    stale = _metric(rows[3], "easy", 20)
    stale.digest = f"sha256:{99:064x}"
    metrics = {
        "public": [
            _metric(rows[0], "hard", 20),
            _metric(rows[1], "hard", None),
            _metric(rows[2], None, 20),
            stale,
        ]
    }
    async with _pair(tmp_path, parents, rows, edges) as holder:

        async def read(**filters: Any) -> SearchV2Page:
            """Force pagination while matching against exact task versions."""
            return await query_search_v2(
                holder,
                _sessions(
                    parents, rows, edges, medians={10: 5, 11: 9}, metrics=metrics
                ),
                SearchV2Query(surface, q="mail", **filters),
                principal=None,
                limit=1,
                signing_key=b"synthetic",
            )

        page = await read()
        count = 1 if surface is SearchSurface.BENCHMARK else 2
        assert page.facets.get("empirical_difficulty") == {"hard": count}
        assert page.facets["runtime"] == {20: 2, 9: 1}
        assert (await read(empirical_difficulty=("hard",))).total == count
        assert (await read(empirical_difficulty=("easy",))).total == 0
        assert (await read(min_runtime_sec=20, max_runtime_sec=20)).total == 2
        assert (await read(min_runtime_sec=9, max_runtime_sec=9)).total == 1
        assert (await read(max_runtime_sec=5)).total == 0
        joint = await read(difficulty=("easy",), empirical_difficulty=("hard",))
        assert joint.total == 1
        assert joint.facets["runtime"] == {20: 1}
        hit = joint.items[0]
        if isinstance(hit, BenchmarkHit):
            assert hit.matching_task_count == 1
            assert hit.empirical_metrics is None
        else:
            assert hit.task_id.int == 10
            assert hit.runtime and hit.runtime.median_seconds == 5
            assert (
                hit.empirical_metrics
                and hit.empirical_metrics.typical_runtime_sec == 20
            )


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


async def test_only_candidates_load_with_live_parent_totals(tmp_path: Path) -> None:
    """Unmatched pins affect live totals without travelling through the collector."""
    parents = (_parent(1, "mail"), _parent(2, "tools"), _parent(3, "other"))
    rows = [
        _row(10, "mail", app_slugs=["inbox"]),
        _row(11, "calendar"),
        _row(12, "maps"),
        _row(13, "news"),
    ]
    edges = [(1, 1), (2, 0), (2, 0), (2, 2), (3, 3)]
    sessions = _sessions(parents, rows, edges)
    async with _pair(tmp_path, parents, rows, edges) as holder:
        page = await query_search_v2(
            holder,
            sessions,
            SearchV2Query(SearchSurface.BENCHMARK, q="mail"),
            principal=None,
            limit=5,
            signing_key=b"synthetic",
        )
    assert [
        (hit.dataset_id.int, hit.matching_task_count, hit.visible_member_count)
        for hit in page.items
        if isinstance(hit, BenchmarkHit)
    ] == [(1, 0, 1), (2, 1, 2)]
    assert page.facets["apps"] == {"inbox": 1}
    session = sessions.return_value.__aenter__.return_value
    for call in session.scalars.await_args_list:
        assert _uuid_arrays(call.args[0]) == [[UUID(int=1)]]
    for call in session.execute.await_args_list:
        statement = call.args[0]
        if isinstance(statement, sa.Select):
            if "start" in statement.selected_columns:
                assert ["audience:public"] in statement.compile().params.values()
            if "dataset_ids" in statement.selected_columns:
                # The pin join already restricts the outer task scan.
                assert not any(
                    isinstance(node, sa.BindParameter) and node.value == [UUID(int=10)]
                    for node in sa.sql.visitors.iterate(statement.whereclause)
                )
            assert "task_digest" not in statement.selected_columns
            for ids in _uuid_arrays(statement):
                assert set(ids) <= {UUID(int=i) for i in (1, 2, 10)}


def _uuid_arrays(statement: sa.Select[Any]) -> list[list[UUID]]:
    """Extract the UUID lists bound by the real collector."""
    return [
        value
        for value in statement.compile().params.values()
        if isinstance(value, list) and value and isinstance(value[0], UUID)
    ]


async def test_batches_share_scores_and_viewer_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A private hit in another batch still contributes to IDF and runtime facets."""
    monkeypatch.setattr("ge_api.services.search_v2_query.QUERY_TASK_BATCH_SIZE", 1)
    rows = [
        _row(10, "mail"),
        _row(11, "post", summary="mail", visibility=TaskVisibility.PRIVATE),
    ]
    sessions = _sessions((), rows, [], medians={10: 3, 11: 7})
    async with _pair(tmp_path, (), rows[:1], []) as holder:
        page = await query_search_v2(
            holder,
            sessions,
            SearchV2Query(SearchSurface.TASK, q="mail"),
            principal=Principal(user_id="a", role=Role.CONTRIBUTOR),
            limit=1,
            signing_key=b"synthetic",
        )
    assert page.total == 2 and page.next_cursor
    assert page.facets["runtime"] == {3: 1, 7: 1}
    assert _tasks(page)[0].score == pytest.approx(5.54517744448)
    session = sessions.return_value.__aenter__.return_value
    for call in session.execute.await_args_list:
        if isinstance(statement := call.args[0], sa.Select):
            if "start" in statement.selected_columns:
                assert ["audience:public", "audience:signed_in", "bench:open"] in (
                    statement.compile().params.values()
                )
            assert all(len(ids) == 1 for ids in _uuid_arrays(statement))
