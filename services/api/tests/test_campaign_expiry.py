"""Unit tests for campaign expiry: at their stored deadlines abandoned starts are
dropped and unbound claims reopen, one campaign per commit, with no database."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Collection
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from selected_reads_support import Reads, bound

from ge_api.services import campaign_expiry
from ge_api.services.campaign_expiry import ABANDONED_AFTER
from ge_api.services.worker_wakes import WorkerWakes

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
#: A claim taken exactly one abandon window ago, which is due now.
DUE = NOW - ABANDONED_AFTER
STARTS = ("campaign_id", "created_at")
CLAIMS = ("campaign_id", "task_id", "join_key", "claimed_at")
TILES = ("task_id", "join_key", "claimed_at", "ordinal")
REOPEN = ("update", "CampaignTask")
DROP = ("delete", "Campaign")
#: The read of the seconds left to the earliest deadline.
WAIT = ("_no_label",)


@pytest.fixture
def adopted(monkeypatch: pytest.MonkeyPatch) -> set[UUID]:
    """The campaigns `adopt_scored` reports carrying a score onto; the expiry's other
    seams record their calls in the session's log, in order with its commits."""
    carried: set[UUID] = set()

    async def lock_campaigns(
        session: Reads, campaigns: Collection[UUID], *, ending: bool = False
    ) -> None:
        """Record the campaign lock."""
        session.log.append(("lock", list(campaigns), ending))

    def note_key_shares(session: Reads, campaigns: Collection[UUID]) -> None:
        """Record the key share the caller's own read took."""
        session.log.append(("key share", list(campaigns)))

    async def follow_new_versions(
        session: Reads, tiles: Collection[tuple[UUID, UUID]]
    ) -> dict[Any, Any]:
        """Record the reopened tiles a newer task version should move."""
        session.log.append(("follow", list(tiles)))
        return {}

    async def adopt_scored(
        session: Reads, campaign_ids: Collection[UUID], *, ordinals: list[int]
    ) -> set[UUID]:
        """Record the outside scores asked for, and report those of *carried*."""
        session.log.append(("adopt", set(campaign_ids), ordinals))
        return set(campaign_ids) & carried

    async def recount_campaigns(
        session: Reads,
        campaign_ids: Collection[UUID],
        *,
        settle: bool,
        comparison_changed: Collection[UUID],
    ) -> None:
        """Record the recount and what it was told changed."""
        session.log.append(
            ("recount", set(campaign_ids), settle, set(comparison_changed))
        )

    for seam in (
        lock_campaigns,
        note_key_shares,
        follow_new_versions,
        adopt_scored,
        recount_campaigns,
    ):
        monkeypatch.setattr(campaign_expiry, seam.__name__, seam)
    return carried


def reopened(session: Reads) -> list[set[Any]]:
    """The campaign and task ids each reopening update binds."""
    return [
        {
            value
            for param in bound(update)
            for value in (param if isinstance(param, list) else [param])
            if isinstance(value, UUID)
        }
        for update in session.asked[REOPEN]
    ]


@pytest.mark.parametrize("settle", [True, False])
async def test_due_starts_and_claims_expire_one_campaign_per_commit(
    adopted: set[UUID], settle: bool
) -> None:
    """Each abandoned start is dropped under its own end lock and commit, then each
    campaign's due claims reopen and recount in their own commit."""
    first, second, holder, other = uuid4(), uuid4(), uuid4(), uuid4()
    a, b, c = uuid4(), uuid4(), uuid4()
    made_first, made_second = DUE - timedelta(minutes=1), DUE - timedelta(minutes=2)
    adopted.add(holder)
    session = Reads(
        {
            STARTS: [[(first, made_first), (second, made_second)]],
            CLAIMS: [
                [(holder, a, "k1", DUE), (holder, b, "k2", DUE), (other, c, None, DUE)]
            ],
            TILES: [
                [(a, "k1", DUE, 0), (b, "k2", DUE, 3)],
                [(c, None, DUE, 7)],
            ],
        },
        scalar=["open", "open"],
    )

    await campaign_expiry.expire_due_campaigns(session, NOW, settle=settle)

    assert session.log == [
        ("lock", [first], True),
        "commit",
        ("lock", [second], True),
        "commit",
        ("key share", [holder]),
        ("follow", [(holder, a), (holder, b)]),
        ("adopt", {holder}, [0, 3]),
        ("recount", {holder}, settle, {holder}),
        "commit",
        ("key share", [other]),
        ("follow", [(other, c)]),
        ("adopt", {other}, [7]),
        ("recount", {other}, settle, set()),
        "commit",
    ]
    # Review finding shown invalid in part: `Reads` answers ignore WHERE clauses, so a
    # not-yet-due row would come back anyway. The cutoff each read binds is pinned
    # instead; the direction of its comparison is SQL text only (STA-264).
    assert set(bound(session.asked[STARTS][0])) == {"starting", DUE}
    assert set(bound(session.asked[CLAIMS][0])) == {"open", DUE}
    observed = {first, second, made_first, made_second, DUE, "starting"}
    assert [observed & set(bound(drop)) for drop in session.asked[DROP]] == [
        {first, made_first, DUE, "starting"},
        {second, made_second, DUE, "starting"},
    ]
    assert [DUE in bound(tiles) for tiles in session.asked[TILES]] == [True, True]
    assert reopened(session) == [{holder, a, b}, {other, c}]


async def test_a_reopened_claim_clears_its_holder_as_of_now(adopted: set[UUID]) -> None:
    """The reopening write puts the tile back open with no holder, stamped now."""
    campaign, tile = uuid4(), uuid4()
    session = Reads({TILES: [[(tile, "k1", DUE, 2)]]}, scalar=["filling"])

    await campaign_expiry._expire_claims(session, campaign, {tile: ("k1", DUE)}, NOW)

    (update,) = session.asked[REOPEN]
    values = update.compile().params
    assert values["state"] == "open"
    assert values["updated_at"] == NOW
    holder = ("contributor_user_id", "group_id", "join_key", "claimed_at", "job_id")
    assert all(values[column] is None for column in holder)


async def test_a_campaign_deleted_meanwhile_reads_no_tiles(adopted: set[UUID]) -> None:
    """A campaign that is gone by the time its lock is asked ends the pass for it."""
    tile = uuid4()
    session = Reads({TILES: [[(tile, "k1", DUE, 0)]]}, scalar=[None])

    await campaign_expiry._expire_claims(session, uuid4(), {tile: ("k1", DUE)}, NOW)

    assert session.log == []
    assert session.asked[TILES] == []
    assert session.asked[REOPEN] == []


@pytest.mark.parametrize(
    "now_holding",
    [("k2", DUE), ("k1", DUE + timedelta(seconds=1))],
    ids=["another join", "claimed again"],
)
async def test_a_claim_taken_again_since_the_sweep_read_it_stays_held(
    adopted: set[UUID], now_holding: tuple[str, datetime]
) -> None:
    """Only the generation the sweep saw expires: a tile another join or a later claim
    took since then keeps its holder, and nothing is recounted."""
    campaign, tile = uuid4(), uuid4()
    session = Reads({TILES: [[(tile, *now_holding, 0)]]}, scalar=["open"])

    await campaign_expiry._expire_claims(session, campaign, {tile: ("k1", DUE)}, NOW)

    assert session.log == [("key share", [campaign])]
    assert session.asked[REOPEN] == []


async def test_an_ended_campaign_reopens_its_claims_but_takes_no_outside_score(
    adopted: set[UUID],
) -> None:
    """An ended campaign's unbound tiles go back open, and only a live one carries an
    outside score onto them; its recount names no changed comparison."""
    campaign, kept, expired = uuid4(), uuid4(), uuid4()
    adopted.add(campaign)
    stamps = {kept: ("k1", DUE), expired: ("k2", DUE)}
    session = Reads(
        {TILES: [[(kept, "k9", DUE, 1), (expired, "k2", DUE, 4)]]}, scalar=["ended"]
    )

    await campaign_expiry._expire_claims(session, campaign, stamps, NOW, settle=False)

    assert session.log == [
        ("key share", [campaign]),
        ("follow", [(campaign, expired)]),
        ("recount", {campaign}, False, set()),
    ]
    assert reopened(session) == [{campaign, expired}]


@pytest.mark.parametrize(
    ("seconds", "delay"),
    [(None, None), (Decimal("-4.5"), 0.0), (Decimal("90.25"), 90.25)],
    ids=["nothing pending", "overdue", "ahead"],
)
async def test_the_next_wait_is_the_earliest_deadline_and_never_negative(
    seconds: Decimal | None, delay: float | None
) -> None:
    """With no deadline stored the loop waits only for a notice; an overdue deadline
    runs at once."""
    session = Reads({}, scalar=[seconds])

    assert await campaign_expiry._next_delay(session) == delay
    # Review finding shown invalid in part: `Reads` answers do not run the query, so
    # taking the later of the two deadlines differs only in SQL text (STA-264). Both
    # deadline sources' states and the abandon window the read adds are pinned.
    assert set(bound(session.asked[WAIT][0])) == {"starting", "open", ABANDONED_AFTER}


class Down(Reads):
    """A session whose database refuses every statement."""

    async def execute(self, statement: Any, *_args: object) -> Any:
        """Refuse *statement*, as a dropped connection does."""
        raise OSError("connection refused")


def sessions(*queued: Reads) -> Callable[[], Any]:
    """A session factory handing out *queued* in order, one per pass."""
    pending = list(queued)

    @asynccontextmanager
    async def factory() -> AsyncIterator[Reads]:
        """The next queued session."""
        yield pending.pop(0)

    return factory


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """The backoffs and idle waits the loop asks for; the first idle wait stops it."""
    seen: dict[str, list[Any]] = {"rests": [], "delays": []}

    async def rest(_stop: asyncio.Event, seconds: float) -> None:
        """Record the backoff and go on at once."""
        seen["rests"].append(seconds)

    async def wait_for_change(
        _changed: asyncio.Event, stop: asyncio.Event, delay: float | None
    ) -> None:
        """Record the idle wait's deadline, then stop the loop."""
        seen["delays"].append(delay)
        stop.set()

    async def database_now(_session: object) -> datetime:
        """The database's clock."""
        return NOW

    monkeypatch.setattr(campaign_expiry, "rest", rest)
    monkeypatch.setattr(campaign_expiry, "wait_for_change", wait_for_change)
    monkeypatch.setattr(campaign_expiry, "database_now", database_now)
    return seen


async def test_a_failed_pass_backs_off_doubling_then_waits_for_the_next_deadline(
    monkeypatch: pytest.MonkeyPatch,
    waits: dict[str, list[Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Each failed pass is logged and retried after a doubling backoff; a clean pass
    then waits until the earliest stored deadline."""
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(campaign_expiry, "worker_wakes", wakes)
    factory = sessions(Down({}), Down({}), Reads({}, scalar=[Decimal("42")]))

    await asyncio.wait_for(
        campaign_expiry.campaign_expiries(factory, asyncio.Event()), 1
    )

    assert waits == {"rests": [1.0, 2.0], "delays": [42.0]}
    assert caplog.messages.count("campaign expiry pass failed") == 2


async def test_failed_pass_backoff_respects_its_ceiling(
    monkeypatch: pytest.MonkeyPatch,
    waits: dict[str, list[Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Repeated failed passes respect the configured maximum retry delay."""
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(campaign_expiry, "worker_wakes", wakes)
    # Code rule 11 treats failure backoff as a wait. A synthetic ceiling exercises
    # the clamp independently of the shared production delay.
    monkeypatch.setattr(campaign_expiry, "LAST_BACKOFF_SECONDS", 3.0)
    stop = asyncio.Event()

    async def stop_after_fourth_failure(stop: asyncio.Event, seconds: float) -> None:
        """Record a backoff and stop after the fourth failure."""
        waits["rests"].append(seconds)
        if len(waits["rests"]) == 4:
            stop.set()

    monkeypatch.setattr(campaign_expiry, "rest", stop_after_fourth_failure)
    factory = sessions(*(Down({}) for _ in range(4)))

    await asyncio.wait_for(campaign_expiry.campaign_expiries(factory, stop), 1)

    assert waits == {"rests": [1.0, 2.0, 3.0, 3.0], "delays": []}
    assert caplog.messages.count("campaign expiry pass failed") == 4


async def test_failed_pass_backoff_resets_after_a_clean_pass(
    monkeypatch: pytest.MonkeyPatch,
    waits: dict[str, list[Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A successful pass resets the next failed pass to a one-second backoff."""
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(campaign_expiry, "worker_wakes", wakes)
    stop = asyncio.Event()

    async def stop_after_second_failure(stop: asyncio.Event, seconds: float) -> None:
        """Record a backoff and stop after the second failure."""
        waits["rests"].append(seconds)
        if len(waits["rests"]) == 2:
            stop.set()

    async def continue_after_clean_pass(
        _changed: asyncio.Event, _stop: asyncio.Event, delay: float | None
    ) -> None:
        """Record the successful pass's deadline and continue immediately."""
        waits["delays"].append(delay)

    monkeypatch.setattr(campaign_expiry, "rest", stop_after_second_failure)
    monkeypatch.setattr(campaign_expiry, "wait_for_change", continue_after_clean_pass)
    factory = sessions(Down({}), Reads({}, scalar=[Decimal("42")]), Down({}))

    await asyncio.wait_for(campaign_expiry.campaign_expiries(factory, stop), 1)

    assert waits == {"rests": [1.0, 1.0], "delays": [42.0]}
    assert caplog.messages.count("campaign expiry pass failed") == 2


async def test_with_no_change_listener_the_loop_reads_nothing_and_waits(
    monkeypatch: pytest.MonkeyPatch, waits: dict[str, list[Any]]
) -> None:
    """Without its change listener the loop opens no session and waits with no
    deadline, so it never sweeps on a timer."""
    monkeypatch.setattr(campaign_expiry, "worker_wakes", WorkerWakes())

    await asyncio.wait_for(
        campaign_expiry.campaign_expiries(sessions(), asyncio.Event()), 1
    )

    assert waits == {"rests": [], "delays": [None]}
