"""Rules for a workflow's names, shared by the API and `se`."""

from __future__ import annotations

#: A GCS object name stops at 1,024 bytes, and the lane shares it with the owner, the
#: run folder and the longest log path saved in that folder.
LANE_MAX_BYTES = 255


def clean_lane(value: str) -> str:
    """*value* trimmed; ValueError when empty, unprintable or no single short folder."""
    lane = value.strip()
    if not lane or not lane.isprintable():
        raise ValueError("must be printable text and not empty")
    if lane in {".", ".."} or "/" in lane or "\\" in lane:
        raise ValueError("must be one folder name, not a path")
    if len(lane.encode()) > LANE_MAX_BYTES:
        raise ValueError(f"must be at most {LANE_MAX_BYTES} bytes")
    return lane
