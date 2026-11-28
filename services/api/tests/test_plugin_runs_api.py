"""In-app plugin runs: an admin sets who may launch a plugin and which CLI, model and
credential it runs with, and a launch queues an analysis for the worker, no job."""

from __future__ import annotations

import asyncio
import io
import json
import os
import zipfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_analyses_api import OWNER, STRANGER, _custom_run_group, _job
from test_analysis_input_privacy import _make_private, _purge
from test_dataset_reads_api import two_publications  # noqa: F401  (fixture)

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import Analysis, JobSubmission, PluginRunGatewayRoute, Trial
from ge_api.services import plugin_runs
from ge_api.services.jobs import OwnKeyPrice
from ge_api.testing import as_user
from ge_core.models.credential import CredentialProvider
from ge_core.models.model_shapes import login_deployment_alias
from ge_core.ports.model_gateway import CatalogModel, ModelPrice
from ge_core.ports.runner import RunStatus
from ge_core.run_plugins import DEFAULT_ROLE

ADMIN = "dev-admin"
DEV = "dev-dev"
LAB = "dev-lab"
OPENAI_KEY = "sk-proj-" + "Lb4Rt8v" * 7
OPENROUTER_KEY = "sk-or-v1-production-shaped-A9x_Kd3Qw8Ex2mQw8Ex2m"
ANTHROPIC_KEY = "sk-ant-api03-" + "A9x_Kd3Qw8Ex2m" * 3
AGY_TOKEN = json.dumps(
    {
        "token": {
            "access_token": "fake-plugin-access",
            "refresh_token": "fake-plugin-refresh",
            "token_type": "Bearer",
            "expiry": "2099-01-01T00:00:00Z",
        },
        "auth_method": "fake",
        "id_token": "fake.id.token",
    }
)
#: A `grok login` session file, every field as grok 1.0.62 wrote it (probed 2026-10-18).
GROK_SESSION = json.dumps(
    {
        "https://auth.x.ai::b1a00492-073a-47ea-816f-4c329264a828": {
            "key": "eyJhbGciOiJSUzI1NiJ9.eyJleHAiOjQxMDI0NDQ4MDB9.sig",
            "auth_mode": "oidc",
            "create_time": "2026-10-18T23:02:20.040311Z",
            "user_id": "41fa0659-a97e-433f-b31c-892af80ce3c2",
            "email": "someone@example.com",
            "first_name": "Someone",
            "profile_image_asset_id": "users/41fa0659/profile-picture.webp",
            "principal_type": "User",
            "principal_id": "41fa0659-a97e-433f-b31c-892af80ce3c2",
            "team_id": "dd267197-2536-41a4-8d27-4850fa70c302",
            "coding_data_retention_opt_out": True,
            "refresh_token": "rt-plugin-86-characters",
            "expires_at": "2099-01-01T00:00:00Z",
            "oidc_issuer": "https://auth.x.ai",
            "oidc_client_id": "b1a00492-073a-47ea-816f-4c329264a828",
        }
    },
    indent=2,
)
#: The CLIs each kind of plugin offers: every run row, or only the conversation ones.
ONE_SHOT_CLIS = ["codex", "antigravity-cli", "claude-code", "grok-build"]
CONVERSATION_CLIS = ["codex", "antigravity-cli", "claude-code"]
NATIVE_PICKS = [
    ("claude-code", "anthropic", "api_key", ANTHROPIC_KEY, "claude-sonnet-5-5"),
    (
        "antigravity-cli",
        "antigravity",
        "oauth_subscription",
        AGY_TOKEN,
        "gemini-4-argon",
    ),
]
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
    kind: str = "api_key",
    label: str | None = None,
) -> str:
    """A native credential *user* saved."""
    response = await client.post(
        "/settings/credentials",
        json={
            "provider": provider,
            "kind": kind,
            "label": label or f"{provider}_key",
            "secret": secret,
        },
        headers=as_user(user),
    )
    assert response.status_code == 201, response.text
    return response.json()["credential_id"]


@pytest.fixture(autouse=True)
def _deployment_has_its_gateway(api_app, monkeypatch) -> None:  # noqa: ANN001
    """The deployment has its gateway, which every API-key run must go through."""
    _with_gateway(api_app, monkeypatch)


async def _save(client, credential_id: str, launch: str = "everyone", **pick):  # noqa: ANN001, ANN003, ANN202
    """PUT the admin's run-analysis settings."""
    return await client.put(
        "/settings/plugins/run-analysis",
        json={"launch": launch, **CODEX_PICK, **pick, "credential_id": credential_id},
        headers=as_user(ADMIN),
    )


async def _own_pick(
    client,  # noqa: ANN001
    user: str = OWNER,
    plugin: str = "run-analysis",
    credential_id: str | None = None,
) -> str:
    """*user* saves their own codex pick for *plugin*; its credential's id."""
    credential_id = credential_id or await _credential(client, user)
    own = await client.put(
        f"/settings/plugins/mine/{plugin}",
        json={**CODEX_PICK, "credential_id": credential_id},
        headers=as_user(user),
    )
    assert own.status_code == 200, own.text
    return credential_id


async def _own_credential(client, user: str = OWNER) -> str:  # noqa: ANN001
    """The credential of *user*'s saved run-analysis pick."""
    listed = await client.get("/settings/plugins/mine", headers=as_user(user))
    [card] = [item for item in listed.json() if item["plugin"] == "run-analysis"]
    return card["credential_id"]


async def _set_up(
    client,  # noqa: ANN001
    launch: str = "everyone",
    launcher: str | None = OWNER,
) -> str:
    """The admin's codex settings for run-analysis on their own OpenAI key, whose id is
    returned, and on Everyone the *launcher*'s own pick on a key of theirs."""
    credential_id = await _credential(client)
    saved = await _save(client, credential_id, launch)
    assert saved.status_code == 200, saved.text
    if launch == "everyone" and launcher is not None:
        await _own_pick(client, launcher)
    return credential_id


async def _launch(client, user: str = OWNER, **target):  # noqa: ANN001, ANN003
    """POST /analyses/launch for one target."""
    body = {key: str(value) for key, value in target.items()}
    for key in ("job_ids", "analysis_ids", "trial_ids"):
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


async def test_the_graph_runner_is_refused_for_a_plugin_with_no_graph(
    client, session, users
) -> None:
    """A plugin whose skill folder holds no `langgraph.json` cannot pick the runner,
    and its card does not offer it, since the run would stop on the missing config."""
    credential_id = await _set_up(client)

    refused = await _save(client, credential_id, agent="langgraph", model="fixture")
    listed = await client.get("/settings/plugins", headers=as_user(ADMIN))

    assert refused.status_code == 422, refused.text
    assert "langgraph cannot run plugins yet" in refused.json()["detail"]
    clis = {row["plugin"]: row["clis"] for row in listed.json()}
    assert "langgraph" not in clis["run-analysis"]
    assert "langgraph" in clis["alert-triage"]


async def test_launch_options_follow_the_admins_switch(client, session, users) -> None:
    """Unset reads not picked; then everyone may launch, admins only, or nobody."""
    unset = await _options(client)
    credential_id = await _set_up(client)
    everyone = await _options(client)
    states = {}
    for launch in ("admins", "off"):
        await _save(client, credential_id, launch)
        states[launch] = (await _options(client), await _options(client, ADMIN))

    assert unset == "not_picked"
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
    """The analysis is the launcher's, queued with their CLI and model and stamped with
    this stack's deployment; nothing is submitted to a run lane."""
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
    plugin = plugin_runs.load("run-analysis")
    assert body["file_count"] is None
    assert body["producer"] == f"run-analysis@{plugin.version}"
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
    """Not picked or admins only: each refusal names its code and queues nothing."""
    group_id = (await _custom_run_group(session, OWNER)).group_id
    before = await _counts(session)
    unset = await _launch(client, group_id=group_id)
    await _set_up(client, launch="admins")
    admins_only = await _launch(client, group_id=group_id)

    assert (unset.status_code, unset.json()["detail"]["code"]) == (409, "not_picked")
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
    rows = {row["plugin"]: row for row in listed.json()}
    assert list(rows) == [
        "alert-triage",
        "benchmark-builder",
        "code-review",
        "open-code-review",
        "run-analysis",
        "task-qa",
        "trace-to-skill",
    ]
    assert [name for name, row in rows.items() if row["external"]] == [
        "code-review",
        "open-code-review",
    ]
    assert rows["benchmark-builder"]["conversational"] is True
    assert rows["task-qa"]["conversational"] is True
    assert rows["task-qa"]["launch"] == "admins"
    assert (rows["run-analysis"]["launch"], rows["run-analysis"]["clis"]) == (
        "everyone",
        ONE_SHOT_CLIS,
    )


async def test_settings_take_only_a_cli_that_runs_plugins_on_a_credential_it_can_use(
    client, session, users
) -> None:
    """A CLI with no run instructions, a run-form-only field and a key the gateway
    cannot call are refused, and nothing is saved."""
    openai = await _credential(client)
    google = await _credential(
        client, provider="google", secret="AIza" + "Sy" * 17 + "k"
    )

    unsupported = await _save(client, openai, agent="agy", model="fixture")
    uncallable = await _save(client, google)
    gateway = await client.put(
        "/settings/plugins/run-analysis",
        json={**CODEX_PICK, "credential_id": openai, "gateway": "litellm"},
        headers=as_user(ADMIN),
    )
    listed = await client.get("/settings/plugins", headers=as_user(ADMIN))

    assert (unsupported.status_code, unsupported.json()["detail"]) == (
        422,
        "agy cannot run plugins yet; choose codex, antigravity-cli, claude-code, "
        "grok-build",
    )
    assert uncallable.status_code == 422, uncallable.text
    assert "gateway cannot call Google" in uncallable.json()["detail"]
    assert gateway.status_code == 422
    assert listed.json()[0]["agent"] is None


async def test_a_saved_pick_reads_back_as_saved(client, session, users) -> None:
    """The settings keep the CLI, the model the catalog checks, the CLI's own model id,
    the effort and the credential, and nothing a run lane used."""
    credential_id = await _set_up(client)

    read = next(
        row
        for row in (
            await client.get("/settings/plugins", headers=as_user(ADMIN))
        ).json()
        if row["plugin"] == "run-analysis"
    )

    assert {key: read[key] for key in (*CODEX_PICK, "credential_id")} == {
        **CODEX_PICK,
        "credential_id": credential_id,
    }
    assert read["gateway"] is None
    assert not {"exact", "harness_version", "compaction"} & set(read)


async def test_a_cross_provider_pick_reads_back_as_a_gateway_route(
    client, session, users
) -> None:
    """A key that is not the harness's own provider's reopens as the gateway route the
    picker offered, on both the save's answer and the list."""
    openai = await _credential(client)

    saved = await _save(client, openai, agent="claude-code", model="openai/gpt-6-luna")
    listed = next(
        row
        for row in (
            await client.get("/settings/plugins", headers=as_user(ADMIN))
        ).json()
        if row["plugin"] == "run-analysis"
    )

    assert saved.status_code == 200, saved.text
    assert saved.json()["gateway"] == "litellm"
    assert listed["gateway"] == "litellm"


async def test_operator_cancels_private_analysis_without_read_access(
    client, session, users
) -> None:
    """An admin can stop private plugin spending without receiving its metadata."""
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    analysis_id = (await _launch(client, group_id=group_id)).json()["analysis_id"]
    row = await session.get(Analysis, UUID(analysis_id))
    row.owner_only = True
    await session.commit()
    path = f"/analyses/{analysis_id}"
    assert (await client.get(path, headers=as_user(ADMIN))).status_code == 404
    denied = await client.post(path + "/operator-cancel", headers=as_user(OWNER))
    assert denied.status_code == 403
    response = await client.post(path + "/operator-cancel", headers=as_user(ADMIN))
    assert response.status_code == 202, response.text
    assert response.json() == {"accepted": True}
    await session.refresh(row)
    assert row.status == "cancelled"
    assert row.ended_at is not None
    assert (await client.get(path, headers=as_user(ADMIN))).status_code == 404


async def test_a_launch_over_a_private_run_is_stamped_and_stays_stamped_after_purge(
    client, session, users
) -> None:
    """The launch stamps a report over a private run owner-only before staging, and a
    purge of that run leaves the stamp, so only its writer reads it."""
    await _set_up(client)
    job, _ = await _two_model_job(session)
    await _make_private(session, job.job_id)

    launched = await _launch(client, job_ids=[job.job_id])

    assert launched.status_code == 201, launched.text
    row = await session.get(Analysis, UUID(launched.json()["analysis_id"]))
    assert row is not None
    assert row.owner_only is True
    path = f"/analyses/{row.analysis_id}"
    assert (await client.get(path, headers=as_user(STRANGER))).status_code == 404
    await _purge(session, job.job_id)
    await session.refresh(row)
    assert row.owner_only is True
    assert (await client.get(path, headers=as_user(ADMIN))).status_code == 404
    assert (await client.get(path, headers=as_user(OWNER))).status_code == 200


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


async def _two_model_job(session, owner: str = OWNER):  # noqa: ANN001, ANN202
    """One task's job of a two-model run: each target slot is a trial in the job."""
    from uuid import uuid4

    from ge_api.db.tables import Job, Trial
    from ge_core.models.market import CredentialSource

    job = await _job(session, owner)
    session.add(Job(job_id=job.job_id, n_total_trials=2))
    await session.flush()
    trials = [
        Trial(
            trial_id=uuid4(),
            job_id=job.job_id,
            trial_name=f"widget__{model}",
            trial_uri=f"file:///never/{model}",
            task_name="acme/widget",
            agent_name="codex",
            model_name=model,
            model_provider="openai",
            submitted_by=owner,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
        )
        for model in ("gpt-6-luna", "gpt-6-astra")
    ]
    session.add_all(trials)
    await session.commit()
    return job, trials


async def test_a_launch_narrowed_to_one_models_trials_keeps_that_trial_set(
    client, session, users
) -> None:
    """A row of a multi-model run launches on its own trials: the set is stored and
    read back, and a second click on that exact set returns the queued launch."""
    await _set_up(client)
    job, (luna, astra) = await _two_model_job(session)

    first = await _launch(client, job_ids=[job.job_id], trial_ids=[luna.trial_id])
    again = await _launch(client, job_ids=[job.job_id], trial_ids=[luna.trial_id])
    other = await _launch(client, job_ids=[job.job_id], trial_ids=[astra.trial_id])
    listed = await client.get(
        "/analyses", params={"job_id": str(job.job_id)}, headers=as_user(OWNER)
    )

    assert first.status_code == 201, first.text
    assert first.json()["trial_ids"] == [str(luna.trial_id)]
    assert again.json()["analysis_id"] == first.json()["analysis_id"]
    assert other.json()["analysis_id"] != first.json()["analysis_id"]
    assert {(a["analysis_id"], tuple(a["trial_ids"])) for a in listed.json()} == {
        (first.json()["analysis_id"], (str(luna.trial_id),)),
        (other.json()["analysis_id"], (str(astra.trial_id),)),
    }


async def test_a_narrowed_launch_refuses_a_trial_outside_its_jobs(
    client, session, users
) -> None:
    """A trial from another job, or a named job none of the trials belong to, is a
    target the launcher did not name; nothing is queued."""
    await _set_up(client)
    job, (luna, _) = await _two_model_job(session)
    elsewhere, (stray, _) = await _two_model_job(session)
    before = await _counts(session)

    outside = await _launch(client, job_ids=[job.job_id], trial_ids=[stray.trial_id])
    uncovered = await _launch(
        client, job_ids=[job.job_id, elsewhere.job_id], trial_ids=[luna.trial_id]
    )
    no_jobs = await _launch(client, group_id=uuid4(), trial_ids=[luna.trial_id])

    assert outside.status_code == 404, outside.text
    assert uncovered.status_code == 404, uncovered.text
    assert no_jobs.status_code == 422, no_jobs.text
    assert await _counts(session) == before


async def test_a_revoked_credential_is_refused_and_queues_nothing(
    client, session, users
) -> None:
    """The admin's credential is checked before a run is queued; the launcher hears
    a fixed message."""
    from datetime import UTC, datetime

    from ge_api.db.tables import UserCredential

    await _set_up(client)
    credential_id = await _own_credential(client)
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

    await _set_up(client)
    credential_id = await _own_credential(client)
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


async def _queued_run(client, session) -> tuple[UUID, str]:
    """The owner's custom group, and a queued run of it."""
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    return group_id, (await _launch(client, group_id=group_id)).json()["analysis_id"]


async def test_a_cancel_tells_the_runs_workflow_at_once(
    client, api_app, session, users
) -> None:
    """Marking the row alone left a stage reading trials for minutes after a cancel;
    the workflow hears it as soon as the row says so, on both routes."""
    cancelled: list[str] = []

    async def cancel(*, workflow_id: str) -> None:
        cancelled.append(workflow_id)

    api_app.state.workflow_canceller = cancel
    group_id, first = await _queued_run(client, session)
    answer = await client.post(f"/analyses/{first}/cancel", headers=as_user(OWNER))

    assert answer.status_code == 202, answer.text
    assert cancelled == [f"plugin-run/{first}"]

    second = (await _launch(client, group_id=group_id)).json()["analysis_id"]
    again = await client.post(
        f"/analyses/{second}/operator-cancel", headers=as_user(ADMIN)
    )

    assert again.status_code == 202, again.text
    assert cancelled == [f"plugin-run/{first}", f"plugin-run/{second}"]


async def test_a_cancel_stands_when_temporal_cannot_be_reached(
    client, api_app, session, users
) -> None:
    """The row is the record: with no workflow to tell, a run stops at its next step."""

    async def down(*, workflow_id: str) -> None:
        raise ConnectionError(workflow_id)

    api_app.state.workflow_canceller = down
    _, analysis_id = await _queued_run(client, session)
    answer = await client.post(
        f"/analyses/{analysis_id}/cancel", headers=as_user(OWNER)
    )

    assert answer.status_code == 202, answer.text
    assert answer.json()["status"] == "cancelled"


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
    await _set_up(client)
    await _own_pick(
        client, plugin="second-analysis", credential_id=await _own_credential(client)
    )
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
    await _own_pick(client, LAB)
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
    await _set_up(client, "admins")
    job = await _job(session, OWNER)
    before = await _counts(session)

    launched = await _launch(client, DEV, job_ids=[job.job_id])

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
    from ge_api.db.tables import PluginSettings, User, UserPluginPick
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
            user_id=OWNER,
            provider=CredentialProvider.OPENAI,
            kind=CredentialKind.API_KEY,
            label="analysis",
            secret=OPENAI_KEY,
            salt="plugin-race",
        )
        session.add(PluginSettings(plugin="run-analysis", launch=PluginLaunch.EVERYONE))
        session.add(
            UserPluginPick(
                user_id=OWNER,
                plugin="run-analysis",
                role=DEFAULT_ROLE,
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
                # Only its presence is read: the key's price is `_with_gateway`'s stub.
                catalogs=object(),  # type: ignore[arg-type]
            )
            return analysis.analysis_id

    first, second = await asyncio.gather(click(), click())
    async with sessions() as session:
        queued = await session.scalar(sa.select(sa.func.count()).select_from(Analysis))

    assert first == second
    assert queued == 1


async def _committed_launcher(
    isolated_engine, api_app, monkeypatch, submitters: tuple[str, ...]
) -> tuple[Any, list[Any], Any, Any]:
    """An Admins card on one key, a source job per submitter, and a launch that commits
    as one request does; returns the sessions, sources, key and that launch."""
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
    roles = {ADMIN: Role.ADMIN, DEV: Role.DEV}
    async with sessions() as session, session.begin():
        session.add_all(
            [
                User(user_id=name, role=role, is_active=True)
                for name, role in roles.items()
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
            salt="plugin-probe-lock",
        )
        session.add(
            PluginSettings(
                plugin="run-analysis",
                launch=PluginLaunch.ADMINS,
                agent="codex",
                model="openai/gpt-6-luna",
                picked_model="gpt-6-luna",
                credential_id=credential.credential_id,
            )
        )
        sources = [
            JobSubmission(
                harbor_job_config={}, submitted_by=name, status=RunStatus.SUCCEEDED
            )
            for name in submitters
        ]
        session.add_all(sources)

    async def admits(session, **_):  # noqa: ANN001, ANN202
        """The credential's live catalog admits the model."""
        return {}

    monkeypatch.setattr(plugin_runs, "validate_models_for_selected_credential", admits)

    async def launch(user: str, source: Any) -> UUID:
        """One launch in its own transaction, as one request runs it."""
        async with sessions() as session, session.begin():
            analysis = await plugin_runs.launch_plugin_run(
                session,
                services,
                get_api_settings(),
                target_spec(round_id=None, group_id=None, job_ids=[source.job_id]),
                Principal(user_id=user, role=roles[user]),
                "run-analysis",
                catalogs=object(),  # type: ignore[arg-type]
            )
            return analysis.analysis_id

    return sessions, sources, credential, launch


@pytest.mark.parametrize("holder", [DEV, ADMIN], ids=["own-run", "anothers-run"])
async def test_a_rejected_key_is_revoked_while_a_queued_run_spends_it(
    isolated_engine, api_app, monkeypatch, holder: str
) -> None:
    """A launch locks no queued run it does not return, so its probe's rejection revokes
    the key and cancels the queued run at once, whoever launched that run."""
    from ge_api.db.tables import UserCredential
    from ge_api.services import credentials as credentials_module
    from ge_core.credentials.live_probe import ProbeResult, ProbeVerdict

    sessions, sources, credential, launch = await _committed_launcher(
        isolated_engine, api_app, monkeypatch, (holder, DEV)
    )
    queued_id = await launch(holder, sources[0])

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
    # A hang guard: a revocation that waited on the launch's own lock never returns.
    async with asyncio.timeout(30):
        with pytest.raises(plugin_runs.PluginRunRefused):
            await launch(DEV, sources[1])

    async with sessions() as session:
        stored = await session.get(UserCredential, credential.credential_id)
        queued = await session.get(Analysis, queued_id)
        assert stored is not None and queued is not None
        assert stored.revoked_at is not None
        assert queued.status == "cancelled"


@pytest.mark.parametrize("cancelled", [True, False], ids=["cancelled", "released"])
async def test_a_relaunch_reads_its_queued_run_again_under_the_lock(
    isolated_engine, api_app, monkeypatch, cancelled: bool
) -> None:
    """A cancel that commits after the unlocked read makes the relaunch queue a new run;
    a lock released with the run still queued returns it."""
    sessions, sources, _credential, launch = await _committed_launcher(
        isolated_engine, api_app, monkeypatch, (DEV,)
    )
    queued_id = await launch(DEV, sources[0])

    locking = asyncio.Event()

    def sees_the_lock(_conn, _cursor, statement: str, *_rest) -> None:  # noqa: ANN001
        """Note the relaunch reaching for the queued run's row lock."""
        if "FROM analyses" in statement and "FOR UPDATE" in statement:
            locking.set()

    async with sessions() as holder, holder.begin():
        held = await holder.get(Analysis, queued_id, with_for_update=True)
        assert held is not None
        if cancelled:
            held.status = AnalysisStatus.CANCELLED
            await holder.flush()
        engine = isolated_engine.sync_engine
        sa.event.listen(engine, "before_cursor_execute", sees_the_lock)
        try:
            relaunch = asyncio.create_task(launch(DEV, sources[0]))
            async with asyncio.timeout(30):  # a hang guard
                await locking.wait()
        finally:
            sa.event.remove(engine, "before_cursor_execute", sees_the_lock)
    again = await relaunch

    async with sessions() as session:
        runs = await session.scalar(sa.select(sa.func.count()).select_from(Analysis))
        returned = await session.get(Analysis, again)
    assert returned is not None and returned.status == "queued"
    assert (again != queued_id, runs) == ((True, 2) if cancelled else (False, 1))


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
    """Codex security (PR 827): revoking the credential after a bad launch cancels the
    analyses that hold it (the worker suite stops a running one)."""
    await _set_up(client)
    credential_id = await _own_credential(client)
    job = await _job(session, OWNER)
    launched = await _launch(client, job_ids=[job.job_id])
    assert launched.status_code == 201, launched.text

    revoked = await client.delete(
        f"/settings/credentials/{credential_id}", headers=as_user(OWNER)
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
    await _set_up(client)
    credential_id = await _own_credential(client)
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
    await _set_up(client)
    credential_id = await _own_credential(client)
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

    await _set_up(client, "admins")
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

    refused = await _launch(client, DEV, job_ids=[job.job_id])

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


@pytest.fixture
def run_files(api_app, tmp_path):  # noqa: ANN001, ANN201
    """The bucket's named objects as a local folder, for the run-files routes."""
    from ge_api.plugin_run_files import plugin_run_files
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


async def test_an_admin_refused_a_report_is_refused_its_runs_files(
    client, session, users, run_files
) -> None:
    """A run's kept files hold what its report read, so an admin the report refuses
    neither lists the run nor reads its files or archive."""
    await _set_up(client)
    job, _trials = await _two_model_job(session)
    launched = await _launch(client, job_ids=[job.job_id])
    assert launched.status_code == 201, launched.text
    analysis_id = launched.json()["analysis_id"]
    await run_files.write(f"plugin-runs/{analysis_id}/result.json", b"{}")
    await _make_private(session, job.job_id)
    base = f"/settings/plugins/runs/{analysis_id}"

    report = await client.get(f"/analyses/{analysis_id}", headers=as_user(ADMIN))
    listed = await client.get(
        "/settings/plugins/run-analysis/runs", headers=as_user(ADMIN)
    )
    files = await client.get(f"{base}/files", headers=as_user(ADMIN))
    one = await client.get(f"{base}/files/result.json", headers=as_user(ADMIN))
    archive = await client.get(f"{base}/archive", headers=as_user(ADMIN))

    assert report.status_code == 404, report.text
    assert analysis_id not in [run["analysis_id"] for run in listed.json()]
    assert (files.status_code, one.status_code, archive.status_code) == (404, 404, 404)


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


@pytest.mark.parametrize(
    "plugin_name",
    ["benchmark-builder", "run-analysis", "task-qa", "trace-to-skill"],
)
@pytest.mark.parametrize("harness,provider,kind,secret,model", NATIVE_PICKS)
async def test_native_plugin_settings_use_its_own_credential(
    client, session, users, plugin_name, harness, provider, kind, secret, model
):
    """Every plugin retains its native harness, model, effort and credential."""
    credential = await _credential(client, provider=provider, secret=secret, kind=kind)
    saved = await client.put(
        f"/settings/plugins/{plugin_name}",
        json={
            "launch": "admins",
            "agent": harness,
            "model": f"{provider}/{model}",
            "picked_model": model,
            "credential_id": credential,
            "agent_options": {"reasoning_effort": "high"},
        },
        headers=as_user(ADMIN),
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["agent"] == harness
    assert saved.json()["clis"] == (
        CONVERSATION_CLIS
        if plugin_name in {"benchmark-builder", "task-qa"}
        else ONE_SHOT_CLIS
    )
    assert saved.json()["picked_model"] == model

    assert saved.json()["credential_id"] == credential
    assert saved.json()["agent_options"] == {"reasoning_effort": "high"}


async def test_grok_build_runs_one_shot_plugins_on_a_grok_sign_in(
    client, session, users
):
    """A grok sign-in runs the one-shot plugins on grok-build; Task QA, which needs a
    conversation adapter grok does not have, still refuses it."""
    credential = await _credential(
        client, provider="xai", secret=GROK_SESSION, kind="oauth_subscription"
    )
    pick = {
        "launch": "admins",
        "agent": "grok-build",
        "model": "xai/grok-4.7-build",
        "picked_model": "grok-4.7-build",
        "credential_id": credential,
        "agent_options": {"reasoning_effort": "high"},
    }
    saved = {
        name: await client.put(
            f"/settings/plugins/{name}", json=pick, headers=as_user(ADMIN)
        )
        for name in ("run-analysis", "trace-to-skill", "task-qa")
    }
    listed = await client.get("/settings/plugins", headers=as_user(ADMIN))

    for name in ("run-analysis", "trace-to-skill"):
        assert saved[name].status_code == 200, saved[name].text
        assert saved[name].json()["agent"] == "grok-build"
        assert saved[name].json()["picked_model"] == "grok-4.7-build"
    assert (saved["task-qa"].status_code, saved["task-qa"].json()["detail"]) == (
        422,
        "grok-build cannot run plugins yet; choose codex, antigravity-cli, claude-code",
    )
    assert {row["plugin"]: row["clis"] for row in listed.json()} == {
        "alert-triage": [*ONE_SHOT_CLIS, "langgraph"],
        "benchmark-builder": CONVERSATION_CLIS,
        # An external card's one role narrows these to the CLIs its runner drives.
        "code-review": ONE_SHOT_CLIS,
        "open-code-review": ONE_SHOT_CLIS,
        "run-analysis": ONE_SHOT_CLIS,
        "task-qa": CONVERSATION_CLIS,
        "trace-to-skill": ONE_SHOT_CLIS,
    }


async def test_conversational_settings_refuse_missing_adapter(
    client, session, users, monkeypatch
):
    """A one-shot CLI is not advertised or admitted as a conversation adapter."""
    from ge_core.conversation import CONVERSATION_HARNESSES

    monkeypatch.delitem(CONVERSATION_HARNESSES, "claude-code")
    credential = await _credential(client, provider="anthropic", secret=ANTHROPIC_KEY)
    listed = await client.get("/settings/plugins", headers=as_user(ADMIN))
    clis = {row["plugin"]: row["clis"] for row in listed.json()}
    assert clis["run-analysis"] == ONE_SHOT_CLIS
    assert clis["task-qa"] == ["codex", "antigravity-cli"]
    assert clis["benchmark-builder"] == clis["task-qa"]
    saved = await client.put(
        "/settings/plugins/task-qa",
        json={
            "launch": "admins",
            "agent": "claude-code",
            "model": "fixture",
            "credential_id": credential,
        },
        headers=as_user(ADMIN),
    )
    assert saved.status_code == 422
    assert (
        saved.json()["detail"]
        == "claude-code cannot run plugins yet; choose codex, antigravity-cli"
    )


async def test_private_override_cannot_use_another_users_sponsored_credential(
    client, session, users, tmp_path, monkeypatch
):
    """Sponsor consent to shipped plugins does not authorize private instructions."""
    from test_skill_overlays_api import _skills, _upload

    from ge_api.services import skill_refinement

    await _set_up(client, "admins")
    job = await _job(session, OWNER)
    job_id = job.job_id
    await session.commit()
    uploaded = await _upload(client, _skills(tmp_path / "private-skill"), user=DEV)
    overlay_id = UUID(uploaded.json()["overlay_id"])
    shipped = await _launch(client, DEV, job_ids=[job_id])
    assert shipped.status_code == 201, shipped.text
    queued = await session.get(Analysis, UUID(shipped.json()["analysis_id"]))
    queued.skill_overlay_id = overlay_id
    await session.flush()
    assert "credential owner" in await plugin_runs.queued_run_refusal(
        session, queued, "run-analysis"
    )

    async def active(*args):
        """Select the launcher's own adopted private skill."""
        return overlay_id

    queued.status = AnalysisStatus.FAILED
    await session.commit()
    monkeypatch.setattr(skill_refinement, "active_plugin_overlay", active)
    refused = await _launch(client, DEV, job_ids=[job_id])
    assert refused.status_code == 409, refused.text
    assert "credential owner" in refused.json()["detail"]["message"]


async def test_the_legacy_round_route_lists_every_published_report_by_default(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """With no `limit`, a round's list holds all its published reports, past the old
    default of 50, so the Analyze picker can offer each one."""
    from datetime import timedelta

    from test_dataset_reads_api import _stored_round

    await _set_up(client)
    stored = await _stored_round(session, two_publications["alpha"])
    launched = await _launch(client, round_id=stored.round_id)
    assert launched.status_code == 201, launched.text
    queued = await session.get(Analysis, UUID(launched.json()["analysis_id"]))
    assert queued is not None
    for n in range(51):
        session.add(
            Analysis(
                target_kind=queued.target_kind,
                round_id=queued.round_id,
                round_revision=queued.round_revision,
                membership_digest=queued.membership_digest,
                manifest_digest="sha256:" + "a" * 64,
                file_count=1,
                unpacked_bytes=1,
                producer="run-analysis@1",
                submitted_by=OWNER,
                created_at=queued.created_at - timedelta(minutes=n + 1),
            )
        )
    await session.commit()

    listed = await client.get(
        f"/rounds/{stored.round_id}/analyses", headers=as_user(OWNER)
    )

    assert listed.status_code == 200, listed.text
    assert len(listed.json()) == 51


class _GatewayLifecycle:
    """The gateway lifecycle as launch admission reads it: its id and key names."""

    gateway_id = "gateway-test"

    def secret_ref(self, job_id: UUID) -> str:
        """Where a run's key will be kept, as the real lifecycle names it."""
        return f"gateway-secret:{job_id}"


def _with_gateway(api_app, monkeypatch) -> None:  # noqa: ANN001
    """A deployment with the gateway set up; a key's live price is the jobs suites'
    concern (`admit_own_key_price`), so here it is fixed."""
    services = api_app.state.services
    api_app.state.services = replace(
        services,
        settings=services.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
        gateway_route_lifecycle=_GatewayLifecycle(),
    )

    async def price(session, catalogs, row, credential, *, model_id):  # noqa: ANN001, ANN202
        """A fresh price for any model the key names."""
        return OwnKeyPrice(
            credential_secret_ref=credential.secret_ref,
            input_cost_per_token=1e-6,
            output_cost_per_token=4e-6,
            cache_read_input_token_cost=1e-7,
            cache_creation_input_token_cost=None,
            catalog_endpoint="https://api.openai.com/v1/models",
            catalog_observed_at=datetime.now(UTC),
            model=CatalogModel(
                provider_model_id=model_id,
                harbor_model_name=f"openai/{model_id}",
                display_name=model_id,
                price=ModelPrice(
                    input_usd_per_token=Decimal("0.000001"),
                    output_usd_per_token=Decimal("0.000004"),
                    request_usd=Decimal("0.01"),
                    observed_at=datetime.now(UTC),
                ),
            ),
        )

    monkeypatch.setattr(plugin_runs, "admit_own_key_price", price)


async def test_an_api_key_launch_freezes_a_gateway_route_for_the_clis_model(
    client, api_app, session, users, monkeypatch
) -> None:
    """Where the gateway is set up, a run on an API key is routed through it: the key
    serves the CLI's own model id from the login's one entry for that model."""
    await _set_up(client)
    credential_id = await _own_credential(client)
    _with_gateway(api_app, monkeypatch)
    group_id = (await _custom_run_group(session, OWNER)).group_id

    launched = await _launch(client, group_id=group_id)

    assert launched.status_code == 201, launched.text
    analysis_id = UUID(launched.json()["analysis_id"])
    route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
    assert route is not None
    assert route.request_cost == pytest.approx(0.01)
    assert (route.model, route.cli_model, route.protocol, route.upstream_model) == (
        "openai/gpt-6-luna",
        "gpt-6-luna",
        "openai_compatible",
        "openai/gpt-6-luna",
    )
    assert route.deployment_alias == login_deployment_alias(
        UUID(credential_id), "openai/gpt-6-luna"
    )
    assert (route.key_alias, route.secret_ref, route.token_id) == (
        f"ge-job-{analysis_id}",
        f"gateway-secret:{analysis_id}",
        None,
    )


#: Pairs beyond a harness's own: (harness, provider, key, the roster's selection id the
#: page saves, the CLI's id, protocol, route model, upstream); OpenRouter's is bare.
CROSS_PROVIDER_PICKS = [
    (
        "claude-code",
        "openai",
        OPENAI_KEY,
        "openai/gpt-6-luna",
        "gpt-6-luna",
        "anthropic_compatible",
        "openai/gpt-6-luna",
        "openai/gpt-6-luna",
    ),
    (
        "claude-code",
        "openrouter",
        OPENROUTER_KEY,
        "anthropic/claude-sonnet-4.5",
        "anthropic/claude-sonnet-4.5",
        "anthropic_compatible",
        "openrouter/anthropic/claude-sonnet-4.5",
        "openrouter/anthropic/claude-sonnet-4.5",
    ),
    (
        "codex",
        "anthropic",
        ANTHROPIC_KEY,
        "anthropic/claude-sonnet-5-5",
        "claude-sonnet-5-5",
        "openai_compatible",
        "anthropic/claude-sonnet-5-5",
        "anthropic/claude-sonnet-5-5",
    ),
    (
        "codex",
        "openrouter",
        OPENROUTER_KEY,
        "anthropic/claude-sonnet-4.5",
        "anthropic/claude-sonnet-4.5",
        "openai_compatible",
        "openrouter/anthropic/claude-sonnet-4.5",
        "openrouter/anthropic/claude-sonnet-4.5",
    ),
]


@pytest.mark.parametrize(
    "agent,provider,secret,saved,cli_model,protocol,route_model,upstream",
    CROSS_PROVIDER_PICKS,
)
async def test_a_cross_provider_launch_keeps_the_harness_channel_and_the_keys_upstream(
    client,
    api_app,
    session,
    users,
    monkeypatch,
    agent,
    provider,
    secret,
    saved,
    cli_model,
    protocol,
    route_model,
    upstream,
) -> None:
    """A pick saved as the roster offers it freezes the harness's protocol, the key's
    upstream and entry, and the id the key serves, which the catalog check names so."""
    checked: list[list[str]] = []

    async def admit(session, *, models, **_):  # noqa: ANN001, ANN202
        """Record the names the catalog check was asked about."""
        checked.append(list(models))
        return {}

    monkeypatch.setattr(plugin_runs, "validate_models_for_selected_credential", admit)
    credential_id = await _credential(client, provider=provider, secret=secret)
    response = await _save(
        client, credential_id, agent=agent, model=saved, picked_model=saved
    )
    assert response.status_code == 200, response.text
    group_id = (await _custom_run_group(session, OWNER)).group_id

    launched = await _launch(client, ADMIN, group_id=group_id)

    assert launched.status_code == 201, launched.text
    analysis_id = UUID(launched.json()["analysis_id"])
    route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
    assert route is not None
    assert (
        route.provider,
        route.protocol,
        route.model,
        route.cli_model,
        route.upstream_model,
    ) == (CredentialProvider(provider), protocol, route_model, cli_model, upstream)
    assert route.deployment_alias == login_deployment_alias(
        UUID(credential_id), upstream
    )
    analysis = await session.get(Analysis, analysis_id)
    assert (analysis.model, analysis.picked_model) == (route_model, cli_model)
    assert checked == [[route_model]]


@pytest.mark.parametrize("deployment", ["no_gateway", "routing_off"])
async def test_an_api_key_launch_with_no_gateway_is_refused_not_run_direct(
    client, api_app, session, users, deployment
) -> None:
    """An API key never reaches a CLI itself: where the deployment has no gateway, or
    user-funded routing is off, the launch is refused and nothing is queued."""
    await _set_up(client)
    services = api_app.state.services
    api_app.state.services = replace(
        services,
        gateway_route_lifecycle=None
        if deployment == "no_gateway"
        else services.gateway_route_lifecycle,
        settings=services.settings.model_copy(
            update={"cheaperinference_byok_enabled": deployment != "routing_off"}
        ),
    )
    group_id = (await _custom_run_group(session, OWNER)).group_id
    before = await _counts(session)

    launched = await _launch(client, group_id=group_id)

    assert launched.status_code == 409, launched.text
    assert launched.json()["detail"]["code"] == "gateway_required"
    assert "through the gateway" in launched.json()["detail"]["message"]
    assert await _counts(session) == before


async def test_an_own_pick_on_the_platform_key_is_refused_at_the_save(
    client, session, users
) -> None:
    """A person's own pick runs on a credential of theirs: the platform key's route, a
    CLI with no credential, is refused at the save. Before, it saved and never ran."""
    await _set_up(client, launcher=None)

    saved = await client.put(
        "/settings/plugins/mine/run-analysis",
        json={**CODEX_PICK, "credential_id": None},
        headers=as_user(OWNER),
    )

    assert saved.status_code == 422, saved.text
    assert saved.json()["detail"] == plugin_runs.NO_OWN_CREDENTIAL


async def test_plugin_runs_cursor_pages_skips_unreadable_and_keeps_constant_queries(
    client, session, users
) -> None:
    """GET /settings/plugins/{name}/runs pages by cursor, skips unreadable runs,
    rejects malformed cursors, and runs constant queries from 1 to 30 runs."""
    from ge_api.analysis_targets import AnalysisTarget
    from ge_api.db.tables.task_qa import TaskQaSession

    t0 = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    group = await _custom_run_group(session, OWNER)
    digest = "sha256:" + "a" * 64
    tree = dict(manifest_digest=digest, file_count=1, unpacked_bytes=10)
    r1 = Analysis(
        target_kind=AnalysisTarget.RUN_GROUP,
        group_id=group.group_id,
        producer="alert-triage@0.2.0",
        agent="codex",
        model="openai/gpt-6",
        status=AnalysisStatus.READY,
        submitted_by=ADMIN,
        created_at=t0,
        **tree,
    )
    hidden = Analysis(
        target_kind=AnalysisTarget.RUN_GROUP,
        group_id=group.group_id,
        producer="alert-triage@0.2.0",
        agent="codex",
        model="openai/gpt-6",
        status=AnalysisStatus.READY,
        submitted_by=OWNER,
        owner_only=True,
        created_at=t0 + timedelta(minutes=1),
        **tree,
    )
    r2 = Analysis(
        target_kind=AnalysisTarget.RUN_GROUP,
        group_id=group.group_id,
        producer="alert-triage@0.2.0",
        agent="codex",
        model="openai/gpt-6",
        status=AnalysisStatus.READY,
        submitted_by=ADMIN,
        created_at=t0 + timedelta(minutes=2),
        **tree,
    )
    r3 = Analysis(
        target_kind=AnalysisTarget.RUN_GROUP,
        group_id=group.group_id,
        producer="alert-triage@0.2.0",
        agent="codex",
        model="openai/gpt-6",
        status=AnalysisStatus.READY,
        submitted_by=ADMIN,
        created_at=t0 + timedelta(minutes=3),
        **tree,
    )
    session.add_all([r1, hidden, r2, r3])
    await session.commit()

    page1 = await client.get(
        "/settings/plugins/alert-triage/runs?limit=2", headers=as_user(ADMIN)
    )
    assert page1.status_code == 200, page1.text
    rows1 = page1.json()
    assert [row["analysis_id"] for row in rows1] == [
        str(r3.analysis_id),
        str(r2.analysis_id),
    ]
    cursor = f"{rows1[-1]['created_at']}|{rows1[-1]['analysis_id']}"
    page2 = await client.get(
        f"/settings/plugins/alert-triage/runs?limit=2&cursor={cursor}",
        headers=as_user(ADMIN),
    )
    assert page2.status_code == 200, page2.text
    assert [row["analysis_id"] for row in page2.json()] == [str(r1.analysis_id)]

    for bad in (
        "not-a-cursor",
        "2026-11-20T12:00:00|" + str(r1.analysis_id),
        "0001-01-01T00:00:00%2B01:00|" + str(r1.analysis_id),
    ):
        refused = await client.get(
            f"/settings/plugins/alert-triage/runs?cursor={bad}",
            headers=as_user(ADMIN),
        )
        assert refused.status_code == 422, (bad, refused.status_code, refused.text)

    # Parity on conversations: cursor paging and 422 on bad cursor.
    sessions = [
        TaskQaSession(
            owner_id=OWNER,
            plugin="benchmark-builder",
            plugin_version="0.1.0",
            model="openai/gpt-6",
            created_at=t0 + timedelta(minutes=i),
        )
        for i in range(3)
    ]
    session.add_all(sessions)
    await session.commit()

    c1 = await client.get(
        "/settings/plugins/benchmark-builder/conversations?limit=2",
        headers=as_user(ADMIN),
    )
    assert c1.status_code == 200, c1.text
    c_rows = c1.json()
    assert [row["session_id"] for row in c_rows] == [
        str(sessions[2].session_id),
        str(sessions[1].session_id),
    ]
    c_cursor = f"{c_rows[-1]['created_at']}|{c_rows[-1]['session_id']}"
    c2 = await client.get(
        f"/settings/plugins/benchmark-builder/conversations?limit=2&cursor={c_cursor}",
        headers=as_user(ADMIN),
    )
    assert c2.status_code == 200, c2.text
    assert [row["session_id"] for row in c2.json()] == [str(sessions[0].session_id)]

    bad_c = await client.get(
        "/settings/plugins/benchmark-builder/conversations?cursor=bad",
        headers=as_user(ADMIN),
    )
    assert bad_c.status_code == 422

    # Constant query count from 1 to 30 plugin runs.
    session.add(
        Analysis(
            target_kind=AnalysisTarget.RUN_GROUP,
            group_id=group.group_id,
            producer="run-analysis@0.19.0",
            agent="codex",
            model="openai/gpt-6",
            status=AnalysisStatus.READY,
            submitted_by=ADMIN,
            created_at=t0,
            **tree,
        )
    )
    await session.commit()
    warm = await client.get(
        "/settings/plugins/run-analysis/runs?limit=51", headers=as_user(ADMIN)
    )
    assert warm.status_code == 200, warm.text

    connection = await session.connection()
    statements: list[str] = []

    def capture(_conn, _cursor, statement, _parameters, _context, _many):
        """Count SQL SELECT statements issued by GET /settings/plugins/{name}/runs."""
        if statement.lstrip().lower().startswith("select"):
            statements.append(statement)

    sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        await session.commit()
        session.expunge_all()
        statements.clear()
        res_1 = await client.get(
            "/settings/plugins/run-analysis/runs?limit=51", headers=as_user(ADMIN)
        )
        assert len(res_1.json()) == 1
        count_1 = len(statements)

        session.add_all(
            [
                Analysis(
                    target_kind=AnalysisTarget.RUN_GROUP,
                    group_id=group.group_id,
                    producer="run-analysis@0.19.0",
                    agent="codex",
                    model="openai/gpt-6",
                    status=AnalysisStatus.READY,
                    submitted_by=ADMIN,
                    created_at=t0 + timedelta(minutes=i),
                    **tree,
                )
                for i in range(1, 30)
            ]
        )
        await session.commit()
        session.expunge_all()
        statements.clear()
        res_30 = await client.get(
            "/settings/plugins/run-analysis/runs?limit=51", headers=as_user(ADMIN)
        )
        assert len(res_30.json()) == 30
        count_30 = len(statements)
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", capture)

    print(f"plugin_runs_statements: 1_run={count_1}, 30_runs={count_30}")
    assert count_30 == count_1, f"1 run={count_1}, 30 runs={count_30}"


async def test_plugin_runs_and_conversations_cursor_breaks_tied_timestamps_by_id(
    client, session, users
) -> None:
    """Rows sharing one created_at across a page boundary return in strict descending
    (created_at, id) order with no gaps or duplicates."""
    from ge_api.analysis_targets import AnalysisTarget
    from ge_api.db.tables.task_qa import TaskQaSession

    tied = datetime(2026, 11, 21, 9, 0, tzinfo=UTC)
    group = await _custom_run_group(session, OWNER)
    digest = "sha256:" + "b" * 64
    run_ids = sorted([uuid4(), uuid4(), uuid4()])
    session.add_all(
        [
            Analysis(
                analysis_id=run_id,
                target_kind=AnalysisTarget.RUN_GROUP,
                group_id=group.group_id,
                producer="alert-triage@0.2.0",
                agent="codex",
                model="openai/gpt-6",
                status=AnalysisStatus.READY,
                submitted_by=ADMIN,
                manifest_digest=digest,
                file_count=1,
                unpacked_bytes=10,
                created_at=tied,
            )
            for run_id in run_ids
        ]
    )
    conv_ids = sorted([uuid4(), uuid4(), uuid4()])
    session.add_all(
        [
            TaskQaSession(
                session_id=conv_id,
                owner_id=OWNER,
                plugin="benchmark-builder",
                plugin_version="0.1.0",
                model="openai/gpt-6",
                created_at=tied,
            )
            for conv_id in conv_ids
        ]
    )
    await session.commit()

    page1 = await client.get(
        "/settings/plugins/alert-triage/runs?limit=2", headers=as_user(ADMIN)
    )
    assert page1.status_code == 200, page1.text
    rows1 = page1.json()
    assert [row["analysis_id"] for row in rows1] == [
        str(run_ids[2]),
        str(run_ids[1]),
    ]
    cursor = f"{rows1[-1]['created_at']}|{rows1[-1]['analysis_id']}"
    page2 = await client.get(
        f"/settings/plugins/alert-triage/runs?limit=2&cursor={cursor}",
        headers=as_user(ADMIN),
    )
    assert page2.status_code == 200, page2.text
    rows2 = page2.json()
    assert [row["analysis_id"] for row in rows2] == [str(run_ids[0])]
    combined_runs = [row["analysis_id"] for row in rows1 + rows2]
    assert combined_runs == [str(run_ids[2]), str(run_ids[1]), str(run_ids[0])]

    c1 = await client.get(
        "/settings/plugins/benchmark-builder/conversations?limit=2",
        headers=as_user(ADMIN),
    )
    assert c1.status_code == 200, c1.text
    c_rows1 = c1.json()
    assert [row["session_id"] for row in c_rows1] == [
        str(conv_ids[2]),
        str(conv_ids[1]),
    ]
    c_cursor = f"{c_rows1[-1]['created_at']}|{c_rows1[-1]['session_id']}"
    c2 = await client.get(
        f"/settings/plugins/benchmark-builder/conversations?limit=2&cursor={c_cursor}",
        headers=as_user(ADMIN),
    )
    assert c2.status_code == 200, c2.text
    c_rows2 = c2.json()
    assert [row["session_id"] for row in c_rows2] == [str(conv_ids[0])]
    combined_convs = [row["session_id"] for row in c_rows1 + c_rows2]
    assert combined_convs == [str(conv_ids[2]), str(conv_ids[1]), str(conv_ids[0])]


async def test_submitter_launches_analysis_on_own_group_with_purged_job(
    client, session, users
) -> None:
    """A non-admin submitter with part of the group purged may launch a run-group
    analysis."""
    from datetime import UTC, datetime

    from run_groups_api_support import USER
    from test_custom_benchmark_rounds_api import ADMIN, STRANGER
    from test_custom_benchmark_rounds_api import _benchmark as _custom_benchmark
    from test_custom_benchmark_rounds_api import _group as _custom_group
    from test_group_void_rerun import _shared_job

    from ge_core.models.task import TaskVisibility

    await _set_up(client)
    await _own_pick(client, STRANGER)
    benchmark, tasks = await _custom_benchmark(session, count=2)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    tasks[0].visibility = TaskVisibility.BENCHMARK
    tasks[1].visibility = TaskVisibility.BENCHMARK
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    purged_job, _, _, _ = await _shared_job(
        session, group, tasks[0], rewards=(0.5,), voids=0
    )
    _live_job, _, _, _ = await _shared_job(
        session, group, tasks[1], rewards=(0.7,), voids=0
    )
    await session.commit()
    group_id = group.group_id
    await _purge(session, purged_job.job_id)

    refused = await _launch(client, user=STRANGER, group_id=group_id)
    assert refused.status_code == 404, refused.text

    lineage = await client.get(
        f"/run-groups/{group_id}/lineage", headers=as_user(OWNER)
    )
    assert lineage.status_code == 200, lineage.text
    assert lineage.json()["has_analyzable_inputs"] is True

    launched = await _launch(client, user=OWNER, group_id=group_id)

    assert launched.status_code == 201, launched.text


async def test_submitter_launch_is_refused_over_all_purged_group(
    client, session, users, tmp_path: Path
) -> None:
    """A controller's group whose every job is purged launches no empty analysis, while
    existing reports stay readable and an in-flight report upload still succeeds."""
    from test_analyses_api import GZIP, _report
    from test_analysis_input_privacy import _shared_group

    await _set_up(client)
    group_id, job_id = await _shared_group(session)
    published = await client.post(
        f"/analyses?group_id={group_id}&producer=run-analysis",
        content=_report(tmp_path / "existing"),
        headers={**as_user(OWNER), **GZIP},
    )
    assert published.status_code == 201, published.text
    existing_id = published.json()["analysis_id"]

    await _purge(session, job_id)
    before = await _counts(session)

    lineage = await client.get(
        f"/run-groups/{group_id}/lineage", headers=as_user(OWNER)
    )
    assert lineage.status_code == 200, lineage.text
    assert lineage.json()["has_analyzable_inputs"] is False

    refused = await _launch(client, user=OWNER, group_id=group_id)

    assert refused.status_code == 404, refused.text
    assert refused.json()["detail"] == {
        "code": "target_missing",
        "message": f"no run group {group_id}",
    }
    assert await _counts(session) == before

    listed = await client.get(f"/analyses?group_id={group_id}", headers=as_user(OWNER))
    assert listed.status_code == 200, listed.text
    assert [row["analysis_id"] for row in listed.json()] == [existing_id]
    opened = await client.get(f"/analyses/{existing_id}", headers=as_user(OWNER))
    assert opened.status_code == 200, opened.text

    inflight = await client.post(
        f"/analyses?group_id={group_id}&producer=run-analysis",
        content=_report(tmp_path / "inflight"),
        headers={**as_user(OWNER), **GZIP},
    )
    assert inflight.status_code == 201, inflight.text


async def test_submitter_launch_is_refused_over_another_accounts_owner_only_trial(
    client, session, users
) -> None:
    """Launching over a group holding another account's owner-only trial refuses with
    the target 404 before creating an analysis row."""
    from test_analysis_input_privacy import _shared_group
    from test_custom_benchmark_rounds_api import STRANGER

    await _set_up(client)
    group_id, job_id = await _shared_group(session)
    await session.execute(
        sa.update(Trial)
        .where(Trial.job_id == job_id)
        .values(owner_only=True, submitted_by=STRANGER)
    )
    await session.commit()
    before = await _counts(session)

    refused = await _launch(client, user=OWNER, group_id=group_id)

    assert refused.status_code == 404, refused.text
    assert refused.json()["detail"] == {
        "code": "target_missing",
        "message": f"no run group {group_id}",
    }
    assert await _counts(session) == before
