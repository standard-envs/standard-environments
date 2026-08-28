from __future__ import annotations

import json

from ge_core.adapters.model_catalogs import CodexCliCatalog
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.ports.model_gateway import (
    CatalogFreshness,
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


async def test_one_unknown_codex_default_does_not_hide_the_other_models(
    monkeypatch,
) -> None:
    payload = {
        "models": [
            {
                "slug": "gpt-5.6-sol",
                "visibility": "list",
                "default_reasoning_level": "unbounded",
                "supported_reasoning_levels": [
                    {"effort": "low"},
                    {"effort": "unbounded"},
                ],
            },
            {
                "slug": "gpt-5.4",
                "visibility": "list",
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": [
                    {"effort": "low"},
                    {"effort": "medium"},
                ],
            },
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

    assert catalog.freshness is CatalogFreshness.FRESH
    assert [model.provider_model_id for model in catalog.models] == [
        "gpt-5.6-sol",
        "gpt-5.4",
    ]
    assert catalog.models[0].efforts == ("low",)
    assert catalog.models[0].default_effort is None
    assert catalog.models[1].default_effort == "medium"
