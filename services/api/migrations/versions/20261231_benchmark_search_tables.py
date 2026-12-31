"""Store ranked search projections and queue publication changes."""

from typing import NamedTuple

from alembic import op

revision = "af60a6878c3b"
down_revision = "2e6d3a8704bc"
branch_labels = None
depends_on = None

_SCHEMA = """
CREATE TABLE benchmark_search_words (
    word text NOT NULL,
    dataset_id uuid NOT NULL CONSTRAINT fk_benchmark_search_words_dataset_id
        REFERENCES canonical_dataset_publications ON DELETE CASCADE,
    direct_score smallint NOT NULL,
    task_count integer NOT NULL,
    best_score smallint NOT NULL,
    hits text NOT NULL,
    CONSTRAINT pk_benchmark_search_words PRIMARY KEY (word, dataset_id)
);
CREATE INDEX ix_benchmark_search_words_dataset ON benchmark_search_words (dataset_id);
CREATE TABLE benchmark_search_facets (
    dataset_id uuid NOT NULL CONSTRAINT fk_benchmark_search_facets_dataset_id
        REFERENCES canonical_dataset_publications ON DELETE CASCADE,
    axis text NOT NULL,
    vals jsonb NOT NULL,
    CONSTRAINT pk_benchmark_search_facets PRIMARY KEY (dataset_id, axis)
);
CREATE INDEX ix_benchmark_search_facets_axis
    ON benchmark_search_facets (axis, dataset_id);
CREATE TABLE task_search_keyed (
    task_id uuid CONSTRAINT pk_task_search_keyed PRIMARY KEY,
    digest text NOT NULL,
    name text NOT NULL,
    title text NOT NULL,
    search_text text NOT NULL,
    facets jsonb NOT NULL,
    CONSTRAINT fk_task_search_keyed_task_id_digest FOREIGN KEY (task_id, digest)
        REFERENCES tasks (task_id, digest) ON DELETE CASCADE
);
CREATE TABLE benchmark_search_stale (
    mark_id bigint GENERATED ALWAYS AS IDENTITY
        CONSTRAINT pk_benchmark_search_stale PRIMARY KEY,
    dataset_id uuid NOT NULL
);
CREATE INDEX ix_benchmark_search_stale_dataset ON benchmark_search_stale (dataset_id);
CREATE TABLE benchmark_search_digests (
    dataset_id uuid CONSTRAINT pk_benchmark_search_digests PRIMARY KEY
        CONSTRAINT fk_benchmark_search_digests_dataset_id
        REFERENCES canonical_dataset_publications ON DELETE CASCADE,
    digest text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE FUNCTION mark_benchmark_search_stale(dataset_ids uuid[]) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO benchmark_search_stale (dataset_id)
    SELECT DISTINCT unnest(dataset_ids);
    IF FOUND THEN
        PERFORM pg_notify('search_v2_content_changed', '');
    END IF;
END;
$$;
"""

# Mirror dataset_filters.current_publication_ids, restricted to affected memberships.
_CURRENT = """NOT EXISTS (
    SELECT 1 FROM canonical_dataset_publications newer
    WHERE newer.name = p.name
      AND (newer.created_at, newer.dataset_id) > (p.created_at, p.dataset_id)
)"""
_PUBLICATIONS = f"""JOIN canonical_dataset_publications p USING (dataset_id)
    WHERE {_CURRENT}"""
_CURRENT_DATASETS = f"SELECT p.dataset_id FROM changed {_PUBLICATIONS}"
_MEMBERS = "SELECT DISTINCT dataset_id FROM changed"
_NAMED = f"""{_MEMBERS}
    UNION SELECT p.dataset_id FROM canonical_dataset_publications p
    JOIN changed USING (name)"""
_TASK_DATASETS = f"""SELECT DISTINCT m.dataset_id FROM {{source}} c
    JOIN canonical_dataset_tasks m ON m.task_id = c.task_id{{digest}}
    {_PUBLICATIONS}"""
# The Cloud Run writer will refresh keyed rows outside current publications.
_TASKS = _TASK_DATASETS.format(source="changed", digest="")
_VERSIONS = _TASK_DATASETS.format(
    source="changed", digest=" AND m.task_digest = c.digest"
)
_OUTCOMES = _TASK_DATASETS.format(
    source="""(SELECT task_id FROM changed
    UNION SELECT t.task_id FROM changed c
    JOIN trials t ON t.trial_id = c.root_trial_id)""",
    digest="",
)
_METRICS = (
    "audience source model_count strongest_score weakest_score mean_score "
    "difficulty_band typical_runtime_sec"
)
_EVENTS = {
    "INSERT": "REFERENCING NEW TABLE AS new_rows",
    "DELETE": "REFERENCING OLD TABLE AS old_rows",
    "UPDATE": "REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows",
    "TRUNCATE": "",
}


class _Route(NamedTuple):
    """Watched source fields, affected-dataset query and optional row predicate."""

    fields: str
    datasets: str
    predicate: str = ""
    row_update: bool = False


_ROUTES = {
    "datasets": _Route("dataset_id org description", _CURRENT_DATASETS),
    "canonical_dataset_publications": _Route(
        "dataset_id name version created_at is_current source_published_at "
        "source_published_at_kind source_published_at_source "
        "signed_in_scored_run_count public_scored_run_count",
        _NAMED,
    ),
    "canonical_dataset_tasks": _Route(
        "dataset_id task_id task_digest ordinal", _MEMBERS
    ),
    "task_metadata_documents": _Route("task_id digest document", _VERSIONS),
    "task_search_mcps": _Route("task_id digest names", _VERSIONS),
    "task_search_metrics": _Route(
        f"task_id digest {_METRICS}", _VERSIONS, "audience = 'public'"
    ),
    "benchmark_search_metrics": _Route(
        f"dataset_id {_METRICS} scored_task_count total_task_count",
        _CURRENT_DATASETS,
        "audience = 'public'",
    ),
    "task_taxonomy_assignments": _Route(
        "task_id taxonomy_version axis term_key is_primary", _TASKS
    ),
    "trials": _Route(
        "trial_id task_id task_digest job_id finished_at owner_only "
        "n_output_tokens harbor_payload",
        _TASKS,
        "finished_at IS NOT NULL",
        row_update=True,
    ),
    "trial_outcomes": _Route(
        "trial_id task_id root_trial_id job_id finished_at root_finished_at "
        "authoritative eligible outcome_class failure_class no_answer "
        "score_reward runtime_seconds",
        _OUTCOMES,
        "finished_at IS NOT NULL",
        row_update=True,
    ),
}


def _selection(route: _Route, table: str) -> str:
    """Render one transition-table projection or one finished trial row."""
    fields = route.fields.split()
    if route.row_update and table in ("OLD", "NEW"):
        columns = ", ".join(f"{table}.{field} AS {field}" for field in fields)
        return f"SELECT {columns} WHERE {table}.{route.predicate}"
    where = f" WHERE {route.predicate}" if route.predicate else ""
    return f"SELECT {', '.join(fields)} FROM {table}{where}"


def _handler(table: str, route: _Route) -> str:
    """Find affected publications from old and new versions of watched inputs."""
    old = _selection(route, "old_rows")
    new = _selection(route, "new_rows")
    update = f"({old} EXCEPT {new}) UNION ALL ({new} EXCEPT {old})"
    if route.row_update:
        update = f"{_selection(route, 'OLD')} UNION ALL {_selection(route, 'NEW')}"
    return f"""
CREATE FUNCTION mark_benchmark_search_{table}() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE dataset_ids uuid[];
BEGIN
    CASE TG_OP
        WHEN 'INSERT' THEN
            dataset_ids := ARRAY(WITH changed AS ({new}) {route.datasets});
        WHEN 'DELETE' THEN
            dataset_ids := ARRAY(WITH changed AS ({old}) {route.datasets});
        WHEN 'UPDATE' THEN
            dataset_ids := ARRAY(WITH changed AS ({update}) {route.datasets});
        ELSE
            dataset_ids := ARRAY(SELECT dataset_id FROM canonical_dataset_publications);
    END CASE;
    PERFORM mark_benchmark_search_stale(dataset_ids);
    RETURN NULL;
END;
$$;
"""


def _trigger(table: str, event: str, route: _Route) -> str:
    """Use column-scoped trial updates and statement triggers for the other writes."""
    scope = f"{_EVENTS[event]} FOR EACH STATEMENT"
    verb = event
    if event == "UPDATE" and route.row_update:
        fields = route.fields.split()
        verb = "UPDATE OF " + ", ".join(fields)
        old = ", ".join(f"OLD.{field}" for field in fields)
        new = ", ".join(f"NEW.{field}" for field in fields)
        scope = f"""FOR EACH ROW WHEN (
            (OLD.{route.predicate} OR NEW.{route.predicate})
            AND ({old}) IS DISTINCT FROM ({new}))"""
    timing = "BEFORE" if event == "TRUNCATE" else "AFTER"
    return (
        f"CREATE TRIGGER benchmark_search_stale_{event.lower()} {timing} {verb} "
        f"ON {table} {scope} EXECUTE FUNCTION mark_benchmark_search_{table}()"
    )


def upgrade() -> None:
    """Create the projections and attach stale marks to their source writes."""
    op.execute(_SCHEMA)
    for table, route in _ROUTES.items():
        # bounded: install one trigger function for each declared source table
        op.execute(_handler(table, route))
        for event in _EVENTS:
            # bounded: install one trigger for each source table and event
            op.execute(_trigger(table, event, route))


def downgrade() -> None:
    """Detach source triggers before removing their functions and output tables."""
    for table in _ROUTES:
        for event in _EVENTS:
            # bounded: remove each installed event trigger
            op.execute(
                f"DROP TRIGGER benchmark_search_stale_{event.lower()} ON {table}"
            )
        # bounded: remove each installed source function
        op.execute(f"DROP FUNCTION mark_benchmark_search_{table}()")
    op.execute("DROP FUNCTION mark_benchmark_search_stale(uuid[])")
    op.execute(
        "DROP TABLE benchmark_search_digests, benchmark_search_stale, "
        "task_search_keyed, benchmark_search_facets, benchmark_search_words"
    )
