"""The batched pass that repairs what a commit missed and publishes campaigns."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER
from test_campaign_cells import (
    RETRYABLE,
    _campaign,
    _cells,
    _evaluated,
    _finish,
    _fresh_campaign,
    _grading,
    _land,
    _plain_job,
    _trial,
)
from test_campaigns_api import _bench, _start
from test_campaigns_custom_api import _community as _custom_community
from test_campaigns_custom_api import _start as _start_custom
from test_round_completion_api import ROUND_DIGEST
from test_z_campaign_version_races import race_sessions as _race_sessions

from ge_api.db import background
from ge_api.db import session as db_session
from ge_api.db.tables import (
    AnalyzeBoardPart,
    Campaign,
    CampaignTask,
    CanonicalDatasetTask,
    CompletedRound,
    Contributor,
    JobSubmission,
    LeaderboardGroup,
    RunGroupAttemptExecution,
    ScoreRefreshQueue,
    Task,
    User,
    UserCapability,
)
from ge_api.deps import get_session
from ge_api.services import campaign_cells, campaign_reconcile, score_projection
from ge_api.services.analyze_rebuild import set_rebuild_starter
from ge_api.services.analyze_stats import mark_family_boards
from ge_api.services.campaign_cells import NOT_COMPARABLE
from ge_api.services.campaign_reconcile import (
    ABANDONED_AFTER,
    _publish,
    reconcile_campaigns,
)
from ge_api.services.completed_rounds import membership_digest
from ge_api.services.dataset_groups import COMMUNITY_KEY
from ge_api.services.group_owners import dataset_owner
from ge_api.testing import as_user, drain_score_queue, statement_log
from ge_core.models.user import ContributorStatus
from ge_core.ports.identity import Capability, Role
from ge_core.ports.runner import RunStatus

race_sessions = _race_sessions

OTHER_DIGEST = "sha256:" + "6" * 64
EARLIER_VERSION = "0.155.0"


async def _dataset_id(session, started: dict) -> UUID:
    """The benchmark a campaign runs."""
    return await session.scalar(
        sa.select(Campaign.dataset_id).where(
            Campaign.campaign_id == UUID(started["campaign_id"])
        )
    )


async def _stray_claim(session, started: dict, *, age: timedelta) -> int:
    """A claim whose launch never bound, as a crash between the commits leaves one."""
    dataset_id = await _dataset_id(session, started)
    taken = sa.select(CampaignTask.task_id).where(
        CampaignTask.campaign_id == UUID(started["campaign_id"])
    )
    member = (
        await session.execute(
            sa.select(
                CanonicalDatasetTask.task_id,
                CanonicalDatasetTask.ordinal,
                CanonicalDatasetTask.harbor_name,
            )
            .where(
                CanonicalDatasetTask.dataset_id == dataset_id,
                CanonicalDatasetTask.task_id.not_in(taken),
            )
            .order_by(CanonicalDatasetTask.ordinal)
            .limit(1)
        )
    ).one()
    session.add(
        CampaignTask(
            campaign_id=UUID(started["campaign_id"]),
            task_id=member.task_id,
            ordinal=member.ordinal,
            task_name=member.harbor_name,
            state="claimed",
            contributor_user_id=USER,
            contributor_ref="ref",
            contributor_label="Contributor",
            join_key="stray",
            claimed_at=datetime.now(UTC) - age,
        )
    )
    await session.commit()
    return member.ordinal


async def _community(session, dataset_id: UUID) -> LeaderboardGroup | None:
    """The dataset's Community row, as committed."""
    return await session.scalar(
        sa.select(LeaderboardGroup)
        .where(
            LeaderboardGroup.dataset_id == dataset_id,
            LeaderboardGroup.system_key == COMMUNITY_KEY,
        )
        .execution_options(populate_existing=True)
    )


async def _complete(client, session, fake_catalogs):
    """A two-task campaign with both tasks scored."""
    started, jobs = await _campaign(client, session, fake_catalogs, total=2)
    for job in jobs:
        await _land(session, job, reward=1.0)
    assert (await _fresh_campaign(session, started)).status == "complete"
    return started, jobs


async def test_a_cell_the_drain_missed_is_repaired(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A failed campaign step costs one sweep's wait, not the task."""
    started, jobs = await _campaign(client, session, fake_catalogs)

    async def broken(*_args, **_kwargs):
        """Fail the cell step inside the commit."""
        raise RuntimeError("campaign step failed")

    with monkeypatch.context() as patch:
        patch.setattr(campaign_cells, "recompute_cells", broken)
        await _land(session, jobs[0], reward=0.5)
    [missed, _] = await _cells(session, started["campaign_id"])
    assert missed.state == "claimed"

    await reconcile_campaigns(session)

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.reward) == ("finished", 0.5)
    campaign = await _fresh_campaign(session, started)
    assert campaign.finished_count == 1


async def test_a_failed_projection_keeps_its_task_until_the_score_lands(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A queued score is still owed, so a finished job is not yet an unscored one."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    [held, _] = await _cells(session, started["campaign_id"])
    group_id = held.group_id

    async def broken(*_args, **_kwargs):
        """Fail the projection inside the job's own commit."""
        raise RuntimeError("projection failed")

    with monkeypatch.context() as patch:
        patch.setattr(score_projection, "project_changes", broken)
        await _land(session, jobs[0], reward=0.5)
        await reconcile_campaigns(session)

        [waiting, _] = await _cells(session, started["campaign_id"])
        assert (waiting.state, waiting.group_id) == ("claimed", group_id)

    await drain_score_queue(session)
    await session.commit()

    [scored, _] = await _cells(session, started["campaign_id"])
    assert (scored.state, scored.reward) == ("finished", 0.5)


async def test_a_queued_score_is_projected_before_the_sweep_holds_its_campaigns(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """The sweep projects a queued score before it holds its campaigns, so it commits
    and the cell finishes; projecting after the hold raises `LockOrderError`."""
    started, jobs = await _campaign(client, session, fake_catalogs)

    async def broken(*_args, **_kwargs):
        """Fail the projection inside the job's own commit."""
        raise RuntimeError("projection failed")

    with monkeypatch.context() as patch:
        patch.setattr(score_projection, "project_changes", broken)
        await _land(session, jobs[0], reward=0.5)
    queued = sa.select(sa.func.count(ScoreRefreshQueue.queue_id))
    assert await session.scalar(queued)

    await reconcile_campaigns(session)

    assert await session.scalar(queued) == 0
    [scored, _] = await _cells(session, started["campaign_id"])
    assert (scored.state, scored.reward) == ("finished", 0.5)


async def test_a_retry_decided_after_the_terminal_commit_returns_the_task(
    client, session, users, fake_catalogs
) -> None:
    """The scheduler's decision writes no job, so only the sweep can see it."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    await _trial(session, jobs[0], reward=None, exception="RateLimitError")
    await _finish(session, jobs[0], RunStatus.FAILED, **RETRYABLE)
    [waiting, _] = await _cells(session, started["campaign_id"])
    assert waiting.state == "running"
    await session.execute(
        sa.update(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.job_id == jobs[0].job_id)
        .values(
            automatic_retry_decision="retry_count_exhausted",
            automatic_retry_evaluated_at=datetime.now(UTC),
        )
    )
    await session.commit()

    await reconcile_campaigns(session)

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.return_count) == ("open", 1)


async def test_an_old_unbound_claim_is_freed_and_a_new_one_left(
    client, session, users, fake_catalogs
) -> None:
    """A launch in flight keeps its claim; one past the limit lost its launch."""
    started, _ = await _campaign(client, session, fake_catalogs)
    old = await _stray_claim(session, started, age=ABANDONED_AFTER + timedelta(1))
    new = await _stray_claim(session, started, age=timedelta(minutes=1))

    await reconcile_campaigns(session)

    cells = {c.ordinal: c for c in await _cells(session, started["campaign_id"])}
    assert (cells[old].state, cells[old].contributor_user_id) == ("open", None)
    assert cells[old].return_count == 0
    assert cells[new].state == "claimed"


async def test_an_ended_campaign_frees_its_unbound_claims(
    client, session, users, fake_catalogs
) -> None:
    """An end that crashed a join's cleanup leaves no tile claimed forever."""
    started, _ = await _campaign(client, session, fake_catalogs)
    stray = await _stray_claim(session, started, age=ABANDONED_AFTER + timedelta(1))
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == UUID(started["campaign_id"]))
        .values(status="ended")
    )
    await session.commit()

    await reconcile_campaigns(session)

    cells = {c.ordinal: c for c in await _cells(session, started["campaign_id"])}
    assert cells[stray].state == "open"


async def test_an_abandoned_start_is_deleted_and_a_recent_one_left(
    client, session, users, fake_catalogs
) -> None:
    """A dead start would hold its setup's unique index forever."""
    started, _ = await _campaign(client, session, fake_catalogs)
    dataset_id = await _dataset_id(session, started)
    now = datetime.now(UTC)

    def starting(model: str, created_at: datetime) -> Campaign:
        """A campaign row whose start never committed."""
        return Campaign(
            dataset_id=dataset_id,
            started_by=USER,
            status="starting",
            setup={},
            harness="codex",
            harness_version="0.156.1",
            provider="openai",
            model=model,
            task_total=2,
            created_at=created_at,
        )

    session.add_all(
        [
            starting("dead", now - ABANDONED_AFTER - timedelta(1)),
            starting("alive", now),
        ]
    )
    await session.commit()

    await reconcile_campaigns(session)

    left = await session.scalars(
        sa.select(Campaign.model).where(Campaign.status == "starting")
    )
    assert list(left) == ["alive"]


async def test_a_full_campaign_the_join_missed_fires_and_wakes_dispatch(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A crash between the last pledge and its fire costs one sweep's wait."""
    dataset_id, run = await _bench(client, session, fake_catalogs, count=2)
    started = await _start(client, dataset_id, run, first=0, last=1)
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == UUID(started["campaign_id"]))
        .values(status="filling", fired_at=None)
    )
    await session.commit()
    wakes: list[bool] = []

    async def wake() -> None:
        """Record the dispatcher pass the commit asks for."""
        wakes.append(True)

    monkeypatch.setattr(db_session, "_waker", wake)

    await reconcile_campaigns(session)
    await asyncio.sleep(0)

    campaign = await _fresh_campaign(session, started)
    assert campaign.status == "open"
    assert campaign.fired_at is not None
    assert wakes == [True]


async def test_an_open_campaign_the_old_api_wrote_gets_its_fired_at(
    client, session, users, fake_catalogs
) -> None:
    """Migrate runs before Deploy, so the old API can still write an open row with no
    fired_at; the next recount stamps it, or ending it would read as never run."""
    dataset_id, run = await _bench(client, session, fake_catalogs, count=2)
    started = await _start(client, dataset_id, run, first=0, last=1)
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == UUID(started["campaign_id"]))
        .values(status="open", fired_at=None)
    )
    await session.commit()

    await reconcile_campaigns(session)

    campaign = await _fresh_campaign(session, started)
    assert campaign.fired_at == campaign.created_at


async def test_a_missed_completion_is_caught(
    client, session, users, fake_catalogs
) -> None:
    """Two last tasks racing each read the other as open; the recount settles it."""
    started, _ = await _complete(client, session, fake_catalogs)
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == UUID(started["campaign_id"]))
        .values(status="open", completed_at=None, finished_count=1)
    )
    await session.commit()

    await reconcile_campaigns(session)

    campaign = await _fresh_campaign(session, started)
    assert campaign.status == "complete"
    assert campaign.finished_count == 2


async def test_a_finished_campaign_publishes_community(
    client, session, users, fake_catalogs
) -> None:
    """R29: a public group appears, naming the pair the pool observed, for everyone."""
    started, _ = await _complete(client, session, fake_catalogs)
    dataset_id = await _dataset_id(session, started)

    published = await reconcile_campaigns(session)

    assert published == 1
    group = await _community(session, dataset_id)
    assert group is not None
    assert group.kind == "public"
    assert group.definition["name"] == "Community"
    assert group.definition["harness_versions"] == {"codex": ["0.156.1"]}
    assert group.definition["harness_models"] == {
        "codex": {"0.156.1": [["openai", "gpt-5.4-mini"]]}
    }
    assert len(group.definition["task_ids"]) == 2
    campaign = await _fresh_campaign(session, started)
    assert campaign.published_at is not None
    assert campaign.publish_error is None
    read = await client.get(
        f"/datasets/{dataset_id}/leaderboard/groups", headers=as_user(USER)
    )
    assert read.status_code == 200, read.text
    assert "Community" in [row["name"] for row in read.json()["groups"]]


async def test_a_new_community_starts_from_the_complete_rounds(
    client, session, users, fake_catalogs
) -> None:
    """The team's row lands beside every setup that already finished this benchmark."""
    started, jobs = await _campaign(client, session, fake_catalogs, total=2)
    dataset_id = await _dataset_id(session, started)
    earlier = await _plain_job(session, jobs[0].task_id)
    round_trial = await _land(
        session, earlier, digest=OTHER_DIGEST, version=EARLIER_VERSION
    )
    session.add(
        CompletedRound(
            dataset_id=dataset_id,
            config_digest=OTHER_DIGEST,
            round_pool="community",
            round_number=1,
            member_trial_ids=[round_trial.trial_id],
            membership_digest=membership_digest([round_trial.trial_id]),
            completed_at=datetime.now(UTC),
        )
    )
    await session.commit()
    for job in jobs:
        await _land(session, job)

    await reconcile_campaigns(session)

    group = await _community(session, dataset_id)
    assert group.definition["harness_versions"] == {
        "codex": [EARLIER_VERSION, "0.156.1"]
    }


async def test_a_second_campaign_extends_community_without_duplicates(
    client, session, users, fake_catalogs
) -> None:
    """A later setup joins the one group, and its row in the list keeps its place."""
    dataset_id, run = await _bench(client, session, fake_catalogs, count=2)
    first = await _start(client, dataset_id, run)
    second = await _start(
        client,
        dataset_id,
        {**run, "harness_versions": {"codex": EARLIER_VERSION}},
        key="second",
    )
    for started, version in ((first, "0.156.1"), (second, EARLIER_VERSION)):
        for cell in await _cells(session, started["campaign_id"]):
            job = await session.get(JobSubmission, cell.job_id)
            await _land(session, job, version=version)
        await reconcile_campaigns(session)

    rows = await session.scalars(
        sa.select(LeaderboardGroup).where(
            LeaderboardGroup.dataset_id == UUID(dataset_id)
        )
    )
    [group] = list(rows)
    assert group.definition["harness_versions"] == {"codex": ["0.155.0", "0.156.1"]}
    assert group.definition["harness_models"]["codex"]["0.155.0"] == [
        ["openai", "gpt-5.4-mini"]
    ]


async def test_a_renamed_community_is_still_found(
    client, session, users, fake_catalogs
) -> None:
    """The key finds it, so an admin's rename never makes a second group."""
    started, _ = await _complete(client, session, fake_catalogs)
    dataset_id = await _dataset_id(session, started)
    await reconcile_campaigns(session)
    group = await _community(session, dataset_id)
    group.definition = {**group.definition, "name": "Everyone"}
    await session.commit()

    await reconcile_campaigns(session)
    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(LeaderboardGroup)
        .where(LeaderboardGroup.dataset_id == dataset_id)
    )

    assert count == 1


async def test_an_admins_group_named_community_is_adopted(
    client, session, users, fake_catalogs
) -> None:
    """Its name would refuse a new group on every pass, so it becomes the group."""
    started, jobs = await _complete(client, session, fake_catalogs)
    dataset_id = await _dataset_id(session, started)
    task_ids = [str(job.task_id) for job in jobs]
    group_id = uuid4()
    session.add(
        dataset_owner(dataset_id, "public", "dev-admin").row(
            group_id,
            0,
            {
                "group_id": str(group_id),
                "name": " community ",
                "task_ids": task_ids,
                "harness_versions": {"codex": ["0.100.0"]},
                "harness_models": {"codex": {"0.100.0": [["openai", "old"]]}},
                "task_families": {},
            },
        )
    )
    await session.commit()

    await reconcile_campaigns(session)

    group = await _community(session, dataset_id)
    assert group.group_id == group_id
    assert group.definition["harness_versions"]["codex"] == ["0.100.0", "0.156.1"]
    assert (await _fresh_campaign(session, started)).published_at is not None


async def test_publishing_twice_changes_nothing(
    client, session, users, fake_catalogs
) -> None:
    """The second pass finds the campaign published and leaves every row alone."""
    started, _ = await _complete(client, session, fake_catalogs)
    dataset_id = await _dataset_id(session, started)
    assert await reconcile_campaigns(session) == 1
    definition = dict((await _community(session, dataset_id)).definition)
    stamp = (await _fresh_campaign(session, started)).published_at

    assert await reconcile_campaigns(session) == 0

    assert (await _community(session, dataset_id)).definition == definition
    assert (await _fresh_campaign(session, started)).published_at == stamp


async def test_a_campaign_of_two_digests_publishes_nothing(
    client, session, users, fake_catalogs
) -> None:
    """A split would fill two half rounds, so the board says why it stayed private."""
    started, jobs = await _campaign(client, session, fake_catalogs, total=2)
    await _land(session, jobs[0], digest=ROUND_DIGEST)
    await _land(session, jobs[1], digest=OTHER_DIGEST)

    assert await reconcile_campaigns(session) == 0

    campaign = await _fresh_campaign(session, started)
    assert campaign.status == "complete"
    assert campaign.published_at is None
    assert "more than one setup" in campaign.publish_error
    assert await _community(session, await _dataset_id(session, started)) is None


@pytest.mark.parametrize(
    "task_fact",
    [{"source_build": True}, {"continues": True}],
    ids=("image-kind", "continuation"),
)
async def test_a_benchmark_of_two_task_kinds_still_publishes(
    client, session, users, fake_catalogs, task_fact
) -> None:
    """Both values follow the task and are outside a round's identity, so its tiles
    share one digest whichever kind each task is (`ROUND_EXCLUDED_PATHS`)."""
    started, jobs = await _campaign(client, session, fake_catalogs, total=2)
    await _land(session, jobs[0], digest=ROUND_DIGEST)
    await _land(session, jobs[1], digest=ROUND_DIGEST, **task_fact)

    assert await reconcile_campaigns(session) == 1

    campaign = await _fresh_campaign(session, started)
    assert campaign.publish_error is None
    assert await _community(session, await _dataset_id(session, started)) is not None


async def test_one_pass_costs_the_same_over_many_campaigns(
    client, session, users, fake_catalogs
) -> None:
    """Live campaigns are read and recounted in a statement each, never one per row."""
    dataset_id, run = await _bench(client, session, fake_catalogs, count=4)
    await _start(client, dataset_id, run)
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:
        """Keep each statement but the savepoint's own."""
        if "SAVEPOINT" not in statement:
            statements.append(statement)

    engine = (await session.connection()).engine.sync_engine
    sa.event.listen(engine, "before_cursor_execute", record)
    await reconcile_campaigns(session)
    one = len(statements)
    await _start(
        client,
        dataset_id,
        {**run, "harness_versions": {"codex": EARLIER_VERSION}},
        first=2,
        last=3,
        key="second",
    )
    statements.clear()
    await reconcile_campaigns(session)
    sa.event.remove(engine, "before_cursor_execute", record)

    assert len(statements) == one


async def _held_campaign(
    client, session, dataset_id, run, version: str, *, split: bool
) -> dict:
    """Start a campaign on *version* and land both tasks: split across two setups, or
    blocked on a score the leaderboard cannot count yet."""
    started = await _start(
        client,
        dataset_id,
        {**run, "harness_versions": {"codex": version}},
        key=version,
    )
    first, second = [
        await session.get(JobSubmission, cell.job_id)
        for cell in await _cells(session, started["campaign_id"])
    ]
    await _land(session, first, reward=1.0, version=version)
    if split:
        await _land(session, second, version=version, digest=OTHER_DIGEST)
    else:
        await _land(session, second, reward=1.0, version=version, configured=False)
    return started


async def test_unchanged_blocked_and_split_campaigns_cost_a_fixed_read(
    client, session, users, fake_catalogs
) -> None:
    """A pass over blocked and split campaigns that nothing changed runs the same reads
    for two as for three, and takes no lock, writes nothing and commits nothing."""
    dataset_id, run = await _bench(client, session, fake_catalogs, count=2)
    await _held_campaign(client, session, dataset_id, run, "0.156.1", split=False)
    split = await _held_campaign(
        client, session, dataset_id, run, EARLIER_VERSION, split=True
    )
    assert await reconcile_campaigns(session) == 0
    assert (await _fresh_campaign(session, split)).publish_error is not None

    async def one_pass() -> tuple[list[str], int]:
        """The statements of `_publish` but the savepoints', and its commits."""
        with statement_log(session) as log:
            assert await _publish(session, datetime.now(UTC)) == 0
        return (
            [s for s in log if "SAVEPOINT" not in s],
            sum(s.startswith("RELEASE") for s in log),
        )

    two, two_commits = await one_pass()
    await _held_campaign(client, session, dataset_id, run, "0.154.0", split=False)
    assert await reconcile_campaigns(session) == 0
    three, three_commits = await one_pass()

    assert len(three) == len(two)
    assert (two_commits, three_commits) == (0, 0)
    locking = ("FOR UPDATE", "FOR NO KEY UPDATE", "pg_advisory")
    assert not [
        s
        for s in two + three
        if not s.lstrip().startswith("SELECT") or any(k in s for k in locking)
    ]


async def _hand_back(session, started: dict, ordinal: int = 0, **columns) -> None:
    """Leave one tile as a hand-back wrote it: open, its holder cleared, one return."""
    await session.execute(
        sa.update(CampaignTask)
        .where(
            CampaignTask.campaign_id == UUID(started["campaign_id"]),
            CampaignTask.ordinal == ordinal,
        )
        .values(
            **{
                **campaign_cells.open_cell(datetime.now(UTC)),
                "return_count": 1,
                "last_failure": "not_comparable",
                **columns,
            }
        )
    )
    await session.commit()


async def test_a_handed_back_task_its_group_scored_is_finished_by_the_sweep(
    client, session, users, fake_catalogs
) -> None:
    """A score the campaign once refused is the task's result, so nobody runs or pays
    for it again; it keeps the mark until the leaderboard can count it."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    trial = await _land(session, jobs[0], reward=0.5, configured=False)
    await _hand_back(session, started)

    await reconcile_campaigns(session)

    [first, second] = await _cells(session, started["campaign_id"])
    assert (first.state, first.reward) == ("finished", 0.5)
    assert (first.trial_id, first.job_id) == (trial.trial_id, jobs[0].job_id)
    assert first.group_id == UUID(started["group_id"])
    assert (first.contributor_user_id, first.contributor_ref) == (
        USER,
        second.contributor_ref,
    )
    assert first.claimed_at is not None
    assert (first.last_failure, first.return_count) == ("not_comparable", 1)
    campaign = await _fresh_campaign(session, started)
    assert (campaign.finished_count, campaign.score_so_far) == (1, 0.5)


async def test_a_handed_back_task_someone_took_again_stays_theirs(
    client, session, users, fake_catalogs
) -> None:
    """The sweep reads open tiles only, so a new claim keeps its task."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    await _land(session, jobs[0], reward=0.5, configured=False)
    await _hand_back(
        session,
        started,
        state="claimed",
        contributor_user_id=USER,
        contributor_ref="ref",
        contributor_label="Contributor",
        join_key="again",
        claimed_at=datetime.now(UTC),
    )

    await reconcile_campaigns(session)

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.group_id, first.reward) == ("claimed", None, None)


async def test_a_handed_back_task_on_a_newer_version_is_left_open(
    client, session, users, fake_catalogs
) -> None:
    """A tile that moved to a newer task version has no run of that version."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    await _land(session, jobs[0], reward=0.5, configured=False)
    await _hand_back(session, started, task_id=uuid4())

    await reconcile_campaigns(session)

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.return_count) == ("open", 1)


async def test_a_handed_back_task_short_of_its_attempts_stays_open(
    client, session, users, fake_catalogs
) -> None:
    """One score of two does not finish a task, and the sweep adds no return."""
    started, jobs = await _campaign(client, session, fake_catalogs, attempts=2)
    await _trial(session, jobs[0], reward=1.0)
    await _land(session, jobs[0], reward=None, exception="RuntimeError")
    [returned, _] = await _cells(session, started["campaign_id"])
    assert (returned.state, returned.return_count) == ("open", 1)

    await reconcile_campaigns(session)

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.return_count) == ("open", 1)


async def test_a_campaign_with_an_uncounted_score_waits_to_publish(
    client, session, users, fake_catalogs
) -> None:
    """Publishing a round short of a task would hide its score; waiting is no failed
    publish, and the campaign publishes once the leaderboard counts every task."""
    started, jobs = await _campaign(client, session, fake_catalogs, total=2)
    await _land(session, jobs[0], reward=1.0)
    uncounted = await _land(session, jobs[1], reward=1.0, configured=False)
    assert (await _fresh_campaign(session, started)).status == "complete"

    assert await reconcile_campaigns(session) == 0

    campaign = await _fresh_campaign(session, started)
    assert campaign.published_at is None
    assert campaign.publish_error is None
    assert await _community(session, await _dataset_id(session, started)) is None

    uncounted.evaluation_config = _evaluated()
    uncounted.evaluation_config_digest = ROUND_DIGEST
    await session.commit()

    assert await reconcile_campaigns(session) == 1
    campaign = await _fresh_campaign(session, started)
    assert (campaign.published_at is not None, campaign.publish_error) == (True, None)


async def test_a_mark_the_drain_missed_clearing_is_cleared_by_the_sweep(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A failed campaign step on the commit that made the trial count leaves the mark;
    the sweep reads marked tiles whose trial now counts, so publishing is not held."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    trial = await _land(session, jobs[0], reward=0.5, configured=False)

    async def broken(*_args, **_kwargs):
        """Fail the cell step inside the commit."""
        raise RuntimeError("campaign step failed")

    with monkeypatch.context() as patch:
        patch.setattr(campaign_cells, "recompute_cells", broken)
        trial.evaluation_config = _evaluated()
        trial.evaluation_config_digest = ROUND_DIGEST
        await session.commit()
    [missed, _] = await _cells(session, started["campaign_id"])
    assert (missed.state, missed.last_failure) == ("finished", "not_comparable")

    await reconcile_campaigns(session)

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.reward, first.last_failure) == ("finished", 0.5, None)


async def test_a_mark_a_missed_regrade_would_clear_is_cleared_by_the_sweep(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A regrade is another trial of the held one's family; when its campaign step
    fails, the sweep still finds the family's counted grade and moves the tile to it."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    original = await _land(session, jobs[0], reward=0.5, configured=False)
    regrade = await _grading(session, jobs[0], original)

    async def broken(*_args, **_kwargs):
        """Fail the cell step inside the commit."""
        raise RuntimeError("campaign step failed")

    with monkeypatch.context() as patch:
        patch.setattr(campaign_cells, "recompute_cells", broken)
        made = await _land(session, regrade, reward=0.75)
    [missed, _] = await _cells(session, started["campaign_id"])
    assert (missed.trial_id, missed.last_failure) == (
        original.trial_id,
        "not_comparable",
    )

    await reconcile_campaigns(session)

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.trial_id, first.reward, first.last_failure) == (
        made.trial_id,
        0.75,
        None,
    )


async def _seed_race_users(session) -> None:
    """Seed the dev principals on a race database: a copy of the `users` fixture in
    `ge_api/testing.py`, writing the same rows; keep the two in step."""
    session.add_all(
        [
            User(
                user_id="dev-contributor",
                role=Role.CONTRIBUTOR,
                display_name="Dev Contributor",
            ),
            User(
                user_id="dev-reviewer",
                role=Role.CONTRIBUTOR,
                display_name="Dev Reviewer",
            ),
            User(user_id="dev-lab", role=Role.LAB, display_name="Dev Lab"),
            User(user_id="dev-dev", role=Role.DEV, display_name="Dev Friend"),
            User(user_id="dev-admin", role=Role.ADMIN, display_name="Dev Admin"),
        ]
    )
    await session.flush()
    session.add(
        UserCapability(user_id="dev-reviewer", capability=Capability.CAN_REVIEW)
    )
    session.add_all(
        [
            Contributor(
                user_id="dev-contributor",
                handle="dev-contributor",
                status=ContributorStatus.ACTIVE,
            ),
            Contributor(
                user_id="dev-reviewer",
                handle="dev-reviewer",
                status=ContributorStatus.CORE,
            ),
        ]
    )
    await session.flush()


async def _race_complete(
    race_sessions, api_app, fake_catalogs, *, kind: str, second: bool = False
) -> tuple[dict, UUID | None, dict | None]:
    """Commit one complete unpublished campaign, a Library or a Community one, and a
    second one under another setup when *second* is set."""
    import httpx

    previous = api_app.dependency_overrides.get(get_session)
    async with race_sessions() as setup:
        await _seed_race_users(setup)

        async def _override():
            """Yield the race setup session across launch requests."""
            yield setup

        api_app.dependency_overrides[get_session] = _override
        try:
            transport = httpx.ASGITransport(app=api_app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as race_client:
                other = None
                if kind == "library":
                    dataset_str, run = await _bench(
                        race_client, setup, fake_catalogs, count=2
                    )
                    started = await _start(race_client, dataset_str, run)
                    targets = [(started, "0.156.1")]
                    if second:
                        other = await _start(
                            race_client,
                            dataset_str,
                            {**run, "harness_versions": {"codex": EARLIER_VERSION}},
                            key="second",
                        )
                        targets.append((other, EARLIER_VERSION))
                    dataset_id = UUID(dataset_str)
                else:
                    benchmark_id, run, _ = await _custom_community(
                        race_client, setup, fake_catalogs, count=2
                    )
                    started = await _start_custom(race_client, benchmark_id, run)
                    targets = [(started, "0.156.1")]
                    dataset_id = None
                for item, version in targets:
                    for cell in await _cells(setup, item["campaign_id"]):
                        job = await setup.get(JobSubmission, cell.job_id)
                        await _land(setup, job, reward=1.0, version=version)
            await setup.commit()
        finally:
            if previous is None:
                api_app.dependency_overrides.pop(get_session, None)
            else:
                api_app.dependency_overrides[get_session] = previous
        return started, dataset_id, other


async def _race_library(
    race_sessions, api_app, fake_catalogs, *, second: bool = False
) -> tuple[dict, UUID, dict | None]:
    """`_race_complete` for a Library benchmark, whose dataset id is never None."""
    started, dataset_id, other = await _race_complete(
        race_sessions, api_app, fake_catalogs, kind="library", second=second
    )
    assert dataset_id is not None
    return started, dataset_id, other


def _after_sorting(session, then) -> None:
    """Run the async *then* once, right after the pass's three batched reads (due list,
    marked tiles, setups) sort its candidates and before it locks any of them."""
    original = session.execute
    reads = 0

    async def sorted_execute(statement, *args, **kwargs):
        """Run `execute`, then *then* once after the third read completes."""
        nonlocal reads
        result = await original(statement, *args, **kwargs)
        reads += 1
        if reads == 3:
            await then()
        return result

    session.execute = sorted_execute


async def _mark_task(race_sessions, campaign_id: UUID, **values) -> None:
    """Commit *values* onto a campaign's first task, from a session of its own."""
    async with race_sessions() as writer:
        await writer.execute(
            sa.update(CampaignTask)
            .where(CampaignTask.campaign_id == campaign_id, CampaignTask.ordinal == 0)
            .values(**values)
        )
        await writer.commit()


async def _mark_campaign(race_sessions, campaign_id: UUID, **values) -> None:
    """Commit *values* onto a campaign row, from a session of its own."""
    async with race_sessions() as writer:
        await writer.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == campaign_id)
            .values(**values)
        )
        await writer.commit()


@pytest.mark.parametrize("kind", ["library", "community"])
async def test_concurrent_publishers_stamp_a_campaign_once(
    race_sessions, api_app, fake_catalogs, kind
) -> None:
    """Two publishers that sorted the same campaign ready stamp it once, with the
    winner's time, and write at most one Community group (none for a custom one)."""
    started, dataset_id, _ = await _race_complete(
        race_sessions, api_app, fake_catalogs, kind=kind
    )
    first_at = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
    second_at = datetime(2026, 11, 19, 12, 5, tzinfo=UTC)
    enumerated = asyncio.Barrier(2)

    async with race_sessions() as s1, race_sessions() as s2:
        _after_sorting(s1, enumerated.wait)
        _after_sorting(s2, enumerated.wait)
        async with asyncio.timeout(20):
            c1, c2 = await asyncio.gather(
                _publish(s1, first_at), _publish(s2, second_at)
            )

    assert (c1 + c2, sorted((c1, c2))) == (1, [0, 1])
    winner_at = first_at if c1 == 1 else second_at
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert (campaign.published_at, campaign.publish_error) == (winner_at, None)
        groups = list(
            await verify.scalars(
                sa.select(LeaderboardGroup).where(
                    LeaderboardGroup.system_key == COMMUNITY_KEY
                )
            )
        )
        if kind == "library":
            assert [g.dataset_id for g in groups] == [dataset_id]
        else:
            assert groups == []


async def test_a_stale_candidate_waits_when_marked_and_clears_stale_error(
    race_sessions, api_app, fake_catalogs
) -> None:
    """A campaign marked after the sweep sorted it ready waits, its stale error clears,
    and the first sweep after the mark clears publishes it."""
    started, dataset_id, _ = await _race_library(race_sessions, api_app, fake_catalogs)
    campaign_id = UUID(started["campaign_id"])
    first_at = datetime(2026, 11, 19, 13, 0, tzinfo=UTC)
    second_at = datetime(2026, 11, 19, 13, 5, tzinfo=UTC)

    async def mark_and_err() -> None:
        """Mark the first task not comparable and leave a stale error."""
        await _mark_task(race_sessions, campaign_id, last_failure=NOT_COMPARABLE)
        await _mark_campaign(race_sessions, campaign_id, publish_error="stale error")

    async with race_sessions() as s1:
        _after_sorting(s1, mark_and_err)
        assert await _publish(s1, first_at) == 0
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert (campaign.published_at, campaign.publish_error) == (None, None)
        assert await _community(verify, dataset_id) is None
    await _mark_task(race_sessions, campaign_id, last_failure=None)
    async with race_sessions() as s2:
        assert await _publish(s2, second_at) == 1
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert (campaign.published_at, campaign.publish_error) == (second_at, None)
        assert await _community(verify, dataset_id) is not None


async def test_a_failed_dataset_save_rolls_back_group_marks_and_ask_then_retries(
    race_sessions, api_app, fake_catalogs, monkeypatch
) -> None:
    """A failure after the boards are marked rolls back the group, the marks and their
    rebuild ask, records the error, and the retry starts one rebuild."""
    started, dataset_id, _ = await _race_library(race_sessions, api_app, fake_catalogs)
    first_at = datetime(2026, 11, 19, 14, 0, tzinfo=UTC)
    second_at = datetime(2026, 11, 19, 14, 5, tzinfo=UTC)
    real_mark = campaign_reconcile.mark_dataset_boards
    starts: list[tuple] = []

    async def start(*args) -> None:
        """Record one post-commit rebuild start."""
        starts.append(args)

    async def mark_then_fail(session, ds_id, groups) -> None:
        """Mark the boards for real, then fail inside the publish savepoint."""
        await real_mark(session, ds_id, groups)
        raise RuntimeError("dataset board mark failed")

    set_rebuild_starter(start)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(campaign_reconcile, "mark_dataset_boards", mark_then_fail)
            async with race_sessions() as s1:
                assert await _publish(s1, first_at) == 0
        await background.drain_beside()
        async with race_sessions() as verify:
            campaign = await _fresh_campaign(verify, started)
            assert campaign.published_at is None
            assert campaign.publish_error == campaign_reconcile._PUBLISH_FAILED
            assert await _community(verify, dataset_id) is None
            marks = await verify.scalar(
                sa.select(sa.func.count()).select_from(AnalyzeBoardPart)
            )
            assert marks == 0
        assert starts == []
        async with race_sessions() as s2:
            assert await _publish(s2, second_at) == 1
        await background.drain_beside()
    finally:
        set_rebuild_starter(None)
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert (campaign.published_at, campaign.publish_error) == (second_at, None)
        assert await _community(verify, dataset_id) is not None
    assert len(starts) == 1


async def test_a_blocked_campaign_is_never_locked_by_the_sweep(
    race_sessions, api_app, fake_catalogs, monkeypatch
) -> None:
    """A blocked campaign takes no row lock, so a writer can lock it with no wait while
    the next one publishes, and that one still publishes."""
    first, _, second = await _race_library(
        race_sessions, api_app, fake_catalogs, second=True
    )
    assert second is not None
    first_id, second_id = UUID(first["campaign_id"]), UUID(second["campaign_id"])
    real_mark = campaign_reconcile.mark_dataset_boards
    probed: list[bool] = []
    await _mark_task(race_sessions, first_id, last_failure=NOT_COMPARABLE)
    await _mark_campaign(
        race_sessions, first_id, completed_at=datetime(2026, 11, 19, 10, 0, tzinfo=UTC)
    )
    await _mark_campaign(
        race_sessions, second_id, completed_at=datetime(2026, 11, 19, 10, 5, tzinfo=UTC)
    )

    async def probe_then_mark(session, ds_id, groups) -> None:
        """While the second publishes, lock the first with no wait, then mark."""
        async with race_sessions() as probe:
            locked = await probe.scalar(
                sa.select(Campaign.campaign_id)
                .where(Campaign.campaign_id == first_id)
                .with_for_update(nowait=True)
            )
            probed.append(locked == first_id)
            await probe.rollback()
        await real_mark(session, ds_id, groups)

    with monkeypatch.context() as patch:
        patch.setattr(campaign_reconcile, "mark_dataset_boards", probe_then_mark)
        async with race_sessions() as pub:
            assert await _publish(pub, datetime(2026, 11, 19, 15, 0, tzinfo=UTC)) == 1
    assert probed == [True]
    async with race_sessions() as verify:
        assert (await _fresh_campaign(verify, first)).published_at is None
        assert (await _fresh_campaign(verify, second)).published_at is not None


async def test_c4_score_mark_then_campaign_concurrent_with_publication(
    race_sessions, api_app, fake_catalogs, monkeypatch, caplog
) -> None:
    """A score's Analyze mark then campaign recount and a Library publication overlap
    without a deadlock: both take the marks, then the campaign row."""
    first, dataset_id, second = await _race_library(
        race_sessions, api_app, fake_catalogs, second=True
    )
    assert second is not None
    first_id, second_id = UUID(first["campaign_id"]), UUID(second["campaign_id"])
    async with race_sessions() as setup:
        # The first publication leaves the dataset a Community group, so the second
        # campaign publishes into an existing one.
        assert await campaign_reconcile.publish_campaign(
            setup, first_id, datetime(2026, 11, 19, 15, 30, tzinfo=UTC)
        )
        family = (
            await setup.execute(
                sa.select(Task.org, Task.name)
                .join(CampaignTask, CampaignTask.task_id == Task.task_id)
                .where(CampaignTask.campaign_id == second_id, CampaignTask.ordinal == 0)
            )
        ).one()
    publisher_marking = asyncio.Event()
    writer_marked = asyncio.Event()
    real_mark = campaign_reconcile.mark_dataset_boards

    async def coordinated_mark(session, *args) -> None:
        """Hold the publisher before its marks until the score has marked first."""
        publisher_marking.set()
        await writer_marked.wait()
        await real_mark(session, *args)

    async def publish() -> bool:
        """Publish the second campaign on a session of its own."""
        async with race_sessions() as session:
            return await campaign_reconcile.publish_campaign(
                session, second_id, datetime(2026, 11, 19, 15, 35, tzinfo=UTC)
            )

    async def project() -> None:
        """Mark the task's boards, change a tile, then recount its campaign."""
        async with race_sessions() as session:
            await publisher_marking.wait()
            try:
                marked = await mark_family_boards(session, {(family[0], family[1])})
                assert ("dataset", dataset_id) in marked
                await session.execute(
                    sa.update(CampaignTask)
                    .where(
                        CampaignTask.campaign_id == second_id,
                        CampaignTask.ordinal == 0,
                    )
                    .values(reward=0.5)
                )
            finally:
                writer_marked.set()
            await campaign_cells.recount_campaigns(session, [second_id])
            await session.commit()

    with monkeypatch.context() as patch, caplog.at_level(logging.ERROR):
        patch.setattr(campaign_reconcile, "mark_dataset_boards", coordinated_mark)
        async with asyncio.timeout(20):
            outcomes = await asyncio.gather(
                publish(), project(), return_exceptions=True
            )
    assert outcomes == [True, None], [str(outcome) for outcome in outcomes]
    assert "deadlock detected" not in caplog.text.lower()
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, second)
        assert (campaign.published_at is not None, campaign.publish_error) == (
            True,
            None,
        )
        assert await _community(verify, dataset_id) is not None


async def test_staged_library_publish_rolls_back_when_marked_before_campaign_lock(
    race_sessions, api_app, fake_catalogs, monkeypatch
) -> None:
    """A mark that lands after the group and boards are staged but before the campaign
    lock rolls both back and clears a stale error; the next sweep publishes."""
    started, dataset_id, _ = await _race_library(race_sessions, api_app, fake_catalogs)
    campaign_id = UUID(started["campaign_id"])
    first_at = datetime(2026, 11, 19, 16, 0, tzinfo=UTC)
    second_at = datetime(2026, 11, 19, 16, 5, tzinfo=UTC)
    real_mark = campaign_reconcile.mark_dataset_boards
    await _mark_campaign(race_sessions, campaign_id, publish_error="stale error")

    async def mark_then_block(session, ds_id, groups) -> None:
        """Stage the boards' marks, then mark the campaign not comparable."""
        await real_mark(session, ds_id, groups)
        await _mark_task(race_sessions, campaign_id, last_failure=NOT_COMPARABLE)

    with monkeypatch.context() as patch:
        patch.setattr(campaign_reconcile, "mark_dataset_boards", mark_then_block)
        async with race_sessions() as s1:
            assert await _publish(s1, first_at) == 0
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert (campaign.published_at, campaign.publish_error) == (None, None)
        assert await _community(verify, dataset_id) is None
        marks = await verify.scalar(
            sa.select(sa.func.count()).select_from(AnalyzeBoardPart)
        )
        assert marks == 0
    await _mark_task(race_sessions, campaign_id, last_failure=None)
    async with race_sessions() as s2:
        assert await _publish(s2, second_at) == 1
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert (campaign.published_at, campaign.publish_error) == (second_at, None)
        assert await _community(verify, dataset_id) is not None


async def test_a_campaign_ready_only_under_the_lock_waits_for_the_next_sweep(
    race_sessions, api_app, fake_catalogs, monkeypatch
) -> None:
    """A campaign sorted ready, blocked at its first read and clear under the lock has
    no group staged, so it ends unpublished and the next sweep publishes it."""
    started, dataset_id, _ = await _race_library(race_sessions, api_app, fake_catalogs)
    campaign_id = UUID(started["campaign_id"])
    first_at = datetime(2026, 11, 19, 17, 0, tzinfo=UTC)
    second_at = datetime(2026, 11, 19, 17, 5, tzinfo=UTC)
    real_read = campaign_reconcile._read
    reads: list[str] = []

    async def mark_it() -> None:
        """Mark the first task not comparable once the sweep has sorted it ready."""
        await _mark_task(race_sessions, campaign_id, last_failure=NOT_COMPARABLE)

    async def clear_after_first_read(session, cid):
        """Clear the mark right after the first read says the campaign is blocked."""
        result = await real_read(session, cid)
        reads.append(result[1])
        if len(reads) == 1:
            await _mark_task(race_sessions, campaign_id, last_failure=None)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(campaign_reconcile, "_read", clear_after_first_read)
        async with race_sessions() as s1:
            _after_sorting(s1, mark_it)
            assert await _publish(s1, first_at) == 0
    assert reads == ["blocked", "ready"]
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert (campaign.published_at, campaign.publish_error) == (None, None)
        assert await _community(verify, dataset_id) is None
    async with race_sessions() as s2:
        assert await _publish(s2, second_at) == 1
    async with race_sessions() as verify:
        campaign = await _fresh_campaign(verify, started)
        assert (campaign.published_at, campaign.publish_error) == (second_at, None)
        assert await _community(verify, dataset_id) is not None
