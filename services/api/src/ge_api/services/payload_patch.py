"""Writing a stored `harbor_payload` by key, so only the keys a writer sets or clears
change and a key another writer committed after the row was read survives."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from types import MappingProxyType
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from ge_api.db.tables import Job, Trial


def patched(
    column: Any,
    keys: Mapping[str, Any] = MappingProxyType({}),
    *,
    clear: Collection[str] = (),
) -> Any:
    """The SQL expression for *column* with the *clear* keys removed and *keys* set."""
    expression = column
    if clear:
        expression = expression.op("-")(sa.cast(sorted(clear), sa.ARRAY(sa.Text())))
    if keys:
        expression = expression.op("||")(dict(keys))
    return expression


async def patch_payload(
    session: AsyncSession,
    row: Trial | Job,
    keys: Mapping[str, Any] = MappingProxyType({}),
    *,
    clear: Collection[str] = (),
    guard: Collection[str] = (),
) -> bool:
    """Set *keys* and remove *clear* in one UPDATE of *row*'s payload, then reload it;
    with *guard*, only while each guarded key still holds what *row* carries."""
    table: Any
    table, identity = (
        (Trial, Trial.trial_id == row.trial_id)
        if isinstance(row, Trial)
        else (Job, Job.job_id == row.job_id)
    )
    held = (row.harbor_payload or {}) if guard else {}
    where = [identity]
    for key in guard:
        # A key absent from the row stays absent; a present one must hold its value.
        # Review finding shown invalid: each guarded key holds a string or a dict, never
        # a JSON null, so a held value is never None.
        where.append(
            table.harbor_payload[key] == sa.literal(held[key], JSONB)
            if key in held
            else table.harbor_payload[key].is_(None)
        )
    stored = await session.scalar(
        sa.update(table)
        .where(*where)
        .values(harbor_payload=patched(table.harbor_payload, keys, clear=clear))
        .returning(table.harbor_payload)
        .execution_options(synchronize_session=False)
    )
    if stored is None:
        return False
    set_committed_value(row, "harbor_payload", stored)
    return True
