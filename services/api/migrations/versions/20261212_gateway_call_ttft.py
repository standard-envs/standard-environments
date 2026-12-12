"""Index routed calls and queue TTFT refreshes on inserts and backfills (STA-121)."""

import sqlalchemy as sa
from alembic import op

revision = "a512af7012c9"
down_revision = "db2b2611e2a0"
branch_labels = None
depends_on = None

_TABLE = "gateway_call_records"
_INDEX = "ix_gateway_call_records_ttft"
_WATCHED = (
    "object_name, job_id, model, key_kind, status, started_at, "
    "first_token_at, session, trial_id"
)
_UPDATED_ROWS = f"""(
 (SELECT {_WATCHED} FROM old_score_rows EXCEPT SELECT {_WATCHED} FROM new_score_rows)
 UNION ALL
 (SELECT {_WATCHED} FROM new_score_rows EXCEPT SELECT {_WATCHED} FROM old_score_rows)
) AS updated_calls"""
# ADR-0035 applies expiry and owner deletion at the next covering rebuild.
# These events deliver new and corrected evidence to the score drain.
_TRIGGERS = (
    (
        "score_refresh_gateway_call_insert", "INSERT", "NEW TABLE AS new_score_rows",
        "", "changed",
    ),
    (
        "score_refresh_gateway_call_update",
        "UPDATE",
        "OLD TABLE AS old_score_rows NEW TABLE AS new_score_rows",
        _WATCHED,
        _UPDATED_ROWS,
    ),
)
# A session anchor without a delay can confirm or contradict a timed call's owner.
# Code rules 12 and 14 leave eligible evidence uncapped.
_CALLS = (
    "key_kind = 'job' AND status = 'success' AND started_at IS NOT NULL "
    "AND (first_token_at >= started_at OR session <> '')"
)

_FAMILIES = f"""
 WITH routed AS MATERIALIZED (
  SELECT DISTINCT r.job_id
  FROM (SELECT DISTINCT job_id, model FROM {{rows}} WHERE {_CALLS}) c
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
    """Build the partial index concurrently and queue new or changed TTFT evidence."""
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
    for trigger, event, transition, watched, rows in _TRIGGERS:
        families = _FAMILIES.format(rows=rows).replace("'", "''")
        op.execute(f"DROP TRIGGER IF EXISTS {trigger} ON {_TABLE}")  # bounded: DDL
        op.execute(  # bounded: DDL defining a statement trigger's batch query
            f"CREATE TRIGGER {trigger} AFTER {event} ON {_TABLE} "
            f"REFERENCING {transition} FOR EACH STATEMENT "
            f"EXECUTE FUNCTION queue_score_refresh('{families}', "
            f"'{watched}', 'true', 'true')"
        )


def downgrade() -> None:
    """Remove the score triggers and index in the migration transaction."""
    for trigger, *_ in _TRIGGERS:
        op.execute(f"DROP TRIGGER IF EXISTS {trigger} ON {_TABLE}")  # bounded: DDL
    op.drop_index(_INDEX, table_name=_TABLE, if_exists=True)
