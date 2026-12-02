"""Publish safe endpoint displays on events without replicating relay heartbeats."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "81f3b7c92d64"
down_revision = "e8c1a4d73b20"
branch_labels = None
depends_on = None

# Endpoint UUIDs are immutable. The trigger watches these display inputs.
# Review, shown invalid: a heartbeat-only UPDATE skips this mirror with or without
# a proxy. Including last_seen_at would write a display row on every beat.
# Every subscribed Zero client would receive each of those writes.
# Zero captures last-seen when liveness changes; REST reads the source timestamp.
_ENDPOINT_FIELDS = (
    "user_id",
    "created_at",
    "revoked_at",
    "label",
    "access",
    "server_kind",
    "public_url",
    "upstream_key_secret_ref",
    "anthropic_dialect",
    "last_probe_at",
    "probe_reason",
)
# The serializer derives sampling, reasoning, quantization and Studio facts.
_MODEL_FIELDS = (
    "endpoint_id",
    "model_id",
    "display_name",
    "gateway_alias",
    "supports_tools",
    "supports_vision",
    "supports_reasoning",
    "reasoning_efforts",
    "default_reasoning_effort",
    "reasoning_style",
    "reasoning_always_on",
    "context_length",
    "requested_load_options",
    "loaded",
    "model_format",
    "quantization",
    "quantization_unrecognized",
    "declared_quantization",
    "sampling_temperature",
    "sampling_top_p",
    "sampling_top_k",
    "sampling_reasoning",
    "training_context_length",
    "parameter_count",
    "size_bytes",
    "parallel_slots",
    "speculative_decoding",
    "load_cache_type_kv",
    "load_speculative_type",
    "load_gpu_memory_mode",
    "load_llama_extra_args",
    "server_build",
    "judge_certified_at",
    "judge_certification_reason",
    "seen_at",
    "disappeared_at",
)


def _changed(fields: tuple[str, ...]) -> str:
    """Compare stored serializer inputs while preserving SQL null semantics."""
    old = ", ".join(f"OLD.{field}" for field in fields)
    new = ", ".join(f"NEW.{field}" for field in fields)
    return f"ROW({old}) IS DISTINCT FROM ROW({new})"


def upgrade() -> None:
    """Mirror authority transitions and queue safe payload rebuilds after commit."""
    op.create_table(
        "vault_endpoint_rows",
        sa.Column(
            "endpoint_id",
            sa.Uuid(),
            sa.ForeignKey("model_endpoints.endpoint_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True)),
        sa.Column("display", JSONB()),
        sa.Column("dirty_version", sa.Uuid()),
    )
    op.create_index(
        "ix_vault_endpoint_rows_user_id", "vault_endpoint_rows", ["user_id"]
    )
    op.create_index(
        "ix_vault_endpoint_rows_dirty",
        "vault_endpoint_rows",
        ["endpoint_id"],
        postgresql_where=sa.text("dirty_version IS NOT NULL"),
    )
    op.execute(f"""
        CREATE FUNCTION vault_endpoint_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE dirty boolean;
        BEGIN
            IF NEW.revoked_at IS NOT NULL THEN
                DELETE FROM vault_endpoint_rows WHERE endpoint_id = NEW.endpoint_id;
                RETURN NEW;
            END IF;
            IF TG_OP = 'INSERT' THEN
                dirty := true;
            ELSE
                dirty := {_changed(_ENDPOINT_FIELDS)};
            END IF;
            INSERT INTO vault_endpoint_rows AS target
                (endpoint_id, user_id, created_at, revoked_at, status,
                 last_seen_at, dirty_version)
            VALUES (NEW.endpoint_id, NEW.user_id, NEW.created_at, NEW.revoked_at,
                NEW.status::text,
                CASE WHEN NEW.access = 'relay' AND NEW.status = 'connected'
                    THEN NULL ELSE NEW.last_seen_at END,
                gen_random_uuid())
            ON CONFLICT (endpoint_id) DO UPDATE SET
                user_id = EXCLUDED.user_id, created_at = EXCLUDED.created_at,
                revoked_at = EXCLUDED.revoked_at, status = EXCLUDED.status,
                last_seen_at = EXCLUDED.last_seen_at,
                display = CASE WHEN target.user_id IS DISTINCT FROM EXCLUDED.user_id
                    THEN NULL ELSE target.display END,
                dirty_version = CASE WHEN dirty THEN EXCLUDED.dirty_version
                    ELSE target.dirty_version END;
            IF dirty THEN
                PERFORM pg_notify('ge_worker_queues', 'queue:vault-endpoint-rows');
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER vault_endpoint_insert AFTER INSERT ON model_endpoints
            FOR EACH ROW EXECUTE FUNCTION vault_endpoint_changed();
        CREATE TRIGGER vault_endpoint_update
            AFTER UPDATE OF {", ".join((*_ENDPOINT_FIELDS, "status"))}
            ON model_endpoints
            FOR EACH ROW WHEN ({_changed((*_ENDPOINT_FIELDS, "status"))})
            EXECUTE FUNCTION vault_endpoint_changed();

        CREATE FUNCTION vault_endpoint_child_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                UPDATE vault_endpoint_rows SET dirty_version = gen_random_uuid()
                    WHERE endpoint_id = NEW.endpoint_id;
            ELSIF TG_OP = 'DELETE' THEN
                UPDATE vault_endpoint_rows SET dirty_version = gen_random_uuid()
                    WHERE endpoint_id = OLD.endpoint_id;
            ELSE
                UPDATE vault_endpoint_rows SET dirty_version = gen_random_uuid()
                    WHERE endpoint_id IN (OLD.endpoint_id, NEW.endpoint_id);
            END IF;
            PERFORM pg_notify('ge_worker_queues', 'queue:vault-endpoint-rows');
            RETURN NULL;
        END;
        $$;
        CREATE TRIGGER vault_endpoint_model_insert_delete
            AFTER INSERT OR DELETE ON endpoint_models
            FOR EACH ROW EXECUTE FUNCTION vault_endpoint_child_changed();
        CREATE TRIGGER vault_endpoint_model_update
            AFTER UPDATE OF {", ".join(_MODEL_FIELDS)} ON endpoint_models
            FOR EACH ROW WHEN ({_changed(_MODEL_FIELDS)})
            EXECUTE FUNCTION vault_endpoint_child_changed();
        CREATE TRIGGER vault_endpoint_slot_insert_delete
            AFTER INSERT OR DELETE ON relay_slots
            FOR EACH ROW EXECUTE FUNCTION vault_endpoint_child_changed();
        CREATE TRIGGER vault_endpoint_slot_update
            AFTER UPDATE OF endpoint_id, port ON relay_slots
            FOR EACH ROW WHEN ({_changed(("endpoint_id", "port"))})
            EXECUTE FUNCTION vault_endpoint_child_changed();
    """)
    # Stubs keep a complete replica pending until startup builds the display.
    op.execute("""
        INSERT INTO vault_endpoint_rows
            (endpoint_id, user_id, created_at, revoked_at, status,
             last_seen_at, dirty_version)
        SELECT endpoint_id, user_id, created_at, revoked_at, status::text,
            CASE WHEN access = 'relay' AND status = 'connected' THEN NULL
                ELSE last_seen_at END,
            gen_random_uuid()
        FROM model_endpoints
        WHERE revoked_at IS NULL
    """)


def downgrade() -> None:
    """Remove private rebuild markers, display rows and their source triggers."""
    for table, names in (
        (
            "relay_slots",
            ("vault_endpoint_slot_update", "vault_endpoint_slot_insert_delete"),
        ),
        (
            "endpoint_models",
            ("vault_endpoint_model_update", "vault_endpoint_model_insert_delete"),
        ),
        ("model_endpoints", ("vault_endpoint_update", "vault_endpoint_insert")),
    ):
        for name in names:
            op.execute(f"DROP TRIGGER {name} ON {table}")
    op.execute("DROP FUNCTION vault_endpoint_child_changed()")
    op.execute("DROP FUNCTION vault_endpoint_changed()")
    op.drop_index("ix_vault_endpoint_rows_dirty", table_name="vault_endpoint_rows")
    op.drop_index("ix_vault_endpoint_rows_user_id", table_name="vault_endpoint_rows")
    op.drop_table("vault_endpoint_rows")
