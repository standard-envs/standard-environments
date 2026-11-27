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
    JobCredential,
    JobEnv,
    JobGatewayRoute,
    JobSubmission,
    Submission,
    Task,
    UserCredential,
    UserPluginPick,
    ValidityGateRun,
)
from ge_api.services.bundles import ingest_bundle
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.jobs import publish_org
from ge_api.services.live_changes import readable_subjects
from ge_api.testing import allow_only_lanes, as_user, write_bundle
from ge_core.gcp_batch.manifest import GRADED_IN_PLACE
from ge_core.harbor_checks import CHECKS_CONFIG_KEY, LineItem
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole
from ge_core.models.review import ReviewState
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


#: A claude-code pick as Settings' picker saves it (`CODEX_PICK` in the plugin tests).
CLAUDE_PICK = {
    "agent": "claude-code",
    "model": "anthropic/claude-sonnet-5-5",
    "picked_model": "claude-sonnet-5-5",
}


async def _save_pick(session, user_id: str, credential_id: UUID, **pick) -> None:
    """Save *user_id*'s Harbor checks pick on *credential_id*, claude-code
    by default."""
    session.add(
        UserPluginPick(
            user_id=user_id,
            plugin="harbor-checks",
            role="checker",
            credential_id=credential_id,
            **{"agent_options": {}, **CLAUDE_PICK, **pick},
        )
    )
    await session.flush()


async def _claude(session, user_id: str, *, pick: bool = True) -> UserCredential:
    """A verified Claude subscription credential for *user_id*, saved as their checker
    pick unless *pick* is false."""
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
    if pick:
        await _save_pick(session, user_id, credential.credential_id)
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
    client, session, users, bundle_storage, tmp_path, api_app, monkeypatch
) -> None:
    """The author presses once and the run lands on the allowed lane."""
    allow_only_lanes(api_app, "gcpbatch")
    _admit_on(monkeypatch, [], {"project_id": "p", "region": "r"})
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


def _admit_on(
    monkeypatch,
    admitted: list[tuple[str, str | None, object]],
    kwargs: dict[str, object],
) -> None:
    """The press's lane admission, recording each lane, gateway and subject."""

    async def admit(selection, *, task, gateway=None, **_kwargs):
        """Admit *selection* as `resolve_sandbox` would, with fixed kwargs."""
        admitted.append((selection.provider, gateway, task))
        return selection.provider, dict(kwargs)

    monkeypatch.setattr(
        "ge_api.routers.harbor_checks.resolve_sandbox", admit, raising=False
    )


async def test_the_press_freezes_the_lanes_admission_as_a_fresh_run_does(
    client, session, users, bundle_storage, tmp_path, api_app, monkeypatch
) -> None:
    """The job carries the lane's estate and shape, graded in place; before, a Batch
    press froze neither and the worker refused it for lacking project_id and region."""
    allow_only_lanes(api_app, "gcpbatch")
    task = await _task(session, bundle_storage, tmp_path, users)
    await _claude(session, users["contributor"])
    admitted: list[tuple[str, str | None, object]] = []
    _admit_on(
        monkeypatch,
        admitted,
        {"project_id": "p", "region": "r", "machine_type": "e2-standard-4"},
    )

    response = await client.post(
        f"/tasks/{task.task_id}/harbor-checks", headers=as_user(users["contributor"])
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["run"]["job_id"]))
    assert [(lane, gateway) for lane, gateway, _ in admitted] == [("gcpbatch", None)]
    assert admitted[0][2].task_id == task.task_id
    assert job.environment_kwargs == {
        "project_id": "p",
        "region": "r",
        "machine_type": "e2-standard-4",
        GRADED_IN_PLACE: True,
    }
    assert job.wait_reason is None


async def test_a_press_on_an_unpublished_image_waits_on_its_publish(
    client, session, users, bundle_storage, tmp_path, api_app, monkeypatch
) -> None:
    """An admin's press on a task whose image is not yet published holds on that
    publish, as a fresh run does, instead of launching a job the VM cannot pull."""
    from ge_api.services.sandbox import ImagePublishPending

    allow_only_lanes(api_app, "gcpbatch")
    task = await _task(session, bundle_storage, tmp_path, users)
    await _claude(session, users["admin"])

    async def pending(selection, **_kwargs):
        """The publish this press started is still running."""
        raise ImagePublishPending(
            dataset="acme",
            workflow_id="images-acme",
            run_id=None,
            environment_kwargs={"project_id": "p", "region": "r"},
        )

    monkeypatch.setattr(
        "ge_api.routers.harbor_checks.resolve_sandbox", pending, raising=False
    )

    response = await client.post(
        f"/tasks/{task.task_id}/harbor-checks", headers=as_user(users["admin"])
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["run"]["job_id"]))
    assert job.wait_reason == "image_publish"
    assert job.last_error == "waiting for image publish images-acme"
    assert job.sandbox_project_id == "p" and job.sandbox_region == "r"
    # The worker publishes this org's images; before, a gate job named no org and
    # the hold failed with "image publish wait has no dataset to publish".
    assert await publish_org(session, job) == task.org


async def test_a_press_refused_after_its_pick_never_reaches_the_lane(
    client, session, users, bundle_storage, tmp_path, api_app, monkeypatch
) -> None:
    """A gateway pick's judge key the presser lacks refuses the press before the lane's
    admission, which may start an image publish; before, the lane was asked first."""
    from test_jobs_api import _with_deepseek_byok

    task = await _task(session, bundle_storage, tmp_path, users)
    key = await _with_deepseek_byok(api_app, session, tmp_path)
    await _save_pick(
        session,
        key.user_id,
        key.credential_id,
        agent="goose",
        model="deepseek/deepseek-flash",
        picked_model="deepseek/deepseek-flash",
    )
    allow_only_lanes(api_app, "docker")
    admitted: list[tuple[str, str | None, object]] = []
    _admit_on(monkeypatch, admitted, {})

    response = await client.post(
        f"/tasks/{task.task_id}/harbor-checks",
        headers=as_user(key.user_id),
        json={"judge_credential_id": str(uuid4())},
    )

    assert response.status_code == 404, response.text
    assert admitted == []
    count = await session.scalar(sa.select(sa.func.count()).select_from(HarborCheckRun))
    assert count == 0


async def test_a_lane_that_refuses_the_task_queues_nothing(
    client, session, users, bundle_storage, tmp_path, api_app, monkeypatch
) -> None:
    """The lane's admission refusal is the press's 409; before, the press queued a job
    the worker failed with no reason on the card."""
    from ge_api.services.jobs import JobSubmissionRefused

    allow_only_lanes(api_app, "gcpbatch")
    task = await _task(session, bundle_storage, tmp_path, users)
    await _claude(session, users["contributor"])

    async def refuse(selection, **_kwargs):
        """The lane cannot run this task."""
        raise JobSubmissionRefused("task bundle has no task.toml")

    monkeypatch.setattr(
        "ge_api.routers.harbor_checks.resolve_sandbox", refuse, raising=False
    )

    response = await client.post(
        f"/tasks/{task.task_id}/harbor-checks", headers=as_user(users["contributor"])
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "task bundle has no task.toml"
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(HarborCheckRun))
        == 0
    )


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


async def test_a_presser_with_no_saved_pick_queues_nothing(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """No platform default runs Harbor checks: a presser holding a usable Claude key but
    no saved pick is sent to Settings. Before, the press ran on a configured model."""
    task = await _task(session, bundle_storage, tmp_path, users)
    await _claude(session, users["contributor"], pick=False)
    path = f"/tasks/{task.task_id}/harbor-checks"

    card = await client.get(path, headers=as_user(users["contributor"]))
    response = await client.post(path, headers=as_user(users["contributor"]))

    assert card.json()["can_run"] is True and card.json()["has_pick"] is False

    assert response.status_code == 409, response.text
    assert "in Settings, Plugins" in response.json()["detail"]
    count = await session.scalar(sa.select(sa.func.count()).select_from(HarborCheckRun))
    assert count == 0


async def test_the_saved_pick_names_the_checkers_cli_model_and_key(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """The job runs the presser's own pick: its CLI, its model, and its key bound as the
    agent credential. Before, the model came from platform config."""
    task = await _task(session, bundle_storage, tmp_path, users)
    credential = await _claude(session, users["contributor"])
    path = f"/tasks/{task.task_id}/harbor-checks"

    card = await client.get(path, headers=as_user(users["contributor"]))
    response = await client.post(path, headers=as_user(users["contributor"]))

    assert card.json()["has_pick"] is True
    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["run"]["job_id"]))
    checks = job.harbor_job_config[CHECKS_CONFIG_KEY]
    assert (checks["agent"], checks["model"]) == ("claude-code", "claude-sonnet-5-5")
    bound = await session.scalars(
        sa.select(JobCredential.credential_id).where(JobCredential.job_id == job.job_id)
    )
    assert list(bound) == [credential.credential_id]
    assert await session.get(JobGatewayRoute, job.job_id) is None
    assert response.json()["run"]["model"] == "claude-sonnet-5-5"


async def test_an_other_providers_key_runs_the_checker_through_the_gateway(
    client, api_app, session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Another provider's key freezes the job's own BYO route, so the checker holds a
    virtual key and is the gateway entry. Before, only a Claude sign-in could run it."""
    from test_jobs_api import _with_deepseek_byok

    from ge_core.adapters.local_runner import LocalHarborRunner
    from ge_core.ports.gateway_route import GatewayRuntime
    from ge_core.ports.runner import JobSpec

    task = await _task(session, bundle_storage, tmp_path, users)
    key = await _with_deepseek_byok(api_app, session, tmp_path)
    await _save_pick(
        session,
        key.user_id,
        key.credential_id,
        agent="goose",
        model="deepseek/deepseek-flash",
        picked_model="deepseek/deepseek-flash",
    )
    allow_only_lanes(api_app, "docker")
    admitted: list[tuple[str, str | None, object]] = []
    _admit_on(monkeypatch, admitted, {})

    response = await client.post(
        f"/tasks/{task.task_id}/harbor-checks", headers=as_user(key.user_id)
    )

    assert response.status_code == 202, response.text
    # The lane checks the gateway reaches it, as a gateway run's admission does.
    assert [(lane, gateway) for lane, gateway, _ in admitted] == [("docker", "litellm")]
    job = await session.get(JobSubmission, UUID(response.json()["run"]["job_id"]))
    route = await session.get(JobGatewayRoute, job.job_id)
    assert route.funding_route == "byo_api_key"
    assert route.credential_id == key.credential_id
    bound = await session.scalars(
        sa.select(JobCredential).where(JobCredential.job_id == job.job_id)
    )
    assert list(bound) == []
    checks = job.harbor_job_config[CHECKS_CONFIG_KEY]
    assert checks["agent"] == "goose"
    spec = JobSpec(
        job_id=job.job_id,
        harbor_job_config=job.harbor_job_config,
        gateway_runtime=GatewayRuntime(
            key="sk-virtual", base_url="https://gw.test", protocol=route.protocol
        ),
    )
    channel, gateway_model = LocalHarborRunner._gateway_delivery(spec)
    assert channel is not None and gateway_model == route.model
    assert checks["model"] == channel.harbor_model(route.model)


async def test_a_gateway_pick_takes_launch_options_only_where_its_route_does(
    client, api_app, session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Options on a gateway pick are admitted against the key's provider, as a run's
    are, so a DeepSeek route refuses them; before, the channel prefix was asked."""
    from test_jobs_api import _with_deepseek_byok

    task = await _task(session, bundle_storage, tmp_path, users)
    key = await _with_deepseek_byok(api_app, session, tmp_path)
    await _save_pick(
        session,
        key.user_id,
        key.credential_id,
        agent="goose",
        model="deepseek/deepseek-flash",
        picked_model="deepseek/deepseek-flash",
        agent_options={"max_turns": 5},
    )
    allow_only_lanes(api_app, "docker")
    admitted: list[tuple[str, str | None, object]] = []
    _admit_on(monkeypatch, admitted, {})

    response = await client.post(
        f"/tasks/{task.task_id}/harbor-checks", headers=as_user(key.user_id)
    )

    assert response.status_code == 409, response.text
    assert "does not accept launch options" in response.json()["detail"]
    # A refused pick never reaches the lane, whose admission may start an image publish.
    assert admitted == []
    count = await session.scalar(sa.select(sa.func.count()).select_from(HarborCheckRun))
    assert count == 0


async def test_the_checker_pick_saves_only_the_callers_own_key_on_a_cli_harbor_drives(
    client, session, users
) -> None:
    """Settings saves a pick on the caller's own key and a CLI Harbor's checker can
    drive, and reads it back with that CLI list."""
    mine = await _claude(session, users["contributor"], pick=False)
    theirs = await _claude(session, users["reviewer"], pick=False)
    path = "/settings/harbor-checks"
    headers = as_user(users["contributor"])

    empty = await client.get(path, headers=headers)
    saved = await client.put(
        path,
        headers=headers,
        json={**CLAUDE_PICK, "credential_id": str(mine.credential_id)},
    )
    foreign = await client.put(
        path,
        headers=headers,
        json={**CLAUDE_PICK, "credential_id": str(theirs.credential_id)},
    )
    unknown_cli = await client.put(
        path,
        headers=headers,
        json={
            **CLAUDE_PICK,
            "agent": "no-such-cli",
            "credential_id": str(mine.credential_id),
        },
    )
    read = await client.get(path, headers=headers)

    assert empty.status_code == 200 and empty.json()["agent"] is None
    assert "claude-code" in empty.json()["clis"]
    assert saved.status_code == 200, saved.text
    assert foreign.status_code in (403, 404)
    assert unknown_cli.status_code == 409
    body = read.json()
    assert (body["agent"], body["picked_model"], body["credential_id"]) == (
        "claude-code",
        "claude-sonnet-5-5",
        str(mine.credential_id),
    )
    assert body["gateway"] is None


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


async def test_a_draft_press_admits_the_revision_its_presser_saw(
    client, session, users, api_app, monkeypatch
) -> None:
    """The lane admits the locked revision's own bundle, as a draft run does; before,
    no draft press reached the lane's admission at all."""
    draft = await _create_draft(client, users, name="harbor-checks-admitted")
    await _claude(session, users["contributor"])
    allow_only_lanes(api_app, "gcpbatch")
    admitted: list[tuple[str, str | None, object]] = []
    _admit_on(monkeypatch, admitted, {"project_id": "p", "region": "r"})
    revision = draft["current"]["revision_id"]

    response = await client.post(
        f"/drafts/{draft['draft_id']}/harbor-checks",
        headers=as_user(users["contributor"]),
        json={"expected_revision_id": revision},
    )

    assert response.status_code == 202, response.text
    [(lane, gateway, stored)] = admitted
    assert (lane, gateway) == ("gcpbatch", None)
    assert str(stored.draft_revision_id) == revision and stored.task_id is None
    assert stored.digest == draft["current"]["harbor_digest"]
    job = await session.get(JobSubmission, UUID(response.json()["run"]["job_id"]))
    assert job.sandbox_project_id == "p" and job.sandbox_region == "r"
    assert await publish_org(session, job) == stored.org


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
    """A stream may name many unknown ids; they drop in one query, and the viewer's own
    draft needs no per-draft read either. Before, each one ran its own `get_draft`."""
    from ge_api.services import authoring

    draft = await _create_draft(client, users, name="harbor-checks-live-many")
    calls = _count_draft_reads(monkeypatch, authoring)
    viewer = await DatabasePrincipalRepository.read_principal(
        session, users["contributor"]
    )
    assert viewer is not None
    subjects = [f"harbor_checks:{uuid4()}" for _ in range(40)]
    subjects.append(f"harbor_checks:{draft['draft_id']}")

    readable = await readable_subjects(session, viewer, subjects)

    assert readable == {f"harbor_checks:{draft['draft_id']}"}
    assert calls == []


async def test_a_contributors_own_drafts_resolve_in_one_query(
    client, session, users, monkeypatch
) -> None:
    """A contributor's own drafts on one stream resolve in one query; only another
    author's draft takes the per-draft rule. Before, each owned draft ran a read."""
    from ge_api.services import authoring

    own = [
        await _create_draft(client, users, name=f"harbor-checks-own-{n}")
        for n in range(3)
    ]
    made = await client.post(
        "/drafts",
        headers=as_user(users["reviewer"]),
        json={"org": "harbor-checks-others", "name": "not-mine"},
    )
    assert made.status_code == 200, made.text
    other = made.json()
    calls = _count_draft_reads(monkeypatch, authoring)
    viewer = await DatabasePrincipalRepository.read_principal(
        session, users["contributor"]
    )
    assert viewer is not None
    subjects = [f"harbor_checks:{d['draft_id']}" for d in [*own, other]]

    readable = await readable_subjects(session, viewer, subjects)

    assert readable == {f"harbor_checks:{d['draft_id']}" for d in own}
    assert calls == [UUID(other["draft_id"])]


def _count_draft_reads(monkeypatch, authoring) -> list[UUID]:
    """Record each per-draft read rule call the live-subject check makes."""
    real = authoring._draft_row
    calls: list[UUID] = []

    async def counting(session, principal, draft_id, **kwargs):
        """Count the read, then do it."""
        calls.append(draft_id)
        return await real(session, principal, draft_id, **kwargs)

    monkeypatch.setattr(authoring, "_draft_row", counting)
    return calls


async def test_a_persons_own_settings_stay_out_of_shared_caches(client, users) -> None:
    """Settings reads answer with the caller's own data, so they are private; before,
    only `/settings/endpoints` was, so a shared cache could serve it to others."""
    headers = as_user(users["contributor"])
    for path in ("/settings/harbor-checks", "/settings/plugins/mine"):
        response = await client.get(path, headers=headers)
        assert response.status_code == 200, (path, response.text)
        assert response.headers["cache-control"] == "private, no-store", path


async def test_a_submitted_revision_offers_no_press(client, session, users) -> None:
    """A sealed revision reads `can_run: false`, as its press is refused. Before, the
    card offered a live button whose every press answered 409."""
    draft = await _create_draft(client, users, name="harbor-checks-submitted")
    await _claude(session, users["contributor"])
    path = f"/drafts/{draft['draft_id']}/harbor-checks"
    revision = draft["current"]["revision_id"]
    session.add(
        Submission(
            draft_revision_id=UUID(revision),
            contributor_id=users["contributor"],
            state=ReviewState.SUBMITTED,
        )
    )
    await session.commit()
    headers = as_user(users["contributor"])

    card = await client.get(path, headers=headers)
    pressed = await client.post(
        path, headers=headers, json={"expected_revision_id": revision}
    )

    assert card.json()["can_run"] is False
    assert pressed.status_code == 409, pressed.text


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


#: A verifier forwarding the launch's judge, as an AI-judged grader's task.toml does.
JUDGED_VERIFIER = """
[verifier.env]
REWARDKIT_JUDGE = "${REWARDKIT_JUDGE:-}"
REWARDKIT_MODEL = "${REWARDKIT_MODEL:-}"
"""


async def _judged_task(session, bundle_storage, tmp_path, users) -> Task:
    """An ingested task whose verifier forwards the launch's judge."""
    root = write_bundle(tmp_path / "judged")
    (root / "task.toml").write_text((root / "task.toml").read_text() + JUDGED_VERIFIER)
    author = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    return (await ingest_bundle(session, bundle_storage, author, root)).task


async def _job_facts(session, job_id: UUID) -> tuple[dict[str, str], dict]:
    """A job's env selectors and its credentials by role."""
    env = await session.scalars(sa.select(JobEnv).where(JobEnv.job_id == job_id))
    bound = await session.scalars(
        sa.select(JobCredential).where(JobCredential.job_id == job_id)
    )
    return {row.name: row.value for row in env}, {
        CredentialRole(row.role): row.credential_id for row in bound
    }


async def test_a_judged_task_is_judged_by_the_checker_pick(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """A task whose grader calls the launch's judge is judged by the pick that runs
    the checks: its CLI, model and key. Before, a press sent no judge (ge-d02 v10)."""
    task = await _judged_task(session, bundle_storage, tmp_path, users)
    credential = await _claude(session, users["contributor"])
    path = f"/tasks/{task.task_id}/harbor-checks"

    response = await client.post(path, headers=as_user(users["contributor"]))

    assert response.status_code == 202, response.text
    run = response.json()["run"]
    env, bound = await _job_facts(session, UUID(run["job_id"]))
    assert env["REWARDKIT_JUDGE"] == "claude-code"
    assert env["REWARDKIT_MODEL"] == "claude-sonnet-5-5"
    assert bound == {
        CredentialRole.AGENT: credential.credential_id,
        CredentialRole.JUDGE: credential.credential_id,
    }
    assert run["judge_needed"] is True
    assert run["judge"] == "claude-code claude-sonnet-5-5 medium"


async def test_a_task_with_no_ai_judge_gets_none(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """A pytest-graded task is sent no judge and binds no judge key."""
    task = await _task(session, bundle_storage, tmp_path, users)
    credential = await _claude(session, users["contributor"])
    path = f"/tasks/{task.task_id}/harbor-checks"

    response = await client.post(path, headers=as_user(users["contributor"]))

    assert response.status_code == 202, response.text
    run = response.json()["run"]
    env, bound = await _job_facts(session, UUID(run["job_id"]))
    assert "REWARDKIT_JUDGE" not in env
    assert bound == {CredentialRole.AGENT: credential.credential_id}
    assert (run["judge_needed"], run["judge"]) == (False, None)


@pytest.mark.parametrize(
    ("selector", "code"),
    [(None, 202), ("claude-code", 409)],
    ids=["no_selector", "named_selector"],
)
async def test_a_press_takes_a_google_judge_key_only_with_no_judge_selector(
    client, session, users, bundle_storage, tmp_path, selector, code
) -> None:
    """The press reads its env for the judge key's check, so a Google key judges the
    task's own judge and is refused beside a selector the press names."""
    task = await _task(session, bundle_storage, tmp_path, users)
    await _claude(session, users["contributor"])
    google = await client.post(
        "/settings/credentials",
        json={
            "provider": "google",
            "kind": "api_key",
            "label": "gemini",
            "secret": "key-" + "Zq7Wm2p" * 6,
        },
        headers=as_user(users["contributor"]),
    )
    assert google.status_code == 201, google.text
    body: dict = {"judge_credential_id": google.json()["credential_id"]}
    if selector:
        body["env"] = {"REWARDKIT_JUDGE": selector}

    response = await client.post(
        f"/tasks/{task.task_id}/harbor-checks",
        json=body,
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == code, response.text
    if code == 409:
        assert (
            "can judge only when the job names no judge selector"
            in (response.json()["detail"])
        )
    else:
        _, bound = await _job_facts(session, UUID(response.json()["run"]["job_id"]))
        assert bound[CredentialRole.JUDGE] == UUID(google.json()["credential_id"])


def test_a_void_oracle_says_when_its_grader_needed_a_judge_none_could_be() -> None:
    """The Oracle line names the missing judge instead of a bare `void`."""
    from ge_api.services.harbor_checks import UNJUDGED_ORACLE, with_judge_reason

    lines = [LineItem(2, "oracle", "Oracle", False, "void")]

    assert [
        line.result for line in with_judge_reason(lines, needed=True, judge=None)
    ] == [UNJUDGED_ORACLE]
    assert with_judge_reason(lines, needed=True, judge="codex · gpt-6-luna") == lines
    assert with_judge_reason(lines, needed=False, judge=None) == lines


async def _set_switch(client, users, launch: str, **pick) -> dict:
    """An admin saves Harbor checks' switch, with *pick* as the shared one."""
    response = await client.put(
        "/settings/harbor-checks/admin",
        json={"launch": launch, **pick},
        headers=as_user(users["admin"]),
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_off_refuses_every_press_in_the_plugins_words(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """Off stops every press, the author's own pick included, as a plugin's switch
    does."""
    task = await _task(session, bundle_storage, tmp_path, users)
    await _claude(session, users["contributor"])
    path = f"/tasks/{task.task_id}/harbor-checks"
    await _set_switch(client, users, "off")

    card = await client.get(path, headers=as_user(users["contributor"]))
    response = await client.post(path, headers=as_user(users["contributor"]))

    off = "an admin has switched this plugin off"
    assert (card.json()["has_pick"], card.json()["refusal"]) == (False, off)
    assert response.status_code == 409 and response.json()["detail"] == off
    count = await session.scalar(sa.select(sa.func.count()).select_from(HarborCheckRun))
    assert count == 0


async def test_admins_only_runs_an_admins_press_on_the_pick_an_admin_saved(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """Admins only refuses everyone else and runs an admin's press on the saved pick,
    as its credential's owner, the way a plugin's saved pick runs."""
    task = await _task(session, bundle_storage, tmp_path, users)
    await _claude(session, users["contributor"])
    shared = await _claude(session, users["admin"], pick=False)
    saved = await _set_switch(
        client, users, "admins", **CLAUDE_PICK, credential_id=str(shared.credential_id)
    )
    path = f"/tasks/{task.task_id}/harbor-checks"

    refused = await client.post(path, headers=as_user(users["contributor"]))
    own = await client.put(
        "/settings/harbor-checks",
        json={**CLAUDE_PICK, "credential_id": str(shared.credential_id)},
        headers=as_user(users["contributor"]),
    )
    pressed = await client.post(path, headers=as_user(users["admin"]))

    admins = "an admin has limited this plugin to admins"
    assert saved["launch"] == "admins"
    assert saved["credential_id"] == str(shared.credential_id)
    assert refused.status_code == 409 and refused.json()["detail"] == admins
    assert own.status_code == 409 and own.json()["detail"] == admins
    assert pressed.status_code == 202, pressed.text
    job = await session.get(JobSubmission, UUID(pressed.json()["run"]["job_id"]))
    _, bound = await _job_facts(session, job.job_id)
    assert job.submitted_by == users["admin"]
    assert bound == {CredentialRole.AGENT: shared.credential_id}


async def test_harbor_checks_offers_only_clis_that_can_also_judge(
    client, users
) -> None:
    """grok-build has no judge, so it is no longer a Harbor checks CLI."""
    response = await client.get(
        "/settings/harbor-checks", headers=as_user(users["contributor"])
    )

    clis = set(response.json()["clis"])
    assert "grok-build" not in clis
    assert {"claude-code", "codex", "antigravity-cli"} <= clis
    assert response.json()["launch"] == "everyone"


async def test_an_own_checker_pick_on_the_platform_key_is_refused_at_the_save(
    client, users
) -> None:
    """Harbor checks takes the same rule: an own pick names a credential of the
    presser's own, never the platform key's route."""
    from ge_api.services.plugin_runs import NO_OWN_CREDENTIAL

    saved = await client.put(
        "/settings/harbor-checks",
        json={**CLAUDE_PICK, "credential_id": None},
        headers=as_user(users["contributor"]),
    )

    assert saved.status_code == 409 and saved.json()["detail"] == NO_OWN_CREDENTIAL


async def test_admins_only_refuses_a_shared_pick_whose_owner_left(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """The shared pick pays only while its owner is an active account, as a plugin's
    does. Before, a press queued on a departed admin's credential."""
    from ge_api.db.tables import PluginSettings, User

    task = await _task(session, bundle_storage, tmp_path, users)
    session.add(User(user_id="dev-admin-gone", role=Role.ADMIN, is_active=False))
    await session.flush()
    gone = await _claude(session, "dev-admin-gone", pick=False)
    session.add(
        PluginSettings(
            plugin="harbor-checks",
            launch="admins",
            agent="claude-code",
            model=CLAUDE_PICK["model"],
            picked_model=CLAUDE_PICK["picked_model"],
            credential_id=gone.credential_id,
            agent_options={},
            updated_by="dev-admin-gone",
        )
    )
    await session.flush()

    pressed = await client.post(
        f"/tasks/{task.task_id}/harbor-checks", headers=as_user(users["admin"])
    )

    assert pressed.status_code == 409, pressed.text
    assert pressed.json()["detail"].endswith("an admin must replace it")
    count = await session.scalar(sa.select(sa.func.count()).select_from(HarborCheckRun))
    assert count == 0


async def test_a_press_by_someone_who_may_not_run_reads_none_of_the_tasks_files(
    client, session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The 403 comes before any read of the task's files. Before, the press projected
    the task's workspace first, so a failed storage read answered 409 instead."""
    from ge_api.routers import harbor_checks as route
    from ge_api.services.authoring import AuthoringStorageUnavailable

    def unreadable(*_args: object, **_kwargs: object) -> None:
        """Fail like a task bundle missing from storage."""
        raise AuthoringStorageUnavailable("task bundle is unavailable")

    for name in ("read_task_workspace", "read_bundle_text", "stored_task_display"):
        monkeypatch.setattr(route, name, unreadable, raising=False)
    task = await _task(session, bundle_storage, tmp_path, users)

    pressed = await client.post(
        f"/tasks/{task.task_id}/harbor-checks", headers=as_user(users["reviewer"])
    )

    assert pressed.status_code == 403, pressed.text


async def test_leaving_everyone_with_a_partial_pick_makes_it_the_shared_one(
    client, users
) -> None:
    """The admin save picks own or shared as a plugin's does: any pick at all replaces
    the shared one. Before, a pick with no key stayed the admin's own."""
    saved = await _set_switch(client, users, "admins", agent="claude-code")

    assert (saved["launch"], saved["agent"]) == ("admins", "claude-code")


async def test_an_admins_only_press_records_who_pressed_beside_the_paying_owner(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """Another admin's press runs as the shared pick's owner, who pays, and the job's
    checks block names the presser. Before, the presser was recorded nowhere."""
    task = await _task(session, bundle_storage, tmp_path, users)
    shared = await _claude(session, users["admin"], pick=False)
    await _set_switch(
        client, users, "admins", **CLAUDE_PICK, credential_id=str(shared.credential_id)
    )

    pressed = await client.post(
        f"/tasks/{task.task_id}/harbor-checks", headers=as_user(users["dev"])
    )

    assert pressed.status_code == 202, pressed.text
    job = await session.get(JobSubmission, UUID(pressed.json()["run"]["job_id"]))
    assert job.submitted_by == users["admin"]
    assert job.harbor_job_config[CHECKS_CONFIG_KEY]["pressed_by"] == users["dev"]


async def test_a_saved_native_pick_readmits_its_catalog_bound_option() -> None:
    """`_checker_kwargs` re-admits a saved checker pick's catalog-bound option with
    no catalog in hand, so a saved codex level survives the press (Code rule 5)."""
    from ge_api.services.harbor_checks import _checker_kwargs
    from ge_api.services.plugin_runs import PluginPick

    pick = PluginPick(
        "codex", "openai/gpt-5.6-sol", None, {"reasoning_effort": "high"}, None
    )
    kwargs = await _checker_kwargs(None, None, "codex", pick, None)  # type: ignore[arg-type]
    assert kwargs == {"reasoning_effort": "high"}


async def test_save_refuses_an_off_catalog_effort_for_the_picked_model(
    client, session, users
) -> None:
    """A checker pick's catalog-bound level is validated at save: an off-catalog
    value is refused, naming the option and the picked model's allowed levels."""
    from ge_api.testing import seed_cli_listing

    credential = UserCredential(
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="codex-checks",
        secret_ref=f"test:checks-{uuid4()}",
        fingerprint=uuid4().hex,
        hint="test credential",
    )
    session.add(credential)
    await session.flush()
    await seed_cli_listing(
        session,
        credential,
        harness="codex",
        version="0.159.3",
        slugs=[("gpt-5.6-sol", ["low", "medium", "high"])],
    )
    await session.flush()

    pick = {
        "agent": "codex",
        "model": "openai/gpt-5.6-sol",
        "picked_model": "gpt-5.6-sol",
        "credential_id": str(credential.credential_id),
    }
    refused = await client.put(
        "/settings/harbor-checks",
        headers=as_user(users["contributor"]),
        json={**pick, "agent_options": {"reasoning_effort": "ultra"}},
    )
    assert refused.status_code == 409, refused.text
    assert "reasoning_effort" in refused.json()["detail"]
    assert "low, medium, high" in refused.json()["detail"]

    saved = await client.put(
        "/settings/harbor-checks",
        headers=as_user(users["contributor"]),
        json={**pick, "agent_options": {"reasoning_effort": "high"}},
    )
    assert saved.status_code == 200, saved.text


async def test_save_refuses_a_catalog_bound_option_without_a_fresh_list(
    client, session, users
) -> None:
    """A catalog-bound option needs the picked model's fresh list to save, so a pick
    with no list is refused instead of persisting an unvalidated value."""
    credential = UserCredential(
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="codex-checks",
        secret_ref=f"test:checks-{uuid4()}",
        fingerprint=uuid4().hex,
        hint="test credential",
    )
    session.add(credential)
    await session.flush()

    refused = await client.put(
        "/settings/harbor-checks",
        headers=as_user(users["contributor"]),
        json={
            "agent": "codex",
            "model": "openai/gpt-5.6-sol",
            "picked_model": "gpt-5.6-sol",
            "credential_id": str(credential.credential_id),
            "agent_options": {"reasoning_effort": "high"},
        },
    )
    assert refused.status_code == 409, refused.text
    assert "fresh list" in refused.json()["detail"]


async def test_save_refuses_when_launch_options_cannot_be_inspected(
    client, session, users, monkeypatch
) -> None:
    """A pick carrying options whose schema cannot be read is refused at save, so an
    unchecked catalog-bound value never persists to press later."""
    from ge_api.services import harbor_checks as harbor_checks_service

    credential = UserCredential(
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="codex-checks",
        secret_ref=f"test:checks-{uuid4()}",
        fingerprint=uuid4().hex,
        hint="test credential",
    )
    session.add(credential)
    await session.flush()

    def broken(*args, **kwargs):
        """Stand in for launch-option introspection that cannot read the schema."""
        raise ValueError("harbor.agents.factory is not importable")

    monkeypatch.setattr(harbor_checks_service, "user_facing_launch_options", broken)
    refused = await client.put(
        "/settings/harbor-checks",
        headers=as_user(users["contributor"]),
        json={
            "agent": "codex",
            "model": "openai/gpt-5.6-sol",
            "picked_model": "gpt-5.6-sol",
            "credential_id": str(credential.credential_id),
            "agent_options": {"reasoning_effort": "high"},
        },
    )

    assert refused.status_code == 409, refused.text
    assert "launch options are unavailable for codex" in refused.json()["detail"]


async def test_another_admins_press_cannot_bind_the_shared_gateway_key_as_its_judge(
    client, api_app, session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A press naming the owner's gateway key as a codex judge keeps it at the gateway.
    Before, it was bound as the job's judge and handed to the verifier (SEC-1808)."""
    from test_jobs_api import _with_deepseek_byok, _with_gateway_registry

    task = await _task(session, bundle_storage, tmp_path, users)
    key = await _with_deepseek_byok(api_app, session, tmp_path)
    key.user_id = users["admin"]
    await session.flush()
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="codex")
    deepseek = "deepseek/deepseek-flash"
    await _set_switch(
        client,
        users,
        "admins",
        agent="codex",
        model=deepseek,
        picked_model=deepseek,
        credential_id=str(key.credential_id),
    )
    allow_only_lanes(api_app, "docker")
    _admit_on(monkeypatch, [], {})

    pressed = await client.post(
        f"/tasks/{task.task_id}/harbor-checks",
        json={
            "judge_credential_id": str(key.credential_id),
            "env": {"REWARDKIT_JUDGE": "codex"},
        },
        headers=as_user(users["dev"]),
    )

    count = await session.scalar(sa.select(sa.func.count()).select_from(HarborCheckRun))
    assert pressed.status_code == 409, pressed.text
    assert "only the pick's owner may name a judge" in pressed.json()["detail"]
    assert count == 0


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("unshared", id="the-owners-unshared-key"),
        pytest.param("credential-only", id="judge-credential-only"),
        pytest.param({"env": {"REWARDKIT_JUDGE": "codex"}}, id="judge-settings-only"),
    ],
)
async def test_only_the_shared_picks_owner_may_name_a_press_judge(
    client, session, users, bundle_storage, tmp_path, body
) -> None:
    """Another admin's press runs as the owner, so naming its judge (any of the owner's
    keys, or judge settings) is refused while the owner's own press still may."""
    task = await _judged_task(session, bundle_storage, tmp_path, users)
    shared = await _claude(session, users["admin"], pick=False)
    unshared = UserCredential(
        user_id=users["admin"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="never shared",
        secret_ref=f"test:checks-{uuid4()}",
        fingerprint=uuid4().hex,
        hint="test credential",
    )
    session.add(unshared)
    await session.flush()
    await _set_switch(
        client, users, "admins", **CLAUDE_PICK, credential_id=str(shared.credential_id)
    )
    if body == "unshared":
        body = {
            "judge_credential_id": str(unshared.credential_id),
            "env": {"REWARDKIT_JUDGE": "codex"},
        }
    elif body == "credential-only":
        body = {"judge_credential_id": str(unshared.credential_id)}
    path = f"/tasks/{task.task_id}/harbor-checks"

    refused = await client.post(path, json=body, headers=as_user(users["dev"]))
    count = await session.scalar(sa.select(sa.func.count()).select_from(HarborCheckRun))
    owned = await client.post(path, json=body, headers=as_user(users["admin"]))

    assert refused.status_code == 409, refused.text
    assert "only the pick's owner may name a judge" in refused.json()["detail"]
    assert count == 0
    assert owned.status_code == 202, owned.text


async def test_another_admins_judge_is_refused_while_the_owners_run_is_going(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """The refusal does not depend on timing: a non-owner naming a judge while a run
    is going hears 409, not the running job (pre-push review, SEC-1808)."""
    task = await _judged_task(session, bundle_storage, tmp_path, users)
    shared = await _claude(session, users["admin"], pick=False)
    await _set_switch(
        client, users, "admins", **CLAUDE_PICK, credential_id=str(shared.credential_id)
    )
    path = f"/tasks/{task.task_id}/harbor-checks"
    running = await client.post(path, json={}, headers=as_user(users["admin"]))

    refused = await client.post(
        path, json={"env": {"REWARDKIT_JUDGE": "codex"}}, headers=as_user(users["dev"])
    )

    assert running.status_code == 202, running.text
    assert refused.status_code == 409, refused.text
    assert "only the pick's owner may name a judge" in refused.json()["detail"]


async def test_enqueue_refuses_while_inactive_same_subject_loser_is_still_running(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """An inactive stopping duplicate still blocks new admission until terminal."""
    task = await _task(session, bundle_storage, tmp_path, users)
    await _claude(session, users["contributor"])
    await _set_switch(client, users, "everyone")

    now = datetime.now(UTC)
    loser_id, survivor_id = uuid4(), uuid4()
    session.add_all(
        [
            JobSubmission(
                job_id=loser_id,
                kind="validity_gate",
                submitted_by=users["contributor"],
                status=RunStatus.RUNNING,
                cancel_requested_at=now - timedelta(minutes=2),
                environment="gcpbatch",
                harbor_job_config={},
            ),
            JobSubmission(
                job_id=survivor_id,
                kind="validity_gate",
                submitted_by=users["contributor"],
                status=RunStatus.FAILED,
                environment="gcpbatch",
                harbor_job_config={},
            ),
        ]
    )
    await session.flush()
    session.add_all(
        [
            ValidityGateRun(
                job_id=loser_id,
                task_id=task.task_id,
                digest=task.digest,
                rung=None,
                oracle_authorized=True,
            ),
            ValidityGateRun(
                job_id=survivor_id,
                task_id=task.task_id,
                digest=task.digest,
                rung=None,
                oracle_authorized=True,
            ),
        ]
    )
    await session.flush()
    session.add_all(
        [
            HarborCheckRun(
                job_id=loser_id,
                task_id=task.task_id,
                active=False,
                agent="claude-code",
                model="anthropic/claude-sonnet-5-5",
                harbor_version="1",
                created_at=now - timedelta(minutes=2),
            ),
            HarborCheckRun(
                job_id=survivor_id,
                task_id=task.task_id,
                active=False,
                agent="claude-code",
                model="anthropic/claude-sonnet-5-5",
                harbor_version="1",
                passed=False,
                recorded_at=now - timedelta(minutes=1),
                created_at=now - timedelta(minutes=1),
            ),
        ]
    )
    await session.flush()

    path = f"/tasks/{task.task_id}/harbor-checks"
    refused = await client.post(path, json={}, headers=as_user(users["contributor"]))
    assert refused.status_code == 409, refused.text

    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == loser_id)
        .values(status=RunStatus.CANCELLED)
    )
    await session.flush()

    admitted = await client.post(path, json={}, headers=as_user(users["contributor"]))
    assert admitted.status_code == 202, admitted.text
