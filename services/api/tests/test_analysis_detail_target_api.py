"""PostgreSQL-backed endpoint tests for jobs analysis target context and visibility."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import sqlalchemy as sa
from analyses_api_support import GZIP, OWNER, STRANGER, _report
from custom_benchmark_rounds_api_support import ADMIN
from custom_benchmark_rounds_api_support import _benchmark as _custom_benchmark
from custom_benchmark_rounds_api_support import _group as _custom_group
from group_void_rerun_support import _shared_job

from ge_api.db.tables import (
    AnalysisTrial,
    CustomBenchmarkTask,
    Job,
    JobSubmission,
    Task,
    Trial,
)
from ge_api.services.analysis_target_context import (
    JobsTargetContext,
    _qualified_model_expr,
    jobs_target_context,
)
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


async def test_jobs_analysis_detail_target_context_and_visibility(
    client, session, users, tmp_path: Path
) -> None:
    """GET /analyses/{id} resolves evaluated target context from PostgreSQL, filters
    row-scoped trials, resolves `unknown` task names, and hides unreadable targets."""
    task = Task(
        org=OWNER,
        name=f"remotion-{uuid4().hex[:8]}",
        version=1,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        contributor_id=OWNER,
        title="Remotion task",
        visibility=TaskVisibility.BENCHMARK,
    )
    session.add(task)
    await session.flush()
    task_id = task.task_id
    task_full_name = f"{task.org}/{task.name}"
    task_digest = task.digest
    job = JobSubmission(
        task_id=task.task_id,
        harbor_job_config={},
        submitted_by=OWNER,
        status=RunStatus.SUCCEEDED,
    )
    session.add(job)
    await session.flush()
    now = datetime.now(UTC)
    session.add(
        Job(
            job_id=job.job_id,
            n_total_trials=2,
            n_completed_trials=2,
            started_at=now - timedelta(minutes=5),
            finished_at=now,
            harbor_payload={},
        )
    )
    await session.flush()
    trial_a = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name="trial-0",
        started_at=now - timedelta(minutes=5),
        finished_at=now,
        task_id=task.task_id,
        task_name="unknown",
        task_digest=task_digest,
        agent_name="codex",
        model_provider="openrouter",
        model_name="deepseek/deepseek-v4-flash",
        submitted_by=OWNER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial_a)
    job_id = job.job_id
    trial_a_id = trial_a.trial_id
    await session.commit()

    # 1. Single-trial jobs analysis resolves "unknown" to the visible task name.
    published = await client.post(
        f"/analyses?job_id={job_id}&producer=run-analysis",
        content=_report(tmp_path / "r1"),
        headers={**as_user(OWNER), **GZIP},
    )
    assert published.status_code == 201, published.text
    analysis_id = published.json()["analysis_id"]

    detail = await client.get(f"/analyses/{analysis_id}", headers=as_user(OWNER))
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["task_id"] == str(task_id)
    assert body["task_name"] == task_full_name
    assert body["target_agent"] == "codex"
    assert body["target_model"] == "openrouter/deepseek/deepseek-v4-flash"

    # 2. Row-scoped trial_ids filter out sibling trials on the same job.
    trial_b = Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name="trial-1",
        started_at=now - timedelta(minutes=4),
        finished_at=now,
        task_id=task_id,
        task_name=task_full_name,
        task_digest=task_digest,
        agent_name="claude-code",
        model_provider="anthropic",
        model_name="claude-sonnet-5-5",
        submitted_by=OWNER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial_b)
    await session.commit()
    whole_detail = await client.get(f"/analyses/{analysis_id}", headers=as_user(OWNER))
    assert whole_detail.status_code == 200, whole_detail.text
    whole_body = whole_detail.json()
    assert whole_body["task_id"] == str(task_id)
    assert whole_body["task_name"] == task_full_name
    assert whole_body["target_agent"] is None
    assert whole_body["target_model"] is None

    session.add(AnalysisTrial(analysis_id=UUID(analysis_id), trial_id=trial_a_id))
    await session.commit()
    scoped_detail = await client.get(f"/analyses/{analysis_id}", headers=as_user(OWNER))
    assert scoped_detail.status_code == 200, scoped_detail.text
    scoped_body = scoped_detail.json()
    assert scoped_body["task_id"] == str(task_id)
    assert scoped_body["task_name"] == task_full_name
    assert scoped_body["target_agent"] == "codex"
    assert scoped_body["target_model"] == "openrouter/deepseek/deepseek-v4-flash"

    # 3. Unreadable job returns all nulls for another contributor.
    stranger = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    assert (
        await jobs_target_context(session, stranger, [job_id], [])
        == JobsTargetContext()
    )

    # 4. Owner-only trial hides context even from an admin.
    await session.execute(
        sa.update(Trial).where(Trial.job_id == job_id).values(owner_only=True)
    )
    await session.commit()
    admin = Principal(user_id=ADMIN, role=Role.ADMIN)
    assert (
        await jobs_target_context(session, admin, [job_id], []) == JobsTargetContext()
    )

    # 5. Private task hides context from a reader who can read the shared job/analysis.
    benchmark, tasks = await _custom_benchmark(session, count=1)
    benchmark.visibility = "public"
    benchmark.published_at = now
    benchmark.published_by = ADMIN
    tasks[0].visibility = TaskVisibility.BENCHMARK
    group = await _custom_group(session, benchmark, tasks, submitted_by=OWNER)
    shared_job, _trials, _voids, _slots = await _shared_job(
        session, group, tasks[0], rewards=(0.5,), voids=0
    )
    shared_job_id = shared_job.job_id
    shared_task_id = tasks[0].task_id
    await session.commit()

    shared_pub = await client.post(
        f"/analyses?job_id={shared_job_id}&producer=run-analysis",
        content=_report(tmp_path / "r2"),
        headers={**as_user(OWNER), **GZIP},
    )
    assert shared_pub.status_code == 201, shared_pub.text
    shared_analysis_id = shared_pub.json()["analysis_id"]

    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.task_id == shared_task_id
        )
    )
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == shared_task_id)
        .values(visibility=TaskVisibility.PRIVATE)
    )
    await session.commit()

    hidden_detail = await client.get(
        f"/analyses/{shared_analysis_id}", headers=as_user(STRANGER)
    )
    assert hidden_detail.status_code == 200, hidden_detail.text
    hidden_body = hidden_detail.json()
    assert hidden_body["task_id"] is None
    assert hidden_body["task_name"] is None
    assert hidden_body["target_agent"] is None
    assert hidden_body["target_model"] is None
    assert (
        await jobs_target_context(session, stranger, [shared_job_id], [])
        == JobsTargetContext()
    )

    # 6. Pre-ingest shared job (0 trials) on a private task also hides all context.
    await session.execute(sa.delete(Trial).where(Trial.job_id == shared_job_id))
    await session.commit()
    assert (
        await jobs_target_context(session, stranger, [shared_job_id], [])
        == JobsTargetContext()
    )

    # 7. SQL model qualification preserves namespaced IDs without double prefixing.
    cases = [
        ("openai", "gpt-6.2-sol", "openai/gpt-6.2-sol"),
        ("openai", "openai/gpt-6.2-sol", "openai/gpt-6.2-sol"),
        (
            "openrouter",
            "deepseek/deepseek-v4-flash",
            "openrouter/deepseek/deepseek-v4-flash",
        ),
        (
            "openrouter",
            "openrouter/deepseek/deepseek-v4-flash",
            "openrouter/deepseek/deepseek-v4-flash",
        ),
        (
            "together",
            "deepseek/deepseek-v4-flash",
            "together/deepseek/deepseek-v4-flash",
        ),
        (None, "gpt-6.2-sol", "gpt-6.2-sol"),
        ("openai", "", None),
        ("openai", None, None),
    ]
    for provider, model_name, expected in cases:
        got = (
            await session.execute(
                sa.select(
                    _qualified_model_expr(
                        sa.cast(sa.literal(provider), sa.String),
                        sa.cast(sa.literal(model_name), sa.String),
                    )
                )
            )
        ).scalar_one()
        assert got == expected
