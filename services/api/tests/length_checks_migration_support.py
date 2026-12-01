"""Helpers for tests of the listed-model length checks migration."""

import sqlalchemy as sa


def _engine(url: str) -> sa.engine.Engine:
    """A sync engine on the temporary database."""
    return sa.create_engine(url.replace("+asyncpg", "+psycopg"))
