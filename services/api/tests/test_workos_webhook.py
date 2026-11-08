"""A WorkOS webhook is a signed hint: verify it, then run the Events API catch-up.
The body and header are a real Staging delivery (fixtures/workos_webhooks/README.md)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from workos_webhook_support import (
    API_KEY,
    BODY,
    SECRET,
    SIGNATURE,
    STAMP,
    EventsApi,
    cursor_of,
    deleted_event,
    deliver,
    own_sessions,
    sign,
    tombstones,
    wire_workos,
)

from ge_api.db.tables.identity import IdentityEventCursor


def test_a_webhook_signed_by_the_workos_sdk_verifies() -> None:
    """The API agrees with WorkOS's SDK on a real delivery, spaced header or not."""
    from ge_api.services.workos_webhook import signature_matches

    assert signature_matches(SECRET, SIGNATURE, BODY)
    assert signature_matches(SECRET, SIGNATURE.replace(", ", ","), BODY)
    assert sign(BODY) == SIGNATURE


@pytest.mark.parametrize(
    ("secret", "header", "body"),
    [
        (SECRET, SIGNATURE, BODY.replace(b"Todd", b"Todc")),
        ("whsec_other", SIGNATURE, BODY),
        (SECRET, "t=" + STAMP, BODY),
        (SECRET, SIGNATURE.replace("v1=", "v2="), BODY),
        (SECRET, sign(BODY, stamp="abc"), BODY),
        (SECRET, "garbage", BODY),
        (SECRET, "", BODY),
        (SECRET, f"t={STAMP}, v1=\u00e9", BODY),
    ],
    ids=[
        "altered-byte",
        "wrong-secret",
        "no-v1",
        "other-scheme",
        "non-numeric-t",
        "no-fields",
        "empty",
        "non-ascii-v1",
    ],
)
def test_a_signature_that_does_not_cover_the_delivery_is_refused(
    secret: str, header: str, body: bytes
) -> None:
    """Only the exact bytes, the right secret and a numeric `t` with a `v1` verify."""
    from ge_api.services.workos_webhook import signature_matches

    assert not signature_matches(secret, header, body)


async def test_a_valid_hint_drains_the_events_api_and_acks(
    client, api_app, isolated_engine
) -> None:
    """200 follows both listed deletions being stored and the cursor moving."""
    events = EventsApi([json.loads(BODY), deleted_event(2)])
    wired = wire_workos(api_app, own_sessions(isolated_engine), events)

    response = await deliver(client)

    assert response.status_code == 200
    assert await tombstones(wired) == [
        "user_0002",
        "user_01EHWNC0FCBHZ3BJ7EGKYXK0E6",
    ]
    cursor = await cursor_of(wired)
    assert cursor is not None and cursor.event_id == "event_0002"
    assert datetime.now(UTC) - cursor.checked_at < timedelta(seconds=30)
    assert events.calls == [{"events": "user.deleted", "limit": "100", "order": "asc"}]


async def test_the_hint_body_never_creates_a_tombstone(
    client, api_app, isolated_engine
) -> None:
    """A signed body naming `user_x` stores nothing: WorkOS's own list decides."""
    named = json.loads(BODY)
    named["data"]["id"] = "user_x"
    body = json.dumps(named).encode()
    events = EventsApi([])
    wired = wire_workos(api_app, own_sessions(isolated_engine), events)

    response = await deliver(client, body, sign(body))

    assert response.status_code == 200
    assert await tombstones(wired) == []
    assert len(events.calls) == 1


@pytest.mark.parametrize(
    "case", ["tampered", "unsigned", "wrong-secret", "non-ascii-v1"]
)
async def test_a_bad_signature_never_reaches_workos(
    client, api_app, isolated_engine, case: str
) -> None:
    """401 for a delivery WorkOS did not sign: no catch-up, no tombstone, no cursor."""
    events = EventsApi([deleted_event(1)])
    wired = wire_workos(api_app, own_sessions(isolated_engine), events)
    body: bytes = BODY
    signature: str | bytes | None = SIGNATURE
    if case == "tampered":
        body = BODY.replace(b"Todd", b"Todc")
    if case == "unsigned":
        signature = None
    if case == "wrong-secret":
        signature = sign(BODY, secret="whsec_other")
    if case == "non-ascii-v1":
        # A latin-1 header byte, which the server decodes to a non-ASCII `v1`.
        signature = f"t={STAMP}, v1=".encode() + b"\xe9"

    response = await deliver(client, body, signature)

    assert response.status_code == 401
    assert events.calls == []
    assert await tombstones(wired) == [] and await cursor_of(wired) is None


@pytest.mark.parametrize("missing", ["secret", "key"])
async def test_an_unset_secret_or_key_hides_the_route_from_workos(
    client, api_app, isolated_engine, missing: str
) -> None:
    """404 while either is unset, and the same delivery is 200 once both are set."""
    events = EventsApi([deleted_event(1)])
    sessions = own_sessions(isolated_engine)
    wire_workos(
        api_app,
        sessions,
        events,
        secret=None if missing == "secret" else SECRET,
        key=None if missing == "key" else API_KEY,
    )
    hidden = await deliver(client)
    assert events.calls == []

    wire_workos(api_app, sessions, events)
    shown = await deliver(client)

    assert (hidden.status_code, shown.status_code) == (404, 200)


async def test_a_failed_events_read_answers_503_and_keeps_the_cursor(
    client, api_app, isolated_engine, caplog
) -> None:
    """A WorkOS outage logs ERROR and answers 503 so WorkOS retries."""
    events = EventsApi([deleted_event(1)], status=503)
    wired = wire_workos(api_app, own_sessions(isolated_engine), events)
    seen = datetime(2026, 11, 1, tzinfo=UTC)
    async with wired.sessions() as session, session.begin():
        session.add(
            IdentityEventCursor(
                provider=wired.provider, event_id="event_0000", checked_at=seen
            )
        )

    with caplog.at_level(logging.ERROR):
        response = await deliver(client)

    assert response.status_code == 503
    assert any(record.levelno == logging.ERROR for record in caplog.records)
    cursor = await cursor_of(wired)
    assert cursor is not None
    assert (cursor.event_id, cursor.checked_at) == ("event_0000", seen)
    assert await tombstones(wired) == []


@pytest.mark.parametrize(
    "body",
    [
        json.dumps({"event": "user.created", "data": {"id": "user_1"}}).encode(),
        b"not json",
        b'["user.deleted"]',
        json.dumps({"event": 7}).encode(),
    ],
    ids=["unsubscribed-event", "not-json", "not-an-object", "event-not-a-string"],
)
async def test_an_unknown_or_unparseable_event_is_acked_without_asking_workos(
    client, api_app, isolated_engine, body: bytes
) -> None:
    """A signed delivery no hint names answers 200 so WorkOS does not retry it."""
    events = EventsApi([deleted_event(1)])
    wired = wire_workos(api_app, own_sessions(isolated_engine), events)

    response = await deliver(client, body, sign(body))

    assert response.status_code == 200
    assert events.calls == [] and await tombstones(wired) == []


async def test_reordered_and_repeated_hints_end_in_the_same_state(
    client, api_app, isolated_engine
) -> None:
    """Hints C, A, A, B over A, B, C leave three tombstones, the cursor at C."""
    events = EventsApi([deleted_event(number) for number in (1, 2, 3)])
    wired = wire_workos(api_app, own_sessions(isolated_engine), events)

    for number in (3, 1, 1, 2):
        body = json.dumps(deleted_event(number)).encode()
        response = await deliver(client, body, sign(body))
        assert response.status_code == 200

    assert await tombstones(wired) == ["user_0001", "user_0002", "user_0003"]
    cursor = await cursor_of(wired)
    assert cursor is not None and cursor.event_id == "event_0003"
    assert [call.get("after") for call in events.calls] == [
        None,
        "event_0003",
        "event_0003",
        "event_0003",
    ]


async def test_twenty_concurrent_hints_hold_one_pooled_connection(
    client, api_app, isolated_engine
) -> None:
    """A burst waits on the process lock, not on the two-connection pool."""
    engine = create_async_engine(
        isolated_engine.url, pool_size=2, max_overflow=0, pool_timeout=1
    )
    try:
        events = EventsApi([deleted_event(1)], delay=0.1)
        wire_workos(api_app, own_sessions(engine), events)

        responses = await asyncio.gather(*(deliver(client) for _ in range(20)))
    finally:
        await engine.dispose()

    assert [response.status_code for response in responses] == [200] * 20
