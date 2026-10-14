"""WorkOS recovery validates provider and subject and tolerates unavailable profiles."""

import httpx
import pytest

from ge_api.services.workos_users import WorkOSUsers


async def test_profile_lookup_is_cached_and_scoped_to_the_configured_provider():
    """Read the matching subject's names and email with bounded repeated calls."""
    calls = []

    def reply(request):
        """Record the authoritative user lookup."""
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "id": "user_alice",
                "email": "alice@example.com",
                "first_name": "Alice",
                "last_name": "Smith",
            },
        )

    client = WorkOSUsers(
        "secret", "oidc:configured", transport=httpx.MockTransport(reply)
    )
    assert await client.get("oidc:other", "user_alice") is None
    assert await client.get("oidc:configured", "../user_alice") is None
    first = await client.get("oidc:configured", "user_alice")
    assert first.email == "alice@example.com"
    assert first.first_name == "Alice"
    assert await client.get("oidc:configured", "user_alice") == first
    assert len(calls) == 1
    assert calls[0].headers["Authorization"] == "Bearer secret"


@pytest.mark.parametrize(
    "status,body",
    [
        (503, {}),
        (401, {}),
        (404, {}),
        (200, {"id": "user_other", "email": "wrong@example.com"}),
        (200, {"id": "user_alice", "email": None}),
    ],
)
async def test_failed_or_mismatched_lookup_is_cached_without_identity_data(
    status, body
):
    """An outage or unexpected response cannot populate another account's profile."""
    calls = []

    def reply(request):
        """Return the selected failure response."""
        calls.append(request)
        return httpx.Response(status, json=body)

    client = WorkOSUsers("secret", "provider", transport=httpx.MockTransport(reply))
    assert await client.get("provider", "user_alice") is None
    assert await client.get("provider", "user_alice") is None
    assert len(calls) == 1


async def test_invalid_optional_name_does_not_discard_the_email():
    """An unusable upstream name leaves a field to fill without losing the email."""
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={
                "id": "user_alice",
                "email": "alice@example.com",
                "first_name": "\u202eAlice",
                "last_name": None,
            },
        )
    )
    client = WorkOSUsers("secret", "provider", transport=transport)
    profile = await client.get("provider", "user_alice")
    assert profile.email == "alice@example.com"
    assert profile.first_name is None
