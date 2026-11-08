"""A WorkOS webhook is a hint, never data: verify its signature, then run a catch-up."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Awaitable, Callable

from ge_api.services.identity_lifecycle import IdentityLifecycle, WorkOSDeletionFeed


async def _drain_deletions(
    lifecycle: IdentityLifecycle, feed: WorkOSDeletionFeed
) -> int:
    """Apply every deletion the Events API holds past the stored cursor."""
    return await lifecycle.drain(feed.fetch)


#: The catch-up each subscribed event type asks for; a second event kind is one row.
HINTS: dict[str, Callable[[IdentityLifecycle, WorkOSDeletionFeed], Awaitable[int]]] = {
    "user.deleted": _drain_deletions
}


def signature_matches(secret: str, header: str, body: bytes) -> bool:
    """True when `header` (`t=<ms>, v1=<hex>`) is the HMAC-SHA256 of `<t>.<body>`."""
    fields = dict(
        part.strip().split("=", 1) for part in header.split(",") if "=" in part
    )
    stamp, claimed = fields.get("t", ""), fields.get("v1", "")
    if not (stamp.isascii() and stamp.isdigit() and claimed.isascii() and claimed):
        return False
    signed = f"{stamp}.".encode() + body
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, claimed)


def event_type(body: bytes) -> str | None:
    """The `event` of a delivery, or None when the body is not an object naming one."""
    try:
        document = json.loads(body)
    except ValueError:
        return None
    event = document.get("event") if isinstance(document, dict) else None
    return event if isinstance(event, str) else None
