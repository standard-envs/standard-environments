"""Store each account's read keys on its users row, rewritten by triggers.
Revision ID: f3a91c7d2e58."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "f3a91c7d2e58"
down_revision = "b6d2f8a4c1e7"
branch_labels = None
depends_on = None

# A frozen copy of `services/user_permissions.py`, which
# `test_the_database_holds_the_functions_and_triggers_this_module_states` holds equal.
SOURCES = (
    ("users", "SELECT r.user_id", ("user_id", "role", "is_active")),
    ("custom_benchmarks", "SELECT r.owner_id", ("benchmark_id", "owner_id")),
    ("custom_benchmark_shares", "SELECT r.user_id", ("benchmark_id", "user_id")),
    ("identities", "SELECT r.user_id", ("provider", "subject", "user_id")),
    (
        "identity_deletions",
        "SELECT i.user_id FROM identities i\n"
        "                WHERE i.provider = r.provider AND i.subject = r.subject",
        ("provider", "subject"),
    ),
)
EVENTS = (
    ("INSERT", "NEW TABLE AS user_permissions_new_rows"),
    ("DELETE", "OLD TABLE AS user_permissions_old_rows"),
    (
        "UPDATE",
        "OLD TABLE AS user_permissions_old_rows\n"
        "    NEW TABLE AS user_permissions_new_rows",
    ),
)

KEYS = """CREATE FUNCTION user_permission_keys(target text) RETURNS text[]
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN NOT u.is_active OR EXISTS (
            SELECT 1 FROM identities i JOIN identity_deletions d
                ON d.provider = i.provider AND d.subject = i.subject
            WHERE i.user_id = u.user_id
        ) THEN ARRAY[]::text[]
        ELSE
            CASE u.role
            WHEN 'contributor' THEN ARRAY['audience:public', 'audience:signed_in']
            WHEN 'lab' THEN ARRAY['audience:public', 'audience:signed_in']
            WHEN 'dev' THEN ARRAY['audience:public', 'audience:signed_in', 'audience:evidence']
            WHEN 'admin' THEN ARRAY['audience:public', 'audience:signed_in', 'audience:evidence']
            END
            || ('user:' || u.user_id)
            || CASE WHEN u.role IN ('admin', 'dev') THEN ARRAY[]::text[] ELSE
                ARRAY(SELECT 'bench_owner:' || b.benchmark_id FROM custom_benchmarks b
                    WHERE b.owner_id = u.user_id ORDER BY 1)
                || ARRAY(SELECT 'bench:' || held.benchmark_id FROM (
                    SELECT b.benchmark_id FROM custom_benchmarks b
                    WHERE b.owner_id = u.user_id
                    UNION SELECT s.benchmark_id FROM custom_benchmark_shares s
                    WHERE s.user_id = u.user_id) held ORDER BY 1)
            END
        END
    FROM users u WHERE u.user_id = target
$$"""  # noqa: E501

REFRESH = """CREATE FUNCTION refresh_user_permissions(targets text[]) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(targets) = 0 THEN
        RETURN;
    END IF;
    PERFORM 1 FROM users WHERE user_id = ANY(targets)
        ORDER BY user_id FOR NO KEY UPDATE;
    UPDATE users SET permissions = user_permission_keys(user_id),
        permissions_generation = permissions_generation + 1
    WHERE user_id = ANY(targets)
        AND permissions IS DISTINCT FROM user_permission_keys(user_id);
END;
$$"""

BENCHMARK_LOCK = (
    """CREATE FUNCTION user_permissions_benchmark_accounts() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM users WHERE user_id = OLD.owner_id OR user_id IN (
            SELECT s.user_id FROM custom_benchmark_shares s
            WHERE s.benchmark_id = OLD.benchmark_id)
        ORDER BY user_id FOR NO KEY UPDATE;
    RETURN OLD;
END;
$$""",
    """CREATE TRIGGER user_permissions_accounts BEFORE DELETE ON custom_benchmarks
    FOR EACH ROW EXECUTE FUNCTION user_permissions_benchmark_accounts()""",
)


def _refresh(rows: str, accounts: str) -> str:
    """Refresh every account *rows* name."""
    return f"""PERFORM refresh_user_permissions(ARRAY(
            SELECT DISTINCT named.user_id FROM {rows} r
            CROSS JOIN LATERAL ({accounts}) AS named(user_id)))"""


def _function(table: str, accounts: str, columns: tuple[str, ...]) -> str:
    """The table's refresh function: an update names accounts from each row whose
    *columns* changed."""
    listed = ", ".join(columns)
    moved = f"""(
                (SELECT {listed} FROM user_permissions_old_rows
                    EXCEPT SELECT {listed} FROM user_permissions_new_rows)
                UNION ALL
                (SELECT {listed} FROM user_permissions_new_rows
                    EXCEPT SELECT {listed} FROM user_permissions_old_rows)
            )"""
    return f"""CREATE FUNCTION user_permissions_{table}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        {_refresh("user_permissions_new_rows", accounts)};
    ELSIF TG_OP = 'DELETE' THEN
        {_refresh("user_permissions_old_rows", accounts)};
    ELSE
        {_refresh(moved, accounts)};
    END IF;
    RETURN NULL;
END;
$$"""


def upgrade() -> None:
    """Add the keys and their generation, install the functions and triggers, and
    write every stored account's keys."""
    op.add_column(
        "users",
        sa.Column(
            "permissions",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default="{}",
        ),
    )
    op.add_column(
        "users",
        sa.Column(
            "permissions_generation",
            sa.BigInteger(),
            nullable=False,
            server_default="0",
        ),
    )
    op.execute(KEYS)
    op.execute(REFRESH)
    for table, accounts, columns in SOURCES:
        op.execute(_function(table, accounts, columns))
        for event, rows in EVENTS:
            op.execute(
                f"CREATE TRIGGER user_permissions_{event.lower()} AFTER {event}"
                f" ON {table}\n    REFERENCING {rows}\n    FOR EACH STATEMENT"
                f" EXECUTE FUNCTION user_permissions_{table}()"
            )
    for statement in BENCHMARK_LOCK:
        op.execute(statement)
    op.execute("SELECT refresh_user_permissions(ARRAY(SELECT user_id FROM users))")


def downgrade() -> None:
    """Drop the triggers, the functions and both columns."""
    op.execute("DROP TRIGGER user_permissions_accounts ON custom_benchmarks")
    op.execute("DROP FUNCTION user_permissions_benchmark_accounts()")
    for table, _accounts, _columns in SOURCES:
        for event, _rows in EVENTS:
            op.execute(f"DROP TRIGGER user_permissions_{event.lower()} ON {table}")
        op.execute(f"DROP FUNCTION user_permissions_{table}()")
    op.execute("DROP FUNCTION refresh_user_permissions(text[])")
    op.execute("DROP FUNCTION user_permission_keys(text)")
    op.drop_column("users", "permissions_generation")
    op.drop_column("users", "permissions")
