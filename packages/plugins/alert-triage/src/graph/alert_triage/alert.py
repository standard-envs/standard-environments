"""The alert a run works from: the intake's verdict as masked text, and the issue or incident it names."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .redact import redact


@dataclass(frozen=True)
class Alert:
    """The email a run came from: its Gmail id, the masked text, and the issue or incident id."""

    message_id: str
    text: str
    ref: str


_ERROR_GROUP = re.compile(r"https?://console\.cloud\.google\.com/errors/(?:detail/)?([^?#\s\"'<>]+)")


def error_group_ref(text: str) -> str | None:
    """The Error Reporting group id a mail's console link names, when it has one."""
    found = _ERROR_GROUP.search(text)
    return found[1].rstrip("/") if found else None


def alert_for(event: Mapping[str, Any]) -> Alert:
    """Build the alert from the intake's verdict: headers, text, and the links naming the issue."""
    message_id = str(event["gmail_message_id"])
    ref = str(event.get("source_ref") or message_id)
    headers = [f"From: {event.get('sender', '')}", f"Subject: {event.get('subject', '')}"]
    found = event.get("links", [])
    links = (
        [link for link in found if ref in link or error_group_ref(link) is not None]
        if event.get("source_ref")
        else list(found)
    )
    text = "\n".join([*headers, f"Date: {event.get('received_at', '')}", "", str(event.get("text", ""))])
    earlier = [str(event["history"])] if event.get("history") else []
    return Alert(message_id, redact("\n".join([text, *links, *earlier])), ref)
