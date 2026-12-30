"""Run scores registration, publication and retirement with isolated sessions."""

from contextlib import nullcontext
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import OWNER, Result, Session, benchmark
from sqlglot import parse_one
from sqlglot.executor import execute
from test_custom_benchmark_run_scores import AT, header, proof

from ge_api.db.tables import (
    AuthorizedBenchmarkRounds,
    CustomBenchmark,
    PublicBenchmarkRounds,
    StoredBenchmarkRounds,
    User,
)
from ge_api.services import custom_benchmark_run_scores as scores
from ge_api.services import public_benchmark_rounds as worker
from ge_api.services.task_access import AudiencePrincipal
from ge_api.services.task_keys import SIGNED_IN_KEY
from ge_core.ports.identity import Principal, Role

_REQUEST = (41, True, 17, AT)


class _Writer(Session):
    """Keep the affected tables and the typed endpoints of a watch change."""

    def __init__(self, current: tuple[Any, ...] | None) -> None:
        """Supply the current request after the transaction and lock statements."""
        super().__init__()
        self.current = current
        self.deleted: set[str] = set()
        self.renewed = False
        self.registered: set[worker.Watch] = set()

    async def execute(self, statement: Any, *_args: object) -> Result:
        """Read the lock result or request, or apply a publication change."""
        if isinstance(statement, sa.Delete):
            assert isinstance(statement.table, sa.Table)
            self.deleted.add(statement.table.name)
        elif isinstance(statement, sa.Update):
            assert isinstance(statement.table, sa.Table)
            self.renewed = statement.table.name == "public_benchmark_round_asks"
        elif isinstance(statement, sa.Insert):
            assert statement.select is not None
            _, kinds, sources = statement.select.selected_columns
            self.registered.update(
                zip(
                    kinds.clauses.clauses[0].value,
                    sources.clauses.clauses[0].value,
                    strict=True,
                )
            )
        elif isinstance(statement, sa.Select) and len(statement.selected_columns) > 1:
            return Result([self.current] if self.current else [])
        return Result()


async def _serve(
    monkeypatch: pytest.MonkeyPatch,
    writer: _Writer,
    *,
    seen: set[worker.Watch],
    inputs: set[worker.Watch],
    allowed: bool = True,
    request: tuple[Any, ...] = _REQUEST,
) -> None:
    """Read one snapshot with a checked empty page or a refused trial set."""
    live = benchmark(visibility="public")
    held = scores.HeldRounds.capture(header(live))
    reader = Session(
        executes=[[], [request], seen, inputs],
        gets={(CustomBenchmark, live.benchmark_id): live},
    )
    checked = AsyncMock(
        return_value=(
            held,
            scores.CustomBenchmarkRounds([], 0, []).page(live.benchmark_id, None, 0),
        )
        if allowed
        else "rounds_viewer"
    )
    monkeypatch.setattr(scores, "checked_stored_rounds", checked)
    factory = MagicMock()
    factory.begin.side_effect = [nullcontext(reader), nullcontext(writer)]
    await worker._serve_rounds(factory, live.benchmark_id)
    if inputs - seen or not request[1] or request[2] is None:
        checked.assert_not_awaited()


@pytest.mark.parametrize(
    ("case", "priorities"),
    [
        ("covered", [1, 2, 3, 4]),
        ("archive", [1, 2, 3]),
        ("share revoked", [1, 2, 4]),
        ("personal org", [1, 2, 3]),
        ("owner lost membership", [2, 3, 4]),
        ("private evidence", [1, 2]),
        ("extra run", [1]),
        ("unknown coverage", [1]),
        ("omission", [1]),
        ("inactive owner", []),
        ("new request", []),
        ("public refused", [1, 2, 3, 4]),
    ],
)
async def test_private_page_proves_each_audience_before_publication(
    monkeypatch: pytest.MonkeyPatch, case: str, priorities: list[int]
) -> None:
    """A private or public-proof-failed page keeps only independently proven readers."""
    org = uuid4()
    public = case == "public refused"
    private = benchmark(
        visibility="public" if public else "private",
        organization_id=org,
        archived_at=AT if case == "archive" else None,
    )
    bid = private.benchmark_id
    stored = header(
        private,
        coverage_group_ids=[],
        coverage_group_revisions=[],
        coverage_omissions={},
    )
    request = (41, public, 17, AT)
    missing = uuid4()
    watches = {("organization", org), ("user", uuid4())}
    reader = Session(
        executes=[
            [],
            [request],
            watches,
            watches,
            [(case != "share revoked", case != "personal org")],
            []
            if case == "extra run"
            else [
                proof(
                    valid=case != "unknown coverage",
                    omissions={str(uuid4()): [str(missing)]}
                    if case == "omission"
                    else {},
                )
            ],
        ],
        gets={
            (CustomBenchmark, bid): private,
            (StoredBenchmarkRounds, bid): stored,
            (User, OWNER.user_id): User(
                user_id=OWNER.user_id,
                role=OWNER.role,
                is_active=case != "inactive owner",
            ),
        },
        scalar=[False, case == "extra run"],
        scalars=[[], *([[missing]] if case == "omission" else []), ["reader"]],
    )
    held = scores.HeldRounds.capture(stored)
    page = scores.CustomBenchmarkRounds([], 0, [], stale=True).page(bid, None, 0)

    async def check(
        session: object,
        target: CustomBenchmark,
        viewer: Principal,
        *,
        limit: int | None,
    ) -> Any:
        """Expose the held page according to the viewer's minimum rights."""
        assert limit is None
        if viewer.user_id == OWNER.user_id:
            allowed = case != "owner lost membership"
        elif viewer.is_admin:
            allowed = True
        elif isinstance(viewer, AudiencePrincipal):
            allowed = case != "private evidence" and (
                (viewer.granted_benchmark_id, viewer.member_organization_id)
                in ((bid, None), (None, org))
            )
        else:
            allowed = False
        return (held, page) if allowed else "rounds_viewer"

    monkeypatch.setattr(scores, "checked_stored_rounds", check)
    writer = _Writer((42, public, 17, AT) if case == "new request" else request)
    factory = MagicMock()
    factory.begin.side_effect = [nullcontext(reader), nullcontext(writer)]
    await worker._serve_rounds(factory, bid)
    if case == "new request":
        assert not writer.deleted
    else:
        assert writer.deleted == {
            "public_benchmark_rounds",
            "authorized_benchmark_rounds",
            "public_benchmark_round_asks",
        }
    expected = {
        1: (f"user:{OWNER.user_id}", None),
        2: ("audience:evidence", None),
        3: (f"bench:{bid}", None),
        4: (f"org_member:{org}", org),
    }
    assert [(row.priority, row.key, row.organization_id) for row in writer.added] == [
        (priority, *expected[priority]) for priority in priorities
    ]
    for row in writer.added:
        assert isinstance(row, AuthorizedBenchmarkRounds)
        assert (row.benchmark_id, row.generation, row.computed_at, row.request_seq) == (
            bid,
            17,
            AT,
            41,
        )
        assert row.answer["scores_stale"] is True and row.answer["limit"] == 1


async def test_startup_recovers_unserved_headers_after_public_only_drain() -> None:
    """Seed missing and archived pages without replacing pending requests."""
    session = AsyncMock()
    await worker.seed_missing_round_asks(
        MagicMock(begin=MagicMock(return_value=nullcontext(session)))
    )
    insert = parse_one(str(session.execute.await_args.args[0]), read="postgres")
    public, private, missing, deleting, no_header, archived, shared, served = ids = [
        str(uuid4()) for _ in range(8)
    ]
    tables = {
        "custom_benchmarks": [
            {
                "benchmark_id": bid,
                "deletion_started_at": "today" if bid == deleting else None,
                "archived_at": "today" if bid == archived else None,
            }
            for bid in ids
        ],
        "stored_benchmark_rounds": [
            {"benchmark_id": bid} for bid in ids if bid != no_header
        ],
        "public_benchmark_rounds": [{"benchmark_id": public}],
        "authorized_benchmark_rounds": [
            {"benchmark_id": bid, "priority": 1} for bid in (private, shared, served)
        ]
        + [{"benchmark_id": served, "priority": 3}],
        "custom_benchmark_shares": [
            {"benchmark_id": bid, "user_id": "recipient"}
            for bid in (public, shared, served, deleting, no_header)
        ],
    }
    assert set(execute(insert.expression, tables=tables).rows) == {
        (missing,),
        (archived,),
        (shared,),
    }
    assert insert.args["conflict"].args["action"].name == "DO NOTHING"


async def test_new_sources_renew_the_request_before_answering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adding a trial and a family keeps old watches until the next snapshot."""
    old, retained = ("task", uuid4()), ("group", uuid4())
    new = {("trial", uuid4()), ("family", uuid4())}
    writer = _Writer(_REQUEST)
    await _serve(monkeypatch, writer, seen={old, retained}, inputs=new | {retained})
    assert writer.registered == new
    assert writer.renewed and not writer.deleted and not writer.added


async def test_denied_trial_stays_watched_then_empty_page_is_granted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal withdraws the answer, and a later successful check grants zero rows."""
    watches = {("trial", uuid4())}
    denied = _Writer(_REQUEST)
    await _serve(monkeypatch, denied, seen=watches, inputs=watches, allowed=False)
    assert denied.deleted == {
        "public_benchmark_rounds",
        "authorized_benchmark_rounds",
        "public_benchmark_round_asks",
    }
    assert not denied.added and not denied.renewed
    retry = (42, True, 17, AT)
    allowed = _Writer(retry)
    await _serve(monkeypatch, allowed, seen=watches, inputs=watches, request=retry)
    (grant,) = allowed.added
    assert isinstance(grant, PublicBenchmarkRounds)
    assert grant.key == SIGNED_IN_KEY
    assert (grant.generation, grant.computed_at, grant.request_seq) == (17, AT, 42)
    assert grant.answer["benchmark_id"] == str(grant.benchmark_id)
    assert grant.answer["items"] == [] and grant.answer["total"] == 0
    assert allowed.deleted == denied.deleted


@pytest.mark.parametrize("current", [None, (42, True, 17, AT)])
@pytest.mark.parametrize("expanding", [False, True])
async def test_a_competing_worker_or_new_request_wins(
    monkeypatch: pytest.MonkeyPatch, current: tuple[Any, ...] | None, expanding: bool
) -> None:
    """A stale pass cannot register, acknowledge, revoke or grant."""
    writer = _Writer(current)
    inputs = {("job", uuid4())}
    await _serve(
        monkeypatch, writer, seen=set() if expanding else inputs, inputs=inputs
    )
    assert not writer.registered and not writer.renewed
    assert not writer.deleted and not writer.added


@pytest.mark.parametrize(
    "current",
    [
        (41, True, 18, AT),
        (41, True, 17, AT + timedelta(seconds=1)),
        (41, False, 17, AT),
    ],
)
async def test_publication_requires_the_held_generation_time_and_live_scope(
    monkeypatch: pytest.MonkeyPatch, current: tuple[Any, ...]
) -> None:
    """Even an unchanged token cannot grant a different header or a closed page."""
    writer = _Writer(current)
    with pytest.raises(RuntimeError, match="header or scope"):
        await _serve(monkeypatch, writer, seen=set(), inputs=set())
    assert not writer.deleted and not writer.added


@pytest.mark.parametrize("deleted", [(44, None, None, None), (44, None, 17, AT)])
async def test_deletion_retires_the_watches(
    monkeypatch: pytest.MonkeyPatch, deleted: tuple[Any, ...]
) -> None:
    """A deleted benchmark leaves neither a standing grant nor watch debt."""
    writer = _Writer(deleted)
    await _serve(
        monkeypatch, writer, seen={("user", uuid4())}, inputs=set(), request=deleted
    )
    assert writer.deleted == {
        "public_benchmark_rounds",
        "authorized_benchmark_rounds",
        "public_benchmark_round_watches",
        "public_benchmark_round_asks",
    }
    assert not writer.added


async def test_a_failed_read_does_not_starve_another_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Back off on a failed request after making progress on its neighbor."""
    broken, other = uuid4(), uuid4()
    factory = MagicMock(return_value=nullcontext(Session(scalars=[[broken, other]])))
    completed = []

    async def serve(_factory: object, benchmark_id: Any) -> None:
        """Fail one benchmark and let the other complete."""
        if benchmark_id == broken:
            raise RuntimeError("read failed")
        completed.append(benchmark_id)

    monkeypatch.setattr(worker, "_serve_rounds", serve)
    assert await worker.drain_public_round_asks(factory) == (True, True)
    assert completed == [other]


@pytest.mark.parametrize(
    "case", ["outside", "extra", "inactive", "hidden regrade", "common"]
)
async def test_direct_share_recipients_get_only_their_checked_page(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A hidden run rules out a common answer without disqualifying every recipient."""
    private = benchmark()
    bid = private.benchmark_id
    stored = header(private)
    held = scores.HeldRounds.capture(stored)
    accounts = [
        User(
            user_id=uid,
            role=Role.DEV if uid == "operator" else Role.CONTRIBUTOR,
            is_active=True,
        )
        for uid in (OWNER.user_id, "first", "second", "operator")
    ]
    # read_principals filters inactive and tombstoned recipients in its SELECT.
    active = [
        (u, None) for u in accounts if case != "inactive" or u.user_id != "second"
    ]
    reader = Session(
        gets={(User, OWNER.user_id): accounts[0], (StoredBenchmarkRounds, bid): stored},
        scalar=[False, case in ("outside", "extra", "inactive")],
        scalars=[[], [u.user_id for u in accounts]],
        executes=[
            [(True, False)],
            *([[proof()]] if case in ("hidden regrade", "common") else []),
            active,
        ],
    )

    async def check(
        session: object,
        target: CustomBenchmark,
        viewer: Principal,
        *,
        limit: int | None,
    ) -> Any:
        """Model a hidden regrade or an extra run for the second reader."""
        assert limit is None
        if isinstance(viewer, AudiencePrincipal) and case == "hidden regrade":
            return "rounds_viewer"
        if viewer.user_id == "second" and case in ("extra", "hidden regrade"):
            return "rounds_viewer"
        page = scores.CustomBenchmarkRounds(
            [], 0, [], updating=viewer.user_id == "first"
        )
        return held, page.page(bid, None, 0)

    monkeypatch.setattr(scores, "checked_stored_rounds", check)
    grants = await worker._answers(reader, private, worker._Request(41, False, 17, AT))
    expected = {f"user:{OWNER.user_id}": (1, None, False)}
    if case in ("common", "hidden regrade"):
        expected["audience:evidence"] = (2, None, False)
    if case == "common":
        expected[f"bench:{bid}"] = (3, None, False)
    else:
        expected["user:first"] = (3, None, True)
    if case == "outside":
        expected["user:second"] = (3, None, False)
    assert len(grants) == len(expected)
    assert {
        row.key: (row.priority, row.organization_id, row.answer["scores_updating"])
        for row in grants
        if isinstance(row, AuthorizedBenchmarkRounds)
    } == expected
