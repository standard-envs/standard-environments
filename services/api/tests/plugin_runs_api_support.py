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
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from analyses_api_support import OWNER, STRANGER, _custom_run_group, _job
from analysis_input_privacy_support import _make_private, _purge
from dataset_reads_api_support import two_publications  # noqa: F401  (fixture)

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import Analysis, JobSubmission, PluginRunGatewayRoute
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






def _stack(monkeypatch, name: str) -> None:  # noqa: ANN001
    """Make this API stack's deployment name *name*, as `GE_DEPLOYMENT_NAME` would."""
    from types import SimpleNamespace

    from ge_api.db import base

    monkeypatch.setattr(base, "get_settings", lambda: SimpleNamespace(deployment=name))


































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














async def _queued_run(client, session) -> tuple[UUID, str]:
    """The owner's custom group, and a queued run of it."""
    await _set_up(client)
    group_id = (await _custom_run_group(session, OWNER)).group_id
    return group_id, (await _launch(client, group_id=group_id)).json()["analysis_id"]


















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










