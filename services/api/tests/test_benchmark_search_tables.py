"""Schema contracts for the ranked search projections and their durable marks."""

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import Base


@pytest.mark.parametrize(
    ("name", "key", "index"),
    [
        ("benchmark_search_words", ["word", "dataset_id"], ["dataset_id"]),
        ("benchmark_search_facets", ["dataset_id", "axis"], ["axis", "dataset_id"]),
        ("task_search_keyed", ["task_id"], []),
    ],
)
def test_ranked_search_projects_flat_keys_and_btree_indexes(
    name: str, key: list[str], index: list[str]
) -> None:
    """The future Zero queries use scalar keys without replicating GIN indexes."""
    table = Base.metadata.tables.get(name)
    assert table is not None
    assert list(table.primary_key.columns.keys()) == key
    assert [list(item.columns.keys()) for item in table.indexes] == (
        [index] if index else []
    )
    assert all(
        item.dialect_options["postgresql"]["using"] in (False, None, "btree")
        for item in table.indexes
    )


def test_ranked_search_payloads_and_cascades_follow_source_identity() -> None:
    """A deleted source removes derived rows while a stale mark survives."""
    tables = Base.metadata.tables
    words = tables.get("benchmark_search_words")
    assert words is not None
    facets = tables["benchmark_search_facets"]
    assert type(words.c.hits.type) is sa.Text
    assert isinstance(facets.c.vals.type, postgresql.JSONB)
    assert isinstance(tables["task_search_keyed"].c.facets.type, postgresql.JSONB)
    for name in (
        "benchmark_search_words",
        "benchmark_search_facets",
        "benchmark_search_digests",
    ):
        publication = next(iter(tables[name].foreign_keys))
        assert (
            publication.target_fullname == "canonical_dataset_publications.dataset_id"
        )
        assert publication.ondelete == "CASCADE"

    version = next(iter(tables["task_search_keyed"].foreign_key_constraints))
    assert [(item.parent.name, item.target_fullname) for item in version.elements] == [
        ("task_id", "tasks.task_id"),
        ("digest", "tasks.digest"),
    ]
    assert version.ondelete == "CASCADE"
    stale = tables["benchmark_search_stale"]
    assert not stale.foreign_keys
    assert stale.c.mark_id.identity is not None
    assert stale.c.mark_id.identity.always
