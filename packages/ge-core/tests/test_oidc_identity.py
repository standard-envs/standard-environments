"""Signed-token authentication rejects forged authority and untrusted key sources."""

import asyncio
import base64
import json
import logging
import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from ge_core.adapters.oidc_identity import OidcIdentity
from ge_core.config import IdentitySettings
from ge_core.ports.identity import Principal, Role


@pytest.fixture
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def token(key, **claims):
    return jwt.encode(
        {
            "iss": "https://api.workos.com/",
            "sub": "user_alice",
            "sid": "session_1",
            "iat": int(time.time()),
            "exp": int(time.time()) + 300,
            **claims,
        },
        key,
        algorithm="RS256",
        headers={"kid": "key_1"},
    )


def setup_identity(key, *, handler=None, audience=None, clock=time.monotonic):
    repository = AsyncMock()
    repository.resolve.return_value = Principal(
        user_id="ge-alice", role=Role.CONTRIBUTOR
    )
    repository.principal_for_identity.return_value = repository.resolve.return_value
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk["kid"] = "key_1"
    requests = []

    async def serve(request):
        requests.append(request)
        if handler is None:
            return httpx.Response(200, json={"keys": [jwk]})
        result = handler(request)
        result = await result if asyncio.iscoroutine(result) else result
        # A handler returning None defers to the default JWKS.
        return result or httpx.Response(200, json={"keys": [jwk]})

    identity = OidcIdentity(
        IdentitySettings(
            workos_client_id="client_test",
            oidc_issuer="https://api.workos.com/",
            oidc_audience=audience,
        ),
        repository,
        transport=httpx.MockTransport(serve),
        clock=clock,
    )
    return identity, repository, requests


async def test_valid_token_uses_client_scoped_keys_and_ge_permissions(signing_key):
    identity, repository, requests = setup_identity(signing_key)
    principal = await identity.authenticate(
        {"Authorization": f"Bearer {token(signing_key, role='admin')}"}
    )
    assert principal.role is Role.CONTRIBUTOR
    repository.resolve.assert_awaited_once_with(
        "oidc:https://api.workos.com/:client_test",
        "user_alice",
        email=None,
        session_id="session_1",
    )
    assert str(requests[0].url) == "https://api.workos.com/sso/jwks/client_test"


async def test_a_committed_revocation_refuses_the_same_signed_session_next_request(
    signing_key,
):
    """A revoked bearer cannot sign in again or pass stream reauthentication."""
    identity, repository, _ = setup_identity(signing_key)
    principal = repository.resolve.return_value
    revoked = False

    async def lookup(provider, subject, *, session_id=None, email=None):
        """Represent the stored principal state for each signed session."""
        if revoked and session_id == "session_1":
            return None
        return principal

    repository.resolve.side_effect = lookup
    repository.principal_for_identity.side_effect = lookup
    headers = {"Authorization": f"Bearer {token(signing_key)}"}
    assert await identity.authenticate(headers) == principal

    revoked = True
    assert await identity.authenticate(headers) is None
    assert await identity.authenticate_for_stream(headers) is None
    fresh = {"Authorization": f"Bearer {token(signing_key, sid='session_2')}"}
    assert await identity.authenticate(fresh) == principal


@pytest.mark.parametrize(
    "claims",
    [
        {"iss": "https://attacker.test/"},
        {"exp": 1},
        {"iat": 9999999999},
        {"sub": ""},
        {"sub": 1},
        {"sid": ""},
        {"sid": None},
        {"aud": "other-client"},
    ],
)
async def test_invalid_claims_never_resolve_a_user(signing_key, claims):
    identity, repository, _ = setup_identity(signing_key)
    assert (
        await identity.authenticate(
            {"authorization": f"Bearer {token(signing_key, **claims)}"}
        )
        is None
    )
    repository.resolve.assert_not_awaited()


@pytest.mark.parametrize("claim", ["iss", "sub", "sid", "iat", "exp"])
async def test_missing_required_claims(signing_key, claim):
    identity, repository, _ = setup_identity(signing_key)
    claims = jwt.decode(token(signing_key), options={"verify_signature": False})
    del claims[claim]
    encoded = jwt.encode(
        claims, signing_key, algorithm="RS256", headers={"kid": "key_1"}
    )
    assert await identity.authenticate({"authorization": f"Bearer {encoded}"}) is None
    repository.resolve.assert_not_awaited()


async def test_wrong_signature_and_algorithm_cannot_authenticate(signing_key):
    identity, repository, _ = setup_identity(signing_key)
    wrong_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    forged = token(wrong_key)
    symmetric = jwt.encode(
        {"sub": "user_alice"}, "x" * 32, algorithm="HS256", headers={"kid": "key_1"}
    )
    for encoded in [forged, symmetric, "not-a-jwt"]:
        assert (
            await identity.authenticate({"authorization": f"Bearer {encoded}"}) is None
        )
    repository.resolve.assert_not_awaited()


async def test_non_canonical_signature_encoding_cannot_authenticate(signing_key):
    """A validly signed token re-encoded with set padding bits is refused.

    PyJWT before 2.14.0 decoded it leniently, giving one signature many spellings.
    """
    identity, repository, _ = setup_identity(signing_key)
    header, payload, signature = token(signing_key).split(".")
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    malleated = signature[:-1] + alphabet[alphabet.index(signature[-1]) ^ 1]
    encoded = f"{header}.{payload}.{malleated}"
    assert await identity.authenticate({"authorization": f"Bearer {encoded}"}) is None
    repository.resolve.assert_not_awaited()


async def test_development_headers_and_missing_auth_never_fallback(signing_key):
    identity, repository, requests = setup_identity(signing_key)
    for headers in [
        {},
        {"X-Dev-User": "dev-admin"},
        {"Authorization": "Bearer ge-sk-admin"},
    ]:
        assert await identity.authenticate(headers) is None
    repository.resolve.assert_not_awaited()
    assert requests == []


async def test_configured_audience_is_required(signing_key):
    identity, _, _ = setup_identity(signing_key, audience="ge-api")
    assert (
        await identity.authenticate({"authorization": f"Bearer {token(signing_key)}"})
        is None
    )
    assert (
        await identity.authenticate(
            {"authorization": f"Bearer {token(signing_key, aud='ge-api')}"}
        )
        is not None
    )


async def test_key_cache_coalesces_requests_and_bounds_unknown_kids(signing_key):
    identity, _, requests = setup_identity(signing_key)
    headers = {"authorization": f"Bearer {token(signing_key)}"}
    assert all(
        await asyncio.gather(*(identity.authenticate(headers) for _ in range(10)))
    )
    for index in range(20):
        encoded = jwt.encode(
            {}, signing_key, algorithm="RS256", headers={"kid": f"unknown-{index}"}
        )
        assert (
            await identity.authenticate({"authorization": f"Bearer {encoded}"}) is None
        )
    assert len(requests) == 1


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503),
        httpx.Response(302, headers={"location": "https://attacker.test/"}),
        httpx.Response(200, json={"keys": []}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, content=b"x" * 128001),
    ],
)
async def test_key_discovery_outage_and_malformed_responses_fail_closed(
    signing_key, response
):
    identity, repository, requests = setup_identity(
        signing_key, handler=lambda _: response
    )
    for _ in range(2):
        assert (
            await identity.authenticate(
                {"authorization": f"Bearer {token(signing_key)}"}
            )
            is None
        )
    repository.resolve.assert_not_awaited()
    assert len(requests) == 1


async def test_worker_lookup_uses_repository_without_session_token(signing_key):
    identity, repository, requests = setup_identity(signing_key)
    repository.principal_for.return_value = None
    assert await identity.principal_for("suspended-user") is None
    repository.principal_for.assert_awaited_once_with("suspended-user")
    assert requests == []


async def test_key_rotation_and_expired_cache_during_outage(signing_key):
    now = [100.0]
    rotated = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    old = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key()))
    old["kid"] = "key_1"
    new = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(rotated.public_key()))
    new["kid"] = "key_2"
    response = [httpx.Response(200, json={"keys": [old]})]
    identity, repository, requests = setup_identity(
        signing_key, clock=lambda: now[0], handler=lambda _: response[0]
    )
    assert await identity.authenticate(
        {"authorization": f"Bearer {token(signing_key)}"}
    )
    now[0] += 31
    response[0] = httpx.Response(200, json={"keys": [new]})
    claims = jwt.decode(token(signing_key), options={"verify_signature": False})
    encoded = jwt.encode(claims, rotated, algorithm="RS256", headers={"kid": "key_2"})
    assert await identity.authenticate({"authorization": f"Bearer {encoded}"})
    now[0] += 301
    response[0] = httpx.Response(503)
    repository.resolve.reset_mock()
    assert await identity.authenticate({"authorization": f"Bearer {encoded}"}) is None
    repository.resolve.assert_not_awaited()
    assert len(requests) == 3


@pytest.mark.parametrize(
    "settings",
    [
        IdentitySettings(),
        IdentitySettings(
            workos_client_id="client_test", oidc_issuer="http://api.workos.com/"
        ),
        IdentitySettings(
            workos_client_id="../other", oidc_issuer="https://api.workos.com/"
        ),
    ],
)
def test_invalid_configuration_fails_at_wiring(settings):
    with pytest.raises(ValueError):
        OidcIdentity(settings, AsyncMock())


async def test_a_stalled_jwks_stream_fails_the_refresh_within_the_deadline(
    signing_key, monkeypatch
) -> None:
    """Macroscope (PR 239): a slow JWKS body must not hold the key lock; the whole
    fetch has one deadline and a stall is a failed refresh, not a hang."""
    from ge_core.adapters import oidc_identity as module

    monkeypatch.setattr(module, "_JWKS_DEADLINE_SECONDS", 0.2)
    stall = asyncio.Event()

    async def never_finishes(request):
        await stall.wait()
        return httpx.Response(200, json={"keys": []})

    identity, _, _ = setup_identity(signing_key, handler=never_finishes)
    principal = await asyncio.wait_for(
        identity.authenticate({"Authorization": f"Bearer {token(signing_key)}"}),
        timeout=3,
    )
    assert principal is None
    stall.set()


async def test_a_cancelled_first_jwks_fetch_does_not_hold_the_refresh_backoff(
    signing_key, caplog
) -> None:
    """Macroscope (PR 239): a request cancelled mid-fetch (client disconnect) must
    not leave every other login failing for the 30-second backoff window."""
    stall = asyncio.Event()
    entered = asyncio.Event()
    serve_keys = False

    async def handler(request):
        entered.set()
        if not serve_keys:
            await stall.wait()
        return None  # setup_identity serves the real JWKS for a None result

    identity, _, _ = setup_identity(signing_key, handler=handler)
    bearer = {"Authorization": f"Bearer {token(signing_key)}"}
    first = asyncio.create_task(identity.authenticate(bearer))
    await entered.wait()  # CodeRabbit (PR 239): cancel once the fetch is in flight
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    serve_keys = True
    assert await identity.authenticate(bearer) is not None
    assert "signing_key_refresh_failed" not in caplog.text


async def test_the_signed_email_claim_reaches_the_account_resolver(signing_key):
    """The token's verified `email` claim goes to resolve()."""
    identity, repository, _ = setup_identity(signing_key)
    bearer = token(signing_key, email="alice@example.com", email_verified=True)
    assert await identity.authenticate({"Authorization": f"Bearer {bearer}"})
    repository.resolve.assert_awaited_once_with(
        "oidc:https://api.workos.com/:client_test",
        "user_alice",
        email="alice@example.com",
        session_id="session_1",
    )


@pytest.mark.parametrize("email", [None, "", 7, ["a@b.test"], "x" * 321])
async def test_a_missing_or_unusable_email_claim_still_signs_in(signing_key, email):
    """A token without a usable email signs in as before and stores no email."""
    identity, repository, _ = setup_identity(signing_key)
    claims = {} if email is None else {"email": email}
    bearer = token(signing_key, **claims)
    assert await identity.authenticate({"Authorization": f"Bearer {bearer}"})
    repository.resolve.assert_awaited_once_with(
        "oidc:https://api.workos.com/:client_test",
        "user_alice",
        email=None,
        session_id="session_1",
    )


@pytest.mark.parametrize("email_verified", [None, False, "true", 1, 0, ""])
async def test_an_unverified_email_claim_is_ignored(signing_key, email_verified):
    """Email claims without literal `email_verified=True` never reach resolve()."""
    identity, repository, _ = setup_identity(signing_key)
    claims = {"email": "alice@example.com"}
    if email_verified is not None:
        claims["email_verified"] = email_verified
    bearer = token(signing_key, **claims)
    assert await identity.authenticate({"Authorization": f"Bearer {bearer}"})
    repository.resolve.assert_awaited_once_with(
        "oidc:https://api.workos.com/:client_test",
        "user_alice",
        email=None,
        session_id="session_1",
    )


async def test_stream_auth_distinguishes_temporary_jwks_failure(signing_key):
    """A discovery outage stays fail-closed for requests and retryable for streams."""
    from ge_core.adapters.api_key_identity import ApiKeyIdentity
    from ge_core.ports.identity import IdentityUnavailable

    now = [100.0]
    unavailable = [True]
    identity, repository, requests = setup_identity(
        signing_key,
        clock=lambda: now[0],
        handler=lambda _: httpx.Response(503) if unavailable[0] else None,
    )
    wrapped = ApiKeyIdentity(identity, AsyncMock(), "ge-sk-")
    headers = {"Authorization": f"Bearer {token(signing_key)}"}
    assert await wrapped.authenticate(headers) is None
    with pytest.raises(IdentityUnavailable):
        await wrapped.authenticate_for_stream(headers)
    assert len(requests) == 1
    now[0] += 31
    unavailable[0] = False
    assert await wrapped.authenticate_for_stream(headers) is not None
    assert len(requests) == 2
    repository.principal_for_identity.assert_awaited_once_with(
        "oidc:https://api.workos.com/:client_test", "user_alice", session_id="session_1"
    )
    repository.resolve.assert_not_awaited()
    wrong_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    bad = {"Authorization": f"Bearer {token(wrong_key)}"}
    assert await wrapped.authenticate_for_stream(bad) is None


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (httpx.Response(503), "HTTPStatusError"),
        (httpx.Response(200, json={"keys": []}), "IdentityUnavailable"),
        (httpx.Response(200, text="not json"), "JSONDecodeError"),
    ],
)
async def test_failed_key_refresh_logs_once_per_attempt_with_reason_and_elapsed(
    signing_key, response, reason, monkeypatch, caplog
):
    """Failures name their class and duration once, including retries after backoff."""
    from ge_core.adapters import oidc_identity as module
    from ge_core.ports.identity import IdentityUnavailable

    caplog.set_level(logging.WARNING, logger=module.__name__)
    now = [100.0]
    elapsed = [0.0]

    async def unavailable(request):
        """Spend 125 ms fetching a response with no usable signing keys."""
        elapsed[0] += 0.125
        return response

    monkeypatch.setattr(module.time, "perf_counter", lambda: elapsed[0])
    identity, repository, requests = setup_identity(
        signing_key, handler=unavailable, clock=lambda: now[0]
    )
    headers = {"Authorization": f"Bearer {token(signing_key)}"}
    assert await identity.authenticate(headers) is None
    assert await identity.authenticate(headers) is None
    with pytest.raises(IdentityUnavailable):
        await identity.authenticate_for_stream(headers)
    now[0] += 31
    assert await identity.authenticate(headers) is None
    lines = [
        json.loads(record.message.removeprefix("signing_key_refresh_failed "))
        for record in caplog.records
        if record.name == module.__name__
    ]
    assert lines == [
        {"reason": reason, "elapsed_ms": 125.0, "waiters": False},
        {"reason": reason, "elapsed_ms": 125.0, "waiters": False},
    ]
    assert len(requests) == 2
    repository.resolve.assert_not_awaited()
    repository.principal_for_identity.assert_not_awaited()
    assert "Bearer" not in caplog.text
    assert "api.workos.com" not in caplog.text


@pytest.mark.parametrize("cancel_waiter", [False, True])
async def test_failed_key_refresh_reports_waiters_without_duplicate_logs(
    signing_key, caplog, cancel_waiter
):
    """A failed fetch names queued callers while those callers share its failure."""
    from ge_core.adapters import oidc_identity as module
    from ge_core.ports.identity import IdentityUnavailable

    caplog.set_level(logging.WARNING, logger=module.__name__)
    entered = asyncio.Event()
    release = asyncio.Event()
    waiting = asyncio.Event()

    async def unavailable(request):
        """Hold the only HTTP fetch until another authentication waits for it."""
        entered.set()
        await release.wait()
        return httpx.Response(503)

    identity, repository, requests = setup_identity(signing_key, handler=unavailable)
    headers = {"Authorization": f"Bearer {token(signing_key)}"}
    first = asyncio.create_task(identity.authenticate(headers))
    await entered.wait()

    async def stream():
        """Start a stream recheck before releasing the occupied key lock."""
        waiting.set()
        return await identity.authenticate_for_stream(headers)

    second = asyncio.create_task(stream())
    await waiting.wait()
    if cancel_waiter:
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
    release.set()
    assert await first is None
    if not cancel_waiter:
        with pytest.raises(IdentityUnavailable):
            await second
    [record] = [record for record in caplog.records if record.name == module.__name__]
    line = json.loads(record.message.removeprefix("signing_key_refresh_failed "))
    assert line["reason"] == "HTTPStatusError"
    assert line["elapsed_ms"] >= 0
    assert line["waiters"] is (not cancel_waiter)
    assert len(requests) == 1
    repository.resolve.assert_not_awaited()
    repository.principal_for_identity.assert_not_awaited()


async def test_auth_time_claim_is_attached_to_principal_without_iat_fallback(
    signing_key,
):
    """Signed `auth_time` sets UTC `authenticated_at`; absent `auth_time` stays None."""
    identity, _, _ = setup_identity(signing_key)
    auth_ts = int(time.time()) - 120

    fresh = await identity.authenticate(
        {"Authorization": f"Bearer {token(signing_key, auth_time=auth_ts)}"}
    )
    assert fresh is not None
    assert fresh.authenticated_at == datetime.fromtimestamp(auth_ts, tz=UTC)
    assert "authenticated_at" not in fresh.model_dump()

    stream = await identity.authenticate_for_stream(
        {"Authorization": f"Bearer {token(signing_key, auth_time=auth_ts)}"}
    )
    assert stream is not None
    assert stream.authenticated_at == datetime.fromtimestamp(auth_ts, tz=UTC)

    without_auth_time = await identity.authenticate(
        {"Authorization": f"Bearer {token(signing_key)}"}
    )
    assert without_auth_time is not None
    assert without_auth_time.authenticated_at is None


@pytest.mark.parametrize(
    "bad_auth_time", [True, False, "1733328000", 0, -5, 10**20, 10**400]
)
async def test_malformed_auth_time_is_ignored_and_fails_closed(
    signing_key, bad_auth_time
):
    """Unusable `auth_time` values never synthesize a fresh timestamp."""
    identity, _, _ = setup_identity(signing_key)
    principal = await identity.authenticate(
        {"Authorization": f"Bearer {token(signing_key, auth_time=bad_auth_time)}"}
    )
    assert principal is not None
    assert principal.authenticated_at is None


@pytest.mark.parametrize(
    ("kid", "subject", "session_id"),
    [
        pytest.param("k" * 300, "user_alice", "session_1", id="long_kid"),
        pytest.param("key_1", "user_" + "a" * 300, "session_1", id="long_sub"),
        pytest.param("key_1", "user_alice", "session_" + "s" * 300, id="long_sid"),
        pytest.param(
            "k" * 300, "user_" + "a" * 300, "session_" + "s" * 300, id="all_long"
        ),
    ],
)
async def test_long_kid_sub_and_sid_authenticate_without_256_cap(
    signing_key, kid, subject, session_id
):
    """OIDC `kid`, `sub`, and `sid` strings past 256 chars authenticate normally."""
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key()))
    jwk["kid"] = kid
    identity, repository, requests = setup_identity(
        signing_key, handler=lambda _: httpx.Response(200, json={"keys": [jwk]})
    )
    claims = jwt.decode(
        token(signing_key, sub=subject, sid=session_id),
        options={"verify_signature": False},
    )
    encoded = jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": kid})
    headers = {"Authorization": f"Bearer {encoded}"}

    principal = await identity.authenticate(headers)
    assert principal == repository.resolve.return_value
    repository.resolve.assert_awaited_once_with(
        "oidc:https://api.workos.com/:client_test",
        subject,
        email=None,
        session_id=session_id,
    )
    stream = await identity.authenticate_for_stream(headers)
    assert stream == repository.principal_for_identity.return_value
    repository.principal_for_identity.assert_awaited_once_with(
        "oidc:https://api.workos.com/:client_test",
        subject,
        session_id=session_id,
    )
    assert len(requests) == 1


@pytest.mark.parametrize("bad_kid", ["", 123, None])
async def test_empty_or_non_string_kid_is_still_refused(signing_key, bad_kid):
    """Empty or non-string `kid` values remain rejected in headers and JWKS rows."""
    bad_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key()))
    bad_jwk["kid"] = bad_kid
    good_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key()))
    good_jwk["kid"] = "key_1"
    identity, repository, requests = setup_identity(
        signing_key,
        handler=lambda _: httpx.Response(200, json={"keys": [bad_jwk, good_jwk]}),
    )
    claims = jwt.decode(token(signing_key), options={"verify_signature": False})
    if isinstance(bad_kid, str):
        encoded = jwt.encode(
            claims, signing_key, algorithm="RS256", headers={"kid": bad_kid}
        )
    elif bad_kid is None:
        encoded = jwt.encode(claims, signing_key, algorithm="RS256")
    else:
        _, payload, signature = token(signing_key).split(".")
        raw_header = json.dumps({"alg": "RS256", "typ": "JWT", "kid": bad_kid}).encode()
        header_b64 = base64.urlsafe_b64encode(raw_header).rstrip(b"=").decode()
        encoded = f"{header_b64}.{payload}.{signature}"

    assert await identity.authenticate({"Authorization": f"Bearer {encoded}"}) is None
    repository.resolve.assert_not_awaited()
    assert requests == []
    assert (
        await identity.authenticate({"Authorization": f"Bearer {token(signing_key)}"})
        == repository.resolve.return_value
    )
    assert len(requests) == 1
    assert set(identity._keys) == {"key_1"}
