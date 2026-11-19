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

    async def read(provider, kind, secret, *, http, stated=None):
        """Record that the allowance read ran, without calling a provider."""
        del provider, kind, secret, http, stated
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
            label="expired_codex",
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
    # The last commit stores this click's answers, after every read.
    assert order == ["refresh", "commit", "read", "commit"]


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

    async def read(provider, kind, secret, *, http, stated=None):
        """The allowance read still runs after the recheck."""
        del provider, kind, secret, http, stated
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
            label="fresh_codex",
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

    async def read(provider, kind, secret, *, http, stated=None):
        """Hold the first read open until the other sign-in has been rechecked."""
        del provider, kind, secret, http, stated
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
            label="codex_one",
            secret=OPENAI,
        ),
        headers=owner,
    )
    second = await client.post(
        "/settings/credentials",
        json=_body(
            provider="xai",
            kind="oauth_subscription",
            label="grok_one",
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

    async def listing(session, *, user_id, include_revoked=False):
        """Record the commit that closes the credential list."""
        from ge_api.services.credentials import list_credentials as real

        rows = await real(session, user_id=user_id, include_revoked=include_revoked)
        commit = session.commit

        async def committed():
            """Note this commit, then perform it."""
            order.append("commit")
            await commit()

        session.commit = committed
        return rows

    async def read(provider, kind, secret, *, http, stated=None):
        """Record that the allowance read ran."""
        del provider, kind, secret, http, stated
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
    # The last commit stores this click's answers, after the read.
    assert order == ["commit", "read", "commit"]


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

    async def read(provider, kind, secret, *, http, stated=None):
        """The other credential still has an allowance."""
        del provider, kind, secret, http, stated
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
            label="expired_codex",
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

    async def read(provider, kind, secret, *, http, stated=None):
        """Record the secret the allowance read actually received."""
        del provider, kind, http, stated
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
            label="rotated_codex",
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

    async def read(provider, kind, secret, *, http, stated=None):
        """The surviving credential still has an allowance."""
        del provider, kind, secret, http, stated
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

    async def read(provider, kind, secret, *, http, stated=None):
        """Raise the header error a non-ASCII account id produces."""
        del provider, kind, secret, http, stated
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


async def test_31_usage_checks_in_a_minute_all_answer(
    client: httpx.AsyncClient,
    users: dict[str, str],
) -> None:
    """41: no per-process window counts checks (Code rules 12, 13); one in flight per
    principal bounds them. Red before: the 31st in a minute was a 429."""
    headers = as_user(users["contributor"])

    statuses = [
        (await client.post("/settings/credentials/usage", headers=headers)).status_code
        for _ in range(31)
    ]

    assert statuses == [200] * 31


async def test_a_click_waits_for_the_callers_check_in_flight(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """Review (PR 2363): a click parked behind the caller's slot starts no provider
    check until that slot is free, so one user runs one check at a time."""
    from ge_api.routers import settings as settings_router

    class _ParkingSlot(asyncio.Semaphore):
        """A one-holder slot that marks when a request starts to wait on it."""

        def __init__(self) -> None:
            """Hold one place and an unset parked mark."""
            super().__init__(1)
            self.parked = asyncio.Event()

        async def acquire(self) -> bool:
            """Mark the wait, then wait for the place."""
            self.parked.set()
            return await super().acquire()

    checks: list[str] = []
    real_check = settings_router.check_credential_usage

    async def counting_check(session, secrets, *, user_id, http):
        """Record each provider check the route starts, then run it."""
        checks.append(user_id)
        return await real_check(session, secrets, user_id=user_id, http=http)

    monkeypatch.setattr(settings_router, "check_credential_usage", counting_check)
    slot = _ParkingSlot()
    await slot.acquire()  # the caller's check in flight holds the one slot
    slot.parked.clear()  # only the request's own wait counts
    settings_router._USAGE_TENANT_SLOTS[users["contributor"]] = slot
    try:
        request = asyncio.create_task(
            client.post(
                "/settings/credentials/usage", headers=as_user(users["contributor"])
            )
        )
        await asyncio.wait_for(slot.parked.wait(), timeout=5)
        await asyncio.sleep(0)
        assert checks == [], "a provider check ran while the caller's slot was held"
        slot.release()
        response = await asyncio.wait_for(request, timeout=10)
    finally:
        settings_router._USAGE_TENANT_SLOTS.pop(users["contributor"], None)

    assert response.status_code == 200, response.text
    assert checks == [users["contributor"]]


# --- Admin keys, assignment, and stored reads (shapes probed 2026-11-11) ---

ADMIN = "sk-admin-" + "Qw8Ex2m" * 8 + "ADMN"
AGENT_KEY = "sk-proj-" + "Ju7Lm3q" * 6 + "AGNT"
GRADER_KEY = "sk-proj-" + "Kf6Vn2w" * 6 + "GRDR"


def _admin_respond(request: httpx.Request) -> httpx.Response:
    """OpenAI's admin routes, shaped as the live org answered (synthetic ids)."""
    path = request.url.path
    if path == "/v1/organization/costs":
        return httpx.Response(
            200,
            json={
                "object": "page",
                "has_more": False,
                "data": [
                    {
                        "object": "bucket",
                        "results": [
                            {
                                "amount": {"currency": "usd", "value": 52.891565},
                                "api_key_id": "key_agent",
                            },
                            {
                                "amount": {"currency": "usd", "value": 1.25},
                                "api_key_id": "key_grader",
                            },
                        ],
                    }
                ],
            },
        )
    if path == "/v1/organization/projects":
        return httpx.Response(
            200,
            json={"data": [{"id": "proj_x"}], "has_more": False, "last_id": "proj_x"},
        )
    if path == "/v1/organization/projects/proj_x/api_keys":
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "key_agent", "redacted_value": "sk-proj-****AGNT"},
                    {"id": "key_grader", "redacted_value": "sk-proj-****GRDR"},
                ],
                "has_more": False,
                "last_id": "key_grader",
            },
        )
    raise AssertionError(f"unexpected usage call {request.url}")


@pytest.fixture
def admin_transport(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """The click's HTTP client answering OpenAI's admin routes."""
    seen: list[httpx.Request] = []

    def client() -> httpx.AsyncClient:
        """Record each call and answer from `_admin_respond`."""

        def respond(request: httpx.Request) -> httpx.Response:
            """Record one call and answer with the stand-in payload."""
            seen.append(request)
            return _admin_respond(request)

        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    monkeypatch.setattr("ge_api.routers.settings.usage_http_client", client)
    return seen


async def _store(
    client: httpx.AsyncClient, headers: dict[str, str], **body: object
) -> dict[str, object]:
    """Create one credential and return its read model."""
    response = await client.post("/settings/credentials", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


async def test_one_admin_key_gives_each_assigned_key_its_own_spend(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
    admin_transport: list[httpx.Request],
) -> None:
    """An agent key and a grader key share one admin key, read once per click."""
    del no_provider_validation
    owner = as_user(users["contributor"])
    admin = await _store(
        client,
        owner,
        provider="openai",
        kind="admin_key",
        label="oai_admin",
        secret=ADMIN,
    )
    agent = await _store(
        client,
        owner,
        provider="openai",
        kind="api_key",
        label="agent_key",
        secret=AGENT_KEY,
        admin_credential_id=admin["credential_id"],
    )
    grader = await _store(
        client,
        owner,
        provider="openai",
        kind="api_key",
        label="grader_key",
        secret=GRADER_KEY,
    )
    assigned = await client.patch(
        f"/settings/credentials/{grader['credential_id']}",
        json={"admin_credential_id": admin["credential_id"]},
        headers=owner,
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["admin_credential_id"] == admin["credential_id"]

    response = await client.post("/settings/credentials/usage", headers=owner)

    assert response.status_code == 200, response.text
    assert ADMIN not in response.text
    rows = {row["credential_id"]: row for row in response.json()}
    assert rows[admin["credential_id"]]["spent"]["amount"] == "54.14"
    agent_row = rows[agent["credential_id"]]
    assert agent_row["status"] == "ok"
    assert agent_row["spent"]["amount"] == "52.89"
    assert agent_row["detail"].startswith("Via admin key oai_admin.")
    assert rows[grader["credential_id"]]["spent"]["amount"] == "1.25"
    costs = [r for r in admin_transport if r.url.path == "/v1/organization/costs"]
    assert len(costs) == 1


async def test_a_stored_check_survives_until_the_next_one(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
    admin_transport: list[httpx.Request],
) -> None:
    """GET returns the last click to its owner only; the next click replaces it."""
    del no_provider_validation, admin_transport
    owner = as_user(users["contributor"])
    other = as_user(users["reviewer"])
    admin = await _store(
        client,
        owner,
        provider="openai",
        kind="admin_key",
        label="oai_admin",
        secret=ADMIN,
    )
    before = await client.get("/settings/credentials/usage", headers=owner)
    assert before.status_code == 200 and before.json() == []

    checked = await client.post("/settings/credentials/usage", headers=owner)
    stored = await client.get("/settings/credentials/usage", headers=owner)

    assert stored.status_code == 200, stored.text
    assert stored.json() == checked.json()
    assert (await client.get("/settings/credentials/usage", headers=other)).json() == []
    again = await client.post("/settings/credentials/usage", headers=owner)
    restored = await client.get("/settings/credentials/usage", headers=owner)
    assert restored.json()[0]["checked_at"] == again.json()[0]["checked_at"]
    assert restored.json()[0]["credential_id"] == admin["credential_id"]


async def test_a_replaced_secret_hides_its_old_stored_check(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
    usage_transport: list[httpx.Request],
) -> None:
    """A read belongs to the key it read: a new secret drops it until the next click."""
    del no_provider_validation, usage_transport
    owner = as_user(users["contributor"])
    claude = await _store(client, owner, **_body())
    await client.post("/settings/credentials/usage", headers=owner)
    assert (
        len((await client.get("/settings/credentials/usage", headers=owner)).json())
        == 1
    )

    replaced = await client.patch(
        f"/settings/credentials/{claude['credential_id']}",
        json={"secret": OTHER},
        headers=owner,
    )

    assert replaced.status_code == 200, replaced.text
    assert (await client.get("/settings/credentials/usage", headers=owner)).json() == []


async def test_an_assigned_key_says_its_admin_key_was_revoked(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
    admin_transport: list[httpx.Request],
) -> None:
    """Revoking the admin key keeps the link, and the key's row says why."""
    del no_provider_validation, admin_transport
    owner = as_user(users["contributor"])
    admin = await _store(
        client,
        owner,
        provider="openai",
        kind="admin_key",
        label="oai_admin",
        secret=ADMIN,
    )
    agent = await _store(
        client,
        owner,
        provider="openai",
        kind="api_key",
        label="agent_key",
        secret=AGENT_KEY,
        admin_credential_id=admin["credential_id"],
    )
    gone = await client.delete(
        f"/settings/credentials/{admin['credential_id']}", headers=owner
    )
    assert gone.status_code == 200, gone.text

    rows = (await client.post("/settings/credentials/usage", headers=owner)).json()

    row = next(r for r in rows if r["credential_id"] == agent["credential_id"])
    assert row["status"] == "unsupported"
    assert row["detail"] == "Its admin key oai_admin was revoked."


async def test_assignment_refuses_anything_but_the_owners_live_admin_key(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
) -> None:
    """Another's key, a non-admin key, a revoked one and a subscription are refused."""
    del no_provider_validation
    owner = as_user(users["contributor"])
    other = as_user(users["reviewer"])
    theirs = await _store(
        client,
        other,
        provider="openai",
        kind="admin_key",
        label="their_admin",
        secret=ADMIN,
    )
    plain = await _store(
        client,
        owner,
        provider="openai",
        kind="api_key",
        label="plain",
        secret=GRADER_KEY,
    )
    codex = await _store(
        client,
        owner,
        provider="openai",
        kind="oauth_subscription",
        label="codex",
        secret=OPENAI,
    )
    mine = await _store(
        client,
        owner,
        provider="openai",
        kind="admin_key",
        label="mine",
        secret=ADMIN + "x",
    )

    async def assign(target: dict[str, object], admin_id: object) -> httpx.Response:
        """PATCH one assignment as the owner."""
        return await client.patch(
            f"/settings/credentials/{target['credential_id']}",
            json={"admin_credential_id": admin_id},
            headers=owner,
        )

    foreign = await assign(plain, theirs["credential_id"])
    assert foreign.status_code == 422 and "not found" in foreign.text
    assert "their_admin" not in foreign.text
    not_admin = await assign(plain, codex["credential_id"])
    assert not_admin.status_code == 422 and "not an admin key" in not_admin.text
    on_subscription = await assign(codex, mine["credential_id"])
    assert on_subscription.status_code == 422
    await client.delete(f"/settings/credentials/{mine['credential_id']}", headers=owner)
    revoked = await assign(plain, mine["credential_id"])
    assert revoked.status_code == 422 and "revoked" in revoked.text
    anthropic_admin = await client.post(
        "/settings/credentials",
        json=_body(
            kind="admin_key",
            label="ant_admin",
            secret="sk-ant-admin01-" + "Zm4Qp7n" * 8,
        ),
        headers=owner,
    )
    assert anthropic_admin.status_code == 422, anthropic_admin.text


async def test_null_removes_an_assignment(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
) -> None:
    """An explicit null clears the link; leaving the field out keeps it."""
    del no_provider_validation
    owner = as_user(users["contributor"])
    admin = await _store(
        client,
        owner,
        provider="openai",
        kind="admin_key",
        label="oai_admin",
        secret=ADMIN,
    )
    agent = await _store(
        client,
        owner,
        provider="openai",
        kind="api_key",
        label="agent_key",
        secret=AGENT_KEY,
        admin_credential_id=admin["credential_id"],
    )
    path = f"/settings/credentials/{agent['credential_id']}"
    renamed = await client.patch(path, json={"label": "agent_two"}, headers=owner)
    assert renamed.json()["admin_credential_id"] == admin["credential_id"]

    cleared = await client.patch(
        path, json={"admin_credential_id": None}, headers=owner
    )

    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["admin_credential_id"] is None


async def test_an_admin_key_never_funds_a_run_or_becomes_default(
    client: httpx.AsyncClient,
    session,
    users: dict[str, str],
    no_provider_validation: None,
) -> None:
    """The row says why, set-default refuses, and run selection refuses its id."""
    from ge_api.services.credentials import (
        CredentialUnusable,
        select_credentials_for_job,
    )

    del no_provider_validation
    owner = as_user(users["contributor"])
    admin = await _store(
        client,
        owner,
        provider="openai",
        kind="admin_key",
        label="oai_admin",
        secret=ADMIN,
    )
    assert admin["usable"] is False
    assert "admin key" in admin["unusable_reason"]
    default = await client.put(
        f"/settings/credentials/{admin['credential_id']}/default", headers=owner
    )
    assert default.status_code == 409, default.text
    with pytest.raises(CredentialUnusable, match="admin key"):
        await select_credentials_for_job(
            session,
            user_id=users["contributor"],
            agents=["codex"],
            agent_credential_id=admin["credential_id"],
        )
    spendless = await select_credentials_for_job(
        session, user_id=users["contributor"], agents=["nop"]
    )
    assert spendless == {}


async def test_settings_offers_admin_keys_only_where_usage_reads_them(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """OpenAI's options include Admin key; Anthropic's do not until it has a reader."""
    options = await client.get(
        "/settings/credential-options", headers=as_user(users["contributor"])
    )
    kinds = {row["provider"]: row["kinds"] for row in options.json()}
    assert "admin_key" in kinds["openai"]
    assert "admin_key" not in kinds["anthropic"]


async def test_assignment_takes_the_name_lock_before_the_row(
    isolated_engine,  # noqa: ANN001
) -> None:
    """Assigning takes the secret-registry lock before the key's row, as rename does,
    so an edit that assigns and renames cannot deadlock against a rename of it."""
    from uuid import uuid4

    import sqlalchemy as sa
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import User, UserCredential
    from ge_api.services.credentials import assign_admin_key, lock_secret_registry
    from ge_core.models.credential import CredentialKind, CredentialProvider
    from ge_core.ports.identity import Role

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner = "dev-assign-order"
    admin, key = (
        UserCredential(
            user_id=owner,
            provider=CredentialProvider.OPENAI,
            kind=kind,
            label=f"{kind.value}_key",
            secret_ref=f"test:{uuid4().hex}",
            fingerprint=uuid4().hex,
            hint="sk-",
        )
        for kind in (CredentialKind.ADMIN_KEY, CredentialKind.API_KEY)
    )
    async with factory() as seed, seed.begin():
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR))
        await seed.flush()
        seed.add_all([admin, key])

    async with factory() as holder, holder.begin():
        await lock_secret_registry(holder)
        async with factory() as editor:
            await editor.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
            with pytest.raises(DBAPIError, match="lock timeout"):
                await assign_admin_key(
                    editor,
                    credential_id=key.credential_id,
                    user_id=owner,
                    admin_credential_id=admin.credential_id,
                )
            # The timed-out assignment never reached the key's row.
            async with factory() as probe, probe.begin():
                await probe.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
                await probe.execute(
                    sa.select(UserCredential.credential_id)
                    .where(UserCredential.credential_id == key.credential_id)
                    .with_for_update()
                )


async def test_an_admin_key_balance_is_estimated_less_the_spend_since(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
    admin_transport: list[httpx.Request],
) -> None:
    """A balance entered on an admin key comes back, and the click estimates it."""
    del no_provider_validation
    owner = as_user(users["contributor"])
    admin = await _store(
        client,
        owner,
        provider="openai",
        kind="admin_key",
        label="oai_admin",
        secret=ADMIN,
        stated_balance="100",
        stated_balance_on="2026-11-01",
    )
    assert (admin["stated_balance"], admin["stated_balance_on"]) == (
        "100",
        "2026-11-01",
    )

    response = await client.post("/settings/credentials/usage", headers=owner)

    assert response.status_code == 200, response.text
    row = next(
        r for r in response.json() if r["credential_id"] == admin["credential_id"]
    )
    assert row["balance"] == {
        "amount": "45.85",
        "currency": "USD",
        "label": "estimated left",
    }
    assert (
        "Estimate: 100 USD entered for Nov 1, less 54.14 USD spent since Nov 2."
        in (row["detail"])
    )
    since = [r for r in admin_transport if r.url.params.get("limit") == "180"]
    assert [r.url.params["start_time"] for r in since] == ["1793577600"]


async def test_a_balance_is_refused_off_an_admin_key_and_without_its_day(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
) -> None:
    """Only an admin key holds an entered balance, and only with the day it was read."""
    del no_provider_validation
    owner = as_user(users["contributor"])
    api_key = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "agent_key",
            "secret": AGENT_KEY,
            "stated_balance": "10",
            "stated_balance_on": "2026-11-01",
        },
        headers=owner,
    )
    assert api_key.status_code == 422
    assert "only an admin key can carry an entered balance" in api_key.text
    no_day = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "admin_key",
            "label": "oai_admin",
            "secret": ADMIN,
            "stated_balance": "10",
        },
        headers=owner,
    )
    assert no_day.status_code == 422
    admin = await _store(
        client,
        owner,
        provider="openai",
        kind="admin_key",
        label="oai_admin",
        secret=ADMIN,
    )
    for patch in (
        {"stated_balance_on": "2026-11-01"},
        {"stated_balance": "-1", "stated_balance_on": "2026-11-01"},
        {"stated_balance": None, "stated_balance_on": "2026-11-01"},
    ):
        refused = await client.patch(
            f"/settings/credentials/{admin['credential_id']}", json=patch, headers=owner
        )
        assert refused.status_code == 422, patch


async def test_a_new_balance_drops_the_saved_answer_and_null_clears_it(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
    admin_transport: list[httpx.Request],
) -> None:
    """No estimate from the old figure is shown; both nulls remove the balance."""
    del no_provider_validation, admin_transport
    owner = as_user(users["contributor"])
    admin = await _store(
        client,
        owner,
        provider="openai",
        kind="admin_key",
        label="oai_admin",
        secret=ADMIN,
        stated_balance="100",
        stated_balance_on="2026-11-01",
    )
    url = f"/settings/credentials/{admin['credential_id']}"
    await client.post("/settings/credentials/usage", headers=owner)
    same = await client.patch(
        url,
        json={"stated_balance": "100", "stated_balance_on": "2026-11-01"},
        headers=owner,
    )
    assert same.status_code == 200, same.text
    assert (
        len((await client.get("/settings/credentials/usage", headers=owner)).json())
        == 1
    )

    changed = await client.patch(
        url,
        json={"stated_balance": "80.5", "stated_balance_on": "2026-11-05"},
        headers=owner,
    )

    assert changed.status_code == 200, changed.text
    assert (changed.json()["stated_balance"], changed.json()["stated_balance_on"]) == (
        "80.5",
        "2026-11-05",
    )
    assert (await client.get("/settings/credentials/usage", headers=owner)).json() == []
    cleared = await client.patch(
        url, json={"stated_balance": None, "stated_balance_on": None}, headers=owner
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["stated_balance"] is None
    assert cleared.json()["stated_balance_on"] is None


async def test_a_balance_too_large_for_a_chip_is_refused(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
) -> None:
    """An amount the row cannot print to the cent is a 422, not a misleading row."""
    del no_provider_validation
    owner = as_user(users["contributor"])
    response = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "admin_key",
            "label": "oai_admin",
            "secret": ADMIN,
            "stated_balance": "1" + "0" * 25,
            "stated_balance_on": "2026-11-01",
        },
        headers=owner,
    )
    assert response.status_code == 422, response.text


async def test_a_check_in_flight_does_not_restore_an_estimate_from_an_old_balance(
    client: httpx.AsyncClient,
    users: dict[str, str],
    no_provider_validation: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A balance edited while the click reads hides the answer from the old one."""
    del no_provider_validation
    owner = as_user(users["contributor"])
    admin = await _store(
        client,
        owner,
        provider="openai",
        kind="admin_key",
        label="oai_admin",
        secret=ADMIN,
        stated_balance="100",
        stated_balance_on="2026-11-01",
    )
    url = f"/settings/credentials/{admin['credential_id']}"
    edited: list[int] = []

    async def read(provider, kind, secret, *, http, stated=None):
        """Change the balance mid-read, then answer from the one the click took."""
        del provider, kind, secret, http
        from ge_core.credentials.usage import UsageBalance, UsageRead, UsageStatus

        patched = await client.patch(
            url,
            json={"stated_balance": "80", "stated_balance_on": "2026-11-05"},
            headers=owner,
        )
        edited.append(patched.status_code)
        return UsageRead(
            UsageStatus.OK,
            f"Estimate: {stated.amount} USD entered.",
            balance=UsageBalance("45.85", "USD", "estimated left"),
        )

    monkeypatch.setattr("ge_api.services.credential_usage.read_usage", read)

    checked = await client.post("/settings/credentials/usage", headers=owner)

    assert checked.status_code == 200, checked.text
    assert edited == [200]
    assert (await client.get("/settings/credentials/usage", headers=owner)).json() == []
