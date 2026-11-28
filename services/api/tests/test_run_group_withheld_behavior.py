"""Withheld run groups keep authorized behavior and an empty shared projection."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER
from test_custom_benchmark_rounds_api import ADMIN, STRANGER, _slot_revision
from test_custom_benchmark_rounds_api import _benchmark as _custom_benchmark
from test_custom_benchmark_rounds_api import _group as _custom_group
from test_group_void_rerun import _shared_job, _slots
from test_plugin_inputs import RUN_ANALYSIS, _reads, _responses
from test_trial_artifacts_api import _task, _write_output_archive

from ge_api import plugin_inputs
from ge_api.analysis_targets import AnalysisTarget
from ge_api.db.tables import (
    DraftRevisionRun,
    JobProviderPhase,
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
from ge_core.adapters.local_storage import LocalFileStorage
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
        "has_analyzable_inputs": False,
    }
    allowed = await client.get(path, headers=as_user(USER))
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["trial_data_visible"] is True
    assert allowed.json()["total"] == 1


async def test_readable_empty_lineage_stays_visible_with_zero_total(
    client, session, users
) -> None:
    """An authorized group with no executions reports visible empty lineage."""
    _, group, _ = await _public_benchmark(session)
    await session.flush()
    response = await client.get(
        f"/run-groups/{group.group_id}/lineage", headers=as_user(USER)
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "items": [],
        "total": 0,
        "limit": 50,
        "next_cursor": None,
        "trial_data_visible": True,
        "has_analyzable_inputs": True,
    }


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


@pytest.mark.parametrize(
    "returned_fork", [False, True], ids=["direct", "returned-fork"]
)
async def test_trialless_newer_version_regrade_visibility_change_asks_worker(
    session, users, returned_fork: bool
) -> None:
    """Trial-less newer-version regrade wakes asks on its version change."""
    _, group, v1_task = await _public_benchmark(session)
    v2_task = await _task(
        session,
        name=f"{v1_task.name}-v2",
        visibility=TaskVisibility.BENCHMARK,
    )
    changed_task = v2_task
    if returned_fork:
        changed_task = await _task(
            session, name="returned-parent-v2", visibility=TaskVisibility.BENCHMARK
        )
        session.add(
            TaskRunReturn(
                fork_task_id=v2_task.task_id,
                fork_digest=v2_task.digest,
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
        task_id=v2_task.task_id,
        status=RunStatus.RUNNING,
        harbor_job_config={},
    )
    session.add(job)
    await session.flush()
    session.add(
        RunGroupJob(group_id=group.group_id, task_id=v1_task.task_id, job_id=job.job_id)
    )
    await _slots(session, group, v1_task, job, 1)
    await drain_group_asks(session)
    asks = (
        sa.select(sa.func.count())
        .select_from(RunGroupSummaryAsk)
        .where(RunGroupSummaryAsk.group_id == group.group_id)
    )
    assert await session.scalar(asks) == 0
    changed_task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    assert await session.scalar(asks) == 1


async def test_analyze_records_owner_group_after_purge_and_excludes_purged_job(
    session, users, tmp_path: Path, api_app
) -> None:
    """Owner's purged failed job allows Analyze and leaves no files or entries."""
    benchmark, (kept_task, purged_task) = await _custom_benchmark(session, count=2)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    for task in (kept_task, purged_task):
        task.visibility = TaskVisibility.BENCHMARK
    group = await _custom_group(
        session, benchmark, [kept_task, purged_task], submitted_by=USER, attempts=1
    )
    kept_job, (kept_trial,), _, _ = await _shared_job(
        session, group, kept_task, rewards=(1.0,), voids=0
    )
    purged_job, (purged_trial,), _, _ = await _shared_job(
        session, group, purged_task, rewards=(0.0,), voids=0
    )
    purged_job.status = RunStatus.FAILED
    purged_job.purged_at = datetime.now(UTC)
    lane_bucket = LocalFileStorage(tmp_path / "lane-bucket")
    for label, job, trial in (
        ("kept", kept_job, kept_trial),
        ("purged", purged_job, purged_trial),
    ):
        tree_root = tmp_path / label / "grader" / "jobs" / str(job.job_id)
        _write_output_archive(tree_root / trial.trial_name)
        (tree_root / trial.trial_name / "result.json").write_text('{"score": 1}')
        shipped = await lane_bucket.put_dir_layered(tree_root.parent.parent)
        job.environment = "gcpbatch"
        job.output_dir = str(tree_root)
        trial.trial_dir_path = str(tree_root / trial.trial_name)
        session.add(
            JobProviderPhase(
                job_id=job.job_id,
                phase="grader",
                provider="gcpbatch",
                external_job_name=f"ge-grader-{label}",
                output_digest=shipped.digest,
            )
        )
    await session.commit()

    async def lane_outputs(job, phase: str):
        """Serve each job's shipped archive from the temporary local bucket."""
        return lane_bucket

    api_app.state.lane_output_storage = lane_outputs
    reads = _reads(api_app, lane_outputs)
    viewer = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    target = AnalysisTargetSpec(kind=AnalysisTarget.RUN_GROUP, group_id=group.group_id)
    responses: dict = {}
    entries = await plugin_inputs.record_inputs(
        session, reads, viewer, target, RUN_ANALYSIS, seen=responses
    )
    recorded = await _responses(reads.services.storage, entries)
    assert f"/run-groups/{group.group_id}" in recorded
    lineage_items = recorded[f"/run-groups/{group.group_id}/lineage"]["items"]
    assert [row["job_id"] for row in lineage_items] == [str(kept_job.job_id)]
    assert f"/jobs/{kept_job.job_id}" in recorded
    assert f"/jobs/{purged_job.job_id}" not in recorded
    assert f"/trials/{kept_trial.trial_id}" in recorded
    assert f"/trials/{purged_trial.trial_id}" not in recorded
    assert any(e.path.startswith(f"files/{kept_trial.trial_id}/") for e in entries)
    assert not any(
        e.path.startswith(f"files/{purged_trial.trial_id}/") for e in entries
    )


async def test_analyze_refuses_owner_group_holding_foreign_private_trial(
    session, users, api_app, monkeypatch
) -> None:
    """Owner Analyze still refuses a group holding another user's private trial."""
    _, group, task = await _public_benchmark(session, attempts=1)
    _, (trial,), _, _ = await _shared_job(session, group, task, rewards=(0.8,), voids=0)
    trial.owner_only = True
    trial.submitted_by = users["lab"]
    await session.flush()

    async def no_lane_outputs(job, phase: str):
        """Refusal fires before any job artifacts are staged."""
        return None

    reads = _reads(api_app, no_lane_outputs)
    publish = AsyncMock(wraps=reads.services.storage.put_bytes)
    monkeypatch.setattr(reads.services.storage, "put_bytes", publish)
    owner = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    target = AnalysisTargetSpec(kind=AnalysisTarget.RUN_GROUP, group_id=group.group_id)
    responses: dict = {}

    with pytest.raises(ValueError, match="has withheld trial data"):
        await plugin_inputs.record_inputs(
            session, reads, owner, target, RUN_ANALYSIS, seen=responses
        )

    assert responses == {}
    publish.assert_not_awaited()


async def test_analyze_aborts_when_second_lineage_page_is_withheld(
    session, users, api_app, monkeypatch
) -> None:
    """A withheld page mid-lineage aborts record_inputs before publishing any inputs."""
    _, group, task = await _public_benchmark(session, attempts=2)
    await _shared_job(session, group, task, rewards=(0.8, 0.9), voids=0)
    await session.flush()

    async def no_lane_outputs(job, phase: str):
        """Abort must happen before opening any lane storage."""
        return None

    reads = _reads(api_app, no_lane_outputs)
    publish = AsyncMock(wraps=reads.services.storage.put_bytes)
    monkeypatch.setattr(reads.services.storage, "put_bytes", publish)
    monkeypatch.setattr(plugin_inputs, "_LINEAGE_PAGE", 1)
    real_lineage = plugin_inputs.list_run_group_lineage
    calls = 0

    async def second_page_withheld(p, s, settings, group_id, limit, cursor):
        """Return page 1 as readable and mark the second page withheld."""
        nonlocal calls
        calls += 1
        page = await real_lineage(p, s, settings, group_id, limit, cursor)
        if calls == 1:
            assert page.trial_data_visible is True and page.next_cursor is not None
            return page
        return page.model_copy(update={"trial_data_visible": False})

    monkeypatch.setattr(plugin_inputs, "list_run_group_lineage", second_page_withheld)
    owner = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    target = AnalysisTargetSpec(kind=AnalysisTarget.RUN_GROUP, group_id=group.group_id)
    responses: dict = {}

    with pytest.raises(ValueError, match="has withheld trial data"):
        await plugin_inputs.record_inputs(
            session, reads, owner, target, RUN_ANALYSIS, seen=responses
        )

    assert calls == 2
    assert f"/run-groups/{group.group_id}/lineage" not in responses
    publish.assert_not_awaited()


async def test_lineage_rechecks_visibility_after_reading_outcomes(
    session, users, monkeypatch
) -> None:
    """Lineage withholds the page if a trial turns private mid-read."""
    from ge_api.services import run_group_retries
    from ge_api.testing import statement_log

    _, group, task = await _public_benchmark(session)
    _, (trial,), _, _ = await _shared_job(session, group, task, rewards=(0.8,), voids=0)
    await session.flush()
    owner = Principal(user_id=USER, role=Role.CONTRIBUTOR)

    real_outcomes = run_group_retries.read_job_trial_outcomes

    async def privatize_during_outcomes(s, gid, job_ids):
        """Flip the trial private to a foreign owner right as outcomes are read."""
        await s.execute(
            sa.update(Trial)
            .where(Trial.trial_id == trial.trial_id)
            .values(owner_only=True, submitted_by=users["lab"])
        )
        return await real_outcomes(s, gid, job_ids)

    monkeypatch.setattr(
        run_group_retries, "read_job_trial_outcomes", privatize_during_outcomes
    )
    with statement_log(session) as statements:
        (
            rows,
            total,
            cursor,
        ) = await run_group_retries.list_run_group_attempt_execution_history(
            session, group.group_id, owner, limit=10, cursor=None
        )
    reads = [s for s in statements if not s.lstrip().upper().startswith("SAVEPOINT")]
    assert len(reads) <= 15
    assert (rows, total, cursor) == ((), None, None)
