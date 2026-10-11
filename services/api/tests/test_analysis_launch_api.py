"""In-app analysis: launch the plugin on a target, fill it from the job's upload, and
end it with its key revoked, whichever way the job ends."""

from __future__ import annotations

import tomllib
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_analyses_api import GZIP, OWNER, STRANGER, _custom_run_group, _job, _report
from test_dataset_reads_api import _stored_round, two_publications  # noqa: F401

from ge_api.db.tables import Analysis, JobSandboxImage, JobSubmission, SkillOverlay
from ge_api.db.tables.identity import ApiKey
from ge_api.services.analysis_launch import (
    ANALYSIS_AGENT_TIMEOUT_SEC,
    GE_ANALYZE_KIND,
    KEY_ENV,
    LAUNCH_ENV,
    URL_ENV,
    AnalysisLaunchRefused,
    launch_secrets,
    record_launch_end,
    register_analysis_plugin,
)
from ge_api.testing import allow_only_lanes, as_user
from ge_core.bundle import task_reference_digest
from ge_core.models.credential import CredentialRole
from ge_core.ports.runner import RunStatus

OVERLAY_DIGEST = "sha256:" + "d" * 64
ORIGIN = "https://ge.test"


@pytest.fixture(autouse=True)
def _catalog_admits_the_model(monkeypatch) -> None:  # noqa: ANN001
    """The credential's live catalog is the jobs suites' concern; here it admits all."""

    async def admit(session, **_):  # noqa: ANN001, ANN202
        """The credential's catalog, admitting the model."""
        return {}

    monkeypatch.setattr(
        "ge_api.services.analysis_launch.validate_models_for_selected_credential", admit
    )


def _with_web_origin(api_app, origin: str | None) -> None:  # noqa: ANN001
    """Set the deployment's `GE_WEB_ORIGIN`, as the VM's control-plane env does."""
    services = api_app.state.services
    api_app.state.services = replace(
        services, settings=services.settings.model_copy(update={"web_origin": origin})
    )


async def _plugin(session, agents: list[str] | None = None) -> SkillOverlay:
    """The run-analysis skill folder an operator pushed and registered."""
    overlay = SkillOverlay(
        owner_id="dev-admin",
        manifest_digest=OVERLAY_DIGEST,
        folders=["analyze-runs"],
        file_count=12,
        unpacked_bytes=40_000,
        label="run-analysis 0.3.0",
    )
    session.add(overlay)
    await session.flush()
    await register_analysis_plugin(
        session,
        overlay_id=overlay.overlay_id,
        folder="analyze-runs",
        version="0.3.0",
        agents=agents or ["claude-code"],
    )
    await session.commit()
    return overlay


async def _credential(client) -> str:  # noqa: ANN001
    """An Anthropic API key the owner registered for claude-code."""
    response = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "analysis key",
            "secret": "sk-ant-api03-" + "A9x_Kd3Qw8Ex2m" * 3,
        },
        headers=as_user(OWNER),
    )
    assert response.status_code == 201, response.text
    return response.json()["credential_id"]


async def _launch(client, group_id, credential_id, agent="claude-code"):  # noqa: ANN001
    """POST /analyses/launch for one run group."""
    return await client.post(
        "/analyses/launch",
        json={
            "group_id": str(group_id),
            "agent": agent,
            "model": "claude-sonnet-5-5",
            "credential_id": credential_id,
        },
        headers=as_user(OWNER),
    )


async def _instruction(
    api_app,  # noqa: ANN001
    job: JobSubmission,
    path: str = "instruction.md",
) -> str:
    """One file of the generated task, its instruction by default, read from CAS."""
    from ge_api.services.task_tree import read_manifest, read_manifest_file

    storage = api_app.state.services.storage
    digest = task_reference_digest(job.harbor_job_config["tasks"][0]["path"])
    assert digest is not None
    entries = await read_manifest(storage, digest, subject="task")
    found = await read_manifest_file(storage, entries, path, subject="task")
    return found.content


async def test_launch_options_say_why_nothing_can_run(
    client, api_app, session, users
) -> None:
    """No registered plugin, then no web origin: each is named, and nothing runs."""
    _with_web_origin(api_app, None)
    bare = await client.get("/analyses/launch-options", headers=as_user(OWNER))
    await _plugin(session)
    unset = await client.get("/analyses/launch-options", headers=as_user(OWNER))
    _with_web_origin(api_app, ORIGIN)
    ready = await client.get("/analyses/launch-options", headers=as_user(OWNER))

    assert bare.json()["blocked_reason"] == "no analysis plugin is registered"
    assert unset.json()["blocked_reason"] == "GE_WEB_ORIGIN is not set"
    assert ready.json() == {
        "agents": ["claude-code"],
        "plugin_version": "0.3.0",
        "runnable": True,
        "blocked_reason": None,
    }


async def test_a_launch_queues_a_job_with_the_plugin_skill_and_a_generated_task(
    client, api_app, session, users
) -> None:
    """The job runs the chosen harness with the plugin's stored folder as a skill and
    a CAS task whose instruction fetches this run group; the analysis is queued."""
    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    credential_id = await _credential(client)

    launched = await _launch(client, group_id, credential_id)

    assert launched.status_code == 202, launched.text
    body = launched.json()
    assert (body["status"], body["agent"], body["target_kind"]) == (
        "queued",
        "claude-code",
        "run_group",
    )
    assert body["file_count"] is None and body["producer"] == "run-analysis@0.3.0"
    job = await session.get(JobSubmission, UUID(body["job_id"]), populate_existing=True)
    assert job is not None and job.kind == GE_ANALYZE_KIND
    assert job.credential_for(CredentialRole.AGENT) == UUID(credential_id)
    agent = job.harbor_job_config["agents"][0]
    assert agent["skills"] == [f"cas:{OVERLAY_DIGEST}/analyze-runs"]
    text = await _instruction(api_app, job)
    assert f"ra_fetch.py --group {group_id} --out /app/analysis" in text
    assert "no earlier analysis" in text
    assert "cp /app/analysis/published.json /app/output.txt" in text
    # gitar (PR 817): the scaffold's ten minutes cannot fetch, read and publish a run.
    config = tomllib.loads(await _instruction(api_app, job, "task.toml"))
    assert config["agent"]["timeout_sec"] == ANALYSIS_AGENT_TIMEOUT_SEC


async def test_a_harness_the_plugin_has_not_passed_is_refused(
    client, api_app, session, users
) -> None:
    """Codex is offered once a live run passes: until its row says so, it is refused."""
    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    before = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))

    refused = await _launch(client, group_id, None, agent="codex")

    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "unsupported_route"
    after = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
    assert after == before


async def test_the_jobs_report_fills_its_launch_and_the_next_launch_reads_it(
    client, api_app, session, users, tmp_path: Path
) -> None:
    """The upload naming `launch` fills that row once and only for its owner; the next
    launch of the target asks the agent to grade its suggestions."""
    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    credential_id = await _credential(client)
    first = (await _launch(client, group_id, credential_id)).json()
    upload = f"/analyses?group_id={group_id}&producer=p&launch={first['analysis_id']}"

    stranger = await client.post(
        upload, content=_report(tmp_path / "s"), headers={**as_user(STRANGER), **GZIP}
    )
    filled = await client.post(
        upload, content=_report(tmp_path / "a"), headers={**as_user(OWNER), **GZIP}
    )
    again = await client.post(
        upload, content=_report(tmp_path / "b"), headers={**as_user(OWNER), **GZIP}
    )
    # The target stays held until the first job ends.
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == UUID(first["job_id"]))
        .values(status=RunStatus.SUCCEEDED)
    )
    await session.commit()
    second = (await _launch(client, group_id, credential_id)).json()

    assert stranger.status_code == 404
    assert filled.status_code == 201, filled.text
    assert filled.json()["analysis_id"] == first["analysis_id"]
    assert filled.json()["status"] == "ready" and filled.json()["file_count"] == 3
    assert again.status_code == 409
    job = await session.get(JobSubmission, UUID(second["job_id"]))
    assert job is not None
    text = await _instruction(api_app, job)
    assert f"ra_previous.py --analysis {first['analysis_id']}" in text


async def test_the_job_gets_its_own_key_and_loses_it_when_it_ends(
    client, api_app, session, users
) -> None:
    """Each attempt mints a fresh key and revokes the last; the job's end revokes it
    and fails an analysis never filled. The agent also gets the URL and analysis id."""
    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    launched = (await _launch(client, group_id, await _credential(client))).json()
    job = await session.get(JobSubmission, UUID(launched["job_id"]))
    assert job is not None
    settings = api_app.state.services.settings

    first = await launch_secrets(session, job, settings)
    retried = await launch_secrets(session, job, settings)
    await record_launch_end(session, job.job_id, run_error="agent timed out")
    await session.commit()

    assert first[URL_ENV] == f"{ORIGIN}/api/ge"
    assert first[LAUNCH_ENV] == launched["analysis_id"]
    assert first[KEY_ENV].startswith(settings.identity.api_key_prefix)
    keys = (
        await session.scalars(
            sa.select(ApiKey).where(
                ApiKey.label == f"ge-analyze {launched['analysis_id']}"
            )
        )
    ).all()
    assert len(keys) == 2 and all(key.revoked_at is not None for key in keys)
    assert {key.prefix for key in keys} == {
        secret[KEY_ENV].removeprefix(settings.identity.api_key_prefix).split(".")[0]
        for secret in (first, retried)
    }
    row = await session.get(
        Analysis, UUID(launched["analysis_id"]), populate_existing=True
    )
    assert row is not None
    assert (row.status, row.error, row.key_prefix) == (
        "failed",
        "agent timed out",
        None,
    )


async def test_every_worker_path_that_ends_the_job_revokes_its_key(
    client, api_app, session, users
) -> None:
    """A launch that fails before Harbor starts goes through `fail_unstarted_launch`,
    not the terminal path; its key dies all the same."""
    from ge_worker import store

    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    launched = (await _launch(client, group_id, await _credential(client))).json()
    job = await session.get(JobSubmission, UUID(launched["job_id"]))
    assert job is not None
    await launch_secrets(session, job, api_app.state.services.settings)
    job.attempts = 1

    await store.fail_unstarted_launch(session, job, error="owner suspended")
    await session.commit()

    key = await session.scalar(
        sa.select(ApiKey).where(ApiKey.label == f"ge-analyze {launched['analysis_id']}")
    )
    assert key is not None and key.revoked_at is not None


async def test_an_analysis_whose_job_ended_elsewhere_reads_failed(
    client, api_app, session, users
) -> None:
    """A job cancelled before the worker claimed it never reaches a worker hook; the
    read still says the analysis failed, with the job's error."""
    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    launched = (await _launch(client, group_id, await _credential(client))).json()
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == UUID(launched["job_id"]))
        .values(
            status=RunStatus.CANCELLED,
            last_error="cancelled by its owner",
            finished_at=datetime.now(UTC),
        )
    )
    await session.commit()

    read = await client.get(
        f"/analyses/{launched['analysis_id']}", headers=as_user(OWNER)
    )

    assert read.status_code == 200, read.text
    assert (read.json()["status"], read.json()["error"]) == (
        "failed",
        "cancelled by its owner",
    )
    assert read.json()["files"] == []


async def test_a_second_click_returns_the_running_launch(
    client, api_app, session, users
) -> None:
    """Review (ge-analyze launch): while one launch of a target is queued, another
    click returns it instead of queueing a second job, machine and key."""
    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    credential_id = await _credential(client)

    first = (await _launch(client, group_id, credential_id)).json()
    second = await _launch(client, group_id, credential_id)

    assert second.status_code == 202, second.text
    assert second.json()["analysis_id"] == first["analysis_id"]
    jobs = await session.scalar(
        sa.select(sa.func.count())
        .select_from(JobSubmission)
        .where(JobSubmission.kind == GE_ANALYZE_KIND)
    )
    assert jobs == 1


async def test_a_job_that_published_ends_ready_with_its_key_revoked(
    client, api_app, session, users, tmp_path: Path
) -> None:
    """Review (ge-analyze launch): the end of a job whose report landed revokes its
    key and leaves the analysis ready, with no error."""
    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    launched = (await _launch(client, group_id, await _credential(client))).json()
    job = await session.get(JobSubmission, UUID(launched["job_id"]))
    assert job is not None
    await launch_secrets(session, job, api_app.state.services.settings)
    await session.commit()
    filled = await client.post(
        f"/analyses?group_id={group_id}&producer=p&launch={launched['analysis_id']}",
        content=_report(tmp_path / "r"),
        headers={**as_user(OWNER), **GZIP},
    )
    assert filled.status_code == 201, filled.text

    await record_launch_end(session, UUID(launched["job_id"]), run_error=None)
    await session.commit()

    row = await session.get(
        Analysis, UUID(launched["analysis_id"]), populate_existing=True
    )
    assert row is not None
    assert (row.status, row.error, row.key_prefix) == ("ready", None, None)
    key = await session.scalar(
        sa.select(ApiKey).where(ApiKey.label == f"ge-analyze {launched['analysis_id']}")
    )
    assert key is not None and key.revoked_at is not None


async def test_a_launch_names_finished_runs_only(
    client, api_app, session, users
) -> None:
    """A run still queued has nothing to analyze: launching on it is the target's 404,
    as an upload naming it is."""
    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    queued = JobSubmission(harbor_job_config={}, submitted_by=OWNER)
    session.add(queued)
    await session.commit()

    refused = await client.post(
        "/analyses/launch",
        json={"job_ids": [str(queued.job_id)], "agent": "claude-code", "model": "m"},
        headers=as_user(OWNER),
    )

    assert refused.status_code == 404, refused.text


async def test_a_hosted_deployment_launches_on_its_allowed_lane(
    client, api_app, session, users, monkeypatch
) -> None:
    """Codex (PR 817): the hosted VM allows only gcpbatch and leaves the default lane
    at docker, so a launch takes the allowed lane instead of being refused."""
    from ge_api.services import analysis_launch

    async def sandbox(selection, **_):  # noqa: ANN001, ANN202
        """The configured Batch lane's admission, which this test app lacks."""
        return selection.provider, {"project_id": "ge-test", "region": "us-central1"}

    monkeypatch.setattr(analysis_launch, "resolve_sandbox", sandbox)
    _with_web_origin(api_app, ORIGIN)
    allow_only_lanes(api_app, "gcpbatch")
    await _plugin(session)
    group_id = (await _custom_run_group(session, OWNER)).group_id

    options = await client.get("/analyses/launch-options", headers=as_user(OWNER))
    launched = await _launch(client, group_id, await _credential(client))

    assert options.json()["runnable"] is True, options.text
    assert launched.status_code == 202, launched.text
    job = await session.get(JobSubmission, UUID(launched.json()["job_id"]))
    assert job is not None and job.environment == "gcpbatch"


async def test_an_ended_launch_cannot_be_filled(
    client, api_app, session, users, tmp_path: Path
) -> None:
    """Codex (PR 817): a launch whose job was cancelled reads as failed, so an upload
    naming it is refused instead of turning it ready."""
    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    launched = (await _launch(client, group_id, await _credential(client))).json()
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == UUID(launched["job_id"]))
        .values(status=RunStatus.CANCELLED)
    )
    await session.commit()

    filled = await client.post(
        f"/analyses?group_id={group_id}&producer=p&launch={launched['analysis_id']}",
        content=_report(tmp_path / "r"),
        headers={**as_user(OWNER), **GZIP},
    )

    assert filled.status_code == 409, filled.text


async def test_a_model_the_credential_cannot_run_is_refused_before_a_job(
    client, api_app, session, users, monkeypatch
) -> None:
    """Codex (PR 817): the model is checked against the credential's catalog, as an
    ordinary job's is, so a bad one is refused before a lane machine starts."""
    from ge_api.services import analysis_launch
    from ge_api.services.jobs import JobSubmissionRefused

    async def catalog(session, *, models, selected, **_):  # noqa: ANN001, ANN202
        """The credential's catalog, standing in for its live list."""
        if models != ["claude-sonnet-5-5"]:
            raise JobSubmissionRefused(f"models not allowed: {', '.join(models)}")
        return {}

    monkeypatch.setattr(
        analysis_launch,
        "validate_models_for_selected_credential",
        catalog,
        raising=False,
    )
    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    credential_id = await _credential(client)

    refused = await client.post(
        "/analyses/launch",
        json={
            "group_id": str(group_id),
            "agent": "claude-code",
            "model": "claude-no-such-model",
            "credential_id": credential_id,
        },
        headers=as_user(OWNER),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "model_unknown"
    assert "claude-no-such-model" in refused.json()["detail"]["message"]
    assert (await _launch(client, group_id, credential_id)).status_code == 202


async def test_a_run_group_with_runs_in_flight_is_not_launched(
    client, api_app, session, users
) -> None:
    """Codex (PR 817): a group's runs must all have ended, as a jobs target's must, so
    the analysis never publishes a partial cohort as the group's."""
    from run_groups_api_support import _benchmark, _request

    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key=f"key-{uuid4()}"),
        headers=as_user(OWNER),
    )
    assert created.status_code == 202, created.text

    refused = await _launch(
        client, UUID(created.json()["group_id"]), await _credential(client)
    )

    assert refused.status_code == 409, refused.text
    assert "still running" in refused.text


async def test_a_jobs_launch_grades_only_an_analysis_of_the_same_jobs(
    client, api_app, session, users, tmp_path: Path
) -> None:
    """Codex (PR 817): an analysis of A+C names A but read other runs, so a launch on
    A+B starts fresh instead of grading A+C's suggestions."""
    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    a, b, c = [(await _job(session, OWNER)).job_id for _ in range(3)]
    other = await client.post(
        f"/analyses?job_id={a}&job_id={c}&producer=p",
        content=_report(tmp_path / "ac"),
        headers={**as_user(OWNER), **GZIP},
    )
    assert other.status_code == 201, other.text

    launched = await client.post(
        "/analyses/launch",
        json={
            "job_ids": [str(a), str(b)],
            "agent": "claude-code",
            "model": "claude-sonnet-5-5",
            "credential_id": await _credential(client),
        },
        headers=as_user(OWNER),
    )

    assert launched.status_code == 202, launched.text
    job = await session.get(JobSubmission, UUID(launched.json()["job_id"]))
    assert job is not None
    text = await _instruction(api_app, job)
    assert other.json()["analysis_id"] not in text
    assert "no earlier analysis" in text


async def test_the_minted_key_signs_in_as_the_launcher_until_the_job_ends(
    client, api_app, session, users
) -> None:
    """CI review (PR 817): the agent's key passes the real key check as its launcher
    while the job runs, which the upload needs, and stops passing once the job ends."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.services.api_keys import ApiKeyRepository
    from ge_api.services.identity import DatabasePrincipalRepository

    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    launched = (await _launch(client, group_id, await _credential(client))).json()
    job_id = UUID(launched["job_id"])
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    secrets = await launch_secrets(session, job, api_app.state.services.settings)
    await session.commit()
    sessions = async_sessionmaker(session.bind, expire_on_commit=False)
    keys = ApiKeyRepository(sessions, DatabasePrincipalRepository(sessions))

    running = await keys.authenticate(secrets[KEY_ENV])
    await record_launch_end(session, job_id, run_error=None)
    await session.commit()
    ended = await keys.authenticate(secrets[KEY_ENV])

    assert running is not None and running.user_id == OWNER
    assert ended is None


async def test_a_launch_carries_the_lane_sandbox_its_task_resolves_to(
    client, api_app, session, users, monkeypatch
) -> None:
    """Devin (PR 817): the scaffold task goes through the lane's sandbox resolution, as
    an ordinary job does, so a Batch VM gets the image mapping its agent runs on."""
    from ge_api.services import analysis_launch

    resolved = {
        "project_id": "ge-test",
        "region": "us-central1",
        "images": {
            "python:3.12-slim": "us-docker.pkg.dev/ge-test/base/python:3.12-slim"
        },
    }

    async def sandbox(selection, *, task, **_):  # noqa: ANN001, ANN202
        """The gcpbatch lane's admission for the stored scaffold."""
        assert selection.provider == "gcpbatch" and task.archive_digest
        return "gcpbatch", resolved

    monkeypatch.setattr(analysis_launch, "resolve_sandbox", sandbox)
    _with_web_origin(api_app, ORIGIN)
    allow_only_lanes(api_app, "gcpbatch")
    await _plugin(session)
    group_id = (await _custom_run_group(session, OWNER)).group_id

    launched = await _launch(client, group_id, await _credential(client))

    assert launched.status_code == 202, launched.text
    job_id = UUID(launched.json()["job_id"])
    project = await session.scalar(
        sa.select(JobSubmission.sandbox_project_id).where(
            JobSubmission.job_id == job_id
        )
    )
    images = (
        await session.execute(
            sa.select(
                JobSandboxImage.reference, JobSandboxImage.registry_reference
            ).where(JobSandboxImage.job_id == job_id)
        )
    ).all()
    assert project == "ge-test"
    assert dict(images) == resolved["images"]


async def test_a_filled_launch_still_holds_its_target_until_its_job_ends(
    client, api_app, session, users, tmp_path: Path
) -> None:
    """Codex security review (PR 817): publishing early does not free the target, so a
    fill-then-launch loop cannot queue a second machine while the first job runs."""
    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    credential_id = await _credential(client)
    launched = (await _launch(client, group_id, credential_id)).json()
    job = await session.get(JobSubmission, UUID(launched["job_id"]))
    assert job is not None
    await launch_secrets(session, job, api_app.state.services.settings)
    await session.commit()
    filled = await client.post(
        f"/analyses?group_id={group_id}&producer=p&launch={launched['analysis_id']}",
        content=_report(tmp_path / "r"),
        headers={**as_user(OWNER), **GZIP},
    )
    assert filled.status_code == 201, filled.text

    again = await _launch(client, group_id, credential_id)

    assert again.status_code == 202, again.text
    assert again.json()["job_id"] == launched["job_id"]


async def test_a_launch_without_its_plugin_or_web_origin_creates_nothing(
    client, api_app, session, users
) -> None:
    """CI review (PR 817): the POST refuses as launch-options does, before any row."""
    group_id = (await _custom_run_group(session, OWNER)).group_id
    credential_id = await _credential(client)
    _with_web_origin(api_app, ORIGIN)
    no_plugin = await _launch(client, group_id, credential_id)
    await _plugin(session)
    _with_web_origin(api_app, None)
    no_origin = await _launch(client, group_id, credential_id)

    assert (no_plugin.status_code, no_origin.status_code) == (409, 409)
    assert no_plugin.json()["detail"]["code"] == "not_configured"
    assert no_origin.json()["detail"]["code"] == "not_configured"
    count = sa.select(sa.func.count()).select_from(Analysis)
    assert await session.scalar(count) == 0
    jobs = sa.select(sa.func.count()).select_from(JobSubmission)
    assert await session.scalar(jobs.where(JobSubmission.kind == GE_ANALYZE_KIND)) == 0


async def _launch_round(client, round_id, credential_id, user=OWNER):  # noqa: ANN001
    """POST /analyses/launch for one completed round as *user*."""
    return await client.post(
        "/analyses/launch",
        json={
            "round_id": str(round_id),
            "agent": "claude-code",
            "model": "claude-sonnet-5-5",
            "credential_id": credential_id,
        },
        headers=as_user(user),
    )


async def test_a_contributor_launches_a_round_and_its_task_fetches_that_round(
    client,
    api_app,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """CI review (PR 817): a round launch queues a round analysis whose generated task
    fetches that round."""
    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    stored = await _stored_round(session, two_publications["alpha"])

    launched = await _launch_round(client, stored.round_id, await _credential(client))

    assert launched.status_code == 202, launched.text
    assert launched.json()["target_kind"] == "round"
    job = await session.get(JobSubmission, UUID(launched.json()["job_id"]))
    assert job is not None
    assert f"--round {stored.round_id}" in await _instruction(api_app, job)


async def test_a_round_launch_needs_the_contributor_role_and_creates_nothing(
    client,
    api_app,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """CI review (PR 817): a lab user's round launch is refused before any row, since
    the report would land on the shared leaderboard."""
    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    stored = await _stored_round(session, two_publications["alpha"])

    refused = await _launch_round(
        client, stored.round_id, await _credential(client), user="dev-lab"
    )

    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"]["code"] == "forbidden"
    assert await session.scalar(sa.select(sa.func.count()).select_from(Analysis)) == 0


@pytest.mark.parametrize("path", ["fail_pending", "exhausted_nack"])
async def test_a_terminal_failure_before_publishing_revokes_the_key_and_fails_the_row(
    client, api_app, session, users, path: str
) -> None:
    """CI review (PR 817): the admission failure and the last retry are terminal paths
    too; each revokes the job's key and fails the analysis it never filled."""
    from ge_worker import store

    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    launched = (await _launch(client, group_id, await _credential(client))).json()
    job = await session.get(JobSubmission, UUID(launched["job_id"]))
    assert job is not None
    await launch_secrets(session, job, api_app.state.services.settings)

    if path == "fail_pending":
        await store.fail_pending(
            session,
            job,
            error="lane refused",
            failure_reason="lane_refused",
            failure_retryable=False,
        )
    else:
        job.attempts = job.max_attempts
        await store.nack(session, job, error="runner lost")
    await session.commit()

    key = await session.scalar(
        sa.select(ApiKey).where(ApiKey.label == f"ge-analyze {launched['analysis_id']}")
    )
    assert key is not None and key.revoked_at is not None
    row = await session.get(
        Analysis, UUID(launched["analysis_id"]), populate_existing=True
    )
    assert row is not None and row.status == "failed"


async def test_a_run_group_waiting_on_automatic_retries_is_not_launched(
    client, api_app, session, users
) -> None:
    """Codex (PR 819): a failed run the scheduler will still retry is not final, so the
    group is not analyzed until that decision lands."""
    from run_groups_api_support import _benchmark, _request

    from ge_api.db.tables import RunGroupAttemptCurrentExecution, RunGroupAttemptSlot
    from ge_api.services.run_group_retries import _RETAINED_SYSTEM_FAILURES

    _with_web_origin(api_app, ORIGIN)
    await _plugin(session)
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key=f"key-{uuid4()}"),
        headers=as_user(OWNER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    reason, stage = next(iter(_RETAINED_SYSTEM_FAILURES))
    current = sa.select(RunGroupAttemptCurrentExecution.job_id).where(
        RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
        RunGroupAttemptSlot.group_id == group_id,
    )
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id.in_(current))
        .values(
            status=RunStatus.FAILED,
            failure_reason=reason,
            failure_stage=stage,
            failure_retryable=True,
        )
    )
    await session.commit()

    refused = await _launch(client, group_id, await _credential(client))

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "target_unfinished"


async def test_the_cli_registers_the_plugin_and_refuses_a_missing_folder(
    session, users, monkeypatch, capsys
) -> None:
    """CI review (PR 817): `analysis-plugin set` is how a deployment turns launches
    on; it writes the row, and a folder the overlay lacks exits 2 and writes none."""
    from contextlib import asynccontextmanager

    from ge_api import cli as api_cli
    from ge_api.db.tables import AnalysisPlugin

    overlay = SkillOverlay(
        owner_id="dev-admin",
        manifest_digest=OVERLAY_DIGEST,
        folders=["analyze-runs"],
        file_count=12,
        unpacked_bytes=40_000,
    )
    session.add(overlay)
    await session.commit()

    @asynccontextmanager
    async def scope():  # noqa: ANN202
        """The test's own session, committed as the CLI's scope commits."""
        yield session
        await session.commit()

    monkeypatch.setattr(api_cli, "session_scope", scope)
    base = ["analysis-plugin", "set", "--overlay-id", str(overlay.overlay_id)]

    refused = await api_cli._run_analysis_plugin_set(
        api_cli.build_parser().parse_args(
            [*base, "--folder", "missing", "--version", "0.3.0", "--agent", "codex"]
        )
    )
    assert refused == 2
    assert await session.get(AnalysisPlugin, "run-analysis") is None

    done = await api_cli._run_analysis_plugin_set(
        api_cli.build_parser().parse_args(
            [*base, "--version", "0.3.0", "--agent", "claude-code", "--agent", "codex"]
        )
    )
    assert done == 0
    row = await session.get(AnalysisPlugin, "run-analysis", populate_existing=True)
    assert row is not None
    assert (row.folder, row.version, row.agents) == (
        "analyze-runs",
        "0.3.0",
        ["claude-code", "codex"],
    )
    assert "run-analysis: analyze-runs@0.3.0" in capsys.readouterr().out


async def test_a_plugin_version_too_long_for_its_producer_is_refused(
    session, users
) -> None:
    """Codex (PR 817): every launch writes `run-analysis@<version>` into a 200-char
    column, so a version that cannot fit is refused at registration, not per launch."""
    overlay = SkillOverlay(
        owner_id="dev-admin",
        manifest_digest=OVERLAY_DIGEST,
        folders=["analyze-runs"],
        file_count=12,
        unpacked_bytes=40_000,
    )
    session.add(overlay)
    await session.flush()

    with pytest.raises(AnalysisLaunchRefused, match="version"):
        await register_analysis_plugin(
            session,
            overlay_id=overlay.overlay_id,
            folder="analyze-runs",
            version="9" * 200,
            agents=["claude-code"],
        )
