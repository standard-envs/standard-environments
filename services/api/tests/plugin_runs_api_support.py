"""In-app plugin runs: an admin sets who may launch a plugin and which CLI, model and
credential it runs with, and a launch queues an analysis for the worker, no job."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest
import sqlalchemy as sa
from analyses_api_support import OWNER
from dataset_reads_api_support import two_publications  # noqa: F401  (fixture)

from ge_api.db.tables import Analysis, JobSubmission
from ge_api.services import plugin_runs
from ge_api.services.jobs import OwnKeyPrice
from ge_api.testing import as_user
from ge_core.ports.model_gateway import CatalogModel, ModelPrice

ADMIN = "dev-admin"
DEV = "dev-dev"
LAB = "dev-lab"
OPENAI_KEY = "sk-proj-" + "Lb4Rt8v" * 7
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


async def _own_credential(client, user: str = OWNER) -> str:  # noqa: ANN001
    """The credential of *user*'s saved run-analysis pick."""
    listed = await client.get("/settings/plugins/mine", headers=as_user(user))
    [card] = [item for item in listed.json() if item["plugin"] == "run-analysis"]
    return card["credential_id"]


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
