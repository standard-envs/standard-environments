"""A `grok login` session: parsing, the trial copy, the refresh, the env and the
registration check, against the shape grok 1.0.62 writes (probed 2026-10-18)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from urllib.parse import parse_qs

import httpx
import pytest

from ge_core.credentials.grok_session import (
    GrokSessionInvalid,
    grok_access_token,
    grok_session_entry,
    grok_session_expiry,
    grok_trial_session,
)
from ge_core.credentials.oauth_refresh import (
    _MAX_TOKEN_CHARS,
    GROK_TOKEN_URL,
    SUBSCRIPTION_REFRESH,
    OAuthRefreshRefused,
    OAuthRefreshUnavailable,
    refresh_grok_session,
)
from ge_core.models.credential import (
    AGENT_CREDENTIAL_FILES,
    CredentialKind,
    CredentialProvider,
    CredentialShapeRejected,
    env_for,
    reject_kind_without_a_path,
    reject_wrong_grok_session,
    usable_kinds_for,
)

SCOPE = "https://auth.x.ai::b1a00492-073a-47ea-816f-4c329264a828"


def _session(**overrides: object) -> str:
    """A session file with every field `grok login` writes, as grok 1.0.62 wrote it."""
    entry: dict[str, object] = {
        "key": "eyJhbGciOiJSUzI1NiJ9.eyJleHAiOjE3OTAwMDAwMDB9.sig",
        "auth_mode": "oidc",
        "create_time": "2026-10-18T23:02:20.040311Z",
        "user_id": "41fa0659-a97e-433f-b31c-892af80ce3c2",
        "email": "someone@example.com",
        "first_name": "Someone",
        "profile_image_asset_id": "users/41fa0659/profile-picture.webp",
        "principal_type": "User",
        "principal_id": "41fa0659-a97e-433f-b31c-892af80ce3c2",
        "team_id": "dd267197-2536-41a4-8d27-4850fa70c302",
        "coding_data_retention_opt_out": True,
        "refresh_token": "rt-old-86-characters",
        "expires_at": "2026-10-19T05:02:20.040311Z",
        "oidc_issuer": "https://auth.x.ai",
        "oidc_client_id": "b1a00492-073a-47ea-816f-4c329264a828",
    }
    entry.update(overrides)
    return json.dumps({SCOPE: entry}, indent=2)


def test_the_entry_access_token_and_expiry_read_from_the_file() -> None:
    """The entry, bearer and expiry come straight from grok's file."""
    _, scope, entry = grok_session_entry(_session())
    assert scope == SCOPE
    assert entry["oidc_client_id"] == "b1a00492-073a-47ea-816f-4c329264a828"
    assert grok_access_token(_session()).startswith("eyJ")
    assert grok_session_expiry(_session()) == datetime(
        2026, 10, 19, 5, 2, 20, 40311, tzinfo=UTC
    )


@pytest.mark.parametrize(
    "blob",
    [
        "not json",
        json.dumps({}),
        json.dumps({"a": {}, "b": {}}),
        _session(key=""),
        _session(oidc_issuer="https://accounts.google.com"),
    ],
)
def test_a_malformed_session_is_refused(blob: str) -> None:
    """Anything but one auth.x.ai sign-in with a key is refused."""
    with pytest.raises(GrokSessionInvalid):
        grok_session_entry(blob)


def test_the_trial_copy_drops_only_the_refresh_token() -> None:
    """The trial copy differs from the upload by the refresh token alone."""
    trial = json.loads(grok_trial_session(_session()))
    original = json.loads(_session())
    assert "refresh_token" not in trial[SCOPE]
    del original[SCOPE]["refresh_token"]
    assert trial == original


def test_env_for_hands_grok_build_the_trial_copy() -> None:
    """grok-build gets the trial copy and no inherited path or key."""
    material = env_for(
        CredentialProvider.XAI, CredentialKind.OAUTH_SUBSCRIPTION, _session()
    )
    assert set(material.env) == {"GROK_AUTH_JSON"}
    assert "refresh_token" not in material.env["GROK_AUTH_JSON"]
    # Harbor reads the path first, and an inherited key would bill someone else.
    assert {"GROK_AUTH_JSON_PATH", "XAI_API_KEY"} <= material.unset


def test_grok_build_has_a_runner_credential_file_row() -> None:
    """The runner writes the session to the path Harbor reads."""
    (row,) = [row for row in AGENT_CREDENTIAL_FILES if row.harness == "grok-build"]
    assert (row.blob_env, row.path_env) == ("GROK_AUTH_JSON", "GROK_AUTH_JSON_PATH")


def test_registration_refuses_a_session_without_a_refresh_token() -> None:
    """Upload refuses a session the platform could not keep alive."""
    reject_wrong_grok_session(_session())
    with pytest.raises(CredentialShapeRejected, match="refresh token"):
        reject_wrong_grok_session(grok_trial_session(_session()))
    with pytest.raises(CredentialShapeRejected, match="grok login"):
        reject_wrong_grok_session("sk-ant-oat01-" + "x" * 48)


async def test_a_refresh_rotates_the_session_in_grok_s_own_shape() -> None:
    """A refresh posts grok's form and writes the rotated tokens back."""
    posted: list[dict[str, list[str]]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Answer as xAI's token endpoint did."""
        assert str(request.url) == GROK_TOKEN_URL
        assert request.headers["content-type"] == "application/x-www-form-urlencoded"
        posted.append(parse_qs(request.content.decode()))
        # The endpoint's answer as probed 2026-10-18 (values replaced).
        return httpx.Response(
            200,
            json={
                "access_token": "eyJhbGciOiJSUzI1NiJ9.eyJuZXcifQ.sig",
                "token_type": "Bearer",
                "expires_in": 21600,
                "refresh_token": "rt-new-86-characters",
                "scope": "openid profile email offline_access grok-cli:access",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        refreshed = await refresh_grok_session(
            _session(), http=http, now=datetime(2026, 10, 19, 4, 0, tzinfo=UTC)
        )

    assert posted == [
        {
            "grant_type": ["refresh_token"],
            "refresh_token": ["rt-old-86-characters"],
            "client_id": ["b1a00492-073a-47ea-816f-4c329264a828"],
        }
    ]
    entry = json.loads(refreshed.blob)[SCOPE]
    assert entry["key"] == "eyJhbGciOiJSUzI1NiJ9.eyJuZXcifQ.sig"
    assert entry["refresh_token"] == "rt-new-86-characters"
    assert entry["expires_at"] == "2026-10-19T10:00:00.000000Z"
    assert refreshed.expires_at == datetime(2026, 10, 19, 10, 0, tzinfo=UTC)
    # Everything else grok wrote survives the rotation.
    assert entry["team_id"] == "dd267197-2536-41a4-8d27-4850fa70c302"


async def test_a_long_grok_refresh_token_is_not_stored() -> None:
    """A replacement refresh token past the cap is not written into the session."""
    huge = "r" * (_MAX_TOKEN_CHARS + 1)

    def respond(_request: httpx.Request) -> httpx.Response:
        """A token reply whose refresh token is too long to store."""
        return httpx.Response(
            200,
            json={
                "access_token": "eyJhbGciOiJSUzI1NiJ9.eyJuZXcifQ.sig",
                "expires_in": 21600,
                "refresh_token": huge,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(OAuthRefreshUnavailable, match="unusable token") as raised:
            await refresh_grok_session(_session(), http=http)
    assert huge not in str(raised.value)


async def test_a_refused_or_spent_session_raises_refused() -> None:
    """A refused exchange or a spent session asks for a new sign-in."""

    def refuse(request: httpx.Request) -> httpx.Response:
        """Refuse the refresh token."""
        return httpx.Response(400, json={"error": "invalid_grant"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as http:
        with pytest.raises(OAuthRefreshRefused):
            await refresh_grok_session(_session(), http=http)
        with pytest.raises(OAuthRefreshRefused, match="no refresh token"):
            await refresh_grok_session(grok_trial_session(_session()), http=http)


def test_grok_refreshes_through_its_own_row_with_a_five_hour_lead() -> None:
    """xAI's refresh row holds grok's refresher, expiry and leads."""
    row = SUBSCRIPTION_REFRESH[
        (CredentialProvider.XAI, CredentialKind.OAUTH_SUBSCRIPTION)
    ]
    assert row.refresh is refresh_grok_session
    assert row.preflight_lead.total_seconds() == 5 * 3600
    assert row.expiry(_session()) == grok_session_expiry(_session())


def test_a_naive_expiry_reads_as_utc() -> None:
    """A hand-edited `expires_at` without a zone is grok's UTC, never a naive time the
    sweep cannot compare with its own clock."""
    expiry = grok_session_expiry(_session(expires_at="2026-10-19T05:02:20"))
    assert expiry == datetime(2026, 10, 19, 5, 2, 20, tzinfo=UTC)


def test_a_malformed_session_is_never_handed_to_a_trial_whole() -> None:
    """A stored blob that no longer parses is refused, not passed on with its refresh
    token for the trial to spend."""
    broken = json.dumps({"a": {"refresh_token": "rt"}, "b": {}})
    with pytest.raises(GrokSessionInvalid):
        grok_trial_session(broken)
    with pytest.raises(GrokSessionInvalid):
        env_for(CredentialProvider.XAI, CredentialKind.OAUTH_SUBSCRIPTION, broken)


def test_a_grok_session_is_a_usable_kind_despite_the_probe_value() -> None:
    """The path probes pass a placeholder; bad material must not read as no path."""
    assert CredentialKind.OAUTH_SUBSCRIPTION in usable_kinds_for(CredentialProvider.XAI)
    reject_kind_without_a_path(
        CredentialProvider.XAI, CredentialKind.OAUTH_SUBSCRIPTION
    )


async def test_a_refresh_without_a_replacement_token_is_refused() -> None:
    """The old token is spent once xAI answers, so keeping it would only fail later."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Answer as xAI's token endpoint did."""
        return httpx.Response(
            200, json={"access_token": "eyJ.new.sig", "expires_in": 21600}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(OAuthRefreshRefused, match="replacement refresh token"):
            await refresh_grok_session(_session(), http=http)


async def test_an_out_of_range_lifetime_falls_back_to_the_token_s_own_expiry() -> None:
    """A huge `expires_in` would overflow the clock; the token's own `exp` decides."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Answer with a lifetime no datetime can hold."""
        return httpx.Response(
            200,
            json={
                "access_token": "eyJhbGciOiJub25lIn0.eyJleHAiOjE3OTAwMDAwMDB9.sig",
                "refresh_token": "rt-new",
                "expires_in": 10**20,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        refreshed = await refresh_grok_session(_session(), http=http)
    assert refreshed.expires_at == datetime.fromtimestamp(1_790_000_000, UTC)


def test_a_deeply_nested_upload_is_a_shape_rejection_not_a_crash() -> None:
    """JSON nested past the decoder's recursion limit is refused like any bad file."""
    with pytest.raises(CredentialShapeRejected):
        reject_wrong_grok_session("[" * 100_000 + "]" * 100_000)
