"""Contracts for inserts against historical migration schemas."""

import pytest
import sqlalchemy as sa
from migration_seed import insert_migration_row
from sqlalchemy.orm import Session


def test_insert_rejects_a_column_missing_from_the_reflected_table() -> None:
    """An explicitly supplied value must survive the insert or raise."""
    engine = sa.create_engine("sqlite://")
    try:
        with Session(engine) as session:
            session.execute(
                sa.text("CREATE TABLE users (user_id TEXT PRIMARY KEY, role TEXT)")
            )
            with pytest.raises(ValueError, match=r"users.*display_name"):
                insert_migration_row(
                    session, "users", user_id="a", role="contributor", display_name="A"
                )
            assert session.scalar(sa.text("SELECT count(*) FROM users")) == 0
    finally:
        engine.dispose()
