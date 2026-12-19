"""WorkOS recovery validates provider and subject and tolerates unavailable profiles."""

import asyncio

import httpx
import pytest

from ge_api.services.workos_users import WorkOSUsers


async def test_profile_lookup_is_scoped_to_the_configured_provider():
    """Read only the matching trusted subject's names and email."""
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
    assert len(calls) == 1
    assert calls[0].headers["Authorization"] == "Bearer secret"
    assert calls[0].method == "GET"
    assert (
        str(calls[0].url) == "https://api.workos.com/user_management/users/user_alice"
    )


async def test_profile_lookup_reads_a_subject_of_any_length():
    """A long WorkOS user id is still looked up, not dropped before the request."""
    subject = "user_" + "a" * 260
    calls = []

    def reply(request):
        """Record the lookup and answer for the long subject."""
        calls.append(request)
        return httpx.Response(200, json={"id": subject, "email": "long@example.com"})

    client = WorkOSUsers(
        "secret", "oidc:configured", transport=httpx.MockTransport(reply)
    )
    profile = await client.get("oidc:configured", subject)
    assert profile is not None and profile.email == "long@example.com"
    assert [request.url.path for request in calls] == [
        f"/user_management/users/{subject}"
    ]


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
async def test_failed_or_mismatched_lookup_returns_no_identity_data(status, body):
    """An outage or unexpected response cannot populate another account's profile."""
    calls = []

    def reply(request):
        """Return the selected failure response."""
        calls.append(request)
        return httpx.Response(status, json=body)

    client = WorkOSUsers("secret", "provider", transport=httpx.MockTransport(reply))
    assert await client.get("provider", "user_alice") is None
    assert len(calls) == 1


async def test_invalid_optional_name_does_not_discard_the_email():
    """An unusable upstream name leaves a field to fill without losing the email."""

    def reply(request):
        """Return invalid optional names alongside a valid recovery email."""
        return httpx.Response(
            200,
            json={
                "id": "user_alice",
                "email": "alice@example.com",
                "first_name": "\u202eAlice",
                "last_name": None,
            },
        )

    client = WorkOSUsers("secret", "provider", transport=httpx.MockTransport(reply))
    profile = await client.get("provider", "user_alice")
    assert profile.email == "alice@example.com"
    assert profile.first_name is None


async def test_distinct_subjects_do_not_wait_for_each_others_lookup():
    """A stalled upstream request cannot serialize unrelated sign-ins."""
    both_started = asyncio.Event()
    calls = []

    async def reply(request):
        """Wait until both independent lookups have reached the upstream."""
        calls.append(request)
        if len(calls) == 2:
            both_started.set()
        await both_started.wait()
        subject = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={"id": subject, "email": "a@example.com"})

    client = WorkOSUsers("secret", "provider", transport=httpx.MockTransport(reply))
    results = await asyncio.wait_for(
        asyncio.gather(
            client.get("provider", "user_alice"), client.get("provider", "user_bob")
        ),
        timeout=30,
    )
    assert all(result is not None for result in results)


async def test_timeout_returns_without_identity_data(monkeypatch):
    """The upstream total deadline bounds a stalled transport."""
    from ge_core.adapters.oidc_identity import _JWKS_DEADLINE_SECONDS

    deadline = asyncio.timeout
    requested_deadlines = []

    def short_deadline(seconds):
        """Record the real budget while accelerating expiry in the test."""
        requested_deadlines.append(seconds)
        return deadline(0.01)

    monkeypatch.setattr(asyncio, "timeout", short_deadline)

    async def reply(request):
        """Wait beyond the lookup deadline."""
        await asyncio.sleep(1)
        raise AssertionError("lookup deadline did not cancel the transport")

    client = WorkOSUsers("secret", "provider", transport=httpx.MockTransport(reply))
    assert await client.get("provider", "user_alice") is None

    # Reserve three seconds for database and HTTP overhead inside the web's 10s abort.
    assert sum(requested_deadlines) + _JWKS_DEADLINE_SECONDS <= 7


@pytest.mark.parametrize(
    ("answer", "verified"),
    [
        ({"email_verified": True}, "alice@example.com"),
        ({"email_verified": False}, None),
        ({"email_verified": None}, None),
        ({"email_verified": "true"}, None),
        ({"email_verified": 1}, None),
        ({}, None),
    ],
)
async def test_only_a_literal_true_verifies_the_email(answer, verified):
    """Any other answer leaves the email unverified and still keeps the profile."""

    def reply(request):
        """Return the profile with the selected verification answer."""
        user = {"id": "user_alice", "email": "Alice@Example.com", "first_name": "Al"}
        return httpx.Response(200, json=user | answer)

    client = WorkOSUsers("secret", "provider", transport=httpx.MockTransport(reply))
    profile = await client.get("provider", "user_alice")
    assert profile.verified_email == verified
    assert (profile.email, profile.first_name) == ("Alice@Example.com", "Al")
