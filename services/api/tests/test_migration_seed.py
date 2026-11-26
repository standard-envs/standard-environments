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


def test_insert_uses_the_schema_when_an_omitted_column_has_no_default() -> None:
    """An omitted nullable column stays null if the database has no default."""
    engine = sa.create_engine("sqlite://")
    try:
        with Session(engine) as session:
            session.execute(
                sa.text(
                    "CREATE TABLE repo_sources (source_id TEXT PRIMARY KEY, "
                    "manifest_path TEXT)"
                )
            )
            row = insert_migration_row(session, "repo_sources", source_id="source")
            assert row["manifest_path"] is None
    finally:
        engine.dispose()
