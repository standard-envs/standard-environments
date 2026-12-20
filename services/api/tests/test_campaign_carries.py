"""Unit tests for a campaign's carried scores and follows, with no database."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import OWNER, Result
from selected_reads_support import Reads, asked, bound
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList, Grouping

# Review finding shown invalid: 19 modules in tests/ import another test module's
# helpers, so these follow that idiom (CLAUDE.md Code 1).
from test_campaign_claims import join

from ge_api.db.tables import Campaign, CampaignTask, RunGroup, Trial, TrialOutcome, User
from ge_api.schemas import CampaignJoinRead
from ge_api.services import (
    campaign_cells,
    campaigns,
    custom_benchmarks,
    score_projection,
)
from ge_api.services.campaign_cells import (
    contributor_ref,
    lost_carries,
)
from ge_api.services.campaign_source import CampaignSource
from ge_api.services.evaluation_config import judge_identity
from ge_api.services.visibility import carried_trial_clause
from ge_core.harbor.harness_releases import UNPINNED_VERSION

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
        Trial.evaluation_config["model_parameters"]["compact_at"].as_integer(),
    )
)[0]
TILE = ("task_id",)
STATUS = ("status",)
GROUP = ("group_id",)
TILES = ("insert", "CampaignTask")
TOTAL = ("update", "Campaign")
TILE_WRITE = ("update", "CampaignTask")
GROUPS = ("RunGroup",)
LIVE = ("Campaign",)
#: An unlabeled exists read: whether a join landed, or whether someone else joined.
EXISTS = ("_no_label",)
INLINE = {"literal_binds": True}
OPEN = sa.select(CampaignTask.campaign_id, CampaignTask.task_id).subquery()


def inline(clause: Any) -> str:
    """*clause* as Postgres SQL with its values written in, so its text does not depend
    on how the statement around it numbers bind names."""
    return str(clause.compile(dialect=postgresql.dialect(), compile_kwargs=INLINE))


def carried_rule(benchmark: Any) -> str:
    """`carried_trial_clause` on *benchmark* as it reads among the conditions an AND
    joins, inside the parentheses that AND gives it."""
    return inline(carried_trial_clause(benchmark).self_group())


def conditions(where: Any) -> list[str]:
    """Each condition *where* ANDs together, written out by `inline`."""
    return [inline(clause) for clause in where.clauses]


def lost_unless() -> list[str]:
    """The conditions of the AND that is `lost_carries`' one NOT body, inside any
    parentheses: a carry missing any is lost, so an OR there fails."""
    # Review finding shown invalid: finding an AND anywhere under the NOT, as
    # `visitors.iterate` would, accepts `~or_(counted, and_(...))`, where a counted
    # carry is never lost. The AND directly under the NOT is the behavior under
    # test, and parentheses SQLAlchemy adds stay a `Grouping`, which this unwraps.
    (negated,) = (
        c for c in lost_carries().whereclause.clauses if c.operator is operators.inv
    )
    joined = negated.element
    while isinstance(joined, Grouping):
        joined = joined.element
    assert isinstance(joined, BooleanClauseList) and joined.operator is operators.and_
    return conditions(joined)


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
    return (trial_id, uuid4(), reward, finished, user, name, options or {}, judge, None)


async def carry_rows(
    session: Reads,
    covered: list[tuple[UUID, UUID]],
    campaign_id: UUID,
    version: str = "0.156.0",
) -> dict[UUID, dict[str, Any]]:
    """`_carry_rows` for a codex campaign at *version* with no options on `JUDGE`."""
    source = CampaignSource(dataset_id=uuid4())
    return await campaigns._carry_rows(
        session, campaign_id, source, covered, "codex", version, {}, JUDGE, None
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
        session: Reads,
        benchmark_id: UUID,
        extra: Collection[UUID] = (),
        *,
        mark_boards: bool = False,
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
    ("version", "any_release"), [("0.156.0", "false"), (UNPINNED_VERSION, "true")]
)
async def test_a_carry_reads_its_own_release_or_any_when_unpinned(
    version: str, any_release: str
) -> None:
    """A pinned campaign's carry admits only scores on its release; an unpinned one
    admits a score on any release its trial recorded."""
    task = uuid4()
    session = Reads({MEMBERS: [[(task, 0, "alpha")]], OUTCOMES: [[]]})

    await carry_rows(session, [(task, uuid4())], uuid4(), version)

    where = session.asked[OUTCOMES][0].whereclause
    (releases,) = (c for c in where.clauses if "harness_version" in bound(c))
    recorded = "(trials.evaluation_config ->> 'harness_version')"
    assert inline(releases) == f"({any_release} OR {recorded} = '{version}')"


async def test_a_carry_reads_only_trials_a_tile_may_rest_on() -> None:
    """A carry's outcome read ANDs in `carried_trial_clause` on the campaign's own
    benchmark, so it never carries a trial other readers may not see."""
    task, benchmark = uuid4(), uuid4()
    session = Reads({MEMBERS: [[(task, 0, "alpha")]], OUTCOMES: [[]]})
    source = CampaignSource(custom_benchmark_id=benchmark)

    await campaigns._carry_rows(
        session, uuid4(), source, [(task, uuid4())], "codex", "0.156.0", {}, JUDGE, None
    )

    where = session.asked[OUTCOMES][0].whereclause
    assert carried_rule(benchmark) in conditions(where)


@pytest.mark.parametrize(
    "required",
    [
        pytest.param(
            lambda: conditions(campaigns._outside_score_reads(OPEN)[0].whereclause),
            id="own",
        ),
        pytest.param(
            lambda: conditions(campaigns._outside_score_reads(OPEN)[1].whereclause),
            id="fork",
        ),
        pytest.param(lost_unless, id="lost"),
    ],
)
def test_each_carry_read_requires_the_carried_trial_rule(required: Any) -> None:
    """Outside-score reads and the lost-carry check each require a trial they count
    to pass `carried_trial_clause` on the campaign's own benchmark."""
    assert carried_rule(Campaign.custom_benchmark_id) in required()


async def jobs_grade_read(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The read `follow_jobs` takes one carried tile's grade from, with its campaign
    and tile locks stubbed out."""
    monkeypatch.setattr(campaign_cells, "hold_campaigns", AsyncMock())
    locked = AsyncMock(return_value=(set(), set()))
    monkeypatch.setattr(campaign_cells, "_lock_follow_tiles", locked)
    session = Reads({})
    tile = campaigns.FollowScoreCandidates({(uuid4(), uuid4())}, {}, set(), set())

    await campaign_cells.follow_jobs(session, [uuid4()], candidates=tile)

    (read,) = (
        s
        for key, sent in session.asked.items()
        if "graded_readable" in key
        for s in sent
    )
    return read


async def lost_grade_read(_: pytest.MonkeyPatch) -> Any:
    """The read the sweep and a job follow take a lost carry's grade from."""
    return lost_carries()


@pytest.mark.parametrize(
    "read", [jobs_grade_read, lost_grade_read], ids=["jobs", "lost"]
)
async def test_each_follow_read_weighs_a_grade_by_the_carried_trial_rule(
    read: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both reads that hand `carried_grade_counts` a grade select `graded_readable` as
    `carried_trial_clause` on the campaign's own benchmark."""
    readable = (await read(monkeypatch)).selected_columns["graded_readable"]

    assert inline(readable.element.self_group()) == carried_rule(
        Campaign.custom_benchmark_id
    )


@pytest.mark.parametrize("readable", [True, False])
async def test_a_follow_reopens_a_carried_tile_whose_grade_it_may_not_rest_on(
    readable: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A carried tile takes a grade whose trial passes `carried_trial_clause` and
    reopens on one that fails it, such as an owner-only or draft trial."""
    key = (uuid4(), uuid4())
    grade = {**vars(regraded(True)), "graded_readable": readable}
    row = SimpleNamespace(
        **grade, campaign_id=key[0], task_id=key[1], graded_job=uuid4(), graded_at=NOW
    )
    current = AsyncMock(side_effect=lambda _session, keys: {k: k for k in keys})
    monkeypatch.setattr(campaign_cells, "follow_new_versions", current)
    session = Reads({})

    _, reopened, _ = await campaign_cells.follow_carried(session, [row], NOW)

    (write,) = session.asked[TILE_WRITE]
    held = row.graded_trial if readable else None
    assert write.compile().params["trial_id"] == held
    assert reopened == (set() if readable else {key})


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
        None,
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
        None,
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
        assert bound(writes[0]) == [pinned, here.campaign_id]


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


async def test_a_key_its_own_group_holds_replays_that_groups_claims() -> None:
    """A repeat finds the group its starter made under the join's campaign key on this
    campaign, and replays that group's claimed count and last ordinal."""
    here, found = join(), uuid4()
    session = Reads({GROUP: [found], ("count", "max"): [[(3, 7)]]})

    assert await campaigns._replay(session, here, OWNER) == CampaignJoinRead(
        campaign_id=here.campaign_id, group_id=found, claimed=3, last_ordinal=7
    )
    key = f"campaign:{here.campaign_id}:{here.key}"
    assert {here.campaign_id, OWNER.user_id, key} <= set(bound(session.asked[GROUP][0]))
    assert found in bound(session.asked[("count", "max")][0])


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


async def test_follow_tiles_insert_one_batch_at_a_time_and_return_the_rows_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prepared tiles go in one insert per `_CARRY_BATCH`, each sending its own rows
    by campaign and ordinal, and the follow learns every tile any insert wrote."""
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
    # Every follow takes its conflict locks in this one order, so two never deadlock.
    for statement in session.asked[TILES]:
        assert "ORDER BY scored_tiles.campaign_id, scored_tiles.ordinal" in str(
            statement
        )


def library(dataset: bool = True) -> Campaign:
    """A codex campaign on openai/gpt-5.5, on a Library dataset when *dataset*."""
    return Campaign(
        campaign_id=uuid4(),
        provider="openai",
        model="gpt-5.5",
        harness="codex",
        dataset_id=uuid4() if dataset else None,
    )


def scored(
    here: Campaign, task: UUID, trial: UUID, minutes: int, version: int = 1
) -> tuple[Any, ...]:
    """An outside score on task *version* as a follow reads it, finished *minutes*
    after `NOW`."""
    finished = NOW + timedelta(minutes=minutes)
    return (
        here,
        task,
        trial,
        version,
        finished,
        "gpt-5.5",
        {},
        GRADED,
        "acme",
        "alpha",
        None,
    )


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

    found = campaigns._pick_outside_scores(
        rows, ({}, JUDGE, 1, None), refused_grades=refused
    )

    assert found[here.campaign_id][1] == {task: first if counts else second}


@pytest.mark.parametrize(("attempts", "carries"), [(1, True), (3, False)])
def test_a_follow_carries_an_outside_score_only_into_one_attempt_campaigns(
    attempts: int, carries: bool
) -> None:
    """A tile of several attempts scores their mean, so a follow carries one outside
    trial only into a campaign that runs each task once."""
    here, task, trial = library(), uuid4(), uuid4()

    found = campaigns._pick_outside_scores(
        [scored(here, task, trial, 1)], ({}, JUDGE, attempts, None)
    )

    assert found[here.campaign_id][1] == ({task: trial} if carries else {})


def test_a_follow_takes_the_newest_versions_score_over_an_earlier_finish() -> None:
    """A follow takes a task's score on its newest version, even when a score on an
    older version finished first."""
    here, task, old, new = library(), uuid4(), uuid4(), uuid4()
    rows = [
        scored(here, task, old, 1, version=1),
        scored(here, task, new, 2, version=2),
    ]

    found = campaigns._pick_outside_scores(rows, ({}, JUDGE, 1, None))

    assert found[here.campaign_id][1] == {task: new}


@pytest.mark.parametrize(
    ("lock", "kept"),
    [
        (29_491, {29_491}),
        (None, {None}),
        (campaigns._WHERE_WINDOW, {29_491, 20_000}),
    ],
)
def test_an_outside_score_carries_only_at_the_compaction_its_campaign_locks(
    lock: int | str | None, kept: set[int | None]
) -> None:
    """A campaign that compacted takes only scores run at its `compact_at`, one that
    did not only uncompacted ones, and a start left on any that compacted."""
    here = library()
    picked = set()
    for compact_at in (29_491, 20_000, None):
        row = (*scored(here, uuid4(), uuid4(), 1)[:-1], compact_at)
        found = campaigns._pick_outside_scores([row], ({}, JUDGE, 1, lock))
        if found[here.campaign_id][1]:
            picked.add(compact_at)

    assert picked == kept


def test_a_setup_locks_the_compact_at_its_agent_ran_at() -> None:
    """A stored lock names 90% of its window for an agent that compacted and none for
    one that did not, as for a setup locked before compaction was."""
    setup = {"compaction": "codex", "context_length": 32_768}

    assert campaigns._compacts(setup, "codex") == 29_491
    assert campaigns._compacts(setup, "goose") is None
    assert campaigns._compacts({**setup, "compaction": None}, "codex") is None
    assert campaigns._compacts({}, "codex") is None
    off = cast(Any, SimpleNamespace(compaction={"codex": False}, gateway="litellm"))
    assert campaigns._starting_compaction(off, "codex") is None
    on = cast(Any, SimpleNamespace(compaction={}, gateway="litellm"))
    assert campaigns._starting_compaction(on, "codex") == campaigns._WHERE_WINDOW


def test_a_hosted_start_takes_uncompacted_scores() -> None:
    """Only the own-key gateway compacts, so a hosted start left on adopts the
    uncompacted scores its route runs at, as a hosted round's conversion carries."""
    hosted = cast(Any, SimpleNamespace(compaction={}, gateway=None))
    starting = campaigns._starting_compaction(hosted, "codex")

    assert campaigns._same_compaction("codex", starting, None)
    assert not campaigns._same_compaction("codex", starting, 29_491)


async def test_a_start_reopens_carries_at_another_compact_at_than_its_window() -> None:
    """Once its launch freezes a window, a start left on reopens each carried tile
    whose trial compacted elsewhere, so its campaign keeps one compaction point."""
    session, campaign_id = AsyncMock(), uuid4()
    session.execute.return_value = []
    setup = {"compaction": "codex", "context_length": 32_768}

    await campaigns._reopen_other_compaction(
        session, campaign_id, setup, "codex", datetime(2026, 12, 20, tzinfo=UTC)
    )

    statement = session.execute.await_args.args[0]
    sql = str(statement.compile(dialect=postgresql.dialect()))
    params = statement.compile(dialect=postgresql.dialect()).params
    assert sql.startswith("UPDATE campaign_tasks")
    assert "IS DISTINCT FROM" in sql
    assert "open" in params.values()
    assert 29_491 in params.values()
    assert campaign_id in params.values()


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
                rows, ({}, JUDGE, 1, None), follow_session=follow_session
            )
    else:
        found = campaigns._pick_outside_scores(
            rows, ({}, JUDGE, 1, None), follow_session=follow_session
        )
        assert found[here.campaign_id][1] == {task: trial}
    assert asked_fences == ([(("acme", "alpha"), here.dataset_id)] if asks else [])


def test_a_source_matches_campaigns_on_the_benchmark_it_names() -> None:
    """A custom source filters on its benchmark and a dataset source on its dataset."""
    benchmark, dataset = uuid4(), uuid4()
    custom = CampaignSource(custom_benchmark_id=benchmark).matches()
    assert inline(custom) == f"campaigns.custom_benchmark_id = '{benchmark}'"
    assert (
        inline(CampaignSource(dataset_id=dataset).matches())
        == f"campaigns.dataset_id = '{dataset}'"
    )
