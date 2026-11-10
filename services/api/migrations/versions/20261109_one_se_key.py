"""One SE key reaches every saved key: access rows, and names that work as addresses."""

import re

import sqlalchemy as sa
from alembic import op

revision = "c4f19a7e2d60"
down_revision = "7c1e4a9d2b60"
branch_labels = None
depends_on = None

_NAME = re.compile(r"[a-z0-9_]+")


def _renamed(label: str, taken: set[str]) -> str:
    """*label* in the naming rule's format, numbered when this person already has it."""
    base = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_") or "key"
    name, number = base, 1
    while name in taken:
        number += 1
        name = f"{base}_{number}"
    return name


def _rename_live_saved_keys() -> None:
    """Give every live saved key a valid name, unique per person; a valid one stays."""
    connection = op.get_bind()
    rows = connection.execute(
        sa.text(
            "SELECT credential_id, user_id, label FROM user_credentials "
            "WHERE revoked_at IS NULL ORDER BY user_id, created_at, credential_id"
        )
    ).all()
    taken: dict[str, set[str]] = {}
    pending = []
    for row in rows:
        names = taken.setdefault(row.user_id, set())
        if _NAME.fullmatch(row.label) and row.label not in names:
            names.add(row.label)
        else:
            pending.append(row)
    for row in pending:
        name = _renamed(row.label, taken[row.user_id])
        taken[row.user_id].add(name)
        connection.execute(
            sa.text(
                "UPDATE user_credentials SET label = :label "
                "WHERE credential_id = :credential_id"
            ),
            {"label": name, "credential_id": row.credential_id},
        )


def upgrade() -> None:
    """Swap per-saved-key keys for per-SE-key access; #1650's rows are retired."""
    op.drop_table("gateway_keys")
    op.execute("DELETE FROM gateway_key_credentials")
    op.add_column(
        "gateway_key_credentials", sa.Column("synced_name", sa.Text(), nullable=True)
    )
    op.create_table(
        "se_key_access",
        sa.Column("prefix", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("gateway_id", sa.Text(), nullable=False),
        sa.Column("token_id", sa.Text(), nullable=False),
        sa.Column("registered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["prefix"],
            ["api_keys.prefix"],
            name=op.f("fk_se_key_access_prefix_api_keys"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.user_id"],
            name=op.f("fk_se_key_access_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("prefix", name=op.f("pk_se_key_access")),
        sa.UniqueConstraint("scope", name=op.f("uq_se_key_access_scope")),
        sa.UniqueConstraint("token_id", name=op.f("uq_se_key_access_token_id")),
    )
    op.create_index(op.f("ix_se_key_access_user_id"), "se_key_access", ["user_id"])
    _rename_live_saved_keys()
    op.create_index(
        "uq_user_credentials_live_label",
        "user_credentials",
        ["user_id", "label"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )


def downgrade() -> None:
    """Restore the old table empty; names keep their new form, which still works."""
    # Open SE keys never refuse this: a rollback must not wait on the gateway, and the
    # release chain never downgrades. Their LiteLLM keys outlive these rows, so revoke
    # SE keys in Settings before rolling this back by hand.
    op.drop_index(
        "uq_user_credentials_live_label",
        table_name="user_credentials",
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.drop_table("se_key_access")
    op.drop_column("gateway_key_credentials", "synced_name")
    op.create_table(
        "gateway_keys",
        sa.Column("key_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("credential_id", sa.Uuid(), nullable=False),
        sa.Column("gateway_id", sa.Text(), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("token_id", sa.Text(), nullable=False),
        sa.Column("last_four", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["gateway_key_credentials.credential_id"],
            name=op.f("fk_gateway_keys_credential_id_gateway_key_credentials"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.user_id"],
            name=op.f("fk_gateway_keys_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("key_id", name=op.f("pk_gateway_keys")),
        sa.UniqueConstraint("token_id", name=op.f("uq_gateway_keys_token_id")),
    )
    op.create_index(
        op.f("ix_gateway_keys_credential_id"), "gateway_keys", ["credential_id"]
    )
    op.create_index(op.f("ix_gateway_keys_user_id"), "gateway_keys", ["user_id"])
