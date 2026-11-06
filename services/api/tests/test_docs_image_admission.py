"""Bounded image delivery and admission regressions."""

import asyncio

import pytest

from ge_api.routers import docs as router


async def test_image_read_rejects_surplus_without_waiting(monkeypatch):
    """Reject excess readers immediately without accumulating waiters."""
    slots = asyncio.Semaphore(4)
    for _ in range(4):
        await slots.acquire()
    response = router.BoundedImageResponse(slots, None, "digest", 5, "image/png")
    messages = []

    async def receive():
        """Supply an empty ASGI request."""
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        """Capture the capacity response."""
        messages.append(message)

    try:
        await asyncio.wait_for(response({"type": "http"}, receive, send), 0.25)
        assert messages[0]["status"] == 429
        assert (b"retry-after", b"1") in messages[0]["headers"]
    finally:
        for _ in range(4):
            slots.release()


async def test_busy_image_response_has_a_delivery_deadline(monkeypatch):
    """A blocked 429 response cannot remain pending indefinitely."""
    monkeypatch.setattr(router, "IMAGE_RESPONSE_DEADLINE_SECONDS", 0.05)
    slots = asyncio.Semaphore(4)
    for _ in range(4):
        await slots.acquire()

    async def receive():
        """Supply an empty ASGI request."""
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message):
        """Keep the capacity response backpressured."""
        await asyncio.Event().wait()

    response = router.BoundedImageResponse(slots, None, "digest", 5, "image/png")
    task = asyncio.create_task(response({"type": "http"}, receive, send))
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), 0.5)
        assert task.done(), "the 429 response itself must enforce the deadline"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        for _ in range(4):
            slots.release()


@pytest.mark.parametrize("blocked_kind", ["start", "body", "final"])
async def test_image_delivery_deadline_releases_capacity(monkeypatch, blocked_kind):
    """Any stalled response send must not hold an image slot indefinitely."""
    monkeypatch.setattr(router, "IMAGE_RESPONSE_DEADLINE_SECONDS", 0.05, raising=False)
    monkeypatch.setattr(router, "read_image", lambda *_args: b"image")
    slots = asyncio.Semaphore(4)
    response = router.BoundedImageResponse(slots, None, "digest", 5, "image/png")
    sent = []

    async def receive():
        """Supply an empty ASGI request."""
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        """Keep the body backpressured after the first response headers."""
        sent.append(message["type"])
        if (
            (blocked_kind == "start" and message["type"] == "http.response.start")
            or (
                blocked_kind == "body"
                and message["type"] == "http.response.body"
                and message["body"]
            )
            or (
                blocked_kind == "final"
                and message["type"] == "http.response.body"
                and not message.get("more_body", False)
            )
        ):
            await asyncio.Event().wait()

    task = asyncio.create_task(response({"type": "http"}, receive, send))
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), 0.5)
        assert task.done(), "the response itself must enforce the deadline"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert sent.count("http.response.start") == 1
    assert slots._value == 4


async def test_image_reads_limit_each_principal_and_clean_up(monkeypatch):
    """One principal cannot occupy another's slots and counts disappear on release."""
    monkeypatch.setattr(router, "read_image", lambda *_args: b"image")
    slots = asyncio.Semaphore(4)
    readers: dict[str, int] = {}
    entered, release = asyncio.Event(), asyncio.Event()
    pending = 0

    async def receive():
        """Supply an empty ASGI request."""
        return {"type": "http.request", "body": b"", "more_body": False}

    async def slow_send(message):
        """Hold Alice's responses after headers until both are active."""
        nonlocal pending
        if message["type"] == "http.response.body" and message["body"]:
            pending += 1
            if pending == 2:
                entered.set()
            await release.wait()

    async def response(user, send):
        """Execute one response against the shared admission state."""
        value = router.BoundedImageResponse(
            slots, None, "digest", 5, "image/png", readers, user
        )
        await value({"type": "http"}, receive, send)

    tasks = [asyncio.create_task(response("alice", slow_send)) for _ in range(2)]
    messages = []

    async def collect(message):
        """Collect a complete non-blocked response."""
        messages.append(message)

    try:
        await asyncio.wait_for(entered.wait(), 5)
        await response("alice", collect)
        assert messages[0]["status"] == 429
        assert slots._value == 2 and readers == {"alice": 2}
        messages.clear()
        await response("bob", collect)
        assert messages[0]["status"] == 200
        assert readers == {"alice": 2}
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert slots._value == 4 and readers == {}


@pytest.mark.parametrize("depth", [1200, 25_000])
async def test_deep_valid_json_gets_a_safe_validation_response(client, users, depth):
    """Invalid deep input is rejected without recursively encoding the input value."""
    from ge_api.testing import as_user

    tree = (
        "".join(
            '{"id":"b' + str(index) + '","type":"paragraph","children":['
            for index in range(depth)
        )
        + "]}" * depth
    )
    body = '{"slug":"depth","title":"Depth","blocks":[' + tree + "]}"
    response = await client.post(
        "/docs/pages",
        headers=as_user("dev-admin") | {"content-type": "application/json"},
        content=body,
    )
    assert response.status_code == (422 if depth == 1200 else 400)
    if depth == 1200:
        assert all(
            set(item) <= {"type", "loc", "msg"} for item in response.json()["detail"]
        )
