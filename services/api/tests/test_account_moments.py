"""The four moments an account reaches once, and what each service hears (ADR-0116)."""

import asyncio
import json
import logging
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.deps import get_current_user
from ge_api.routers import identity
from ge_api.services import account_moments, score_projection
from ge_api.services.account_moments import (
    AccountMoment,
    note_moment,
    note_moment_on_commit,
    note_sign_up,
)
from ge_core.config import AnalyticsSettings
from ge_core.ports.identity import Principal, Role

ACCOUNT = "account-PRIVATE"
KEYS = AnalyticsSettings(
    posthog_key="phc_test",
    google_measurement_id="G-TEST",
    google_api_secret=SecretStr("SECRET"),
)
SOURCE = {
    "google_client_id": "123.456",
    "utm_source": "test",
    "utm_medium": "cpc",
    "utm_campaign": None,
    "utm_term": None,
    "utm_content": None,
    "gclid": "CLICK",
    "referring_site": "https://www.google.com",
}
ALLOW = "choice=allow&client_id=123.456&utm_source=test&utm_medium=cpc&gclid=CLICK"


class Database(async_sessionmaker[AsyncSession]):
    """Answers each statement with the next row, keeping what it was asked to write."""

    def __init__(self, *rows: dict[str, Any] | None) -> None:
        """Queue the row each statement returns; None is one that matched nothing."""
        self.rows = list(rows)
        self.writes: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, **_: Any) -> Any:
        """Stand in for the session factory."""
        return self

    def begin(self) -> Any:
        """Stand in for the session's transaction."""
        return self

    async def __aenter__(self) -> "Database":
        """Open the session or its transaction."""
        return self

    async def __aexit__(self, *_: object) -> None:
        """Close the session or its transaction."""

    async def execute(self, statement: Any) -> SimpleNamespace:
        """Record one statement's SQL and values, and answer with the next row."""
        compiled = statement.compile(dialect=postgresql.dialect())
        self.writes.append((str(compiled), dict(compiled.params)))
        row = self.rows.pop(0) if self.rows else None
        found = None if row is None else SimpleNamespace(_mapping=row)
        return SimpleNamespace(one_or_none=lambda: found)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[httpx.Request]]:
    """Configure both services and keep each request that would leave."""
    requests: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        """Accept every event."""
        requests.append(request)
        return httpx.Response(204)

    use(monkeypatch, KEYS, answer)
    yield requests


def use(
    monkeypatch: pytest.MonkeyPatch,
    keys: AnalyticsSettings,
    answer: Callable[[httpx.Request], Any],
) -> None:
    """Run the module with *keys*, and *answer* in place of both services."""
    monkeypatch.setattr(
        account_moments, "get_settings", lambda: SimpleNamespace(analytics=keys)
    )
    stub = SimpleNamespace(
        AsyncClient=lambda: httpx.AsyncClient(transport=httpx.MockTransport(answer)),
        HTTPError=httpx.HTTPError,
    )
    monkeypatch.setattr(account_moments, "httpx", stub)


async def settle() -> None:
    """Wait for the background work this test started."""
    from ge_api.db.background import drain_beside

    await drain_beside()


async def test_google_gets_only_the_name_the_visitor_and_the_source(sent) -> None:
    """Google never learns the account, and PostHog gets the same ID the app uses."""
    note_moment(ACCOUNT, AccountMoment.FIRST_RUN_FINISHED, Database(SOURCE))
    await settle()
    google = next(r for r in sent if r.url.host == "www.google-analytics.com")
    assert dict(google.url.params) == {
        "measurement_id": "G-TEST",
        "api_secret": "SECRET",
    }
    assert json.loads(google.content) == {
        "client_id": "123.456",
        "events": [
            {
                "name": "first_run_finished",
                "params": {
                    "source": "test",
                    "medium": "cpc",
                    "referring_site": "https://www.google.com",
                },
            }
        ],
    }
    posthog = next(r for r in sent if r.url.host == "us.i.posthog.com")
    body = json.loads(posthog.content)
    assert (body["api_key"], body["event"], body["distinct_id"]) == (
        "phc_test",
        "first_run_finished",
        ACCOUNT,
    )
    source = {
        "utm_source": "test",
        "utm_medium": "cpc",
        "gclid": "CLICK",
        "referring_site": "https://www.google.com",
    }
    assert body["properties"] == {
        **source,
        "$geoip_disable": True,
        "$set_once": source,
    }
    assert len(sent) == 2


async def test_without_a_visitor_id_only_posthog_is_told(sent) -> None:
    """Google cannot place an event with no visitor, so it gets none."""
    row = {**SOURCE, "google_client_id": None}
    note_moment(ACCOUNT, AccountMoment.PAID, Database(row))
    await settle()
    assert [request.url.host for request in sent] == ["us.i.posthog.com"]


async def test_a_moment_the_database_does_not_hand_over_is_not_sent(sent) -> None:
    """A second caller, or an account with no saved Allow, gets no row to send."""
    database = Database(None)
    note_moment(ACCOUNT, AccountMoment.CLI_CONNECTED, database)
    await settle()
    assert sent == []
    ((sql, _),) = database.writes
    where = sql.split("WHERE")[1]
    assert "users.cli_connected_at IS NULL" in where
    assert "users.analytics_allowed_at IS NOT NULL" in where
    assert "users.is_active IS true" in where


async def test_sign_up_after_allow_saves_the_source_and_is_sent(sent) -> None:
    """The browser's answer is stored with the account as the moment is claimed."""
    database = Database(SOURCE)
    note_sign_up(ACCOUNT, ALLOW, database)
    await settle()
    ((_, values),) = database.writes
    assert {name: values[name] for name in SOURCE if values.get(name)} == {
        "google_client_id": "123.456",
        "utm_source": "test",
        "utm_medium": "cpc",
        "gclid": "CLICK",
    }
    names = {json.loads(request.content).get("event") for request in sent}
    assert names == {"signed_up", None}


@pytest.mark.parametrize("header", [None, "", "choice=deny", "utm_source=test"])
async def test_sign_up_without_allow_saves_no_source_and_sends_nothing(
    sent, header: str | None
) -> None:
    """The account is still marked as signed up, so a later Allow does not count it."""
    database = Database(SOURCE)
    note_sign_up(ACCOUNT, header, database)
    await settle()
    assert sent == []
    sql, _ = database.writes[0]
    assert "signed_up_at" in sql
    assert (
        "analytics_allowed_at" not in sql and "utm_source" not in sql.split("WHERE")[0]
    )


async def test_a_later_no_thanks_clears_what_was_saved(sent) -> None:
    """An account that already signed up loses its choice, visitor ID and source."""
    database = Database(None)
    note_sign_up(ACCOUNT, "choice=deny", database)
    await settle()
    _, (sql, values) = database.writes
    cleared = {"analytics_allowed_at", *SOURCE}
    assert all(f"{name}=" in sql.split("WHERE")[0] for name in cleared)
    assert all(values[name] is None for name in cleared)
    assert sent == []


async def test_a_later_allow_changes_nothing(sent) -> None:
    """Only the choice made before sign-up counts."""
    database = Database(None)
    note_sign_up(ACCOUNT, ALLOW, database)
    await settle()
    assert len(database.writes) == 1
    assert sent == []


@pytest.mark.parametrize(
    "keys",
    [
        AnalyticsSettings(),
        AnalyticsSettings(google_api_secret=SecretStr("SECRET")),
        AnalyticsSettings(google_measurement_id="G-TEST"),
    ],
)
async def test_with_no_usable_keys_nothing_is_sent_but_a_sign_up_is_marked(
    monkeypatch: pytest.MonkeyPatch, sent, keys: AnalyticsSettings
) -> None:
    """Half of Google's pair sends nothing, so it must not use a moment up either."""
    use(monkeypatch, keys, lambda request: sent.append(request))
    database = Database(SOURCE, SOURCE)
    note_moment(ACCOUNT, AccountMoment.PAID, database)
    await settle()
    assert database.writes == []
    note_sign_up(ACCOUNT, ALLOW, database)
    await settle()
    assert len(database.writes) == 1
    assert sent == []


@pytest.mark.parametrize("saved", [True, False])
async def test_a_moment_waits_for_its_transaction(
    monkeypatch: pytest.MonkeyPatch, saved: bool
) -> None:
    """A commit asks for the moment once; a rollback drops it, for later commits too."""
    asked: list[tuple[str, AccountMoment]] = []
    monkeypatch.setattr(account_moments, "note_moment", lambda *ask: asked.append(ask))
    # Another commit hook, which reads the database.
    monkeypatch.setattr(score_projection, "project_on_commit", lambda _session: None)
    async with AsyncSession() as session:
        await session.begin()
        note_moment_on_commit(session, ACCOUNT, AccountMoment.FIRST_RUN_FINISHED)
        async with session.begin_nested():
            """A released savepoint is not the commit."""
        await (await session.begin_nested()).rollback()
        assert asked == []
        await (session.commit() if saved else session.rollback())
        await session.begin()
        await session.commit()
    assert asked == ([(ACCOUNT, AccountMoment.FIRST_RUN_FINISHED)] if saved else [])


async def test_one_service_down_does_not_stop_the_other_or_show_the_secret(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Google still hears when PostHog fails, and no log line carries its API secret."""
    heard: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        """Refuse PostHog's connection and accept Google's event."""
        if request.url.host == "us.i.posthog.com":
            raise httpx.ConnectError("down")
        heard.append(request.url.host)
        return httpx.Response(204)

    use(monkeypatch, KEYS, answer)
    with caplog.at_level(logging.INFO):
        note_moment(ACCOUNT, AccountMoment.PAID, Database(SOURCE))
        await settle()
    assert heard == ["www.google-analytics.com"]
    assert "paid not sent to PostHog: ConnectError" in caplog.text
    assert "SECRET" not in caplog.text


def app(database: Database) -> httpx.AsyncClient:
    """The identity routes for one signed-in account."""
    application = FastAPI()
    application.include_router(identity.router)
    application.state.sessionmaker = database
    application.dependency_overrides[get_current_user] = lambda: Principal(
        user_id=ACCOUNT, role=Role.CONTRIBUTOR
    )
    settings = SimpleNamespace(identity=SimpleNamespace(api_key_prefix="ge-sk-"))
    application.state.services = SimpleNamespace(
        settings=settings, runner=object(), runners={}
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    )


async def test_the_identity_answer_does_not_wait_for_a_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A service that never answers leaves the sign-in exactly as it was."""
    release = asyncio.Event()

    async def hang(_request: httpx.Request) -> httpx.Response:
        """Hold the event until the test lets go."""
        await release.wait()
        return httpx.Response(204)

    use(monkeypatch, KEYS, hang)
    async with app(Database(SOURCE)) as client:
        response = await asyncio.wait_for(
            client.get(
                "/identity/current",
                headers={"Authorization": "Bearer token", "X-GE-Analytics": ALLOW},
            ),
            timeout=0.5,
        )
    release.set()
    await settle()
    assert response.status_code == 200
    assert response.json()["user_id"] == ACCOUNT


@pytest.mark.parametrize(
    ("bearer", "column"),
    [("ge-sk-abc.def", "cli_connected_at"), ("web-session", "signed_up_at")],
)
async def test_an_api_key_connects_the_cli_and_a_browser_session_signs_up(
    sent, bearer: str, column: str
) -> None:
    """Each kind of caller claims its own moment and not the other's."""
    database = Database(None)
    async with app(database) as client:
        await client.get(
            "/identity/current", headers={"Authorization": f"Bearer {bearer}"}
        )
    await settle()
    ((sql, _),) = database.writes
    assert sql.split("WHERE")[1].count(f"{column} IS NULL") == 1
    assert sent == []
