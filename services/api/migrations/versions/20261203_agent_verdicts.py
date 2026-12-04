"""Store deferred roster verdicts per viewer, marked by source triggers (STA-224).

Revision ID: df449a680077.
"""

from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "df449a680077"
down_revision: str | Sequence[str] | None = "a4c8e2f6b9d1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# A frozen copy of `services/agent_verdict_rows.py`, held equal to it by
# `test_the_migration_installs_the_triggers_this_module_states`.
AGENT_VERDICT_SUBJECT = "queue:agent-verdicts"
#: The credential columns a deferred verdict reads; a change re-marks the owner.
CREDENTIAL_COLUMNS = (
    "user_id",
    "provider",
    "kind",
    "label",
    "secret_ref",
    "is_default",
    "created_at",
    "last_used_at",
    "expires_at",
    "revoked_at",
)
#: `last_seen_at` stays out: a lapse is stored as a status write (`relay_lapses`), and
#: only a heartbeat reviving a lapsed relay marks. `probe_reason` ends a reprobe.
ENDPOINT_COLUMNS = (
    "user_id",
    "access",
    "label",
    "status",
    "revoked_at",
    "last_probe_at",
    "probe_reason",
)
#: The model columns `endpoint_catalog` reads.
MODEL_COLUMNS = (
    "endpoint_id",
    "model_id",
    "gateway_alias",
    "display_name",
    "context_length",
    "reasoning_efforts",
    "default_reasoning_effort",
    "supports_tools",
    "supports_vision",
    "supports_reasoning",
    "model_format",
    "quantization",
    "quantization_unrecognized",
    "declared_quantization",
    "disappeared_at",
)
#: `relay_slots.RELAY_LIVE` when this migration was written.
RELAY_LIVE = timedelta(minutes=3)
#: Tables whose rows name their owner in `user_id`.
OWNER_SOURCES = (
    ("user_credentials", CREDENTIAL_COLUMNS),
    ("model_endpoints", ENDPOINT_COLUMNS),
    ("users", ("role",)),
)
#: Deployment-wide rows: row filter, watched columns, events that re-mark every
#: viewer, and JSON keys a compared column drops; deferred reads keep only OpenRouter.
SHARED_SOURCES: tuple[
    tuple[
        str,
        tuple[str, str] | None,
        tuple[str, ...],
        tuple[str, ...],
        Mapping[str, tuple[str, ...]],
    ],
    ...,
] = (
    (
        "platform_catalogs",
        ("provider_id", "openrouter"),
        ("endpoint", "models"),
        ("INSERT", "DELETE", "UPDATE"),
        {},
    ),
    # A registry DELETE drops another image's row a day after its use; a rebuild of
    # unchanged harnesses or a repeated failure moves only these stamps and the digest.
    (
        "harness_registry_snapshots",
        None,
        ("snapshot", "error"),
        ("INSERT", "UPDATE"),
        {"snapshot": ("generated_at", "refresh_attempted_at", "digest")},
    ),
)
_NOTIFY = f"PERFORM pg_notify('ge_worker_queues', '{AGENT_VERDICT_SUBJECT}');"
#: Every mark runs at commit, so no marker lock outlives a write's network calls.
_AT_COMMIT = "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW"
_MARK = f"""CREATE FUNCTION agent_verdict_mark(owner text) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO agent_verdict_viewers (user_id, dirty_version)
        SELECT user_id, gen_random_uuid() FROM users WHERE user_id = owner
        ON CONFLICT (user_id) DO UPDATE SET dirty_version = EXCLUDED.dirty_version;
    {_NOTIFY}
END;
$$"""
_SHARED = f"""CREATE FUNCTION agent_verdict_shared_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    -- Locked in one order, so two deployment-wide marks never deadlock.
    UPDATE agent_verdict_viewers SET dirty_version = gen_random_uuid()
    WHERE user_id IN (
        SELECT user_id FROM agent_verdict_viewers ORDER BY user_id FOR UPDATE
    );
    {_NOTIFY}
    RETURN NULL;
END;
$$"""


def _owner_function(name: str, owner: Callable[[str], str], key: str) -> str:
    """A trigger function marking the owner *owner* finds from the row, and on an
    update that moves *key*, the new owner too."""
    return f"""CREATE FUNCTION {name}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        {owner("NEW")}
    ELSIF TG_OP = 'DELETE' THEN
        {owner("OLD")}
    ELSE
        {owner("OLD")}
        IF NEW.{key} IS DISTINCT FROM OLD.{key} THEN
            {owner("NEW")}
        END IF;
    END IF;
    RETURN NULL;
END;
$$"""


def _changed(
    columns: Sequence[str], dropped: Mapping[str, tuple[str, ...]] | None = None
) -> str:
    """Compare watched columns while preserving SQL null semantics; a JSON column
    in *dropped* is compared without its named keys."""

    removed = {
        column: f" - ARRAY[{', '.join(f"'{key}'" for key in keys)}]"
        for column, keys in (dropped or {}).items()
    }

    def side(record: str) -> str:
        """The watched values of *record*, `OLD` or `NEW`."""
        return ", ".join(
            f"{record}.{column}{removed.get(column, '')}" for column in columns
        )

    return f"ROW({side('OLD')}) IS DISTINCT FROM ROW({side('NEW')})"


def _triggers(table: str, function: str, columns: Sequence[str]) -> tuple[str, ...]:
    """Insert and delete always fire; an update fires when a watched column moved."""
    return (
        f"CREATE CONSTRAINT TRIGGER agent_verdict_{table}_insert_delete "
        f"AFTER INSERT OR DELETE ON {table} "
        f"{_AT_COMMIT} EXECUTE FUNCTION {function}()",
        f"CREATE CONSTRAINT TRIGGER agent_verdict_{table}_update "
        f"AFTER UPDATE OF {', '.join(columns)} ON {table} "
        f"{_AT_COMMIT} WHEN ({_changed(columns)}) EXECUTE FUNCTION {function}()",
    )


def _shared_triggers(
    table: str,
    row: tuple[str, str] | None,
    columns: Sequence[str],
    events: Sequence[str],
    dropped: Mapping[str, tuple[str, ...]],
) -> tuple[str, ...]:
    """One trigger per event on a deployment-wide table, limited to its *row*."""
    statements = []
    for event in events:
        record = "OLD" if event == "DELETE" else "NEW"
        conditions = [f"{record}.{row[0]} = '{row[1]}'"] if row else []
        of = ""
        if event == "UPDATE":
            of = f" OF {', '.join(columns)}"
            conditions.append(_changed(columns, dropped))
        when = f"WHEN ({' AND '.join(conditions)}) " if conditions else ""
        statements.append(
            f"CREATE CONSTRAINT TRIGGER agent_verdict_{table}_{event.lower()} "
            f"AFTER {event}{of} ON {table} {_AT_COMMIT} {when}"
            "EXECUTE FUNCTION agent_verdict_shared_changed()"
        )
    return tuple(statements)


def _revival_trigger(lapse: timedelta) -> str:
    """A heartbeat landing over *lapse* after the last revives a relay reads counted
    as lapsed, which `relay_lapses` may not have stored as a status yet."""
    return (
        "CREATE CONSTRAINT TRIGGER agent_verdict_model_endpoints_revival "
        f"AFTER UPDATE OF last_seen_at ON model_endpoints {_AT_COMMIT} WHEN "
        "(NEW.last_seen_at > COALESCE(OLD.last_seen_at, '-infinity') "
        f"+ interval '{int(lapse.total_seconds())} seconds') "
        "EXECUTE FUNCTION agent_verdict_owner_changed()"
    )


def verdict_trigger_sql() -> tuple[str, ...]:
    """Every statement that installs the marking functions and source triggers."""
    endpoint_owner = (
        "PERFORM agent_verdict_mark(user_id) FROM model_endpoints "
        "WHERE endpoint_id = {}.endpoint_id;"
    )
    return (
        _MARK,
        _SHARED,
        _owner_function(
            "agent_verdict_owner_changed",
            lambda record: f"PERFORM agent_verdict_mark({record}.user_id);",
            "user_id",
        ),
        _owner_function(
            "agent_verdict_model_changed", endpoint_owner.format, "endpoint_id"
        ),
        *(
            statement
            for table, columns in OWNER_SOURCES
            for statement in _triggers(table, "agent_verdict_owner_changed", columns)
        ),
        _revival_trigger(RELAY_LIVE),
        *_triggers("endpoint_models", "agent_verdict_model_changed", MODEL_COLUMNS),
        *(
            statement
            for table, row, columns, events, dropped in SHARED_SOURCES
            for statement in _shared_triggers(table, row, columns, events, dropped)
        ),
    )


#: Every account starts marked; the worker's first pass builds its rows.
SEED = (
    "INSERT INTO agent_verdict_viewers (user_id, dirty_version) "
    "SELECT user_id, gen_random_uuid() FROM users"
)


def upgrade() -> None:
    """Create the verdict, marker and input tables, their triggers, and the seed."""
    op.create_table(
        "agent_verdicts",
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("context", sa.Text(), primary_key=True),
        sa.Column("harness", sa.Text(), primary_key=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("verdict", JSONB(), nullable=False),
        sa.Column(
            "reprobe_due", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "context IN ('trial', 'plugin')",
            name=op.f("ck_agent_verdicts_context_known"),
        ),
    )
    op.create_table(
        "agent_verdict_viewers",
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("dirty_version", sa.Uuid()),
        sa.Column("next_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_agent_verdict_viewers_dirty",
        "agent_verdict_viewers",
        ["user_id"],
        postgresql_where=sa.text("dirty_version IS NOT NULL"),
    )
    op.create_index(
        "ix_agent_verdict_viewers_next_at",
        "agent_verdict_viewers",
        ["next_at"],
        postgresql_where=sa.text("next_at IS NOT NULL"),
    )
    op.create_table(
        "agent_verdict_inputs",
        sa.Column("scope", sa.Text(), primary_key=True),
        sa.Column("fingerprint", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "scope = 'deployment'", name=op.f("ck_agent_verdict_inputs_one_row")
        ),
    )
    for statement in verdict_trigger_sql():
        op.execute(statement)
    op.execute(SEED)


def downgrade() -> None:
    """Drop the source triggers, their functions and the three tables."""
    triggers = [
        *(
            (f"agent_verdict_{table}_{event}", table)
            for table, _ in (*OWNER_SOURCES, ("endpoint_models", MODEL_COLUMNS))
            for event in ("insert_delete", "update")
        ),
        ("agent_verdict_model_endpoints_revival", "model_endpoints"),
        *(
            (f"agent_verdict_{table}_{event.lower()}", table)
            for table, _, _, events, _ in SHARED_SOURCES
            for event in events
        ),
    ]
    for name, table in triggers:
        op.execute(f"DROP TRIGGER {name} ON {table}")
    for function in (
        "agent_verdict_model_changed()",
        "agent_verdict_owner_changed()",
        "agent_verdict_shared_changed()",
        "agent_verdict_mark(text)",
    ):
        op.execute(f"DROP FUNCTION {function}")
    op.drop_table("agent_verdict_inputs")
    op.drop_index(
        "ix_agent_verdict_viewers_next_at", table_name="agent_verdict_viewers"
    )
    op.drop_index("ix_agent_verdict_viewers_dirty", table_name="agent_verdict_viewers")
    op.drop_table("agent_verdict_viewers")
    op.drop_table("agent_verdicts")
