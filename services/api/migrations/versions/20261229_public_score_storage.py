"""Store public leaderboard observations and audience-specific search metrics."""

from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d3a8b62f10ce"
down_revision = "a2f7c4e91d68"
branch_labels = None
depends_on = None

_TABLES = (
    "task_public_score_snapshots",
    "benchmark_public_score_snapshots",
    "task_search_metrics",
    "benchmark_search_metrics",
)
_EVENTS = {
    "INSERT": "REFERENCING NEW TABLE AS new_rows",
    "UPDATE": "REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows",
    "DELETE": "REFERENCING OLD TABLE AS old_rows",
    "TRUNCATE": "",
}
_quote = postgresql.dialect().identifier_preparer.quote

# PostgreSQL CHECK expressions cannot contain a subquery over the model map.
_VALIDATE = """
CREATE FUNCTION public_score_models_valid(
    scores jsonb, unit text, models integer,
    strongest text, high double precision, weakest text, low double precision
) RETURNS boolean LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT CASE WHEN jsonb_typeof(scores) = 'object' THEN
        scores ? strongest AND scores ? weakest
        AND (
            SELECT count(*) = models AND bool_and(
                key ~ '[^[:space:]]' AND
                CASE WHEN jsonb_typeof(value) = 'number' THEN
                    value::numeric BETWEEN 0 AND 1
                    AND value::double precision BETWEEN low AND high
                    AND (key <> strongest OR value::double precision = high)
                    AND (key <> weakest OR value::double precision = low)
                    AND (unit <> 'binary_pass' OR value::numeric IN (0, 1))
                ELSE false END
            )
            FROM jsonb_each(scores)
        )
    ELSE false END
$$
"""

_INVALIDATE = """
CREATE FUNCTION search_v2_score_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NOT EXISTS (SELECT FROM new_rows) THEN RETURN NULL; END IF;
    ELSIF TG_OP = 'DELETE' THEN
        IF NOT EXISTS (SELECT FROM old_rows) THEN RETURN NULL; END IF;
    ELSIF TG_OP = 'UPDATE' THEN
        IF NOT EXISTS (SELECT * FROM old_rows EXCEPT ALL SELECT * FROM new_rows)
        THEN RETURN NULL; END IF;
    END IF;
    PERFORM search_v2_advance(true, false);
    RETURN NULL;
END;
$$
"""


def _task() -> list[sa.Column[Any] | sa.Constraint]:
    """Bind task evidence to the task ID and digest."""
    return [
        sa.Column("task_id", sa.Uuid, primary_key=True),
        sa.Column("digest", sa.Text, nullable=False),
        sa.ForeignKeyConstraint(
            ("task_id", "digest"), ("tasks.task_id", "tasks.digest"), ondelete="CASCADE"
        ),
    ]


def _publication() -> sa.Column[Any]:
    """Keep each publication's evidence separate from later releases."""
    return sa.Column(
        "dataset_id",
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )


def _snapshot() -> list[sa.Column[Any] | sa.Constraint]:
    """Store normalized model scores alongside the original measurement units."""
    return [
        sa.Column("source_adapter", sa.Text, primary_key=True),
        sa.Column("source_url", sa.Text, primary_key=True),
        sa.Column("source_revision", sa.Text, primary_key=True),
        sa.Column("score_unit", sa.Text, nullable=False),
        sa.Column("model_count", sa.Integer, nullable=False),
        sa.Column("strongest_model", sa.Text, nullable=False),
        sa.Column("strongest_score", sa.Double, nullable=False),
        sa.Column("weakest_model", sa.Text, nullable=False),
        sa.Column("weakest_score", sa.Double, nullable=False),
        sa.Column("mean_score", sa.Double, nullable=False),
        sa.Column("median_score", sa.Double, nullable=False),
        sa.Column("per_model_scores", postgresql.JSONB, nullable=False),
        sa.Column("typical_runtime_sec", sa.Double),
        sa.Column("runtime_field_name", sa.Text),
        sa.Column("runtime_unit", sa.Text),
        sa.Column(
            "imported_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "source_adapter ~ '[^[:space:]]' AND source_revision ~ '[^[:space:]]' "
            "AND source_url ~* '^https?://[^/@?#[:space:]]+([/?#][^[:space:]]*)?$'",
            name="provenance",
        ),
        sa.CheckConstraint(
            "score_unit IN ('pass_rate', 'binary_pass', "
            "'normalized_0_1', 'raw_bounded')",
            name="score_unit",
        ),
        sa.CheckConstraint(
            "model_count >= 1 AND strongest_score BETWEEN 0 AND 1 "
            "AND weakest_score BETWEEN 0 AND 1 AND weakest_score <= strongest_score "
            "AND mean_score BETWEEN 0 AND 1 AND median_score BETWEEN 0 AND 1 "
            "AND mean_score BETWEEN weakest_score AND strongest_score "
            "AND median_score BETWEEN weakest_score AND strongest_score",
            name="scores",
        ),
        sa.CheckConstraint(
            "public_score_models_valid(per_model_scores, score_unit, model_count, "
            "strongest_model, strongest_score, weakest_model, weakest_score)",
            name="models",
        ),
        sa.CheckConstraint(
            "(typical_runtime_sec IS NULL AND runtime_field_name IS NULL "
            "AND runtime_unit IS NULL) OR "
            "(typical_runtime_sec IS NOT NULL AND typical_runtime_sec > 0 "
            "AND typical_runtime_sec < 'Infinity'::float8 "
            "AND runtime_field_name IS NOT NULL "
            "AND runtime_field_name ~ '[^[:space:]]' "
            "AND runtime_unit IS NOT NULL "
            "AND runtime_unit IN ('milliseconds', 'seconds', 'minutes', 'hours'))",
            name="runtime",
        ),
    ]


def _metrics() -> list[sa.Column[Any] | sa.Constraint]:
    """Allow measured runtimes even when no model scores are available."""
    return [
        sa.Column("audience", sa.Text, primary_key=True),
        sa.Column("source", sa.Text, nullable=False),
        sa.Column("model_count", sa.Integer, nullable=False),
        sa.Column("strongest_score", sa.Double),
        sa.Column("weakest_score", sa.Double),
        sa.Column("mean_score", sa.Double),
        sa.Column("difficulty_band", sa.Text),
        sa.Column("typical_runtime_sec", sa.Double),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("audience IN ('public', 'signed_in')", name="audience"),
        sa.CheckConstraint(
            "source IN ('internal_ge', 'public_leaderboard', 'blended')",
            name="source",
        ),
        sa.CheckConstraint(
            "(model_count = 0 AND strongest_score IS NULL AND weakest_score IS NULL "
            "AND mean_score IS NULL AND difficulty_band IS NULL "
            "AND typical_runtime_sec IS NOT NULL) OR "
            "(model_count >= 1 AND strongest_score IS NOT NULL "
            "AND weakest_score IS NOT NULL AND mean_score IS NOT NULL "
            "AND weakest_score >= 0 AND weakest_score <= mean_score "
            "AND mean_score <= strongest_score AND strongest_score <= 1 "
            "AND (difficulty_band IS NULL OR difficulty_band ~ '[^[:space:]]'))",
            name="evidence",
        ),
        sa.CheckConstraint(
            "typical_runtime_sec > 0 AND typical_runtime_sec < 'Infinity'::float8",
            name="runtime",
        ),
    ]


def upgrade() -> None:
    """Create the four empty tables and attach content revision triggers."""
    op.execute(_VALIDATE)
    op.create_table(
        "task_public_score_snapshots",
        *_task(),
        sa.Column("benchmark", sa.Text, primary_key=True),
        sa.Column("task_name", sa.Text, nullable=False),
        *_snapshot(),
        sa.CheckConstraint(
            "benchmark ~ '[^[:space:]]' AND task_name ~ '[^[:space:]]'",
            name="labels",
        ),
    )
    op.create_table(
        "benchmark_public_score_snapshots",
        _publication(),
        sa.Column(
            "split_name", sa.Text, primary_key=True, server_default=sa.text("''")
        ),
        *_snapshot(),
        sa.CheckConstraint(
            "split_name = '' OR split_name ~ '[^[:space:]]'", name="split"
        ),
    )
    op.create_table("task_search_metrics", *_task(), *_metrics())
    op.create_table(
        "benchmark_search_metrics",
        _publication(),
        *_metrics(),
        sa.Column("scored_task_count", sa.Integer, nullable=False),
        sa.Column("total_task_count", sa.Integer, nullable=False),
        sa.CheckConstraint(
            "scored_task_count >= 0 AND scored_task_count <= total_task_count",
            name="coverage",
        ),
    )
    op.execute(_INVALIDATE)
    for table in _TABLES:
        for event, transition in _EVENTS.items():
            # bounded: one trigger per table and write event
            op.execute(
                f"CREATE TRIGGER search_v2_{event.lower()} AFTER {event} "
                f"ON {_quote(table)} {transition} "
                "FOR EACH STATEMENT EXECUTE FUNCTION search_v2_score_changed()"
            )


def downgrade() -> None:
    """Detach the triggers and remove the tables before their shared functions."""
    for table in _TABLES:
        for event in _EVENTS:
            # bounded: remove each trigger created above
            op.execute(f"DROP TRIGGER search_v2_{event.lower()} ON {_quote(table)}")
        op.drop_table(table)
    op.execute("DROP FUNCTION search_v2_score_changed()")
    op.execute(
        "DROP FUNCTION public_score_models_valid(jsonb, text, integer, "
        "text, double precision, text, double precision)"
    )
