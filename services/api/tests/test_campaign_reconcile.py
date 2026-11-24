"""The batched pass that repairs what a commit missed and publishes campaigns."""

from __future__ import annotations

import asyncio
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
from test_campaigns_api import _bench, _other_run, _range, _start
from test_round_completion_api import OTHER, ROUND_DIGEST

from ge_api.db import session as db_session
from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CanonicalDatasetTask,
    CompletedRound,
    JobSubmission,
    LeaderboardGroup,
    RunGroupAttemptExecution,
    RunGroupJob,
    ScoreRefreshQueue,
)
from ge_api.services import campaign_cells, campaign_reconcile, score_projection
from ge_api.services.campaign_reconcile import (
    ABANDONED_AFTER,
    _publish,
    reconcile_campaigns,
)
from ge_api.services.completed_rounds import membership_digest
from ge_api.services.dataset_groups import COMMUNITY_KEY
from ge_api.services.group_owners import dataset_owner
from ge_api.testing import as_user, drain_score_queue, statement_log
from ge_core.ports.runner import RunStatus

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


async def test_a_campaign_of_two_harness_versions_publishes_nothing(
    client, session, users, fake_catalogs
) -> None:
    """One digest on two harness versions is still two setups, so nothing publishes."""
    started, jobs = await _campaign(client, session, fake_catalogs, total=2)
    await _land(session, jobs[0], version="0.156.1")
    await _land(session, jobs[1], version=EARLIER_VERSION)

    assert await reconcile_campaigns(session) == 0

    campaign = await _fresh_campaign(session, started)
    assert campaign.published_at is None
    assert "more than one setup" in campaign.publish_error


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

    # The session fixture turns a commit into a savepoint release, so a commit added per
    # unchanged campaign adds statements and fails this test.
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


async def test_a_sweep_that_fails_after_its_restores_keeps_them_and_their_counts(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """The sweep commits its restores first: a failure after that commit keeps tile 0
    restored and counted, and the next pass repairs tile 1, which the drain missed."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    await _land(session, jobs[0], reward=0.5, configured=False)
    await _hand_back(session, started)

    async def broken(*_args, **_kwargs):
        """Fail a step, the drain's cell step or the sweep's repair."""
        raise RuntimeError("step failed")

    with monkeypatch.context() as patch:
        patch.setattr(campaign_cells, "recompute_cells", broken)
        await _land(session, jobs[1], reward=0.25)
    with monkeypatch.context() as patch:
        patch.setattr(campaign_reconcile, "_repair_cells", broken)
        with pytest.raises(RuntimeError, match="step failed"):
            await reconcile_campaigns(session)
    await session.rollback()

    [first, missed] = await _cells(session, started["campaign_id"])
    assert (first.state, first.reward) == ("finished", 0.5)
    assert missed.state == "claimed"
    campaign = await _fresh_campaign(session, started)
    assert (campaign.finished_count, campaign.score_so_far) == (1, 0.5)

    await reconcile_campaigns(session)

    [_, repaired] = await _cells(session, started["campaign_id"])
    assert (repaired.state, repaired.reward) == ("finished", 0.25)
    campaign = await _fresh_campaign(session, started)
    assert campaign.finished_count == 2


async def _purged_carry(session, started: dict, ordinal: int) -> None:
    """Leave one tile as a carry whose run a purge removed: the purge's SET NULL clears
    its trial and job, and the carry's credit stays."""
    campaign_id = UUID(started["campaign_id"])
    await session.execute(
        sa.update(CampaignTask)
        .where(
            CampaignTask.campaign_id == campaign_id,
            CampaignTask.ordinal == ordinal,
        )
        .values(
            **{
                **campaign_cells.open_cell(datetime.now(UTC)),
                "state": "finished",
                "contributor_user_id": USER,
                "contributor_ref": campaign_cells.contributor_ref(campaign_id, USER),
                "contributor_label": campaign_cells.contributor_label(
                    "Outside runner", attributed=True
                ),
                "reward": 0.6,
                "finished_at": datetime.now(UTC),
                "last_failure": None,
            }
        )
    )
    await session.commit()


@pytest.mark.parametrize("status", ["open", "filling"])
async def test_a_sweep_restore_completes_nothing_before_a_dead_carry_reopens(
    client, session, users, fake_catalogs, status
) -> None:
    """The pass's restore counts tile 0 but leaves completing or firing to its final
    recount, after tile 1's purged carry reopens, so the campaign keeps its status."""
    started, jobs = await _campaign(client, session, fake_catalogs, total=2)
    await _land(session, jobs[0], reward=0.5, configured=False)
    await _hand_back(session, started)
    await _purged_carry(session, started, ordinal=1)
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == UUID(started["campaign_id"]))
        .values(status=status, **({"fired_at": None} if status == "filling" else {}))
    )
    await session.commit()

    await reconcile_campaigns(session)

    [restored, reopened] = await _cells(session, started["campaign_id"])
    assert (restored.state, restored.reward) == ("finished", 0.5)
    assert (reopened.state, reopened.trial_id) == ("open", None)
    campaign = await _fresh_campaign(session, started)
    assert (campaign.status, campaign.finished_count) == (status, 1)


async def test_a_returned_tile_whose_dead_carry_reopens_goes_back_to_its_own_group(
    client, session, users, fake_catalogs
) -> None:
    """Tile 0, scored by its own group, handed back and then carried from outside,
    returns to that group's score once the carry's run is purged, never to a carry."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    trial = await _land(session, jobs[0], reward=0.25)
    await _hand_back(session, started)
    await _purged_carry(session, started, ordinal=0)

    await reconcile_campaigns(session)
    await reconcile_campaigns(session)

    [tile, _] = await _cells(session, started["campaign_id"])
    assert (tile.state, tile.reward) == ("finished", 0.25)
    assert (tile.trial_id, tile.job_id) == (trial.trial_id, jobs[0].job_id)
    assert (tile.group_id, tile.return_count) == (UUID(started["group_id"]), 1)


async def test_a_join_reuses_its_campaigns_returned_score_before_launch(
    client, session, users, fake_catalogs
) -> None:
    """A late score's commit and a preclaim join both restore returned tiles without the
    sweep, charging only the still-open task and updating the campaign's read counts."""
    dataset_id, run = await _bench(client, session, fake_catalogs, count=4)
    started = await _start(client, dataset_id, run, last=2)
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == UUID(started["campaign_id"]))
        .values(status="open", fired_at=sa.func.now())
    )
    await session.commit()
    cells = await _cells(session, started["campaign_id"])
    jobs = [await session.get(JobSubmission, cell.job_id) for cell in cells]

    # Tile 0: handed back first, then late score commits and restores via follow_jobs.
    await _hand_back(session, started, ordinal=0, last_failure="failed")
    trial_0 = await _land(session, jobs[0], reward=0.5, configured=False)
    [after_score, _, _] = await _cells(session, started["campaign_id"])
    assert (after_score.state, after_score.reward) == ("finished", 0.5)

    # Tile 1: scored then handed back, so it is open when _preclaim_returned runs.
    trial_1 = await _land(session, jobs[1], reward=0.25, configured=False)
    await _hand_back(session, started, ordinal=1, last_failure="failed")
    [_, before_join, _] = await _cells(session, started["campaign_id"])
    assert (before_join.state, before_join.return_count) == ("open", 1)

    join_run = await _other_run(client, session, run)
    response = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(join_run, 0, 3, "join-reuse"),
        headers=as_user(OTHER),
    )
    assert response.status_code == 202, response.text
    joined = response.json()
    assert joined["claimed"] == 1
    assert joined["last_ordinal"] == 3

    [first, second, third, fourth] = await _cells(session, started["campaign_id"])
    for restored, trial, job, expected_reward in (
        (first, trial_0, jobs[0], 0.5),
        (second, trial_1, jobs[1], 0.25),
    ):
        assert (restored.state, restored.reward) == ("finished", expected_reward)
        assert (restored.trial_id, restored.job_id) == (trial.trial_id, job.job_id)
        assert restored.group_id == UUID(started["group_id"])
        assert (restored.contributor_user_id, restored.contributor_ref) == (
            USER,
            third.contributor_ref,
        )
        assert (restored.last_failure, restored.return_count) == ("not_comparable", 1)
    assert fourth.group_id == UUID(joined["group_id"])
    charged_tasks = list(
        await session.scalars(
            sa.select(RunGroupJob.task_id).where(
                RunGroupJob.group_id == UUID(joined["group_id"])
            )
        )
    )
    assert charged_tasks == [fourth.task_id]

    read = await client.get(f"/campaigns/{started['campaign_id']}")
    assert read.status_code == 200, read.text
    board = read.json()
    assert (board["finished_count"], board["claimed_count"]) == (2, 2)
    assert board["score_so_far"] == pytest.approx(0.375)


async def test_a_join_restores_its_groups_returned_score_before_an_outside_carry(
    client, session, users, fake_catalogs
) -> None:
    """A configured score the campaign's own group left on an open returned tile goes
    back to that group and contributor on the next join, as the sweep restores it."""
    dataset_id, run = await _bench(client, session, fake_catalogs, count=3)
    started = await _start(client, dataset_id, run, last=1)
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == UUID(started["campaign_id"]))
        .values(status="open", fired_at=sa.func.now())
    )
    await session.commit()
    cells = await _cells(session, started["campaign_id"])
    job = await session.get(JobSubmission, cells[0].job_id)
    # Scored, then handed back, as when a score commits during its tile's hand-back.
    trial = await _land(session, job, reward=0.25)
    await _hand_back(session, started, ordinal=0, last_failure="failed")
    [before_join, kept] = await _cells(session, started["campaign_id"])
    assert (before_join.state, before_join.return_count) == ("open", 1)

    join_run = await _other_run(client, session, run)
    response = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(join_run, 0, 2, "join-restore-first"),
        headers=as_user(OTHER),
    )
    assert response.status_code == 202, response.text
    assert response.json()["claimed"] == 1

    [restored, _, _] = await _cells(session, started["campaign_id"])
    assert (restored.state, restored.reward) == ("finished", 0.25)
    assert (restored.trial_id, restored.job_id) == (trial.trial_id, job.job_id)
    assert restored.group_id == UUID(started["group_id"])
    assert (restored.contributor_user_id, restored.contributor_ref) == (
        USER,
        kept.contributor_ref,
    )


async def test_an_expired_claim_keeps_its_outside_score_before_a_join_launches(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """A join that missed a still-claimed tile must reuse its eligible outside score."""
    from test_campaign_returned_scores import _committed_sessions

    from ge_api.db.tables import RunGroup, RunGroupTask
    from ge_api.services import campaigns

    factory = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        dataset_id, run = await _bench(client, seed, fake_catalogs, count=3)
        await seed.commit()
        started = await _start(client, dataset_id, run, last=0)
        campaign_id = UUID(started["campaign_id"])
        ordinal = await _stray_claim(seed, started, age=timedelta(minutes=16))
        tile = next(
            t for t in await _cells(seed, str(campaign_id)) if t.ordinal == ordinal
        )
        task_id = tile.task_id
        trial = await _land(seed, await _plain_job(seed, task_id), reward=0.75)
        join_run = await _other_run(client, seed, run)
        await seed.commit()

    missed, resume_join = asyncio.Event(), asyncio.Event()
    before_carry, resume_sweep = asyncio.Event(), asyncio.Event()
    adopt = campaigns.adopt_scored

    async def pause_join(*args, **kwargs):
        """Hold the join after its real outside-score read misses the claimed tile."""
        result = await adopt(*args, **kwargs)
        if not missed.is_set():
            assert not result
            missed.set()
            await resume_join.wait()
        return result

    async def pause_sweep(*args, **kwargs):
        """Hold the sweep before it carries outside scores, after expiry ran."""
        before_carry.set()
        await resume_sweep.wait()
        return await adopt(*args, **kwargs)

    async def join():
        """Give the join one open fallback so its pricing preflight can proceed."""
        return await client.post(
            f"/campaigns/{campaign_id}/joins",
            json=_range(join_run, ordinal, 2, "join-expiry-outside", max_tasks=1),
            headers=as_user(OTHER),
        )

    async def sweep():
        """Run the real sweep in a transaction independent of the join."""
        async with factory() as session:
            await reconcile_campaigns(session)

    monkeypatch.setattr(campaigns, "adopt_scored", pause_join)
    monkeypatch.setattr(campaign_reconcile, "adopt_scored", pause_sweep)
    joining = asyncio.create_task(join())
    sweeping = None
    try:
        await asyncio.wait_for(missed.wait(), 10)
        sweeping = asyncio.create_task(sweep())
        await asyncio.wait_for(before_carry.wait(), 10)
        resume_join.set()
        response = await asyncio.wait_for(joining, 10)
        resume_sweep.set()
        await asyncio.wait_for(sweeping, 10)
    finally:
        tasks = [t for t in (joining, sweeping) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async with factory() as check:
        result = await check.get(CampaignTask, (campaign_id, task_id))
        launches = await check.scalar(
            sa.select(sa.func.count())
            .select_from(RunGroupTask)
            .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
            .where(
                RunGroup.campaign_id == campaign_id,
                RunGroupTask.task_id == task_id,
            )
        )
        assert result is not None
        assert (result.state, result.trial_id, launches, response.status_code) == (
            "finished",
            trial.trial_id,
            0,
            202,
        )


async def test_a_join_restore_projects_a_queued_family_before_its_campaign_hold(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A queued score whose projection fails is still owed; a join that restores a
    returned tile projects it before each campaign hold and is not refused."""
    dataset_id, run = await _bench(client, session, fake_catalogs, count=3)
    started = await _start(client, dataset_id, run, last=1)
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == UUID(started["campaign_id"]))
        .values(status="open", fired_at=sa.func.now())
    )
    await session.commit()
    cells = await _cells(session, started["campaign_id"])
    jobs = [await session.get(JobSubmission, cell.job_id) for cell in cells]
    trial = await _land(session, jobs[0], reward=0.25)
    await _hand_back(session, started, ordinal=0, last_failure="failed")
    join_run = await _other_run(client, session, run)

    async def broken(*_args, **_kwargs):
        """Fail the projection, so the score stays queued."""
        raise RuntimeError("projection failed")

    with monkeypatch.context() as patch:
        patch.setattr(score_projection, "project_changes", broken)
        await _land(session, jobs[1], reward=0.5)
        response = await client.post(
            f"/campaigns/{started['campaign_id']}/joins",
            json=_range(join_run, 0, 2, "join-queued-family"),
            headers=as_user(OTHER),
        )
    assert response.status_code == 202, response.text
    [restored, _, _] = await _cells(session, started["campaign_id"])
    assert (restored.state, restored.trial_id) == ("finished", trial.trial_id)
    assert restored.group_id == UUID(started["group_id"])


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
