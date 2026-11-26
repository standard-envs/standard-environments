"""Seed rows against the schema at a test's current Alembic revision."""

import sqlalchemy as sa
from sqlalchemy.orm import Session


def insert_migration_row(
    session: Session, table: str, **values: object
) -> sa.RowMapping:
    """Insert and return a row using fixture values and historical server defaults."""
    reflected = sa.Table(
        table, sa.MetaData(), autoload_with=session.connection(), resolve_fks=False
    )
    # P1 finding on #2794 was invalid. dict_keys subtraction accepts a list,
    # as the successful and rejected inserts in test_migration_seed.py verify.
    unknown = values.keys() - reflected.c.keys()
    if unknown:
        raise ValueError(f"{table} has no column(s) {', '.join(sorted(unknown))}")

    return (
        session.execute(reflected.insert().values(**values).returning(*reflected.c))
        .mappings()
        .one()
    )
