"""Schema contracts for the ranked search projections and their durable marks."""

import re
from io import StringIO

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.util import load_python_file
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import Base
from ge_api.testing import API_ROOT

_MIGRATIONS = str(API_ROOT / "migrations/versions")
_SEARCH_MIGRATION = "20261231_benchmark_search_tables.py"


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


def _migration_ddl() -> str:
    """Render the search migration with the PostgreSQL dialect."""
    migration = load_python_file(_MIGRATIONS, _SEARCH_MIGRATION)
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        migration.upgrade()
    return output.getvalue()


def test_dataset_text_edits_have_a_publication_stale_trigger() -> None:
    """The metadata source of direct benchmark words must request a rebuild."""
    ddl = _migration_ddl()
    assert re.search(
        r"AFTER UPDATE ON datasets\s+REFERENCING OLD TABLE AS old_rows "
        r"NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION "
        r"mark_benchmark_search_datasets\(\)",
        ddl,
    )
    handler = ddl.split("CREATE FUNCTION mark_benchmark_search_datasets()", 1)[1]
    body = handler.split("$$;")[0]
    assert "SELECT dataset_id, name, org, description, version FROM old_rows" in body
    assert "SELECT dataset_id, name, org, description, version FROM new_rows" in body


@pytest.mark.parametrize("table", ["task_search_metrics", "benchmark_search_metrics"])
def test_search_metric_edits_keep_both_audiences(table: str) -> None:
    """Signed-in runtime and band changes need the same marks as public changes."""
    handler = _migration_ddl().split(
        f"CREATE FUNCTION mark_benchmark_search_{table}()", 1
    )[1]
    body = handler.split("$$;")[0]
    assert "WHERE audience" not in body


def test_publication_stale_routes_cover_search_projection_sources() -> None:
    """Account for every legacy search input and the three newer inputs."""
    inputs = load_python_file(_MIGRATIONS, "20261229_search_v2_revisions.py")._INPUTS
    routed = load_python_file(_MIGRATIONS, _SEARCH_MIGRATION)._ROUTES
    outside = {
        # Access-only inputs belong to the readers.
        "task_shares",
        "custom_benchmark_shares",
        "organizations",
        "organization_members",
        "users",
        # Community memberships are outside canonical publication words.
        "custom_benchmarks",
        "custom_benchmark_tasks",
        # The writer owns lineage, run eligibility, and keyed task refresh.
        "task_run_returns",
        "job_submissions",
        "run_group_attempt_executions",
        "run_group_attempt_current_executions",
        "trial_metric_values",
        "run_list_keys",
        # Search reads labels from the packaged TAXONOMY_REGISTRY.
        "task_taxonomy_registry_terms",
    }
    score_routes = load_python_file(
        _MIGRATIONS, "20261229_search_v2_index_versions.py"
    )._ROUTES
    extra = {
        "task_search_mcps": "task_id digest names",
        "task_search_metrics": score_routes["task_search_metrics"].fields,
        "benchmark_search_metrics": score_routes["benchmark_search_metrics"].fields,
    }
    assert routed.keys() | outside == inputs.keys() | extra.keys()
    assert routed.keys().isdisjoint(outside)
    for table, route in routed.items():
        required = extra[table] if table in extra else inputs[table].content
        assert set(required.split()) <= set(route.fields.split()), table
