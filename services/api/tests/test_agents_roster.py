"""Credential-derived Harbor roster (ticket 102).

The roster is deliberately tested against the pinned Harbor package.  A copied
list can have excellent unit coverage while drifting from the executable that
actually launches trials, which is precisely the failure this endpoint exists
to prevent.
"""

from __future__ import annotations

import builtins
import json

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.credentials import (
    CredentialUnusable,
    select_credentials_for_job,
)
from ge_api.testing import as_user


async def test_no_credentials_returns_the_complete_native_roster_disabled(
    client: httpx.AsyncClient, users: dict[str, str], monkeypatch
) -> None:
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    from harbor.agents.factory import AgentFactory

    response = await client.get("/agents", headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    roster = response.json()
    assert len(roster) == len(AgentFactory._AGENT_MAP)
    assert {entry["name"] for entry in roster} == {
        name.value for name in AgentFactory._AGENT_MAP
    }
    assert all(entry["state"] == "unavailable" for entry in roster)
    assert all(entry["reason"] for entry in roster)
    assert all(entry["satisfying_credential_id"] is None for entry in roster)
    assert all(entry["model_catalog"]["choices"] == [] for entry in roster)

    by_name = {entry["name"]: entry for entry in roster}
    assert by_name["claude-code"]["credential_provider"] == "anthropic"
    assert by_name["claude-code"]["credential_kinds"] == [
        "oauth_subscription",
        "api_key",
    ]
    assert by_name["codex"]["credential_provider"] == "openai"
    assert by_name["codex"]["model_catalog"]["state"] == "runtime_default"
    assert by_name["aider"]["credential_provider"] is None
    assert by_name["aider"]["model_catalog"]["state"] == "unknown"


async def test_roster_never_returns_credential_material(
    client: httpx.AsyncClient, users: dict[str, str], monkeypatch
) -> None:
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    secret = "sk-ant-api03-" + "Zq7Wm2p" * 8
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "anthropic key",
            "secret": secret,
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text

    response = await client.get("/agents", headers=headers)

    assert response.status_code == 200, response.text
    assert secret not in response.text
    assert secret[:20] not in response.text
    assert "secret_ref" not in response.text
    assert "fingerprint" not in response.text
    assert "hint" not in response.text
    assert json.dumps(created.json()["credential_id"]) in response.text


def test_adapter_uses_every_factory_entry_and_retains_import_failures(
    monkeypatch,
) -> None:
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    from harbor.agents.factory import AgentFactory

    from ge_api.adapters.harbor_roster import load_native_agent_definitions

    original = AgentFactory.get_agent_class.__func__

    def one_broken(cls, name):
        if name.value == "codex":
            raise ImportError("synthetic missing optional module")
        return original(cls, name)

    monkeypatch.setattr(AgentFactory, "get_agent_class", classmethod(one_broken))

    definitions = load_native_agent_definitions()

    assert len(definitions) == len(AgentFactory._AGENT_MAP)
    codex = next(item for item in definitions if item.name == "codex")
    assert codex.error is not None
    assert "ImportError" in codex.error
    assert "synthetic missing optional module" not in codex.error


def test_provider_lookup_is_derived_from_the_same_cached_roster(monkeypatch) -> None:
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    from ge_api.adapters.harbor_roster import provider_for_agent
    from ge_core.models.credential import CredentialProvider

    assert provider_for_agent("claude-code") is CredentialProvider.ANTHROPIC
    assert provider_for_agent("codex") is CredentialProvider.OPENAI
    assert provider_for_agent("qwen-coder") is CredentialProvider.OPENAI
    assert provider_for_agent("aider") is None
    assert provider_for_agent("not-a-harbor-agent") is None


def test_factory_import_failure_degrades_to_the_complete_enum_roster(
    monkeypatch,
) -> None:
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    from harbor.models.agent.name import AgentName

    from ge_api.adapters.harbor_roster import load_native_agent_definitions

    original_import = builtins.__import__

    def fail_factory(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "harbor.agents.factory":
            raise ImportError("synthetic factory failure with unsafe detail")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fail_factory)

    definitions = load_native_agent_definitions()

    assert len(definitions) == len(AgentName.values())
    assert {item.name for item in definitions} == set(AgentName.values())
    assert all(
        item.error == "ImportError while loading pinned Harbor factory"
        for item in definitions
    )
    assert all("unsafe detail" not in (item.error or "") for item in definitions)


def test_api_app_creation_does_not_import_harbor(monkeypatch) -> None:
    """The API-only process remains startable before any roster request."""
    from ge_api.main import create_app

    original_import = builtins.__import__
    attempted: list[str] = []

    def record_harbor(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "harbor" or name.startswith("harbor."):
            attempted.append(name)
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", record_harbor)

    app = create_app()

    assert app.title
    assert attempted == []


def test_roster_import_is_local_only_without_overwriting_process_configuration(
    monkeypatch,
) -> None:
    from ge_api.adapters.harbor_roster import load_native_agent_definitions

    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "false")
    original_import = builtins.__import__
    observed: list[str | None] = []

    def observe_factory(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "harbor.agents.factory":
            import os

            observed.append(os.environ.get("LITELLM_LOCAL_MODEL_COST_MAP"))
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", observe_factory)

    assert load_native_agent_definitions()

    assert observed == ["true"]
    import os

    assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "false"


async def test_factory_import_failure_is_a_full_unavailable_api_roster(
    client: httpx.AsyncClient, users: dict[str, str], monkeypatch
) -> None:
    from harbor.models.agent.name import AgentName

    from ge_api.adapters.harbor_roster import native_agent_definitions

    original_import = builtins.__import__

    def fail_factory(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "harbor.agents.factory":
            raise ImportError("must not reach the response")
        return original_import(name, globals, locals, fromlist, level)

    native_agent_definitions.cache_clear()
    monkeypatch.setattr(builtins, "__import__", fail_factory)
    try:
        response = await client.get("/agents", headers=as_user(users["contributor"]))
    finally:
        native_agent_definitions.cache_clear()

    assert response.status_code == 200, response.text
    assert len(response.json()) == len(AgentName.values())
    assert all(entry["state"] == "unavailable" for entry in response.json())
    assert all("ImportError" in entry["reason"] for entry in response.json())
    assert "must not reach the response" not in response.text


async def _register(
    client: httpx.AsyncClient,
    users: dict[str, str],
    *,
    provider: str,
    kind: str,
    label: str,
    secret: str,
) -> str:
    response = await client.post(
        "/settings/credentials",
        json={
            "provider": provider,
            "kind": kind,
            "label": label,
            "secret": secret,
        },
        headers=as_user(users["contributor"]),
    )
    assert response.status_code == 201, response.text
    return response.json()["credential_id"]


async def test_oauth_licensing_is_agent_specific_not_provider_wide(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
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
                    "refresh_token": "rt_" + "Ab4xYz9" * 6,
                }
            }
        ),
    )

    response = await client.get("/agents", headers=as_user(users["contributor"]))

    by_name = {entry["name"]: entry for entry in response.json()}
    assert by_name["codex"]["state"] == "available"
    assert by_name["codex"]["satisfying_credential_id"] == credential_id
    assert by_name["codex"]["satisfying_credential_source"] == "byo_oauth"
    assert by_name["qwen-coder"]["state"] == "unavailable"
    assert by_name["qwen-coder"]["credential_kinds"] == ["api_key"]


async def test_api_keys_only_satisfy_matching_declared_providers(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    await _register(
        client,
        users,
        provider="openai",
        kind="api_key",
        label="openai api",
        secret="sk-proj-" + "Lb4Rt8v" * 7,
    )

    response = await client.get("/agents", headers=as_user(users["contributor"]))
    by_name = {entry["name"]: entry for entry in response.json()}

    assert by_name["codex"]["state"] == "available"
    assert by_name["qwen-coder"]["state"] == "available"
    assert by_name["claude-code"]["state"] == "unavailable"
    assert by_name["gemini-cli"]["state"] == "unavailable"


async def test_multiple_satisfying_credentials_disable_without_silent_selection(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    await _register(
        client,
        users,
        provider="anthropic",
        kind="api_key",
        label="first",
        secret="sk-ant-api03-" + "A1b2C3d" * 8,
    )
    await _register(
        client,
        users,
        provider="anthropic",
        kind="api_key",
        label="second",
        secret="sk-ant-api03-" + "Z9y8X7w" * 8,
    )

    response = await client.get("/agents", headers=as_user(users["contributor"]))
    claude = next(entry for entry in response.json() if entry["name"] == "claude-code")

    assert claude["state"] == "unavailable"
    assert claude["satisfying_credential_id"] is None
    assert "choose one explicitly" in claude["reason"]


async def test_dynamic_selection_refuses_explicit_cross_agent_credential(
    client: httpx.AsyncClient, session: AsyncSession, users: dict[str, str]
) -> None:
    credential_id = await _register(
        client,
        users,
        provider="openai",
        kind="oauth_subscription",
        label="codex only",
        secret=json.dumps(
            {
                "tokens": {
                    "access_token": "eyJhbGciOiJSUzI1NiJ9.payload.signature",
                    "refresh_token": "rt_" + "Wx5pQr8" * 6,
                }
            }
        ),
    )

    with pytest.raises(CredentialUnusable, match="qwen-coder"):
        await select_credentials_for_job(
            session,
            user_id=users["contributor"],
            agents=["qwen-coder"],
            agent_credential_id=credential_id,
        )
