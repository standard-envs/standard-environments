"""Call-record naming shared by settings validation and the deletion consumer."""

from __future__ import annotations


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
