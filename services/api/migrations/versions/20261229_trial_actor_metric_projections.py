"""Keep each seat's and step's metrics, and mark their boards when they or a seat's
gateway calls change (STA-1839). Revision ID: 8b41e6d0c72f."""

from __future__ import annotations

from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "8b41e6d0c72f"
down_revision = "e7c153e1bd42"
branch_labels = None
depends_on = None

_HERE = Path(__file__)
_SEATS = run_path(str(_HERE.with_name("20261229_trial_team_member_triggers.py")))
_CALLS = run_path(str(_HERE.with_name("20261212_gateway_call_ttft.py")))

_TABLE = "trial_actor_metric_projections"
_FLOATS = ("cost_usd", "estimated_cost_usd", "wall_seconds", "agent_seconds", "score")
_COUNTS = (
    "priced_calls",
    "total_calls",
    "turns",
    "llm_calls",
    "truncated_turns",
    "tool_calls",
    "tool_errors",
    "skill_calls",
    "mcp_calls",
)
_TOKENS = (
    "n_input_tokens",
    "n_cache_tokens",
    "n_cache_write_tokens",
    "n_output_tokens",
    "n_reasoning_tokens",
)
#: The first-token columns are left out: the score drain writes them while it marks the
#: same boards, so watching them would queue every drain a second time.
SCORE_COLUMNS = ", ".join(
    (
        "trial_id",
        "phase",
        "actor",
        "kind",
        "source_revision",
        "extractor_version",
        "scrub_fingerprint",
        "status",
        "cost_source",
        *_FLOATS,
        *_COUNTS,
        *_TOKENS,
        "document",
    )
)
#: The families of a team seat's calls: the gateway names a role by its route id.
SEAT_FAMILIES = f"""
 WITH routed AS MATERIALIZED (
  SELECT DISTINCT r.run_id AS job_id
  FROM (SELECT DISTINCT job_id, model FROM {{rows}} WHERE {_CALLS["_CALLS"]}) c
  JOIN plugin_run_gateway_routes r
    ON r.route_id = CASE WHEN pg_input_is_valid(c.job_id, 'uuid')
                         THEN CAST(c.job_id AS uuid) END
   AND CAST(r.route_id AS text) = c.job_id
   AND c.model IN (r.model, r.deployment_alias)
   AND starts_with(r.role, 'seat/')
 )
 SELECT t.org, t.name, c.job_id FROM routed c
 JOIN job_submissions j ON j.job_id = c.job_id
 JOIN tasks t ON t.task_id = j.task_id
 UNION
 SELECT t.org, t.name, c.job_id FROM routed c
 JOIN trials r ON r.job_id = c.job_id
 JOIN tasks t ON t.task_id = r.task_id
"""
#: As for a job's own calls, expiry and deletion wait for the next rebuild (ADR-0035).
_CALL_TRIGGERS = tuple(
    (name, *own[1:])
    for name, own in zip(
        ("score_refresh_seat_call_insert", "score_refresh_seat_call_update"),
        _CALLS["_TRIGGERS"],
        strict=True,
    )
)


def upgrade() -> None:
    """Create the empty table, its queue triggers and the seat routes' own."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.create_table(
        _TABLE,
        sa.Column(
            "trial_id",
            sa.Uuid(),
            sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("phase", sa.Text(), primary_key=True),
        sa.Column("actor", sa.Text(), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("source_revision", sa.Text(), nullable=False),
        sa.Column("extractor_version", sa.Integer(), nullable=False),
        sa.Column("scrub_fingerprint", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("cost_source", sa.Text()),
        *(sa.Column(name, sa.Float()) for name in _FLOATS),
        sa.Column("ttft_p50_ms", sa.Float()),
        sa.Column("ttft_p90_ms", sa.Float()),
        sa.Column("ttft_source", sa.Text()),
        *(sa.Column(name, sa.Integer()) for name in _COUNTS),
        *(sa.Column(name, sa.BigInteger()) for name in _TOKENS),
        sa.Column("document", JSONB(), nullable=False),
        sa.CheckConstraint(
            "CASE kind WHEN 'seat' THEN phase = '' AND actor <> '' "
            "WHEN 'phase' THEN phase <> '' AND actor = '' "
            "WHEN 'step_seat' THEN phase <> '' AND actor <> '' ELSE false END",
            name="kind_names_its_key",
        ),
        sa.CheckConstraint(
            "status IN ('available', 'unavailable')", name="status_known"
        ),
    )
    for event, rows in _SEATS["_EVENTS"]:
        op.execute(  # bounded: DDL creating one score_refresh trigger
            _SEATS["_create"](_TABLE, event, rows, _SEATS["TRIAL_JOB"], SCORE_COLUMNS)
        )
    for trigger, event, transition, watched, rows in _CALL_TRIGGERS:
        families = SEAT_FAMILIES.format(rows=rows).replace("'", "''")
        op.execute(  # bounded: DDL defining a statement trigger's batch query
            f"CREATE TRIGGER {trigger} AFTER {event} ON gateway_call_records"
            f" REFERENCING {transition} FOR EACH STATEMENT"
            f" EXECUTE FUNCTION queue_score_refresh('{families}',"
            f" '{watched}', 'true', 'true')"
        )


def downgrade() -> None:
    """Remove the seat call triggers and the table, whose triggers go with it."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    for trigger, *_ in _CALL_TRIGGERS:
        op.execute(  # bounded: DDL dropping one statement trigger
            f"DROP TRIGGER {trigger} ON gateway_call_records"
        )
    op.drop_table(_TABLE)
