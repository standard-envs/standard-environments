"""Harbor checks routes: who may press, who may read the card, and what it reads."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_draft_gate_api import _create_draft

from ge_api.db.tables import (
    HarborCheckRun,
    JobSubmission,
    Task,
    UserCredential,
    ValidityGateRun,
)
from ge_api.services.bundles import ingest_bundle
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.live_changes import readable_subjects
from ge_api.testing import allow_only_lanes, as_user, write_bundle
from ge_core.harbor_checks import CHECKS_CONFIG_KEY
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

MIGRATION = (
    Path(__file__).parents[1] / "migrations/versions/20261111_harbor_check_runs.py"
)


async def _task(session, bundle_storage, tmp_path, users) -> Task:
    """An ingested task authored by the contributor."""
    author = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    result = await ingest_bundle(
        session, bundle_storage, author, write_bundle(tmp_path / "bundle")
    )
    return result.task


async def _claude(session, user_id: str) -> UserCredential:
    """A verified Claude subscription credential for *user_id*."""
    credential = UserCredential(
        user_id=user_id,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="harbor-checks",
        secret_ref=f"test:checks-{uuid4()}",
        fingerprint=uuid4().hex,
        hint="test credential",
    )
    session.add(credential)
    await session.flush()
    return credential


async def _finish(session, job_id: UUID, *, passed: bool) -> None:
    """Record a run as the worker does when its job ends."""
    job = await session.get(JobSubmission, job_id)
    job.status = RunStatus.SUCCEEDED if passed else RunStatus.FAILED
    run = await session.get(HarborCheckRun, job_id)
    run.passed = passed
    run.recorded_at = datetime.now(UTC)
    # A later press is a later transaction; this test's presses share one `now()`.
    run.created_at -= timedelta(minutes=1)
    await session.flush()


async def test_the_author_presses_once_and_the_run_lands_on_the_allowed_lane(
    client, session, users, bundle_storage, tmp_path, api_app
) -> None:
    """The author presses once and the run lands on the allowed lane."""
    allow_only_lanes(api_app, "gcpbatch")
    task = await _task(session, bundle_storage, tmp_path, users)
    await _claude(session, users["contributor"])
    path = f"/tasks/{task.task_id}/harbor-checks"

    first = await client.post(path, headers=as_user(users["contributor"]))
    second = await client.post(path, headers=as_user(users["contributor"]))

    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    body = first.json()
    assert body["state"] == "running" and body["can_run"] is False
    assert second.json()["run"]["job_id"] == body["run"]["job_id"]
    assert [
        (line["number"], line["label"], line["passed"]) for line in body["run"]["lines"]
    ] == [
        (1, "No-op", None),
        (2, "Oracle", None),
        (3, "Analyze", None),
        (4, "Check", None),
        (5, "Lint", None),
    ]
    job = await session.get(JobSubmission, UUID(body["run"]["job_id"]))
    assert job.environment == "gcpbatch"
    assert CHECKS_CONFIG_KEY in job.harbor_job_config
    assert (await session.get(ValidityGateRun, job.job_id)).rung is None


async def test_a_reader_sees_the_card_but_only_the_author_may_press(
    client, session, users, bundle_storage, tmp_path
) -> None:
    # New tasks are public today (`default_visibility_for_new_tasks`).
    """A reader sees the card but only the author may press."""
    task = await _task(session, bundle_storage, tmp_path, users)
    path = f"/tasks/{task.task_id}/harbor-checks"

    reader = await client.get(path, headers=as_user(users["reviewer"]))
    author = await client.get(path, headers=as_user(users["contributor"]))
    pressed = await client.post(path, headers=as_user(users["reviewer"]))

    assert reader.status_code == 200, reader.text
    assert reader.json()["state"] == "none" and reader.json()["can_run"] is False
    assert author.json()["can_run"] is True
    assert pressed.status_code == 403


async def test_a_private_task_is_not_found_for_anyone_else(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """A private task is not found for anyone else."""
    task = await _task(session, bundle_storage, tmp_path, users)
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    path = f"/tasks/{task.task_id}/harbor-checks"

    read = await client.get(path, headers=as_user(users["reviewer"]))
    pressed = await client.post(path, headers=as_user(users["reviewer"]))

    assert (read.status_code, pressed.status_code) == (404, 404)


async def test_a_presser_without_a_claude_credential_queues_nothing(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """A presser without a claude credential queues nothing."""
    task = await _task(session, bundle_storage, tmp_path, users)

    response = await client.post(
        f"/tasks/{task.task_id}/harbor-checks", headers=as_user(users["contributor"])
    )

    assert response.status_code == 409
    assert "verified claude-code credential" in response.json()["detail"]
    count = await session.scalar(sa.select(sa.func.count()).select_from(HarborCheckRun))
    assert count == 0


async def test_a_version_whose_every_line_passed_greys_out_and_refuses_a_rerun(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """A version whose every line passed greys out and refuses a rerun."""
    task = await _task(session, bundle_storage, tmp_path, users)
    await _claude(session, users["contributor"])
    path = f"/tasks/{task.task_id}/harbor-checks"
    queued = await client.post(path, headers=as_user(users["contributor"]))
    await _finish(session, UUID(queued.json()["run"]["job_id"]), passed=True)

    card = await client.get(path, headers=as_user(users["contributor"]))
    again = await client.post(path, headers=as_user(users["contributor"]))

    assert card.json()["state"] == "passed" and card.json()["can_run"] is False
    assert again.status_code == 409
    assert "every line already passed" in again.json()["detail"]


async def test_a_version_with_a_failed_line_may_run_again(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """A version with a failed line may run again."""
    task = await _task(session, bundle_storage, tmp_path, users)
    await _claude(session, users["contributor"])
    path = f"/tasks/{task.task_id}/harbor-checks"
    queued = await client.post(path, headers=as_user(users["contributor"]))
    await _finish(session, UUID(queued.json()["run"]["job_id"]), passed=False)

    card = await client.get(path, headers=as_user(users["contributor"]))
    again = await client.post(path, headers=as_user(users["contributor"]))

    assert card.json()["state"] == "failed_lines" and card.json()["can_run"] is True
    assert again.status_code == 202, again.text
    assert again.json()["run"]["job_id"] != queued.json()["run"]["job_id"]


async def test_a_draft_runs_against_the_revision_its_presser_saw(
    client, session, users
) -> None:
    """A draft runs against the revision its presser saw."""
    draft = await _create_draft(client, users, name="harbor-checks-draft")
    await _claude(session, users["contributor"])
    path = f"/drafts/{draft['draft_id']}/harbor-checks"
    revision = draft["current"]["revision_id"]

    stale = await client.post(
        path,
        headers=as_user(users["contributor"]),
        json={"expected_revision_id": str(uuid4())},
    )
    queued = await client.post(
        path,
        headers=as_user(users["contributor"]),
        json={"expected_revision_id": revision},
    )
    card = await client.get(path, headers=as_user(users["contributor"]))
    hidden = await client.get(path, headers=as_user(users["reviewer"]))

    assert stale.status_code == 409
    assert queued.status_code == 202, queued.text
    assert queued.json()["run"]["digest"] == draft["current"]["harbor_digest"]
    run = await session.get(ValidityGateRun, UUID(queued.json()["run"]["job_id"]))
    assert str(run.draft_revision_id) == revision and run.task_id is None
    assert card.json()["state"] == "running"
    assert hidden.status_code == 404


def _migration():
    """The Harbor checks migration module, loaded from its file."""
    spec = importlib.util.spec_from_file_location(MIGRATION.stem, MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _subjects_query() -> str:
    """The migration's subject query for one written `harbor_check_runs` row."""
    return _migration()._SUBJECTS


async def test_the_downgrade_refuses_once_a_run_exists_before_changing_anything(
    client, session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A recorded run sealed both rungs under one job id, which the old unique
    constraint cannot hold; dropping the table would also delete every card."""
    task = await _task(session, bundle_storage, tmp_path, users)
    await _claude(session, users["contributor"])
    await client.post(
        f"/tasks/{task.task_id}/harbor-checks", headers=as_user(users["contributor"])
    )
    migration = _migration()
    connection = await session.connection()

    def downgrade(sync_connection) -> None:
        """Run the real downgrade on this transaction, failing on any schema change."""
        monkeypatch.setattr(migration.op, "get_bind", lambda: sync_connection)
        for name in ("f", "drop_constraint", "drop_column", "drop_table", "execute"):
            monkeypatch.setattr(
                migration.op, name, lambda *_a, _n=name, **_k: pytest.fail(_n)
            )
        migration.downgrade()

    with pytest.raises(RuntimeError, match="Harbor checks run"):
        await connection.run_sync(downgrade)


async def test_a_card_change_is_heard_by_whoever_may_read_the_task(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """A card change is heard by whoever may read the task."""
    task = await _task(session, bundle_storage, tmp_path, users)
    task.visibility = TaskVisibility.PRIVATE
    await _claude(session, users["contributor"])
    queued = await client.post(
        f"/tasks/{task.task_id}/harbor-checks", headers=as_user(users["contributor"])
    )
    job_id = queued.json()["run"]["job_id"]

    sent = set(
        await session.scalars(
            sa.text(
                "SELECT t.subject FROM (SELECT * FROM harbor_check_runs "
                f"WHERE job_id = CAST(:job AS uuid)) AS r CROSS JOIN LATERAL "
                f"({_subjects_query()}) AS t(subject)"
            ),
            {"job": job_id},
        )
    )
    triggers = set(
        await session.scalars(
            sa.text(
                "SELECT tgname FROM pg_trigger WHERE tgrelid = "
                "CAST('harbor_check_runs' AS regclass) AND tgname LIKE 'live_change_%'"
            )
        )
    )

    subject = f"harbor_checks:{task.task_id}"
    assert sent == {subject}
    assert triggers == {"live_change_write", "live_change_update"}
    for who, expected in (
        (users["contributor"], {subject}),
        (users["reviewer"], set()),
        (users["admin"], {subject}),
    ):
        viewer = await DatabasePrincipalRepository.read_principal(session, who)
        assert viewer is not None
        assert await readable_subjects(session, viewer, [subject]) == expected


async def test_a_drafts_card_subject_follows_the_draft_read_rule(
    client, session, users
) -> None:
    """A drafts card subject follows the draft read rule."""
    draft = await _create_draft(client, users, name="harbor-checks-live")
    subject = f"harbor_checks:{draft['draft_id']}"

    for who, expected in (
        (users["contributor"], {subject}),
        (users["reviewer"], set()),
    ):
        viewer = await DatabasePrincipalRepository.read_principal(session, who)
        assert viewer is not None
        assert await readable_subjects(session, viewer, [subject]) == expected


async def test_ids_that_name_no_draft_cost_no_per_draft_read(
    client, session, users, monkeypatch
) -> None:
    """A stream may name many unknown ids; they drop in one query, and only real drafts
    take the draft read rule. Before, each one ran its own `get_draft`."""
    from ge_api.services import authoring

    draft = await _create_draft(client, users, name="harbor-checks-live-many")
    real = authoring.get_draft
    calls: list[UUID] = []

    async def counting_get_draft(session, principal, draft_id, **kwargs):
        """Count each per-draft read, then do it."""
        calls.append(draft_id)
        return await real(session, principal, draft_id, **kwargs)

    monkeypatch.setattr(authoring, "get_draft", counting_get_draft)
    viewer = await DatabasePrincipalRepository.read_principal(
        session, users["contributor"]
    )
    assert viewer is not None
    subjects = [f"harbor_checks:{uuid4()}" for _ in range(40)]
    subjects.append(f"harbor_checks:{draft['draft_id']}")

    readable = await readable_subjects(session, viewer, subjects)

    assert readable == {f"harbor_checks:{draft['draft_id']}"}
    assert calls == [UUID(draft["draft_id"])]


async def test_a_drafts_card_is_read_for_the_revision_asked_about(
    client, session, users
) -> None:
    """A page keyed to revision R1 reads R1's card; before, the GET ignored the revision
    and answered with the current one's, so a moved draft's card landed under R1."""
    draft = await _create_draft(client, users, name="harbor-checks-revisions")
    await _claude(session, users["contributor"])
    path = f"/drafts/{draft['draft_id']}/harbor-checks"
    first = draft["current"]["revision_id"]
    headers = as_user(users["contributor"])
    queued = await client.post(
        path, headers=headers, json={"expected_revision_id": first}
    )
    assert queued.status_code == 202, queued.text
    edited = await client.put(
        f"/drafts/{draft['draft_id']}/files/instruction.md",
        headers=headers,
        json={"expected_revision_id": first, "content": "a newer revision\n"},
    )
    assert edited.status_code == 200, edited.text
    second = edited.json()["current"]["revision_id"]

    old = await client.get(path, params={"revision_id": first}, headers=headers)
    new = await client.get(path, params={"revision_id": second}, headers=headers)
    foreign = await client.get(
        path, params={"revision_id": str(uuid4())}, headers=headers
    )

    assert (old.json()["state"], old.json()["can_run"]) == ("running", False)
    assert (new.json()["state"], new.json()["can_run"]) == ("none", True)
    assert foreign.status_code == 404
