"""A check that a transient row carries every column the table requires."""

from typing import Any

import sqlalchemy as sa


def unset_required(row: Any) -> list[str]:
    """Names of the non-null columns with no default that *row* leaves unset."""
    return [
        attr.key
        for attr in sa.inspect(type(row)).column_attrs
        for column in attr.columns
        if not column.nullable
        and column.default is None
        and column.server_default is None
        and getattr(row, attr.key) is None
    ]
