"""One SE key reaches every saved key: access rows, names that work as addresses, and
the gateway-sync asks that carry each saved-key edit and SE key stop to the worker."""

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
    # Sign-ins too (review 2026-11-10): the approved one-SE-key plan puts every live
    # credential under the name rule, so names stay unique across a person's vault.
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


#: The worker wake each ask sends (`ge_api.services.se_key_access.SYNC_SUBJECT`).
_WAKE = "PERFORM pg_notify('ge_worker_queues', 'queue:gateway-sync');"
#: An unreleased SE key's LiteLLM key, as a stop ask; `{where}` picks the rows.
_STOP = (
    "INSERT INTO gateway_sync_asks (kind, subject, gateway_id) "
    "SELECT 'se_key', a.prefix, a.gateway_id FROM se_key_access a "
    "WHERE a.released_at IS NULL AND {where};"
)
#: (trigger, table, timing and event, row filter, ask) for each write that changes
#: what the gateway must hold; the next one is one more row here.
_ASKS: tuple[tuple[str, str, str, str, str], ...] = (
    (
        "gateway_sync_saved_key",
        "user_credentials",
        "AFTER UPDATE OF secret_ref, fingerprint, label, revoked_at",
        "NEW.kind = 'api_key' AND (OLD.secret_ref, OLD.fingerprint, OLD.label, "
        "OLD.revoked_at) IS DISTINCT FROM (NEW.secret_ref, NEW.fingerprint, "
        "NEW.label, NEW.revoked_at)",
        "INSERT INTO gateway_sync_asks (kind, subject) "
        "VALUES ('saved_key', NEW.credential_id::text);",
    ),
    (
        "gateway_sync_api_key_revoked",
        "api_keys",
        "AFTER UPDATE OF revoked_at",
        "OLD.revoked_at IS NULL AND NEW.revoked_at IS NOT NULL",
        _STOP.format(where="a.prefix = NEW.prefix"),
    ),
    (
        "gateway_sync_user_deactivated",
        "users",
        "AFTER UPDATE OF is_active",
        "OLD.is_active AND NOT NEW.is_active",
        _STOP.format(where="a.user_id = NEW.user_id"),
    ),
    (
        "gateway_sync_identity_deleted",
        "identity_deletions",
        "AFTER INSERT",
        "true",
        _STOP.format(
            where="a.user_id IN (SELECT i.user_id FROM identities i "
            "WHERE i.provider = NEW.provider AND i.subject = NEW.subject)"
        ),
    ),
    (
        "gateway_sync_access_deleted",
        "se_key_access",
        "BEFORE DELETE",
        "OLD.released_at IS NULL",
        "INSERT INTO gateway_sync_asks (kind, subject, gateway_id) "
        "VALUES ('se_key', OLD.prefix, OLD.gateway_id);",
    ),
)


def _create_sync_asks() -> None:
    """The ask table, its worker wake, and one trigger per write in `_ASKS`."""
    op.create_table(
        "gateway_sync_asks",
        sa.Column(
            "ask_id", sa.BigInteger(), sa.Identity(always=True), primary_key=True
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("gateway_id", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "kind IN ('saved_key', 'se_key')", name=op.f("ck_gateway_sync_asks_kind")
        ),
    )
    op.create_index(
        "ix_gateway_sync_asks_kind_subject", "gateway_sync_asks", ["kind", "subject"]
    )
    op.execute(f"""
        CREATE FUNCTION wake_gateway_sync() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN {_WAKE} RETURN NULL; END; $$;
        CREATE TRIGGER gateway_sync_asks_wake AFTER INSERT ON gateway_sync_asks
        FOR EACH ROW EXECUTE FUNCTION wake_gateway_sync();
    """)
    for name, table, event, when, ask in _ASKS:
        result = "OLD" if event.startswith("BEFORE DELETE") else "NULL"
        op.execute(f"""
            CREATE FUNCTION {name}() RETURNS trigger
            LANGUAGE plpgsql AS $$ BEGIN {ask} RETURN {result}; END; $$;
            CREATE TRIGGER {name} {event} ON {table}
            FOR EACH ROW WHEN ({when}) EXECUTE FUNCTION {name}();
        """)


def _drop_sync_asks() -> None:
    """Remove every ask trigger and the table; pending asks go with it."""
    for name, table, *_ in reversed(_ASKS):
        op.execute(f"DROP TRIGGER {name} ON {table}")
        op.execute(f"DROP FUNCTION {name}()")
    op.drop_table("gateway_sync_asks")
    op.execute("DROP FUNCTION wake_gateway_sync()")


def upgrade() -> None:
    """Swap per-saved-key keys for per-SE-key access; #1650's rows are retired."""
    # Production on 2026-11-10 held two gateway_keys rows, both revoked, and LiteLLM
    # answered 404 for both keys; both held credentials were already blanked, so these
    # two statements leave no live key behind.
    op.drop_table("gateway_keys")
    op.execute("DELETE FROM gateway_key_credentials")
    op.add_column(
        "gateway_key_credentials", sa.Column("synced_name", sa.Text(), nullable=True)
    )
    op.create_table(
        "se_key_access",
        sa.Column("prefix", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("gateway_id", sa.Text(), nullable=False),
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
    _create_sync_asks()


def downgrade() -> None:
    """Restore the old table empty; names keep their new form, which still works."""
    # Open SE keys never refuse this: a rollback must not wait on the gateway, and the
    # release chain never downgrades. Their LiteLLM keys outlive these rows, so revoke
    # SE keys in Settings before rolling this back by hand.
    _drop_sync_asks()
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
