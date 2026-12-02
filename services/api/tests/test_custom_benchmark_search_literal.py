"""Community search escapes SQL wildcard characters."""

from typing import cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services import custom_benchmarks
from ge_core.ports.identity import Principal


@pytest.fixture
def _fresh_log_admission():
    """These service-only checks do not read job logs."""


def test_escape_community_search_literals():
    """Escape LIKE metacharacters while preserving ordinary text."""
    cases = [
        ("rate 50%", r"rate 50\%"),
        ("entry_one", r"entry\_one"),
        (r"folder\entry", r"folder\\entry"),
        (r"a_b%\c", r"a\_b\%\\c"),
        ("mixed case", "mixed case"),
    ]
    for search, expected in cases:
        assert custom_benchmarks._escape_like(search) == expected


@pytest.mark.asyncio
async def test_community_search_compiles_literal_patterns(monkeypatch):
    """Apply the escaped query and escape clause to both search fields."""
    page = AsyncMock(return_value=([], 0))
    monkeypatch.setattr(custom_benchmarks, "_benchmark_page", page)
    await custom_benchmarks.list_published(
        cast(AsyncSession, None),
        cast(Principal, None),
        limit=50,
        offset=0,
        q=r"  a_b%\c  ",
    )
    predicate = page.await_args.args[2][1]
    dialect = postgresql.asyncpg.dialect()
    # A connected asyncpg dialect detects standard_conforming_strings=on.
    dialect._backslash_escapes = False
    compiled = predicate.compile(dialect=dialect)
    sql = str(compiled)
    assert "custom_benchmarks.name ILIKE" in sql
    assert "custom_benchmarks.description ILIKE" in sql
    assert sql.count("ESCAPE '\\'") == 2
    assert list(compiled.params.values()) == [r"%a\_b\%\\c%", r"%a\_b\%\\c%"]
