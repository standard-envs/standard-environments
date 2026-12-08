"""Each account's stored read keys (`users.permissions`): the SQL that builds one
account's list and the triggers that rewrite it in the writer's own transaction."""

from __future__ import annotations

from ge_api.db.tables.activity import OWNER_AUDIENCE_KEY as OWNER_AUDIENCE_KEY
from ge_api.services.key_triggers import trigger_sql
from ge_api.services.run_visibility import (
    MEMBER_KEY,
    OPEN_BENCHMARK_KEY,
    audience_keys,
)
from ge_api.services.task_access import edits_through_shares
from ge_api.services.task_keys import BENCH_EDIT_KEY
from ge_core.ports.identity import ADMIN_ROLES, Principal, Role, people_owner

#: Each table whose write changes an account's keys: the accounts a row `r` names, and
#: the columns an update must change before it names any account.
SOURCES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("users", "SELECT r.user_id", ("user_id", "role", "is_active")),
    ("custom_benchmarks", "SELECT r.owner_id", ("benchmark_id", "owner_id")),
    (
        "custom_benchmark_shares",
        "SELECT r.user_id",
        ("benchmark_id", "user_id", "can_edit"),
    ),
    ("identities", "SELECT r.user_id", ("provider", "subject", "user_id")),
    (
        "identity_deletions",
        "SELECT i.user_id FROM identities i\n"
        "                WHERE i.provider = r.provider AND i.subject = r.subject",
        ("provider", "subject"),
    ),
    (
        "organization_members",
        # Only a shared one gives keys, so a new account's personal one locks nothing.
        "SELECT r.user_id FROM organizations o\n"
        "                WHERE o.organization_id = r.organization_id"
        " AND o.kind = 'shared'",
        ("organization_id", "user_id"),
    ),
)


def _role_keys(role: Role) -> list[str]:
    """One role's audience keys, plus `audience:owner` when `people_owner` allows it."""
    principal = Principal(user_id="", role=role)
    keys = audience_keys(principal)
    if people_owner(principal):
        keys.append(OWNER_AUDIENCE_KEY)
    return keys


def _keys_sql() -> str:
    """The function that builds one account's keys, the stored list `viewer_run_keys`
    reads: nothing for an account that cannot sign in."""
    audiences = "\n".join(
        f"            WHEN '{role.value}' THEN ARRAY["
        + ", ".join(f"'{key}'" for key in _role_keys(role))
        + "]"
        for role in Role
    )
    operators = ", ".join(f"'{role.value}'" for role in ADMIN_ROLES)
    # Operators run every member through `audience:evidence`; only the others need it.
    editors = ", ".join(
        f"'{role.value}'"
        for role in Role
        if role not in ADMIN_ROLES
        and edits_through_shares(Principal(user_id="", role=role))
    )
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
                || ARRAY(SELECT '{BENCH_EDIT_KEY}' || s.benchmark_id
                    FROM custom_benchmark_shares s
                    WHERE s.user_id = u.user_id AND s.can_edit
                        AND u.role IN ({editors}) ORDER BY 1)
                || ARRAY(SELECT '{MEMBER_KEY}' || m.organization_id
                    FROM organization_members m
                    JOIN organizations o ON o.organization_id = m.organization_id
                    WHERE m.user_id = u.user_id AND o.kind = 'shared' ORDER BY 1)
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


def permission_sql() -> tuple[str, ...]:
    """Every statement that installs the stored keys: the two functions, each source
    table's refresh function and triggers, then the benchmark delete's lock."""
    return (
        _keys_sql(),
        _REFRESH,
        *(
            statement
            for table, accounts, columns in SOURCES
            for statement in trigger_sql(
                "user_permissions", "user_id", table, accounts, columns
            )
        ),
        *_BENCHMARK_LOCK,
    )
