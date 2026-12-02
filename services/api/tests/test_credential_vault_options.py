"""Deployment credential options are safe to publish and match the REST contract."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.routers import settings as settings_router
from ge_api.services.credential_vault_options import (
    _deployment_options_upsert,
    build_credential_display_facts,
    build_credential_options,
    credential_gateway_base_url,
    persist_deployment_credential_options,
)
from ge_core.models.credential import CredentialKind, CredentialProvider


def test_cheaperinference_option_tracks_the_deployment_setting() -> None:
    """The same toggle controls the REST and stored deployment option list."""
    enabled = build_credential_options(cheaperinference_byok_enabled=True)
    disabled = build_credential_options(cheaperinference_byok_enabled=False)

    enabled_providers = {option.provider for option in enabled}
    disabled_providers = {option.provider for option in disabled}

    assert CredentialProvider.CHEAPERINFERENCE in enabled_providers
    assert CredentialProvider.CHEAPERINFERENCE not in disabled_providers


def test_rest_options_are_the_shared_helper_wire_payload() -> None:
    """REST delegates to the helper without changing its serialized shape."""
    services = SimpleNamespace(
        settings=SimpleNamespace(cheaperinference_byok_enabled=True)
    )
    response = asyncio.run(settings_router.credential_options(object(), services))

    assert [row.model_dump(mode="json") for row in response] == [
        row.model_dump(mode="json")
        for row in build_credential_options(cheaperinference_byok_enabled=True)
    ]


def test_display_facts_cover_all_pairs_and_contain_only_safe_format_facts() -> None:
    """Legacy pairs remain displayable without copying credential material."""
    facts = build_credential_display_facts(gateway_base_url="https://gateway.test")
    expected_pairs = {
        f"{provider.value}:{kind.value}"
        for provider in CredentialProvider
        for kind in CredentialKind
    }

    assert set(facts) == expected_pairs
    for fact in facts.values():
        assert set(fact) == {
            "credential_source",
            "default_max_concurrency",
            "lists_models",
            "gateway_env",
        }
        assert isinstance(fact["credential_source"], str)
        assert fact["default_max_concurrency"] is None or isinstance(
            fact["default_max_concurrency"], int
        )
        assert isinstance(fact["lists_models"], bool)
        assert fact["gateway_env"] is None or all(
            isinstance(name, str) and isinstance(value, str)
            for name, value in fact["gateway_env"].items()
        )

    openai_key = facts[
        f"{CredentialProvider.OPENAI.value}:{CredentialKind.API_KEY.value}"
    ]["gateway_env"]
    assert openai_key is not None
    assert any("{credential_name}" in value for value in openai_key.values())
    assert "<your SE key>" in openai_key.values()

    serialized = json.dumps(facts)
    assert "sk-ge-se-" not in serialized
    assert "secret_ref" not in serialized
    assert "fingerprint" not in serialized
    assert "credential_id" not in serialized


def test_deployment_snapshot_upsert_updates_only_changed_payloads() -> None:
    """The singleton insert is atomic and leaves unchanged JSON untouched."""
    sql = str(_deployment_options_upsert([], {}).compile(dialect=postgresql.dialect()))

    assert "ON CONFLICT (id) DO UPDATE" in sql
    assert "credential_vault_options.options IS DISTINCT FROM excluded.options" in sql
    assert (
        "credential_vault_options.display_facts IS DISTINCT FROM excluded.display_facts"
        in sql
    )


@pytest.mark.anyio
async def test_startup_persists_the_current_deployment_snapshot() -> None:
    """Startup commits each changed options payload to the deployment singleton."""
    commits = 0

    async def record_commit(exc_type, _exc, _traceback) -> bool:
        """Count transactions that complete without an exception."""
        nonlocal commits
        assert exc_type is None
        commits += 1
        return False

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.execute = AsyncMock()
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=transaction)
    transaction.__aexit__ = AsyncMock(side_effect=record_commit)
    session.begin.return_value = transaction
    sessions = MagicMock(return_value=session)
    services = SimpleNamespace(
        gateway_route_lifecycle=object(),
        settings=SimpleNamespace(
            cheaperinference_byok_enabled=False,
            meter=SimpleNamespace(
                litellm_public_base_url="https://gateway.test",
                litellm_runtime_base_url="https://runtime.test",
            ),
        ),
    )

    await persist_deployment_credential_options(sessions, services)
    services.settings.cheaperinference_byok_enabled = True
    await persist_deployment_credential_options(sessions, services)

    saved_payloads = [
        call.args[0].compile(dialect=postgresql.dialect()).params
        for call in session.execute.await_args_list
    ]
    assert len(saved_payloads) == 2
    assert [payload["id"] for payload in saved_payloads] == [
        "deployment",
        "deployment",
    ]
    disabled, enabled = saved_payloads
    assert CredentialProvider.CHEAPERINFERENCE.value not in {
        option["provider"] for option in disabled["options"]
    }
    assert CredentialProvider.CHEAPERINFERENCE.value in {
        option["provider"] for option in enabled["options"]
    }
    assert disabled["options"] != enabled["options"]
    assert disabled["display_facts"] != enabled["display_facts"]
    assert session.execute.await_count == 2
    assert session.begin.call_count == 2
    assert commits == 2


def test_gateway_template_url_refuses_userinfo_query_and_fragment() -> None:
    """A copied URL never includes authentication material or URL parameters."""
    for base_url in (
        "https://person:password@gateway.test",
        "https://gateway.test?token=test-value",
        "https://gateway.test/#test-value",
        "ftp://gateway.test",
    ):
        services = SimpleNamespace(
            gateway_route_lifecycle=object(),
            settings=SimpleNamespace(
                cheaperinference_byok_enabled=True,
                meter=SimpleNamespace(
                    litellm_public_base_url=base_url,
                    litellm_runtime_base_url="https://runtime.test",
                ),
            ),
        )
        assert credential_gateway_base_url(services) is None

    services.settings.meter.litellm_public_base_url = "https://gateway.test/base"
    assert credential_gateway_base_url(services) == "https://gateway.test/base"
