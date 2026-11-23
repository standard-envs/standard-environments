"""Writing a stored `harbor_payload` by key, so only the keys a writer sets change and
a key another writer committed after the row was read survives."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from ge_api.db.tables import Trial


async def patch_payload(
    session: AsyncSession,
    trial: Trial,
    keys: Mapping[str, Any],
    *,
    guard: Collection[str] = (),
) -> bool:
    """Set *keys* on *trial*'s stored payload in one UPDATE and reload it onto *trial*;
    with *guard*, only while each guarded key still holds what *trial* carries."""
    held = trial.harbor_payload or {}
    where = [Trial.trial_id == trial.trial_id]
    for key in guard:
        # A key absent from the row stays absent; a present one must hold its value.
        # Review finding shown invalid: each guarded key holds a string or a dict, never
        # a JSON null, so a held value is never None.
        where.append(
            Trial.harbor_payload[key] == sa.literal(held[key], JSONB)
            if key in held
            else Trial.harbor_payload[key].is_(None)
        )
    stored = await session.scalar(
        sa.update(Trial)
        .where(*where)
        .values(harbor_payload=Trial.harbor_payload.op("||")(dict(keys)))
        .returning(Trial.harbor_payload)
        .execution_options(synchronize_session=False)
    )
    if stored is None:
        return False
    set_committed_value(trial, "harbor_payload", stored)
    return True
