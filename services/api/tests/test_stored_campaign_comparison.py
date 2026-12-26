"""Stored comparison reads and the campaign changes that queue standings builds."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.dialects import postgresql

from ge_api.db.base import uuid_array
from ge_api.db.tables import Campaign, JobSubmission, Trial
from ge_api.routers.campaigns import read_campaign_comparison_route
from ge_api.schemas import (
    CampaignComparisonRead,
    CampaignJoinRead,
    CampaignJoinRequest,
    CampaignStartRequest,
    RunGroupLaunchRequest,
    SandboxSelection,
)
from ge_api.services import (
    benchmark_publishing,
    campaign_cells,
    campaign_comparison,
    campaign_follow_asks,
    campaign_reconcile,
    campaigns,
    leaderboard_groups,
    score_projection,
)
from ge_api.services.campaign_comparison import (
    CAMPAIGN_COMPARISON_SUBJECT,
    build_campaign_comparison,
    comparison_campaign_targets,
    drain_campaign_comparisons,
    mark_campaign_comparisons,
    seed_campaign_comparisons,
)
from ge_api.services.effective_effort import record_observed_efforts
from ge_api.services.evaluation_config import judge_identity
from ge_api.services.visibility import campaign_readable
from ge_core.ports.identity import Principal, Role

CAMPAIGN_ID = UUID(int=1)
VIEWER = Principal(user_id="viewer", role=Role.CONTRIBUTOR)


@pytest.mark.parametrize(
    ("stored", "expected_status"),
    [(({"rows": [], "outside_trials": 7},), 200), ((None,), 202), (None, 404)],
)
async def test_comparison_answers_from_the_stored_row_only(stored, expected_status):
    """A saved payload, pending build, and inaccessible campaign are distinct."""
    result = Mock()
    result.one_or_none.return_value = stored
    session = AsyncMock()
    session.execute.return_value = result
    session.scalar.side_effect = AssertionError("the comparison must not score trials")

    if expected_status == 404:
        with pytest.raises(HTTPException) as refused:
            await read_campaign_comparison_route(VIEWER, session, CAMPAIGN_ID)
        assert refused.value.status_code == 404
    else:
        reply = await read_campaign_comparison_route(VIEWER, session, CAMPAIGN_ID)
        if expected_status == 202:
            assert isinstance(reply, JSONResponse)
            assert reply.status_code == 202
            assert reply.body == b'{"status":"building"}'
        else:
            assert not isinstance(reply, JSONResponse)
            assert reply.model_dump() == {"rows": [], "outside_trials": 7}

    session.execute.assert_awaited_once()
    dialect = postgresql.dialect()
    query = session.execute.await_args.args[0].compile(dialect=dialect)
    readable_campaign = sa.select(Campaign.campaign_id).where(
        Campaign.campaign_id == CAMPAIGN_ID, campaign_readable()
    )
    expected = readable_campaign.compile(dialect=dialect)
    assert "campaign_comparisons" in str(query)
    assert str(query).split("\nWHERE ", 1)[1] == str(expected).split("\nWHERE ", 1)[1]
    assert query.params == expected.params


async def test_comparison_route_does_not_queue_concurrent_reads(monkeypatch):
    """Five concurrent campaign comparison reads for one viewer enter together."""
    from ge_api.routers import campaigns as campaigns_router

    barrier = asyncio.Barrier(5)

    async def slow_read(_session, _campaign_id):
        """Hold until all five concurrent route calls enter."""
        await barrier.wait()
        return None

    monkeypatch.setattr(campaigns_router, "read_campaign_comparison", slow_read)
    replies = await asyncio.wait_for(
        asyncio.gather(
            *(
                read_campaign_comparison_route(VIEWER, AsyncMock(), CAMPAIGN_ID)
                for _ in range(5)
            )
        ),
        timeout=5,
    )
    assert [
        reply.status_code if isinstance(reply, JSONResponse) else None
        for reply in replies
    ] == [202] * 5


async def test_campaign_inputs_coalesce_and_withdraw_in_the_marking_commit():
    """One ordered upsert covers a score burst and clears withdrawn evidence."""
    session = AsyncMock()
    await mark_campaign_comparisons(
        session,
        campaigns={CAMPAIGN_ID},
        jobs={UUID(int=2), UUID(int=3)},
        withdrawing=True,
    )
    session.execute.assert_awaited_once()
    mark = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    sql = str(mark)
    assert "ON CONFLICT (campaign_id) DO UPDATE" in sql
    assert "campaign_comparisons.generation +" in sql
    assert "CASE WHEN true THEN NULL" in sql
    assert "ELSE campaign_comparisons.payload END" in sql
    assert "ORDER BY campaigns.campaign_id" in sql
    assert "pg_notify" in sql
    assert CAMPAIGN_COMPARISON_SUBJECT in mark.params.values()


async def test_effort_refresh_limits_pending_builds_to_scored_digest_pools():
    """Saved labels refresh across pools; only affected pending builds restart."""
    session = AsyncMock()
    digests = {"sha256:" + "a" * 64, "sha256:" + "b" * 64}

    await mark_campaign_comparisons(session, configs=digests)

    session.execute.assert_awaited_once()
    statement = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    sql = str(statement)
    assert "campaign_comparisons.pending AND campaigns.campaign_id IN" in sql
    assert (
        "trial_outcomes.eligible AND trial_outcomes.evaluation_config_digest = ANY"
    ) in sql
    assert sorted(digests) in statement.params.values()
    assert "OR (campaign_comparisons.payload[" in sql
    assert [{"config_digest": digest} for digest in sorted(digests)] == [
        value[0]
        for value in statement.params.values()
        if isinstance(value, list) and value and isinstance(value[0], dict)
    ]
    assert "trial_outcomes.root_agent_job_id" in sql
    assert "run_group_attempt_executions" in sql
    assert "task_run_returns.parent_name" in sql


def test_campaign_pool_discovery_includes_returns_and_credited_attempts():
    """Projected evidence reaches returned forks and credited group attempts."""
    query = comparison_campaign_targets(
        JobSubmission.job_id == uuid_array([UUID(int=2)]).any_(), {("org", "task")}
    )
    sql = str(query.compile(dialect=postgresql.dialect()))
    assert "task_run_returns.parent_name" in sql
    assert "run_group_attempt_executions" in sql


def test_a_family_change_reaches_community_pools_through_historical_group_slots():
    """A generated slot can change eligibility for a pool without a job or open pin."""
    query = comparison_campaign_targets(sa.false(), {("history", "generated")})
    statement = query.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    _, _, pool_match = str(statement).partition("campaigns.custom_benchmark_id IN (")
    pool_match = pool_match.split(" OR campaigns.campaign_id IN", 1)[0]

    assert "WHERE false" in pool_match
    assert "SELECT run_groups.custom_benchmark_id" in pool_match
    assert (
        "FROM run_groups JOIN run_group_tasks ON "
        "run_group_tasks.group_id = run_groups.group_id "
        "JOIN tasks ON tasks.task_id = run_group_tasks.task_id"
    ) in pool_match
    assert ("(tasks.org, tasks.name) IN (SELECT unnest(ARRAY['history'])") in pool_match
    assert "unnest(ARRAY['generated'])" in pool_match
    assert "campaign_tasks" not in pool_match


async def test_failed_follow_leaves_pool_discovery_to_its_durable_ask(monkeypatch):
    """A failed discovery leaves the score transaction only the replay ask to write."""
    job_id = UUID(int=2)
    session = AsyncMock()
    session.begin_nested = Mock(return_value=AsyncMock())
    monkeypatch.setattr(
        campaign_cells,
        "read_follow_candidates",
        AsyncMock(side_effect=RuntimeError("follow discovery failed")),
    )
    assert not await campaign_cells.follow_queued_jobs(
        session, {job_id}, families={("org", "task")}, withdrawing=True
    )

    session.execute.assert_awaited_once()
    ask = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert "INSERT INTO campaign_follow_asks" in str(ask)
    assert ask.params["job_ids"] == [job_id]
    assert ask.params["family_orgs"] == ["org"]
    assert ask.params["family_names"] == ["task"]


async def test_score_follow_marks_only_the_discovered_comparison():
    """A projected score carries its comparison target through an ordinary follow."""
    row = MagicMock(kind="comparison")
    row.__getitem__.return_value = SimpleNamespace(campaign_id=CAMPAIGN_ID)
    session = AsyncMock()
    session.begin_nested = Mock(return_value=AsyncMock())
    candidates = Mock()
    candidates.all.return_value = [row]
    probe = Mock()
    probe.one.return_value = (True, True)
    session.execute.side_effect = [probe, candidates, None]

    assert not await campaign_cells.follow_queued_jobs(session, {UUID(int=2)})

    assert session.execute.await_count == 3
    mark = (
        session.execute.await_args_list[2].args[0].compile(dialect=postgresql.dialect())
    )
    assert "pending =" in str(mark)
    assert [CAMPAIGN_ID] in mark.params.values()


async def test_known_comparison_is_cleared_when_a_later_follow_fails(monkeypatch):
    """A failed tile follow keeps its ask and still withdraws known comparisons."""
    campaign = SimpleNamespace(campaign_id=CAMPAIGN_ID)
    scored = MagicMock(kind="comparison")
    scored.__getitem__.return_value = campaign
    candidates = Mock()
    candidates.all.return_value = [scored]
    session = AsyncMock()
    session.begin_nested = Mock(return_value=AsyncMock())
    probe = Mock()
    probe.one.return_value = (True, True)
    session.execute.side_effect = [probe, candidates, None, None]
    apply = AsyncMock(side_effect=RuntimeError("lock"))
    monkeypatch.setattr(campaign_cells, "follow_jobs", apply)

    assert not await campaign_cells.follow_queued_jobs(
        session, {UUID(int=2)}, families={("org", "task")}, withdrawing=True
    )

    apply.assert_awaited_once()
    assert session.execute.await_count == 4
    assert "INSERT INTO campaign_follow_asks" in str(
        session.execute.await_args_list[2].args[0]
    )
    mark = (
        session.execute.await_args_list[3].args[0].compile(dialect=postgresql.dialect())
    )
    assert "CASE WHEN true THEN NULL" in str(mark)
    assert [CAMPAIGN_ID] in mark.params.values()


async def test_seed_queues_only_readable_missing_comparisons():
    """Starting again leaves any saved generation alone."""
    session = AsyncMock()
    sessions = Mock()
    sessions.begin.return_value = AsyncMock()
    sessions.begin.return_value.__aenter__.return_value = session

    await seed_campaign_comparisons(sessions)

    session.execute.assert_awaited_once()
    statement = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    sql = str(statement)
    assert "SELECT DISTINCT campaign_keys.campaign_id" in sql
    assert "WHERE NOT (EXISTS" in sql
    assert "campaign_comparisons.campaign_id = campaign_keys.campaign_id" in sql
    assert "ON CONFLICT (campaign_id) DO NOTHING" in sql


async def test_effort_ask_marks_its_digests_and_is_acknowledged(monkeypatch):
    """The worker processes a label-only ask without following campaign cells."""
    ask = SimpleNamespace(comparison_configs=["configured-effort"])
    session = AsyncMock()
    session.execute.return_value.one_or_none = Mock(return_value=(ask, []))
    mark = AsyncMock()
    monkeypatch.setattr(campaign_follow_asks, "mark_campaign_comparisons", mark)
    relabel = AsyncMock()
    monkeypatch.setattr(campaign_follow_asks, "refresh_public_rows", relabel)

    assert await campaign_follow_asks.finish_ask(session, 1) == []

    mark.assert_awaited_once_with(session, configs=ask.comparison_configs)
    relabel.assert_awaited_once_with(session, "configured-effort")
    session.delete.assert_awaited_once_with(ask)


async def test_failed_build_retains_its_request_and_other_generations_still_store(
    monkeypatch,
):
    """A failed campaign keeps its request and peers store only their generation."""
    session = AsyncMock()
    session.execute.return_value.all = Mock(
        return_value=[(CAMPAIGN_ID, 4), (UUID(int=2), 7)]
    )

    @asynccontextmanager
    async def transaction():
        """Supply the session without opening a connection."""
        yield session

    sessions = Mock(side_effect=transaction)
    sessions.begin.side_effect = transaction
    build = AsyncMock(
        side_effect=[
            RuntimeError("build failed"),
            CampaignComparisonRead(rows=[], outside_trials=2),
        ]
    )
    monkeypatch.setattr(campaign_comparison, "build_campaign_comparison", build)

    assert await drain_campaign_comparisons(sessions) == (True, True)
    assert session.execute.await_count == 2
    update = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert "campaign_comparisons.generation = " in str(update)
    assert update.params["generation_1"] == 7
    assert update.params["campaign_id_1"] == UUID(int=2)
    assert update.params["pending"] is False
    assert update.params["payload"] == {"rows": [], "outside_trials": 2}


async def test_community_build_uses_shared_groups_and_keeps_the_newest_grade(
    monkeypatch,
):
    """Keep the newest shared grade and count outside trials of the campaign setup."""
    shared_access = Mock(wraps=leaderboard_groups.shared_group)
    monkeypatch.setattr(leaderboard_groups, "shared_group", shared_access)
    session = AsyncMock()
    session.scalar.return_value = SimpleNamespace(
        campaign_id=CAMPAIGN_ID,
        dataset_id=None,
        custom_benchmark_id=UUID(int=2),
        config_digest="campaign",
    )
    session.begin_nested = Mock(return_value=AsyncMock())
    plan = Mock()
    plan.scalar_one.return_value = "auto"
    means = Mock()
    config = {
        "harness": "codex",
        "harness_version": "1",
        "model_provider": "openai",
        "model_name": "gpt-6-luna",
        "reasoning_effort": "high",
    }
    means.all.return_value = [
        ("other", config, 1, 0.8, 0, 3),
        ("other", config, 1, 0.2, 0, 2),
        ("campaign", config, 1, 1.0, 4, 3),
    ]
    session.execute.side_effect = [plan, means, None, []]

    comparison = await build_campaign_comparison(session, CAMPAIGN_ID)

    assert comparison is not None
    assert comparison.outside_trials == 4
    assert [(row.config_digest, row.task_means) for row in comparison.rows] == [
        ("other", {1: 0.8})
    ]
    assert {call.args[0] for call in shared_access.call_args_list} == {None}
    pool = (
        session.execute.await_args_list[1].args[0].compile(dialect=postgresql.dialect())
    )
    assert "scored_group.owner_only IS true" in str(pool)
    assert "run_group_task_revisions" in str(pool)
    assert not any(name.startswith("submitted_by") for name in pool.params)


async def test_library_build_reads_its_dataset_pool_and_keeps_each_ordinal_mean(
    monkeypatch,
):
    """A Library campaign scores its dataset's community pool, never shared groups,
    keeping each other setup's mean per task and counting its own outside trials."""
    community = Mock(wraps=campaign_comparison.community_scope)
    shared = Mock(wraps=campaign_comparison.shared_group_scope)
    eligible = Mock(wraps=campaign_comparison.eligible_round_trials)
    monkeypatch.setattr(campaign_comparison, "community_scope", community)
    monkeypatch.setattr(campaign_comparison, "shared_group_scope", shared)
    monkeypatch.setattr(campaign_comparison, "eligible_round_trials", eligible)
    session = AsyncMock()
    session.scalar.return_value = SimpleNamespace(
        campaign_id=CAMPAIGN_ID,
        dataset_id=UUID(int=2),
        custom_benchmark_id=None,
        config_digest="campaign",
    )
    session.begin_nested = Mock(return_value=AsyncMock())
    plan = Mock()
    plan.scalar_one.return_value = "auto"
    means = Mock()
    config = {
        "harness": "codex",
        "harness_version": "1",
        "model_provider": "openai",
        "model_name": "gpt-6-luna",
        "reasoning_effort": "high",
    }
    # Review finding shown invalid: no row repeats a (digest, ordinal), as production's
    # cannot here. A dataset pool groups by ordinal and grades every row 0, so only the
    # shared-group pool keeps a newest grade, which the community build test holds.
    means.all.return_value = [
        ("other", config, 0, 0.5, 0, 0),
        ("other", config, 1, 0.25, 0, 0),
        ("campaign", config, 0, 1.0, 3, 0),
    ]
    # Review finding shown invalid: reads are queued by position, as in the community
    # build test, since `plan_as` sends a text statement `Reads` cannot key by what it
    # selects.
    session.execute.side_effect = [plan, means, None, []]

    comparison = await build_campaign_comparison(session, CAMPAIGN_ID)

    assert comparison is not None
    assert comparison.outside_trials == 3
    assert [(row.config_digest, row.task_means) for row in comparison.rows] == [
        ("other", {0: 0.5, 1: 0.25})
    ]
    community.assert_called_once_with(UUID(int=2))
    shared.assert_not_called()
    (scope,) = eligible.call_args.args
    kept = scope.restrict_rounds(sa.select(Trial.trial_id), None)
    assert UUID(int=2) in kept.compile(dialect=postgresql.dialect()).params.values()


async def test_a_campaign_the_viewer_cannot_read_builds_no_comparison() -> None:
    """A campaign hidden by the readable rule, or gone, builds nothing and reads no
    pool."""
    session = AsyncMock()
    session.scalar.return_value = None

    assert await build_campaign_comparison(session, CAMPAIGN_ID) is None
    session.execute.assert_not_awaited()


async def test_republication_rebuilds_by_source_even_after_all_pins_change(monkeypatch):
    """Republishing queues historical campaigns regardless of their pinned tasks."""
    benchmark = SimpleNamespace(
        visibility="private", archived_at=None, deletion_started_at=None
    )
    monkeypatch.setattr(
        benchmark_publishing, "load_owned", AsyncMock(return_value=benchmark)
    )
    monkeypatch.setattr(benchmark_publishing, "require_approved_members", AsyncMock())
    monkeypatch.setattr(benchmark_publishing, "publication_changed", AsyncMock())
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.queue_benchmark_families",
        AsyncMock(return_value=0),
    )
    # It reads on its own; the writers test checks that the publish takes it.
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.lock_benchmark_writes",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "ge_api.services.score_projection.project_then_mark", AsyncMock()
    )
    monkeypatch.setattr(
        "ge_api.services.analyze_stats.mark_publication_scope_boards", AsyncMock()
    )
    session = AsyncMock()

    await benchmark_publishing.set_published(
        session,
        Principal(user_id="operator", role=Role.ADMIN),
        UUID(int=9),
        published=True,
    )

    session.execute.assert_awaited_once()
    statement = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert "campaigns.custom_benchmark_id = ANY" in str(statement)
    assert "CASE WHEN true THEN NULL" in str(statement)
    assert [UUID(int=9)] in statement.params.values()


async def test_the_sweep_marks_comparisons_after_freeing_and_refollowing_carries(
    monkeypatch,
):
    """An orphaned carry and a refollowed score each queue their own campaign."""
    now = datetime(2026, 12, 1, tzinfo=UTC)
    refollowed_campaign_id = UUID(int=3)
    session = AsyncMock()
    session.execute.return_value = [(CAMPAIGN_ID, UUID(int=2))]
    session.scalars.return_value = [CAMPAIGN_ID, refollowed_campaign_id]
    monkeypatch.setattr(campaign_reconcile, "database_now", AsyncMock(return_value=now))
    monkeypatch.setattr(score_projection, "project_before_locks", AsyncMock())
    monkeypatch.setattr(campaign_reconcile, "hold_campaigns", AsyncMock())
    monkeypatch.setattr(campaign_reconcile, "expire_due_campaigns", AsyncMock())
    monkeypatch.setattr(
        campaign_reconcile, "follow_new_versions", AsyncMock(return_value={})
    )
    for operation in (
        "readopt_open_returned",
        "_repair_cells",
        "adopt_scored",
    ):
        monkeypatch.setattr(
            campaign_reconcile, operation, AsyncMock(return_value=set())
        )
    monkeypatch.setattr(
        campaign_reconcile,
        "_refollow_carried",
        AsyncMock(return_value={refollowed_campaign_id}),
    )
    recount = AsyncMock()
    monkeypatch.setattr(campaign_reconcile, "recount_campaigns", recount)
    monkeypatch.setattr(campaign_reconcile, "_publish", AsyncMock(return_value=0))

    assert await campaign_reconcile.reconcile_campaigns(session) == 0

    session.execute.assert_awaited_once()
    assert "campaign_tasks.trial_id IS NULL" in str(session.execute.await_args.args[0])
    changed_campaigns = {CAMPAIGN_ID, refollowed_campaign_id}
    recount.assert_awaited_once_with(
        session, changed_campaigns, comparison_changed=changed_campaigns
    )


@pytest.fixture
def campaign_launch():
    """A Library campaign launch, its locked setup, and one claimed task."""
    run = RunGroupLaunchRequest(
        agents=["codex"], models=["openai/gpt-5.5"], sandbox=SandboxSelection()
    )
    setup = {
        "harness": "codex",
        "harness_version": "1.0.0",
        "provider": "openai",
        "model": "gpt-5.5",
        "reasoning_effort": None,
        "options": {},
        "n_attempts": 1,
        "judge": run.env.as_mapping(),
        "lane": "docker",
    }
    reply = CampaignJoinRead(
        campaign_id=CAMPAIGN_ID, group_id=UUID(int=3), claimed=1, last_ordinal=0
    )
    return run, setup, reply


async def test_start_queues_the_new_campaign_comparison_after_it_becomes_readable(
    monkeypatch, campaign_launch
):
    """The first mark is written after the new campaign leaves starting."""
    run, setup, reply = campaign_launch
    body = CampaignStartRequest(
        dataset_id=UUID(int=2),
        from_ordinal=0,
        to_ordinal=0,
        idempotency_key="start",
        run=run,
    )
    session = AsyncMock()
    session.execute.return_value.all = Mock(return_value=[])
    monkeypatch.setattr(campaigns, "_refuse_unsupported", AsyncMock())
    monkeypatch.setattr(campaigns, "_task_total", AsyncMock(return_value=2))
    monkeypatch.setattr(
        campaigns, "freeze_launch_versions", AsyncMock(return_value={"codex": "1.0.0"})
    )
    monkeypatch.setattr(campaigns, "_reserve", AsyncMock(return_value=CAMPAIGN_ID))
    monkeypatch.setattr(campaigns, "adopt_scored", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        campaigns, "_claim_launch_bind", AsyncMock(return_value=(reply, setup))
    )
    writes = {"store_starter_may_end": AsyncMock()}
    for name, write in writes.items():
        monkeypatch.setattr(campaigns, name, write)
    monkeypatch.setattr(score_projection, "project_before_locks", AsyncMock())
    monkeypatch.setattr(campaign_cells, "lock_campaigns", AsyncMock())

    started = await campaigns.start_campaign(
        session,
        VIEWER,
        body,
        harness_versions_enabled=True,
        launch=AsyncMock(),
        prime=AsyncMock(return_value=None),
    )

    assert started == reply
    assert all(write.await_count == 1 for write in writes.values())
    assert session.execute.await_count == 3
    update, recount, mark = [
        call.args[0].compile(dialect=postgresql.dialect())
        for call in session.execute.await_args_list
    ]
    assert "UPDATE campaigns SET status=" in str(update)
    assert update.params["status"] == "filling"
    assert CAMPAIGN_ID in update.params.values()
    assert "UPDATE campaigns" in str(recount)
    assert "INSERT INTO campaign_comparisons" in str(mark)
    assert [CAMPAIGN_ID] in mark.params.values()
    assert [
        call[0] for call in session.mock_calls if call[0] in {"execute", "commit"}
    ] == ["execute", "execute", "execute", "commit"]


async def test_join_queues_the_comparison_after_adopting_an_outside_trial(
    monkeypatch, campaign_launch
):
    """A join carries a scored tile and marks its comparison before claiming work."""
    run, setup, reply = campaign_launch
    body = CampaignJoinRequest(
        from_ordinal=0, to_ordinal=1, idempotency_key="join", run=run
    )
    campaign = Campaign(
        campaign_id=CAMPAIGN_ID,
        dataset_id=UUID(int=2),
        status="open",
        task_total=2,
        harness="codex",
        harness_version="1.0.0",
        provider="openai",
        model="gpt-5.5",
        setup=setup,
    )
    task, trial = UUID(int=4), UUID(int=5)
    direct: list[tuple[object, ...]] = [
        (
            campaign,
            task,
            trial,
            1,
            datetime(2026, 12, 1, tzinfo=UTC),
            "gpt-5.5",
            {},
            judge_identity(setup["judge"]),
            "org",
            "task",
        )
    ]
    session = AsyncMock()
    session.scalar.return_value = campaign
    recounted = Mock()
    recounted.all.return_value = []
    session.execute.side_effect = [direct, [], recounted, None]
    monkeypatch.setattr(campaigns, "_replay", AsyncMock(return_value=None))
    monkeypatch.setattr(campaigns, "_refuse_unsupported", AsyncMock())
    monkeypatch.setattr(campaigns, "hold_campaigns", AsyncMock(return_value=sa.true()))
    monkeypatch.setattr(
        campaigns, "readopt_open_returned", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(score_projection, "project_before_locks", AsyncMock())
    monkeypatch.setattr(campaign_cells, "lock_campaigns", AsyncMock())
    carry = AsyncMock(return_value=True)
    claim = AsyncMock(return_value=(reply, setup))
    monkeypatch.setattr(campaigns, "_carry", carry)
    monkeypatch.setattr(campaigns, "_claim_launch_bind", claim)
    writes = {"store_starter_may_end": AsyncMock()}
    for name, write in writes.items():
        monkeypatch.setattr(campaigns, name, write)
    operations = Mock()
    operations.attach_mock(session.execute, "sql")
    operations.attach_mock(carry, "carry")
    operations.attach_mock(claim, "claim")

    assert (
        await campaigns.join_campaign(
            session, VIEWER, CAMPAIGN_ID, body, launch=AsyncMock()
        )
        == reply
    )

    assert all(write.await_count == 1 for write in writes.values())
    carry.assert_awaited_once()
    assert carry.await_args is not None
    assert carry.await_args.args[1] == CAMPAIGN_ID
    assert carry.await_args.args[3] == [(task, trial)]
    assert [call[0] for call in operations.mock_calls] == [
        "sql",
        "sql",
        "carry",
        "sql",
        "sql",
        "claim",
    ]
    recount, mark = [
        call.args[0].compile(dialect=postgresql.dialect())
        for call in session.execute.await_args_list[-2:]
    ]
    assert "UPDATE campaigns" in str(recount)
    assert "INSERT INTO campaign_comparisons" in str(mark)
    assert [CAMPAIGN_ID] in mark.params.values()


async def test_version_follow_defers_comparison_until_its_ask_recounts(monkeypatch):
    """A tile move queues durable work without locking its comparison before recount."""
    task_id, newest = UUID(int=2), UUID(int=3)
    moves = Mock()
    moves.all.return_value = [(CAMPAIGN_ID, task_id, newest)]
    moved = Mock()
    moved.scalar_one_or_none.return_value = newest
    session = AsyncMock()
    session.add = Mock()
    session.execute.side_effect = [moves, moved, None]

    assert await campaign_cells.follow_new_versions(
        session, [(CAMPAIGN_ID, task_id)]
    ) == {(CAMPAIGN_ID, task_id): (CAMPAIGN_ID, newest)}

    assert session.execute.await_count == 2
    session.add.assert_called_once()
    ask = session.add.call_args.args[0]
    assert ask.job_ids == []
    assert ask.campaign_ids == [CAMPAIGN_ID]
    ask.family_orgs, ask.family_names, ask.comparison_configs = [], [], []
    replay = AsyncMock()
    replay.execute.return_value.one_or_none = Mock(return_value=(ask, []))
    replay.scalars.return_value = []
    ordered = Mock()
    for name in ("recount_campaigns", "mark_campaign_comparisons"):
        operation = AsyncMock()
        ordered.attach_mock(operation, name)
        monkeypatch.setattr(campaign_follow_asks, name, operation)
    monkeypatch.setattr(campaign_follow_asks, "lock_families", AsyncMock())
    monkeypatch.setattr(campaign_follow_asks, "project_before_locks", AsyncMock())

    assert await campaign_follow_asks.finish_ask(replay, 1) == []
    assert [call[0] for call in ordered.mock_calls] == [
        "recount_campaigns",
        "mark_campaign_comparisons",
    ]


async def test_new_observed_level_marks_comparisons_using_its_digest():
    """A new level refreshes labels even if the score was on another benchmark."""
    session = AsyncMock()
    session.scalar.return_value = None
    digest = "sha256:" + "a" * 64

    assert await record_observed_efforts(session, digest, ("high",)) is True

    assert session.execute.await_count == 2
    statement = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert "INSERT INTO campaign_follow_asks" in str(statement)
    assert statement.params["comparison_configs"] == [digest]
