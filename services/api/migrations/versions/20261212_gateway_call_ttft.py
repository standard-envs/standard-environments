"""Index routed calls for TTFT and queue a score refresh when they arrive (STA-121)."""

import sqlalchemy as sa
from alembic import op

revision = "a512af7012c9"
down_revision = "db2b2611e2a0"
branch_labels = None
depends_on = None

_TABLE = "gateway_call_records"
_INDEX = "ix_gateway_call_records_ttft"
_TRIGGER = "score_refresh_gateway_call_insert"
# A session anchor without a delay can confirm or contradict a timed call's owner.
# Code rules 12 and 14 leave eligible evidence uncapped.
_CALLS = (
    "key_kind = 'job' AND status = 'success' AND started_at IS NOT NULL "
    "AND (first_token_at >= started_at OR session <> '')"
)

_FAMILIES = f"""
 WITH routed AS MATERIALIZED (
  SELECT DISTINCT r.job_id
  FROM (SELECT DISTINCT job_id, model FROM changed WHERE {_CALLS}) c
  JOIN job_gateway_routes r
    ON r.job_id = CASE WHEN pg_input_is_valid(c.job_id, 'uuid')
                       THEN CAST(c.job_id AS uuid) END
   AND CAST(r.job_id AS text) = c.job_id
   AND c.model IN (r.model, r.deployment_alias)
 )
 SELECT t.org, t.name, c.job_id FROM routed c
 JOIN job_submissions j ON j.job_id = c.job_id
 JOIN tasks t ON t.task_id = j.task_id
 UNION
 SELECT t.org, t.name, c.job_id FROM routed c
 JOIN trials r ON r.job_id = c.job_id
 JOIN tasks t ON t.task_id = r.task_id
"""


def upgrade() -> None:
    """Build the partial index concurrently and queue actual inserts for the drain."""
    with op.get_context().autocommit_block():
        if not op.get_context().as_sql:
            valid = (
                op.get_bind()
                .execute(  # bounded: single-row lookup by index name
                    sa.text(
                        "SELECT indisvalid FROM pg_index "
                        "WHERE indexrelid = to_regclass(:name)"
                    ),
                    {"name": _INDEX},
                )
                .scalar()
            )
            if valid is False:
                op.drop_index(_INDEX, table_name=_TABLE, postgresql_concurrently=True)
        op.create_index(
            _INDEX,
            _TABLE,
            ["job_id", "model"],
            postgresql_where=sa.text(_CALLS),
            postgresql_concurrently=True,
            if_not_exists=True,
        )
    op.execute(f"DROP TRIGGER IF EXISTS {_TRIGGER} ON {_TABLE}")  # bounded: DDL
    families = _FAMILIES.replace("'", "''")
    op.execute(  # bounded: DDL, defines the shared trigger's batch query
        f"CREATE TRIGGER {_TRIGGER} AFTER INSERT ON {_TABLE} "
        "REFERENCING NEW TABLE AS new_score_rows FOR EACH STATEMENT "
        f"EXECUTE FUNCTION queue_score_refresh('{families}', '', 'true', 'true')"
    )


def downgrade() -> None:
    """Remove the score trigger and index in the migration transaction."""
    op.execute(f"DROP TRIGGER IF EXISTS {_TRIGGER} ON {_TABLE}")  # bounded: DDL
    op.drop_index(_INDEX, table_name=_TABLE, if_exists=True)
