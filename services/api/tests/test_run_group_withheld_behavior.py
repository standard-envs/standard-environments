"""Withheld run groups keep authorized behavior and an empty shared projection."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER
from test_custom_benchmark_rounds_api import ADMIN, STRANGER, _slot_revision
from test_custom_benchmark_rounds_api import _benchmark as _custom_benchmark
from test_custom_benchmark_rounds_api import _group as _custom_group
from test_group_void_rerun import _shared_job, _slots
from test_plugin_inputs import RUN_ANALYSIS, _reads
from test_trial_artifacts_api import _task

from ge_api import plugin_inputs
from ge_api.analysis_targets import AnalysisTarget
from ge_api.db.tables import (
    DraftRevisionRun,
    JobSubmission,
    RunGroupJob,
    RunGroupSummary,
    RunGroupSummaryAsk,
    RunGroupTaskRevision,
    TaskRunReturn,
    Trial,
)
from ge_api.services.analyses import AnalysisTargetSpec
from ge_api.services.benchmark_access import shared_group
from ge_api.services.run_group_visibility import _hidden_trial_ids
from ge_api.services.visibility import trial_visible_to
from ge_api.testing import as_user, drain_group_asks
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


async def _public_benchmark(session, *, attempts: int = 1):
    """Create a published benchmark with a visible task and a group by USER."""
    benchmark, (task,) = await _custom_benchmark(session, count=1)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    task.visibility = TaskVisibility.BENCHMARK
    group = await _custom_group(
        session, benchmark, [task], submitted_by=USER, attempts=attempts
    )
    return benchmark, group, task


async def test_draft_group_list_uses_a_controller_read_without_widening_zero(
    client, session, users
) -> None:
    """An admin gets the readable draft result in REST while Zero stays shared."""
    benchmark, group, task = await _public_benchmark(session)
    task.visibility = TaskVisibility.PRIVATE
    job, (trial,), _, _ = await _shared_job(
        session, group, task, rewards=(0.8,), voids=0
    )
    digest = await _slot_revision(session, group, task)
    revision = await session.get(RunGroupTaskRevision, (group.group_id, task.task_id))
    assert revision is not None
    session.add(
        DraftRevisionRun(
            job_id=job.job_id, revision_id=revision.revision_id, digest=digest
        )
    )
    trial.task_digest = digest
    await session.flush()
    await drain_group_asks(session)
    stored = await session.get(RunGroupSummary, group.group_id)
    assert stored.trial_data_visible is False
    assert stored.summary["attempts"]["scored_count"] is None
    path = f"/run-groups?custom_benchmark_id={benchmark.benchmark_id}"
    for viewer in (USER, ADMIN):
        response = await client.get(path, headers=as_user(viewer))
        assert response.status_code == 200, response.text
        [row] = response.json()["items"]
        assert row["trial_data_visible"] is True
        assert row["attempts"]["scored_count"] == 1
    shared = await client.get(path, headers=as_user(STRANGER))
    assert shared.status_code == 200, shared.text
    assert shared.json()["items"] == []


async def test_controller_reads_withheld_list_and_detail_for_a_foreign_private_trial(
    client, session, users
) -> None:
    """The group stays readable while its foreign private trial stays withheld."""
    benchmark, group, task = await _public_benchmark(session)
    _, (trial,), _, _ = await _shared_job(session, group, task, rewards=(0.8,), voids=0)
    trial.owner_only = True
    trial.submitted_by = users["lab"]
    await session.flush()
    await drain_group_asks(session)
    for viewer in (USER, ADMIN, STRANGER):
        response = await client.get(
            f"/run-groups?custom_benchmark_id={benchmark.benchmark_id}",
            headers=as_user(viewer),
        )
        assert response.status_code == 200, response.text
        [row] = response.json()["items"]
        assert row["trial_data_visible"] is False, viewer
        assert row["attempts"]["scored_count"] is None
        assert str(trial.trial_id) not in response.text
    detail = await client.get(f"/run-groups/{group.group_id}", headers=as_user(USER))
    assert detail.status_code == 200, detail.text
    assert detail.json()["group_id"] == str(group.group_id)
    assert detail.json()["trial_data_visible"] is False
    assert detail.json()["attempts"]["scored_count"] is None
    assert str(trial.trial_id) not in detail.text


async def test_hidden_trial_lookup_accepts_more_than_asyncpgs_parameter_limit(
    session, users
) -> None:
    """A large page check still returns its real unreadable trial."""
    _, group, task = await _public_benchmark(session)
    _, (trial,), _, _ = await _shared_job(session, group, task, rewards=(0.8,), voids=0)
    trial.owner_only = True
    await session.flush()
    trial_ids = {UUID(int=index) for index in range(32_768)} | {trial.trial_id}
    reader = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    assert await _hidden_trial_ids(session, trial_ids, reader) == {trial.trial_id}


async def test_anonymous_trial_access_stops_after_its_job_is_purged(
    session, users
) -> None:
    """The anonymous predicate admits a public scored trial until purge."""
    _, group, task = await _public_benchmark(session)
    job, (trial,), _, _ = await _shared_job(
        session, group, task, rewards=(0.8,), voids=0
    )
    query = sa.select(trial_visible_to(None)).where(Trial.trial_id == trial.trial_id)
    assert await session.scalar(query) is True
    job.purged_at = datetime.now(UTC)
    await session.flush()
    assert await session.scalar(query) is False


async def test_a_shared_reader_gets_only_the_withheld_lineage_marker(
    client, session, users
) -> None:
    """The shared lineage page reveals no private execution details."""
    benchmark, group, task = await _public_benchmark(session)
    _, (trial,), _, _ = await _shared_job(session, group, task, rewards=(0.8,), voids=0)
    trial.owner_only = True
    await session.flush()
    headers = as_user(STRANGER)
    visible = await client.get(
        f"/run-groups?custom_benchmark_id={benchmark.benchmark_id}", headers=headers
    )
    assert visible.status_code == 200, visible.text
    [row] = visible.json()["items"]
    assert row["trial_data_visible"] is False
    path = f"/run-groups/{group.group_id}/lineage"
    response = await client.get(path, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "items": [],
        "total": 0,
        "limit": 50,
        "next_cursor": None,
        "trial_data_visible": False,
    }
    allowed = await client.get(path, headers=as_user(USER))
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["trial_data_visible"] is True
    assert allowed.json()["total"] == 1


@pytest.mark.parametrize(
    "returned_fork", [False, True], ids=["direct", "returned-fork"]
)
async def test_a_task_change_asks_for_a_group_whose_job_has_no_trial(
    session, users, returned_fork: bool
) -> None:
    """Task and returned-parent writes reach a stored group before its first trial."""
    _, group, task = await _public_benchmark(session)
    changed_task = task
    if returned_fork:
        changed_task = await _task(
            session, name="returned-parent", visibility=TaskVisibility.BENCHMARK
        )
        session.add(
            TaskRunReturn(
                fork_task_id=task.task_id,
                fork_digest=task.digest,
                parent_task_id=changed_task.task_id,
                parent_org=changed_task.org,
                parent_name=changed_task.name,
                parent_version=changed_task.version,
            )
        )
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=USER,
        task_id=task.task_id,
        status=RunStatus.RUNNING,
        harbor_job_config={},
        estimated_usd=None,
    )
    session.add(job)
    await session.flush()
    session.add(
        RunGroupJob(group_id=group.group_id, task_id=task.task_id, job_id=job.job_id)
    )
    await _slots(session, group, task, job, 1)
    await drain_group_asks(session)
    existing = await session.get(RunGroupSummary, group.group_id)
    assert existing is not None
    asks = (
        sa.select(sa.func.count())
        .select_from(RunGroupSummaryAsk)
        .where(RunGroupSummaryAsk.group_id == group.group_id)
    )
    assert await session.scalar(asks) == 0
    changed_task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    assert await session.scalar(asks) == 1


@pytest.mark.parametrize(
    "withhold_on_second_page", [False, True], ids=["detail", "next-page"]
)
async def test_analyze_does_not_publish_withheld_group_inputs(
    session, users, api_app, monkeypatch, withhold_on_second_page: bool
) -> None:
    """A withheld detail or later lineage page prevents publication of any inputs."""
    _, group, task = await _public_benchmark(session, attempts=2)
    _, (_, trial), _, _ = await _shared_job(
        session, group, task, rewards=(0.2, 0.8), voids=0
    )
    real_lineage = plugin_inputs.list_run_group_lineage
    pages: list[bool] = []

    async def change_privacy_between_pages(
        principal, db, settings, group_id, limit, cursor
    ):
        """Apply the fixture's visibility change before reading the next page."""
        if cursor is not None:
            trial.owner_only = True
            await db.flush()
        page = await real_lineage(principal, db, settings, group_id, limit, cursor)
        pages.append(page.trial_data_visible)
        return page

    async def no_lane_outputs(job, phase):
        """The test only stages the routes' recorded responses."""
        return None

    if not withhold_on_second_page:
        trial.owner_only = True
        await session.flush()
    monkeypatch.setattr(plugin_inputs, "_LINEAGE_PAGE", 1)
    monkeypatch.setattr(
        plugin_inputs, "list_run_group_lineage", change_privacy_between_pages
    )
    reads = _reads(api_app, no_lane_outputs)
    publish = AsyncMock(wraps=reads.services.storage.put_bytes)
    monkeypatch.setattr(reads.services.storage, "put_bytes", publish)
    viewer = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    target = AnalysisTargetSpec(kind=AnalysisTarget.RUN_GROUP, group_id=group.group_id)
    responses: dict = {}

    with pytest.raises(ValueError, match="has withheld trial data"):
        await plugin_inputs.record_inputs(
            session, reads, viewer, target, RUN_ANALYSIS, seen=responses
        )

    assert pages == ([True, False] if withhold_on_second_page else [])
    assert responses == {}
    publish.assert_not_awaited()


async def test_shared_group_rejects_non_admin_principal_with_benchmark_id() -> None:
    """A benchmark read-share context cannot be combined with a non-admin caller."""
    with pytest.raises(ValueError, match="benchmark_id"):
        shared_group(
            Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
            benchmark_id=uuid4(),
        )
