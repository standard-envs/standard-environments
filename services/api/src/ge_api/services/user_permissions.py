"""Each account's stored read keys (`users.permissions`): the SQL that builds one
account's list and the triggers that rewrite it in the writer's own transaction."""

from __future__ import annotations

from ge_api.services.run_visibility import OPEN_BENCHMARK_KEY, audience_keys
from ge_core.ports.identity import ADMIN_ROLES, Principal, Role

#: Each table whose write changes an account's keys: the accounts a row `r` names, and
#: the columns an update must change before it names any account.
SOURCES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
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

#: The rows a statement's trigger sees before and after it.
_OLD, _NEW = "user_permissions_old_rows", "user_permissions_new_rows"


def _keys_sql() -> str:
    """The function that builds one account's keys, the stored list `viewer_run_keys`
    reads: nothing for an account that cannot sign in."""
    audiences = "\n".join(
        f"            WHEN '{role.value}' THEN ARRAY["
        + ", ".join(
            f"'{key}'" for key in audience_keys(Principal(user_id="", role=role))
        )
        + "]"
        for role in Role
    )
    operators = ", ".join(f"'{role.value}'" for role in ADMIN_ROLES)
    return f"""CREATE FUNCTION user_permission_keys(target text) RETURNS text[]
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN NOT u.is_active OR EXISTS (
            SELECT 1 FROM identities i JOIN identity_deletions d
                ON d.provider = i.provider AND d.subject = i.subject
            WHERE i.user_id = u.user_id
        ) THEN ARRAY[]::text[]
        ELSE
            CASE u.role
{audiences}
            END
            || ('user:' || u.user_id)
            || CASE WHEN u.role IN ({operators}) THEN ARRAY[]::text[] ELSE
                ARRAY['{OPEN_BENCHMARK_KEY}'] ||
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
$$"""


#: Rewrites the named accounts' keys and adds one to each changed list's generation,
#: locking the rows first in id order so its snapshot holds grants committed meanwhile.
# Review (Codex security #2983, rewrite the changed key only) invalid: PostgreSQL writes
# a changed array whole either way, and one create measured 47 ms at 10,000 owned
# benchmarks (0.72 MB), where each read cost 38 ms before the list was stored; a cap on
# benchmarks per account needs a measured incident (Code rule 12).
_REFRESH = """CREATE FUNCTION refresh_user_permissions(targets text[]) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(targets) = 0 THEN
        RETURN;
    END IF;
    PERFORM 1 FROM users WHERE user_id = ANY(targets)
        ORDER BY user_id FOR NO KEY UPDATE;
    -- OFFSET 0 keeps the subquery whole, so each account's keys are built once.
    UPDATE users u SET permissions = built.keys,
        permissions_generation = u.permissions_generation + 1
    FROM (SELECT user_id, user_permission_keys(user_id) AS keys FROM users
        WHERE user_id = ANY(targets) OFFSET 0) built
    WHERE u.user_id = built.user_id AND u.permissions IS DISTINCT FROM built.keys;
END;
$$"""


#: A benchmark's delete first locks its owner and grantees in one id order; without it
#: its own refresh locks the owner and its cascade's refresh then locks the grantees.
_BENCHMARK_LOCK = (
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


def _trigger_sql(
    table: str, accounts: str, columns: tuple[str, ...]
) -> tuple[str, ...]:
    """The table's refresh function and triggers, per statement: an insert or delete
    names accounts from its rows, an update from each row whose *columns* changed."""
    # Postgres refuses `UPDATE OF` with transition tables, so an update compares them.
    listed = ", ".join(columns)
    moved = f"""(
                (SELECT {listed} FROM {_OLD}
                    EXCEPT SELECT {listed} FROM {_NEW})
                UNION ALL
                (SELECT {listed} FROM {_NEW}
                    EXCEPT SELECT {listed} FROM {_OLD})
            )"""

    def refresh(rows: str) -> str:
        """Refresh every account *rows* name."""
        return f"""PERFORM refresh_user_permissions(ARRAY(
            SELECT DISTINCT named.user_id FROM {rows} r
            CROSS JOIN LATERAL ({accounts}) AS named(user_id)))"""

    events = (
        ("INSERT", f"NEW TABLE AS {_NEW}"),
        ("DELETE", f"OLD TABLE AS {_OLD}"),
        ("UPDATE", f"OLD TABLE AS {_OLD}\n    NEW TABLE AS {_NEW}"),
    )
    return (
        f"""CREATE FUNCTION user_permissions_{table}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        {refresh(_NEW)};
    ELSIF TG_OP = 'DELETE' THEN
        {refresh(_OLD)};
    ELSE
        {refresh(moved)};
    END IF;
    RETURN NULL;
END;
$$""",
        *(
            f"""CREATE TRIGGER user_permissions_{event.lower()} AFTER {event} ON {table}
    REFERENCING {rows}
    FOR EACH STATEMENT EXECUTE FUNCTION user_permissions_{table}()"""
            for event, rows in events
        ),
    )


def permission_sql() -> tuple[str, ...]:
    """Every statement that installs the stored keys: the two functions, each source
    table's refresh function and triggers, then the benchmark delete's lock."""
    return (
        _keys_sql(),
        _REFRESH,
        *(
            statement
            for table, accounts, columns in SOURCES
            for statement in _trigger_sql(table, accounts, columns)
        ),
        *_BENCHMARK_LOCK,
    )
