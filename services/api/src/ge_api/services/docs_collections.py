"""Byte budgets for documentation contribution pages."""

from collections.abc import Iterable
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import SQLColumnExpression

COLLECTION_BYTE_BUDGET = 2 * 1024 * 1024


def json_text_bytes(*columns: SQLColumnExpression[Any]) -> sa.ColumnElement[int]:
    """Measure encoded text in PostgreSQL without transferring large values."""
    return sa.literal(1024) + sum(
        sa.func.coalesce(
            sa.func.octet_length(sa.cast(sa.func.to_json(column), sa.Text)), 4
        )
        for column in columns
    )


def bounded_ids(candidates: Iterable[tuple[UUID, int]]) -> list[UUID]:
    """Keep a contiguous byte-bounded page, always allowing one whole item."""
    ids: list[UUID] = []
    size = 0
    for key, encoded_bytes in candidates:
        if ids and size + encoded_bytes > COLLECTION_BYTE_BUDGET:
            break
        ids.append(key)
        size += encoded_bytes
    return ids
