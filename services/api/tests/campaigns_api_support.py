"""Helpers for tests of starting, joining and ending campaigns."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from run_groups_api_support import USER, _versioned_codex_launch

from ge_api.db.tables import (
    Campaign,
    UserCredential,
)

ADMIN = "dev-admin"


async def _campaign_row(session, started: dict) -> Campaign:
    """The stored campaign, read fresh."""
    session.expire_all()
    return await session.get(Campaign, UUID(started["campaign_id"]))


async def _bench(client, session, fake_catalogs, *, count: int = 6):
    """A public benchmark, the starter's API key, and the launch both carry."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True, count=count
    )
    base = request("unused")
    credential = await session.scalar(
        sa.select(UserCredential.credential_id).where(UserCredential.user_id == USER)
    )
    return base["dataset_id"], {**base["run"], "credential_id": str(credential)}


def _range(run: dict, first: int, last: int, key: str, **top: object) -> dict:
    """A start or join body over ordinals `first` to `last`."""
    return {
        "from_ordinal": first,
        "to_ordinal": last,
        "idempotency_key": key,
        "run": run,
        **top,
    }
