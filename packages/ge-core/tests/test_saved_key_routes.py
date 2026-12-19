"""One SE key reaching every saved key: its derived values and the gateway calls."""

from __future__ import annotations

import json
import re
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
import yaml
from pydantic import SecretStr

from ge_cli_core.models.model_providers import own_key_gateway_providers
from ge_cli_core.models.provider_upstreams import provider_upstream
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.litellm_route_lifecycle import LiteLlmRouteLifecycle
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.models.credential import CredentialProvider
from ge_core.models.saved_key_routes import (
    RECORD_SWITCH_FIELD,
    REVOKED_CREDENTIAL_VALUE,
    SAVED_KEY_CREDENTIAL_PREFIX,
    SAVED_KEY_ENTRY_PREFIX,
    SAVED_KEY_NAME_PATTERN,
    record_switch_credential_name,
    saved_key_credential_name,
    saved_key_name,
    saved_key_providers,
    saved_key_route,
    se_key_bearer,
)

CREDENTIAL = UUID("0123456789abcdef0123456789abcdef")
CREDENTIAL_NAME = saved_key_credential_name("user-a", "anthro_4")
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


def test_the_bearer_never_carries_the_key() -> None:
    """LiteLLM holds a value derived from the SE key, never the key itself."""
    bearer = se_key_bearer(SE_KEY)
    assert bearer.startswith("sk-ge-se-")
    assert SE_KEY not in bearer
    assert bearer != se_key_bearer(f"{SE_KEY}x")


def test_a_credential_name_belongs_to_one_owner_and_one_name() -> None:
    """The hook derives it from the SE key's owner and the address; two people's keys
    of one name, or one person's two names, never share a credential."""
    name = saved_key_credential_name("user-a", "anthro_4")
    assert name.startswith(SAVED_KEY_CREDENTIAL_PREFIX)
    assert name == saved_key_credential_name("user-a", "anthro_4")
    assert name != saved_key_credential_name("user-b", "anthro_4")
    assert name != saved_key_credential_name("user-a", "anthro_5")
    assert "user-a" not in name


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


@pytest.mark.parametrize(
    ("provider", "entry"),
    [
        (CredentialProvider.ANTHROPIC, "ge-sk-anthropic"),
        (CredentialProvider.OPENAI, "ge-sk-openai"),
        (CredentialProvider.CHEAPERINFERENCE, "ge-sk-openai"),
        (CredentialProvider.OPENROUTER, "ge-sk-openrouter"),
        (CredentialProvider.DEEPSEEK, "ge-sk-deepseek"),
    ],
)
def test_a_saved_key_is_served_by_its_providers_catch_all(
    provider: CredentialProvider, entry: str
) -> None:
    """One catch-all per LiteLLM provider, from the provider's row, holds no key."""
    route = saved_key_route(uuid4(), provider)
    assert route is not None
    assert route.entry == entry


def test_each_catch_all_in_the_gateway_config_follows_its_providers_row() -> None:
    """The config holds no key and drops what the provider's row says it refuses,
    as a task's entry does, so the SE key path keeps parity with tasks."""
    config = yaml.safe_load(
        (Path(__file__).parents[3] / "infra/litellm/config.yaml").read_text()
    )
    entries = {
        item["model_name"]: item["litellm_params"]
        for item in config["model_list"]
        if item["model_name"].startswith(SAVED_KEY_ENTRY_PREFIX)
    }
    wanted: dict[str, dict] = {}
    for provider in saved_key_providers():
        route = saved_key_route(uuid4(), provider)
        assert route is not None
        upstream = provider_upstream(provider)
        assert upstream is not None
        params = {"model": f"{route.litellm_provider}/*", "api_key": "ge-no-key"}
        if upstream.gateway_drop_params:
            params["additional_drop_params"] = list(upstream.gateway_drop_params)
        wanted.setdefault(f"{route.entry}/*", params)
    assert {
        name: {k: v for k, v in params.items() if k != "allowed_openai_params"}
        for name, params in entries.items()
    } == wanted


async def test_holding_stores_the_key_base_and_entry_on_the_credential(
    tmp_path: Path,
) -> None:
    """The first write creates the row; the hook reads all three on each call."""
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
            CREDENTIAL_NAME, _route(), SecretStr("sk-ant-saved-key-0001")
        )

    assert [(method, path) for method, path, _ in seen] == [
        ("PATCH", f"/credentials/{CREDENTIAL_NAME}"),
        ("POST", "/credentials"),
    ]
    assert seen[1][2]["credential_values"] == {
        "api_key": "sk-ant-saved-key-0001",
        "api_base": "https://api.anthropic.com",
    }
    assert seen[1][2]["credential_info"] == {"ge_entry": "ge-sk-anthropic"}


async def test_two_first_calls_at_once_both_end_with_the_key_held(
    tmp_path: Path,
) -> None:
    """The second create of one name is a 500 on 1.100.4; it overwrites instead."""
    seen: list[tuple[str, str, dict]] = []
    patches = 0

    def respond(request: httpx.Request) -> httpx.Response:
        """The other call created the row between this one's PATCH and POST."""
        nonlocal patches
        method, _, _ = _record(seen, request)
        if method == "POST":
            return httpx.Response(500, json={"error": {"message": "already exists"}})
        patches += 1
        if patches == 1:
            return httpx.Response(404, json={"error": {"message": "not found"}})
        return httpx.Response(200, json={"success": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await _lifecycle(http, tmp_path).hold_saved_key(
            CREDENTIAL_NAME, _route(), SecretStr("sk-ant-saved-key-0001")
        )

    assert [method for method, _, _ in seen] == ["PATCH", "POST", "PATCH"]


async def test_write_budget_covers_identity_for_each_credential_request() -> None:
    """Every request in the create-race fallback can need a fresh identity token."""
    phases: list[str] = []
    responses = iter([404, 500, 200])

    async def identity() -> str:
        """Record each invocation without assuming a cache hit."""
        phases.append("identity")
        return "fixture"

    def respond(request: httpx.Request) -> httpx.Response:
        """Force the conflicting create and final overwrite."""
        phases.append(request.method)
        return httpx.Response(next(responses), json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test",
            master_key="key",
            http=http,
            identity_token_provider=identity,
            timeout_seconds=2.5,
        )
        await proxy.set_named_credential(CREDENTIAL_NAME, {}, info={})
    assert phases == ["identity", "PATCH", "identity", "POST", "identity", "PATCH"]
    assert proxy.saved_key_write_timeout == 15.0


async def test_retiring_blanks_the_credential_and_never_deletes_it(
    tmp_path: Path,
) -> None:
    """A deleted credential would be fetched again on the next call."""
    seen: list[tuple[str, str, dict]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Accept every write."""
        _record(seen, request)
        return httpx.Response(200, json={"success": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await _lifecycle(http, tmp_path).retire_saved_key(CREDENTIAL_NAME)

    assert [(method, path) for method, path, _ in seen] == [
        ("PATCH", f"/credentials/{CREDENTIAL_NAME}")
    ]
    assert seen[0][2]["credential_values"] == {"api_key": REVOKED_CREDENTIAL_VALUE}


async def test_saved_key_writes_use_the_selected_gateway(tmp_path: Path) -> None:
    """Hold and retire reach the requested retained gateway, not the live proxy."""
    hosts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record the gateway contacted and accept its write."""
        assert request.url.host is not None
        hosts.append(request.url.host)
        return httpx.Response(200, json={"success": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://live.test", master_key="key", http=http
            ),
            retired_proxies=[
                LiteLlmProxyClient(
                    base_url="https://old.test",
                    master_key="key",
                    http=http,
                    timeout_seconds=2.5,
                )
            ],
            secrets=LocalFileSecretStore(tmp_path / "secrets"),
        )
        assert lifecycle.saved_key_write_timeout("https://old.test") == 10
        assert lifecycle.saved_key_write_timeout("https://live.test") == 40
        await lifecycle.hold_saved_key(
            CREDENTIAL_NAME,
            _route(),
            SecretStr("test-value"),
            gateway_id="https://old.test",
        )
        await lifecycle.retire_saved_key(CREDENTIAL_NAME, gateway_id="https://old.test")

    assert hosts == ["old.test", "old.test"]


@pytest.mark.parametrize(("on", "value"), [(False, "off"), (True, "on")])
async def test_the_record_switch_is_one_valued_credential_per_person(
    tmp_path: Path, on: bool, value: str
) -> None:
    """LiteLLM 1.100.4 refuses a credential with no values (probe 2026-11-10), so the
    switch is its one value, under the name the record callback reads."""
    seen: list[tuple[str, str, dict]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Answer as LiteLLM does before the person's switch exists."""
        method, _, _ = _record(seen, request)
        if method == "PATCH":
            return httpx.Response(
                404, json={"error": {"message": "Credential not found in DB."}}
            )
        return httpx.Response(200, json={"success": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await _lifecycle(http, tmp_path).set_record_switch(
            "user-7", on=on, gateway_id="https://gateway.test"
        )

    name = record_switch_credential_name("user-7")
    assert [(method, path) for method, path, _ in seen] == [
        ("PATCH", f"/credentials/{name}"),
        ("POST", "/credentials"),
    ]
    assert seen[1][2]["credential_values"] == {RECORD_SWITCH_FIELD: value}
    assert name.startswith("ge-rec-") and "user-7" not in name


async def test_a_switch_write_goes_to_the_named_retired_gateway(tmp_path: Path) -> None:
    """The record switch writes to the retained proxy named by gateway_id."""
    seen: list[tuple[str, str, dict]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Accept the write and record where it went."""
        _record(seen, request)
        return httpx.Response(200, json={"success": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        old_proxy = LiteLlmProxyClient(
            base_url="https://old-gateway.test", master_key="sk-master", http=http
        )
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=LocalFileSecretStore(tmp_path / "secrets"),
            retired_proxies=[old_proxy],
        )
        await lifecycle.set_record_switch(
            "user-7", on=False, gateway_id="https://old-gateway.test"
        )

    name = record_switch_credential_name("user-7")
    assert [(method, path) for method, path, _ in seen] == [
        ("PATCH", f"/credentials/{name}")
    ]
    assert seen[0][2]["credential_values"] == {RECORD_SWITCH_FIELD: "off"}


@pytest.mark.parametrize(("days", "duration"), [(90, {"duration": "90d"}), (None, {})])
async def test_minting_names_the_owner_and_never_sends_the_key(
    tmp_path: Path, days: int | None, duration: dict
) -> None:
    """LiteLLM's hook is the boundary and reads the owner from the key's metadata."""
    seen: list[tuple[str, str, dict]] = []
    bearer = se_key_bearer(SE_KEY)

    def respond(request: httpx.Request) -> httpx.Response:
        """Answer as `/key/generate` does for a chosen key."""
        _record(seen, request)
        return httpx.Response(200, json={"key": bearer, "token_id": "hashed-token"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await _lifecycle(http, tmp_path).mint_se_key(
            prefix="0123456789ab", bearer=bearer, user_id="user-a", days=days
        )

    body = seen[0][2]
    assert (seen[0][0], seen[0][1]) == ("POST", "/key/generate")
    assert body["key"] == bearer
    assert body["models"] == []
    assert body["key_alias"] == "ge-se-0123456789ab"
    assert body["metadata"] == {
        "ge_user_id": "user-a",
        "ge_se_key": "0123456789ab",
    }
    assert {k: body[k] for k in ("duration",) if k in body} == duration
    assert body["blocked"] is True
    assert SE_KEY not in json.dumps(body)


async def test_an_se_key_is_unblocked_by_its_bearer(tmp_path: Path) -> None:
    """LiteLLM's `/key/unblock` takes the `sk-` key itself and hashes it to find the
    token, so the unblock names the bearer the key was minted with."""
    seen: list[tuple[str, str, dict]] = []
    bearer = se_key_bearer(SE_KEY)

    def respond(request: httpx.Request) -> httpx.Response:
        """Answer as `/key/unblock` does for a key it holds."""
        _record(seen, request)
        return httpx.Response(200, json={"token": "hashed-token", "blocked": False})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await _lifecycle(http, tmp_path).unblock_se_key(bearer=bearer)

    assert seen == [("POST", "/key/unblock", {"key": bearer})]


@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        (
            CredentialProvider.ANTHROPIC,
            {
                "ANTHROPIC_AUTH_TOKEN": "<SE key>",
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
