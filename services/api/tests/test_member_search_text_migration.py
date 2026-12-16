"""The `20261216_member_search_text` copy of the member search expression."""

from __future__ import annotations

from importlib import util as importlib_util
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables.canonical_datasets import member_search_text
from ge_api.testing import API_ROOT

_MIGRATION = API_ROOT / "migrations/versions/20261216_member_search_text.py"


def _load_migration() -> Any:
    """Load the member search text migration module from disk."""
    spec = importlib_util.spec_from_file_location(
        "m_20261216_member_search_text", _MIGRATION
    )
    assert spec is not None and spec.loader is not None
    module = importlib_util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Review: the trigger and backfill are checked on PostgreSQL, since no test may use a
# database; on 2026-12-16 they held on every write path on PostgreSQL 18.7 (STA-938-C).
def test_the_trigger_stores_what_rest_matches() -> None:
    """The migration's frozen expression is the one `GET /tasks` matches words in."""
    rendered = member_search_text(sa.column("name"), sa.column("title")).compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    assert str(rendered) == _load_migration().search_text("")
