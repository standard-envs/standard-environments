"""Unit tests for a campaign's carried scores, follows, start, join and end, with no
database."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import ADMIN, OWNER, Result
from selected_reads_support import Reads, asked, bound

# Review finding shown invalid: 19 modules in tests/ import another test module's
# helpers, so these follow that idiom (CLAUDE.md Code 1).
from test_campaign_claims import VERSION, join
from test_campaigns import launch

from ge_api.db.tables import Campaign, RunGroup, Trial, TrialOutcome, User
from ge_api.schemas import (
    CampaignJoinRequest,
    CampaignStartRequest,
    RunGroupLaunchRequest,
)
from ge_api.services import (
    campaign_comparison,
    campaigns,
    custom_benchmarks,
    score_projection,
)
from ge_api.services.campaign_cells import LIVE_STATUSES, contributor_ref
from ge_api.services.campaign_source import CampaignSource
from ge_api.services.evaluation_config import judge_identity
from ge_api.services.run_groups import RunGroupForbidden
from ge_core.harbor.harness_releases import UNPINNED_VERSION
from ge_core.ports.identity import Principal

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
JUDGE: dict[str, str] = {}
#: How a trial records `JUDGE`, and a judge a campaign on `JUDGE` never counts.
GRADED = judge_identity(JUDGE)
OTHER_JUDGE = judge_identity({"REWARDKIT_MODEL": "anthropic/claude-opus-5-5"})

# What each statement asks, as `Reads` keys it.
MEMBERS = ("task_id", "ordinal", "task_name")
OUTCOMES = asked(
    sa.select(
        TrialOutcome.trial_id,
        TrialOutcome.job_id,
        TrialOutcome.score_reward,
        TrialOutcome.finished_at,
        TrialOutcome.contributor_user_id,
        User.display_name,
        Trial.evaluation_config["agent_options"],
        Trial.evaluation_config["judge"],
    )
)[0]
TILE = ("task_id",)
STATUS = ("status",)
GROUP = ("group_id",)
TILES = ("insert", "CampaignTask")
TOTAL = ("update", "Campaign")
GROUPS = ("RunGroup",)
LIVE = ("Campaign",)
#: An unlabeled exists read: whether a join landed, or whether someone else joined.
EXISTS = ("_no_label",)


def outcome(
    trial_id: UUID,
    *,
    reward: float = 1.0,
    user: str = "u-ada",
    name: str | None = "Ada",
    options: dict[str, Any] | None = None,
    judge: dict[str, str] = GRADED,
    minutes: int = 0,
) -> tuple[Any, ...]:
    """One scored trial as `_carry_rows` reads it, finished *minutes* after `NOW`."""
    finished = NOW + timedelta(minutes=minutes)
    return (trial_id, uuid4(), reward, finished, user, name, options or {}, judge)


async def carry_rows(
    session: Reads,
    covered: list[tuple[UUID, UUID]],
    campaign_id: UUID,
    version: str = "0.156.0",
) -> dict[UUID, dict[str, Any]]:
    """`_carry_rows` for a codex campaign at *version* with no options on `JUDGE`."""
    source = CampaignSource(dataset_id=uuid4())
    return await campaigns._carry_rows(
        session, campaign_id, source, covered, "codex", version, {}, JUDGE
    )


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The calls into other modules a carry, start, join or end makes, each logged on
    the session; `finished` holds finished tiles, `while_locked` a racing commit."""
    state = SimpleNamespace(finished=set(), while_locked=lambda: None, locked=False)

    async def returned_finished_tiles(
        session: Reads, tiles: Collection[tuple[UUID, UUID]]
    ) -> dict[Any, Any]:
        """Record the tiles checked; those in `finished` hold their group's score."""
        session.log.append(("finished?", list(tiles)))
        return {tile: {} for tile in tiles if tile in state.finished}

    def note_key_shares(session: Reads, campaign_ids: Collection[UUID]) -> None:
        """Record the key share the caller's own read took."""
        session.log.append(("key share", list(campaign_ids)))

    async def request_group_cancel(session: Reads, group: RunGroup) -> None:
        """Record the group whose cancel an end asked for."""
        session.log.append(("cancel", group.group_id))

    async def project_before_locks(session: Reads) -> None:
        """Record the projection an end runs before its locks."""
        session.log.append("project")

    async def follow_closed(
        session: Reads, benchmark_id: UUID, extra: Collection[UUID] = ()
    ) -> None:
        """Record the closed benchmark followed and the campaigns locked with it."""
        session.log.append(("follow", benchmark_id, list(extra)))

    async def lock_campaigns(
        session: Reads, ids: Collection[UUID], *, ending: bool = False
    ) -> None:
        """Record the lock; the commit it waited behind is now in the database."""
        session.log.append(("lock", list(ids), ending))
        state.locked = True

    async def refresh(session: Reads, row: Any) -> None:
        """Record a refresh of *row*; after the lock it reads the commit `while_locked`
        made, which a row not refreshed never sees."""
        session.refreshed.append(row)
        if state.locked:
            state.while_locked()

    monkeypatch.setattr(Reads, "refresh", refresh)
    monkeypatch.setattr(campaigns, "returned_finished_tiles", returned_finished_tiles)
    monkeypatch.setattr(campaigns, "note_key_shares", note_key_shares)
    monkeypatch.setattr(campaigns, "request_group_cancel", request_group_cancel)
    monkeypatch.setattr(campaigns, "lock_campaigns", lock_campaigns)
    monkeypatch.setattr(score_projection, "project_before_locks", project_before_locks)
    monkeypatch.setattr(custom_benchmarks, "follow_closed", follow_closed)
    return state


def campaign(status: str = "open", started_by: str = OWNER.user_id) -> Campaign:
    """A campaign row as an end reads it, started by *started_by*."""
    return Campaign(campaign_id=uuid4(), status=status, started_by=started_by)


def group(campaign_row: Campaign) -> RunGroup:
    """A run group joined to *campaign_row*."""
    return RunGroup(group_id=uuid4(), campaign_id=campaign_row.campaign_id)


async def test_a_carry_keeps_each_tasks_first_score_on_the_campaigns_setup() -> None:
    """A task keeps the earliest score by finish time on the campaign's options and
    judge; other options or judges, and tasks the campaign lacks, are left."""
    campaign_id, a, b, unlisted = uuid4(), uuid4(), uuid4(), uuid4()
    judged, optioned, first, later, unnamed, outside = (uuid4() for _ in range(6))
    session = Reads(
        {
            MEMBERS: [[(a, 0, "alpha"), (b, 3, "beta")]],
            OUTCOMES: [
                [
                    outcome(judged, judge=OTHER_JUDGE),
                    outcome(optioned, options={"reasoning_effort": "high"}),
                    outcome(first, reward=0.5, minutes=1),
                    outcome(later, minutes=2),
                    outcome(unnamed, user="u-bo", name=None, minutes=3),
                    outcome(outside, minutes=4),
                ]
            ],
        }
    )
    covered = [(a, judged), (a, optioned), (a, first), (a, later), (b, unnamed)]

    tiles = await carry_rows(session, [*covered, (unlisted, outside)], campaign_id)

    ordered = str(session.asked[OUTCOMES][0])
    by = f"{TrialOutcome.finished_at.expression}, {TrialOutcome.trial_id.expression}"
    assert f"ORDER BY {by}" in ordered
    assert set(tiles) == {a, b}
    picked = tiles[a]
    assert (picked["trial_id"], picked["reward"]) == (first, 0.5)
    assert (picked["ordinal"], picked["task_name"], picked["state"]) == (
        0,
        "alpha",
        "finished",
    )
    assert picked["finished_at"] == NOW + timedelta(minutes=1)
    assert picked["contributor_user_id"] == "u-ada"
    assert picked["contributor_ref"] == contributor_ref(campaign_id, "u-ada")
    assert picked["contributor_label"] == "Ada"
    assert tiles[b]["trial_id"] == unnamed
    assert tiles[b]["contributor_label"] == "Contributor"
    assert tiles[b]["contributor_ref"] == contributor_ref(campaign_id, "u-bo")


@pytest.mark.parametrize(
    ("version", "any_release"), [("0.156.0", False), (UNPINNED_VERSION, True)]
)
async def test_a_carry_reads_its_own_release_or_any_when_unpinned(
    version: str, any_release: bool
) -> None:
    """A pinned campaign's carry admits only scores on its release; an unpinned one
    admits a score on any release its trial recorded."""
    task = uuid4()
    session = Reads({MEMBERS: [[(task, 0, "alpha")]], OUTCOMES: [[]]})

    await carry_rows(session, [(task, uuid4())], uuid4(), version)

    where = session.asked[OUTCOMES][0].whereclause
    (releases,) = (c for c in where.clauses if "harness_version" in bound(c))
    assert bound(releases) == [any_release, "harness_version", version]


async def test_a_carry_with_no_covered_task_reads_nothing() -> None:
    """A round that scored no task gives no tiles and asks the database nothing."""
    session = Reads({})

    assert await carry_rows(session, [], uuid4()) == {}
    assert dict(session.asked) == {}


async def test_a_carry_fills_open_tiles_in_ordinal_batches_past_its_own_finished_ones(
    seams: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tiles are written by ordinal, one batch per `_CARRY_BATCH`, never over a tile
    its own group finished, and the carry counts the rows the upserts wrote."""
    monkeypatch.setattr(campaigns, "_CARRY_BATCH", 1)
    campaign_id, a, b, own = uuid4(), uuid4(), uuid4(), uuid4()
    ta, tb, town = uuid4(), uuid4(), uuid4()
    seams.finished = {(campaign_id, own)}
    session = Reads(
        {
            MEMBERS: [[(a, 5, "alpha"), (b, 1, "beta"), (own, 3, "own")]],
            OUTCOMES: [[outcome(ta), outcome(tb), outcome(town)]],
            TILES: [Result([], rowcount=1), Result([], rowcount=0)],
        }
    )

    filled = await campaigns._carry(
        session,
        campaign_id,
        CampaignSource(dataset_id=uuid4()),
        [(a, ta), (b, tb), (own, town)],
        "codex",
        "0.156.0",
        {},
        JUDGE,
    )

    assert filled == 1
    writes = [bound(statement) for statement in session.asked[TILES]]
    assert [tb in values for values in writes] == [True, False]
    assert [ta in values for values in writes] == [False, True]
    assert not any(town in values for values in writes)
    assert "open" in writes[0]


async def test_a_sweep_carry_skips_a_tile_another_transaction_wrote(
    seams: SimpleNamespace,
) -> None:
    """With `skip_locked`, the carry gives a tile it locked the open-only upsert, leaves
    one another transaction holds and wrote, and inserts a missing one if still new."""
    campaign_id, locked, taken, missing = uuid4(), uuid4(), uuid4(), uuid4()
    tl, tt, tm = uuid4(), uuid4(), uuid4()
    session = Reads(
        {
            MEMBERS: [[(locked, 0, "l"), (taken, 1, "t"), (missing, 2, "m")]],
            OUTCOMES: [[outcome(tl), outcome(tt), outcome(tm)]],
            # Per tile: its skip-locked read, then (when unlocked) whether it exists.
            TILE: [locked, None, taken, None, None],
            TILES: [Result([], rowcount=1), Result([], rowcount=1)],
        }
    )

    filled = await campaigns._carry(
        session,
        campaign_id,
        CampaignSource(dataset_id=uuid4()),
        [(locked, tl), (taken, tt), (missing, tm)],
        "codex",
        "0.156.0",
        {},
        JUDGE,
        skip_locked=True,
    )

    assert filled == 2
    upsert, insert = (bound(statement) for statement in session.asked[TILES])
    assert tl in upsert and "open" in upsert
    assert tm in insert and "open" not in insert
    assert len(session.asked[TILE]) == 5


@pytest.mark.parametrize(("pinned", "updated"), [(10, False), (12, True)])
async def test_a_community_campaign_pins_its_members_and_stores_their_count(
    seams: SimpleNamespace, pinned: int, updated: bool
) -> None:
    """A start copies the benchmark's members onto the campaign and keeps the count it
    copied, writing the campaign's total only when the members changed it."""
    here = join(task_total=10)
    session = Reads({STATUS: ["starting"], TILES: [Result([], rowcount=pinned)]})

    pinned_join = await campaigns._pinned(session, here, uuid4())

    assert pinned_join.task_total == pinned
    assert session.log == [("key share", [here.campaign_id])]
    writes = session.asked.get(TOTAL, [])
    assert len(writes) == int(updated)
    if updated:
        assert pinned in bound(writes[0])


async def test_a_community_campaign_with_no_members_is_refused(
    seams: SimpleNamespace,
) -> None:
    """A benchmark whose members are all gone has nothing to run."""
    session = Reads({STATUS: ["starting"], TILES: [Result([], rowcount=0)]})

    with pytest.raises(campaigns.CampaignRefused, match="this benchmark has no tasks"):
        await campaigns._pinned(session, join(), uuid4())
    assert TOTAL not in session.asked


async def test_a_key_with_no_group_replays_nothing() -> None:
    """A join key no run group holds is a new join, not a replay."""
    here = join()
    session = Reads({GROUP: [None]})

    assert await campaigns._replay(session, here, OWNER) is None
    assert here.campaign_id in bound(session.asked[GROUP][0])
    assert ("count", "max") not in session.asked


@pytest.mark.parametrize(
    ("effort", "options"),
    [
        (None, {"web_search": "on"}),
        ("high", {"web_search": "on", "reasoning_effort": "high"}),
    ],
)
def test_a_locked_setup_records_its_reasoning_level_as_its_harness_option(
    effort: str | None, options: dict[str, str]
) -> None:
    """A trial records a setup's reasoning level under its harness's own option."""
    setup = {
        "harness": "codex",
        "options": {"web_search": "on"},
        "reasoning_effort": effort,
    }

    assert campaigns._locked_options(setup) == options


@pytest.mark.parametrize(
    ("principal", "status", "starter", "others", "may"),
    [
        (ADMIN, "open", "u-bo", None, True),
        (OWNER, "filling", OWNER.user_id, None, True),
        (OWNER, "filling", "u-bo", None, False),
        (OWNER, "open", OWNER.user_id, False, True),
        (OWNER, "open", OWNER.user_id, True, False),
        (OWNER, "open", "u-bo", None, False),
    ],
)
async def test_an_admin_or_a_starter_while_filling_or_alone_may_end_a_campaign(
    principal: Principal, status: str, starter: str, others: bool | None, may: bool
) -> None:
    """An admin may end any campaign; its starter may end it while it fills or while
    nobody else joined, and only that last check reads, naming campaign and starter."""
    here = campaign(status, starter)
    session = Reads({EXISTS: [] if others is None else [others]})

    assert await campaigns._may_end(session, here, principal) is may
    reads = session.asked.get(EXISTS, [])
    assert len(reads) == int(others is not None)
    if reads:
        assert {here.campaign_id, OWNER.user_id} <= set(bound(reads[0]))


async def test_ending_a_missing_campaign_is_not_found() -> None:
    """An end names a campaign that must exist."""
    with pytest.raises(campaigns.CampaignNotFound):
        await campaigns.end_campaign(Reads({}), ADMIN, uuid4())


async def test_a_contributor_who_did_not_start_a_campaign_cannot_end_it(
    seams: SimpleNamespace,
) -> None:
    """Their end is refused before any group is cancelled or campaign locked."""
    here = campaign(started_by="u-bo")
    session = Reads({}, gets={(Campaign, here.campaign_id): here})

    with pytest.raises(RunGroupForbidden):
        await campaigns.end_campaign(session, OWNER, here.campaign_id)
    assert session.log == []


@pytest.mark.parametrize(
    ("status", "raced"), [("ended", False), ("open", True), ("open", False)]
)
async def test_an_admin_ends_a_live_campaign_unless_it_closed_first(
    seams: SimpleNamespace, status: str, raced: bool
) -> None:
    """A campaign no longer live is refused, whether it ended before the call or while
    the end waited for its lock; a live one ends."""
    here = campaign(status)
    if raced:
        seams.while_locked = lambda: setattr(here, "status", "ended")
    session = Reads(
        {GROUPS: [[]], EXISTS: [False]}, gets={(Campaign, here.campaign_id): here}
    )

    if status != "open" or raced:
        with pytest.raises(campaigns.CampaignRefused, match="this campaign is ended"):
            await campaigns.end_campaign(session, ADMIN, here.campaign_id)
        assert here.ended_at is None
    else:
        await campaigns.end_campaign(session, ADMIN, here.campaign_id)
        assert here.status == "ended"
    assert ("lock" in str(session.log)) is (status == "open")


async def test_an_end_cancels_each_group_then_locks_and_ends_the_still_live_campaigns(
    seams: SimpleNamespace,
) -> None:
    """Groups are cancelled and the queue projected before the campaign locks; under
    the lock a campaign another end closed is left and each live one ends."""
    first, second = campaign(), campaign()
    first.starter_may_end = True
    groups = [group(first), group(second)]
    seams.while_locked = lambda: setattr(second, "status", "ended")
    session = Reads({GROUPS: [groups], EXISTS: [False]})

    ended = await campaigns._end(session, [first, second])

    assert ended == [first]
    ids = [first.campaign_id, second.campaign_id]
    cancels = [("cancel", g.group_id) for g in groups]
    assert session.log == [*cancels, "project", ("lock", ids, True)]
    assert (first.status, first.starter_may_end) == ("ended", False)
    assert first.ended_at is not None and first.ended_at == first.updated_at
    assert second.ended_at is None
    assert ids in bound(session.asked[GROUPS][0])
    assert [g.group_id for g in groups] in bound(session.asked[EXISTS][0])


async def test_an_end_a_join_overtook_is_refused_and_ends_nothing(
    seams: SimpleNamespace,
) -> None:
    """A group that joined after the cancels were read would outlive the end."""
    here = campaign()
    session = Reads({GROUPS: [[]], EXISTS: [True]})

    with pytest.raises(campaigns.CampaignRefused, match="a join landed"):
        await campaigns._end(session, [here])
    assert (here.status, here.ended_at) == ("open", None)


async def test_a_starter_is_rechecked_under_the_lock(seams: SimpleNamespace) -> None:
    """A filling campaign that opened, and was joined, while its starter's end waited
    for the lock is no longer theirs to end."""
    here = campaign("filling")
    seams.while_locked = lambda: setattr(here, "status", "open")
    session = Reads({GROUPS: [[]], EXISTS: [True]})

    with pytest.raises(RunGroupForbidden):
        await campaigns._end(session, [here], OWNER)
    assert here.ended_at is None


@pytest.mark.parametrize("live", [True, False])
async def test_closing_a_benchmark_ends_its_live_campaigns_and_follows_its_carries(
    seams: SimpleNamespace, live: bool
) -> None:
    """A closed benchmark ends its live campaigns, following its carries in place of the
    projection, locking the touched campaigns; with none live the follow still runs."""
    benchmark, here = uuid4(), campaign()
    session = Reads({LIVE: [[here] if live else []], GROUPS: [[]], EXISTS: [False]})

    await campaigns.end_benchmark_campaigns(session, benchmark)

    ids = [here.campaign_id] if live else []
    locks = [("lock", ids, True)] if live else []
    assert session.log == [("follow", benchmark, ids), *locks]
    assert here.status == ("ended" if live else "open")
    params = bound(session.asked[LIVE][0])
    assert benchmark in params and list(LIVE_STATUSES) in params


async def test_follow_tiles_insert_one_batch_at_a_time_and_return_the_rows_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prepared tiles go in one insert per `_CARRY_BATCH`, each sending only its own
    rows, and the follow learns every tile any insert wrote."""
    monkeypatch.setattr(campaigns, "_CARRY_BATCH", 2)
    rows = [
        {"campaign_id": uuid4(), "task_id": uuid4(), "ordinal": n, "state": "finished"}
        for n in range(3)
    ]
    written = [(row["campaign_id"], row["task_id"]) for row in rows]
    session = Reads({TILES: [Result(written[:1]), Result(written[2:])]})

    inserted = await campaigns.insert_follow_tiles(session, rows)

    assert inserted == {written[0], written[2]}
    first, second = (bound(statement) for statement in session.asked[TILES])
    assert [row["task_id"] in first for row in rows] == [True, True, False]
    assert [row["task_id"] in second for row in rows] == [False, False, True]


@pytest.mark.parametrize(
    ("locked", "fields", "keeps"),
    [
        (None, {}, True),
        (None, {"agent_options": {"max_turns": 5}}, True),
        ("high", {}, False),
        (None, {"model_effort": "low"}, False),
        (None, {"agent_options": {"reasoning_effort": "low"}}, False),
    ],
)
def test_a_join_naming_no_level_keeps_the_default_its_campaign_ran_at(
    locked: str | None, fields: dict[str, Any], keeps: bool
) -> None:
    """A join naming no level on a campaign locked at the CLI's default keeps it; a
    level on the campaign or the join leaves the join as sent."""
    run = launch(**fields)

    kept = campaigns._kept_default(
        Campaign(harness="codex", reasoning_effort=locked), run
    )

    assert kept.keeps_default_effort is keeps
    assert (kept is run) is (not keeps)
    assert run.keeps_default_effort is False


class Primed(Exception):
    """Stops a join at its price primer, past every refusal it makes before a lock."""


def joined(status: str = "open", version: str = VERSION) -> Campaign:
    """A dataset campaign of codex on openai/gpt-5.5 at *version*, locked at high."""
    return Campaign(
        campaign_id=uuid4(),
        dataset_id=uuid4(),
        status=status,
        task_total=10,
        harness="codex",
        harness_version=version,
        provider="openai",
        model="gpt-5.5",
        reasoning_effort="high",
    )


@pytest.fixture
def joining(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A join's replay and credential check, logged on the session; `replayed` is what a
    repeat returns, and `primed` holds the primer's arguments."""
    state = SimpleNamespace(replayed=None, primed=[])

    async def replay(
        session: Reads, join: campaigns._Join, principal: Principal
    ) -> Any:
        """Record the key replayed; `replayed` is a repeat's earlier answer."""
        session.log.append(("replay", join.key))
        return state.replayed

    async def checked(
        session: Reads, principal: Principal, run: RunGroupLaunchRequest, target: str
    ) -> None:
        """Record the model the credential and target checks were asked about."""
        session.log.append(("checked", target))

    monkeypatch.setattr(campaigns, "_replay", replay)
    monkeypatch.setattr(campaigns, "_refuse_unsupported", checked)
    return state


async def unlaunched(*_: Any) -> Any:
    """The launch, which the claim seam stands in for, so nothing calls it."""
    raise AssertionError("the claim seam launches")


async def enter(
    session: Reads,
    joining: SimpleNamespace,
    campaign_id: UUID,
    run: RunGroupLaunchRequest | None = None,
) -> Any:
    """Join ordinals 0 to 4 of *campaign_id* with *run*, stopping at the primer."""
    body = CampaignJoinRequest(
        from_ordinal=0, to_ordinal=4, idempotency_key="join-2", run=run or launch()
    )

    async def prime(
        run: RunGroupLaunchRequest | None,
        filling: bool,
        can_price: Callable[[], Awaitable[bool]] | None,
    ) -> None:
        """Record what the primer was given, and stop a join it would price."""
        joining.primed.append((run, filling, can_price))
        if run is not None:
            raise Primed

    return await campaigns.join_campaign(
        session, OWNER, campaign_id, body, launch=unlaunched, prime=prime
    )


async def test_joining_a_campaign_the_reader_cannot_see_is_not_found(
    joining: SimpleNamespace,
) -> None:
    """A campaign the read finds no row for is not found, before any replay."""
    campaign_id = uuid4()
    session = Reads({})

    with pytest.raises(campaigns.CampaignNotFound):
        await enter(session, joining, campaign_id)
    assert campaign_id in bound(session.asked[LIVE][0])
    assert session.log == []


async def test_a_repeated_join_returns_its_group_even_after_the_campaign_closed(
    joining: SimpleNamespace,
) -> None:
    """A key that already joined gets its group back, with nothing primed to price,
    before the campaign's status or the run is checked."""
    here = joined("ended")
    joining.replayed = "replayed"
    session = Reads({LIVE: [here]})

    assert await enter(session, joining, here.campaign_id) == "replayed"
    assert joining.primed == [(None, False, None)]
    assert session.log == [("replay", "join-2")]


@pytest.mark.parametrize(
    ("status", "fields", "refusal"),
    [
        ("ended", {}, "this campaign is ended"),
        (
            "open",
            {"models": ["openai/gpt-5.4"]},
            "this campaign runs codex on openai/gpt-5.5",
        ),
        (
            "open",
            {"harness_versions": {"codex": "0.155.0"}},
            "this campaign is locked to codex 0.156.0",
        ),
    ],
)
async def test_a_join_that_would_not_fill_the_same_round_is_refused(
    joining: SimpleNamespace, status: str, fields: dict[str, Any], refusal: str
) -> None:
    """A closed campaign, another model, or another release than the pinned one is
    refused before pricing."""
    here = joined(status)
    session = Reads({LIVE: [here]})

    with pytest.raises(campaigns.CampaignRefused, match=refusal):
        await enter(session, joining, here.campaign_id, launch(**fields))
    assert joining.primed == []
    assert "commit" not in session.log


@pytest.mark.parametrize(
    ("status", "locked", "picks"),
    [
        ("open", VERSION, {}),
        ("filling", VERSION, {"codex": VERSION}),
        ("open", UNPINNED_VERSION, {"codex": "0.155.0"}),
    ],
)
async def test_a_join_on_the_campaigns_setup_reaches_its_price_primer(
    joining: SimpleNamespace, status: str, locked: str, picks: dict[str, str]
) -> None:
    """A live join at the pinned release, or any release of an unpinned campaign, is
    primed with its run and whether the campaign still fills."""
    here = joined(status, locked)
    run = launch(harness_versions=picks)
    session = Reads({LIVE: [here]})

    with pytest.raises(Primed):
        await enter(session, joining, here.campaign_id, run)
    ((primed, filling, _),) = joining.primed
    assert primed is run
    assert filling is (status == "filling")
    assert session.log == [("replay", "join-2"), ("checked", "openai/gpt-5.5")]


@pytest.mark.parametrize("claimable", [True, False])
async def test_the_price_check_refuses_a_range_with_nothing_to_claim(
    joining: SimpleNamespace, claimable: bool
) -> None:
    """Pricing goes ahead when the range has an open task or the key already holds a
    claim, and otherwise the join is refused with how many stay open."""
    here = joined()
    session = Reads({LIVE: [here], EXISTS: [claimable]})
    with pytest.raises(Primed):
        await enter(session, joining, here.campaign_id)
    ((_, _, can_price),) = joining.primed
    assert can_price is not None

    if claimable:
        assert await can_price() is True
    else:
        with pytest.raises(campaigns.CampaignRefused, match="no open task in this"):
            await can_price()
    params = bound(session.asked[EXISTS][0])
    assert all(value in params for value in (here.campaign_id, OWNER.user_id, "join-2"))


class Gap:
    """A round a start converts, as `start_campaign` reads it: `fits` and `same_options`
    answer its two checks, and `checked` keeps what each was asked."""

    def __init__(self, *, fits: bool = True, same_options: bool = True) -> None:
        """A round of gpt-5.5 on codex `VERSION` at high, with one score to carry."""
        self.fits, self.same_options = fits, same_options
        self.checked: list[Any] = []
        self.progress = SimpleNamespace(
            configuration=SimpleNamespace(
                model_name="gpt-5.5",
                harness="codex",
                harness_version=VERSION,
                effective_reasoning_effort="high",
                agent_options={"max_turns": 5, "approval": "never"},
            )
        )
        self.missing = [uuid4(), uuid4()]
        self.covered = ((uuid4(), uuid4(), None),)

    def fills(self, shown: Any, **setup: Any) -> bool:
        """Record the setup the start runs; `fits` says whether it is the round's."""
        self.checked.append(setup)
        return self.fits

    def launches(self, launched: dict[str, Any]) -> bool:
        """Record the launch the start sends; `same_options` says whether it matches."""
        self.checked.append(launched)
        return self.same_options

    def tasks(self) -> frozenset[UUID]:
        """The round's tasks: the missing ones and the scored one."""
        return frozenset([*self.missing, *(task for task, _, _ in self.covered)])


@pytest.fixture
def starting(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A start's reservation, carry, adoption and claim, logged on the session, with
    `adopted`, `refreshed` and `fails` setting what they do."""
    state = SimpleNamespace(
        campaign_id=uuid4(), adopted=set(), refreshed=None, fails=False, claims=[]
    )

    async def checked(*_: Any) -> None:
        """Pass the credential and target checks, which other tests cover."""

    async def task_total(session: Reads, source: CampaignSource) -> int:
        """A twenty-task benchmark."""
        return 20

    async def frozen(session: Reads, **_: Any) -> dict[str, str]:
        """Pin codex at `VERSION`."""
        return {"codex": VERSION}

    async def reserve(session: Reads, *_: Any, prime: Any, **__: Any) -> UUID:
        """Price first, as the reservation does, then record the reservation."""
        await prime()
        session.log.append("reserve")
        return state.campaign_id

    async def carry(session: Reads, campaign_id: UUID, *setup: Any) -> None:
        """Record the scores carried and the options and judge they were matched on."""
        _, covered, _, _, options, judge = setup
        session.log.append(("carry", covered, options, judge))

    async def adopt(session: Reads, ids: Any, *, starting: Any) -> set[UUID]:
        """Record the setup adoption matched on; `adopted` is what it carried."""
        session.log.append(("adopt", starting))
        return state.adopted

    async def claim(session: Reads, join: campaigns._Join, *_: Any) -> Any:
        """Record the join claimed; `fails` makes its launch fail."""
        state.claims.append(join)
        if state.fails:
            raise RuntimeError("the launch failed")
        return "joined", {"reasoning_effort": "high"}

    async def stored(*_: Any, **__: Any) -> None:
        """Skip a recount or store the start makes after its claim."""

    for name, seam in {
        "_refuse_unsupported": checked,
        "_task_total": task_total,
        "freeze_launch_versions": frozen,
        "_reserve": reserve,
        "_carry": carry,
        "adopt_scored": adopt,
        "_claim_launch_bind": claim,
        "recount_campaigns": stored,
        "store_starter_may_end": stored,
        "store_campaign_viewer": stored,
    }.items():
        monkeypatch.setattr(campaigns, name, seam)
    monkeypatch.setattr(campaign_comparison, "mark_campaign_comparisons", stored)
    return state


async def begin(
    session: Reads, starting: SimpleNamespace, converting: Any = None, **fields: Any
) -> Any:
    """Start a campaign at high on ordinals 0 to 4 of a dataset, with *fields*."""
    body = CampaignStartRequest(
        from_ordinal=0,
        to_ordinal=4,
        idempotency_key="start-1",
        run=launch(model_effort="high"),
        dataset_id=uuid4(),
        **fields,
    )

    async def prime() -> Any:
        """The round as read again after pricing."""
        return starting.refreshed

    return await campaigns.start_campaign(
        session,
        OWNER,
        body,
        harness_versions_enabled=True,
        launch=unlaunched,
        prime=prime,
        converting=converting,
    )


@pytest.mark.parametrize("refreshed", [False, True])
@pytest.mark.parametrize(
    ("fits", "same_options", "refusal"),
    [
        (False, True, "this round ran gpt-5.5 on codex 0.156.0 at high; its campaign"),
        (True, False, "this round ran with options approval=never, max_turns=5;"),
    ],
)
async def test_a_start_that_would_not_fill_the_round_it_converts_is_refused(
    starting: SimpleNamespace,
    refreshed: bool,
    fits: bool,
    same_options: bool,
    refusal: str,
) -> None:
    """A conversion must run the round's model, release, level and options, checked
    before pricing and on the round read after it; a mismatch reserves nothing."""
    stale = Gap(fits=fits, same_options=same_options)
    given = Gap() if refreshed else stale
    starting.refreshed = stale if refreshed else None
    session = Reads({})

    with pytest.raises(campaigns.CampaignRefused, match=refusal):
        await begin(session, starting, converting=given)
    setup = {"provider": "openai", "model": "gpt-5.5", "effort": "high"}
    assert stale.checked[0] == {"harness": "codex", "version": VERSION, **setup}
    assert [launched["model_effort"] for launched in stale.checked[1:]] == (
        ["high"] if fits else []
    )
    assert "reserve" not in session.log
    assert starting.claims == []


@pytest.mark.parametrize("reread", [False, True])
async def test_a_conversion_carries_the_rounds_scores_and_claims_only_its_tasks(
    starting: SimpleNamespace, reread: bool
) -> None:
    """A conversion carries the last-read round's scores on the start's level and judge,
    then claims only its tasks, missing ones first, with no adoption pass."""
    given = Gap()
    starting.refreshed = Gap() if reread else None
    gap = starting.refreshed or given
    session = Reads({})

    assert await begin(session, starting, converting=given) == "joined"

    ((task, trial, _),) = gap.covered
    options = {"reasoning_effort": "high"}
    assert session.log == ["reserve", ("carry", [(task, trial)], options, {}), "commit"]
    (claimed,) = starting.claims
    assert claimed.only == gap.tasks()
    assert claimed.first == frozenset(gap.missing)


@pytest.mark.parametrize(
    ("adopted", "max_tasks", "to_ordinal", "pledged"),
    [(False, None, 4, None), (True, None, 19, 5), (True, 3, 19, 3), (True, 9, 19, 5)],
)
async def test_a_start_whose_setup_already_scored_tasks_still_pledges_its_count(
    starting: SimpleNamespace,
    adopted: bool,
    max_tasks: int | None,
    to_ordinal: int,
    pledged: int | None,
) -> None:
    """Tasks the setup already scored start finished, and the range then runs to the
    benchmark's end so the start still pledges as many tasks as it asked for."""
    starting.adopted = {starting.campaign_id} if adopted else set()
    session = Reads({})

    await begin(session, starting, max_tasks=max_tasks)

    (claimed,) = starting.claims
    assert (claimed.from_ordinal, claimed.to_ordinal) == (0, to_ordinal)
    assert claimed.max_tasks == (pledged if adopted else max_tasks)
    assert ("adopt", ({"reasoning_effort": "high"}, {}, 1)) in session.log


async def test_a_start_that_fails_after_reserving_deletes_its_campaign(
    starting: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure after the reservation rolls back, then deletes the reserved campaign
    and commits that, and the failure still reaches the caller."""
    starting.fails = True
    session = Reads({})
    execute = session.execute

    async def logged(statement: Any, *args: object) -> Result:
        """Log a delete in order with the commits and rollbacks."""
        if (key := asked(statement)[0])[0] == "delete":
            session.log.append(key)
        return await execute(statement, *args)

    monkeypatch.setattr(session, "execute", logged)

    with pytest.raises(RuntimeError, match="the launch failed"):
        await begin(session, starting)
    assert session.log[-3:] == ["rollback", ("delete", "Campaign"), "commit"]
    assert starting.campaign_id in bound(session.asked[("delete", "Campaign")][0])


def library(dataset: bool = True) -> Campaign:
    """A codex campaign on openai/gpt-5.5, on a Library dataset when *dataset*."""
    return Campaign(
        campaign_id=uuid4(),
        provider="openai",
        model="gpt-5.5",
        harness="codex",
        dataset_id=uuid4() if dataset else None,
    )


def scored(here: Campaign, task: UUID, trial: UUID, minutes: int) -> tuple[Any, ...]:
    """An outside score as a follow reads it, finished *minutes* after `NOW`."""
    finished = NOW + timedelta(minutes=minutes)
    return (here, task, trial, 1, finished, "gpt-5.5", {}, GRADED, "acme", "alpha")


def regraded(counts: bool) -> SimpleNamespace:
    """A refused tile's latest grade, readable and on the locked judge; it still
    counts only when *counts*, which here means it kept a reward."""
    return SimpleNamespace(
        graded_trial=uuid4(),
        graded_eligible=True,
        graded_reward=1.0 if counts else None,
        graded_digest="d",
        held_digest="d",
        graded_readable=True,
        graded_lineage=True,
        locked_judge=JUDGE,
        graded_judge=GRADED,
    )


@pytest.mark.parametrize("counts", [True, False])
def test_a_refused_score_is_carried_only_while_its_grade_still_counts(
    counts: bool,
) -> None:
    """A follow passes over a task's first score when its refused grade no longer
    counts and takes the next one; a grade that still counts keeps the first."""
    here, task, first, second = library(), uuid4(), uuid4(), uuid4()
    rows = [scored(here, task, second, 2), scored(here, task, first, 1)]
    refused = {(here.campaign_id, task, first): regraded(counts)}

    found = campaigns._pick_outside_scores(rows, ({}, JUDGE, 1), refused_grades=refused)

    assert found[here.campaign_id][1] == {task: first if counts else second}


@pytest.mark.parametrize(
    ("follow", "dataset", "fenced", "asks"),
    [
        (False, True, False, False),
        (True, False, False, False),
        (True, True, True, True),
        (True, True, False, True),
    ],
)
def test_a_follow_carries_a_library_score_only_under_its_fence(
    monkeypatch: pytest.MonkeyPatch,
    follow: bool,
    dataset: bool,
    fenced: bool,
    asks: bool,
) -> None:
    """A follow carries a Library score only while it holds the score's family or
    dataset lock, and raises without one; a sweep or Community score checks no lock."""
    asked_fences: list[Any] = []

    def fence(session: Reads, family: tuple[str, str], dataset_id: UUID) -> bool:
        """Record the score family and dataset asked about; `fenced` answers."""
        asked_fences.append((family, dataset_id))
        return fenced

    monkeypatch.setattr(campaigns, "library_score_is_fenced", fence)
    here, task, trial = library(dataset), uuid4(), uuid4()
    rows = [scored(here, task, trial, 1)]
    follow_session = Reads({}) if follow else None

    if asks and not fenced:
        with pytest.raises(RuntimeError, match="Library score needs a fenced follow"):
            campaigns._pick_outside_scores(
                rows, ({}, JUDGE, 1), follow_session=follow_session
            )
    else:
        found = campaigns._pick_outside_scores(
            rows, ({}, JUDGE, 1), follow_session=follow_session
        )
        assert found[here.campaign_id][1] == {task: trial}
    assert asked_fences == ([(("acme", "alpha"), here.dataset_id)] if asks else [])
