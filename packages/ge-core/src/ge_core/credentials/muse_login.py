"""Read a `muse login` sign-in file (`~/.config/muse/auth.json` on Linux).

`providers.meta` holds the `mechanism`, the `access_token` and an optional Unix-seconds
`expires_at`, the fields Meta's launcher (`muse-launcher.sh`) reads."""

from __future__ import annotations

import json
from datetime import UTC, datetime

__all__ = ["muse_login_expiry", "muse_meta_entry"]


def muse_meta_entry(secret: str) -> dict[str, object] | None:
    """`providers.meta` of a `muse login` auth.json, or None when the JSON lacks it;
    raises ValueError, TypeError or RecursionError when *secret* is unreadable JSON."""
    document = json.loads(secret)
    providers = document.get("providers") if isinstance(document, dict) else None
    entry = providers.get("meta") if isinstance(providers, dict) else None
    return entry if isinstance(entry, dict) else None


def muse_login_expiry(secret: str) -> datetime | None:
    """When a `muse login` sign-in's token expires, from its Unix-seconds `expires_at`;
    None when the file or the field is unreadable."""
    # Review (key the expiry off a refresh token) does not hold: Meta documents no
    # refresh for this file and its launcher reads only `access_token` and `expires_at`,
    # so a sign-in lasts one token lifetime, as the Settings guide says (#2453).
    try:
        entry = muse_meta_entry(secret) or {}
    except (TypeError, ValueError, RecursionError):
        return None
    raw = entry.get("expires_at")
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    try:
        return datetime.fromtimestamp(raw, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None
