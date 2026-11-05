"""Settings > Activity counts work in flight and plugin launches for the owner alone,
and a page view is one log line with its path and viewer."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta

import pytest
from test_analyses_api import OWNER, STRANGER, _custom_run_group
from test_analysis_deletion_api import TREE, _analysis

from ge_api.db.tables import (
    Analysis,
    JobSubmission,
    Skill2EnvGeneration,
    Skill2EnvSource,
    TaskQaSession,
)
from ge_api.testing import as_user
from ge_core.plugins.skill2env.contracts import GenerationOptions, SkillSource
from ge_core.ports.runner import RunStatus

BASE = "/admin/activity"


def _job(kind: str, status: RunStatus, by: str = OWNER) -> JobSubmission:
    """A job as a launch files one, in *status*."""
    return JobSubmission(
        kind=kind, submitted_by=by, harbor_job_config={}, status=status
    )


async def _generation(session, by: str, job: JobSubmission) -> Skill2EnvGeneration:
    """A skill2env conversion of an uploaded skill, linked to its running job."""
    source_model = SkillSource(
        source_kind="upload",
        skill_path="demo",
        name="demo",
        manifest_digest="sha256:" + "f" * 64,
        bundle_digest="a" * 64,
        file_count=1,
        size_bytes=10,
    )
    source = Skill2EnvSource(
        owner_id=by,
        manifest_digest=source_model.manifest_digest,
        snapshot=source_model.model_dump(mode="json"),
    )
    session.add(source)
    await session.flush()
    generation = Skill2EnvGeneration(
        job_id=job.job_id,
        owner_id=by,
        source_id=source.source_id,
        idempotency_key=f"activity-{job.job_id}",
        options=GenerationOptions().model_dump(mode="json"),
    )
    session.add(generation)
    await session.flush()
    return generation


def _chat(by: str, status: str, **fields) -> TaskQaSession:
    """A conversational plugin session as Task QA opens one."""
    return TaskQaSession(
        owner_id=by, plugin_version="1", model="fixture", status=status, **fields
    )


@pytest.mark.parametrize("user", ["dev-dev", "dev-contributor"])
async def test_only_the_owner_reads_activity(client, users, user: str) -> None:
    """A dev's admin reach stops at the owner's books; a contributor has none."""
    response = await client.get(BASE, headers=as_user(user))
    assert response.status_code == 403


async def test_activity_counts_work_in_flight_and_launches_in_the_window(
    client, session, users
) -> None:
    """Jobs pending or running by kind, queued plugin runs and busy chats are in
    flight; launches count per plugin and per account, uploads and old rows aside."""
    session.add_all(
        [
            _job("harbor_run", RunStatus.PENDING),
            _job("harbor_run", RunStatus.PENDING, by=STRANGER),
            _job("harbor_run", RunStatus.RUNNING),
            _job("harbor_run", RunStatus.SUCCEEDED),
        ]
    )
    generating = _job("skill2env_generate", RunStatus.RUNNING)
    session.add(generating)
    await session.flush()
    await _generation(session, OWNER, generating)
    group = await _custom_run_group(session, OWNER)
    await _analysis(session, group.group_id, status="queued")
    await _analysis(session, group.group_id, by=STRANGER, status="failed")
    old = datetime.now(UTC) - timedelta(days=60)
    await _analysis(session, group.group_id, status="ready", created_at=old)
    # An upload files a report with no agent: it is not a plugin launch.
    session.add(
        Analysis(
            target_kind="run_group",
            group_id=group.group_id,
            producer="hand-written@1",
            submitted_by=OWNER,
            status="ready",
            manifest_digest=TREE,
            file_count=3,
            unpacked_bytes=120,
        )
    )
    session.add_all([_chat(OWNER, "running"), _chat(STRANGER, "idle")])
    await session.flush()

    response = await client.get(BASE, headers=as_user("dev-admin"))
    assert response.status_code == 200
    body = response.json()
    assert body["in_flight"] == [
        {"source": "jobs", "name": "harbor_run", "status": "pending", "count": 2},
        {"source": "jobs", "name": "harbor_run", "status": "running", "count": 1},
        {
            "source": "jobs",
            "name": "skill2env_generate",
            "status": "running",
            "count": 1,
        },
        {"source": "plugins", "name": "run-analysis", "status": "queued", "count": 1},
        {"source": "plugins", "name": "task-qa", "status": "running", "count": 1},
    ]
    assert body["plugin_use"] == [
        {"plugin": "run-analysis", "launches": 2, "users": 2},
        {"plugin": "task-qa", "launches": 2, "users": 2},
        {"plugin": "skill2env", "launches": 1, "users": 1},
    ]
    assert {
        (r["plugin"], r["user_id"], r["launches"]) for r in body["plugin_use_by_user"]
    } == {
        ("run-analysis", OWNER, 1),
        ("run-analysis", STRANGER, 1),
        ("task-qa", OWNER, 1),
        ("task-qa", STRANGER, 1),
        ("skill2env", OWNER, 1),
    }

    since = (datetime.now(UTC) - timedelta(days=90)).isoformat()
    wider = await client.get(
        BASE, params={"since": since}, headers=as_user("dev-admin")
    )
    assert {"plugin": "run-analysis", "launches": 3, "users": 2} in wider.json()[
        "plugin_use"
    ]


async def test_a_page_view_logs_its_path_and_viewer(client, users, caplog) -> None:
    """One `page_view` line per view; a query string or a missing session is refused."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.usage")
    response = await client.post(
        "/usage/page-views",
        json={"path": "/runs/0b8e"},
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 204
    [record] = [r for r in caplog.records if r.name == "uvicorn.error.ge_api.usage"]
    assert json.loads(record.message.removeprefix("page_view ")) == {
        "path": "/runs/0b8e",
        "user": "dev-contributor",
    }
    refused = await client.post(
        "/usage/page-views",
        json={"path": "/runs?tab=1"},
        headers=as_user("dev-contributor"),
    )
    assert refused.status_code == 422
    unknown = await client.post(
        "/usage/page-views", json={"path": "/runs"}, headers=as_user("nobody-at-all")
    )
    assert unknown.status_code == 401
