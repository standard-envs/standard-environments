"""POST /settings/credentials/usage reads the caller's live credentials only."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
from datetime import timedelta

import httpx
import pytest

from ge_api.testing import as_user
from ge_core.adapters.local_secrets import LocalFileSecretStore

ANTHROPIC = "sk-ant-oat01-" + "A9x_Kd3" * 8
DEEPSEEK = "sk-deepseek-" + "Qw8Ex2m" * 4
OTHER = "sk-ant-oat01-" + "Zm4Qp7n" * 8
GROK_ACCESS = "grok-access-not-for-the-wire"


def _jwt(exp: int) -> str:
    """An unverified JWT whose only claim is `exp`, so refresh stays not due."""
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode()
    return f"eyJhbGciOiJub25lIn0.{payload.rstrip('=')}.sig"


OPENAI = json.dumps(
    {
        "tokens": {
            "access_token": _jwt(2_000_000_000),
            "refresh_token": "rt_usage_check_not_for_the_wire",
            "account_id": "acct-usage",
        },
        "auth_mode": "chatgpt",
    }
)
GROK = json.dumps(
    {
        "https://auth.x.ai::client": {
            "key": GROK_ACCESS,
            "oidc_client_id": "client",
            "oidc_issuer": "https://auth.x.ai",
            "refresh_token": "rt-grok-usage",
            "expires_at": "2033-05-18T03:33:20Z",
        }
    }
)


@pytest.fixture(autouse=True)
def secret_store(api_app, tmp_path):
    """Keep credential material in the test temp directory, and allow BYOK keys."""
    store = LocalFileSecretStore(tmp_path / "secrets")
    settings = api_app.state.services.settings.model_copy(
        update={"cheaperinference_byok_enabled": True}
    )
    api_app.state.services = dataclasses.replace(
        api_app.state.services, secrets=store, settings=settings
    )
    return store


def _body(**overrides: object) -> dict[str, object]:
    """One credential create body. Overrides replace the Anthropic default."""
    return {
        "provider": "anthropic",
        "kind": "oauth_subscription",
        "label": "claude",
        "secret": ANTHROPIC,
    } | overrides


def _respond(request: httpx.Request) -> httpx.Response:
    """The stand-in payloads for the providers a click can call."""
    if request.url.path == "/user/balance":
        return httpx.Response(503, json={"error": DEEPSEEK})
    if request.url.path == "/backend-api/wham/usage":
        return httpx.Response(
            200,
            json={
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 11,
                        "limit_window_seconds": 18000,
                        "reset_at": 1762376399,
                    }
                }
            },
        )
    if request.url.path == "/v1/billing":
        return httpx.Response(
            200,
            json={
                "config": {
                    "creditUsagePercent": 21,
                    "currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY"},
                }
            },
        )
    raise AssertionError(f"unexpected usage call {request.url}")


@pytest.fixture
def no_provider_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Registration's catalog probe is a different read from usage."""

    async def allow(provider, kind, secret, store) -> None:
        """Accept any stored material. This test is not the catalog probe."""
        del provider, kind, secret, store

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", allow)


@pytest.fixture
def usage_transport(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """The click's HTTP client, with the calls it actually made."""
    seen: list[httpx.Request] = []

    def client() -> httpx.AsyncClient:
        """An HTTP client that records each call and answers from _respond."""

        def respond(request: httpx.Request) -> httpx.Response:
            """Record one call and answer with the stand-in payload."""
            seen.append(request)
            return _respond(request)

        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    monkeypatch.setattr("ge_api.routers.settings.usage_http_client", client)

    async def claude_events(token: str) -> list[dict[str, object]]:
        """One Anthropic window, so the click does not start the Agent SDK."""
        del token
        return [
            {
                "rate_limit_type": "five_hour",
                "utilization": 0.06,
                "resets_at": 1762376399,
                "status": "allowed",
            }
        ]

    monkeypatch.setattr(
        "ge_core.credentials.usage._anthropic_sdk_events", claude_events
    )
    return seen


async def test_usage_is_the_callers_live_credentials_and_hides_secrets(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
    usage_transport: list[httpx.Request],
) -> None:
    """A failed reader stays in the list, and nobody else's secret is read."""
    del no_provider_validation
    owner = as_user(users["contributor"])
    other = as_user(users["reviewer"])
    anthropic = await client.post("/settings/credentials", json=_body(), headers=owner)
    deepseek = await client.post(
        "/settings/credentials",
        json=_body(
            provider="deepseek", kind="api_key", label="deepseek", secret=DEEPSEEK
        ),
        headers=owner,
    )
    openai = await client.post(
        "/settings/credentials",
        json=_body(
            provider="openai",
            kind="oauth_subscription",
            label="codex",
            secret=OPENAI,
        ),
        headers=owner,
    )
    grok = await client.post(
        "/settings/credentials",
        json=_body(
            provider="xai", kind="oauth_subscription", label="grok", secret=GROK
        ),
        headers=owner,
    )
    revoked = await client.post(
        "/settings/credentials",
        json=_body(label="old", secret=ANTHROPIC + "revoked"),
        headers=owner,
    )
    foreign = await client.post(
        "/settings/credentials",
        json=_body(label="theirs", secret=OTHER),
        headers=other,
    )
    created = [anthropic, deepseek, openai, grok, revoked, foreign]
    assert [item.status_code for item in created] == [201, 201, 201, 201, 201, 201]
    revoked_id = revoked.json()["credential_id"]
    gone = await client.delete(f"/settings/credentials/{revoked_id}", headers=owner)
    assert gone.status_code == 200, gone.text

    response = await client.post("/settings/credentials/usage", headers=owner)

    assert response.status_code == 200, response.text
    body = response.text
    for secret in (
        ANTHROPIC,
        DEEPSEEK,
        OTHER,
        OPENAI,
        "rt_usage_check_not_for_the_wire",
        GROK_ACCESS,
        "rt-grok-usage",
    ):
        assert secret not in body
    rows = {row["credential_id"]: row for row in response.json()}
    assert foreign.json()["credential_id"] not in rows
    assert revoked_id not in rows
    assert set(rows) == {
        anthropic.json()["credential_id"],
        deepseek.json()["credential_id"],
        openai.json()["credential_id"],
        grok.json()["credential_id"],
    }
    claude = rows[anthropic.json()["credential_id"]]
    assert claude["status"] == "ok"
    assert claude["windows"][0]["used_percent"] == 6
    assert claude["windows"][0]["remaining_percent"] == 94
    assert claude["windows"][0]["label"] == "5h"
    assert rows[deepseek.json()["credential_id"]]["status"] == "unavailable"
    assert "503" in rows[deepseek.json()["credential_id"]]["detail"]
    codex = rows[openai.json()["credential_id"]]
    assert codex["status"] == "ok"
    assert codex["windows"][0]["label"] == "5h"
    assert codex["windows"][0]["remaining_percent"] == 89
    grok_row = rows[grok.json()["credential_id"]]
    assert grok_row["status"] == "ok"
    assert grok_row["windows"][0]["label"] == "week"
    assert grok_row["windows"][0]["remaining_percent"] == 79
    assert {request.url.path for request in usage_transport} == {
        "/user/balance",
        "/backend-api/wham/usage",
        "/v1/billing",
    }
    codex_call = next(
        request
        for request in usage_transport
        if request.url.path == "/backend-api/wham/usage"
    )
    assert codex_call.headers["chatgpt-account-id"] == "acct-usage"


async def test_a_due_refresh_commits_before_the_provider_read(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
    usage_transport: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A due refresh ends its transaction before the allowance read starts."""
    del no_provider_validation, usage_transport
    order: list[str] = []

    async def refresh(session, store, **kwargs):
        """A refresh that takes a transaction lock and publishes nothing."""
        del store, kwargs
        commit = session.commit

        async def committed():
            order.append("commit")
            await commit()

        session.commit = committed
        order.append("refresh")
        return None

    async def read(provider, kind, secret, *, http):
        """Record that the allowance read ran, without calling a provider."""
        del provider, kind, secret, http
        order.append("read")
        from ge_core.credentials.usage import UsageRead, UsageStatus

        return UsageRead(UsageStatus.OK, "")

    monkeypatch.setattr(
        "ge_api.services.credential_usage.refresh_subscription_credential_if_due",
        refresh,
    )
    monkeypatch.setattr("ge_api.services.credential_usage.read_usage", read)
    owner = as_user(users["contributor"])
    created = await client.post(
        "/settings/credentials",
        json=_body(
            provider="openai",
            kind="oauth_subscription",
            label="expired codex",
            secret=json.dumps(
                {
                    "tokens": {
                        "access_token": _jwt(1),
                        "refresh_token": "rt_due_not_for_the_wire",
                        "account_id": "acct-due",
                    },
                    "auth_mode": "chatgpt",
                }
            ),
        ),
        headers=owner,
    )
    assert created.status_code == 201, created.text

    response = await client.post("/settings/credentials/usage", headers=owner)

    assert response.status_code == 200, response.text
    assert order == ["refresh", "commit", "read"]


async def test_a_fresh_sign_in_is_rechecked_when_the_click_reaches_it(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token that is fresh at the list is checked again before it is read."""
    del no_provider_validation
    seen: list[object] = []

    async def refresh(session, store, **kwargs):
        """Record the recheck. The token is still fresh, so publish nothing."""
        del session, store
        seen.append(kwargs["within"])
        return None

    async def read(provider, kind, secret, *, http):
        """The allowance read still runs after the recheck."""
        del provider, kind, secret, http
        from ge_core.credentials.usage import UsageRead, UsageStatus

        return UsageRead(UsageStatus.OK, "")

    monkeypatch.setattr(
        "ge_api.services.credential_usage.refresh_subscription_credential_if_due",
        refresh,
    )
    monkeypatch.setattr("ge_api.services.credential_usage.read_usage", read)
    owner = as_user(users["contributor"])
    created = await client.post(
        "/settings/credentials",
        json=_body(
            provider="openai",
            kind="oauth_subscription",
            label="fresh codex",
            secret=OPENAI,
        ),
        headers=owner,
    )
    assert created.status_code == 201, created.text

    response = await client.post("/settings/credentials/usage", headers=owner)

    assert response.status_code == 200, response.text
    assert seen == [timedelta(0)]


async def test_a_sign_in_is_rechecked_inside_its_read_slot(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second sign-in is rechecked only after the first read has started."""
    del no_provider_validation
    order: list[str] = []
    release = asyncio.Event()

    async def refresh(session, store, **kwargs):
        """Record the recheck. The second one runs while the first read waits."""
        del session, store, kwargs
        order.append("refresh")
        if order.count("refresh") == 2:
            release.set()
        return None

    async def read(provider, kind, secret, *, http):
        """Hold the first read open until the other sign-in has been rechecked."""
        del provider, kind, secret, http
        order.append("read")
        if order.count("read") == 1:
            await release.wait()
        from ge_core.credentials.usage import UsageRead, UsageStatus

        return UsageRead(UsageStatus.OK, "")

    monkeypatch.setattr(
        "ge_api.services.credential_usage.refresh_subscription_credential_if_due",
        refresh,
    )
    monkeypatch.setattr("ge_api.services.credential_usage.read_usage", read)
    owner = as_user(users["contributor"])
    first = await client.post(
        "/settings/credentials",
        json=_body(
            provider="openai",
            kind="oauth_subscription",
            label="codex one",
            secret=OPENAI,
        ),
        headers=owner,
    )
    second = await client.post(
        "/settings/credentials",
        json=_body(
            provider="xai",
            kind="oauth_subscription",
            label="grok one",
            secret=GROK,
        ),
        headers=owner,
    )
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text

    response = await asyncio.wait_for(
        client.post("/settings/credentials/usage", headers=owner),
        timeout=5,
    )

    assert response.status_code == 200, response.text
    assert order[0] == "refresh"
    assert order[1] == "read"
    assert order.count("refresh") == 2


async def test_an_api_key_commits_the_list_before_its_read(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A credential that needs no refresh still ends the list transaction first."""
    del no_provider_validation
    order: list[str] = []

    async def listing(session, *, user_id):
        """Record the commit that closes the credential list."""
        from ge_api.services.credentials import list_credentials as real

        rows = await real(session, user_id=user_id)
        commit = session.commit

        async def committed():
            """Note this commit, then perform it."""
            order.append("commit")
            await commit()

        session.commit = committed
        return rows

    async def read(provider, kind, secret, *, http):
        """Record that the allowance read ran."""
        del provider, kind, secret, http
        order.append("read")
        from ge_core.credentials.usage import UsageRead, UsageStatus

        return UsageRead(UsageStatus.OK, "")

    monkeypatch.setattr("ge_api.services.credential_usage.list_credentials", listing)
    monkeypatch.setattr("ge_api.services.credential_usage.read_usage", read)
    owner = as_user(users["contributor"])
    created = await client.post(
        "/settings/credentials",
        json=_body(
            provider="deepseek", kind="api_key", label="deepseek", secret=DEEPSEEK
        ),
        headers=owner,
    )
    assert created.status_code == 201, created.text

    response = await client.post("/settings/credentials/usage", headers=owner)

    assert response.status_code == 200, response.text
    assert order == ["commit", "read"]


@pytest.mark.parametrize(
    ("kind", "detail"),
    [
        ("refused", "The sign-in needs to be connected again."),
        ("unavailable", "The sign-in could not be refreshed."),
        ("store", "The sign-in could not be refreshed."),
    ],
)
async def test_a_refresh_failure_leaves_the_other_row(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    detail: str,
) -> None:
    """One sign-in that cannot refresh stays one row and leaves the other."""
    del no_provider_validation
    from ge_core.credentials.oauth_refresh import (
        OAuthRefreshRefused,
        OAuthRefreshUnavailable,
    )

    raised: Exception
    if kind == "refused":
        raised = OAuthRefreshRefused("refresh-refused")
    elif kind == "unavailable":
        raised = OAuthRefreshUnavailable("refresh-down")
    else:
        raised = RuntimeError("vault object failed authentication")

    async def refresh(session, store, **kwargs):
        """The provider will not rotate this sign-in."""
        del session, store, kwargs
        raise raised

    async def read(provider, kind, secret, *, http):
        """The other credential still has an allowance."""
        del provider, kind, secret, http
        from ge_core.credentials.usage import UsageRead, UsageStatus

        return UsageRead(UsageStatus.OK, "")

    monkeypatch.setattr(
        "ge_api.services.credential_usage.refresh_subscription_credential_if_due",
        refresh,
    )
    monkeypatch.setattr("ge_api.services.credential_usage.read_usage", read)
    owner = as_user(users["contributor"])
    due = await client.post(
        "/settings/credentials",
        json=_body(
            provider="openai",
            kind="oauth_subscription",
            label="expired codex",
            secret=json.dumps(
                {
                    "tokens": {
                        "access_token": _jwt(1),
                        "refresh_token": "rt_refused_not_for_the_wire",
                        "account_id": "acct-refused",
                    },
                    "auth_mode": "chatgpt",
                }
            ),
        ),
        headers=owner,
    )
    other = await client.post(
        "/settings/credentials",
        json=_body(
            provider="deepseek", kind="api_key", label="deepseek", secret=DEEPSEEK
        ),
        headers=owner,
    )
    assert due.status_code == 201, due.text
    assert other.status_code == 201, other.text

    response = await client.post("/settings/credentials/usage", headers=owner)

    assert response.status_code == 200, response.text
    rows = {row["credential_id"]: row for row in response.json()}
    assert rows[due.json()["credential_id"]]["detail"] == detail
    assert rows[other.json()["credential_id"]]["status"] == "ok"
    assert "refresh-refused" not in response.text
    assert "refresh-down" not in response.text
    assert "vault object failed authentication" not in response.text


async def test_a_refresh_someone_else_finished_reads_the_new_secret(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lock that finds the token already fresh reads that new secret."""
    del no_provider_validation
    seen: list[str] = []

    async def refresh(session, store, **kwargs):
        """Another request already rotated the row. This one publishes nothing."""
        from sqlalchemy import update

        from ge_api.db.tables.credentials import UserCredential

        new_ref = await store.put("fresh-token-not-for-the-wire")
        await session.execute(
            update(UserCredential)
            .where(UserCredential.credential_id == kwargs["credential_id"])
            .values(secret_ref=new_ref)
        )
        return None

    async def read(provider, kind, secret, *, http):
        """Record the secret the allowance read actually received."""
        del provider, kind, http
        seen.append(secret)
        from ge_core.credentials.usage import UsageRead, UsageStatus

        return UsageRead(UsageStatus.OK, "")

    monkeypatch.setattr(
        "ge_api.services.credential_usage.refresh_subscription_credential_if_due",
        refresh,
    )
    monkeypatch.setattr("ge_api.services.credential_usage.read_usage", read)
    owner = as_user(users["contributor"])
    created = await client.post(
        "/settings/credentials",
        json=_body(
            provider="openai",
            kind="oauth_subscription",
            label="rotated codex",
            secret=json.dumps(
                {
                    "tokens": {
                        "access_token": _jwt(1),
                        "refresh_token": "rt_rotated_not_for_the_wire",
                        "account_id": "acct-rotated",
                    },
                    "auth_mode": "chatgpt",
                }
            ),
        ),
        headers=owner,
    )
    assert created.status_code == 201, created.text

    response = await client.post("/settings/credentials/usage", headers=owner)

    assert response.status_code == 200, response.text
    assert seen == ["fresh-token-not-for-the-wire"]


async def test_one_secret_store_failure_leaves_the_other_row(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
    secret_store: LocalFileSecretStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One vault failure is that row. The other credential is still checked."""
    del no_provider_validation
    real_get = secret_store.get
    failed = False

    async def get(ref: str) -> str:
        """Fail the first load the way a KMS decrypt failure does."""
        nonlocal failed
        if not failed:
            failed = True
            raise RuntimeError("vault object failed authentication")
        return await real_get(ref)

    async def read(provider, kind, secret, *, http):
        """The surviving credential still has an allowance."""
        del provider, kind, secret, http
        from ge_core.credentials.usage import UsageRead, UsageStatus

        return UsageRead(UsageStatus.OK, "")

    monkeypatch.setattr(secret_store, "get", get)
    monkeypatch.setattr("ge_api.services.credential_usage.read_usage", read)
    owner = as_user(users["contributor"])
    first = await client.post(
        "/settings/credentials",
        json=_body(label="claude", secret=ANTHROPIC),
        headers=owner,
    )
    second = await client.post(
        "/settings/credentials",
        json=_body(
            provider="deepseek", kind="api_key", label="deepseek", secret=DEEPSEEK
        ),
        headers=owner,
    )
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text

    response = await client.post("/settings/credentials/usage", headers=owner)

    assert response.status_code == 200, response.text
    rows = {row["credential_id"]: row for row in response.json()}
    assert rows[first.json()["credential_id"]]["detail"] == (
        "The stored credential could not be read."
    )
    assert rows[second.json()["credential_id"]]["status"] == "ok"
    assert "vault object failed authentication" not in response.text


async def test_one_reader_failing_leaves_the_other_rows(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unexpected reader error is one unavailable row, not a failed click."""
    del no_provider_validation

    async def read(provider, kind, secret, *, http):
        """Raise the header error a non-ASCII account id produces."""
        del provider, kind, secret, http
        raise UnicodeEncodeError("ascii", "café", 3, 4, "ordinal not in range")

    monkeypatch.setattr("ge_api.services.credential_usage.read_usage", read)
    owner = as_user(users["contributor"])
    created = await client.post(
        "/settings/credentials",
        json=_body(label="claude", secret=ANTHROPIC),
        headers=owner,
    )
    assert created.status_code == 201, created.text

    response = await client.post("/settings/credentials/usage", headers=owner)

    assert response.status_code == 200, response.text
    row = response.json()[0]
    assert row["status"] == "unavailable"
    assert row["detail"] == "The provider did not answer."
    assert "café" not in response.text


async def test_the_usage_window_refuses_the_next_check(
    client: httpx.AsyncClient,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A principal's next check inside the window is a 429."""
    from ge_api.routers import settings as settings_router

    settings_router._USAGE_RECENT.clear()
    monkeypatch.setattr(settings_router, "_USAGE_WINDOW_LIMIT", 1)
    headers = as_user(users["contributor"])

    first = await client.post("/settings/credentials/usage", headers=headers)
    second = await client.post("/settings/credentials/usage", headers=headers)

    assert first.status_code == 200, first.text
    assert second.status_code == 429, second.text
