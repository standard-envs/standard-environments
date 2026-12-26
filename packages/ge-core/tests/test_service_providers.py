"""A service credential authenticates an external service, never a model."""

from __future__ import annotations

import dataclasses
import json

import httpx
import pytest

from ge_core.credentials.live_probe import (
    LIVE_PROBES,
    ProbeVerdict,
    _service_identity_probes,
    probe_credential,
)
from ge_core.models.credential import (
    ADMIN_KEY_REASON,
    RUNNABLE_HEALTH,
    CredentialKind,
    CredentialNotMaterialisable,
    CredentialProvider,
    CredentialShapeRejected,
    env_for,
    health_of,
    provider_display_name,
    reject_kind_without_a_path,
    usable_kinds_for,
)
from ge_core.models.service_providers import (
    SERVICE_PROVIDERS,
    service_credential_kinds,
)

LINEAR_KEY = "synthetic-linear-standin-secret-0123456789"


def _client(
    handler,
) -> httpx.AsyncClient:
    """An async HTTP client backed by *handler* with no network access."""
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("kind", list(CredentialKind))
def test_a_service_credential_is_storable_and_never_handed_to_an_agent(
    kind: CredentialKind,
) -> None:
    """`env_for` refuses every kind for a service credential."""
    with pytest.raises(CredentialNotMaterialisable) as refused:
        env_for(CredentialProvider.LINEAR, kind, LINEAR_KEY)
    expected = (
        ADMIN_KEY_REASON
        if kind is CredentialKind.ADMIN_KEY
        else "never given to an agent or judge"
    )
    assert expected in str(refused.value)


def test_a_service_key_is_storable_and_runnable_health() -> None:
    """The row's kinds are storable so a live key reports runnable health."""
    assert usable_kinds_for(CredentialProvider.LINEAR) == frozenset(
        {CredentialKind.API_KEY}
    )
    reject_kind_without_a_path(CredentialProvider.LINEAR, CredentialKind.API_KEY)
    health = health_of(
        CredentialProvider.LINEAR, CredentialKind.API_KEY, expires_at=None
    )
    assert health in RUNNABLE_HEALTH
    assert provider_display_name(CredentialProvider.LINEAR) == "Linear"


@pytest.mark.parametrize(
    "kind",
    [
        CredentialKind.OAUTH_SUBSCRIPTION,
        CredentialKind.API_PROXY,
        CredentialKind.ADMIN_KEY,
    ],
)
def test_a_kind_outside_the_service_row_is_refused_at_registration(
    kind: CredentialKind,
) -> None:
    """Kinds absent from the service row are refused by shape."""
    with pytest.raises(CredentialShapeRejected) as refused:
        reject_kind_without_a_path(CredentialProvider.LINEAR, kind)
    assert "api_key" in str(refused.value)


def test_model_and_compute_providers_have_no_service_kinds() -> None:
    """Model and compute providers are not service providers."""
    assert service_credential_kinds(CredentialProvider.ANTHROPIC) == frozenset()
    assert service_credential_kinds(CredentialProvider.HUGGINGFACE) == frozenset()


def test_every_service_row_has_a_live_probe() -> None:
    """Each service row and kind has a save-time probe in LIVE_PROBES."""
    for row in SERVICE_PROVIDERS.values():
        for kind in row.credential_kinds:
            assert (row.credential_provider, kind) in LIVE_PROBES


async def test_linear_probe_accepts_read_only_viewer_with_raw_auth_header() -> None:
    """A read-only GraphQL viewer response accepts and sends raw Authorization."""
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record the GraphQL request and return a valid viewer payload."""
        seen.append(request)
        return httpx.Response(200, json={"data": {"viewer": {"id": "usr-readonly-1"}}})

    async with _client(respond) as http:
        result = await probe_credential(
            CredentialProvider.LINEAR, CredentialKind.API_KEY, LINEAR_KEY, http=http
        )
    assert result is not None and result.verdict is ProbeVerdict.ACCEPTED
    assert len(seen) == 1
    assert seen[0].method == "POST"
    assert str(seen[0].url) == "https://api.linear.app/graphql"
    assert seen[0].headers["authorization"] == LINEAR_KEY
    assert not seen[0].headers["authorization"].startswith("Bearer ")
    body = json.loads(seen[0].content.decode("utf-8"))
    assert "viewer" in body["query"]
    assert "id" in body["query"]


@pytest.mark.parametrize(
    "payload",
    [
        {
            "errors": [
                {"message": "Authentication required", "extensions": {"code": "X"}}
            ]
        },
        {
            "data": {"viewer": {"id": "usr-1"}},
            "errors": [{"message": "Partial failure detail"}],
        },
        {"data": {"viewer": None}},
        {"data": {"viewer": {"id": ""}}},
        {"data": {"viewer": {"id": "   "}}},
        {"data": {"viewer": {"id": 123}}},
        {"data": {}},
        {},
        ["not", "an", "object"],
        {"data": {"viewer": {"id": "usr-1"}}, "errors": "malformed"},
    ],
)
async def test_linear_probe_treats_graphql_errors_and_malformed_200_as_unavailable(
    payload: object,
) -> None:
    """HTTP 200 with GraphQL errors, partial errors, or bad data returns unavailable."""

    def respond(_request: httpx.Request) -> httpx.Response:
        """Return HTTP 200 with the parameterized GraphQL payload."""
        return httpx.Response(200, json=payload)

    async with _client(respond) as http:
        result = await probe_credential(
            CredentialProvider.LINEAR, CredentialKind.API_KEY, LINEAR_KEY, http=http
        )
    assert result is not None and result.verdict is ProbeVerdict.UNAVAILABLE
    assert "Authentication required" not in result.detail
    assert "Partial failure detail" not in result.detail
    assert LINEAR_KEY not in result.detail


async def test_linear_probe_treats_invalid_json_200_as_unavailable() -> None:
    """HTTP 200 with non-JSON body returns unavailable without echoing the body."""

    def respond(_request: httpx.Request) -> httpx.Response:
        """Return HTTP 200 with HTML text."""
        return httpx.Response(200, text="<html>secret upstream body</html>")

    async with _client(respond) as http:
        result = await probe_credential(
            CredentialProvider.LINEAR, CredentialKind.API_KEY, LINEAR_KEY, http=http
        )
    assert result is not None and result.verdict is ProbeVerdict.UNAVAILABLE
    assert "secret upstream body" not in result.detail


@pytest.mark.parametrize(
    ("status", "verdict"),
    [
        (401, ProbeVerdict.REJECTED),
        (403, ProbeVerdict.REJECTED),
        (400, ProbeVerdict.UNAVAILABLE),
        (429, ProbeVerdict.UNAVAILABLE),
        (500, ProbeVerdict.UNAVAILABLE),
        (503, ProbeVerdict.UNAVAILABLE),
    ],
)
async def test_linear_probe_rejects_only_401_and_403_without_body_echo(
    status: int, verdict: ProbeVerdict
) -> None:
    """Only 401 and 403 reject; other non-2xx statuses are unavailable."""

    def respond(_request: httpx.Request) -> httpx.Response:
        """Return *status* with an upstream body that must not be echoed."""
        return httpx.Response(status, text=f"upstream body {LINEAR_KEY}")

    async with _client(respond) as http:
        result = await probe_credential(
            CredentialProvider.LINEAR, CredentialKind.API_KEY, LINEAR_KEY, http=http
        )
    assert result is not None and result.verdict is verdict
    assert "upstream body" not in result.detail
    assert LINEAR_KEY not in result.detail


@pytest.mark.parametrize("status", [301, 302, 307, 308])
async def test_linear_probe_does_not_follow_redirects(status: int) -> None:
    """Redirects are not followed and return unavailable so the key never leaks."""
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Return a redirect pointing to another host."""
        seen.append(request)
        return httpx.Response(
            status, headers={"Location": "https://redirect.example/leak"}
        )

    async with _client(respond) as http:
        result = await probe_credential(
            CredentialProvider.LINEAR, CredentialKind.API_KEY, LINEAR_KEY, http=http
        )
    assert result is not None and result.verdict is ProbeVerdict.UNAVAILABLE
    assert len(seen) == 1
    assert str(seen[0].url) == "https://api.linear.app/graphql"


async def test_linear_probe_handles_network_error_without_secret_leak() -> None:
    """Transport errors return unavailable without leaking the submitted key."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Raise an httpx connect error containing no safe verdict."""
        raise httpx.ConnectError(f"failed with {LINEAR_KEY}", request=request)

    async with _client(respond) as http:
        result = await probe_credential(
            CredentialProvider.LINEAR, CredentialKind.API_KEY, LINEAR_KEY, http=http
        )
    assert result is not None and result.verdict is ProbeVerdict.UNAVAILABLE
    assert LINEAR_KEY not in result.detail


@pytest.mark.parametrize(
    "bad_secret",
    [
        "syntheticExample\u201d",
        "syntheticExample\x00key",
        "syntheticExample\nkey",
        "synthetic Example key",
    ],
)
async def test_linear_probe_refuses_non_header_safe_secret_before_http(
    bad_secret: str,
) -> None:
    """Non-ASCII, control, or whitespace characters fail safely without sending HTTP."""
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Fail if any HTTP request is attempted for an unencodable header."""
        seen.append(request)
        return httpx.Response(200, json={"data": {"viewer": {"id": "usr-1"}}})

    async with _client(respond) as http:
        with pytest.raises(CredentialShapeRejected) as exc_info:
            await probe_credential(
                CredentialProvider.LINEAR, CredentialKind.API_KEY, bad_secret, http=http
            )
    assert seen == []
    assert bad_secret not in str(exc_info.value)
    assert "ASCII" in str(exc_info.value)


async def test_the_next_service_row_gets_a_probe_from_its_own_endpoint() -> None:
    """A second service provider is a row whose probe uses its own URL."""
    row = dataclasses.replace(
        SERVICE_PROVIDERS["linear"],
        id="other-graphql",
        identity_url="https://api.service.example/graphql",
    )
    probes = _service_identity_probes([row])
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Accept the synthetic viewer query on the custom URL."""
        seen.append(request)
        return httpx.Response(200, json={"data": {"viewer": {"id": "u-2"}}})

    async with _client(respond) as http:
        result = await probes[(row.credential_provider, CredentialKind.API_KEY)](
            LINEAR_KEY, http
        )
    assert result.verdict is ProbeVerdict.ACCEPTED
    assert str(seen[0].url) == "https://api.service.example/graphql"
    assert service_credential_kinds(row.credential_provider, [row]) == frozenset(
        {CredentialKind.API_KEY}
    )
