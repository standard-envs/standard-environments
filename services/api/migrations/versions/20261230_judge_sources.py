"""Store judge sources and mark the inputs that change them (STA-1920)."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "d9e6c82bc701"
down_revision = "1034d4a7c8b2"
branch_labels = None
depends_on = None

_AT_COMMIT = "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW"
_MODEL_COLUMNS = (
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
_CARD_VIEWERS = """
    WHERE user_id IN (SELECT user_id FROM user_plugin_picks WHERE agent = released)
    OR (
        user_id IN (SELECT user_id FROM users WHERE role IN ('admin', 'dev'))
        AND (
            EXISTS (SELECT 1 FROM plugin_settings WHERE agent = released)
            OR EXISTS (SELECT 1 FROM plugin_role_settings WHERE agent = released)
        )
    )
    OR user_id IN (SELECT user_id FROM agent_pick_cards WHERE harness = released)
    OR dirty_version IS NOT NULL
    OR cards_version IS NOT NULL
"""
# The first release can change a judge's listing state before its credential
# has stored any models. Public, gateway and endpoint lists need no release.
_JUDGE_VIEWERS = """
    OR user_id IN (SELECT user_id FROM user_credentials WHERE revoked_at IS NULL)
"""
_SHARED_MARK = """
    -- Locked in one order, so two deployment-wide marks never deadlock.
    UPDATE agent_verdict_viewers SET dirty_version = gen_random_uuid()
    WHERE user_id IN (
        SELECT user_id FROM agent_verdict_viewers ORDER BY user_id FOR UPDATE
    );
    PERFORM pg_notify('ge_worker_queues', 'queue:agent-verdicts');
    RETURN NULL;
END;
$$"""
# ADR-0054 registers (1920, 1) for deciding whether a catalog change needs a mark.
_CATALOG_WATCH = """DECLARE
    watched text[];
    address text;
    is_gateway boolean := TG_TABLE_NAME = 'gateway_platform_catalogs';
    matches boolean;
BEGIN
    IF TG_TABLE_NAME = 'platform_catalogs' OR is_gateway THEN
        PERFORM pg_advisory_xact_lock(1920, 1);
        SELECT CASE WHEN is_gateway THEN gateway_provider_ids
                    ELSE platform_provider_ids END,
               gateway_address INTO watched, address
        FROM agent_verdict_inputs WHERE scope = 'deployment';
        IF watched IS NOT NULL THEN
            IF is_gateway THEN
                matches := (OLD.gateway_id = address AND OLD.provider_id = ANY(watched))
                    OR (NEW.gateway_id = address AND NEW.provider_id = ANY(watched));
            ELSE
                matches := OLD.provider_id = ANY(watched)
                    OR NEW.provider_id = ANY(watched);
            END IF;
            IF matches IS NOT TRUE THEN
                RETURN NULL;
            END IF;
        END IF;
    END IF;"""


def _changed(columns: tuple[str, ...]) -> str:
    """Compare OLD and NEW values with SQL null semantics."""
    old, new = (
        ", ".join(f"{side}.{column}" for column in columns) for side in ("OLD", "NEW")
    )
    return f"ROW({old}) IS DISTINCT FROM ROW({new})"


def _model_mark(*, judges: bool) -> None:
    """Watch judge certification in addition to the roster's previous inputs."""
    columns = (*_MODEL_COLUMNS, "judge_certified_at") if judges else _MODEL_COLUMNS
    # bounded: drops and creates one trigger without reading or writing table rows.
    op.execute("DROP TRIGGER agent_verdict_endpoint_models_update ON endpoint_models")
    # bounded: creates one trigger without executing its function.
    op.execute(
        "CREATE CONSTRAINT TRIGGER agent_verdict_endpoint_models_update "
        f"AFTER UPDATE OF {', '.join(columns)} ON endpoint_models "
        f"{_AT_COMMIT} WHEN ({_changed(columns)}) "
        "EXECUTE FUNCTION agent_verdict_model_changed()"
    )


def _catalog_marks(*, judges: bool) -> None:
    """Classify catalog marks against the deployment watch, or restore the old mark."""
    # bounded: replaces a function without executing its body.
    op.execute(
        "CREATE OR REPLACE FUNCTION agent_verdict_shared_changed() RETURNS trigger\n"
        "LANGUAGE plpgsql AS $$\n"
        + (_CATALOG_WATCH if judges else "BEGIN")
        + _SHARED_MARK
    )
    catalogs: list[tuple[str, tuple[str, ...]]] = [
        ("platform_catalogs", ("endpoint", "models"))
    ]
    if judges:
        catalogs = [
            ("platform_catalogs", ("provider_id", "endpoint", "models")),
            ("gateway_platform_catalogs", ("gateway_id", "provider_id", "models")),
        ]
    for table, columns in catalogs:
        for event in ("INSERT", "DELETE", "UPDATE"):
            name = f"agent_verdict_{table}_{event.lower()}"
            if table == "platform_catalogs":
                # bounded: drops one existing constraint trigger.
                op.execute(f"DROP TRIGGER {name} ON {table}")
            conditions = []
            if not judges:
                record = "OLD" if event == "DELETE" else "NEW"
                conditions.append(f"{record}.provider_id = 'openrouter'")
            trigger_event = event
            if event == "UPDATE":
                trigger_event = f"UPDATE OF {', '.join(columns)}"
                conditions.append(_changed(columns))
            when = f"WHEN ({' AND '.join(conditions)}) " if conditions else ""
            # bounded: creates one trigger without executing its function.
            op.execute(
                f"CREATE CONSTRAINT TRIGGER {name} AFTER {trigger_event} ON "
                f"{table} {_AT_COMMIT} {when}"
                "EXECUTE FUNCTION agent_verdict_shared_changed()"
            )
    if not judges:
        for event in ("insert", "delete", "update"):
            # bounded: drops one constraint trigger.
            op.execute(
                f"DROP TRIGGER agent_verdict_gateway_platform_catalogs_{event} "
                "ON gateway_platform_catalogs"
            )


def _release_mark(*, judges: bool) -> None:
    """Match the audience and release inputs read by the enabled projections."""
    columns: tuple[str, ...] = ("published_at", "withdrawn_at")
    if judges:
        columns += ("first_seen_at",)
    viewers = _CARD_VIEWERS + _JUDGE_VIEWERS if judges else _CARD_VIEWERS
    # bounded: replace the existing trigger function without executing its body.
    op.execute(f"""
CREATE OR REPLACE FUNCTION agent_card_release_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    released text;
BEGIN
    IF TG_OP = 'DELETE' THEN
        released := OLD.harness;
    ELSE
        released := NEW.harness;
    END IF;
    IF current_setting('ge.card_release', true) = released THEN
        RETURN NULL;
    END IF;
    PERFORM set_config('ge.card_release', released, true);
    PERFORM user_id FROM agent_verdict_viewers ORDER BY user_id FOR UPDATE;
    UPDATE agent_verdict_viewers SET cards_version = gen_random_uuid()
    {viewers};
    PERFORM pg_notify('ge_worker_queues', 'queue:agent-verdicts');
    RETURN NULL;
END;
$$
""")
    # bounded: replaces one trigger with the release ordering inputs.
    op.execute("DROP TRIGGER agent_card_harness_releases_update ON harness_releases")
    # bounded: creates one trigger without executing its function.
    op.execute(
        "CREATE CONSTRAINT TRIGGER agent_card_harness_releases_update "
        f"AFTER UPDATE ON harness_releases {_AT_COMMIT} WHEN ({_changed(columns)}) "
        "EXECUTE FUNCTION agent_card_release_changed()"
    )


def upgrade() -> None:
    """Create the projections and extend the existing commit-time marks."""
    op.add_column(
        "agent_verdict_inputs", sa.Column("platform_provider_ids", sa.ARRAY(sa.Text()))
    )
    op.add_column(
        "agent_verdict_inputs", sa.Column("gateway_provider_ids", sa.ARRAY(sa.Text()))
    )
    op.add_column("agent_verdict_inputs", sa.Column("gateway_address", sa.Text()))
    op.create_table(
        "judge_shared_models",
        sa.Column("provider_id", sa.Text(), primary_key=True),
        sa.Column("models", JSONB(), nullable=False),
    )
    op.create_table(
        "judge_sources",
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("credential_key", sa.Text(), primary_key=True),
        sa.Column("source_id", sa.Text(), primary_key=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column(
            "shared_provider_id",
            sa.Text(),
            sa.ForeignKey("judge_shared_models.provider_id"),
        ),
        sa.Column("source", JSONB(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    _model_mark(judges=True)
    _catalog_marks(judges=True)
    _release_mark(judges=True)


def downgrade() -> None:
    """Restore the roster and card marks, then drop the projections."""
    _release_mark(judges=False)
    _catalog_marks(judges=False)
    _model_mark(judges=False)
    op.drop_table("judge_sources")
    op.drop_table("judge_shared_models")
    op.drop_column("agent_verdict_inputs", "gateway_address")
    op.drop_column("agent_verdict_inputs", "gateway_provider_ids")
    op.drop_column("agent_verdict_inputs", "platform_provider_ids")
