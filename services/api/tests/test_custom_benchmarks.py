"""Unit tests of the custom benchmark service's decisions, on a fake session."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import (
    ADMIN,
    CAPABILITY,
    DOMAINS,
    EARLIER,
    LATER,
    OWNER,
    Session,
    benchmark,
    task,
)
from custom_benchmarks_unit_support import member_locks as member_locks
from custom_benchmarks_unit_support import notices as notices
from sqlalchemy.exc import IntegrityError

import ge_api.services.custom_benchmarks as cb
from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, Task
from ge_api.schemas import RunAdmission, RunReadinessRead
from ge_api.services import (
    analyze_stats,
    campaign_cells,
    campaigns,
    comparison_verdicts,
    human_review_access,
    score_projection,
)
from ge_api.services.analyze_rebuild import LISTING
from ge_api.services.custom_benchmarks import (
    PUBLISHED_LOCKED,
    BenchmarkFields,
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
    CustomBenchmarkNotFound,
    OwnedBenchmark,
)
from ge_core.models.common import DIGEST_PATTERN
from ge_core.ports.identity import Principal
from ge_core.task_taxonomy import BENCHMARK_TAXONOMY_REGISTRY

pytestmark = pytest.mark.usefixtures("member_locks")
FIELDS = BenchmarkFields(
    name="Ledger tasks",
    description="Reconciling books",
    domain_keys=(DOMAINS[0],),
    capability_keys=(CAPABILITY,),
    environment_keys=(),
    tags=(),
)


# Review findings shown invalid: the fake session never inserts, so no service test
# fails when a builder drifts from its table, and this test holds them to it (Tests 3).
# The digest check is built from this same DIGEST_PATTERN; the publication check is SQL
# that only a database could run (Tests 5), so the test restates it in Python.
@pytest.mark.parametrize(
    "row",
    [task("ledger"), benchmark(), benchmark(visibility="public")],
    ids=["task", "private benchmark", "public benchmark"],
)
def test_the_row_builders_fill_every_column_the_table_requires(
    row: Task | CustomBenchmark,
) -> None:
    """Each built row sets every required column and passes its table's checks: stored
    digest format, task version from 1, a benchmark public only once published."""
    columns = type(row).__table__.columns
    unset = [
        column.name
        for column in columns
        if not column.nullable
        and column.default is None
        and column.server_default is None
        and getattr(row, column.name) is None
    ]
    malformed = [
        column.name
        for column in columns
        if column.name.endswith("digest")
        and getattr(row, column.name) is not None
        and not re.fullmatch(DIGEST_PATTERN, getattr(row, column.name))
    ]

    assert unset == []
    assert malformed == []
    if isinstance(row, Task):
        assert row.version >= 1
    if isinstance(row, CustomBenchmark):
        assert (row.visibility == "public") == (row.published_at is not None)


@pytest.fixture
def marked(monkeypatch: pytest.MonkeyPatch) -> list[CustomBenchmark]:
    """The benchmarks whose boards a member write marked; the score queue and the
    campaign and comparison follow-ups around the mark find nothing to do."""
    boards: list[CustomBenchmark] = []

    async def mark(_session: object, held: CustomBenchmark, _changed: object) -> None:
        """Record the benchmark whose boards were marked."""
        boards.append(held)

    monkeypatch.setattr(analyze_stats, "mark_member_boards", mark)
    monkeypatch.setattr(
        score_projection, "project_before_locks", AsyncMock(return_value=(set(), set()))
    )
    monkeypatch.setattr(
        campaign_cells, "follow_queued_jobs", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(comparison_verdicts, "follow_comparisons", AsyncMock())
    return boards


@pytest.fixture
def rebuilds(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """The listing refreshes a change asks for."""
    asked = Mock()
    monkeypatch.setattr(cb, "request_rebuilds", asked)
    return asked


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"name": "   "}, "name is required"),
        ({"visibility": "public"}, "with Publish, not with this field"),
        ({"domain_keys": ("no-such-domain",)}, "unknown domain keys: no-such-domain"),
        ({"domain_keys": tuple(DOMAINS[:4])}, "at most 3 domain keys"),
        ({"domain_keys": (" ",)}, "a primary domain is required"),
    ],
)
def test_a_field_the_registry_refuses_is_named(
    change: dict[str, Any], message: str
) -> None:
    """A blank name, a public visibility, an unknown key, more domains than the
    registry allows, or no primary domain is refused with what was wrong."""
    with pytest.raises(CustomBenchmarkInvalid, match=message):
        cb.validate_fields(replace(FIELDS, **change))


# Review finding shown invalid: each case checks the outcome it must show, the owner's
# conflict message or the same IntegrityError object, and both branches run.
@pytest.mark.parametrize(
    ("constraint", "raised"),
    [
        ("uq_custom_benchmarks_owner_name_live", CustomBenchmarkConflict),
        ("fk_custom_benchmarks_owner_id_users", IntegrityError),
    ],
)
@pytest.mark.parametrize("write", ["create", "update"])
async def test_only_a_taken_live_name_becomes_a_name_conflict(
    constraint: str, raised: type[Exception], write: str
) -> None:
    """A create or an edit whose flush breaks the live-name key reads as the owner's
    name conflict; any other integrity error is re-raised unchanged."""
    error = IntegrityError(
        "INSERT", {}, Exception(f'violates unique constraint "{constraint}"')
    )
    held = benchmark()
    session = Session(scalar=[held], scalars=[[]], flush_error=error)

    with pytest.raises(raised) as caught:
        if write == "create":
            await cb.create_custom_benchmark(session, OWNER, FIELDS)
        else:
            await cb.update_custom_benchmark(session, OWNER, held.benchmark_id, FIELDS)

    assert caught.type is raised
    if raised is IntegrityError:
        assert caught.value is error
    else:
        assert str(caught.value) == "you already have a benchmark with that name"


@pytest.mark.usefixtures("marked")
@pytest.mark.parametrize("write", ["create", "update"])
async def test_refused_fields_stop_a_create_or_an_edit_before_any_change(
    write: str,
) -> None:
    """Fields the registry refuses stop a create before anything is added, and an edit
    before the benchmark changes."""
    held = benchmark()
    session = Session(scalar=[held], scalars=[[], []])
    unknown = replace(FIELDS, domain_keys=("no-such-domain",))

    with pytest.raises(CustomBenchmarkInvalid, match="unknown domain keys"):
        if write == "create":
            await cb.create_custom_benchmark(session, OWNER, unknown)
        else:
            await cb.update_custom_benchmark(session, OWNER, held.benchmark_id, unknown)

    assert (session.added, held.domain_keys) == ([], [DOMAINS[0]])


async def test_a_new_benchmark_holds_the_owners_versions_in_the_order_named(
    marked: list[CustomBenchmark], notices: AsyncMock
) -> None:
    """Creating keeps the checked fields and the registry version, marks boards, and
    appends the owner's versions in the order named, not the order they were read."""
    first, second = task("first"), task("second")
    session = Session(scalars=[[first, second], []], executes=[[(0,)]])

    created = await cb.create_custom_benchmark(
        session,
        OWNER,
        replace(FIELDS, name="  Ledger  ", tags=(" b ", "a", "b")),
        [(second.task_id, second.digest), (first.task_id, first.digest)],
    )

    members = [row for row in session.added if isinstance(row, CustomBenchmarkTask)]
    assert (created.name, created.tags, created.visibility, created.owner_id) == (
        "Ledger",
        ["b", "a"],
        "private",
        OWNER.user_id,
    )
    assert created.taxonomy_version == BENCHMARK_TAXONOMY_REGISTRY.version
    assert [(m.benchmark_id, m.ordinal, m.task_id, m.task_digest) for m in members] == [
        (created.benchmark_id, 0, second.task_id, second.digest),
        (created.benchmark_id, 1, first.task_id, first.digest),
    ]
    assert marked == [created]
    notices.assert_awaited_once_with(session, created.benchmark_id, benchmark=created)


@pytest.mark.parametrize("mark", [True, False])
async def test_an_empty_new_benchmark_adds_no_member_and_marks_only_when_asked(
    marked: list[CustomBenchmark], notices: AsyncMock, mark: bool
) -> None:
    """A benchmark made with no versions appends nothing and sends no member notice;
    its boards are marked unless the caller marks after its own forks."""
    session = Session(scalars=[[], []])

    created = await cb.create_custom_benchmark(session, OWNER, FIELDS, mark=mark)

    assert session.added == [created]
    assert marked == ([created] if mark else [])
    notices.assert_not_awaited()


# Review finding shown invalid: the access filter and lock each flag adds are SQL, and
# STA-264 forbids asserting SQL text, so load_owned's filters and lock modes run here
# unpinned. This test pins the Python part: a read that finds nothing is not found,
# never forbidden.
@pytest.mark.parametrize("principal", [OWNER, ADMIN])
@pytest.mark.parametrize(
    "flags",
    [
        {},
        {"launch": True},
        {"edit": True},
        {"for_update": True},
        {"for_no_key_update": True, "edit": True},
        {"for_share": True, "edit": False},
    ],
)
async def test_a_benchmark_the_caller_cannot_load_is_not_found(
    principal: Principal, flags: dict[str, bool]
) -> None:
    """Whichever access and lock a load asks for, a benchmark the read does not find
    is not found, never forbidden."""
    with pytest.raises(CustomBenchmarkNotFound):
        await cb.load_owned(Session(), principal, uuid4(), **flags)


@pytest.mark.parametrize(
    ("columns", "message"),
    [
        ({"deletion_started_at": LATER}, "deletion has started"),
        ({"archived_at": LATER}, "is archived"),
        (
            {"archived_at": EARLIER, "deletion_started_at": LATER},
            "deletion has started",
        ),
    ],
)
def test_an_archived_or_deleting_benchmark_refuses_new_work(
    columns: dict[str, datetime], message: str
) -> None:
    """A started deletion or an archive refuses new work, the deletion named first."""
    with pytest.raises(CustomBenchmarkConflict, match=message):
        cb.require_live(benchmark(**columns))


@pytest.mark.parametrize(
    ("columns", "campaign", "refused"),
    [
        ({"visibility": "public"}, True, None),
        ({"visibility": "private"}, False, None),
        ({"visibility": "private"}, True, CustomBenchmarkNotFound),
        (
            {"visibility": "public", "archived_at": LATER},
            False,
            CustomBenchmarkConflict,
        ),
    ],
)
async def test_a_campaign_launches_only_on_a_published_live_benchmark(
    columns: dict[str, Any], campaign: bool, refused: type[Exception] | None
) -> None:
    """A run may launch on a private benchmark the caller may launch on, a campaign
    only on a published one, and neither on an archived one."""
    held = benchmark(**columns)
    session = Session(scalar=[held])

    if refused is None:
        assert (
            await cb.load_launchable(
                session, ADMIN, held.benchmark_id, campaign=campaign
            )
            is held
        )
    else:
        with pytest.raises(refused):
            await cb.load_launchable(
                session, ADMIN, held.benchmark_id, campaign=campaign
            )


@pytest.mark.parametrize(
    ("visibility", "principal", "refused"),
    [("public", OWNER, True), ("public", ADMIN, False), ("private", OWNER, False)],
)
def test_only_an_admin_changes_a_published_benchmark(
    visibility: str, principal: Principal, refused: bool
) -> None:
    """A published benchmark refuses its owner's change and takes an admin's."""
    held = benchmark(visibility=visibility)

    if refused:
        with pytest.raises(CustomBenchmarkConflict, match=PUBLISHED_LOCKED):
            cb.require_unpublished(held, principal)
    else:
        cb.require_unpublished(held, principal)


@pytest.mark.parametrize(
    ("visibility", "edit", "member", "granted"),
    [
        ("public", False, False, True),
        ("private", True, False, True),
        ("private", False, True, True),
        ("private", False, False, False),
    ],
)
def test_launch_is_granted_by_edit_access_membership_or_publication(
    visibility: str, edit: bool, member: bool, granted: bool
) -> None:
    """A reader may launch on a published benchmark, or on a private one it may edit or
    whose shared organization it is in."""
    held = OwnedBenchmark(
        benchmark(visibility=visibility), 0, edit_granted=edit, member=member
    )

    assert held.launch_granted is granted


@pytest.mark.parametrize(("shared", "filters"), [(False, 2), (True, 3)])
async def test_a_page_reads_each_rows_count_access_source_and_owner(
    monkeypatch: pytest.MonkeyPatch, shared: bool, filters: int
) -> None:
    """Rows carry member count, Edit access, whether a repository keeps them and owner
    name, with the total; a shared list adds filters on a grant and another owner."""
    kept, granted = benchmark(), benchmark()
    session = Session(
        executes=[
            [
                (kept, 3, False, True, "Ada", True),
                (granted, 0, True, False, None, False),
            ]
        ],
        scalar=[7],
    )
    chosen: list[int] = []
    read_page = cb._benchmark_page

    async def counted(
        session: Session,
        principal: Principal,
        live: tuple[Any, ...],
        *rest: Any,
        **kw: Any,
    ) -> Any:
        """Count the filters the list chose, then read the page as the service does."""
        chosen.append(len(live))
        return await read_page(session, principal, live, *rest, **kw)

    monkeypatch.setattr(cb, "_benchmark_page", counted)

    page, total = await cb.list_owned(session, OWNER, limit=2, offset=0, shared=shared)

    assert page == [
        OwnedBenchmark(
            kept,
            3,
            edit_granted=False,
            kept_by_repository=True,
            owner_name="Ada",
            member=True,
        ),
        OwnedBenchmark(granted, 0, edit_granted=True, kept_by_repository=False),
    ]
    assert total == 7
    assert chosen == [filters]


# Review finding shown invalid: which column and value each key filter matches is SQL,
# which STA-264 keeps out of asserts, so those predicates run here unpinned. The
# Python part is whether a filter is added at all, and the count pins that.
@pytest.mark.parametrize(
    ("search", "filters"),
    [
        ({"q": "  ", "domain": None, "capability": None}, 1),
        ({"q": None, "domain": DOMAINS[0], "capability": None}, 2),
        ({"q": "ledger", "domain": DOMAINS[0], "capability": CAPABILITY}, 4),
    ],
)
async def test_a_published_search_filters_only_on_what_was_given(
    monkeypatch: pytest.MonkeyPatch, search: dict[str, str | None], filters: int
) -> None:
    """The community list filters on published alone, adding a text match only for a
    non-blank search and a key match for each key given."""
    page = AsyncMock(return_value=([], 0))
    monkeypatch.setattr(cb, "_benchmark_page", page)

    await cb.list_published(Session(), OWNER, limit=10, offset=0, **search)

    (searched,) = page.await_args_list
    assert len(searched.args[2]) == filters


async def test_a_task_named_twice_is_refused_before_any_read() -> None:
    """A selection naming one task twice is refused before a task row is read."""
    ledger = task("ledger")

    with pytest.raises(CustomBenchmarkInvalid, match="only once"):
        await cb.require_runnable(
            Session(), OWNER, [(ledger.task_id, ledger.digest)] * 2
        )


async def test_a_selected_version_whose_digest_moved_is_refused_before_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A selection naming a task whose row now holds another digest is refused as gone,
    and no readiness is read for it."""
    ledger = task("ledger")
    readiness = AsyncMock(
        return_value={
            ledger.task_id: RunReadinessRead(
                runnable=True, admission=RunAdmission.ACCEPTED
            )
        }
    )
    monkeypatch.setattr(cb, "run_readiness", readiness)
    session = Session(scalars=[[ledger]])

    with pytest.raises(CustomBenchmarkInvalid, match="no longer there"):
        await cb.require_runnable(
            session, OWNER, [(ledger.task_id, task("ledger", version=2).digest)]
        )

    readiness.assert_not_awaited()


@pytest.mark.parametrize(
    ("blocked", "message"),
    [
        (0, None),
        (
            3,
            "cannot run now, so untick: acme/t0 v1: image missing; "
            "acme/t1 v2: needs_review; acme/t2 v3: needs_review",
        ),
        (
            4,
            "cannot run now, so untick: acme/t0 v1: image missing; "
            "acme/t1 v2: needs_review; acme/t2 v3: needs_review; and 1 more",
        ),
    ],
)
async def test_unrunnable_versions_are_named_three_at_most_with_the_rest_counted(
    monkeypatch: pytest.MonkeyPatch, blocked: int, message: str | None
) -> None:
    """Each version that cannot run is named with its reason, or its admission when it
    has none; past three the rest are counted, and a runnable one is never named."""
    tasks = [task(f"t{i}", version=i + 1) for i in range(5)]
    readiness = {
        ready.task_id: RunReadinessRead(runnable=True, admission=RunAdmission.ACCEPTED)
        for ready in tasks
    }
    for i, held in enumerate(tasks[:blocked]):
        readiness[held.task_id] = RunReadinessRead(
            runnable=False,
            admission=RunAdmission.NEEDS_REVIEW,
            reason="image missing" if i == 0 else None,
        )
    monkeypatch.setattr(cb, "run_readiness", AsyncMock(return_value=readiness))
    session = Session(scalars=[tasks])
    selection = [(held.task_id, held.digest) for held in tasks]

    if message is None:
        await cb.require_runnable(session, OWNER, selection)
    else:
        with pytest.raises(CustomBenchmarkInvalid) as caught:
            await cb.require_runnable(session, OWNER, selection)
        assert str(caught.value) == message


# Review finding shown invalid: the exact-set match, the live-owned filter and the
# first-version probe are SQL with no Python branch, which STA-264 keeps out of asserts,
# so they run here unpinned. This pins what find_exact decides.
@pytest.mark.parametrize("found", [True, False])
async def test_a_match_counts_the_selection_and_says_whether_a_repository_keeps_it(
    found: bool,
) -> None:
    """A match is the found benchmark with the selection's size as its member count,
    and when no benchmark holds exactly the selection, the result is None."""
    held, first, second = benchmark(), task("first"), task("second")
    session = Session(executes=[[(held, True)] if found else []])

    match = await cb.find_exact(
        session,
        OWNER,
        [(first.task_id, first.digest), (second.task_id, second.digest)],
    )

    assert match == (
        OwnedBenchmark(held, 2, kept_by_repository=True) if found else None
    )


async def test_a_match_naming_a_version_twice_is_refused_before_any_read() -> None:
    """A selection naming one version twice is refused before a benchmark is read."""
    ledger = task("ledger")

    with pytest.raises(CustomBenchmarkInvalid, match="only once"):
        await cb.find_exact(Session(), OWNER, [(ledger.task_id, ledger.digest)] * 2)


@pytest.mark.parametrize(
    ("principal", "listing", "shown"),
    [
        (OWNER, [(EARLIER, LATER)], (None, None)),
        (ADMIN, [(EARLIER, LATER)], (EARLIER, LATER)),
        (ADMIN, [], (None, None)),
    ],
)
async def test_only_an_admin_reads_when_the_benchmark_was_listed(
    principal: Principal,
    listing: list[tuple[datetime, datetime]],
    shown: tuple[datetime | None, datetime | None],
) -> None:
    """A benchmark's detail carries its listing and refresh times for an admin alone,
    and none for a benchmark the public site does not list."""
    held = benchmark()
    session = Session(
        scalar=[held], executes=[[(4, True, False, "Ada", True)], listing]
    )

    detail = await cb.owned_detail(session, principal, held.benchmark_id)

    assert detail == OwnedBenchmark(held, 4, True, False, "Ada", True, *shown)


@pytest.mark.parametrize(
    ("name", "listed", "refreshed"),
    [(" Books ", True, True), (" Books ", False, False), ("Ledger tasks", True, False)],
)
async def test_a_rename_asks_its_listing_to_refresh_and_a_kept_name_does_not(
    rebuilds: Mock, name: str, listed: bool, refreshed: bool
) -> None:
    """An edit writes the checked fields and a new change time; a rename of a listed
    benchmark asks its listing to refresh, since no score change rewrites its name."""
    held = benchmark(updated_at=EARLIER)
    session = Session(scalar=[held], scalars=[[held.benchmark_id] if listed else []])

    updated = await cb.update_custom_benchmark(
        session,
        OWNER,
        held.benchmark_id,
        replace(FIELDS, name=name, description=" new ", domain_keys=(DOMAINS[1],)),
    )

    assert (updated.name, updated.description, updated.domain_keys) == (
        name.strip(),
        "new",
        [DOMAINS[1]],
    )
    assert updated.updated_at > EARLIER
    assert rebuilds.call_args_list == (
        [((session, [(LISTING, held.benchmark_id)]), {"cause": "listing_metadata"})]
        if refreshed
        else []
    )


@pytest.mark.parametrize("change", ["update", "archive"])
@pytest.mark.parametrize(
    ("columns", "message"),
    [({"archived_at": LATER}, "is archived"), ({"visibility": "public"}, "published")],
)
async def test_an_archived_or_published_benchmark_refuses_its_owners_change(
    monkeypatch: pytest.MonkeyPatch,
    rebuilds: Mock,
    change: str,
    columns: dict[str, Any],
    message: str,
) -> None:
    """An owner can neither edit nor archive an archived benchmark or a published
    one; the benchmark keeps its fields, campaigns, pages and listings."""
    held = benchmark(**columns)
    ended, closed = AsyncMock(), AsyncMock()
    monkeypatch.setattr(campaigns, "end_benchmark_campaigns", ended)
    monkeypatch.setattr(cb, "close_benchmark_pages", closed)
    # Archive reads the row twice: its unlocked Edit check, then its locked load.
    reads = [held, held] if change == "archive" else [held]
    session = Session(scalar=reads, scalars=[[held.benchmark_id]])

    with pytest.raises(CustomBenchmarkConflict, match=message):
        if change == "update":
            await cb.update_custom_benchmark(
                session, OWNER, held.benchmark_id, replace(FIELDS, name="Books")
            )
        else:
            await cb.archive_custom_benchmark(session, OWNER, held.benchmark_id)

    assert (held.name, held.archived_at) == ("Ledger tasks", columns.get("archived_at"))
    ended.assert_not_awaited()
    closed.assert_not_awaited()
    rebuilds.assert_not_called()


@pytest.mark.parametrize("has_page", [True, False])
async def test_private_archive_withdraws_member_access_and_asks_for_late_pages(
    monkeypatch: pytest.MonkeyPatch, has_page: bool
) -> None:
    """Archive targets just the organization's key and asks even before a page lands."""
    org, board = uuid4(), uuid4()
    held = benchmark(organization_id=org)
    session = Session(scalar=[held, held], scalars=[[board] if has_page else []])
    writes = AsyncMock(wraps=session.execute)
    monkeypatch.setattr(session, "execute", writes)

    await cb.archive_custom_benchmark(session, OWNER, held.benchmark_id)

    statements = [call.args[0] for call in writes.await_args_list]
    asks = [
        stmt.compile().params
        for stmt in statements
        if isinstance(stmt, sa.Insert) and stmt.table.name == "analyze_page_key_asks"
    ]
    assert asks == [{"benchmark_id": held.benchmark_id}]
    drops = [
        stmt.compile().params
        for stmt in statements
        if isinstance(stmt, sa.Delete)
        and isinstance(stmt.table, sa.Table)
        and stmt.table.name == "analyze_page_keys"
    ]
    assert len(drops) == int(has_page)
    if has_page:
        assert [board] in drops[0].values()
        assert f"org_member:{org}" in drops[0].values()


@pytest.mark.parametrize("visibility", ["public", "private"])
async def test_archiving_a_published_benchmark_ends_its_campaigns_and_its_pages(
    monkeypatch: pytest.MonkeyPatch, rebuilds: Mock, visibility: str
) -> None:
    """Archiving stamps the benchmark; a published one also ends its campaigns, closes
    its pages and asks every listing to refresh, since its runs leave them."""
    held, other = benchmark(visibility=visibility), uuid4()
    ended, closed = AsyncMock(), AsyncMock()
    monkeypatch.setattr(campaigns, "end_benchmark_campaigns", ended)
    monkeypatch.setattr(cb, "close_benchmark_pages", closed)
    session = Session(scalar=[held, held], scalars=[[held.benchmark_id, other]])
    published = visibility == "public"

    archived = await cb.archive_custom_benchmark(session, ADMIN, held.benchmark_id)

    assert archived.archived_at is not None
    assert archived.updated_at == archived.archived_at
    assert (ended.await_count, closed.await_count) == (int(published), int(published))
    if published:
        ended.assert_awaited_once_with(session, held.benchmark_id, mark_boards=True)
    assert rebuilds.call_args_list == (
        [
            (
                (session, [(LISTING, held.benchmark_id), (LISTING, other)]),
                {"cause": "listing_publication"},
            )
        ]
        if published
        else []
    )


@pytest.mark.parametrize(
    "columns",
    [{}, {"archived_at": LATER}, {"visibility": "public"}],
    ids=["live", "archived", "published"],
)
async def test_archiving_takes_the_benchmark_review_key_before_its_row(
    monkeypatch: pytest.MonkeyPatch,
    member_locks: Any,
    rebuilds: Mock,
    columns: dict[str, Any],
) -> None:
    """Archive takes the benchmark's review key between an unlocked Edit check and its
    locked Edit load: a writer holding it commits first or reads the flag (STA-900)."""
    held = benchmark(**columns)
    monkeypatch.setattr(campaigns, "end_benchmark_campaigns", AsyncMock())
    monkeypatch.setattr(cb, "close_benchmark_pages", AsyncMock())
    session = Session(scalar=[held, held], scalars=[[held.benchmark_id]])
    trace = Mock()
    for name, op in (
        ("lock_benchmark_reviews", AsyncMock()),
        ("scalar", AsyncMock(wraps=session.scalar)),
        ("flush", AsyncMock(wraps=session.flush)),
    ):
        trace.attach_mock(op, name)
        owner = human_review_access if name == "lock_benchmark_reviews" else session
        monkeypatch.setattr(owner, name, op)
    trace.attach_mock(member_locks.benchmark, "lock_benchmark_writes")

    if columns:
        with pytest.raises(CustomBenchmarkConflict):
            await cb.archive_custom_benchmark(session, OWNER, held.benchmark_id)
    else:
        await cb.archive_custom_benchmark(session, OWNER, held.benchmark_id)

    calls = [entry[0] for entry in trace.mock_calls]
    assert calls[:3] == ["scalar", "lock_benchmark_reviews", "scalar"]
    assert calls[3:] == ([] if columns else ["lock_benchmark_writes", "flush"])
    trace.lock_benchmark_reviews.assert_awaited_once_with(session, held.benchmark_id)
    check, load = (entry.args[0] for entry in trace.scalar.await_args_list)
    assert check._for_update_arg is None
    assert load._for_update_arg is not None


async def test_archiving_refuses_a_caller_without_edit_access_before_the_review_key(
    monkeypatch: pytest.MonkeyPatch, member_locks: Any
) -> None:
    """A caller whose unlocked Edit check finds no row is refused before the review key,
    so a forbidden archive holds off no review writer (STA-900)."""
    held = benchmark()
    session = Session(scalar=[None])
    reviews = AsyncMock()
    monkeypatch.setattr(human_review_access, "lock_benchmark_reviews", reviews)
    load = AsyncMock(wraps=cb.load_owned)
    monkeypatch.setattr(cb, "load_owned", load)

    with pytest.raises(CustomBenchmarkNotFound):
        await cb.archive_custom_benchmark(session, OWNER, held.benchmark_id)

    load.assert_awaited_once_with(session, OWNER, held.benchmark_id, edit=True)
    reviews.assert_not_awaited()
    member_locks.benchmark.assert_not_awaited()


def test_each_family_keeps_its_highest_version_in_first_seen_order() -> None:
    """Members map each org and name to its highest version, in the order a family
    was first seen, and the same name under another org is its own family."""
    a1, b2, a3, b1 = (
        task("a", version=1),
        task("b", version=2),
        task("a", version=3),
        task("b", version=1),
    )
    zeta = task("a", org="zeta", version=1)

    newest = cb.newest_by_name([a1, b2, a3, b1, zeta])

    assert list(newest.items()) == [
        (("acme", "a"), a3),
        (("acme", "b"), b2),
        (("zeta", "a"), zeta),
    ]


async def test_members_carry_their_familys_graded_counts_or_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each member row carries the run and graded trial counts its task's family was
    counted with, and zero for a family with no graded run, beside the member total."""
    held = benchmark()
    counted, fresh = task("counted"), task("fresh", org="zeta")
    rows = [
        (
            CustomBenchmarkTask(
                benchmark_id=held.benchmark_id,
                ordinal=ordinal,
                task_id=member.task_id,
                task_digest=member.digest,
            ),
            member,
            can_run,
        )
        for ordinal, (member, can_run) in enumerate([(counted, True), (fresh, False)])
    ]
    asked: list[list[Task]] = []

    async def counts(
        _session: object, _principal: object, tasks: Iterable[Task]
    ) -> dict[tuple[str, str], tuple[int, int]]:
        """Record which tasks' families were counted; only `counted` has graded runs."""
        asked.append(list(tasks))
        return {("acme", "counted"): (5, 12)}

    monkeypatch.setattr(cb, "graded_counts", counts)
    session = Session(scalar=[held, 2], executes=[rows])

    members, total = await cb.list_members(
        session, OWNER, held.benchmark_id, limit=10, offset=0
    )

    assert [
        (row.task, row.run_count, row.graded_trial_count, row.can_run)
        for row in members
    ] == [(counted, 5, 12, True), (fresh, 0, 0, False)]
    assert asked == [[counted, fresh]]
    assert total == 2
