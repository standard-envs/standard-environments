"""Read a `grok login` session file (`~/.grok/auth.json`), grok 1.0.62's shape.

One entry keyed `<issuer>::<client_id>` holds the access JWT as `key`, a single-use
`refresh_token`, `expires_at` (ISO, six hours out) and the public `oidc_client_id`."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

__all__ = [
    "GROK_ISSUER",
    "GrokSessionInvalid",
    "grok_access_token",
    "grok_user_id",
    "grok_session_entry",
    "grok_session_expiry",
    "grok_trial_session",
]

#: The issuer `grok login` signs in against; its OIDC token endpoint refreshes.
GROK_ISSUER = "https://auth.x.ai"


class GrokSessionInvalid(ValueError):
    """The text is not a grok session file this platform can run and refresh."""


def grok_session_entry(blob: str) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """The parsed file, its one entry's key, and that entry; raises when malformed."""
    try:
        parsed = json.loads(blob)
    except (TypeError, ValueError, RecursionError):
        raise GrokSessionInvalid("a grok session file is JSON") from None
    if not isinstance(parsed, dict) or len(parsed) != 1:
        raise GrokSessionInvalid("a grok session file holds exactly one sign-in")
    ((scope, entry),) = parsed.items()
    if not isinstance(entry, dict):
        raise GrokSessionInvalid("a grok sign-in is a JSON object")
    for field in ("key", "oidc_client_id"):
        if not isinstance(entry.get(field), str) or not entry[field]:
            raise GrokSessionInvalid(f"a grok sign-in carries {field}")
    if entry.get("oidc_issuer") != GROK_ISSUER:
        raise GrokSessionInvalid(f"a grok sign-in is issued by {GROK_ISSUER}")
    return parsed, scope, entry


def grok_access_token(blob: str) -> str:
    """The session's access token, the bearer its API calls send."""
    return str(grok_session_entry(blob)[2]["key"])


def grok_user_id(blob: str) -> str | None:
    """The session's user id, sent as the billing request's x-userid."""
    raw = grok_session_entry(blob)[2].get("user_id")
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def grok_session_expiry(blob: str) -> datetime | None:
    """When the access token expires, or None when the file or field is unreadable."""
    try:
        raw = grok_session_entry(blob)[2].get("expires_at")
        expiry = datetime.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        return None
    # grok writes UTC with a `Z`; a hand-edited value without a zone means the same.
    return expiry.replace(tzinfo=UTC) if expiry and expiry.tzinfo is None else expiry


def grok_trial_session(blob: str) -> str:
    """The session a trial gets: the same file without its refresh token, so only the
    platform rotates it (single-use, measured 2026-10-18); raises if unparseable."""
    _, scope, entry = grok_session_entry(blob)
    trial = {name: value for name, value in entry.items() if name != "refresh_token"}
    return json.dumps({scope: trial}, indent=2) + "\n"
