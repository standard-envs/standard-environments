"""Settings > Activity counts work in flight and plugin launches for the owner alone."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from skill2env_support import add_generation
from test_analyses_api import OWNER, STRANGER, _custom_run_group
from test_analysis_deletion_api import TREE, _analysis

from ge_api.db.tables import (
    Analysis,
    JobSubmission,
    Skill2EnvGeneration,
    TaskQaSession,
)
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus

BASE = "/admin/activity"


def _job(kind: str, status: RunStatus, by: str = OWNER) -> JobSubmission:
    """A job as a launch files one, in *status*."""
    return JobSubmission(
        kind=kind, submitted_by=by, harbor_job_config={}, status=status
    )


async def _generation(session, by: str, job: JobSubmission) -> Skill2EnvGeneration:
    """A skill2env conversion of an uploaded skill, linked to its running job."""
    return await add_generation(session, by, job)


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
            _job("image_build", RunStatus.RUNNING),
        ]
    )
    # Since the 2026-11-21 removal no conversion is live: it counts only as a launch.
    converted = _job("skill2env_generate", RunStatus.SUCCEEDED)
    session.add(converted)
    await session.flush()
    await _generation(session, OWNER, converted)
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
    # A deleted account's launch stays, its account id set to NULL by the foreign key.
    session.add(
        Analysis(
            target_kind="run_group",
            group_id=group.group_id,
            producer="run-analysis@0.4.0",
            agent="codex",
            submitted_by=None,
            status="failed",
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
        {"source": "jobs", "name": "image_build", "status": "running", "count": 1},
        {"source": "plugins", "name": "run-analysis", "status": "queued", "count": 1},
        {"source": "plugins", "name": "task-qa", "status": "running", "count": 1},
    ]
    assert body["plugin_use"] == [
        {"plugin": "run-analysis", "launches": 3, "users": 2},
        {"plugin": "task-qa", "launches": 2, "users": 2},
        {"plugin": "skill2env", "launches": 1, "users": 1},
    ]
    assert {
        (r["plugin"], r["user_id"], r["launches"]) for r in body["plugin_use_by_user"]
    } == {
        ("run-analysis", OWNER, 1),
        ("run-analysis", STRANGER, 1),
        ("run-analysis", None, 1),
        ("task-qa", OWNER, 1),
        ("task-qa", STRANGER, 1),
        ("skill2env", OWNER, 1),
    }

    since = (datetime.now(UTC) - timedelta(days=90)).isoformat()
    wider = await client.get(
        BASE, params={"since": since}, headers=as_user("dev-admin")
    )
    assert {"plugin": "run-analysis", "launches": 4, "users": 2} in wider.json()[
        "plugin_use"
    ]
