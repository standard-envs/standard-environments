"""144: self-hosted model endpoints, relay slots, and their judge route shape.

A user's own model server (LM Studio, Ollama, vLLM, LiteLLM) is an endpoint
record reached through a platform relay port or a public HTTPS URL, and every
harness reaches it through the platform LiteLLM gateway under a slash-free
alias. `credential_provider` gains `self_hosted` so the provider table and
catalogs can name it; no vault row ever carries it (ticket 144, ADR-0006).

Revision ID: 144a1b2c3d4e
Revises: 161b1a2b3c4d
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "144a1b2c3d4e"
down_revision: str | None = "161b1a2b3c4d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ROUTED_OPENROUTER = (
    "(name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openrouter/[a-z0-9][a-z0-9._-]{0,48}/[a-z0-9][a-z0-9._:-]{0,48}$' "
    "AND value NOT LIKE '%sk-%')"
)
_ROUTED_SELF_HOSTED = (
    "(name = 'REWARDKIT_JUDGE' AND value ~ "
    "'^openai/sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$' "
    "AND value NOT LIKE '%sk-%')"
)
_CHECK_CLAUSES = (
    "(name = 'AGY_MODEL_EFFORT' AND value IN ('high', 'low', 'medium'))",
    "(name = 'CODEX_MODEL_EFFORT' AND value IN "
    "('high', 'low', 'max', 'medium', 'ultra', 'xhigh'))",
    "(name = 'REWARDKIT_JUDGE' AND value IN ('agy', 'claude-code', 'codex'))",
    "(name = 'REWARDKIT_MODEL' AND value IN "
    "('claude-opus-4-6', 'claude-opus-4-6-thinking', 'claude-sonnet-4-6', "
    "'gemini-3.1-pro-high', 'gemini-3.1-pro-low', 'gemini-3.5-flash-high', "
    "'gemini-3.5-flash-low', 'gemini-3.5-flash-medium', "
    "'gemini-3.6-flash-high', 'gemini-3.6-flash-low', "
    "'gemini-3.6-flash-medium', 'gemini-3.7-flash-high', "
    "'gemini-3.7-flash-low', 'gemini-3.7-flash-medium', "
    "'gpt-oss-120b-medium', 'opus', 'sonnet'))",
    _ROUTED_OPENROUTER,
    "(name = 'REWARDKIT_MODEL' AND value ~ "
    "'^[a-z0-9][a-z0-9.-]{0,48}$' AND value NOT LIKE '%sk-%')",
)
_CHECK_BEFORE = " OR ".join(_CHECK_CLAUSES)
_CHECK_AFTER = " OR ".join(
    (*_CHECK_CLAUSES[:5], _ROUTED_SELF_HOSTED, _CHECK_CLAUSES[5])
)

_ENDPOINT_ACCESS = postgresql.ENUM(
    "relay", "public_url", name="endpoint_access", create_type=False
)
_SERVER_KIND = postgresql.ENUM(
    "lmstudio",
    "ollama",
    "vllm",
    "litellm",
    "openai_compatible",
    name="server_kind",
    create_type=False,
)
_ENDPOINT_STATUS = postgresql.ENUM(
    "pending",
    "connected",
    "disconnected",
    "revoked",
    name="endpoint_status",
    create_type=False,
)


def _replace_check(expression: str) -> None:
    op.drop_constraint(op.f("ck_job_env_exact_selector"), "job_env", type_="check")
    op.create_check_constraint(op.f("ck_job_env_exact_selector"), "job_env", expression)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            "ALTER TYPE credential_provider ADD VALUE IF NOT EXISTS 'self_hosted'"
        )
    bind = op.get_bind()
    for enum in (_ENDPOINT_ACCESS, _SERVER_KIND, _ENDPOINT_STATUS):
        enum.create(bind, checkfirst=True)

    op.create_table(
        "model_endpoints",
        sa.Column("endpoint_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("access", _ENDPOINT_ACCESS, nullable=False),
        sa.Column("server_kind", _SERVER_KIND, nullable=True),
        sa.Column("public_url", sa.Text(), nullable=True),
        sa.Column("connector_secret_ref", sa.Text(), nullable=True),
        sa.Column("upstream_key_secret_ref", sa.Text(), nullable=True),
        sa.Column(
            "anthropic_dialect",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column("status", _ENDPOINT_STATUS, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("relay_run_id", sa.Text(), nullable=True),
        sa.Column("last_probe_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "length(label) > 0", name=op.f("ck_model_endpoints_label_not_empty")
        ),
        sa.CheckConstraint(
            "(access = 'relay' AND public_url IS NULL "
            "AND (connector_secret_ref IS NOT NULL OR revoked_at IS NOT NULL)) OR "
            "(access = 'public_url' AND public_url IS NOT NULL "
            "AND connector_secret_ref IS NULL)",
            name=op.f("ck_model_endpoints_access_shape"),
        ),
        sa.CheckConstraint(
            "public_url IS NULL OR public_url LIKE 'https://%'",
            name=op.f("ck_model_endpoints_public_url_https"),
        ),
        sa.CheckConstraint(
            "(status = 'revoked') = (revoked_at IS NOT NULL)",
            name=op.f("ck_model_endpoints_revoked_shape"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.user_id"],
            name=op.f("fk_model_endpoints_user_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("endpoint_id", name=op.f("pk_model_endpoints")),
        sa.UniqueConstraint(
            "connector_secret_ref",
            name=op.f("uq_model_endpoints_connector_secret_ref"),
        ),
        sa.UniqueConstraint(
            "upstream_key_secret_ref",
            name=op.f("uq_model_endpoints_upstream_key_secret_ref"),
        ),
    )
    op.create_index(
        op.f("ix_model_endpoints_user_id"), "model_endpoints", ["user_id"]
    )
    op.create_index(
        "ix_model_endpoints_live",
        "model_endpoints",
        ["user_id"],
        postgresql_where=sa.text("revoked_at IS NULL"),
    )

    op.create_table(
        "relay_slots",
        sa.Column("port", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("endpoint_id", sa.Uuid(), nullable=True),
        sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "port BETWEEN 1025 AND 65535", name=op.f("ck_relay_slots_port_bounded")
        ),
        sa.CheckConstraint(
            "(endpoint_id IS NULL) = (assigned_at IS NULL)",
            name=op.f("ck_relay_slots_assigned_shape"),
        ),
        sa.ForeignKeyConstraint(
            ["endpoint_id"],
            ["model_endpoints.endpoint_id"],
            name=op.f("fk_relay_slots_endpoint_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("port", name=op.f("pk_relay_slots")),
    )
    op.create_index(
        "uq_relay_slots_live_endpoint",
        "relay_slots",
        ["endpoint_id"],
        unique=True,
        postgresql_where=sa.text("endpoint_id IS NOT NULL"),
    )

    op.create_table(
        "endpoint_models",
        sa.Column("endpoint_id", sa.Uuid(), nullable=False),
        sa.Column("model_id", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("gateway_alias", sa.Text(), nullable=False),
        sa.Column("supports_tools", sa.Boolean(), nullable=True),
        sa.Column("supports_vision", sa.Boolean(), nullable=True),
        sa.Column("supports_reasoning", sa.Boolean(), nullable=True),
        sa.Column("context_length", sa.Integer(), nullable=True),
        sa.Column("loaded", sa.Boolean(), nullable=True),
        sa.Column("judge_certified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("judge_certification_reason", sa.Text(), nullable=True),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("disappeared_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("gateway_detached_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "length(model_id) BETWEEN 1 AND 500",
            name=op.f("ck_endpoint_models_model_id_bounded"),
        ),
        sa.CheckConstraint(
            "gateway_alias ~ '^sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$'",
            name=op.f("ck_endpoint_models_gateway_alias_shape"),
        ),
        sa.CheckConstraint(
            "context_length IS NULL OR context_length > 0",
            name=op.f("ck_endpoint_models_context_length_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["endpoint_id"],
            ["model_endpoints.endpoint_id"],
            name=op.f("fk_endpoint_models_endpoint_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "endpoint_id", "model_id", name=op.f("pk_endpoint_models")
        ),
        sa.UniqueConstraint(
            "gateway_alias", name=op.f("uq_endpoint_models_gateway_alias")
        ),
    )

    _replace_check(_CHECK_AFTER)


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM job_env
            WHERE name = 'REWARDKIT_JUDGE' AND value LIKE 'openai/sh-%'
          ) THEN
            RAISE EXCEPTION 'cannot downgrade: self-hosted judge rows exist';
          END IF;
        END $$
        """
    )
    _replace_check(_CHECK_BEFORE)
    op.drop_table("endpoint_models")
    op.drop_index("uq_relay_slots_live_endpoint", table_name="relay_slots")
    op.drop_table("relay_slots")
    op.drop_index("ix_model_endpoints_live", table_name="model_endpoints")
    op.drop_index(op.f("ix_model_endpoints_user_id"), table_name="model_endpoints")
    op.drop_table("model_endpoints")
    bind = op.get_bind()
    for enum in (_ENDPOINT_STATUS, _SERVER_KIND, _ENDPOINT_ACCESS):
        enum.drop(bind, checkfirst=True)
    # PostgreSQL has no safe DROP VALUE; the additive `self_hosted` label is
    # harmless at the parent revision (same posture as revision 125).
