"""One SE key reaching every saved key: its derived values and the gateway calls."""

from __future__ import annotations

import json
import re
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr

from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.litellm_route_lifecycle import LiteLlmRouteLifecycle
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.models.credential import CredentialProvider
from ge_core.models.model_providers import own_key_gateway_providers
from ge_core.models.saved_key_routes import (
    REVOKED_CREDENTIAL_VALUE,
    SAVED_KEY_NAME_PATTERN,
    saved_key_name,
    saved_key_providers,
    saved_key_route,
    se_key_allowlist,
    se_key_bearer,
    se_key_scope,
)

CREDENTIAL = UUID("0123456789abcdef0123456789abcdef")
CREDENTIAL_NAME = f"ge-gw-cred-{CREDENTIAL.hex}"
SCOPE = "a" * 32
SE_KEY = "ge-sk-0123456789ab.secret-part"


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
    route = saved_key_route(CREDENTIAL, CredentialProvider.ANTHROPIC)
    assert route is not None
    return route


def _record(
    seen: list[tuple[str, str, dict]], request: httpx.Request
) -> tuple[str, str, dict]:
    """Keep one call's method, path and JSON body."""
    call = (request.method, request.url.path, json.loads(request.content or b"{}"))
    seen.append(call)
    return call


def test_the_values_from_one_key_are_unrelated() -> None:
    """The stored scope cannot be turned into the key LiteLLM accepts."""
    scope, bearer = se_key_scope(SE_KEY), se_key_bearer(SE_KEY)
    assert len(scope) == 32
    assert bearer.startswith("sk-ge-se-")
    assert scope not in bearer
    assert SE_KEY not in bearer


def test_two_keys_never_share_a_scope() -> None:
    """A scope is the boundary between one SE key's saved keys and another's."""
    assert se_key_scope(SE_KEY) != se_key_scope(f"{SE_KEY}x")


def test_the_allowlist_covers_only_this_keys_scope() -> None:
    """One row reaches every saved key under the scope and nothing outside it."""
    assert se_key_allowlist(SCOPE) == f"ge-se-{SCOPE}/*"


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("Anthropic 4", "anthropic_4"),
        ("OpenRouter", "openrouter"),
        ("codex auth.json (chatgpt)", "codex_auth_json_chatgpt"),
        ("  --  ", "key"),
    ],
)
def test_a_name_nobody_typed_fits_the_rule(text: str, name: str) -> None:
    """Default and imported names must work as `/k/<name>`."""
    assert saved_key_name(text) == name
    assert re.fullmatch(SAVED_KEY_NAME_PATTERN, name)


def test_every_own_key_provider_has_a_route_from_its_row() -> None:
    """A provider added to the registry needs no code here."""
    assert saved_key_providers() == own_key_gateway_providers()


def test_entries_carry_the_scope_the_name_and_the_callers_prefix() -> None:
    """Both catch-alls sit under this key's scope and name; ids differ per saved key."""
    (bare, bare_id), (prefixed, prefixed_id) = _route().entries(SCOPE, "anthro_4")
    assert bare == f"ge-se-{SCOPE}/anthro_4/*"
    assert prefixed == f"ge-se-{SCOPE}/anthro_4/anthropic/*"
    assert bare_id.startswith("ge-se-")
    assert prefixed_id.startswith("ge-se-")
    assert bare_id != prefixed_id


def test_a_new_saved_key_under_a_used_name_gets_new_entry_ids() -> None:
    """Re-using ids would leave LiteLLM serving the old entry alongside the new one."""
    other = saved_key_route(
        UUID("fedcba9876543210fedcba9876543210"), CredentialProvider.ANTHROPIC
    )
    assert other is not None
    assert {i for _, i in other.entries(SCOPE, "n")}.isdisjoint(
        {i for _, i in _route().entries(SCOPE, "n")}
    )


async def test_holding_stores_the_value_on_the_named_credential(tmp_path: Path) -> None:
    """The first write creates the row, and the value goes nowhere else."""
    seen: list[tuple[str, str, dict]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Answer as LiteLLM 1.100.4 does before the credential exists."""
        method, _, _ = _record(seen, request)
        if method == "PATCH":
            return httpx.Response(
                404, json={"error": {"message": "Credential not found in DB."}}
            )
        return httpx.Response(200, json={"success": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await _lifecycle(http, tmp_path).hold_saved_key(
            _route(), SecretStr("sk-ant-saved-key-0001")
        )

    assert [(method, path) for method, path, _ in seen] == [
        ("PATCH", f"/credentials/{CREDENTIAL_NAME}"),
        ("POST", "/credentials"),
    ]
    assert seen[1][2]["credential_values"] == {"api_key": "sk-ant-saved-key-0001"}


async def test_opening_points_both_entries_at_the_credential(tmp_path: Path) -> None:
    """Neither entry carries the key, so one PATCH replaces it for both."""
    seen: list[tuple[str, str, dict]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Answer as LiteLLM 1.100.4 does before an entry exists."""
        _, path, _ = _record(seen, request)
        if path == "/model/update":
            return httpx.Response(
                400,
                json={
                    "error": {"message": "{'error': 'Model with id=x not found in db'}"}
                },
            )
        return httpx.Response(200, json={"success": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await _lifecycle(http, tmp_path).open_saved_key(_route(), SCOPE, "anthro_4")

    created = [body for _, path, body in seen if path == "/model/new"]
    assert [body["model_name"] for body in created] == [
        f"ge-se-{SCOPE}/anthro_4/*",
        f"ge-se-{SCOPE}/anthro_4/anthropic/*",
    ]
    for body in created:
        assert body["litellm_params"]["litellm_credential_name"] == CREDENTIAL_NAME
        assert body["litellm_params"]["model"] == "anthropic/*"
        assert "api_key" not in body["litellm_params"]


async def test_retiring_blanks_the_credential_and_never_deletes_it(
    tmp_path: Path,
) -> None:
    """A missing credential would fall back to the platform's own provider key."""
    seen: list[tuple[str, str, dict]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Accept every write."""
        _record(seen, request)
        return httpx.Response(200, json={"success": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await _lifecycle(http, tmp_path).retire_saved_key(_route())

    assert [(method, path) for method, path, _ in seen] == [
        ("PATCH", f"/credentials/{CREDENTIAL_NAME}")
    ]
    assert seen[0][2]["credential_values"] == {"api_key": REVOKED_CREDENTIAL_VALUE}


@pytest.mark.parametrize(("days", "duration"), [(90, {"duration": "90d"}), (None, {})])
async def test_minting_allows_only_this_keys_scope(
    tmp_path: Path, days: int | None, duration: dict
) -> None:
    """The allowlist is the boundary, and the SE key's own text is never sent."""
    seen: list[tuple[str, str, dict]] = []
    bearer = se_key_bearer(SE_KEY)

    def respond(request: httpx.Request) -> httpx.Response:
        """Answer as `/key/generate` does for a chosen key."""
        _record(seen, request)
        return httpx.Response(200, json={"key": bearer, "token_id": "hashed-token"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        token_id = await _lifecycle(http, tmp_path).mint_se_key(
            scope=SCOPE, bearer=bearer, user_id="user-a", days=days
        )

    assert token_id == "hashed-token"
    body = seen[0][2]
    assert (seen[0][0], seen[0][1]) == ("POST", "/key/generate")
    assert body["key"] == bearer
    assert body["models"] == [f"ge-se-{SCOPE}/*"]
    assert body["metadata"] == {"ge_user_id": "user-a", "ge_se_key_scope": SCOPE}
    assert {k: body[k] for k in ("duration",) if k in body} == duration
    assert SE_KEY not in json.dumps(body)


@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        (
            CredentialProvider.ANTHROPIC,
            {
                "ANTHROPIC_API_KEY": "<SE key>",
                "ANTHROPIC_BASE_URL": "https://gw.example/k/mine",
            },
        ),
        *(
            (
                provider,
                {
                    "OPENAI_API_KEY": "<SE key>",
                    "OPENAI_BASE_URL": "https://gw.example/k/mine/v1",
                },
            )
            for provider in (
                CredentialProvider.OPENAI,
                CredentialProvider.OPENROUTER,
                CredentialProvider.CHEAPERINFERENCE,
                CredentialProvider.DEEPSEEK,
            )
        ),
    ],
)
def test_a_saved_key_names_the_variables_its_providers_sdk_reads(
    provider: CredentialProvider, expected: dict[str, str]
) -> None:
    """Anthropic's SDK takes the bare address; every other SDK here takes `/v1`."""
    route = saved_key_route(uuid4(), provider)

    assert route is not None
    assert (
        route.client_env(base_url="https://gw.example", name="mine", key="<SE key>")
        == expected
    )
