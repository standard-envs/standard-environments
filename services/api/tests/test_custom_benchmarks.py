"""Unit tests of the custom benchmark service's decisions, on a fake session."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from custom_benchmarks_unit_support import (
    ADMIN,
    CAPABILITY,
    DOMAINS,
    OWNER,
    Result,
    Session,
    benchmark,
    task,
)
from sqlalchemy.exc import IntegrityError

import ge_api.services.custom_benchmarks as cb
from ge_api.custom_benchmark_limits import CUSTOM_BENCHMARK_MEMBER_LIMIT
from ge_api.db.base import uuid_array
from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, Task
from ge_api.schemas import RunAdmission, RunReadinessRead
from ge_api.services import (
    analyze_stats,
    benchmark_sharing,
    campaign_cells,
    campaigns,
    comparison_verdicts,
    live_changes,
    lock_order,
    score_projection,
)
from ge_api.services.analyze_rebuild import LISTING
from ge_api.services.custom_benchmarks import (
    PUBLISHED_LOCKED,
    BenchmarkFields,
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
    CustomBenchmarkNotFound,
    MembersChanged,
    OwnedBenchmark,
)
from ge_core.models.common import DIGEST_PATTERN
from ge_core.ports.identity import Principal
from ge_core.task_taxonomy import BENCHMARK_TAXONOMY_REGISTRY

EARLIER = datetime(2026, 11, 1, tzinfo=UTC)
LATER = datetime(2026, 12, 1, tzinfo=UTC)
FIELDS = BenchmarkFields(
    name="Ledger tasks",
    description="Reconciling books",
    domain_keys=(DOMAINS[0],),
    capability_keys=(CAPABILITY,),
    environment_keys=(),
    tags=(),
)


# Review finding shown invalid: the fake session never inserts, so no service test
# fails when a builder drifts from its table. Greptile found three such drifts on
# #3325; this test holds the builders to the table's checks (CLAUDE.md Tests 3).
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
def notices(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The live notice a member write sends readers of the comparison definition."""
    notice = AsyncMock()
    monkeypatch.setattr(live_changes, "notify_comparison_definition", notice)
    return notice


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
    session = Session(scalars=[[first, second], []], executes=[[(0, 0)]])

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
    ("visibility", "edit", "granted"),
    [("public", False, True), ("private", True, True), ("private", False, False)],
)
def test_launch_is_granted_by_edit_access_or_publication(
    visibility: str, edit: bool, granted: bool
) -> None:
    """A reader may launch on a published benchmark, or on a private one it may edit."""
    held = OwnedBenchmark(benchmark(visibility=visibility), 0, edit_granted=edit)

    assert held.launch_granted is granted


@pytest.mark.parametrize(("shared", "filters"), [(False, 2), (True, 3)])
async def test_a_page_reads_each_rows_count_access_source_and_owner(
    monkeypatch: pytest.MonkeyPatch, shared: bool, filters: int
) -> None:
    """Rows carry member count, Edit access, whether a repository keeps them and owner
    name, with the total; a shared list adds filters on a grant and another owner."""
    kept, granted = benchmark(), benchmark()
    session = Session(
        executes=[[(kept, 3, False, True, "Ada"), (granted, 0, True, False, None)]],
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
            kept, 3, edit_granted=False, kept_by_repository=True, owner_name="Ada"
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
    session = Session(scalar=[held], executes=[[(4, True, False, "Ada")], listing])

    detail = await cb.owned_detail(session, principal, held.benchmark_id)

    assert detail == OwnedBenchmark(held, 4, True, False, "Ada", *shown)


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
    session = Session(scalar=[held], scalars=[[held.benchmark_id]])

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
    session = Session(scalar=[held], scalars=[[held.benchmark_id, other]])
    published = visibility == "public"

    archived = await cb.archive_custom_benchmark(session, ADMIN, held.benchmark_id)

    assert archived.archived_at is not None
    assert archived.updated_at == archived.archived_at
    assert (ended.await_count, closed.await_count) == (int(published), int(published))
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


PROJECTED = uuid4()
QUEUED = ("acme", "queued")


def member(held: CustomBenchmark, ordinal: int, version: Task) -> CustomBenchmarkTask:
    """The member row placing *version* at *ordinal* in *held*."""
    return CustomBenchmarkTask(
        benchmark_id=held.benchmark_id,
        ordinal=ordinal,
        task_id=version.task_id,
        task_digest=version.digest,
    )


def family(version: Task) -> SimpleNamespace:
    """The row a member-family read returns for *version*."""
    return SimpleNamespace(task_id=version.task_id, org=version.org, name=version.name)


def placed(session: Session) -> list[tuple[int, UUID, str]]:
    """The ordinal, task and digest of each member row the write added."""
    return [
        (row.ordinal, row.task_id, row.task_digest)
        for row in session.added
        if isinstance(row, CustomBenchmarkTask)
    ]


@pytest.fixture
def follows(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Recorders for what a member write marks and follows; the score queue holds one
    projected job and one queued family, and `asked` keeps each family read's ids."""
    seen = SimpleNamespace(
        marked=[],
        batch_marked=[],
        asked=[],
        follow_queued_jobs=AsyncMock(return_value=True),
        follow_added_members=AsyncMock(),
        follow_new_versions=AsyncMock(),
        follow_comparisons=AsyncMock(),
        lock_owners=AsyncMock(),
    )

    async def project(
        *_args: object, **_kwargs: object
    ) -> tuple[set[UUID], set[tuple[str, str]]]:
        """A fresh projection each call, since the caller grows its family set."""
        return {PROJECTED}, {QUEUED}

    async def mark(
        _session: object, held: CustomBenchmark, members: dict[UUID, tuple[str, str]]
    ) -> None:
        """Record the benchmark marked and the member families it was given."""
        seen.marked.append((held, dict(members)))

    async def mark_batch(
        _session: object, _ids: object, members: dict[UUID, tuple[str, str]]
    ) -> None:
        """Record the member families a batch mark was given."""
        seen.batch_marked.append(dict(members))

    def asked(ids: Iterable[UUID]) -> Any:
        """Record the ids a family read asks for, then bind them as the real helper."""
        wanted = list(ids)
        seen.asked.append(set(wanted))
        return uuid_array(wanted)

    seen.project = AsyncMock(side_effect=project)
    monkeypatch.setattr(score_projection, "project_before_locks", seen.project)
    monkeypatch.setattr(analyze_stats, "mark_member_boards", mark)
    monkeypatch.setattr(analyze_stats, "mark_member_boards_batch", mark_batch)
    monkeypatch.setattr(campaign_cells, "follow_queued_jobs", seen.follow_queued_jobs)
    monkeypatch.setattr(
        campaign_cells, "follow_added_members", seen.follow_added_members
    )
    monkeypatch.setattr(campaign_cells, "follow_new_versions", seen.follow_new_versions)
    monkeypatch.setattr(
        comparison_verdicts, "follow_comparisons", seen.follow_comparisons
    )
    monkeypatch.setattr(lock_order, "lock_owners", seen.lock_owners)
    monkeypatch.setattr(cb, "uuid_array", asked)
    return seen


@pytest.mark.parametrize(
    ("dropped", "moved", "notified"), [(1, 0, True), (0, 2, True), (0, 0, False)]
)
async def test_a_rewrite_notifies_readers_only_when_a_member_left_or_moved(
    notices: AsyncMock, dropped: int, moved: int, notified: bool
) -> None:
    """A rewrite returns the members it dropped, evicts this benchmark's loaded member
    rows, and sends readers a notice only when a member left or changed place."""
    held, kept, gone = benchmark(), task("kept"), task("gone")
    stale, elsewhere = member(held, 0, kept), member(benchmark(), 0, kept)
    session = Session(
        scalars=[[gone.task_id][:dropped]],
        executes=[Result(rowcount=moved)],
        gets={(CustomBenchmark, held.benchmark_id): held},
    )
    session.identity_map = {"stale": stale, "elsewhere": elsewhere, "held": held}

    result = await cb._rewrite_members(session, held.benchmark_id, [kept.task_id])

    assert result == ({gone.task_id} if dropped else set())
    assert session.expunged == [stale]
    assert notices.await_count == int(notified)


@pytest.mark.parametrize("change", [None, "extra", "missing", "another"])
async def test_a_member_write_is_refused_unless_the_members_are_the_set_read(
    change: str | None,
) -> None:
    """The live members come back with their digests when they are the set the caller
    read, in any order; one more, one fewer or a different member is refused."""
    held, first, second, third = benchmark(), task("first"), task("second"), task("t")
    expected = {
        None: [second.task_id, first.task_id],
        "extra": [first.task_id, second.task_id, third.task_id],
        "missing": [first.task_id],
        "another": [first.task_id, third.task_id],
    }[change]
    session = Session(scalars=[[member(held, 0, first), member(held, 1, second)]])

    if change is None:
        assert await cb.require_members(session, held.benchmark_id, expected) == {
            first.task_id: first.digest,
            second.task_id: second.digest,
        }
    else:
        with pytest.raises(MembersChanged, match="reload before saving"):
            await cb.require_members(session, held.benchmark_id, expected)


async def test_a_new_order_drops_the_members_left_out_and_follows_their_families(
    follows: SimpleNamespace, notices: AsyncMock
) -> None:
    """Reordering drops the members left out and marks boards with their families; the
    follow withdraws them with the queued ones, and no live campaign gains members."""
    held = benchmark(updated_at=EARLIER)
    first, second, third = task("first"), task("second"), task("third")
    session = Session(
        scalar=[held],
        scalars=[
            [member(held, 0, first), member(held, 1, second), member(held, 2, third)],
            [second.task_id],
            [uuid4()],
        ],
        executes=[Result(rowcount=2), [family(second)]],
        gets={(CustomBenchmark, held.benchmark_id): held},
    )

    ordered = await cb.set_member_order(
        session,
        OWNER,
        held.benchmark_id,
        [third.task_id, first.task_id],
        [first.task_id, second.task_id, third.task_id],
    )

    assert ordered.updated_at > EARLIER
    assert follows.asked == [{second.task_id}]
    assert follows.marked == [(held, {second.task_id: ("acme", "second")})]
    (followed,) = follows.follow_queued_jobs.await_args_list
    assert followed.args[2] == []
    assert followed.kwargs == {
        "families": {QUEUED, ("acme", "second")},
        "withdrawing": True,
        "adding": False,
    }


@pytest.mark.usefixtures("follows", "notices")
@pytest.mark.parametrize(
    ("order", "read", "error", "message"),
    [
        (["first", "first"], ["first"], CustomBenchmarkInvalid, "only once"),
        (["first", "stranger"], ["first"], CustomBenchmarkConflict, "not members"),
        (["first"], ["first", "second"], MembersChanged, "reload before saving"),
    ],
)
async def test_an_order_naming_a_task_twice_a_stranger_or_stale_members_is_refused(
    order: list[str], read: list[str], error: type[Exception], message: str
) -> None:
    """An order naming a task twice or a task that is not a member, or made from a
    member list that has since changed, is refused and the benchmark keeps its order."""
    held = benchmark(updated_at=EARLIER)
    tasks = {name: task(name) for name in ("first", "second", "stranger")}
    session = Session(scalar=[held], scalars=[[member(held, 0, tasks["first"])], []])

    with pytest.raises(error, match=message):
        await cb.set_member_order(
            session,
            OWNER,
            held.benchmark_id,
            [tasks[name].task_id for name in order],
            [tasks[name].task_id for name in read],
        )

    assert held.updated_at == EARLIER


async def test_closing_follows_the_carries_of_every_member_family(
    follows: SimpleNamespace,
) -> None:
    """Closing a benchmark locks its owner and withdraws the carries of every member's
    family along with the queued ones."""
    held, first, second = benchmark(), task("first"), task("second")
    session = Session(
        scalars=[[first.task_id, second.task_id]],
        executes=[[family(first), family(second)]],
    )

    await cb.follow_closed(session, held.benchmark_id)

    assert follows.asked == [{first.task_id, second.task_id}]
    follows.lock_owners.assert_awaited_once_with(session, [held.benchmark_id])
    (followed,) = follows.follow_queued_jobs.await_args_list
    assert followed.kwargs == {
        "families": {QUEUED, ("acme", "first"), ("acme", "second")},
        "withdrawing": True,
    }


@pytest.mark.parametrize(
    "columns", [{"contributor_id": "someone-else"}, {"forked_from_digest": None}]
)
async def test_only_the_owners_own_forks_are_appended(
    follows: SimpleNamespace, notices: AsyncMock, columns: dict[str, str | None]
) -> None:
    """A version another contributor made, or one that is not a fork, is refused by
    name and no member is added."""
    parent = task("ledger").digest
    fork = task("ledger", **({"forked_from_digest": parent} | columns))
    session = Session(executes=[[(0, 0)]], scalars=[[]])

    with pytest.raises(CustomBenchmarkConflict, match="acme/ledger is not a fork"):
        await cb.append_forks(session, benchmark(), [fork])

    assert (placed(session), follows.marked) == ([], [])


@pytest.mark.parametrize("count", [2, 0])
async def test_forks_go_after_the_last_member_and_only_a_real_append_marks(
    follows: SimpleNamespace, notices: AsyncMock, count: int
) -> None:
    """The owner's forks go after the last member in the order given and mark the
    boards; an empty list adds, notifies and marks nothing."""
    held = benchmark()
    parent = task("ledger").digest
    forks = [task(f"fork{i}", forked_from_digest=parent) for i in range(count)]
    # Three members, the last at ordinal 6: the next ordinal is not the member count.
    session = Session(executes=[[(7, 3)]], scalars=[[]])

    await cb.append_forks(session, held, forks)

    assert placed(session) == [
        (7 + offset, fork.task_id, fork.digest) for offset, fork in enumerate(forks)
    ]
    assert follows.marked == ([(held, {})] if count else [])
    assert notices.await_count == (1 if count else 0)


@pytest.mark.parametrize(("adding", "refused"), [(1, False), (2, True)])
async def test_an_append_past_the_member_limit_is_refused(
    notices: AsyncMock, adding: int, refused: bool
) -> None:
    """A benchmark one member short of the limit takes one version, placed after its
    last ordinal however far gaps put it, and refuses two, adding none."""
    versions = [task(f"t{i}") for i in range(adding)]
    start = CUSTOM_BENCHMARK_MEMBER_LIMIT + 9
    session = Session(executes=[[(start, CUSTOM_BENCHMARK_MEMBER_LIMIT - 1)]])

    if refused:
        with pytest.raises(CustomBenchmarkInvalid, match="member limit"):
            await cb._append_members(session, benchmark(), versions)
        assert placed(session) == []
    else:
        await cb._append_members(session, benchmark(), versions)
        assert placed(session) == [(start, versions[0].task_id, versions[0].digest)]


@pytest.mark.parametrize("visibility", ["public", "private"])
async def test_an_append_to_a_published_benchmark_needs_approved_members(
    monkeypatch: pytest.MonkeyPatch, notices: AsyncMock, visibility: str
) -> None:
    """Appending to a published benchmark first checks every added version is
    approved; a private benchmark checks nothing."""
    approved = AsyncMock()
    monkeypatch.setattr(benchmark_sharing, "require_approved_members", approved)
    first, second = task("first"), task("second")

    await cb._append_members(
        Session(executes=[[(0, 0)]]), benchmark(visibility=visibility), [first, second]
    )

    assert [checked.kwargs["adding"] for checked in approved.await_args_list] == (
        [[first.task_id, second.task_id]] if visibility == "public" else []
    )


@pytest.mark.parametrize("joined", [True, False])
async def test_live_campaigns_get_the_added_members_again_only_if_the_follow_did_not(
    follows: SimpleNamespace, notices: AsyncMock, joined: bool
) -> None:
    """Live campaigns go to the score follow with the added members; if the follow did
    not add them, the campaigns are locked and given the members again."""
    pinned = sorted([uuid4(), uuid4()], reverse=True)
    follows.follow_queued_jobs.return_value = joined
    # The locking re-read returns the same campaigns in id order.
    session = Session(executes=[[(0, 0)]], scalars=[pinned, sorted(pinned)])

    await cb.append_forks(
        session, benchmark(), [task("fork", forked_from_digest=task("ledger").digest)]
    )

    (followed,) = follows.follow_queued_jobs.await_args_list
    assert followed.args[2] == pinned
    assert (followed.kwargs["adding"], followed.kwargs["withdrawing"]) == (True, False)
    if joined:
        follows.follow_added_members.assert_not_awaited()
    else:
        follows.follow_added_members.assert_awaited_once_with(session, sorted(pinned))


async def test_a_save_moves_its_holders_and_their_campaigns_off_the_old_version(
    follows: SimpleNamespace, notices: AsyncMock
) -> None:
    """A save marks the moved benchmarks' boards with the old and new versions'
    families, and asks each live campaign to move its open tiles off the old one."""
    old, new = task("ledger"), task("ledger", version=2)
    campaign, moved = uuid4(), [benchmark(), benchmark()]
    session = Session(
        scalars=[moved, [campaign], [campaign]],
        executes=[Result(), Result(), [family(old), family(new)]],
    )

    await cb.repoint_members(session, OWNER, old, new)

    assert follows.asked == [{old.task_id, new.task_id}]
    assert follows.batch_marked == [
        {old.task_id: ("acme", "ledger"), new.task_id: ("acme", "ledger")}
    ]
    follows.follow_new_versions.assert_awaited_once_with(
        session, [(campaign, old.task_id)]
    )
    notices.assert_awaited_once_with(session, benchmarks=moved)


async def test_a_save_that_no_editable_benchmark_holds_moves_nothing(
    follows: SimpleNamespace, notices: AsyncMock
) -> None:
    """When no editable live benchmark holds the old version, a save moves no member,
    projects no score, marks no board and sends no notice."""
    old, new = task("ledger"), task("ledger", version=2)

    await cb.repoint_members(Session(scalars=[[], [], []]), OWNER, old, new)

    follows.project.assert_not_awaited()
    assert follows.batch_marked == []
    notices.assert_not_awaited()


async def test_an_append_adds_only_new_versions_after_the_members_and_marks_them(
    follows: SimpleNamespace, notices: AsyncMock
) -> None:
    """Appending the owner's versions skips ones already members, places the rest after
    the last member, re-reads the benchmark under its lock and marks the added ones."""
    held, kept, new = benchmark(), task("kept"), task("new")
    session = Session(
        scalar=[held, held],
        scalars=[[kept, new], [member(held, 3, kept)], []],
        executes=[[(4, 1)], [family(new)]],
    )

    appended = await cb.append_owned_tasks(
        session,
        OWNER,
        held.benchmark_id,
        [(kept.task_id, kept.digest), (new.task_id, new.digest)],
    )

    assert placed(session) == [(4, new.task_id, new.digest)]
    assert session.refreshed == [appended]
    assert follows.asked == [{new.task_id}]
    assert follows.marked == [(held, {new.task_id: ("acme", "new")})]


async def test_an_append_of_versions_already_members_adds_and_marks_nothing(
    follows: SimpleNamespace, notices: AsyncMock
) -> None:
    """Appending only versions the benchmark already holds adds no row, sends no
    notice and marks no board."""
    held, kept = benchmark(), task("kept")
    session = Session(
        scalar=[held, held],
        scalars=[[kept], [member(held, 0, kept)], []],
        executes=[[(1, 1)]],
    )

    await cb.append_owned_tasks(
        session, OWNER, held.benchmark_id, [(kept.task_id, kept.digest)]
    )

    assert (placed(session), follows.marked) == ([], [])
    notices.assert_not_awaited()


async def test_a_version_whose_task_is_a_member_at_another_digest_is_refused() -> None:
    """Appending a version whose task is already a member at another digest is
    refused, and nothing is added."""
    held, kept = benchmark(), task("kept", version=2)
    older = member(held, 0, task("kept", task_id=kept.task_id))
    session = Session(
        scalar=[held, held], scalars=[[kept], [older]], executes=[[(1, 1)]]
    )

    with pytest.raises(CustomBenchmarkConflict, match="another digest"):
        await cb.append_owned_tasks(
            session, OWNER, held.benchmark_id, [(kept.task_id, kept.digest)]
        )

    assert placed(session) == []


@pytest.mark.usefixtures("follows", "notices")
@pytest.mark.parametrize("pick", ["twice", "another owner's", "another digest"])
async def test_an_append_of_versions_not_exactly_the_owners_is_refused(
    pick: str,
) -> None:
    """Naming a version twice, one the owner did not make, or one whose digest moved
    is refused before the benchmark is locked."""
    held, ledger = benchmark(), task("ledger")
    digest = task("ledger").digest if pick == "another digest" else ledger.digest
    references = [(ledger.task_id, digest)] * (2 if pick == "twice" else 1)
    session = Session(
        scalar=[held, held],
        scalars=[[] if pick == "another owner's" else [ledger], [], []],
        executes=[[(0, 0)], [family(ledger)]],
    )

    with pytest.raises(
        CustomBenchmarkInvalid,
        match="only once" if pick == "twice" else "exact task versions",
    ):
        await cb.append_owned_tasks(session, OWNER, held.benchmark_id, references)

    assert session.refreshed == []


@pytest.mark.parametrize("locked", [False, True])
@pytest.mark.parametrize(
    ("columns", "message"),
    [({"archived_at": LATER}, "is archived"), ({"visibility": "public"}, "published")],
)
@pytest.mark.usefixtures("follows", "notices")
async def test_an_append_checks_the_benchmark_before_and_again_under_its_lock(
    monkeypatch: pytest.MonkeyPatch, locked: bool, columns: dict[str, Any], message: str
) -> None:
    """An archived or published benchmark refuses its owner's append before the lock if
    the first read shows it, else under the lock; nothing is added."""
    monkeypatch.setattr(benchmark_sharing, "require_approved_members", AsyncMock())
    held, ledger = benchmark(), task("ledger")
    changed = benchmark(benchmark_id=held.benchmark_id, **columns)
    session = Session(
        scalar=[held, changed] if locked else [changed, changed],
        scalars=[[ledger], [], []],
        executes=[[(0, 0)], [family(ledger)]],
    )

    with pytest.raises(CustomBenchmarkConflict, match=message):
        await cb.append_owned_tasks(
            session, OWNER, held.benchmark_id, [(ledger.task_id, ledger.digest)]
        )

    assert placed(session) == []
    assert session.refreshed == ([changed] if locked else [])


async def test_a_replace_appends_the_new_versions_drops_the_rest_and_marks_both(
    follows: SimpleNamespace, notices: AsyncMock
) -> None:
    """Replacing appends the versions not yet members and drops the members not named,
    then marks boards with the families of both the added and the dropped ones."""
    held = benchmark()
    old, kept, new = task("old"), task("kept"), task("new")
    session = Session(
        scalar=[held, held],
        scalars=[
            [kept, new],
            [member(held, 2, old), member(held, 5, kept)],
            [old.task_id],
            [],
        ],
        executes=[[(6, 2)], Result(rowcount=1), [family(new), family(old)]],
        gets={(CustomBenchmark, held.benchmark_id): held},
    )

    await cb.replace_owned_tasks(
        session,
        OWNER,
        held.benchmark_id,
        [(kept.task_id, kept.digest), (new.task_id, new.digest)],
    )

    assert placed(session) == [(6, new.task_id, new.digest)]
    assert follows.asked == [{new.task_id, old.task_id}]
    assert follows.marked == [
        (held, {new.task_id: ("acme", "new"), old.task_id: ("acme", "old")})
    ]
    (followed,) = follows.follow_queued_jobs.await_args_list
    assert followed.kwargs["withdrawing"] is False
