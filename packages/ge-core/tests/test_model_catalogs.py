from __future__ import annotations

import json

from ge_core.adapters.model_catalogs import CodexCliCatalog
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogUnavailableReason,
    FreshnessRequirement,
)


async def test_codex_catalog_reports_the_models_default_effort(monkeypatch) -> None:
    payload = {
        "models": [
            {
                "slug": "gpt-5.6-sol",
                "display_name": "GPT-5.6 Sol",
                "visibility": "list",
                "default_reasoning_level": "low",
                "supported_reasoning_levels": [
                    {"effort": "low"},
                    {"effort": "ultra"},
                    {"effort": "unbounded"},
                ],
            }
        ]
    }

    class Process:
        returncode = 0

        async def communicate(self):
            return json.dumps(payload).encode(), b""

    async def spawn(*args, **kwargs):
        del args, kwargs
        return Process()

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await CodexCliCatalog(MODEL_PROVIDERS["codex"]).list_models(
        None, FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.models[0].default_effort == "low"
    assert catalog.models[0].efforts == ("low", "ultra")


async def test_codex_catalog_rejects_a_default_outside_supported_efforts(
    monkeypatch,
) -> None:
    payload = {
        "models": [
            {
                "slug": "gpt-5.6-sol",
                "visibility": "list",
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": [{"effort": "low"}],
            }
        ]
    }

    class Process:
        returncode = 0

        async def communicate(self):
            return json.dumps(payload).encode(), b""

    async def spawn(*args, **kwargs):
        del args, kwargs
        return Process()

    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

    catalog = await CodexCliCatalog(MODEL_PROVIDERS["codex"]).list_models(
        None, FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is CatalogFreshness.UNAVAILABLE
    assert catalog.reason is CatalogUnavailableReason.INVALID_RESPONSE
    assert catalog.models == ()
