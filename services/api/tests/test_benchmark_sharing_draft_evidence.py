"""Draft-backed benchmark evaluations remain private across shared read surfaces."""

from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_analyses_api import GZIP, _report
from test_run_groups_drafts import OWNER, _benchmark, _draft, _pick, _request

from ge_api.db.tables import (
    DraftRevisionRun,
    Job,
    JobSubmission,
    RunGroup,
    RunGroupTaskRevision,
    Trial,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.benchmark_access import shared_group, shared_job
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.trial_stream import _may_read_job_stream
from ge_api.services.visibility import trial_readable_to
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

STRANGER = "dev-reviewer"


async def _draft_evidence(client, session, storage, tmp_path, can_edit):
    """Launch through task_drafts, then retain the resulting job's finalized trial."""
    benchmark_id, tasks = await _benchmark(session, storage, count=1)
    revision = await _draft(
        session, storage, tasks[0], {"instruction.md": b"Private draft\n"}
    )
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=can_edit,
        )
    )
    await session.flush()
    launched = await client.post(
        "/run-groups",
        headers=as_user(OWNER),
        json=_request(
            benchmark_id, "private-draft", {str(tasks[0].task_id): _pick(revision)}
        ),
    )
    assert launched.status_code == 202, launched.text
    group_id = UUID(launched.json()["group_id"])
    job = await session.get(
        JobSubmission, UUID(launched.json()["children"][0]["job_id"])
    )
    assert (
        await session.scalar(
            sa.select(RunGroupTaskRevision.revision_id).where(
                RunGroupTaskRevision.group_id == group_id
            )
        )
        == revision.revision_id
    )
    assert (
        await session.scalar(
            sa.select(DraftRevisionRun.revision_id).where(
                DraftRevisionRun.job_id == job.job_id
            )
        )
        == revision.revision_id
    )
    job.status = RunStatus.SUCCEEDED
    job.terminal_status = RunStatus.SUCCEEDED
    session.add(Job(job_id=job.job_id, n_total_trials=1))
    await session.flush()
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name="draft-trial",
        task_id=tasks[0].task_id,
        task_name=f"{tasks[0].org}/{tasks[0].name}",
        task_digest=revision.harbor_digest,
        agent_name="nop",
        submitted_by=OWNER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.commit()
    published = await client.post(
        f"/analyses?group_id={group_id}&producer=run-analysis",
        content=_report(tmp_path / "draft-report"),
        headers={**as_user(OWNER), **GZIP},
    )
    assert published.status_code == 201, published.text
    await session.refresh(job)
    await session.refresh(trial)
    return benchmark_id, group_id, job, trial, published.json()["analysis_id"]


@pytest.mark.parametrize("can_edit", [False, True])
async def test_draft_evidence_is_not_inherited_from_benchmark_grants(
    client, session, users, bundle_storage, tmp_path, monkeypatch, can_edit
):
    """View and Edit grants expose neither draft groups nor their execution evidence."""
    from ge_api.routers import jobs
    from ge_api.services.job_logs import LogReadAdmission

    monkeypatch.setattr(jobs, "LOG_READS", LogReadAdmission())
    benchmark_id, group_id, job, trial, report_id = await _draft_evidence(
        client, session, bundle_storage, tmp_path, can_edit
    )
    recipient = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    paths = [
        f"/run-groups/{group_id}",
        f"/jobs/{job.job_id}",
        f"/jobs/{job.job_id}/logs",
        f"/trials/{trial.trial_id}",
        f"/analyses/{report_id}",
        f"/analyses/{report_id}/files/content?path=SUMMARY.md",
    ]
    statuses = {}
    for path in paths:
        response = await client.get(path, headers=as_user(STRANGER))
        statuses[path] = response.status_code
    predicates = {
        "group": await session.scalar(
            sa.select(RunGroup.group_id).where(
                RunGroup.group_id == group_id, shared_group(recipient)
            )
        ),
        "job": await session.scalar(
            sa.select(JobSubmission.job_id).where(
                JobSubmission.job_id == job.job_id,
                shared_job(recipient, JobSubmission.job_id),
            )
        ),
        "visible_job": await session.scalar(
            sa.select(JobSubmission.job_id).where(
                JobSubmission.job_id == job.job_id, job_visible_to(recipient)
            )
        ),
        "trial": await session.scalar(
            sa.select(Trial.trial_id).where(
                Trial.trial_id == trial.trial_id, trial_readable_to(recipient)
            )
        ),
    }
    stream = (
        await _may_read_job_stream(session, recipient, job, trial, trial.trial_name)
    )[0]
    lists = {}
    for path, expected_status in {
        f"/run-groups?custom_benchmark_id={benchmark_id}": 200,
        f"/analyses?group_id={group_id}": 404,
        f"/custom-benchmarks/{benchmark_id}/leaderboard/settings": 200,
    }.items():
        response = await client.get(path, headers=as_user(STRANGER))
        assert response.status_code == expected_status, (path, response.text)
        if expected_status == 200:
            lists[path] = response.text
    assert statuses == dict.fromkeys(paths, 404)
    assert predicates == dict.fromkeys(predicates)
    assert not stream
    assert all(
        str(group_id) not in body and str(report_id) not in body
        for body in lists.values()
    )
    for user in [OWNER, "dev-admin"]:
        for path in paths[:4]:
            response = await client.get(path, headers=as_user(user))
            assert response.status_code == 200, (user, path, response.text)
    owner_report = await client.get(f"/analyses/{report_id}", headers=as_user(OWNER))
    assert owner_report.status_code == 200
