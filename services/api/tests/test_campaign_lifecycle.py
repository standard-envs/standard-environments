"""Unit tests for a campaign's start, join and end, with no database."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from custom_benchmarks_unit_support import ADMIN, OWNER, Result
from selected_reads_support import Reads, asked, bound
from sqlalchemy.dialects import postgresql
from test_campaign_carries import EXISTS, GROUPS, LIVE, campaign, group
from test_campaign_carries import seams as seams  # noqa: F401 -- fixture

# Review finding shown invalid: 19 modules in tests/ import another test module's
# helpers, so these follow that idiom (CLAUDE.md Code 1).
from test_campaign_claims import VERSION
from test_campaigns import launch

from ge_api.db.tables import Campaign
from ge_api.schemas import (
    CampaignJoinRequest,
    CampaignStartRequest,
    RunGroupLaunchRequest,
)
from ge_api.services import (
    campaign_comparison,
    campaigns,
    score_projection,
)
from ge_api.services.campaign_cells import LIVE_STATUSES
from ge_api.services.campaign_source import CampaignSource
from ge_api.services.run_groups import RunGroupForbidden
from ge_core.harbor.harness_releases import UNPINNED_VERSION
from ge_core.ports.identity import Principal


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
    # Every end locks groups in id order, so two ends sharing groups cannot deadlock.
    locked = session.asked[GROUPS][0].compile(dialect=postgresql.dialect())
    assert str(locked).endswith("ORDER BY run_groups.group_id FOR UPDATE")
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


async def test_a_join_naming_no_level_claims_at_the_default_its_campaign_ran_at(
    joining: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A join naming no level on a campaign locked at the CLI's default reaches its
    claim with that default kept, so its group runs at the campaign's level."""
    here = joined()
    here.reasoning_effort = None
    claims: list[campaigns._Join] = []

    async def claim(session: Reads, join: campaigns._Join, *_: Any) -> Any:
        """Record the join claimed."""
        claims.append(join)
        return "joined", None

    async def passed(*_: Any, **__: Any) -> None:
        """Skip a projection, hold, restore or store the join makes around its claim."""

    for name, seam in {
        "hold_campaigns": passed,
        "readopt_open_returned": passed,
        "adopt_scored": passed,
        "_claim_launch_bind": claim,
        "store_starter_may_end": passed,
        "store_campaign_viewer": passed,
    }.items():
        monkeypatch.setattr(campaigns, name, seam)
    monkeypatch.setattr(score_projection, "project_before_locks", passed)
    body = CampaignJoinRequest(
        from_ordinal=0, to_ordinal=4, idempotency_key="join-2", run=launch()
    )

    joined_as = await campaigns.join_campaign(
        Reads({LIVE: [here]}), OWNER, here.campaign_id, body, launch=unlaunched
    )

    assert joined_as == "joined"
    (claimed,) = claims
    assert claimed.run.keeps_default_effort is True
    assert body.run.keeps_default_effort is False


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


async def test_community_start_pins_members_before_claiming_their_total(
    starting: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Community edit between initial count and pin uses the pinned task total."""
    benchmark = uuid4()
    session = Reads({})

    async def hold(session: Reads, join: campaigns._Join) -> None:
        """Record the campaign hold before its member pin."""
        assert join.campaign_id == starting.campaign_id
        session.log.append("hold")

    async def pin(session: Reads, campaign_id: UUID, benchmark_id: UUID) -> int:
        """The member pin is now seventeen tasks, not the earlier count of twenty."""
        assert campaign_id == starting.campaign_id and benchmark_id == benchmark
        session.log.append("pin")
        return 17

    async def prime() -> None:
        """The primer leaves the chosen round unchanged."""

    monkeypatch.setattr(campaigns, "_hold_open", hold)
    monkeypatch.setattr(campaigns, "_pin", pin)
    body = CampaignStartRequest(
        from_ordinal=0,
        to_ordinal=4,
        idempotency_key="start-community",
        run=launch(model_effort="high"),
        custom_benchmark_id=benchmark,
    )

    assert (
        await campaigns.start_campaign(
            session,
            OWNER,
            body,
            harness_versions_enabled=True,
            launch=unlaunched,
            prime=prime,
        )
        == "joined"
    )

    assert session.log[:3] == ["reserve", "hold", "pin"]
    (claim,) = starting.claims
    assert claim.task_total == 17
    assert claim.source.custom_benchmark_id == benchmark
    (update,) = (
        statement
        for statement in session.asked[("update", "Campaign")]
        if "task_total" in statement.compile().params
    )
    assert update.compile().params["task_total"] == 17
    assert starting.campaign_id in bound(update)


async def test_join_recounts_restored_own_tiles_before_outside_adoption(
    joining: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restored own-group tile is recounted and committed before outside adoption."""
    here = joined()
    session = Reads({LIVE: [here]})

    async def hold(session: Reads, ids: set[UUID]) -> None:
        """Record a hold of the joining campaign."""
        assert ids == {here.campaign_id}
        session.log.append("hold")

    async def restore(session: Reads, _now: Any, ids: set[UUID]) -> set[UUID]:
        """An own group finished a returned tile in this campaign."""
        assert ids == {here.campaign_id}
        session.log.append("restore")
        return {here.campaign_id}

    async def recount(session: Reads, ids: set[UUID]) -> None:
        """Record recount of the restored campaign."""
        assert ids == {here.campaign_id}
        session.log.append("recount")

    async def adopt(session: Reads, ids: set[UUID]) -> set[UUID]:
        """No outside score after the restore."""
        assert ids == {here.campaign_id}
        session.log.append("adopt")
        return set()

    async def claim(session: Reads, join: campaigns._Join, *_: Any) -> tuple[str, None]:
        """Claim the requested campaign without launching."""
        assert join.campaign_id == here.campaign_id
        session.log.append("claim")
        return "joined", None

    async def stored(*_: Any, **__: Any) -> None:
        """Skip unrelated viewer stores and projection work."""

    for name, seam in {
        "hold_campaigns": hold,
        "readopt_open_returned": restore,
        "recount_campaigns": recount,
        "adopt_scored": adopt,
        "_claim_launch_bind": claim,
        "store_starter_may_end": stored,
        "store_campaign_viewer": stored,
    }.items():
        monkeypatch.setattr(campaigns, name, seam)
    monkeypatch.setattr(score_projection, "project_before_locks", stored)
    body = CampaignJoinRequest(
        from_ordinal=0, to_ordinal=4, idempotency_key="join-restore", run=launch()
    )

    assert (
        await campaigns.join_campaign(
            session, OWNER, here.campaign_id, body, launch=unlaunched
        )
        == "joined"
    )

    begin = session.log.index("hold")
    assert session.log[begin : begin + 6] == [
        "hold",
        "restore",
        "recount",
        "commit",
        "adopt",
        "claim",
    ]
