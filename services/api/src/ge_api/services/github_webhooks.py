"""GitHub webhook signature checks shared by the review and repo-source routes."""

from __future__ import annotations

import hashlib
import hmac


def signature_matches(secret: str, header: str, body: bytes) -> bool:
    """Whether `header` (`sha256=<hex>`) is the HMAC-SHA256 of `body` under `secret`."""
    scheme, _, claimed = header.partition("=")
    if scheme != "sha256" or not claimed.isascii():
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, claimed)
