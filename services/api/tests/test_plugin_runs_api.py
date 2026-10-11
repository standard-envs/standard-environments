"""In-app plugin runs: an admin sets who may launch a plugin and how it runs, and a
launch queues an analysis and a `plugin_run` job on those settings."""

from __future__ import annotations

import tomllib
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_analyses_api import OWNER, STRANGER, _custom_run_group, _job
from test_dataset_reads_api import two_publications  # noqa: F401  (fixture)

from ge_api.db.tables import Analysis, JobSubmission
from ge_api.services import jobs as jobs_service
from ge_api.services import plugin_runs
from ge_api.services.plugin_runs import PLUGIN_RUN_KIND
from ge_api.testing import as_user
from ge_core.bundle import task_reference_digest
from ge_core.models.credential import CredentialRole
from ge_core.ports.runner import RunStatus
from ge_core.run_plugins import PLUGIN_RUN_CONFIG_KEY

#: The real catalog check, kept before the autouse fixture stands it in.
REAL_MODEL_CHECK = jobs_service.validate_models_for_selected_credential
ADMIN = "dev-admin"
LAB = "dev-lab"
SANDBOX = {"project_id": "ge-test", "region": "us-central1"}


@pytest.fixture(autouse=True)
def _gcpbatch_admits_the_task(monkeypatch) -> None:  # noqa: ANN001
    """The lane's image admission and the credential's live catalog are the jobs
    suites' concern; here both admit, and record which lane was asked."""

    async def sandbox(selection, *, task, **_):  # noqa: ANN001, ANN202
        """The gcpbatch lane's admission for the stored task."""
        assert selection.provider == "gcpbatch" and task.archive_digest
        return "gcpbatch", SANDBOX

    async def admit(session, **_):  # noqa: ANN001, ANN202
        """The credential's catalog, admitting the model."""
        return {}

    monkeypatch.setattr(plugin_runs, "resolve_sandbox", sandbox)
    monkeypatch.setattr(jobs_service, "validate_models_for_selected_credential", admit)


async def _credential(client, user: str = ADMIN) -> str:  # noqa: ANN001
    """An Anthropic API key *user* saved."""
    response = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "analysis key",
            "secret": "sk-ant-api03-" + "A9x_Kd3Qw8Ex2m" * 3,
        },
        headers=as_user(user),
    )
    assert response.status_code == 201, response.text
    return response.json()["credential_id"]


async def _set_up(client, launch: str = "everyone") -> str:  # noqa: ANN001
    """The admin's settings for run-analysis on their own credential."""
    credential_id = await _credential(client)
    saved = await client.put(
        "/settings/plugins/run-analysis",
        json={
            "launch": launch,
            "agent": "claude-code",
            "model": "claude-sonnet-5-5",
            "credential_id": credential_id,
        },
        headers=as_user(ADMIN),
    )
    assert saved.status_code == 200, saved.text
    return credential_id


async def _launch(client, user: str = OWNER, **target):  # noqa: ANN001, ANN003
    """POST /analyses/launch for one target."""
    body = {key: str(value) for key, value in target.items()}
    if "job_ids" in target:
        body["job_ids"] = [str(job_id) for job_id in target["job_ids"]]
    return await client.post("/analyses/launch", json=body, headers=as_user(user))


async def _task_file(api_app, job: JobSubmission, path: str) -> str:  # noqa: ANN001
    """One file of the run's generated task, read from CAS."""
    from ge_api.services.task_tree import read_manifest, read_manifest_file

    storage = api_app.state.services.storage
    digest = task_reference_digest(job.harbor_job_config["tasks"][0]["path"])
    assert digest is not None
    entries = await read_manifest(storage, digest, subject="task")
    return (await read_manifest_file(storage, entries, path, subject="task")).content


async def _options(client, user: str = OWNER) -> str | None:  # noqa: ANN001
    """The launch refusal the caller sees, or None."""
    response = await client.get("/analyses/launch-options", headers=as_user(user))
    assert response.status_code == 200, response.text
    return response.json()["refusal"]


async def test_launch_options_follow_the_admins_switch(client, session, users) -> None:
    """Unset reads not set up; then everyone may launch, admins only, or nobody."""
    unset = await _options(client)
    credential_id = await _set_up(client)
    everyone = await _options(client)
    states = {}
    for launch in ("admins", "off"):
        await client.put(
            "/settings/plugins/run-analysis",
            json={
                "launch": launch,
                "agent": "claude-code",
                "model": "claude-sonnet-5-5",
                "credential_id": credential_id,
            },
            headers=as_user(ADMIN),
        )
        states[launch] = (await _options(client), await _options(client, ADMIN))

    assert unset == "not_set_up"
    assert everyone is None
    assert states["admins"] == ("admins_only", None)
    assert states["off"] == ("off", "off")


async def test_a_launch_queues_a_run_on_the_admins_settings(
    client, api_app, session, users
) -> None:
    """The analysis is the launcher's; the job is a plugin run submitted as the
    credential's owner, on gcpbatch, whose task names the run group to read."""
    credential_id = await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id

    launched = await _launch(client, group_id=group_id)

    assert launched.status_code == 201, launched.text
    body = launched.json()
    assert (body["status"], body["agent"], body["model"]) == (
        "queued",
        "claude-code",
        "claude-sonnet-5-5",
    )
    assert body["file_count"] is None and body["producer"] == "run-analysis@0.3.0"
    job = await session.get(JobSubmission, UUID(body["run_job_id"]))
    assert job is not None
    assert (job.kind, job.environment, job.submitted_by) == (
        PLUGIN_RUN_KIND,
        "gcpbatch",
        ADMIN,
    )
    assert job.credential_for(CredentialRole.AGENT) == UUID(credential_id)
    assert job.harbor_job_config[PLUGIN_RUN_CONFIG_KEY] == {
        "plugin": "run-analysis",
        "version": "0.3.0",
    }
    row = await session.get(Analysis, UUID(body["analysis_id"]))
    assert row is not None and row.submitted_by == OWNER
    text = await _task_file(api_app, job, "instruction.md")
    assert f"ra_fetch.py --group {group_id} --recorded" in text
    assert "--model claude-sonnet-5-5" in text
    config = tomllib.loads(await _task_file(api_app, job, "task.toml"))
    assert config["agent"]["timeout_sec"] == 21600
    assert {"source": "/app/analysis", "exclude": ["raw"]} in config["artifacts"]


async def test_a_launch_cannot_choose_its_agent_or_model(
    client, session, users
) -> None:
    """R5: the agent and model are the admin's; a body naming them is refused."""
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id

    response = await client.post(
        "/analyses/launch",
        json={"group_id": str(group_id), "agent": "codex", "model": "gpt-6"},
        headers=as_user(OWNER),
    )

    assert response.status_code == 422


async def test_runs_still_in_flight_do_not_hold_a_launch_back(
    client, session, users
) -> None:
    """R4: a target with a run still going is analyzed over what it has."""
    await _set_up(client)
    done, running = await _job(session, OWNER), await _job(session, OWNER)
    running.status = RunStatus.RUNNING
    await session.flush()

    launched = await _launch(client, job_ids=[done.job_id, running.job_id])

    assert launched.status_code == 201, launched.text
    assert set(launched.json()["job_ids"]) == {str(done.job_id), str(running.job_id)}


async def test_a_second_click_returns_the_running_launch(
    client, session, users
) -> None:
    """R10: the same target while its run is pending returns the first analysis."""
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id

    first = await _launch(client, group_id=group_id)
    second = await _launch(client, group_id=group_id)

    assert first.json()["analysis_id"] == second.json()["analysis_id"]
    count = await session.scalar(
        sa.select(sa.func.count()).where(JobSubmission.kind == PLUGIN_RUN_KIND)
    )
    assert count == 1


async def test_refused_launches_create_nothing(client, session, users) -> None:
    """Not set up, switched off, admins only, or a lab user on a round's leaderboard:
    each refusal names its code and creates no job."""
    group_id = (await _custom_run_group(session, OWNER)).group_id
    unset = await _launch(client, group_id=group_id)
    await _set_up(client, launch="admins")
    admins_only = await _launch(client, group_id=group_id)

    jobs = await session.scalar(
        sa.select(sa.func.count()).where(JobSubmission.kind == PLUGIN_RUN_KIND)
    )
    assert (unset.status_code, unset.json()["detail"]["code"]) == (409, "not_set_up")
    assert (admins_only.status_code, admins_only.json()["detail"]["code"]) == (
        403,
        "admins_only",
    )
    assert jobs == 0


async def test_only_admins_save_settings_and_only_on_their_own_credential(
    client, session, users
) -> None:
    """A contributor cannot save; an admin naming another user's credential is told
    to pick one of their own."""
    theirs = await _credential(client, OWNER)
    body = {"agent": "claude-code", "model": "claude-sonnet-5-5"}

    contributor = await client.put(
        "/settings/plugins/run-analysis", json=body, headers=as_user(OWNER)
    )
    borrowed = await client.put(
        "/settings/plugins/run-analysis",
        json={**body, "credential_id": theirs},
        headers=as_user(ADMIN),
    )
    listed = await client.get("/settings/plugins", headers=as_user(ADMIN))

    assert contributor.status_code == 403
    assert borrowed.status_code == 422
    assert [p["plugin"] for p in listed.json()] == ["run-analysis"]
    assert listed.json()[0]["launch"] == "everyone"


async def test_the_launcher_cancels_the_run_and_a_stranger_cannot(
    client, session, users
) -> None:
    """R12: Cancel asks the worker to stop the run; another user sees no analysis."""
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    analysis_id = (await _launch(client, group_id=group_id)).json()["analysis_id"]

    stranger = await client.post(
        f"/analyses/{analysis_id}/cancel", headers=as_user(STRANGER)
    )
    cancelled = await client.post(
        f"/analyses/{analysis_id}/cancel", headers=as_user(OWNER)
    )

    row = await session.get(Analysis, UUID(analysis_id))
    assert row is not None and row.job_id is not None
    job = await session.get(JobSubmission, row.job_id, populate_existing=True)
    assert stranger.status_code == 404
    assert cancelled.status_code == 202, cancelled.text
    assert job is not None and job.cancel_requested_at is not None


async def test_a_launch_reads_every_job_it_names(client, session, users) -> None:
    """No job cap on a launch: past the upload's 200, every chosen run is read."""
    await _set_up(client)
    jobs = [await _job(session, OWNER) for _ in range(201)]

    launched = await _launch(client, job_ids=[job.job_id for job in jobs])

    assert launched.status_code == 201, launched.text
    assert len(launched.json()["job_ids"]) == 201


async def test_a_revoked_credential_or_an_owner_over_their_ceiling_is_refused(
    client, api_app, session, users
) -> None:
    """The checks every run passes before a machine starts: a usable credential, and
    its owner's spend ceiling, which the admin pays against here."""
    from dataclasses import replace
    from datetime import UTC, datetime

    from ge_api.db.tables import UserCredential
    from ge_core.ports.meter import CeilingDecision

    credential_id = await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id

    class _OverCeiling:
        """A meter that refuses every pre-flight check."""

        def __getattr__(self, name):  # noqa: ANN001, ANN204
            """Everything else the meter does is the real one's."""
            return getattr(real, name)

        async def check_ceiling(self, *, user_id, estimated_usd):  # noqa: ANN001, ANN201
            """Over budget."""
            return CeilingDecision(
                allowed=False,
                estimated_usd=estimated_usd,
                remaining_usd=12.5,
                reason="estimated $0.00 exceeds the remaining balance of $12.50",
            )

    services = api_app.state.services
    real = services.meter
    api_app.state.services = replace(services, meter=_OverCeiling())
    over = await _launch(client, group_id=group_id)
    api_app.state.services = services
    row = await session.get(UserCredential, UUID(credential_id))
    assert row is not None
    row.revoked_at = datetime.now(UTC)
    await session.flush()
    revoked = await _launch(client, group_id=group_id)

    assert (over.status_code, over.json()["detail"]["code"]) == (409, "spend_ceiling")
    assert "$" not in over.json()["detail"]["message"]
    assert (revoked.status_code, revoked.json()["detail"]["code"]) == (
        409,
        "credential_unusable",
    )
    jobs = await session.scalar(
        sa.select(sa.func.count()).where(JobSubmission.kind == PLUGIN_RUN_KIND)
    )
    assert jobs == 0


async def test_analyze_after_cancel_starts_a_new_run(client, session, users) -> None:
    """A cancelled run is ending, so a click while its machine shuts down launches a
    fresh analysis instead of returning the one being cancelled."""
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    first = (await _launch(client, group_id=group_id)).json()["analysis_id"]
    cancelled = await client.post(f"/analyses/{first}/cancel", headers=as_user(OWNER))

    again = await _launch(client, group_id=group_id)

    assert cancelled.status_code == 202, cancelled.text
    assert again.status_code == 201, again.text
    assert again.json()["analysis_id"] != first


async def test_only_the_launcher_or_an_admin_cancels(client, session, users) -> None:
    """A reader who did not launch the run is refused and nothing is cancelled; an
    admin may stop anyone's run."""
    from ge_core.ports.identity import Principal, Role

    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    analysis_id = (await _launch(client, group_id=group_id)).json()["analysis_id"]
    row = await session.get(Analysis, UUID(analysis_id))
    assert row is not None and row.job_id is not None

    with pytest.raises(plugin_runs.PluginRunRefused) as refused:
        await plugin_runs.cancel_plugin_run(
            session, row, Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
        )
    untouched = await session.get(JobSubmission, row.job_id, populate_existing=True)
    assert refused.value.code == "forbidden"
    assert untouched is not None and untouched.cancel_requested_at is None
    admin = await client.post(f"/analyses/{analysis_id}/cancel", headers=as_user(ADMIN))

    assert admin.status_code == 202, admin.text


async def test_a_second_plugin_launches_beside_a_running_one(
    client, api_app, session, users, tmp_path
) -> None:
    """De-dup is per plugin: a second plugin on a target the first is still running
    starts its own analysis instead of returning the first one's."""
    import shutil
    from dataclasses import replace

    shipped = api_app.state.services.settings.plugins_root / "run-analysis"
    for name in ("run-analysis", "second-analysis"):
        folder = shutil.copytree(
            shipped, tmp_path / name, ignore=shutil.ignore_patterns("__pycache__")
        )
        manifest = folder / "plugin.toml"
        manifest.write_text(
            manifest.read_text().replace('name = "run-analysis"', f'name = "{name}"', 1)
        )
    services = api_app.state.services
    api_app.state.services = replace(
        services,
        settings=services.settings.model_copy(update={"plugins_root": tmp_path}),
    )
    credential_id = await _set_up(client)
    saved = await client.put(
        "/settings/plugins/second-analysis",
        json={
            "agent": "claude-code",
            "model": "claude-sonnet-5-5",
            "credential_id": credential_id,
        },
        headers=as_user(ADMIN),
    )
    assert saved.status_code == 200, saved.text
    group_id = (await _custom_run_group(session, OWNER)).group_id

    first = await _launch(client, group_id=group_id)
    second = await _launch(client, group_id=group_id, plugin="second-analysis")
    api_app.state.services = services

    assert (first.status_code, second.status_code) == (201, 201), second.text
    assert first.json()["analysis_id"] != second.json()["analysis_id"]
    assert second.json()["producer"].startswith("second-analysis@")


async def test_a_credential_the_agent_cannot_use_is_refused(
    client, session, users
) -> None:
    """The explicit-credential check an ordinary run passes: claude-code needs an
    Anthropic credential, so an OpenAI key queues nothing."""
    saved_key = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "openai key",
            "secret": "sk-proj-" + "Lb4Rt8v" * 7,
        },
        headers=as_user(ADMIN),
    )
    assert saved_key.status_code == 201, saved_key.text
    saved = await client.put(
        "/settings/plugins/run-analysis",
        json={
            "agent": "claude-code",
            "model": "claude-sonnet-5-5",
            "credential_id": saved_key.json()["credential_id"],
        },
        headers=as_user(ADMIN),
    )
    assert saved.status_code == 200, saved.text
    group_id = (await _custom_run_group(session, OWNER)).group_id

    refused = await _launch(client, group_id=group_id)

    assert (refused.status_code, refused.json()["detail"]["code"]) == (
        409,
        "credential_unusable",
    )
    jobs = await session.scalar(
        sa.select(sa.func.count()).where(JobSubmission.kind == PLUGIN_RUN_KIND)
    )
    assert jobs == 0


async def test_a_launch_charges_the_ordinary_job_estimate_to_the_ceiling(
    client, api_app, session, users
) -> None:
    """The ceiling sees the estimate an ordinary one-trial job of this agent and model
    gets (job_estimated_tokens_per_trial at the blended rate), and the job keeps it."""
    from dataclasses import replace

    asked: list[float] = []
    services = api_app.state.services
    real = services.meter

    class _Recording:
        """The real meter, recording each pre-flight estimate."""

        def __getattr__(self, name):  # noqa: ANN001, ANN204
            """Everything else the meter does is the real one's."""
            return getattr(real, name)

        async def check_ceiling(self, *, user_id, estimated_usd):  # noqa: ANN001, ANN201
            """Record the estimate, then ask the real meter."""
            asked.append(estimated_usd)
            return await real.check_ceiling(
                user_id=user_id, estimated_usd=estimated_usd
            )

    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    api_app.state.services = replace(services, meter=_Recording())
    launched = await _launch(client, group_id=group_id)
    api_app.state.services = services

    assert launched.status_code == 201, launched.text
    row = await session.get(Analysis, UUID(launched.json()["analysis_id"]))
    assert row is not None and row.job_id is not None
    job = await session.get(JobSubmission, row.job_id)
    assert asked == [1.5]  # 100,000 tokens at $15 per million
    assert job is not None and job.estimated_usd == 1.5


async def test_a_round_launch_is_for_contributors_and_names_its_round(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """A contributor's round launch ties the analysis to that round at its revision; a
    lab user, who may read the leaderboard but not publish to it, queues nothing."""
    from test_dataset_reads_api import _stored_round

    await _set_up(client)
    stored = await _stored_round(session, two_publications["alpha"])

    lab = await _launch(client, user=LAB, round_id=stored.round_id)
    jobs_after_refusal = await session.scalar(
        sa.select(sa.func.count()).where(JobSubmission.kind == PLUGIN_RUN_KIND)
    )
    launched = await _launch(client, round_id=stored.round_id)

    assert (lab.status_code, lab.json()["detail"]["code"]) == (403, "forbidden")
    assert jobs_after_refusal == 0
    assert launched.status_code == 201, launched.text
    body = launched.json()
    assert (body["target_kind"], body["round_id"]) == ("round", str(stored.round_id))
    assert body["round_revision"] == stored.revision


async def test_a_credential_the_provider_rejects_is_refused_before_queuing(
    client, session, users, monkeypatch
) -> None:
    """The launch refreshes and probes the configured credential, as an ordinary job's
    submit does, so a rejected key never starts a six-hour run."""
    from ge_api.services import credentials as credentials_module
    from ge_core.credentials.live_probe import ProbeResult, ProbeVerdict

    async def reject(provider, kind, secret, *, http):  # noqa: ANN001, ANN202
        """The provider's answer: the key is rejected."""
        return ProbeResult(ProbeVerdict.REJECTED, "401 authentication_error")

    class Forced(credentials_module.CredentialPreflight):
        """The preflight with the live probe on, as production runs it."""

        def __init__(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
            """Turn the live probe on whatever the settings say."""
            kwargs["enabled"] = True
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(credentials_module, "probe_credential", reject)
    monkeypatch.setattr(plugin_runs, "CredentialPreflight", Forced, raising=False)
    await _set_up(client)
    job = await _job(session, OWNER)

    launched = await _launch(client, job_ids=[job.job_id])
    queued = await session.scalar(
        sa.select(sa.func.count()).where(JobSubmission.kind == PLUGIN_RUN_KIND)
    )

    assert launched.status_code == 409, launched.text
    assert launched.json()["detail"] == {
        "code": "credential_unusable",
        "message": "the analysis credential is not usable; an admin must replace it",
    }
    assert queued == 0


async def test_a_repeat_launch_returns_the_running_one_without_probing_again(
    client, session, users, monkeypatch
) -> None:
    """The provider probe runs after the duplicate check, so repeat clicks on a
    running analysis never touch the admin's credential again."""
    from ge_api.services import credentials as credentials_module
    from ge_core.credentials.live_probe import ProbeResult, ProbeVerdict

    probed: list[str] = []

    async def accept(provider, kind, secret, *, http):  # noqa: ANN001, ANN202
        """The provider's answer: the key works."""
        probed.append(provider.value)
        return ProbeResult(ProbeVerdict.ACCEPTED, "ok")

    class Forced(credentials_module.CredentialPreflight):
        """The preflight with the live probe on, as production runs it."""

        def __init__(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
            """Turn the live probe on whatever the settings say."""
            kwargs["enabled"] = True
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(credentials_module, "probe_credential", accept)
    monkeypatch.setattr(plugin_runs, "CredentialPreflight", Forced)
    await _set_up(client)
    job = await _job(session, OWNER)

    first = await _launch(client, job_ids=[job.job_id])
    again = await _launch(client, job_ids=[job.job_id])

    assert first.status_code == 201, first.text
    assert again.json()["analysis_id"] == first.json()["analysis_id"]
    assert len(probed) == 1


async def test_simultaneous_launches_of_one_target_queue_one_run(
    isolated_engine, api_app, monkeypatch
) -> None:
    """Two clicks racing in separate transactions: the launch lock lets the first
    queue, and the second returns that analysis instead of a second job."""
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.analysis_targets import PluginLaunch
    from ge_api.db.tables import PluginSettings, User
    from ge_api.services.analyses import target_spec
    from ge_api.services.credentials import register_credential
    from ge_api.settings import get_api_settings
    from ge_core.models.credential import CredentialKind, CredentialProvider
    from ge_core.ports.identity import Principal, Role

    services = api_app.state.services
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        session.add_all(
            [
                User(user_id=ADMIN, role=Role.ADMIN, is_active=True),
                User(user_id=OWNER, role=Role.CONTRIBUTOR, is_active=True),
            ]
        )
    async with sessions() as session, session.begin():
        credential = await register_credential(
            session,
            services.secrets,
            user_id=ADMIN,
            provider=CredentialProvider.ANTHROPIC,
            kind=CredentialKind.API_KEY,
            label="analysis",
            secret="sk-ant-api03-" + "A9x_Kd3Qw8Ex2m" * 3,
            salt="plugin-race",
        )
        session.add(
            PluginSettings(
                plugin="run-analysis",
                launch=PluginLaunch.EVERYONE,
                agent="claude-code",
                model="claude-sonnet-5-5",
                credential_id=credential.credential_id,
            )
        )
        source = JobSubmission(
            harbor_job_config={}, submitted_by=OWNER, status=RunStatus.SUCCEEDED
        )
        session.add(source)
    real_scaffold = plugin_runs.store_task_scaffold

    async def slow_scaffold(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """Hold the launch's transaction so the other click overlaps it."""
        await asyncio.sleep(0.3)
        return await real_scaffold(*args, **kwargs)

    monkeypatch.setattr(plugin_runs, "store_task_scaffold", slow_scaffold)

    async def click():  # noqa: ANN202
        """One launch in its own transaction, as one request runs it."""
        async with sessions() as session, session.begin():
            analysis = await plugin_runs.launch_plugin_run(
                session,
                services,
                get_api_settings(),
                target_spec(round_id=None, group_id=None, job_ids=[source.job_id]),
                Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
                "run-analysis",
                catalogs=None,
                harness_registry=None,
            )
            return analysis.analysis_id

    first, second = await asyncio.gather(click(), click())
    async with sessions() as session:
        jobs = await session.scalar(
            sa.select(sa.func.count()).where(JobSubmission.kind == PLUGIN_RUN_KIND)
        )

    assert first == second
    assert jobs == 1


async def test_a_saved_pick_launches_as_the_run_form_sends_it(
    client, session, users, monkeypatch
) -> None:
    """The plugin's saved pick goes through the ordinary job builder: a native codex
    sign-in sends its agent and Harbor model name, and its effort lands on Harbor's
    agent kwargs as a run form launch's does."""
    from ge_api.db.tables import UserCredential
    from ge_api.testing import seed_cli_listing

    monkeypatch.setattr(
        jobs_service, "validate_models_for_selected_credential", REAL_MODEL_CHECK
    )
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "codex api",
            "secret": "sk-proj-" + "E7fRt2K" * 7,
        },
        headers=as_user(ADMIN),
    )
    assert created.status_code == 201, created.text
    credential_id = created.json()["credential_id"]
    credential = await session.get(UserCredential, UUID(credential_id))
    await seed_cli_listing(
        session,
        credential,
        harness="codex",
        version="0.159.3",
        slugs=[("gpt-5.4-mini", ["low", "medium", "high", "xhigh"])],
    )
    saved = await client.put(
        "/settings/plugins/run-analysis",
        json={
            "launch": "everyone",
            "agent": "codex",
            "model": "openai/gpt-5.4-mini",
            "credential_id": credential_id,
            "agent_options": {"reasoning_effort": "xhigh"},
            "picked_model": "gpt-5.4-mini",
        },
        headers=as_user(ADMIN),
    )
    assert saved.status_code == 200, saved.text
    job = await _job(session, OWNER)

    launched = await _launch(client, job_ids=[job.job_id])

    assert launched.status_code == 201, launched.text
    run = await session.get(JobSubmission, UUID(launched.json()["run_job_id"]))
    assert run is not None and run.kind == PLUGIN_RUN_KIND and run.task_id is None
    (agent,) = run.harbor_job_config["agents"]
    assert (agent["name"], agent["model_name"]) == ("codex", "openai/gpt-5.4-mini")
    assert agent["kwargs"]["reasoning_effort"] == "xhigh"
    assert run.harbor_job_config[PLUGIN_RUN_CONFIG_KEY]["plugin"] == "run-analysis"
    assert saved.json()["picked_model"] == "gpt-5.4-mini"


async def test_the_legacy_round_route_lists_only_published_analyses(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """`GET /rounds/{id}/analyses` predates in-app runs and promises published reports
    with a file count; a queued launch on the round stays off it."""
    from test_dataset_reads_api import _stored_round

    await _set_up(client)
    stored = await _stored_round(session, two_publications["alpha"])
    launched = await _launch(client, round_id=stored.round_id)
    assert launched.status_code == 201, launched.text

    listed = await client.get(
        f"/rounds/{stored.round_id}/analyses", headers=as_user(OWNER)
    )

    assert listed.status_code == 200, listed.text
    assert listed.json() == []


async def test_a_plugin_switched_off_refuses_a_launch_and_queues_nothing(
    client, session, users
) -> None:
    """With launch set to off, `/analyses/launch` refuses as the launch options say."""
    await _set_up(client, launch="off")
    job = await _job(session, OWNER)

    refused = await _launch(client, job_ids=[job.job_id])
    queued = await session.scalar(
        sa.select(sa.func.count()).where(JobSubmission.kind == PLUGIN_RUN_KIND)
    )

    assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "off")
    assert queued == 0


async def test_only_the_launcher_and_admins_are_offered_cancel_on_a_round_analysis(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """Every signed-in user reads a round analysis, but only its launcher or an admin
    may cancel it, so the read says which: `can_cancel`."""
    from test_dataset_reads_api import _stored_round

    await _set_up(client)
    stored = await _stored_round(session, two_publications["alpha"])
    launched = await _launch(client, round_id=stored.round_id)
    assert launched.status_code == 201, launched.text
    path = f"/analyses/{launched.json()['analysis_id']}"

    reads = {
        user: (await client.get(path, headers=as_user(user))).json()["can_cancel"]
        for user in (OWNER, STRANGER, ADMIN)
    }

    assert launched.json()["can_cancel"] is True
    assert reads == {OWNER: True, STRANGER: False, ADMIN: True}
