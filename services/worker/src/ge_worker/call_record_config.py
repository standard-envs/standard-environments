"""Call-record naming and retention shared by settings validation and the deletion
consumer."""

from __future__ import annotations

import json
from pathlib import Path

#: The one retention value: infra/litellm/gcp/call_records.tf's lifecycle rule reads
#: this file too, so unindexed objects expire with the indexed ones.
RETENTION_FILE = Path(__file__).with_name("call_record_retention.json")


def retention_days() -> int | None:
    """Days a call record is kept, or None to keep records until deleted."""
    days: object = json.loads(RETENTION_FILE.read_text())["days"]
    if days is None:
        return None
    if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
        raise ValueError("call-record retention must be a positive number of days")
    return days


def bucket_name_for_subscription(
    subscription: str | None, explicit_bucket: str | None = None
) -> str | None:
    """The bucket and its subscription share the gateway Terraform project."""
    if explicit_bucket:
        return explicit_bucket
    parts = (subscription or "").split("/")
    if len(parts) != 4 or parts[0] != "projects" or parts[2] != "subscriptions":
        return None
    return f"{parts[1]}-gateway-calls" if parts[1] and parts[3] else None
