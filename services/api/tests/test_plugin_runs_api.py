"""In-app plugin runs: an admin sets who may launch a plugin and which CLI, model and
credential it runs with, and a launch queues an analysis for the worker, no job."""

from __future__ import annotations

import io
import os
import zipfile
from datetime import timedelta
from uuid import UUID

import pytest
import sqlalchemy as sa
from fastapi import Request
from test_analyses_api import OWNER, STRANGER, _custom_run_group, _job
from test_dataset_reads_api import two_publications  # noqa: F401  (fixture)

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import Analysis, JobSubmission
from ge_api.services import plugin_runs
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus

ADMIN = "dev-admin"
LAB = "dev-lab"
OPENAI_KEY = "sk-proj-" + "Lb4Rt8v" * 7
OPENROUTER_KEY = "sk-or-v1-production-shaped-A9x_Kd3Qw8Ex2mQw8Ex2m"
ANTHROPIC_KEY = "sk-ant-api03-" + "A9x_Kd3Qw8Ex2m" * 3
#: The pick the settings page saves for a codex API key: the run form's model name
#: for the catalog check, and the provider's id the CLI is run with.
CODEX_PICK = {
    "agent": "codex",
    "model": "openai/gpt-6-luna",
    "picked_model": "gpt-6-luna",
    "agent_options": {"reasoning_effort": "high"},
}


@pytest.fixture(autouse=True)
def _catalog_admits_the_model(monkeypatch) -> None:  # noqa: ANN001
    """The credential's live catalog is the jobs suites' concern; here it admits."""

    async def admit(session, **_):  # noqa: ANN001, ANN202
        """The credential's catalog, admitting the model."""
        return {}

    monkeypatch.setattr(plugin_runs, "validate_models_for_selected_credential", admit)


async def _credential(
    client,  # noqa: ANN001
    user: str = ADMIN,
    provider: str = "openai",
    secret: str = OPENAI_KEY,
) -> str:
    """An API key *user* saved."""
    response = await client.post(
        "/settings/credentials",
        json={
            "provider": provider,
            "kind": "api_key",
            "label": f"{provider} key",
            "secret": secret,
        },
        headers=as_user(user),
    )
    assert response.status_code == 201, response.text
    return response.json()["credential_id"]


async def _save(client, credential_id: str, launch: str = "everyone", **pick):  # noqa: ANN001, ANN003, ANN202
    """PUT the admin's run-analysis settings."""
    return await client.put(
        "/settings/plugins/run-analysis",
        json={"launch": launch, **CODEX_PICK, **pick, "credential_id": credential_id},
        headers=as_user(ADMIN),
    )


async def _set_up(client, launch: str = "everyone") -> str:  # noqa: ANN001
    """The admin's codex settings for run-analysis on their own OpenAI key."""
    credential_id = await _credential(client)
    saved = await _save(client, credential_id, launch)
    assert saved.status_code == 200, saved.text
    return credential_id


async def _launch(client, user: str = OWNER, **target):  # noqa: ANN001, ANN003
    """POST /analyses/launch for one target."""
    body = {key: str(value) for key, value in target.items()}
    for key in ("job_ids", "analysis_ids"):
        if key in target:
            body[key] = [str(value) for value in target[key]]
    return await client.post("/analyses/launch", json=body, headers=as_user(user))


async def _options(client, user: str = OWNER) -> str | None:  # noqa: ANN001
    """The launch refusal the caller sees, or None."""
    response = await client.get("/analyses/launch-options", headers=as_user(user))
    assert response.status_code == 200, response.text
    return response.json()["refusal"]


async def _counts(session) -> tuple[int, int]:  # noqa: ANN001
    """How many analyses and job submissions exist."""
    analyses = await session.scalar(sa.select(sa.func.count()).select_from(Analysis))
    jobs = await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
    return analyses, jobs


async def test_launch_options_follow_the_admins_switch(client, session, users) -> None:
    """Unset reads not set up; then everyone may launch, admins only, or nobody."""
    unset = await _options(client)
    credential_id = await _set_up(client)
    everyone = await _options(client)
    states = {}
    for launch in ("admins", "off"):
        await _save(client, credential_id, launch)
        states[launch] = (await _options(client), await _options(client, ADMIN))

    assert unset == "not_set_up"
    assert everyone is None
    assert states["admins"] == ("admins_only", None)
    assert states["off"] == ("off", "off")


def _stack(monkeypatch, name: str) -> None:  # noqa: ANN001
    """Make this API stack's deployment name *name*, as `GE_DEPLOYMENT_NAME` would."""
    from types import SimpleNamespace

    from ge_api.db import base

    monkeypatch.setattr(base, "get_settings", lambda: SimpleNamespace(deployment=name))


async def test_a_launch_queues_an_analysis_and_no_job(
    client, session, users, monkeypatch
) -> None:
    """The analysis is the launcher's, queued with the admin's CLI and model and stamped
    with this stack's deployment; nothing is submitted to a run lane."""
    await _set_up(client)
    _stack(monkeypatch, "stack-a")
    group_id = (await _custom_run_group(session, OWNER)).group_id
    _, jobs_before = await _counts(session)

    launched = await _launch(client, group_id=group_id)

    assert launched.status_code == 201, launched.text
    body = launched.json()
    assert (body["status"], body["agent"], body["model"]) == (
        "queued",
        "codex",
        "openai/gpt-6-luna",
    )
    assert body["file_count"] is None and body["producer"] == "run-analysis@0.4.0"
    assert "run_job_id" not in body
    row = await session.get(Analysis, UUID(body["analysis_id"]))
    assert row is not None and row.submitted_by == OWNER
    assert row.deployment == "stack-a"  # only this stack's worker starts it
    assert (row.execution, row.started_at) == (None, None)
    assert (await _counts(session))[1] == jobs_before


async def test_a_launch_cannot_choose_its_agent_or_model(
    client, session, users
) -> None:
    """The CLI and model are the admin's; a body naming them is refused."""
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
    """A target with a run still going is analyzed over what it has."""
    await _set_up(client)
    done, running = await _job(session, OWNER), await _job(session, OWNER)
    running.status = RunStatus.RUNNING
    await session.flush()

    launched = await _launch(client, job_ids=[done.job_id, running.job_id])

    assert launched.status_code == 201, launched.text
    assert set(launched.json()["job_ids"]) == {str(done.job_id), str(running.job_id)}


async def test_a_second_click_returns_the_queued_launch(client, session, users) -> None:
    """The same target while its run is queued returns the first analysis."""
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    analyses_before, _ = await _counts(session)

    first = await _launch(client, group_id=group_id)
    second = await _launch(client, group_id=group_id)

    assert first.json()["analysis_id"] == second.json()["analysis_id"]
    assert (await _counts(session))[0] == analyses_before + 1


async def test_another_stacks_queued_run_does_not_stand_in_for_a_launch_here(
    client, session, users, monkeypatch
) -> None:
    """Review (PR 884): a queued run the VM launched is never returned to a launch on
    this laptop, whose worker would never start it; the launch queues its own."""
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    _stack(monkeypatch, "prod")
    theirs = (await _launch(client, group_id=group_id)).json()["analysis_id"]

    _stack(monkeypatch, "local-djb")
    mine = await _launch(client, group_id=group_id)

    assert mine.status_code == 201, mine.text
    assert mine.json()["analysis_id"] != theirs
    row = await session.get(Analysis, UUID(mine.json()["analysis_id"]))
    assert row is not None and row.deployment == "local-djb"


async def test_a_relaunch_adopts_the_unstamped_run_an_older_api_queued(
    client, session, users, monkeypatch
) -> None:
    """Codex (PR 888): a run the old API queued has no stamp; launching the same target
    again on the new API returns it, stamped here, instead of queuing a second."""
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    first = (await _launch(client, group_id=group_id)).json()["analysis_id"]
    row = await session.get(Analysis, UUID(first))
    assert row is not None
    row.deployment = None
    await session.flush()
    _stack(monkeypatch, "local-djb")

    again = await _launch(client, group_id=group_id)

    assert again.json()["analysis_id"] == first
    await session.refresh(row)
    assert row.deployment == "local-djb"


async def test_a_relaunch_never_restamps_an_unstamped_run_already_executing(
    client, session, users, monkeypatch
) -> None:
    """Security review (PR 888): the dedupe returns an unstamped run that is already
    executing but leaves it unstamped, so the stack that launched it still files it."""
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    first = (await _launch(client, group_id=group_id)).json()["analysis_id"]
    row = await session.get(Analysis, UUID(first))
    assert row is not None
    row.deployment, row.execution = None, "ge-plugin-run-x1"
    await session.flush()
    _stack(monkeypatch, "local-djb")

    again = await _launch(client, group_id=group_id)

    assert again.json()["analysis_id"] == first
    await session.refresh(row)
    assert row.deployment is None


async def test_refused_launches_create_nothing(client, session, users) -> None:
    """Not set up or admins only: each refusal names its code and queues nothing."""
    group_id = (await _custom_run_group(session, OWNER)).group_id
    before = await _counts(session)
    unset = await _launch(client, group_id=group_id)
    await _set_up(client, launch="admins")
    admins_only = await _launch(client, group_id=group_id)

    assert (unset.status_code, unset.json()["detail"]["code"]) == (409, "not_set_up")
    assert (admins_only.status_code, admins_only.json()["detail"]["code"]) == (
        403,
        "admins_only",
    )
    assert await _counts(session) == before


async def test_only_admins_save_settings_and_only_on_their_own_credential(
    client, session, users
) -> None:
    """A contributor cannot save; an admin naming another user's credential is told
    to pick one of their own; the read lists the CLIs that can run plugins."""
    theirs = await _credential(client, OWNER)

    contributor = await client.put(
        "/settings/plugins/run-analysis", json=CODEX_PICK, headers=as_user(OWNER)
    )
    borrowed = await _save(client, theirs)
    listed = await client.get("/settings/plugins", headers=as_user(ADMIN))

    assert contributor.status_code == 403
    assert borrowed.status_code == 422
    assert [p["plugin"] for p in listed.json()] == ["run-analysis"]
    assert (listed.json()[0]["launch"], listed.json()[0]["clis"]) == (
        "everyone",
        ["codex"],
    )


async def test_settings_take_only_a_cli_that_runs_plugins_on_its_own_credential(
    client, session, users
) -> None:
    """A CLI with no run instructions, another provider's key, an OpenRouter key and
    a run-form-only field are refused, and nothing is saved."""
    openai = await _credential(client)
    anthropic = await _credential(client, provider="anthropic", secret=ANTHROPIC_KEY)
    openrouter = await _credential(client, provider="openrouter", secret=OPENROUTER_KEY)

    claude = await _save(client, anthropic, agent="claude-code", model="claude-5")
    wrong_provider = await _save(client, anthropic)
    routed = await _save(client, openrouter)
    gateway = await client.put(
        "/settings/plugins/run-analysis",
        json={**CODEX_PICK, "credential_id": openai, "gateway": "litellm"},
        headers=as_user(ADMIN),
    )
    listed = await client.get("/settings/plugins", headers=as_user(ADMIN))

    assert (claude.status_code, claude.json()["detail"]) == (
        422,
        "claude-code cannot run plugins yet; choose codex",
    )
    for refused in (wrong_provider, routed):
        assert refused.status_code == 422, refused.text
        assert (
            "gateway and OpenRouter routes are not offered" in refused.json()["detail"]
        )
    assert gateway.status_code == 422
    assert listed.json()[0]["agent"] is None


async def test_a_saved_pick_reads_back_as_saved(client, session, users) -> None:
    """The settings keep the CLI, the model the catalog checks, the CLI's own model id,
    the effort and the credential, and nothing a run lane used."""
    credential_id = await _set_up(client)

    (read,) = (await client.get("/settings/plugins", headers=as_user(ADMIN))).json()

    assert {key: read[key] for key in (*CODEX_PICK, "credential_id")} == {
        **CODEX_PICK,
        "credential_id": credential_id,
    }
    assert not {"gateway", "exact", "harness_version", "compaction"} & set(read)


async def test_the_launcher_cancels_the_run_and_a_stranger_cannot(
    client, session, users
) -> None:
    """Cancel marks the queued analysis cancelled; another user sees no analysis."""
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    analysis_id = (await _launch(client, group_id=group_id)).json()["analysis_id"]

    stranger = await client.post(
        f"/analyses/{analysis_id}/cancel", headers=as_user(STRANGER)
    )
    cancelled = await client.post(
        f"/analyses/{analysis_id}/cancel", headers=as_user(OWNER)
    )
    again = await client.post(f"/analyses/{analysis_id}/cancel", headers=as_user(OWNER))

    row = await session.get(Analysis, UUID(analysis_id), populate_existing=True)
    assert stranger.status_code == 404
    assert cancelled.status_code == 202, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["can_cancel"] is False
    assert row is not None and row.ended_at is not None
    assert again.json()["detail"]["code"] == "not_running"


async def test_a_launch_reads_every_job_it_names(client, session, users) -> None:
    """No job cap on a launch: past the upload's 200, every chosen run is read."""
    await _set_up(client)
    jobs = [await _job(session, OWNER) for _ in range(201)]

    launched = await _launch(client, job_ids=[job.job_id for job in jobs])

    assert launched.status_code == 201, launched.text
    assert len(launched.json()["job_ids"]) == 201


async def test_a_revoked_credential_is_refused_and_queues_nothing(
    client, session, users
) -> None:
    """The admin's credential is checked before a run is queued; the launcher hears
    a fixed message."""
    from datetime import UTC, datetime

    from ge_api.db.tables import UserCredential

    credential_id = await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    row = await session.get(UserCredential, UUID(credential_id))
    assert row is not None
    row.revoked_at = datetime.now(UTC)
    await session.flush()
    before = await _counts(session)

    revoked = await _launch(client, group_id=group_id)

    assert (revoked.status_code, revoked.json()["detail"]["code"]) == (
        409,
        "credential_unusable",
    )
    assert await _counts(session) == before


async def test_a_credential_revoked_while_the_checks_run_is_refused(
    client, session, users, monkeypatch
) -> None:
    """Gitar (PR 827): the lock is taken after the network checks, so the row is read
    again under it and a revoke committed meanwhile refuses the launch."""
    from datetime import UTC, datetime

    from ge_api.db.tables import UserCredential

    credential_id = await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id

    async def revoked_meanwhile(session, **_):  # noqa: ANN001, ANN202
        """The catalog admits the model; the credential is revoked as it answers."""
        await session.execute(
            sa.update(UserCredential)
            .where(UserCredential.credential_id == UUID(credential_id))
            .values(revoked_at=datetime.now(UTC))
        )
        return {}

    monkeypatch.setattr(
        plugin_runs, "validate_models_for_selected_credential", revoked_meanwhile
    )
    before = await _counts(session)

    refused = await _launch(client, group_id=group_id)

    assert (refused.status_code, refused.json()["detail"]["code"]) == (
        409,
        "credential_unusable",
    )
    assert await _counts(session) == before


async def test_analyze_after_cancel_starts_a_new_run(client, session, users) -> None:
    """A cancelled run is not returned to a new click; a fresh analysis is queued."""
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    first = (await _launch(client, group_id=group_id)).json()["analysis_id"]
    cancelled = await client.post(f"/analyses/{first}/cancel", headers=as_user(OWNER))

    again = await _launch(client, group_id=group_id)

    assert cancelled.status_code == 202, cancelled.text
    assert again.status_code == 201, again.text
    assert again.json()["analysis_id"] != first


async def test_only_the_launcher_or_an_admin_cancels(client, session, users) -> None:
    """A reader who did not launch the run is refused and nothing changes; an admin
    may stop anyone's run."""
    from ge_core.ports.identity import Principal, Role

    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    analysis_id = (await _launch(client, group_id=group_id)).json()["analysis_id"]
    row = await session.get(Analysis, UUID(analysis_id))
    assert row is not None

    with pytest.raises(plugin_runs.PluginRunRefused) as refused:
        await plugin_runs.cancel_plugin_run(
            session, row, Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
        )
    assert refused.value.code == "forbidden"
    assert row.status == "queued"
    admin = await client.post(f"/analyses/{analysis_id}/cancel", headers=as_user(ADMIN))

    assert admin.status_code == 202, admin.text


async def test_a_second_plugin_launches_beside_a_running_one(
    client, api_app, session, users, tmp_path, monkeypatch
) -> None:
    """De-dup is per plugin: a second plugin on a target the first is still running
    starts its own analysis instead of returning the first one's."""
    import shutil

    shipped = plugin_runs.plugins_root() / "run-analysis"
    for name in ("run-analysis", "second-analysis"):
        folder = shutil.copytree(
            shipped, tmp_path / name, ignore=shutil.ignore_patterns("__pycache__")
        )
        manifest = folder / "plugin.toml"
        manifest.write_text(
            manifest.read_text().replace('name = "run-analysis"', f'name = "{name}"', 1)
        )
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(tmp_path))
    credential_id = await _set_up(client)
    saved = await client.put(
        "/settings/plugins/second-analysis",
        json={**CODEX_PICK, "credential_id": credential_id},
        headers=as_user(ADMIN),
    )
    assert saved.status_code == 200, saved.text
    group_id = (await _custom_run_group(session, OWNER)).group_id

    first = await _launch(client, group_id=group_id)
    second = await _launch(client, group_id=group_id, plugin="second-analysis")

    assert (first.status_code, second.status_code) == (201, 201), second.text
    assert first.json()["analysis_id"] != second.json()["analysis_id"]
    assert second.json()["producer"].startswith("second-analysis@")


async def test_a_model_the_credential_cannot_serve_is_refused(
    client, session, users, monkeypatch
) -> None:
    """The saved model is checked against the credential's catalog at launch, as an
    ordinary run's is, and nothing is queued when it is not served."""
    from ge_api.services.jobs import JobSubmissionRefused

    async def refuse(session, **_):  # noqa: ANN001, ANN202
        """The credential's catalog, without the model."""
        raise JobSubmissionRefused("model gpt-6-luna is not in this credential's list")

    monkeypatch.setattr(plugin_runs, "validate_models_for_selected_credential", refuse)
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    before = await _counts(session)

    refused = await _launch(client, group_id=group_id)

    assert (refused.status_code, refused.json()["detail"]["code"]) == (
        409,
        "credential_unusable",
    )
    assert await _counts(session) == before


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
    before = await _counts(session)

    lab = await _launch(client, user=LAB, round_id=stored.round_id)
    after_refusal = await _counts(session)
    launched = await _launch(client, round_id=stored.round_id)

    assert (lab.status_code, lab.json()["detail"]["code"]) == (403, "forbidden")
    assert after_refusal == before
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
    monkeypatch.setattr(plugin_runs, "CredentialPreflight", Forced)
    await _set_up(client)
    job = await _job(session, OWNER)
    before = await _counts(session)

    launched = await _launch(client, job_ids=[job.job_id])

    assert launched.status_code == 409, launched.text
    assert launched.json()["detail"] == {
        "code": "credential_unusable",
        "message": "the analysis credential is not usable; an admin must replace it",
    }
    assert await _counts(session) == before


async def test_a_repeat_launch_returns_the_queued_one_without_probing_again(
    client, session, users, monkeypatch
) -> None:
    """The provider probe runs after the duplicate check, so repeat clicks on a
    queued analysis never touch the admin's credential again."""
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
    queue, and the second returns that analysis instead of a second one."""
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
            provider=CredentialProvider.OPENAI,
            kind=CredentialKind.API_KEY,
            label="analysis",
            secret=OPENAI_KEY,
            salt="plugin-race",
        )
        session.add(
            PluginSettings(
                plugin="run-analysis",
                launch=PluginLaunch.EVERYONE,
                agent="codex",
                model="openai/gpt-6-luna",
                picked_model="gpt-6-luna",
                credential_id=credential.credential_id,
            )
        )
        source = JobSubmission(
            harbor_job_config={}, submitted_by=OWNER, status=RunStatus.SUCCEEDED
        )
        session.add(source)

    async def slow_check(session, **_):  # noqa: ANN001, ANN202
        """Hold the launch's transaction so the other click overlaps it."""
        await asyncio.sleep(0.3)
        return {}

    monkeypatch.setattr(
        plugin_runs, "validate_models_for_selected_credential", slow_check
    )

    async def click() -> UUID:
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
            )
            return analysis.analysis_id

    first, second = await asyncio.gather(click(), click())
    async with sessions() as session:
        queued = await session.scalar(sa.select(sa.func.count()).select_from(Analysis))

    assert first == second
    assert queued == 1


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


async def test_the_legacy_round_route_limits_published_reports_not_launches(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """`limit` counts published reports: a newer queued launch does not push an older
    ready report off a page of one."""
    from datetime import timedelta

    from test_dataset_reads_api import _stored_round

    await _set_up(client)
    stored = await _stored_round(session, two_publications["alpha"])
    launched = await _launch(client, round_id=stored.round_id)
    assert launched.status_code == 201, launched.text
    queued = await session.get(Analysis, UUID(launched.json()["analysis_id"]))
    assert queued is not None
    ready = Analysis(
        target_kind=queued.target_kind,
        round_id=queued.round_id,
        round_revision=queued.round_revision,
        membership_digest=queued.membership_digest,
        manifest_digest="sha256:" + "a" * 64,
        file_count=1,
        unpacked_bytes=1,
        producer="run-analysis@1",
        submitted_by=OWNER,
        created_at=queued.created_at - timedelta(hours=1),
    )
    session.add(ready)
    await session.commit()

    listed = await client.get(
        f"/rounds/{stored.round_id}/analyses",
        params={"limit": 1},
        headers=as_user(OWNER),
    )

    assert listed.status_code == 200, listed.text
    assert [row["analysis_id"] for row in listed.json()] == [str(ready.analysis_id)]


async def test_a_queued_round_run_stops_once_its_launcher_lost_the_contributor_role(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """Security review (PR 827): the worker reads the launch's rules again before a
    queued run starts, the round's contributor rule included."""
    from test_dataset_reads_api import _stored_round

    from ge_api.db.tables import User
    from ge_core.models.user import Role as UserRole

    await _set_up(client)
    stored = await _stored_round(session, two_publications["alpha"])
    launched = await _launch(client, round_id=stored.round_id)
    assert launched.status_code == 201, launched.text
    analysis = await session.get(Analysis, UUID(launched.json()["analysis_id"]))
    assert analysis is not None
    assert (
        await plugin_runs.queued_run_refusal(session, analysis, "run-analysis") is None
    )
    owner = await session.get(User, OWNER)
    assert owner is not None
    owner.role = UserRole.LAB
    await session.flush()

    assert await plugin_runs.queued_run_refusal(session, analysis, "run-analysis") == (
        "analyzing a round requires the contributor role"
    )


async def test_revoking_the_credential_cancels_the_runs_spending_it(
    client, session, users
) -> None:
    """Codex security (PR 827): an admin who revokes the credential after a bad launch
    cancels the analyses that hold it (the worker suite stops a running one)."""
    credential_id = await _set_up(client)
    job = await _job(session, OWNER)
    launched = await _launch(client, job_ids=[job.job_id])
    assert launched.status_code == 201, launched.text

    revoked = await client.delete(
        f"/settings/credentials/{credential_id}", headers=as_user(ADMIN)
    )

    assert revoked.status_code in (200, 204), revoked.text
    session.expire_all()
    row = await session.get(Analysis, UUID(launched.json()["analysis_id"]))
    assert row is not None and row.status == "cancelled"


async def test_a_launch_takes_the_credential_admission_lock_a_revoke_takes(
    client, session, users, monkeypatch
) -> None:
    """Codex (PR 827): like every credential-funded launch, queueing a run serializes
    with a revoke of its credential, so a revoke cannot miss it."""
    credential_id = await _set_up(client)
    job = await _job(session, OWNER)
    locked: list[str] = []
    real = plugin_runs.lock_credential_admission_scope

    async def recording(session, *, credential_id):  # noqa: ANN001, ANN202
        """Note the credential whose admission is locked, then lock it."""
        locked.append(str(credential_id))
        await real(session, credential_id=credential_id)

    monkeypatch.setattr(plugin_runs, "lock_credential_admission_scope", recording)

    launched = await _launch(client, job_ids=[job.job_id])

    assert launched.status_code == 201, launched.text
    assert locked == [credential_id]


async def test_a_plugin_switched_off_refuses_a_launch_and_queues_nothing(
    client, session, users
) -> None:
    """With launch set to off, `/analyses/launch` refuses as the launch options say."""
    await _set_up(client, launch="off")
    job = await _job(session, OWNER)
    before = await _counts(session)

    refused = await _launch(client, job_ids=[job.job_id])

    assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "off")
    assert await _counts(session) == before


async def test_a_launch_records_the_pick_its_run_will_use(
    client, session, users
) -> None:
    """Codex (PR 827): the queued analysis holds the credential, model id and options
    checked at the click, so the worker never reads later settings."""
    credential_id = await _set_up(client)
    job = await _job(session, OWNER)

    launched = await _launch(client, job_ids=[job.job_id])

    assert launched.status_code == 201, launched.text
    row = await session.get(Analysis, UUID(launched.json()["analysis_id"]))
    assert row is not None
    assert (str(row.credential_id), row.picked_model, row.effort) == (
        credential_id,
        "gpt-6-luna",
        "high",
    )


async def test_a_launch_refuses_a_payer_whose_identity_was_deleted(
    client, session, users
) -> None:
    """Codex security (PR 827): a deleted admin's tombstone leaves `is_active` true;
    their credential pays for no run, and the launcher hears the fixed message."""
    from datetime import UTC, datetime

    from ge_api.db.tables import Identity, IdentityDeletion

    await _set_up(client)
    job = await _job(session, OWNER)
    session.add(Identity(provider="workos", subject="admin-sub", user_id=ADMIN))
    session.add(
        IdentityDeletion(
            provider="workos",
            subject="admin-sub",
            event_id="evt-1",
            deleted_at=datetime.now(UTC),
        )
    )
    await session.commit()
    before = await _counts(session)

    refused = await _launch(client, job_ids=[job.job_id])

    assert (refused.status_code, refused.json()["detail"]["code"]) == (
        409,
        "credential_unusable",
    )
    assert await _counts(session) == before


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


async def test_a_launch_reads_every_queued_candidates_jobs_in_one_query(
    client, session, users
) -> None:
    """CI review (PR 827): matching a click to a queued run costs the same queries
    however many runs the caller has queued."""
    from ge_api.analysis_targets import AnalysisTarget
    from ge_api.services.analyses import AnalysisTargetSpec
    from ge_core.ports.identity import Principal, Role

    await _set_up(client)
    jobs = [(await _job(session, OWNER)).job_id for _ in range(4)]
    for job_id in jobs[:3]:
        queued = await _launch(client, job_ids=[job_id])
        assert queued.status_code == 201, queued.text
    calls = 0
    execute = session.execute

    async def counted(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """Count the statement, then run it; `scalars` runs through here too."""
        nonlocal calls
        calls += 1
        return await execute(*args, **kwargs)

    session.execute = counted
    try:
        found = await plugin_runs._active_launch(
            session,
            AnalysisTargetSpec(kind=AnalysisTarget.JOBS, job_ids=(jobs[3],)),
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            "run-analysis",
        )
    finally:
        del session.execute

    assert found is None
    assert calls == 3  # the lock, the candidates, and every candidate's jobs at once


async def test_a_round_report_that_read_a_private_run_is_for_admins_and_its_launcher(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """Principal (PR 827): a benchmark round's report is open to all; once it read a
    private run, only admins and its launcher may read it."""
    from test_dataset_reads_api import _stored_round

    await _set_up(client)
    stored = await _stored_round(session, two_publications["alpha"])
    launched = await _launch(client, round_id=stored.round_id)
    assert launched.status_code == 201, launched.text
    analysis_id = launched.json()["analysis_id"]

    async def seen_by() -> dict[str, int]:
        """Each reader's status reading the analysis."""
        return {
            user: (
                await client.get(f"/analyses/{analysis_id}", headers=as_user(user))
            ).status_code
            for user in (OWNER, STRANGER, ADMIN)
        }

    public = await seen_by()
    row = await session.get(Analysis, UUID(analysis_id))
    assert row is not None
    row.public_inputs = False
    await session.flush()

    assert public == {OWNER: 200, STRANGER: 200, ADMIN: 200}
    assert await seen_by() == {OWNER: 200, STRANGER: 404, ADMIN: 200}


async def test_a_private_round_report_never_hides_an_older_public_one(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """Gitar and Devin (PR 827): private round reports are filtered before the page
    limit, so a member still sees the newest report they may read."""
    from datetime import UTC, datetime, timedelta

    from test_dataset_reads_api import _stored_round

    await _set_up(client)
    stored = await _stored_round(session, two_publications["alpha"])
    older = await _launch(client, round_id=stored.round_id)
    assert older.status_code == 201, older.text
    row = await session.get(Analysis, UUID(older.json()["analysis_id"]))
    assert row is not None
    row.status = AnalysisStatus.FAILED
    # One test transaction stamps both rows alike; the public one must be the older.
    row.created_at = datetime.now(UTC) - timedelta(hours=1)
    await session.flush()
    newer = await _launch(client, round_id=stored.round_id)
    assert newer.status_code == 201, newer.text
    hidden = await session.get(Analysis, UUID(newer.json()["analysis_id"]))
    assert hidden is not None
    hidden.public_inputs = False
    await session.flush()

    page = await client.get(
        "/analyses",
        params={"round_id": str(stored.round_id), "limit": 1},
        headers=as_user(STRANGER),
    )

    assert page.status_code == 200, page.text
    assert [item["analysis_id"] for item in page.json()] == [
        older.json()["analysis_id"]
    ]


async def _recommendations_manifest(api_app) -> str:  # noqa: ANN001
    """A retained recommendation object, as the report publisher stores it."""
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    storage = api_app.state.services.storage
    raw = b'{"schema":1,"suggestions":[],"verdicts":[]}'
    blob = await storage.put_bytes(raw)
    manifest = await storage.put_bytes(
        encode_layer_manifest(
            [LayerEntry("recommendations.json", blob.digest, len(raw))]
        )
    )
    return manifest.digest


async def test_previous_analysis_is_authorized_and_part_of_launch_identity(
    client, session, users, api_app
) -> None:
    """Prior recommendations require access and a distinct launch identity."""
    from uuid import uuid4

    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    previous = Analysis(
        analysis_id=uuid4(),
        target_kind="run_group",
        group_id=(await _custom_run_group(session, OWNER)).group_id,
        producer="run-analysis@0.3.0",
        submitted_by=OWNER,
        status="ready",
        manifest_digest=await _recommendations_manifest(api_app),
        file_count=1,
        unpacked_bytes=10,
    )
    session.add(previous)
    await session.commit()
    plain = await _launch(client, group_id=group_id)
    contextual = await _launch(
        client, group_id=group_id, previous_analysis_id=previous.analysis_id
    )
    repeated = await _launch(
        client, group_id=group_id, previous_analysis_id=previous.analysis_id
    )
    assert contextual.status_code == 201, contextual.text
    assert repeated.json()["analysis_id"] == contextual.json()["analysis_id"]
    assert plain.json()["analysis_id"] != contextual.json()["analysis_id"]
    row = await session.get(Analysis, UUID(contextual.json()["analysis_id"]))
    assert row.previous_analysis_id == previous.analysis_id
    assert row.public_inputs is False
    strangers_group = (await _custom_run_group(session, STRANGER)).group_id
    denied = await _launch(
        client,
        STRANGER,
        group_id=strangers_group,
        previous_analysis_id=previous.analysis_id,
    )
    assert denied.status_code == 404


async def test_previous_analysis_must_be_ready(client, session, users) -> None:
    """A queued predecessor cannot supply recommendations."""
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    queued = await _launch(client, group_id=group_id)
    denied = await _launch(
        client, group_id=group_id, previous_analysis_id=queued.json()["analysis_id"]
    )
    assert denied.status_code == 404


async def test_comparison_pins_sources_and_cancel_keeps_children_running(
    client, session, users, monkeypatch
) -> None:
    """Comparison cancellation preserves its source analyses."""
    from ge_api.db.tables import AnalysisSource

    await _set_up(client)
    first_group = (await _custom_run_group(session, OWNER)).group_id
    second_group = (await _custom_run_group(session, OWNER)).group_id
    first = (await _launch(client, group_id=first_group)).json()["analysis_id"]
    second = (await _launch(client, group_id=second_group)).json()["analysis_id"]
    validated = []
    original = plugin_runs.require_comparison_metrics

    async def track_validation(storage, source):
        """Count source artifact validation independently of authorization."""
        validated.append(source.analysis_id)
        await original(storage, source)

    monkeypatch.setattr(plugin_runs, "require_comparison_metrics", track_validation)
    comparison = await _launch(
        client, analysis_ids=[first, second], baseline_analysis_id=first
    )
    assert comparison.status_code == 201, comparison.text
    comparison_id = comparison.json()["analysis_id"]
    assert comparison.json()["target_kind"] == "comparison"
    assert set(comparison.json()["source_analysis_ids"]) == {first, second}
    assert comparison.json()["baseline_analysis_id"] == first
    repeated = await _launch(
        client, analysis_ids=[second, first], baseline_analysis_id=first
    )
    assert repeated.json()["analysis_id"] == comparison_id
    assert len(validated) == 2
    sources = list(
        await session.scalars(
            sa.select(AnalysisSource.source_analysis_id).where(
                AnalysisSource.analysis_id == UUID(comparison_id)
            )
        )
    )
    assert set(sources) == {UUID(first), UUID(second)}
    history = await client.get(
        f"/analyses?group_id={first_group}&comparisons=true", headers=as_user(OWNER)
    )
    assert history.status_code == 200, history.text
    assert [item["analysis_id"] for item in history.json()] == [comparison_id]
    denied = await _launch(
        client, STRANGER, analysis_ids=[first, second], baseline_analysis_id=first
    )
    assert denied.status_code == 404
    denied_read = await client.get(
        f"/analyses/{comparison_id}", headers=as_user(STRANGER)
    )
    assert denied_read.status_code == 404
    cancelled = await client.post(
        f"/analyses/{comparison_id}/cancel", headers=as_user(OWNER)
    )
    assert cancelled.status_code == 202
    for source_id in (first, second):
        source = await session.get(Analysis, UUID(source_id), populate_existing=True)
        assert source.status == "queued"
    bad_baseline = await _launch(
        client, analysis_ids=[first, second], baseline_analysis_id=comparison_id
    )
    assert bad_baseline.status_code == 422
    recursive = await _launch(
        client, analysis_ids=[first, comparison_id], baseline_analysis_id=first
    )
    assert recursive.status_code == 404


async def test_admin_private_recommendations_do_not_leak_to_target_owner(
    client, session, users, api_app
) -> None:
    """Private source reports stay private when used by an admin."""
    from uuid import uuid4

    await _set_up(client)
    source_group = (await _custom_run_group(session, STRANGER)).group_id
    target_group = (await _custom_run_group(session, OWNER)).group_id
    previous = Analysis(
        analysis_id=uuid4(),
        target_kind="run_group",
        group_id=source_group,
        producer="run-analysis@0.4.0",
        submitted_by=STRANGER,
        status="ready",
        manifest_digest=await _recommendations_manifest(api_app),
        file_count=1,
        unpacked_bytes=10,
    )
    session.add(previous)
    await session.commit()
    launched = await _launch(
        client, ADMIN, group_id=target_group, previous_analysis_id=previous.analysis_id
    )
    assert launched.status_code == 201, launched.text
    denied = await client.get(
        f"/analyses/{launched.json()['analysis_id']}", headers=as_user(OWNER)
    )
    assert denied.status_code == 404
    listed = await client.get(
        f"/analyses?group_id={target_group}", headers=as_user(OWNER)
    )
    assert listed.status_code == 200
    assert listed.json() == []


@pytest.mark.parametrize("agent", [None, "codex"])
async def test_comparison_refuses_unverified_or_pre_metrics_sources(
    client, session, users, api_app, agent
) -> None:
    """A missing metric contract is refused before a comparison is queued."""
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    await _set_up(client)
    group = (await _custom_run_group(session, OWNER)).group_id
    storage = api_app.state.services.storage
    summary = await storage.put_bytes(b"# Older report")
    manifest = await storage.put_bytes(
        encode_layer_manifest([LayerEntry("SUMMARY.md", summary.digest, 14)])
    )
    source = Analysis(
        target_kind="run_group",
        group_id=group,
        submitted_by=OWNER,
        producer="run-analysis@0.3.0",
        agent=agent,
        status="ready",
        manifest_digest=manifest.digest,
        file_count=1,
        unpacked_bytes=14,
    )
    session.add(source)
    await session.commit()
    other_group = (await _custom_run_group(session, OWNER)).group_id
    other = (await _launch(client, group_id=other_group)).json()["analysis_id"]
    response = await _launch(
        client,
        analysis_ids=[str(source.analysis_id), other],
        baseline_analysis_id=source.analysis_id,
    )
    assert response.status_code == 404, response.text
    assert "GE Analyze" in response.json()["detail"]["message"]


@pytest.fixture
def run_files(api_app, tmp_path):  # noqa: ANN001, ANN201
    """The bucket's named objects as a local folder, for the run-files routes."""
    from ge_api.routers.settings import plugin_run_files
    from ge_core.gcp_batch.objects import LocalNamedObjectStore

    store = LocalNamedObjectStore(tmp_path / "bucket")

    async def local():  # noqa: ANN202
        """The local folder, in place of the CAS bucket."""
        yield store

    api_app.dependency_overrides[plugin_run_files] = local
    yield store
    api_app.dependency_overrides.pop(plugin_run_files, None)


async def test_admins_list_a_plugins_runs_newest_first(client, session, users) -> None:
    """Principal (PR 883): Settings lists every run of a plugin for admins, whoever
    launched it; a contributor is refused."""
    await _set_up(client)
    first = (
        await _launch(
            client, group_id=(await _custom_run_group(session, OWNER)).group_id
        )
    ).json()
    second = (
        await _launch(
            client, group_id=(await _custom_run_group(session, OWNER)).group_id
        )
    ).json()

    earlier = await session.get(Analysis, UUID(first["analysis_id"]))
    assert earlier is not None
    earlier.created_at -= timedelta(minutes=5)
    await session.flush()

    listed = await client.get(
        "/settings/plugins/run-analysis/runs", headers=as_user(ADMIN)
    )
    refused = await client.get(
        "/settings/plugins/run-analysis/runs", headers=as_user(OWNER)
    )

    assert listed.status_code == 200, listed.text
    assert [run["analysis_id"] for run in listed.json()] == [
        second["analysis_id"],
        first["analysis_id"],
    ]
    assert listed.json()[0]["model"] == "openai/gpt-6-luna"
    assert refused.status_code == 403


async def test_admins_list_and_download_a_runs_kept_files(
    client, session, users, run_files
) -> None:
    """Principal (PR 883): an admin lists a run's result and traces and downloads one,
    streamed as an attachment; a contributor, a path out of the folder and a missing
    file are refused."""
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    analysis_id = (await _launch(client, group_id=group_id)).json()["analysis_id"]
    folder = f"plugin-runs/{analysis_id}/"
    await run_files.write(folder + "result.json", b'{"exit_code": 0}')
    with run_files.open_write(folder + "traces/cli/stdout.jsonl") as target:
        target.write('{"type": "turn.completed"}\n')
    base = f"/settings/plugins/runs/{analysis_id}/files"

    listed = await client.get(base, headers=as_user(ADMIN))
    got = await client.get(f"{base}/traces/cli/stdout.jsonl", headers=as_user(ADMIN))
    stranger = await client.get(f"{base}/result.json", headers=as_user(OWNER))
    escaping = await client.get(
        f"{base}/traces/../../other/result.json", headers=as_user(ADMIN)
    )
    missing = await client.get(f"{base}/traces/none.jsonl", headers=as_user(ADMIN))

    assert listed.json() == ["result.json", "traces/cli/stdout.jsonl"]
    assert got.status_code == 200 and got.text == '{"type": "turn.completed"}\n'
    assert got.headers["content-disposition"].endswith(f"{analysis_id}-stdout.jsonl")
    assert (stranger.status_code, escaping.status_code, missing.status_code) == (
        403,
        404,
        404,
    )


async def test_admins_download_a_runs_kept_files_as_one_zip(
    client, session, users, run_files
) -> None:
    """Principal (2026-10-12): an admin takes the whole run as one `.zip` under the
    run's folder name; a contributor gets 403, and a run that kept nothing a 404."""
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    analysis_id = (await _launch(client, group_id=group_id)).json()["analysis_id"]
    base = f"/settings/plugins/runs/{analysis_id}/archive"
    nothing = await client.get(base, headers=as_user(ADMIN))
    folder = f"plugin-runs/{analysis_id}/"
    await run_files.write(folder + "result.json", b'{"exit_code": 0}')
    await run_files.write(folder + "traces/cli/stdout.jsonl", b'{"type": "turn"}\n')

    got = await client.get(base, headers=as_user(ADMIN))
    stranger = await client.get(base, headers=as_user(OWNER))

    archive = zipfile.ZipFile(io.BytesIO(got.content))
    root = f"plugin-run-{analysis_id}"
    assert got.headers["content-disposition"].endswith(f"{root}.zip")
    assert {name: archive.read(name) for name in archive.namelist()} == {
        f"{root}/result.json": b'{"exit_code": 0}',
        f"{root}/traces/cli/stdout.jsonl": b'{"type": "turn"}\n',
    }
    assert (stranger.status_code, nothing.status_code) == (403, 404)


def test_the_zip_streams_a_large_file_in_pieces(tmp_path) -> None:
    """Principal (2026-09-30): no part of the app holds a file whole; a 3 MiB trace
    leaves in pieces of at most about the 1 MiB read, and still unzips intact."""
    from ge_api.routers.settings import zipped_run_files
    from ge_core.gcp_batch.objects import LocalNamedObjectStore

    store = LocalNamedObjectStore(tmp_path / "bucket")
    body = os.urandom(3 * 1024 * 1024)
    (tmp_path / "bucket" / "run").mkdir()
    (tmp_path / "bucket" / "run" / "big.jsonl").write_bytes(body)

    pieces = list(zipped_run_files(store, "run/", ["big.jsonl"], "plugin-run-x"))

    assert len(pieces) >= 3 and max(map(len, pieces)) < 2 * 1024 * 1024
    unzipped = zipfile.ZipFile(io.BytesIO(b"".join(pieces)))
    assert unzipped.read("plugin-run-x/big.jsonl") == body


def test_the_zip_leaves_out_a_name_that_could_leave_its_folder() -> None:
    """Security review (2026-10-12): as the one-file route refuses them, the zip skips
    a name with `..`, a leading `/` or a backslash (a separator on Windows)."""
    from ge_api.routers.settings import zipped_run_files

    class _Files:
        """Every name reads as its own bytes."""

        def open_read(self, name: str) -> io.BytesIO:
            """The name's bytes."""
            return io.BytesIO(name.encode())

    names = ["result.json", "traces/..\\..\\evil", "traces/../up", "/abs"]
    pieces = zipped_run_files(_Files(), "run/", names, "plugin-run-x")  # type: ignore[arg-type]

    unzipped = zipfile.ZipFile(io.BytesIO(b"".join(pieces)))
    assert unzipped.namelist() == ["plugin-run-x/result.json"]


@pytest.mark.parametrize("route", ["files/result.json", "archive"])
async def test_a_download_releases_its_database_session_before_streaming(
    api_app, client, session, users, run_files, route
) -> None:
    """Codex (PR 883): each download route closes its request session before the body
    streams, so a long download holds no pooled connection, as trial downloads do."""
    from ge_api.deps import get_session

    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    analysis_id = (await _launch(client, group_id=group_id)).json()["analysis_id"]
    await run_files.write(f"plugin-runs/{analysis_id}/result.json", b"{}")
    closes = 0

    class _Counted:
        """The test session, counting the route's own close."""

        def __getattr__(self, name: str) -> object:
            """Everything else is the test session's."""
            return getattr(session, name)

        async def close(self) -> None:
            """Count the close; the test session stays open."""
            nonlocal closes
            closes += 1

    async def counted():  # noqa: ANN202
        """The counting session, in place of the request's own."""
        yield _Counted()

    api_app.dependency_overrides[get_session] = counted
    try:
        got = await client.get(
            f"/settings/plugins/runs/{analysis_id}/{route}", headers=as_user(ADMIN)
        )
    finally:
        api_app.dependency_overrides.pop(get_session, None)

    assert got.status_code == 200 and closes == 1


async def test_a_wildcard_plugin_name_lists_no_other_plugins_runs(
    client, session, users
) -> None:
    """Codex (PR 883): `%` or `_` in the name is matched literally, never as a LIKE
    wildcard, so it lists no run of another plugin."""
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    assert (await _launch(client, group_id=group_id)).status_code == 201

    wild = await client.get("/settings/plugins/%25/runs", headers=as_user(ADMIN))
    under = await client.get(
        "/settings/plugins/run_analysis/runs", headers=as_user(ADMIN)
    )

    assert (wild.status_code, wild.json()) == (200, [])
    assert (under.status_code, under.json()) == (200, [])


@pytest.mark.parametrize("content", [None, "[]", "null", "not json", "[[]]"])
async def test_previous_recommendations_refused_before_queue(
    client, session, users, api_app, content
) -> None:
    """Missing or non-object recommendations fail admission, not worker staging."""
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    await _set_up(client)
    storage = api_app.state.services.storage
    summary = await storage.put_bytes(b"# Summary")
    entries = [LayerEntry("SUMMARY.md", summary.digest, 9)]
    if content is not None:
        raw = content.encode()
        blob = await storage.put_bytes(raw)
        entries.append(LayerEntry("recommendations.json", blob.digest, len(raw)))
    manifest = await storage.put_bytes(encode_layer_manifest(entries))
    source = Analysis(
        target_kind="run_group",
        group_id=(await _custom_run_group(session, OWNER)).group_id,
        submitted_by=OWNER,
        producer="run-analysis@0.4.0",
        status="ready",
        manifest_digest=manifest.digest,
        file_count=len(entries),
        unpacked_bytes=sum(e.size for e in entries),
    )
    session.add(source)
    await session.commit()
    group_id = (await _custom_run_group(session, OWNER)).group_id
    before = await _counts(session)
    response = await _launch(
        client, group_id=group_id, previous_analysis_id=source.analysis_id
    )
    assert response.status_code == 404, response.text
    assert "recommendations" in response.json()["detail"]["message"]
    assert await _counts(session) == before


async def test_comparison_admission_caps_metadata_before_metric_reads(
    client, session, users, api_app, monkeypatch
) -> None:
    """Oversized source sets are refused before any metrics body is decoded."""
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    await _set_up(client)
    storage = api_app.state.services.storage
    blob = await storage.put_bytes(b"{}")
    manifest = await storage.put_bytes(
        encode_layer_manifest(
            [LayerEntry("metrics.json", blob.digest, 12 * 1024 * 1024)]
        )
    )
    sources = []
    for _ in range(3):
        source = Analysis(
            target_kind="run_group",
            group_id=(await _custom_run_group(session, OWNER)).group_id,
            submitted_by=OWNER,
            producer="run-analysis@0.4.0",
            agent="codex",
            status="ready",
            manifest_digest=manifest.digest,
            file_count=1,
            unpacked_bytes=12 * 1024 * 1024,
        )
        session.add(source)
        await session.flush()
        sources.append(str(source.analysis_id))
    await session.commit()
    validated = []

    async def track_validation(storage, source):
        """Record body validation, which the metadata budget must precede."""
        validated.append(source.analysis_id)

    monkeypatch.setattr(plugin_runs, "require_comparison_metrics", track_validation)
    response = await _launch(
        client, analysis_ids=sources, baseline_analysis_id=sources[0]
    )
    assert response.status_code == 404, response.text
    assert "32 MiB" in response.json()["detail"]["message"]
    assert validated == []


@pytest.mark.parametrize("source_status", ["failed", "cancelled", "queued"])
async def test_comparison_launch_refuses_terminal_sources(
    client, session, users, source_status
) -> None:
    """Terminal sources are refused; unfinished sources may still complete."""
    await _set_up(client)
    source_ids = []
    for _ in range(2):
        group = (await _custom_run_group(session, OWNER)).group_id
        source_ids.append((await _launch(client, group_id=group)).json()["analysis_id"])
    source = await session.get(Analysis, UUID(source_ids[0]))
    source.status = source_status
    await session.commit()
    before = await _counts(session)
    response = await _launch(
        client, analysis_ids=source_ids, baseline_analysis_id=source_ids[0]
    )
    assert response.status_code == (201 if source_status == "queued" else 404), (
        response.text
    )
    if source_status != "queued":
        assert await _counts(session) == before


async def test_comparison_slots_precede_auth_sql_and_session_checkout(
    client, api_app, engine, users, monkeypatch
) -> None:
    """Waiters acquire no SQL connection, and cancellation releases admission."""
    import asyncio
    from uuid import uuid4

    from anyio import CancelScope
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.deps import get_current_user, get_session
    from ge_api.routers import analyses as routes

    principal = await api_app.state.services.identity.authenticate(as_user(OWNER))
    entered = asyncio.Event()
    release = asyncio.Event()
    counts = {"auth": 0, "session": 0, "sql": 0, "open": 0, "peak": 0}
    factory = async_sessionmaker(engine)

    async def auth(request: Request):
        """Authentication opens a connection like the database-backed provider."""
        counts["auth"] += 1
        async with engine.connect() as connection:
            await connection.execute(sa.text("SELECT 1"))
            counts["sql"] += 1
        return principal

    async def session_dependency(request: Request):
        """Hold a checked-out transaction until dependency cleanup completes."""
        comparison = bool((await request.json()).get("analysis_ids"))
        async with factory() as db:
            await db.execute(sa.text("SELECT 1"))
            counts["sql"] += 1
            counts["session"] += 1
            if comparison:
                counts["open"] += 1
                counts["peak"] = max(counts["peak"], counts["open"])
            try:
                yield db
            finally:
                with CancelScope(shield=True):
                    await db.rollback()
                    await db.close()
                    if comparison:
                        counts["open"] -= 1

    async def launch(session, services, api, spec, principal, name, **kwargs):
        """Pause admitted comparisons before returning a normal route refusal."""
        if spec.analysis_ids:
            if counts["open"] >= 2:
                entered.set()
            await release.wait()
        raise plugin_runs.PluginRunRefused("test completed", code="target_missing")

    monkeypatch.setitem(api_app.dependency_overrides, get_current_user, auth)
    monkeypatch.setitem(api_app.dependency_overrides, get_session, session_dependency)
    monkeypatch.setattr(routes, "launch_plugin_run", launch)
    source_ids = [str(uuid4()), str(uuid4())]
    tasks = [
        asyncio.create_task(
            _launch(client, analysis_ids=source_ids, baseline_analysis_id=source_ids[0])
        )
        for _ in range(5)
    ]
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert counts == {"auth": 2, "session": 2, "sql": 4, "open": 2, "peak": 2}
        ordinary = await asyncio.wait_for(_launch(client, job_ids=[uuid4()]), 2)
        assert ordinary.status_code == 404
        assert counts["auth"] == 3
        tasks[-1].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[-1]
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert counts["open"] == 0
    assert counts["peak"] == 2
    assert (
        counts["auth"] == 5
    )  # Four comparisons and the ordinary request; one waiter cancelled.
    retry = await asyncio.wait_for(
        _launch(client, analysis_ids=source_ids, baseline_analysis_id=source_ids[0]), 2
    )
    assert retry.status_code == 404


async def test_comparison_auth_refusals_release_slots_before_launch(
    client, api_app, monkeypatch
) -> None:
    """Repeated authentication refusals cannot leak either admission slot."""
    import asyncio
    from uuid import uuid4

    from ge_api.comparison_limits import comparison_admission_slots
    from ge_api.deps import get_session

    async def unauthenticated(headers):
        """An identity provider refuses a missing or invalid credential."""
        return None

    async def forbidden_session():
        """Unauthenticated requests must never reach the route session."""
        raise AssertionError("unauthenticated launch opened its route session")

    monkeypatch.setattr(
        api_app.state.services.identity, "authenticate", unauthenticated
    )
    monkeypatch.setitem(api_app.dependency_overrides, get_session, forbidden_session)
    source_ids = [str(uuid4()), str(uuid4())]
    for _ in range(3):
        response = await asyncio.wait_for(
            client.post(
                "/analyses/launch",
                json={
                    "analysis_ids": source_ids,
                    "baseline_analysis_id": source_ids[0],
                },
            ),
            2,
        )
        assert response.status_code == 401
    slots = comparison_admission_slots()
    for _ in range(2):
        await asyncio.wait_for(slots.acquire(), 2)
    slots.release()
    slots.release()


@pytest.mark.parametrize(
    "source_kind,target_kind",
    [
        ("jobs", "jobs"),
        ("round", "round"),
        ("run_group", "jobs"),
        ("jobs", "run_group"),
    ],
)
async def test_recommendation_followups_refuse_unsupported_target_aliases(
    client,
    session,
    users,
    api_app,
    two_publications,  # noqa: F811
    source_kind,
    target_kind,
) -> None:
    """Only distinct run groups can supply and evaluate recommendation context."""
    from test_dataset_reads_api import _stored_round

    from ge_api.db.tables import AnalysisJob

    await _set_up(client)
    group = await _custom_run_group(session, OWNER)
    job = await _job(session, OWNER)
    stored = await _stored_round(session, two_publications["alpha"])
    previous = Analysis(
        target_kind=source_kind,
        group_id=group.group_id if source_kind == "run_group" else None,
        round_id=stored.round_id if source_kind == "round" else None,
        round_revision=stored.revision if source_kind == "round" else None,
        producer="run-analysis@0.4.0",
        submitted_by=OWNER,
        status="ready",
        manifest_digest=await _recommendations_manifest(api_app),
        file_count=1,
        unpacked_bytes=10,
    )
    session.add(previous)
    await session.flush()
    if source_kind == "jobs":
        session.add(AnalysisJob(analysis_id=previous.analysis_id, job_id=job.job_id))
    await session.commit()
    target = {
        "jobs": {"job_ids": [job.job_id]},
        "round": {"round_id": stored.round_id},
        "run_group": {"group_id": group.group_id},
    }[target_kind]
    before = await _counts(session)
    response = await _launch(
        client, previous_analysis_id=previous.analysis_id, **target
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "same_run"
    assert "distinct run groups" in response.json()["detail"]["message"]
    assert await _counts(session) == before


async def test_comparison_admission_counts_encoded_snapshot_and_metadata(
    client, session, users, api_app, monkeypatch
):
    """Escaping and metadata count against the admission budget."""
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    await _set_up(client)
    storage = api_app.state.services.storage
    entries = []
    for path, content in {
        "SUMMARY.md": '"' * 300,
        "metrics.json": '{"schema":1,"extractor_version":1,"executions":[]}',
        "recommendations.json": '{"suggestions":[]}',
    }.items():
        raw = content.encode()
        stored = await storage.put_bytes(raw)
        entries.append(LayerEntry(path, stored.digest, len(raw)))
    manifest = await storage.put_bytes(encode_layer_manifest(entries))
    sources = []
    for _ in range(2):
        row = Analysis(
            target_kind="run_group",
            group_id=(await _custom_run_group(session, OWNER)).group_id,
            submitted_by=OWNER,
            producer="run-analysis@0.4.0",
            agent="codex",
            status="ready",
            manifest_digest=manifest.digest,
            file_count=3,
            unpacked_bytes=sum(e.size for e in entries),
        )
        session.add(row)
        await session.flush()
        sources.append(str(row.analysis_id))
    await session.commit()
    assert 2 * sum(e.size for e in entries) < 1500
    monkeypatch.setattr(plugin_runs, "MAX_COMPARISON_INPUT_BYTES", 1500)
    before = await _counts(session)
    response = await _launch(
        client, analysis_ids=sources, baseline_analysis_id=sources[0]
    )
    assert response.status_code == 404, response.text
    assert "comparison inputs exceed" in response.json()["detail"]["message"]
    assert await _counts(session) == before


@pytest.mark.parametrize(
    "metrics",
    [
        '{"schema":',
        '{"schema":2,"extractor_version":1,"executions":[]}',
        '{"schema":1,"extractor_version":2,"executions":[]}',
        '{"schema":1,"extractor_version":1,"executions":{}}',
    ],
)
async def test_comparison_rejects_invalid_metrics_before_queueing(
    client, session, users, api_app, metrics
):
    """Malformed and unsupported retained reports cannot create a comparison launch."""
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    await _set_up(client)
    storage = api_app.state.services.storage
    sources = []
    for content in ('{"schema":1,"extractor_version":1,"executions":[]}', metrics):
        entries = []
        for path, text in {
            "SUMMARY.md": "# Analysis",
            "metrics.json": content,
            "recommendations.json": '{"suggestions":[]}',
        }.items():
            raw = text.encode()
            blob = await storage.put_bytes(raw)
            entries.append(LayerEntry(path, blob.digest, len(raw)))
        manifest = await storage.put_bytes(encode_layer_manifest(entries))
        source = Analysis(
            target_kind="run_group",
            group_id=(await _custom_run_group(session, OWNER)).group_id,
            submitted_by=OWNER,
            producer="run-analysis@0.4.0",
            agent="codex",
            status="ready",
            manifest_digest=manifest.digest,
            file_count=3,
            unpacked_bytes=sum(entry.size for entry in entries),
        )
        session.add(source)
        await session.flush()
        sources.append(str(source.analysis_id))
    await session.commit()
    before = await _counts(session)
    response = await _launch(
        client, analysis_ids=sources, baseline_analysis_id=sources[0]
    )
    assert response.status_code == 404, response.text
    assert response.json()["detail"]["code"] == "target_missing"
    assert "unsupported comparison metrics" in response.json()["detail"]["message"]
    assert await _counts(session) == before
