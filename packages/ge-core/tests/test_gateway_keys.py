"""Gateway keys: the key's text and the gateway calls behind it."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from pydantic import SecretStr

from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.litellm_route_lifecycle import LiteLlmRouteLifecycle
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.models.credential import CredentialProvider
from ge_core.models.gateway_keys import (
    REVOKED_CREDENTIAL_VALUE,
    gateway_key_credential,
    gateway_key_route,
    gateway_key_text,
)
from ge_core.models.model_providers import own_key_gateway_providers

CREDENTIAL = UUID("0123456789abcdef0123456789abcdef")
ENTRY = f"ge-gw-{CREDENTIAL.hex}"
NAME = f"ge-gw-cred-{CREDENTIAL.hex}"


def _lifecycle(http: httpx.AsyncClient, tmp_path: Path) -> LiteLlmRouteLifecycle:
    """A lifecycle over a recording gateway."""
    return LiteLlmRouteLifecycle(
        proxy=LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        ),
        secrets=LocalFileSecretStore(tmp_path / "secrets"),
    )


def _route():
    """The Anthropic route every gateway-call test below sends."""
    route = gateway_key_route(CREDENTIAL, CredentialProvider.ANTHROPIC)
    assert route is not None
    return route


def _record(
    seen: list[tuple[str, str, dict]], request: httpx.Request
) -> tuple[str, str, dict]:
    """Keep one call's method, path and JSON body."""
    call = (request.method, request.url.path, json.loads(request.content or b"{}"))
    seen.append(call)
    return call


def test_key_text_names_its_credential_and_nothing_else_does() -> None:
    """The facade reads the credential from the key's text; two keys never match."""
    first, second = gateway_key_text(CREDENTIAL), gateway_key_text(CREDENTIAL)
    assert first.startswith(f"sk-ge-gw-{CREDENTIAL.hex}-")
    assert first != second
    assert gateway_key_credential(first) == CREDENTIAL.hex


@pytest.mark.parametrize(
    "text",
    [
        "",
        "sk-ge-gw-abc-def",
        "ge-sk-abcd.efgh",
        f"sk-ge-gw-{CREDENTIAL.hex}-",
        f"xsk-ge-gw-{CREDENTIAL.hex}-{'a' * 64}",
        f"sk-ge-gw-{CREDENTIAL.hex.upper()}-{'a' * 64}",
    ],
)
def test_other_text_names_no_credential(text: str) -> None:
    """Any other key passes through the facade untouched."""
    assert gateway_key_credential(text) is None


@pytest.mark.parametrize("provider", sorted(own_key_gateway_providers(), key=str))
def test_every_own_key_provider_gets_a_route_from_its_row(
    provider: CredentialProvider,
) -> None:
    """A new provider is a row: its route needs no code here."""
    route = gateway_key_route(CREDENTIAL, provider)
    assert route is not None
    assert route.credential_name == NAME
    assert route.entry == ENTRY
    assert route.api_base.startswith("https://")
    assert [name for name, _ in route.catch_alls()] == [
        f"{ENTRY}/*",
        f"{ENTRY}/{route.harbor_prefix}/*",
    ]


def test_a_provider_with_no_own_key_row_has_no_route() -> None:
    """A sign-in-only provider cannot back a gateway key."""
    outside = set(CredentialProvider) - own_key_gateway_providers()
    assert outside
    for provider in outside:
        assert gateway_key_route(CREDENTIAL, provider) is None


async def test_registering_stores_the_key_then_points_both_entries_at_it(
    tmp_path: Path,
) -> None:
    """A missing credential is created, and neither entry carries the key itself."""
    seen: list[tuple[str, str, dict]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Answer as LiteLLM 1.100.4 does before the credential or entries exist."""
        method, path, _ = _record(seen, request)
        if method == "PATCH":
            return httpx.Response(
                404, json={"error": {"message": "Credential not found in DB."}}
            )
        if path == "/model/update":
            return httpx.Response(
                400,
                json={
                    "error": {"message": "{'error': 'Model with id=x not found in db'}"}
                },
            )
        return httpx.Response(200, json={"success": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await _lifecycle(http, tmp_path).register_gateway_credential(
            _route(), SecretStr("sk-ant-saved-key-0001")
        )

    assert [(method, path) for method, path, _ in seen] == [
        ("PATCH", f"/credentials/{NAME}"),
        ("POST", "/credentials"),
        ("POST", "/model/update"),
        ("POST", "/model/new"),
        ("POST", "/model/update"),
        ("POST", "/model/new"),
    ]
    values = {"api_key": "sk-ant-saved-key-0001"}
    assert seen[1][2] == {
        "credential_name": NAME,
        "credential_info": {},
        "credential_values": values,
    }
    entries = [body for _, path, body in seen if path == "/model/new"]
    assert entries == [
        {
            "model_name": f"{ENTRY}/{suffix}*",
            "litellm_params": {
                "model": "anthropic/*",
                "api_base": "https://api.anthropic.com",
                "litellm_credential_name": NAME,
                "drop_params": True,
            },
            "model_info": {
                "id": f"{ENTRY}-{suffix.strip('/') or 'bare'}",
                "ge_provenance": "byo_api_key",
            },
        }
        for suffix in ("", "anthropic/")
    ]


async def test_replacing_patches_the_credential_and_never_touches_entries(
    tmp_path: Path,
) -> None:
    """LiteLLM cannot update a catch-all in memory, so a replace is one PATCH."""
    seen: list[tuple[str, str, dict]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Accept the credential write."""
        _record(seen, request)
        return httpx.Response(200, json={"success": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await _lifecycle(http, tmp_path).replace_gateway_credential(
            _route(),
            SecretStr("sk-ant-saved-key-0002"),
            gateway_id="https://gateway.test",
        )

    assert seen == [
        (
            "PATCH",
            f"/credentials/{NAME}",
            {
                "credential_name": NAME,
                "credential_info": {},
                "credential_values": {"api_key": "sk-ant-saved-key-0002"},
            },
        )
    ]


async def test_retiring_blanks_the_credential_and_never_deletes_it(
    tmp_path: Path,
) -> None:
    """A deleted credential falls back to the platform key; a blanked one cannot."""
    seen: list[tuple[str, str, dict]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Accept each write."""
        _record(seen, request)
        return httpx.Response(200, json={"success": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await _lifecycle(http, tmp_path).retire_gateway_credential(
            _route(), gateway_id="https://gateway.test"
        )

    assert seen[0][:2] == ("PATCH", f"/credentials/{NAME}")
    assert seen[0][2]["credential_values"] == {"api_key": REVOKED_CREDENTIAL_VALUE}
    assert REVOKED_CREDENTIAL_VALUE
    assert seen[1:] == [
        ("POST", "/model/delete", {"id": f"{ENTRY}-bare"}),
        ("POST", "/model/delete", {"id": f"{ENTRY}-anthropic"}),
    ]
    assert not any(method == "DELETE" for method, _, _ in seen)


async def test_minting_sends_the_chosen_text_and_only_this_credentials_entries(
    tmp_path: Path,
) -> None:
    """The allowlist names this credential's entries and is the isolation boundary."""
    seen: list[tuple[str, str, dict]] = []
    key = gateway_key_text(CREDENTIAL)

    def respond(request: httpx.Request) -> httpx.Response:
        """Answer as `/key/generate` does for a chosen key."""
        _record(seen, request)
        return httpx.Response(200, json={"key": key, "token_id": "hashed-token"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        token_id = await _lifecycle(http, tmp_path).mint_gateway_key(
            _route(), key=key, alias="ge-gw-key-1", days=90, user_id="user-a"
        )

    assert token_id == "hashed-token"
    assert seen == [
        (
            "POST",
            "/key/generate",
            {
                "key": key,
                "key_alias": "ge-gw-key-1",
                "duration": "90d",
                "models": [f"{ENTRY}/*"],
                "metadata": {
                    "ge_user_id": "user-a",
                    "ge_credential_id": str(CREDENTIAL),
                },
                "key_type": "llm_api",
            },
        )
    ]


async def test_a_failed_credential_write_does_not_echo_the_key(tmp_path: Path) -> None:
    """A gateway error quoting the sent key is masked before it reaches a log."""
    secret = "sk-ant-saved-key-0003"

    def respond(request: httpx.Request) -> httpx.Response:
        """Refuse and quote the sent key back."""
        return httpx.Response(500, text=f"bad credential {secret}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(Exception) as caught:
            await _lifecycle(http, tmp_path).replace_gateway_credential(
                _route(), SecretStr(secret), gateway_id="https://gateway.test"
            )

    assert secret not in str(caught.value)
    assert secret not in str(getattr(caught.value, "detail", ""))


async def test_a_revoke_goes_to_the_gateway_that_minted_the_key(tmp_path) -> None:
    """PR 1650 review: a retired gateway still answers a key it minted."""
    hosts: list[str] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        """Note which gateway heard the call."""
        hosts.append(request.url.host)
        return httpx.Response(200, json={"deleted_keys": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://new.test", master_key="sk-new", http=http
            ),
            retired_proxies=[
                LiteLlmProxyClient(
                    base_url="https://old.test", master_key="sk-old", http=http
                )
            ],
            secrets=LocalFileSecretStore(tmp_path / "secrets"),
        )
        assert lifecycle.gateway_ids == {"https://new.test", "https://old.test"}
        await lifecycle.revoke_gateway_key("token", gateway_id="https://old.test")

    assert hosts == ["old.test"]
