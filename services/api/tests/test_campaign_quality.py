"""Campaign quality follows frozen output roles while raw completion stays intact."""

import runpy
from uuid import UUID

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from run_groups_api_support import USER
from test_campaign_cells import (
    _campaign,
    _cells,
    _finish,
    _fresh_campaign,
    _land,
    _plain_job,
    _trial,
)
from test_campaign_comparison import OTHER, _read
from test_machine_measure_roles import _bind

from ge_api.db.tables import Base, RunGroup, RunGroupTask, Task, TrialOutcome
from ge_api.services.machine_measure_roles import (
    MACHINE_MEASURE_CONFIG_KEY,
    trial_machine_contexts,
)
from ge_api.testing import API_ROOT, as_user, drain_score_queue


async def _group_role(session, started, job, role):
    """Reuse the canonical exact-byte group capture for one campaign task."""
    if role is None:
        return
    group = await session.get(RunGroup, UUID(started["group_id"]))
    task = await session.get(Task, job.task_id)
    await _bind(session, group, task)
    member = await session.scalar(
        sa.select(RunGroupTask).where(
            RunGroupTask.group_id == group.group_id,
            RunGroupTask.task_id == task.task_id,
        )
    )
    member.machine_result_role = role
    member.review_snapshot = {
        **member.review_snapshot,
        "contract": {
            **member.review_snapshot["contract"],
            "machine_result_role": role,
        },
    }
    await session.flush()


async def _outside_job(session, task_id, role):
    """Capture standalone output provenance in the canonical submission shape."""
    job = await _plain_job(session, task_id)
    if role is not None:
        task = await session.get(Task, task_id)
        job.harbor_job_config = {
            MACHINE_MEASURE_CONFIG_KEY: {
                "executed_task_digest": task.digest,
                "role": role,
                "context_origin": "captured_task",
            }
        }
        await session.flush()
    return job


@pytest.mark.parametrize(
    ("roles", "expected"),
    [
        ((None, None), 0.7),
        (("task_score", "task_score"), 0.7),
        (("execution_integrity", "task_score"), None),
        (("execution_integrity", "execution_integrity"), None),
    ],
    ids=["legacy", "task-score", "mixed", "integrity-only"],
)
async def test_campaign_quality_keeps_raw_finished_tasks(
    client, session, users, fake_catalogs, roles, expected
):
    """Tasks finish with reward; only all-quality means are numeric."""
    started, jobs = await _campaign(client, session, fake_catalogs, total=2)
    for job, role in zip(jobs, roles, strict=True):
        await _group_role(session, started, job, role)
    for job, reward in zip(jobs, (1.0, 0.4), strict=True):
        await _land(session, job, reward=reward)

    campaign = await _fresh_campaign(session, started)
    assert campaign.score_so_far == expected
    assert (campaign.status, campaign.finished_count, campaign.task_total) == (
        "complete",
        2,
        2,
    )
    assert (
        campaign.running_count,
        campaign.claimed_count,
        campaign.contributor_count,
    ) == (
        0,
        0,
        1,
    )
    assert [
        (cell.state, cell.reward)
        for cell in await _cells(session, campaign.campaign_id)
    ] == [
        ("finished", 1.0),
        ("finished", 0.4),
    ]
    response = await client.get(
        f"/campaigns/{campaign.campaign_id}/tasks", headers=as_user(USER)
    )
    assert response.status_code == 200
    assert [
        (row["reward"], row["machine_result_role"]) for row in response.json()["items"]
    ] == [
        (reward, role or "task_score")
        for reward, role in zip((1.0, 0.4), roles, strict=True)
    ]


@pytest.mark.parametrize(
    ("roles", "expected"),
    [
        ((None, None), 0.7),
        (("task_score", "task_score"), 0.7),
        (("task_score", "execution_integrity"), None),
        (("execution_integrity", "execution_integrity"), None),
    ],
    ids=["legacy", "task-score", "mixed", "integrity-only"],
)
async def test_comparison_quality_keeps_integrity_in_outside_counts(
    client, session, users, fake_catalogs, roles, expected
):
    """An ordinal's full population controls quality; every outside execution counts."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    for role, reward in zip(roles, (1.0, 0.4), strict=True):
        outside = await _outside_job(session, jobs[0].task_id, role)
        await _land(session, outside, reward=reward, digest=OTHER)

    body = await _read(client, started)
    assert body["outside_trials"] == 0
    [row] = body["rows"]
    assert row["task_means"] == {"0": expected}

    await _land(session, jobs[0], digest=OTHER)
    assert await _read(client, started) == {"rows": [], "outside_trials": 2}


@pytest.mark.parametrize("surface", ["campaign", "comparison"])
async def test_campaign_quality_follows_original_output_after_regrade(
    client, session, users, fake_catalogs, surface
):
    """Changed grading bytes and current metadata never relabel frozen integrity."""
    started, jobs = await _campaign(client, session, fake_catalogs, tasks=1, total=1)
    if surface == "campaign":
        root = jobs[0]
        await _group_role(session, started, root, "execution_integrity")
    else:
        root = await _outside_job(session, jobs[0].task_id, "execution_integrity")
    original = await _land(session, root, reward=1.0, digest=OTHER)
    task = await session.get(Task, root.task_id)
    task.review_metadata = {"metadata": {"ge": {"machine_result_role": "task_score"}}}
    regrade = await _plain_job(session, task.task_id)
    regrade.retry_of_trial_id = original.trial_id
    regrade.source_agent_job_id = root.job_id
    graded = await _trial(session, regrade, reward=0.4, digest=OTHER)
    graded.task_digest = "sha256:" + "e" * 64
    await _finish(session, regrade)

    outcome = await session.get(TrialOutcome, graded.trial_id)
    assert outcome.root_trial_id == original.trial_id
    assert outcome.score_reward == 0.4
    if surface == "campaign":
        campaign = await _fresh_campaign(session, started)
        assert campaign.status == "complete" and campaign.finished_count == 1
        assert campaign.score_so_far is None
        [cell] = await _cells(session, campaign.campaign_id)
        assert (cell.state, cell.reward, cell.trial_id) == (
            "finished",
            0.4,
            graded.trial_id,
        )
        response = await client.get(
            f"/campaigns/{campaign.campaign_id}/tasks", headers=as_user(USER)
        )
        assert response.status_code == 200
        assert (
            response.json()["items"][0]["machine_result_role"] == "execution_integrity"
        )
    else:
        assert original.task_digest == task.digest
        assert graded.task_digest != task.digest
        assert await _read(client, started) == {"rows": [], "outside_trials": 0}
        graded.task_digest = original.task_digest
        await session.flush()
        await drain_score_queue(session)
        assert graded.task_digest == task.digest
        contexts = await trial_machine_contexts(session, [graded.trial_id])
        assert contexts[graded.trial_id]["role"] == "execution_integrity"
        [row] = (await _read(client, started))["rows"]
        assert row["task_means"] == {"0": None}


@pytest.mark.parametrize(
    ("role", "changed_output", "regrade", "expected"),
    [
        (None, False, False, "task_score"),
        ("task_score", False, False, "task_score"),
        ("execution_integrity", False, False, "execution_integrity"),
        ("execution_integrity", True, False, "task_score"),
        ("execution_integrity", False, True, "execution_integrity"),
    ],
    ids=["legacy", "task-score", "integrity", "unmatched-bytes", "regrade"],
)
async def test_campaign_role_migration_backfills_original_output(
    client, session, users, fake_catalogs, role, changed_output, regrade, expected
):
    """Existing finished cells retain frozen roles and raw rewards through migration."""
    started, [job] = await _campaign(client, session, fake_catalogs, tasks=1, total=1)
    await _group_role(session, started, job, role)
    original = await _trial(session, job, reward=1.0)
    if changed_output:
        original.task_digest = "sha256:" + "e" * 64
    await _finish(session, job)
    if regrade:
        grading = await _plain_job(session, job.task_id)
        grading.retry_of_trial_id = original.trial_id
        grading.source_agent_job_id = job.job_id
        graded = await _trial(session, grading, reward=0.4)
        graded.task_digest = "sha256:" + "e" * 64
        await _finish(session, grading)

    migration = runpy.run_path(
        str(API_ROOT / "migrations/versions/20261101_campaign_machine_role.py")
    )
    await session.execute(
        sa.text("ALTER TABLE campaign_tasks DROP COLUMN machine_result_role")
    )

    def upgrade(sync_session):
        """Run the actual migration against the pre-column production-shaped rows."""
        context = MigrationContext.configure(
            sync_session.connection(), opts={"target_metadata": Base.metadata}
        )
        with Operations.context(context):
            migration["upgrade"]()

    await session.run_sync(upgrade)
    [row] = (
        await session.execute(
            sa.text(
                "SELECT machine_result_role, reward "
                "FROM campaign_tasks WHERE campaign_id = :id"
            ),
            {"id": UUID(started["campaign_id"])},
        )
    ).all()
    assert tuple(row) == (expected, 0.4 if regrade else 1.0)
