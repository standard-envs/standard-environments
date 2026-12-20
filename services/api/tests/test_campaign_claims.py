"""Unit tests for a campaign join's claims, launch and bind, with no database."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, NamedTuple
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import EARLIER, LATER, OWNER, Result
from selected_reads_support import Reads, asked, bound
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from test_campaigns import launch

from ge_api.db.tables import JobSubmission
from ge_api.schemas import (
    CampaignJoinRead,
    CampaignStartRequest,
    RunGroupChildRead,
    RunGroupRead,
    RunGroupSubmitRequest,
    RunGroupSubsetSelection,
)
from ge_api.services import campaigns, score_projection
from ge_api.services.campaign_cells import PINNED_STATUSES, contributor_ref
from ge_api.services.campaign_source import CampaignSource
from ge_core.harbor.harness_releases import UNPINNED_VERSION

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
STAMP = NOW - timedelta(minutes=5)
VERSION = "0.156.0"

# What each statement asks, as `Reads` keys it.
STATUS = ("status",)
CANDIDATES = ("campaign_id", "task_id")
HELD = ("task_id", "ordinal", "claimed_at", "return_count", "state", "group_id")
NAME = ("display_name",)
CLOCK = ("clock_timestamp",)
OPEN = asked(sa.select(sa.exists()))[0]  # SQLAlchemy's name for an unlabeled exists()
CLAIM = ("insert", "CampaignTask")
UPDATE = ("update", "CampaignTask")
JOB = ("JobSubmission",)
LOCKED = ("task_id", "return_count")
LIVE = ("campaign_id",)
GROUP = ("group_id",)
REPLAYED = ("count", "max")
HELD_COUNT = ("count",)
HOLDER = ("campaign_id", "status", "setup")

#: What `job()` resolves to, which a campaign on that setup holds locked.
SETUP: dict[str, Any] = {
    "compaction": None,
    "context_length": None,
    "harness": "codex",
    "harness_version": VERSION,
    "provider": "openai",
    "model": "gpt-5.5",
    "reasoning_effort": "high",
    "options": {},
    "n_attempts": 1,
    "judge": {},
    "lane": "gcp-batch",
}

#: The lockable fields of `start()`'s pick before it launches.
PICKED: dict[str, Any] = {
    "reasoning_effort": None,
    "options": {},
    "n_attempts": 1,
    "judge": {},
    "lane": "docker",
}


class Held(NamedTuple):
    """One claim a join holds, as `_held_claim_generations` reads it by name."""

    task_id: UUID
    ordinal: int
    claimed_at: datetime | None
    return_count: int
    state: str
    group_id: UUID | None


class Holder(NamedTuple):
    """The campaign already holding a setup, as `_reserve` reads it by name."""

    campaign_id: UUID
    status: str
    setup: dict[str, Any]


def join(**fields: Any) -> campaigns._Join:
    """A range of ordinals 0 to 9 on a ten-task dataset campaign, with *fields*."""
    values: dict[str, Any] = {
        "campaign_id": uuid4(),
        "source": CampaignSource(dataset_id=uuid4()),
        "task_total": 10,
        "key": "join-1",
        "from_ordinal": 0,
        "to_ordinal": 9,
        "harness": "codex",
        "version": VERSION,
        "provider": "openai",
        "model": "gpt-5.5",
        "run": launch(),
    }
    return campaigns._Join(**(values | fields))


def job(**config: Any) -> JobSubmission:
    """A launched codex job's row, with *config* laid over its Harbor config."""
    agent = {
        "name": "codex",
        "model_name": "openai/gpt-5.5",
        "kwargs": {"version": VERSION, "reasoning_effort": "high"},
    }
    return JobSubmission(
        job_id=uuid4(),
        environment="gcp-batch",
        harbor_job_config={"agents": [agent], "n_attempts": 1} | config,
    )


def group(group_id: UUID, *jobs: UUID) -> RunGroupRead:
    """A launched run group whose children ran *jobs*, in order."""
    return RunGroupRead.model_construct(
        group_id=group_id,
        children=[RunGroupChildRead.model_construct(job_id=job) for job in jobs],
    )


class Launches:
    """The launch seam: it records each request and starts one group running *job*."""

    def __init__(self, session: Reads, job: JobSubmission) -> None:
        """Record launches in *session*'s log; each answers with a group of *job*."""
        self.session = session
        self.job = job
        self.group_id = uuid4()
        self.requests: list[RunGroupSubmitRequest] = []

    async def __call__(
        self, request: RunGroupSubmitRequest, _campaign_id: UUID
    ) -> RunGroupRead:
        """Record *request* and its tasks, and return the group it started."""
        assert isinstance(request.selection, RunGroupSubsetSelection)
        self.session.log.append(("launch", request.selection.task_ids))
        self.requests.append(request)
        return group(self.group_id, self.job.job_id)


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The claim's writes in other modules, each recorded in the session's log with its
    commits; `restores`, `adopts` and `late` name the tasks a seam reports on."""
    state = SimpleNamespace(restores=set(), adopts=set(), late=set())
    Tiles = Collection[tuple[UUID, UUID]]

    async def adopt_returned_locked(
        session: Reads, tiles: Tiles, _now: datetime
    ) -> set[UUID]:
        """Record locked returned tiles; a task in `restores` restores its campaign."""
        session.log.append(("adopt", list(tiles)))
        return {campaign for campaign, task in tiles if task in state.restores}

    async def adopt_returned_tiles_locked(
        session: Reads, tiles: Tiles, _now: datetime
    ) -> list[tuple[UUID, UUID]]:
        """Record the returned tiles a claim took; those in `adopts` are adopted."""
        session.log.append(("adopt tiles", list(tiles)))
        return [tile for tile in tiles if tile[1] in state.adopts]

    async def recount_campaigns(session: Reads, campaign_ids: Collection[UUID]) -> None:
        """Record the recount."""
        session.log.append(("recount", set(campaign_ids)))

    async def follow_new_versions(session: Reads, tiles: Tiles) -> dict[Any, Any]:
        """Record the reopened tiles a newer task version should move."""
        session.log.append(("follow", list(tiles)))
        return {}

    async def returned_finished_tiles(session: Reads, tiles: Tiles) -> dict[Any, Any]:
        """Record the returned tiles checked; those in `late` have a landed score."""
        session.log.append(("finished?", list(tiles)))
        return {tile: {} for tile in tiles if tile[1] in state.late}

    def note_key_shares(session: Reads, campaign_ids: Collection[UUID]) -> None:
        """Record the key share the caller's own read took."""
        session.log.append(("key share", list(campaign_ids)))

    async def lock_campaigns(
        session: Reads, campaign_ids: Collection[UUID], *, ending: bool = False
    ) -> None:
        """Record the campaign lock."""
        session.log.append(("lock", list(campaign_ids), ending))

    async def project_before_locks(session: Reads) -> None:
        """Record the score projection run before the campaign locks."""
        session.log.append(("project",))

    for seam in (
        adopt_returned_locked,
        adopt_returned_tiles_locked,
        recount_campaigns,
        follow_new_versions,
        returned_finished_tiles,
        note_key_shares,
        lock_campaigns,
    ):
        monkeypatch.setattr(campaigns, seam.__name__, seam)
    monkeypatch.setattr(score_projection, "project_before_locks", project_before_locks)
    return state


async def test_a_live_pinned_join_claims_launches_on_its_version_and_binds(
    seams: SimpleNamespace,
) -> None:
    """A live join checks returned tiles, claims in order, launches its claims on the
    campaign's version and binds them to the group, each lock taken before its write."""
    a, b = uuid4(), uuid4()
    here = join()
    cid = here.campaign_id
    launched = job()
    session = Reads(
        {
            STATUS: ["open", "open", "open"],
            CLOCK: [[(NOW,)]],
            OPEN: [True, False],
            CLAIM: [[(a, 0, STAMP, 0), (b, 1, STAMP, 0)]],
            JOB: [launched],
            UPDATE: [Result(rowcount=2)],
        }
    )
    launches = Launches(session, launched)

    result, setup = await campaigns._claim_launch_bind(
        session, here, OWNER, launches, SETUP
    )

    assert result == CampaignJoinRead(
        campaign_id=cid, group_id=launches.group_id, claimed=2, last_ordinal=1
    )
    assert setup == SETUP
    shared = ("key share", [cid])
    assert session.log == [
        shared,
        ("adopt", []),
        "commit",
        ("project",),
        shared,
        "commit",
        ("lock", [cid], False),
        "commit",
        ("launch", [a, b]),
        ("project",),
        shared,
        ("finished?", []),
        ("recount", {cid}),
    ]
    (request,) = launches.requests
    assert request.idempotency_key == f"campaign:{cid}:join-1"
    assert request.run.harness_versions == {"codex": VERSION}
    assert launches.group_id in bound(session.asked[UPDATE][0])


async def test_an_unpinned_join_keeps_its_own_pick_and_counts_the_locked_release(
    seams: SimpleNamespace,
) -> None:
    """An unpinned campaign launches the joiner's own harness pick and counts the
    release it locked, whichever release the launch froze."""
    here = join(version=UNPINNED_VERSION)
    launched = job()
    session = Reads(
        {
            STATUS: ["open", "open", "open"],
            CLOCK: [[(NOW,)]],
            OPEN: [True, False],
            CLAIM: [[(uuid4(), 0, STAMP, 0)]],
            JOB: [launched],
            UPDATE: [Result(rowcount=1)],
        }
    )
    launches = Launches(session, launched)

    _, setup = await campaigns._claim_launch_bind(
        session, here, OWNER, launches, SETUP | {"harness_version": "0.150.0"}
    )

    assert launches.requests[0].run.harness_versions == {}
    assert setup["harness_version"] == "0.150.0"


async def test_a_repeat_holding_only_bound_claims_replays_its_group(
    seams: SimpleNamespace,
) -> None:
    """A repeat whose claims a group already bound answers with that group's count and
    last ordinal, and launches and claims nothing."""
    replayed = uuid4()
    here = join()
    session = Reads(
        {
            STATUS: ["open", "open"],
            HELD: [[Held(uuid4(), 3, STAMP, 0, "claimed", replayed)]],
            GROUP: [replayed],
            REPLAYED: [[(3, 7)]],
        }
    )
    launches = Launches(session, job())

    answer = await campaigns._claim_launch_bind(session, here, OWNER, launches, SETUP)

    assert answer == (
        CampaignJoinRead(
            campaign_id=here.campaign_id, group_id=replayed, claimed=3, last_ordinal=7
        ),
        SETUP,
    )
    assert launches.requests == []
    assert session.asked[CLAIM] == []
    params = bound(session.asked[GROUP][0])
    assert f"campaign:{here.campaign_id}:join-1" in params
    assert OWNER.user_id in params


@pytest.mark.parametrize("restored", [False, True])
async def test_a_range_with_nothing_open_is_refused_with_the_campaign_wide_count(
    seams: SimpleNamespace, restored: bool
) -> None:
    """A range with no open task is refused with how many stay open campaign-wide;
    a claim that restored a returned tile recounts and commits that campaign first."""
    a = uuid4()
    here = join()
    cid = here.campaign_id
    if restored:
        seams.adopts.add(a)
    session = Reads(
        {
            STATUS: ["open", "open"],
            CLOCK: [[(NOW,)]],
            OPEN: [True, False] if restored else [False],
            CLAIM: [[(a, 0, STAMP, 1)]],
            HELD_COUNT: [4],
        }
    )

    with pytest.raises(campaigns.CampaignRefused, match="; 6 still open"):
        await campaigns._claim_launch_bind(
            session, here, OWNER, Launches(session, job()), SETUP
        )

    shared = ("key share", [cid])
    restore = [("adopt tiles", [(cid, a)]), ("recount", {cid}), "commit"]
    assert session.log == [
        shared,
        ("adopt", []),
        "commit",
        ("project",),
        shared,
        *(restore if restored else []),
    ]


@pytest.mark.parametrize(
    ("locked", "binds", "refusal"),
    [
        (SETUP | {"n_attempts": 2}, [], "setup is locked; n_attempts differ"),
        (SETUP, [Result(rowcount=1)], "lost its claims"),
    ],
)
async def test_a_refusal_after_the_launch_gives_back_its_claims(
    seams: SimpleNamespace,
    locked: dict[str, Any],
    binds: list[Result],
    refusal: str,
) -> None:
    """A launch whose setup differs from the lock, or whose bind finds a claim gone,
    rolls back, reopens and commits its claims, then reruns `store_starter_may_end`."""
    a, b = uuid4(), uuid4()
    here = join()
    cid = here.campaign_id
    launched = job()
    session = Reads(
        {
            STATUS: ["open", "open", "open"],
            CLOCK: [[(NOW,)]],
            OPEN: [True, False],
            CLAIM: [[(a, 0, STAMP, 0), (b, 1, STAMP, 0)]],
            JOB: [launched],
            UPDATE: [*binds, [a, b]],
        }
    )

    with pytest.raises(campaigns.CampaignRefused, match=refusal):
        await campaigns._claim_launch_bind(
            session, here, OWNER, Launches(session, launched), locked
        )

    assert session.log[-5:] == [
        "rollback",
        ("follow", [(cid, a), (cid, b)]),
        "commit",
        ("lock", [cid], False),
        "commit",
    ]


async def test_a_late_returned_score_restores_that_tile_and_reopens_the_rest(
    seams: SimpleNamespace,
) -> None:
    """When a returned tile's own score lands before the bind, the join rolls back,
    restores that tile to its campaign and reopens only its other claims."""
    a, b = uuid4(), uuid4()
    here = join()
    cid = here.campaign_id
    seams.late.add(a)
    seams.restores.add(a)
    launched = job()
    session = Reads(
        {
            STATUS: ["open", "open", "open"],
            CLOCK: [[(NOW,)]],
            OPEN: [True, False],
            CLAIM: [[(a, 0, STAMP, 1), (b, 1, STAMP, 0)]],
            JOB: [launched],
            LOCKED: [[(a, 1)], [(a, 1), (b, 0)]],
            LIVE: [cid],
            UPDATE: [[b]],
        }
    )

    with pytest.raises(campaigns.CampaignRefused, match="lost its claims"):
        await campaigns._claim_launch_bind(
            session, here, OWNER, Launches(session, launched), SETUP
        )

    checked = session.log.index(("finished?", [(cid, a)]))
    assert session.log[checked + 1 :] == [
        "rollback",
        ("key share", [cid]),
        ("adopt", [(cid, a)]),
        ("follow", [(cid, b)]),
        ("recount", {cid}),
        "commit",
        ("lock", [cid], False),
        "commit",
    ]
    assert [a] in bound(session.asked[LOCKED][0])


async def test_a_starting_campaign_claims_and_binds_without_returned_checks(
    seams: SimpleNamespace,
) -> None:
    """A start before its campaign goes live skips the returned-tile checks: a claimed
    tile given back before is kept, and the bind checks no late score."""
    a, b = uuid4(), uuid4()
    here = join()
    cid = here.campaign_id
    launched = job()
    session = Reads(
        {
            STATUS: ["starting", "starting"],
            CLOCK: [[(NOW,)]],
            OPEN: [True, False],
            CLAIM: [[(a, 0, STAMP, 1), (b, 1, STAMP, 0)]],
            JOB: [launched],
            UPDATE: [Result(rowcount=2)],
        }
    )

    result, _ = await campaigns._claim_launch_bind(
        session, here, OWNER, Launches(session, launched), None
    )

    assert result.claimed == 2
    shared = ("key share", [cid])
    assert session.log == [
        shared,
        "commit",
        ("lock", [cid], False),
        "commit",
        ("launch", [a, b]),
        ("project",),
        shared,
        ("recount", {cid}),
    ]


async def test_held_claims_read_one_joins_tasks() -> None:
    """A join's held claims are read for that campaign, key and person."""
    a, campaign_id = uuid4(), uuid4()
    session = Reads({("task_id", "ordinal"): [[(a, 2)]]})

    assert await campaigns.held_claims(
        session, campaign_id, "join-1", OWNER.user_id
    ) == [(a, 2)]
    params = bound(session.asked[("task_id", "ordinal")][0])
    assert {campaign_id, "join-1", OWNER.user_id} <= set(params)


@pytest.mark.parametrize("bound_too", [False, True])
async def test_held_generations_keep_unbound_claims_and_say_whether_any_is_bound(
    bound_too: bool,
) -> None:
    """Only claimed, unbound rows are replayed, a claim with no stamp has no generation,
    and a row a group bound marks the join as holding a bound claim."""
    a, b = uuid4(), uuid4()
    rows = [Held(a, 1, STAMP, 2, "claimed", None), Held(b, 4, None, 0, "claimed", None)]
    if bound_too:
        rows.append(Held(uuid4(), 6, STAMP, 0, "claimed", uuid4()))
    session = Reads({HELD: [rows]})

    tasks, generations, any_bound = await campaigns._held_claim_generations(
        session, join(), OWNER
    )

    assert tasks == [(a, 1), (b, 4)]
    assert generations == {a: (STAMP, 2)}
    assert any_bound is bound_too


@pytest.mark.parametrize("status", ["starting", "filling", "open"])
async def test_a_pinned_campaign_is_held_under_a_key_share(
    seams: SimpleNamespace, status: str
) -> None:
    """A starting or live campaign answers with its own status after its key share."""
    here = join()
    session = Reads({STATUS: [status]})

    assert await campaigns._hold_open(session, here) == status
    assert session.log == [("key share", [here.campaign_id])]
    assert bound(session.asked[STATUS][0]) == [here.campaign_id]


@pytest.mark.parametrize("status", [None, "ended", "complete"])
async def test_a_closed_or_missing_campaign_is_refused_after_its_key_share(
    seams: SimpleNamespace, status: str | None
) -> None:
    """A campaign gone or no longer pinned refuses the join by its own status."""
    here = join()
    session = Reads({STATUS: [status]})

    with pytest.raises(campaigns.CampaignRefused, match=f"this campaign is {status}$"):
        await campaigns._hold_open(session, here)
    assert session.log == [("key share", [here.campaign_id])]
    assert bound(session.asked[STATUS][0]) == [here.campaign_id]


@pytest.mark.parametrize("restored", [False, True])
async def test_the_preclaim_recounts_only_when_a_returned_tile_was_restored(
    seams: SimpleNamespace, restored: bool
) -> None:
    """Locked returned tiles are offered for restoring, and the campaign is recounted
    only when one of them was."""
    a = uuid4()
    here = join()
    cid = here.campaign_id
    if restored:
        seams.restores.add(a)
    session = Reads({CANDIDATES: [[(cid, a)]]})

    answer = await campaigns._preclaim_returned(session, here, OWNER)

    assert answer == ({cid} if restored else set())
    recount = [("recount", {cid})] if restored else []
    assert session.log == [("adopt", [(cid, a)]), *recount]


@pytest.mark.parametrize("named", [False, True])
async def test_the_preclaim_looks_in_the_range_or_only_the_named_tasks(
    seams: SimpleNamespace, named: bool
) -> None:
    """A join limited to named tasks looks for returned tiles among those, and any other
    join among its ordinal range."""
    a = uuid4()
    here = join(from_ordinal=2, to_ordinal=7, only=frozenset({a}) if named else None)
    session = Reads({})

    await campaigns._preclaim_returned(session, here, OWNER)

    params = bound(session.asked[CANDIDATES][0])
    assert ([a] in params) is named
    assert (2 in params and 7 in params) is not named


async def test_locking_no_generation_reads_nothing() -> None:
    """An empty generation, or one with no returned claim when only those are asked
    for, locks and reads nothing."""
    session = Reads({})
    here = join()

    assert (
        await campaigns._lock_generation_claims(session, here, OWNER.user_id, {}) == []
    )
    assert (
        await campaigns._lock_generation_claims(
            session, here, OWNER.user_id, {uuid4(): (STAMP, 0)}, returned_only=True
        )
        == []
    )
    assert session.asked[LOCKED] == []


async def test_locking_returned_claims_matches_only_their_stamps() -> None:
    """Asked for returned claims only, the lock matches just those claims' exact
    claim stamps."""
    a, b = uuid4(), uuid4()
    later = STAMP + timedelta(seconds=1)
    session = Reads({LOCKED: [[(a, 1)]]})

    await campaigns._lock_generation_claims(
        session,
        join(),
        OWNER.user_id,
        {a: (later, 1), b: (STAMP, 0)},
        returned_only=True,
    )

    params = bound(session.asked[LOCKED][0])
    assert [a] in params
    assert [later] in params


@pytest.mark.parametrize(
    ("name", "label"), [("Ada", "Ada"), (None, "Contributor"), ("  ", "Contributor")]
)
async def test_a_claim_credits_the_joiner_by_name_at_the_database_clock(
    name: str | None, label: str
) -> None:
    """Claims carry the joiner's id, reference, display name (or Contributor when none
    is set) and join key, and the database clock's time as their stamp."""
    session = Reads(
        {
            NAME: [name],
            CLOCK: [[(NOW,)]],
            OPEN: [True, False],
            CLAIM: [[(uuid4(), 0, NOW, 0)]],
        }
    )
    here = join(key="join-7")

    await campaigns._claim(session, here, OWNER)

    assert bound(session.asked[NAME][0]) == [OWNER.user_id]
    # The insert's own select, since its conflict update binds the clock again.
    params = bound(session.asked[CLAIM][0].select)
    ref = contributor_ref(here.campaign_id, OWNER.user_id)
    for value in (label, NOW, OWNER.user_id, ref, "join-7"):
        assert value in params


async def test_a_claim_tops_up_to_its_count_when_an_overlapping_join_took_some() -> (
    None
):
    """A claim that got fewer rows than it asked for asks again for the rest of its
    range's open tasks, up to the join's count, and returns them in ordinal order."""
    first = [(uuid4(), 6, NOW, 0), (uuid4(), 3, NOW, 0)]
    second = [(uuid4(), 2, NOW, 0), (uuid4(), 5, NOW, 0), (uuid4(), 4, NOW, 0)]
    # Review finding shown invalid: the third `True` stays. A loop that drops its count
    # guard reads it and inserts a third time, which the two-name unpacking below
    # refuses; with two answers that loop stops on the empty third read and passes.
    session = Reads(
        {CLOCK: [[(NOW,)]], OPEN: [True, True, True], CLAIM: [first, second]}
    )

    tasks, generations, restored = await campaigns._claim(
        session, join(max_tasks=5, from_ordinal=2, to_ordinal=6), OWNER
    )

    asked_first, asked_second = session.asked[CLAIM]
    assert 5 in bound(asked_first)
    assert 3 in bound(asked_second)
    # Each insert selects only its range's tasks that no claim holds ("open").
    for statement in (asked_first, asked_second):
        params = bound(statement.select)
        assert 2 in params and 6 in params and "open" in params
    assert [ordinal for _, ordinal in tasks] == [2, 3, 4, 5, 6]
    assert len(generations) == 5
    assert restored == set()


@pytest.mark.parametrize("named", [False, True])
async def test_a_claim_selects_its_range_or_only_the_named_tasks(named: bool) -> None:
    """A converted start claims only its named tasks, whatever their ordinals, and any
    other join claims its ordinal range, skipping tasks this campaign's claims hold."""
    a = uuid4()
    here = join(from_ordinal=2, to_ordinal=7, only=frozenset({a}) if named else None)
    session = Reads({CLOCK: [[(NOW,)]], OPEN: [True, False], CLAIM: [[(a, 3, NOW, 0)]]})

    await campaigns._claim(session, here, OWNER)

    select = session.asked[CLAIM][0].select
    params = bound(select)
    assert ([a] in params) is named
    assert (2 in params and 7 in params) is not named
    # Only this campaign's held claims take a task; another campaign's leave it open.
    (taken,) = (c for c in select.whereclause.clauses if "open" in bound(c))
    assert here.campaign_id in bound(taken)
    # `Reads` runs no SQL, so the clause itself must say a task not open is skipped.
    assert str(taken).startswith("NOT (EXISTS")
    assert "campaign_tasks.state != " in str(taken)


@pytest.mark.parametrize("check_returned", [False, True])
async def test_a_live_claim_drops_a_returned_tile_its_campaign_adopted(
    seams: SimpleNamespace, check_returned: bool
) -> None:
    """A live claim offers each claimed tile that was given back before for its campaign
    to adopt, then drops an adopted tile and recounts; a start keeps the tile."""
    a, b = uuid4(), uuid4()
    seams.adopts.add(a)
    here = join()
    cid = here.campaign_id
    session = Reads(
        {
            CLOCK: [[(NOW,)]],
            OPEN: [True, False],
            CLAIM: [[(a, 0, NOW, 1), (b, 1, NOW, 0)]],
        }
    )

    tasks, generations, restored = await campaigns._claim(
        session, here, OWNER, check_returned=check_returned
    )

    if check_returned:
        assert (tasks, set(generations), restored) == ([(b, 1)], {b}, {cid})
        assert session.log == [("adopt tiles", [(cid, a)]), ("recount", {cid})]
    else:
        assert (tasks, set(generations), restored) == ([(a, 0), (b, 1)], {a, b}, set())
        assert session.log == []


@pytest.mark.parametrize(("held", "left"), [(3, 7), (None, 10)])
async def test_a_refused_range_says_how_many_tasks_stay_open(
    held: int | None, left: int
) -> None:
    """The range refusal counts the benchmark's tasks nobody holds, all of them when
    nothing is held."""
    session = Reads({HELD_COUNT: [held]})

    refusal = await campaigns._empty_range(session, join())

    assert str(refusal) == f"no open task in this range; {left} still open"


async def test_a_release_reopens_one_generation_and_follows_newer_versions(
    seams: SimpleNamespace,
) -> None:
    """A release reopens only this generation's unbound claims as of its time, and moves
    the freed tasks to a newer version."""
    a, b = uuid4(), uuid4()
    here = join()
    session = Reads({UPDATE: [[a, b]]})

    await campaigns._release(
        session, here, OWNER, {a: (STAMP, 0), b: (EARLIER, 1)}, LATER
    )

    statement = session.asked[UPDATE][0]
    params = bound(statement)
    assert [a, b] in params
    assert [STAMP, EARLIER] in params
    assert "open" in params
    assert LATER in params
    sql = str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert f"campaign_tasks.campaign_id = '{here.campaign_id}'" in sql
    assert f"campaign_tasks.join_key = '{here.key}'" in sql
    assert f"campaign_tasks.contributor_user_id = '{OWNER.user_id}'" in sql
    assert "campaign_tasks.state = 'claimed'" in sql
    assert "campaign_tasks.group_id IS NULL" in sql
    where = sql.partition(" WHERE ")[2].partition(" RETURNING ")[0]
    assert where == (
        f"campaign_tasks.campaign_id = '{here.campaign_id}'"
        f" AND campaign_tasks.join_key = '{here.key}'"
        f" AND campaign_tasks.contributor_user_id = '{OWNER.user_id}'"
        " AND campaign_tasks.state = 'claimed'"
        " AND campaign_tasks.group_id IS NULL"
        " AND (campaign_tasks.task_id, campaign_tasks.claimed_at) IN "
        f"(SELECT unnest(ARRAY['{a}', '{b}']) AS unnest_1, "
        f"unnest(ARRAY['{STAMP}', '{EARLIER}']) AS unnest_2)"
    )
    assert session.log == [("follow", [(here.campaign_id, a), (here.campaign_id, b)])]


async def test_releasing_no_generation_writes_nothing(seams: SimpleNamespace) -> None:
    """A release with no generation neither updates nor follows anything."""
    session = Reads({})

    await campaigns._release(session, join(), OWNER, {}, LATER)

    assert session.asked[UPDATE] == []
    assert session.log == []


async def test_a_launch_that_left_no_job_is_refused() -> None:
    """A group whose first job cannot be read has no setup to lock, so it is refused."""
    with pytest.raises(campaigns.CampaignRefused, match="left no job"):
        await campaigns._launched_snapshot(Reads({}), group(uuid4(), uuid4()))


async def test_a_launch_reads_its_setup_from_its_first_job() -> None:
    """The launched setup is read from the group's first child job."""
    launched = job(n_attempts=3)
    session = Reads({JOB: [launched]})

    snapshot = await campaigns._launched_snapshot(
        session, group(uuid4(), launched.job_id, uuid4())
    )

    assert snapshot.n_attempts == 3
    assert launched.job_id in bound(session.asked[JOB][0])


async def test_a_bind_points_one_generation_at_its_group() -> None:
    """A bind matches only this generation's claims, by their exact stamps, and points
    them at the group, answering with how many rows it bound."""
    a, group_id = uuid4(), uuid4()
    session = Reads({UPDATE: [Result(rowcount=1)]})

    assert await campaigns._bind(session, join(), OWNER, group_id, {a: (STAMP, 0)}) == 1
    params = bound(session.asked[UPDATE][0])
    assert group_id in params
    assert [a] in params
    assert [STAMP] in params


async def test_binding_no_generation_binds_nothing() -> None:
    """A bind with no generation writes nothing and binds no rows."""
    session = Reads({})

    assert await campaigns._bind(session, join(), OWNER, uuid4(), {}) == 0
    assert session.asked[UPDATE] == []


def start() -> CampaignStartRequest:
    """A start of ordinals 0 to 9 on a dataset."""
    return CampaignStartRequest(
        from_ordinal=0,
        to_ordinal=9,
        idempotency_key="join-1",
        run=launch(),
        dataset_id=uuid4(),
    )


async def reserve(
    session: Reads, body: CampaignStartRequest | None = None, **options: Any
) -> UUID:
    """Reserve *body*'s, or `start()`'s, codex campaign on gpt-5.5 at `VERSION`, with
    *options*."""
    body = body or start()
    return await campaigns._reserve(
        session,
        OWNER,
        body,
        CampaignSource.of(body),
        provider="openai",
        model="gpt-5.5",
        harness="codex",
        version=VERSION,
        effort="high",
        task_total=10,
        **options,
    )


async def test_a_start_on_a_live_setup_lands_on_its_holder_before_pricing() -> None:
    """Before pricing, a live campaign on the same setup turns a start into a landing on
    it, naming the fields the start's pick changes, and nothing is written."""
    holder = Holder(uuid4(), "open", PICKED | {"n_attempts": 3})
    session = Reads({HOLDER: [[holder]]})
    primed: list[bool] = []

    async def prime() -> None:
        """Record a price primer run."""
        primed.append(True)

    body = start()

    with pytest.raises(campaigns.CampaignDuplicate) as raised:
        await reserve(session, body, prime=prime)

    assert (raised.value.campaign_id, raised.value.differences) == (
        holder.campaign_id,
        ["n_attempts"],
    )
    assert primed == []
    assert session.added == []
    # The holder is a pinned campaign on this benchmark with this exact setup.
    params = bound(session.asked[HOLDER][0])
    setup = (body.dataset_id, "codex", VERSION, "openai", "gpt-5.5")
    assert all(value in params for value in setup)
    assert list(PINNED_STATUSES) in params


async def test_a_start_switching_compaction_off_differs_from_a_compacting_holder() -> (
    None
):
    """A start with compaction off names `compaction` against a campaign that
    compacts, whose choice its joins run, and matches one that does not."""
    off = start()
    off.run = off.run.model_copy(update={"compaction": {"codex": False}})
    found = []

    async def prime() -> None:
        """Price nothing: the holder is found before pricing."""

    for locked in (["codex"], None):
        holder = Holder(uuid4(), "open", PICKED | {"compaction": locked})
        with pytest.raises(campaigns.CampaignDuplicate) as raised:
            await reserve(Reads({HOLDER: [[holder]]}), off, prime=prime)
        found.append(raised.value.differences)

    assert found == [["compaction"], []]


async def test_a_start_on_a_starting_setup_is_told_to_retry_before_pricing() -> None:
    """Before pricing, a start whose setup another start is still writing is told to
    try again, and nothing is written."""
    session = Reads({HOLDER: [[Holder(uuid4(), "starting", PICKED)]]})
    primed: list[bool] = []

    async def prime() -> None:
        """Record a price primer run."""
        primed.append(True)

    with pytest.raises(campaigns.CampaignRefused, match="try again"):
        await reserve(session, prime=prime)

    assert primed == []
    assert session.added == []


async def test_a_start_with_no_holder_primes_then_writes_its_campaign_as_starting() -> (
    None
):
    """With no holder, the start primes its prices, then writes and commits its campaign
    as starting, answering with the new campaign's id."""
    session = Reads({})

    async def prime() -> None:
        """Record the price primer in the session's log."""
        session.log.append("prime")

    campaign_id = await reserve(session, prime=prime)

    (campaign,) = session.added
    assert campaign.campaign_id == campaign_id
    assert (campaign.status, campaign.started_by) == ("starting", OWNER.user_id)
    assert session.log == ["prime", "commit"]


@pytest.mark.parametrize(
    ("status", "refused", "message"),
    [
        ("open", campaigns.CampaignDuplicate, "already holds"),
        ("starting", campaigns.CampaignRefused, "try again"),
        (None, campaigns.CampaignRefused, "try again"),
    ],
)
async def test_a_start_that_loses_the_unique_insert_lands_on_the_winner_or_retries(
    status: str | None, refused: type[Exception], message: str
) -> None:
    """A start beaten to the unique index rolls back, then lands on a live winner, or is
    told to retry while the winner is starting or already closed."""
    rows = [[Holder(uuid4(), status, PICKED)]] if status else []
    duplicate = IntegrityError("insert", {}, Exception("duplicate"))
    session = Reads({HOLDER: rows}, flush_error=duplicate)

    with pytest.raises(refused, match=message) as raised:
        await reserve(session)

    assert raised.value.__cause__ is duplicate
    assert session.log == ["rollback"]
