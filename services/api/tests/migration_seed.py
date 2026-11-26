"""Seed rows against the schema at a test's current Alembic revision."""

import sqlalchemy as sa
from sqlalchemy.orm import Session

from ge_api.db.base import Base


def insert_migration_row(
    session: Session, table: str, **values: object
) -> sa.RowMapping:
    """Insert and return a historical row, applying Python defaults for its columns."""
    reflected = sa.Table(
        table, sa.MetaData(), autoload_with=session.connection(), resolve_fks=False
    )
    unknown = values.keys() - reflected.c.keys()
    if unknown:
        raise ValueError(f"{table} has no column(s) {', '.join(sorted(unknown))}")

    model = Base.metadata.tables[table].c
    for column in reflected.c:
        default = model[column.name].default if column.name in model else None
        if isinstance(default, sa.ColumnDefault) and not default.is_clause_element:
            column.default = default
    return (
        session.execute(reflected.insert().values(**values).returning(*reflected.c))
        .mappings()
        .one()
    )
