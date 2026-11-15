"""The run groups a campaign's board compares against, read once from the pool."""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER
from test_campaign_cells import _campaign, _grading, _land, _plain_job
from test_campaign_outside_scores import _outside
from test_campaigns_api import _cells
from test_campaigns_custom_api import _community, _push_fix
from test_campaigns_custom_api import _start as _start_community

from ge_api import leaderboard_admission
from ge_api.db.tables import JobSubmission, Task, Trial
from ge_api.services.campaign_comparison import read_campaign_comparison
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

OTHER = "sha256:" + "7" * 64
OLDER = "sha256:" + "8" * 64
#: Another release of the campaign's harness, so no campaign adopts its scores.
OTHER_RELEASE = {"digest": OTHER, "version": "0.155.0"}


async def _read(client, started: dict) -> dict:
    """The comparison, as any signed-in viewer reads it."""
    read = await client.get(
        f"/campaigns/{started['campaign_id']}/comparison", headers=as_user(USER)
    )
    assert read.status_code == 200, read.text
    return read.json()


async def _scored(session, task_id, reward: float, **trial) -> Trial:
    """One scored trial from a run outside the campaign."""
    job = await _plain_job(session, task_id)
    return await _land(session, job, reward=reward, **trial)


async def test_each_other_run_group_returns_its_mean_per_task(
    client, session, users, fake_catalogs
) -> None:
    """Rows carry the setup a label needs and a mean keyed by benchmark ordinal."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    first, second = jobs[0].task_id, jobs[1].task_id
    await _scored(session, first, 0.25, digest=OTHER)
    await _scored(session, second, 0.75, digest=OTHER)
    await _scored(session, first, 1.0, digest=OLDER)

    body = await _read(client, started)

    [one, two] = sorted(body["rows"], key=lambda row: len(row["task_means"]))
    assert one["config_digest"] == OLDER
    assert one["task_means"] == {"0": 1.0}
    assert two["config_digest"] == OTHER
    assert two["task_means"] == {"0": 0.25, "1": 0.75}
    assert (two["harness"], two["harness_version"]) == ("codex", "0.156.1")
    assert (two["model_provider"], two["model_name"]) == ("openai", "gpt-5.4-mini")
    assert two["reasoning_effort"] == "high"


async def test_the_comparison_queues_with_live_leaderboard_reads(
    client, session, users, fake_catalogs
) -> None:
    """It runs the same live calculation, so a held process slot makes it wait."""
    started, _ = await _campaign(client, session, fake_catalogs)
    for _ in range(4):
        await leaderboard_admission.PROCESS_SLOTS.acquire()
    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(_read(client, started), timeout=1)
    finally:
        for _ in range(4):
            leaderboard_admission.PROCESS_SLOTS.release()

    assert (await _read(client, started))["rows"] == []


async def test_two_attempts_on_a_task_are_one_mean(
    client, session, users, fake_catalogs
) -> None:
    """Attempts group by task, as the leaderboard groups them."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    await _scored(session, jobs[0].task_id, 0.5, digest=OTHER)
    await _scored(session, jobs[0].task_id, 1.0, digest=OTHER)

    body = await _read(client, started)

    [row] = body["rows"]
    assert row["task_means"] == {"0": 0.75}


async def test_an_owner_only_run_is_left_out(
    client, session, users, fake_catalogs
) -> None:
    """A private run's score reaches nobody through this read."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    trial = await _scored(session, jobs[0].task_id, 0.5, digest=OTHER)
    await session.execute(
        sa.update(Trial).where(Trial.trial_id == trial.trial_id).values(owner_only=True)
    )
    await session.commit()

    assert (await _read(client, started))["rows"] == []


async def test_a_benchmark_that_stopped_being_public_has_no_comparison(
    client, session, users, fake_catalogs
) -> None:
    """The campaign's reads all follow one rule, so none outlives its benchmark."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == jobs[0].task_id)
        .values(visibility=TaskVisibility.PRIVATE)
    )
    await session.commit()

    read = await client.get(
        f"/campaigns/{started['campaign_id']}/comparison", headers=as_user(USER)
    )

    assert read.status_code == 404, read.text


async def test_a_campaign_is_never_compared_with_itself(
    client, session, users, fake_catalogs
) -> None:
    """Its own digest drops out once known, leaving an empty list, not a self row."""
    started, jobs = await _campaign(client, session, fake_catalogs)

    assert await _read(client, started) == {"rows": [], "outside_trials": 0}

    await _land(session, jobs[0], reward=0.5)

    assert await _read(client, started) == {"rows": [], "outside_trials": 0}


async def test_an_older_version_of_one_model_is_its_own_row(
    client, session, users, fake_catalogs
) -> None:
    """A round's identity holds the harness version, so the two never pool."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    await _scored(session, jobs[0].task_id, 0.5, digest=OTHER, version="0.155.0")
    await _scored(session, jobs[0].task_id, 0.9, digest=OLDER, version="0.154.0")

    body = await _read(client, started)

    assert sorted(row["harness_version"] for row in body["rows"]) == [
        "0.154.0",
        "0.155.0",
    ]


async def test_a_same_digest_run_from_outside_is_counted_not_compared(
    client, session, users, fake_catalogs
) -> None:
    """It counts on the leaderboard and fills no cell, so the board notes the total."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    await _land(session, jobs[0], reward=0.5)
    await _scored(session, jobs[0].task_id, 1.0)
    await _scored(session, jobs[1].task_id, 1.0)

    body = await _read(client, started)

    assert body == {"rows": [], "outside_trials": 2}


async def _community_score(
    client, session, benchmark_id, run, task_id, reward: float, *, key: str
) -> tuple[JobSubmission, Trial]:
    """Another release's score on `task_id`, in a run group on the benchmark."""
    source = {"custom_benchmark_id": benchmark_id}
    [job] = await _outside(client, session, source, run, [task_id], key=key)
    return job, await _land(session, job, reward=reward, **OTHER_RELEASE)


async def test_a_score_on_an_earlier_version_counts_for_a_moved_tile(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A run group scored a task before its fix was pushed; the campaign's open tile
    moves to the fix and the comparison still carries that run group's score on it."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    await _community_score(client, session, benchmark_id, run, tasks[3], 0.25, key="v1")
    started = await _start_community(client, benchmark_id, run)
    [row] = (await _read(client, started))["rows"]
    assert row["task_means"] == {"3": 0.25}

    pushed = await _push_fix(client, session, tmp_path, tasks[3])

    assert (await _cells(session, started["campaign_id"]))[3].task_id == pushed
    [row] = (await _read(client, started))["rows"]
    assert row["task_means"] == {"3": 0.25}


async def test_the_newest_version_a_run_group_scored_is_the_one_compared(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """One setup scored a task before and after its fix: the tile on the fix compares
    against the score on the fix, never the mean of both versions."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    await _community_score(client, session, benchmark_id, run, tasks[3], 0.25, key="v1")
    started = await _start_community(client, benchmark_id, run)
    pushed = await _push_fix(client, session, tmp_path, tasks[3])
    await _community_score(client, session, benchmark_id, run, pushed, 0.75, key="v2")

    [row] = (await _read(client, started))["rows"]

    assert row["task_means"] == {"3": 0.75}


async def test_a_regrade_on_the_fix_is_the_newest_version_a_setup_scored(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """One setup scored a task twice before its fix, and one of those scores was
    regraded on the fix: the regrade alone is compared, not its mean with the other."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    await _community_score(client, session, benchmark_id, run, tasks[3], 0.25, key="a")
    job, original = await _community_score(
        client, session, benchmark_id, run, tasks[3], 0.25, key="b"
    )
    started = await _start_community(client, benchmark_id, run)
    pushed = await _push_fix(client, session, tmp_path, tasks[3])
    regrade = await _grading(session, job, original)
    # A counted regrade grades the newest version of its task.
    regrade.task_id = pushed
    await _land(session, regrade, reward=0.75, **OTHER_RELEASE)

    [row] = (await _read(client, started))["rows"]

    assert row["task_means"] == {"3": 0.75}


async def test_a_score_on_a_version_newer_than_the_tile_is_left_out(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A claimed tile keeps the version it launched on, so a run group's score on a
    later fix of that task is another task to it, as on the leaderboard."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start_community(client, benchmark_id, run)
    pushed = await _push_fix(client, session, tmp_path, tasks[0])
    assert (await _cells(session, started["campaign_id"]))[0].task_id == tasks[0]
    await _community_score(client, session, benchmark_id, run, pushed, 0.75, key="v2")

    assert (await _read(client, started))["rows"] == []


async def test_an_unknown_campaign_has_no_comparison(client, session, users) -> None:
    """The read answers like every other campaign route."""
    read = await client.get(f"/campaigns/{uuid4()}/comparison", headers=as_user(USER))

    assert read.status_code == 404, read.text


@pytest.mark.parametrize("source", ["dataset", "custom"])
@pytest.mark.parametrize("previous", ["auto", "force_generic_plan"])
@pytest.mark.parametrize("fail", [False, True], ids=["success", "query_failure"])
async def test_only_comparison_means_force_custom_planning(
    client, session, users, fake_catalogs, source, previous, fail
) -> None:
    """Both campaign pools restore planning after a read or SQL error."""
    if source == "dataset":
        started, jobs = await _campaign(client, session, fake_catalogs)
        await _scored(session, jobs[0].task_id, 0.25, digest=OTHER)
    else:
        benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
        await _community_score(
            client, session, benchmark_id, run, tasks[3], 0.25, key="planning"
        )
        started = await _start_community(client, benchmark_id, run)
    await session.execute(
        sa.select(sa.func.set_config("plan_cache_mode", previous, True))
    )
    backend = await session.scalar(sa.text("SELECT pg_backend_pid()"))
    transaction = session.get_transaction()
    seen: list[tuple[str, str]] = []

    def observe(connection, cursor, statement, parameters, context, executemany):
        """Observe each SELECT's mode and inject a real SQL error when requested."""
        lowered = statement.lower()
        if "avg(" in lowered and " as mean" in lowered:
            kind = "means"
        elif "from configuration_observed_efforts" in lowered:
            kind = "efforts"
        elif "from campaigns" in lowered:
            kind = "campaign"
        else:
            return statement, parameters
        cursor.execute("SHOW plan_cache_mode")
        seen.append((kind, cursor.fetchone()[0]))
        if kind == "means" and fail:
            statement = statement.replace("avg(", "1 / 0 + avg(", 1)
        return statement, parameters

    engine = session.bind.engine.sync_engine
    sa.event.listen(engine, "before_cursor_execute", observe, retval=True)
    try:
        principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)
        if fail:
            with pytest.raises(sa.exc.DBAPIError) as error:
                await read_campaign_comparison(
                    session, principal, UUID(started["campaign_id"])
                )
            assert error.value.orig.sqlstate == "22012"
        else:
            result = await read_campaign_comparison(
                session, principal, UUID(started["campaign_id"])
            )
            assert len(result.rows) == 1
            assert result.rows[0].task_means == (
                {0: 0.25} if source == "dataset" else {3: 0.25}
            )
    finally:
        sa.event.remove(engine, "before_cursor_execute", observe)
    assert seen == [
        ("campaign", previous),
        ("means", "force_custom_plan"),
        *([] if fail else [("efforts", previous)]),
    ]
    assert await session.scalar(sa.text("SHOW plan_cache_mode")) == previous
    assert await session.scalar(sa.text("SELECT pg_backend_pid()")) == backend
    assert session.get_transaction() is transaction
    assert await session.scalar(sa.text("SELECT 42")) == 42
