"""Helpers for tests of deleting analyses and the comparisons built on them."""

from __future__ import annotations

from uuid import UUID

from analyses_api_support import OWNER

from ge_api.db.tables import (
    Analysis,
)

ADMIN = "dev-admin"
TREE = "sha256:" + "d" * 64


async def _analysis(
    session, group_id: UUID, *, by: str = OWNER, status: str = "failed", **fields
) -> Analysis:
    """A run-group analysis as a launch files one; `ready` carries its report tree."""
    tree = (
        {"manifest_digest": TREE, "file_count": 3, "unpacked_bytes": 120}
        if status == "ready"
        else {}
    )
    row = Analysis(
        target_kind="run_group",
        group_id=group_id,
        producer="run-analysis@0.4.0",
        agent="codex",
        submitted_by=by,
        status=status,
        **tree,
        **fields,
    )
    session.add(row)
    await session.flush()
    return row
