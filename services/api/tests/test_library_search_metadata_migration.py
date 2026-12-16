"""The `20261216_library_search_metadata` copy of the generated word rule."""

from __future__ import annotations

import json
from importlib import util as importlib_util
from typing import Any

from ge_api.db.tables import Dataset
from ge_api.testing import API_ROOT

_MIGRATION = API_ROOT / "migrations/versions/20261216_library_search_metadata.py"
_RULE = API_ROOT.parents[1] / "scripts/search-words.generated.json"


def _load_migration() -> Any:
    """Load the library search metadata migration module from disk."""
    spec = importlib_util.spec_from_file_location(
        "m_20261216_library_search_metadata", _MIGRATION
    )
    assert spec is not None and spec.loader is not None
    module = importlib_util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Review: the generated SQL is checked on PostgreSQL, since no test may use a database.
# `_function` builds source and target in one loop per LOWER range, so their lengths
# cannot differ; on 2026-12-16 its SQL matched Python in all 5,560,315 scalar and
# 300,016 mixed-string cases on PostgreSQL 18.7 under en_US.UTF-8.
def test_the_migration_freezes_the_generated_rule() -> None:
    """Its tables equal the generated JSON's, the rule Python and TypeScript share; a
    Unicode upgrade regenerates that file and adds a new migration and function."""
    module = _load_migration()
    rule = json.loads(_RULE.read_text(encoding="utf-8"))
    assert rule["unicodeVersion"] == "15.1.0"
    assert rule["lower"] == module.LOWER
    assert rule["expansions"] == module.EXPANSIONS
    assert rule["cased"] == module.CASED
    assert rule["ignorable"] == module.IGNORABLE


def test_the_model_generates_the_column_the_migration_adds() -> None:
    """The model stores the column with the migration's frozen generated expression."""
    computed = Dataset.__table__.c.search_text.computed
    assert computed is not None
    assert computed.persisted
    assert str(computed.sqltext) == _load_migration().SEARCH_TEXT
