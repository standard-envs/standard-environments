"""Stable identifiers shared by the gateway index and workflow reads."""

import hashlib
import json
from typing import Literal


def gateway_run_id(
    owner: str, prefix: str, kind: Literal["session", "call"], value: str
) -> str:
    """Identify a session or a single unnamed call within one owner's key."""
    encoded = json.dumps(
        [owner, prefix, kind, value], ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode()).hexdigest()
