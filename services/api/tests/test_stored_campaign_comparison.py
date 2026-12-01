"""The campaign comparison endpoint serves only persisted, shared standings."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.dialects import postgresql

from ge_api.db.base import uuid_array
from ge_api.db.tables import Campaign, JobSubmission
from ge_api.routers.campaigns import read_campaign_comparison_route
from ge_api.schemas import CampaignComparisonRead
from ge_api.services import (
    benchmark_publishing,
    campaign_cells,
    campaign_comparison,
    campaign_follow_asks,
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
    session.execute.side_effect = [candidates, None]

    assert not await campaign_cells.follow_queued_jobs(session, {UUID(int=2)})

    assert session.execute.await_count == 2
    mark = (
        session.execute.await_args_list[1].args[0].compile(dialect=postgresql.dialect())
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
    session.execute.side_effect = [candidates, None, None]
    apply = AsyncMock(side_effect=RuntimeError("lock"))
    monkeypatch.setattr(campaign_cells, "follow_jobs", apply)

    assert not await campaign_cells.follow_queued_jobs(
        session, {UUID(int=2)}, families={("org", "task")}, withdrawing=True
    )

    apply.assert_awaited_once()
    assert session.execute.await_count == 3
    assert "INSERT INTO campaign_follow_asks" in str(
        session.execute.await_args_list[1].args[0]
    )
    mark = (
        session.execute.await_args_list[2].args[0].compile(dialect=postgresql.dialect())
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

    assert await campaign_follow_asks.finish_ask(session, 1) == []

    mark.assert_awaited_once_with(session, configs=ask.comparison_configs)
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


async def test_recount_after_adopting_a_trial_queues_the_comparison(monkeypatch):
    """Adopting an outside trial changes standings before the campaign completes."""
    monkeypatch.setattr(score_projection, "project_before_locks", AsyncMock())
    monkeypatch.setattr(campaign_cells, "lock_campaigns", AsyncMock())
    session = AsyncMock()
    session.execute.return_value.all = Mock(return_value=[])

    await campaign_cells.recount_campaigns(
        session, {CAMPAIGN_ID}, comparison_changed={CAMPAIGN_ID}
    )

    assert session.execute.await_count == 2
    assert "INSERT INTO campaign_comparisons" in str(session.execute.await_args.args[0])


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
