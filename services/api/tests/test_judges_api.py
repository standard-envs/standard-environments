"""/judges/models and the agent roster serve ONE catalog (138.A acceptance)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import NoReturn

import httpx
import pytest
from test_agents_roster import _register
from test_credential_models_api import (
    _recorded_catalog_now,
    _register_cheaperinference_credential,
    _service_with_real_cheaperinference,
)

from ge_api.routers.judges import OWN_KEY_JUDGE_OFF_REASON
from ge_api.testing import as_user
from ge_core.models.model_providers import (
    MODEL_PROVIDERS,
    CatalogSource,
    JudgeSelector,
    ModelSurface,
)
from ge_core.models.model_shapes import OWN_KEY_JUDGE_WRAPPER










async def _store_cheaperinference(
    session, *models, gateway_id: str = "http://127.0.0.1:4000"
) -> None:
    """Store *models* as cheaperinference's gateway listing, as the sync does."""
    from datetime import UTC, datetime

    from ge_api.services.platform_catalogs import store_gateway_catalog
    from ge_core.models.credential import CredentialProvider
    from ge_core.ports.model_gateway import CatalogFreshness, ModelCatalog

    await store_gateway_catalog(
        session,
        gateway_id,
        "cheaperinference",
        ModelCatalog(
            provider=CredentialProvider("cheaperinference"),
            credential_id=None,
            endpoint="platform-gateway",
            freshness=CatalogFreshness.FRESH,
            models=models,
            observed_at=datetime.now(UTC),
            fresh_until=None,
            stale_until=None,
            provider_total=len(models),
        ),
    )


def _platform_model(name: str, **fields):
    """One gateway model `cheaperinference/<name>` with *fields* set on it."""
    from ge_core.ports.model_gateway import CatalogModel

    return CatalogModel(
        provider_model_id=f"cheaperinference/{name}",
        harbor_model_name=f"openai/cheaperinference/{name}",
        display_name=name,
        **fields,
    )










class _UntouchedGateway:
    """A gateway stand-in that records every attribute the code reaches for."""

    def __init__(self) -> None:
        """Start with nothing reached for."""
        self.base_url = "http://127.0.0.1:4000"
        self.reached: list[str] = []

    def __getattr__(self, name: str) -> NoReturn:
        """Record *name*, then fail as a missing attribute does."""
        self.reached.append(name)
        raise AttributeError(name)








def _with_gateway(api_app, *, on: bool, **settings: object) -> None:
    """Turn the deployment's gateway route lifecycle and own-key routing on or off."""
    import dataclasses

    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        gateway_route_lifecycle=object() if on else None,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": on, **settings}
        ),
    )










def test_cheaperinference_judge_route_is_an_approved_selector_shape() -> None:
    """The REWARDKIT_JUDGE value the web picker builds from `judge_route_prefix`
    plus a catalog slug is exactly the shape the job_env CHECK admits."""
    from ge_core.models import job_env

    provider = MODEL_PROVIDERS["cheaperinference"]
    value = f"{provider.judge_route_prefix}/glm-5.3-flash"
    assert value == "openai/cheaperinference/glm-5.3-flash"
    assert job_env.is_approved_job_env_selector("REWARDKIT_JUDGE", value)
    assert job_env.judge_provider_for_selector(value) is provider
    # A self-hosted alias never resolves to cheaperinference, and vice versa:
    # both share the `openai/` outer prefix, so the shapes must stay disjoint.
    assert (
        job_env.judge_provider_for_selector("openai/sh-deadbeef-qwen2.5-coder")
        is MODEL_PROVIDERS["self-hosted"]
    )
    assert not job_env.is_approved_job_env_selector(
        "REWARDKIT_JUDGE", "openai/cheaperinference/sk-leak"
    )
    assert not job_env.is_approved_job_env_selector(
        "REWARDKIT_JUDGE", "cheaperinference/glm-5.3-flash"
    )


