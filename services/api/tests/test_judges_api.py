"""/judges/models and the agent roster serve ONE catalog (138.A acceptance)."""

from __future__ import annotations

import json

import httpx
import pytest
from test_agents_roster import (
    _register,
    _service_with_fake_claude,
    _service_with_fake_codex,
)
from test_credential_models_api import (
    _RECORDED_CATALOG,
    _recorded_catalog_now,
    _register_cheaperinference_credential,
    _service_with_real_cheaperinference,
)

from ge_api.testing import as_user
from ge_core.models.model_providers import (
    MODEL_PROVIDERS,
    CatalogSource,
    JudgeSelector,
    ModelSurface,
)


async def test_judges_endpoint_serves_every_judge_row_with_metadata(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    response = await client.get("/judges/models", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    sources = {row["id"]: row for row in response.json()["sources"]}
    expected = {
        provider.id: provider
        for provider in MODEL_PROVIDERS.values()
        if provider.serves(ModelSurface.JUDGE)
    }
    assert set(sources) == set(expected)
    for provider_id, provider in expected.items():
        row = sources[provider_id]
        assert row["label"] == provider.label
        assert row["credential_provider"] == provider.credential_provider.value
        assert row["access_mode"] == provider.access_mode.value
        assert row["judge_selector"] == provider.judge_selector.value
        assert row["credential_required"] is (
            bool(provider.credential_kinds) and not provider.judge_via_platform_gateway
        )
        assert row["judge_route_prefix"] == (
            provider.judge_route_prefix
            if provider.judge_selector is JudgeSelector.PROVIDER_ROUTE
            else None
        )
        assert row["disabled_reason"] == provider.disabled_reason
        if provider.catalog_source is CatalogSource.FROZEN_PROBED:
            assert {model["slug"] for model in row["models"]} == provider.model_values
            assert row["state"] == "static"
    # No credentials here: the live CLI enumeration is SKIPPED, never spawned
    # for a caller who cannot launch it (Devin, PR 103).
    assert sources["codex"]["state"] == "unavailable"
    assert sources["codex"]["reason"] == "credential_unusable"


async def test_judges_and_roster_serve_the_same_codex_catalog(
    api_app, client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """The parity acceptance: one provider row, both surfaces, same models."""
    from ge_api.deps import get_model_catalogs

    credential_id = await _register(
        client,
        users,
        provider="openai",
        kind="oauth_subscription",
        label="codex subscription",
        secret=json.dumps(
            {
                "tokens": {
                    "access_token": "eyJhbGciOiJSUzI1NiJ9.payload.signature",
                    "refresh_token": "rt_" + "Qk9Xw2z" * 6,
                }
            }
        ),
    )
    slugs = ["gpt-5.6-sol", "gpt-5.4"]
    api_app.dependency_overrides[get_model_catalogs] = lambda: _service_with_fake_codex(
        slugs, {"gpt-5.6-sol": "low"}
    )
    try:
        judges = await client.get(
            "/judges/models", headers=as_user(users["contributor"])
        )
        roster = await client.get("/agents", headers=as_user(users["contributor"]))
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert judges.status_code == 200, judges.text
    assert roster.status_code == 200, roster.text
    codex_judge = next(row for row in judges.json()["sources"] if row["id"] == "codex")
    assert codex_judge["state"] == "live"
    assert [model["slug"] for model in codex_judge["models"]] == slugs
    assert codex_judge["models"][0] == {
        "slug": "gpt-5.6-sol",
        "efforts": ["low", "ultra"],
        "default_effort": "low",
    }
    assert codex_judge["judge_selector"] == JudgeSelector.CLI_NAME.value

    codex_run = next(row for row in roster.json()["items"] if row["name"] == "codex")
    assert codex_run["satisfying_credential_id"] == credential_id
    # Same enumeration, run-side spelled in Harbor's provider/slug shape.
    row = MODEL_PROVIDERS["codex"]
    assert codex_run["model_catalog"]["choices"] == [
        row.harbor_model_name(slug) for slug in slugs
    ]


async def test_claude_oauth_judge_serves_the_live_cli_catalog(
    api_app, client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    from ge_api.deps import get_model_catalogs

    await _register(
        client,
        users,
        provider="anthropic",
        kind="oauth_subscription",
        label="claude subscription",
        secret="sk-ant-oat01-" + "A9x_Kd3" * 8,
    )

    api_app.dependency_overrides[get_model_catalogs] = lambda: (
        _service_with_fake_claude(["sonnet", "haiku", "fable", "fable[1m]"])
    )
    try:
        response = await client.get(
            "/judges/models", headers=as_user(users["contributor"])
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 200, response.text
    claude = next(
        source for source in response.json()["sources"] if source["id"] == "claude-code"
    )
    assert claude["state"] == "live"
    assert [model["slug"] for model in claude["models"]] == [
        "sonnet",
        "haiku",
        "fable",
        "fable[1m]",
    ]


async def test_cheaperinference_judge_serves_the_same_priced_catalog_as_the_run_picker(
    client: httpx.AsyncClient,
    api_app,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """425 acceptance: the judge catalog is the same account/platform
    catalog as the run picker (ticket 424), priced and fresh."""

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer ci-test-secret"
        return httpx.Response(200, json=_recorded_catalog_now())

    await _register_cheaperinference_credential(client, users, monkeypatch, api_app)
    from ge_api.deps import get_model_catalogs

    api_app.dependency_overrides[get_model_catalogs] = lambda: (
        _service_with_real_cheaperinference(respond)
    )
    try:
        response = await client.get(
            "/judges/models", headers=as_user(users["contributor"])
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 200, response.text
    source = next(
        row for row in response.json()["sources"] if row["id"] == "cheaperinference"
    )
    assert source["state"] == "live"
    assert source["judge_selector"] == JudgeSelector.PROVIDER_ROUTE.value
    assert source["judge_route_prefix"] == "openai/cheaperinference"
    # 425 layer B: the judge always rides the platform gateway route, never
    # a per-user credential (own-key judging is a later layer).
    assert source["credential_required"] is False
    assert len(_RECORDED_CATALOG["data"]) == 8
    assert [model["slug"] for model in source["models"]] == [
        "claude-fable-5.1",
        "claude-opus-5",
        "deepseek-v4.1-flash",
        "glm-5.3",
        "glm-5.3-flash",
        "gpt-6-astra",
    ]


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
