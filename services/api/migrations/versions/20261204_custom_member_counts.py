"""Store custom benchmark members' counts, readiness and run keys for Zero (STA-374).

Revision ID: 7e37fc4bba18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "7e37fc4bba18"
down_revision: str | Sequence[str] | None = "d5e6f7a8b9c0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MEMBERS = "custom_benchmark_task_members"
_CHECKS = (
    ("ck_custom_benchmark_task_members_si_runs_nonneg", "signed_in_run_count >= 0"),
    (
        "ck_custom_benchmark_task_members_si_trials_nonneg",
        "signed_in_graded_trial_count >= 0",
    ),
    ("ck_custom_benchmark_task_members_pub_runs_nonneg", "public_run_count >= 0"),
    (
        "ck_custom_benchmark_task_members_pub_trials_nonneg",
        "public_graded_trial_count >= 0",
    ),
)
_COUNTS = (
    "signed_in_run_count",
    "signed_in_graded_trial_count",
    "public_run_count",
    "public_graded_trial_count",
)

#: Frozen `MEMBER_TASKS`-scoped run keys of `services/task_keys.py`.
SOURCES = (
    (
        "tasks",
        "SELECT r.task_id UNION ALL SELECT x.fork_task_id FROM task_run_returns x\n"
        "                WHERE x.parent_task_id = r.task_id",
        ("task_id", "contributor_id", "visibility", "state", "generated_origin"),
    ),
    ("task_shares", "SELECT r.task_id", ("task_id", "user_id")),
    ("custom_benchmark_tasks", "SELECT r.task_id", ("benchmark_id", "task_id")),
    (
        "custom_benchmarks",
        "SELECT m.task_id FROM custom_benchmark_tasks m\n"
        "                WHERE m.benchmark_id = r.benchmark_id",
        ("benchmark_id", "visibility", "archived_at", "deletion_started_at"),
    ),
    ("task_run_returns", "SELECT r.fork_task_id", ("fork_task_id", "parent_task_id")),
)
EVENTS = (
    ("INSERT", "NEW TABLE AS task_run_keys_new_rows"),
    ("DELETE", "OLD TABLE AS task_run_keys_old_rows"),
    (
        "UPDATE",
        "OLD TABLE AS task_run_keys_old_rows\n    NEW TABLE AS task_run_keys_new_rows",
    ),
)
ROWS = """CREATE FUNCTION task_run_key_rows(targets uuid[])
RETURNS TABLE (task_id uuid, key text)
LANGUAGE sql STABLE AS $$
    SELECT t.task_id, held.key
    FROM tasks t
    CROSS JOIN LATERAL (SELECT
        t.visibility = 'benchmark'
        OR (t.visibility = 'listed' AND t.state = 'accepted')
        OR (t.generated_origin IS DISTINCT FROM 'unapproved' AND EXISTS (SELECT 1 FROM custom_benchmark_tasks m
            JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id
            WHERE m.task_id = t.task_id AND b.visibility = 'public'
                AND b.archived_at IS NULL AND b.deletion_started_at IS NULL))
        AS signed_in) audience
    CROSS JOIN LATERAL (
        SELECT 'audience:evidence'
        UNION SELECT 'audience:signed_in' WHERE audience.signed_in
        UNION SELECT 'user:' || t.contributor_id WHERE NOT audience.signed_in
        UNION SELECT 'user:' || s.user_id FROM task_shares s
            WHERE NOT audience.signed_in AND t.visibility IN ('collaborative', 'rfq_submitted', 'shared')
                AND s.task_id = t.task_id
        UNION SELECT 'bench_edit:' || m.benchmark_id FROM custom_benchmark_tasks m
            JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id
            WHERE NOT audience.signed_in AND t.generated_origin IS DISTINCT FROM 'unapproved' AND m.task_id = t.task_id
                AND b.archived_at IS NULL AND b.deletion_started_at IS NULL
    ) held(key)
    WHERE t.task_id = ANY(targets) AND EXISTS (SELECT 1 FROM custom_benchmark_tasks c WHERE c.task_id = t.task_id)
$$"""  # noqa: E501
REFRESH = """CREATE FUNCTION refresh_task_run_keys(targets uuid[]) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(targets) = 0 THEN
        RETURN;
    END IF;
    PERFORM 1 FROM task_keys
        WHERE task_id = ANY(targets) AND key = 'audience:evidence'
        ORDER BY task_id FOR UPDATE;
    DELETE FROM task_run_keys k WHERE k.task_id = ANY(targets) AND NOT EXISTS (
        SELECT 1 FROM task_run_key_rows(targets) w
        WHERE w.task_id = k.task_id AND w.key = k.key);
    INSERT INTO task_run_keys (task_id, key)
        SELECT w.task_id, w.key FROM task_run_key_rows(targets) w
        ON CONFLICT DO NOTHING;
END;
$$"""
RUN_KEYS = """SELECT t.task_id, held.key
    FROM tasks t
    CROSS JOIN LATERAL (SELECT
        t.visibility = 'benchmark'
        OR (t.visibility = 'listed' AND t.state = 'accepted')
        OR (t.generated_origin IS DISTINCT FROM 'unapproved' AND EXISTS (SELECT 1 FROM custom_benchmark_tasks m
            JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id
            WHERE m.task_id = t.task_id AND b.visibility = 'public'
                AND b.archived_at IS NULL AND b.deletion_started_at IS NULL))
        AS signed_in) audience
    CROSS JOIN LATERAL (
        SELECT 'audience:evidence'
        UNION SELECT 'audience:signed_in' WHERE audience.signed_in
        UNION SELECT 'user:' || t.contributor_id WHERE NOT audience.signed_in
        UNION SELECT 'user:' || s.user_id FROM task_shares s
            WHERE NOT audience.signed_in AND t.visibility IN ('collaborative', 'rfq_submitted', 'shared')
                AND s.task_id = t.task_id
        UNION SELECT 'bench_edit:' || m.benchmark_id FROM custom_benchmark_tasks m
            JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id
            WHERE NOT audience.signed_in AND t.generated_origin IS DISTINCT FROM 'unapproved' AND m.task_id = t.task_id
                AND b.archived_at IS NULL AND b.deletion_started_at IS NULL
    ) held(key)
    WHERE true AND EXISTS (SELECT 1 FROM custom_benchmark_tasks c WHERE c.task_id = t.task_id)"""  # noqa: E501
BACKFILL = f"INSERT INTO task_run_keys (task_id, key)\n    {RUN_KEYS}"
# The backfill's rows made current once the triggers hold writers off: it writes only
# what a write committed since the backfill's read changed.
CATCH_UP = f"""WITH want AS MATERIALIZED ({RUN_KEYS}),
gone AS (DELETE FROM task_run_keys k WHERE NOT EXISTS (
    SELECT 1 FROM want w WHERE w.task_id = k.task_id AND w.key = k.key))
INSERT INTO task_run_keys (task_id, key)
    SELECT w.task_id, w.key FROM want w WHERE NOT EXISTS (
        SELECT 1 FROM task_run_keys k WHERE k.task_id = w.task_id AND k.key = w.key)"""

#: Frozen `user_permission_keys` of `services/user_permissions.py`: adds `bench_edit:`.
KEYS = """CREATE OR REPLACE FUNCTION user_permission_keys(target text) RETURNS text[]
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
            WHEN 'admin' THEN ARRAY['audience:public', 'audience:signed_in', 'audience:evidence', 'audience:owner']
            END
            || ('user:' || u.user_id)
            || CASE WHEN u.role IN ('admin', 'dev') THEN ARRAY[]::text[] ELSE
                ARRAY['bench:open'] ||
                ARRAY(SELECT 'bench_owner:' || b.benchmark_id FROM custom_benchmarks b
                    WHERE b.owner_id = u.user_id ORDER BY 1)
                || ARRAY(SELECT 'bench:' || held.benchmark_id FROM (
                    SELECT b.benchmark_id FROM custom_benchmarks b
                    WHERE b.owner_id = u.user_id
                    UNION SELECT s.benchmark_id FROM custom_benchmark_shares s
                    WHERE s.user_id = u.user_id) held ORDER BY 1)
                || ARRAY(SELECT 'bench_edit:' || s.benchmark_id
                    FROM custom_benchmark_shares s
                    WHERE s.user_id = u.user_id AND s.can_edit
                        AND u.role IN ('contributor') ORDER BY 1)
            END
        END
    FROM users u WHERE u.user_id = target
$$"""  # noqa: E501
#: What this revision replaces, for the downgrade (`20261202_people_directory.py`).
PREVIOUS_KEYS = """CREATE OR REPLACE FUNCTION user_permission_keys(target text) RETURNS text[]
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
            WHEN 'admin' THEN ARRAY['audience:public', 'audience:signed_in', 'audience:evidence', 'audience:owner']
            END
            || ('user:' || u.user_id)
            || CASE WHEN u.role IN ('admin', 'dev') THEN ARRAY[]::text[] ELSE
                ARRAY['bench:open'] ||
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
#: The account-key watch on shares, which now includes `can_edit`.
SHARE_COLUMNS = ("benchmark_id", "user_id", "can_edit")
PREVIOUS_SHARE_COLUMNS = ("benchmark_id", "user_id")

#: `refresh_custom_benchmark_member_tasks` as revision b8c3d5e7f901 left it.
PREVIOUS_MEMBER_REFRESH = """
-- Refresh members for targets, locking task_keys (and tasks first when lock_tasks).
CREATE OR REPLACE FUNCTION refresh_custom_benchmark_member_tasks(
    targets uuid[], prune boolean DEFAULT true, lock_tasks boolean DEFAULT false
) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF targets IS NULL OR cardinality(targets) = 0 THEN
        RETURN;
    END IF;
    IF lock_tasks THEN
        PERFORM 1 FROM tasks
        WHERE task_id = ANY(targets)
        ORDER BY task_id FOR NO KEY UPDATE;
    END IF;
    PERFORM 1 FROM task_keys
    WHERE task_id = ANY(targets) AND key = 'audience:evidence'
    ORDER BY task_id FOR UPDATE;
    IF prune THEN
        DELETE FROM custom_benchmark_task_members m
            WHERE m.task_id = ANY(targets)
              AND NOT EXISTS (
                  SELECT 1 FROM custom_benchmark_tasks c
                  WHERE c.benchmark_id = m.benchmark_id
                    AND c.ordinal = m.ordinal
                    AND c.task_id = m.task_id
                    AND c.task_digest = m.task_digest);
    END IF;
    
INSERT INTO custom_benchmark_task_members (
    benchmark_id, ordinal, task_id, task_digest, contributor_id, org, name, title,
    domain, category, difficulty, tags, app_slugs, primary_domain_key,
    primary_capability_key, visibility, provenance, state, version, digest,
    forked_from_digest, created_at
)
SELECT m.benchmark_id, m.ordinal, m.task_id, m.task_digest, t.contributor_id, t.org,
    t.name, t.title, t.domain, t.category, t.difficulty, to_jsonb(t.tags),
    to_jsonb(t.app_slugs),
    (SELECT a.term_key FROM task_taxonomy_assignments a
        WHERE a.task_id = t.task_id AND a.axis = 'domain' AND a.is_primary
        ORDER BY a.taxonomy_version DESC LIMIT 1),
    (SELECT a.term_key FROM task_taxonomy_assignments a
        WHERE a.task_id = t.task_id AND a.axis = 'capability' AND a.is_primary
        ORDER BY a.taxonomy_version DESC LIMIT 1),
    t.visibility::text, t.provenance::text, t.state::text, t.version, t.digest,
    t.forked_from_digest, t.created_at
FROM custom_benchmark_tasks m
JOIN tasks t ON t.task_id = m.task_id AND t.digest = m.task_digest
WHERE m.task_id = ANY(targets)
ORDER BY m.benchmark_id, m.ordinal
ON CONFLICT (benchmark_id, ordinal) DO UPDATE SET
    task_id = EXCLUDED.task_id, task_digest = EXCLUDED.task_digest,
    contributor_id = EXCLUDED.contributor_id, org = EXCLUDED.org,
    name = EXCLUDED.name, title = EXCLUDED.title, domain = EXCLUDED.domain,
    category = EXCLUDED.category, difficulty = EXCLUDED.difficulty,
    tags = EXCLUDED.tags, app_slugs = EXCLUDED.app_slugs,
    primary_domain_key = EXCLUDED.primary_domain_key,
    primary_capability_key = EXCLUDED.primary_capability_key,
    visibility = EXCLUDED.visibility, provenance = EXCLUDED.provenance,
    state = EXCLUDED.state, version = EXCLUDED.version, digest = EXCLUDED.digest,
    forked_from_digest = EXCLUDED.forked_from_digest,
    created_at = EXCLUDED.created_at;
END;
$$;
"""
#: Filled rows of the families of targets a custom benchmark holds, read before the
#: prune deletes a moved row: counts carry by family, readiness by task, either table.
# Review (a carry racing a family refresh keeps old counts) does not hold past the
# write: a public or shared benchmark's member change queues the family for the drain
# (20261202 trigger), and a private benchmark's family is recounted each start.
_CARRY = """
    SELECT jsonb_agg(to_jsonb(f)) INTO carried FROM (
        SELECT m.task_id, m.org, m.name, m.signed_in_run_count,
            m.signed_in_graded_trial_count, m.public_run_count,
            m.public_graded_trial_count, m.run_readiness
        FROM custom_benchmark_task_members m
        WHERE m.run_readiness IS NOT NULL AND (m.org, m.name) IN (
            SELECT t.org, t.name FROM tasks t
            JOIN custom_benchmark_tasks b ON b.task_id = t.task_id
            WHERE t.task_id = ANY(targets))
        UNION ALL
        SELECT c.task_id, c.org, c.name, c.signed_in_run_count,
            c.signed_in_graded_trial_count, c.public_run_count,
            c.public_graded_trial_count, c.run_readiness
        FROM canonical_dataset_task_members c
        WHERE c.run_readiness IS NOT NULL AND (c.org, c.name) IN (
            SELECT t.org, t.name FROM tasks t
            JOIN custom_benchmark_tasks b ON b.task_id = t.task_id
            WHERE t.task_id = ANY(targets))
    ) f;"""
#: A row the upsert left pending takes the carried facts; one still pending, with no
#: family or task to carry from, queues its family for the score drain to fill.
_FILL = """
    UPDATE custom_benchmark_task_members m SET
        signed_in_run_count = fam.signed_in_run_count,
        signed_in_graded_trial_count = fam.signed_in_graded_trial_count,
        public_run_count = fam.public_run_count,
        public_graded_trial_count = fam.public_graded_trial_count,
        run_readiness = (
            SELECT r.run_readiness
            FROM jsonb_to_recordset(carried) AS r(task_id uuid, run_readiness jsonb)
            WHERE r.task_id = m.task_id LIMIT 1)
    FROM (
        SELECT DISTINCT ON (c.org, c.name) c.*
        FROM jsonb_to_recordset(carried) AS c(
            org text, name text, signed_in_run_count integer,
            signed_in_graded_trial_count integer, public_run_count integer,
            public_graded_trial_count integer)
        ORDER BY c.org, c.name
    ) fam
    WHERE m.task_id = ANY(targets) AND m.run_readiness IS NULL
        AND fam.org = m.org AND fam.name = m.name;
    INSERT INTO score_refresh_queue (task_org, task_name, queued_by_insert, drain_only)
        SELECT DISTINCT m.org, m.name, true, true
        FROM custom_benchmark_task_members m
        WHERE m.task_id = ANY(targets) AND m.run_readiness IS NULL
            AND NOT EXISTS (SELECT 1 FROM score_refresh_queue q
                WHERE q.task_org = m.org AND q.task_name = m.name
                    AND q.job_id IS NULL AND q.failed_at IS NULL
                    AND q.xact_id = txid_current());"""
#: The projection that keeps a rewritten row's counts and readiness (STA-374).
MEMBER_REFRESH = (
    PREVIOUS_MEMBER_REFRESH.replace(
        "LANGUAGE plpgsql AS $$\nBEGIN",
        "LANGUAGE plpgsql AS $$\nDECLARE carried jsonb;\nBEGIN",
        1,
    )
    .replace("ORDER BY task_id FOR UPDATE;", "ORDER BY task_id FOR UPDATE;" + _CARRY, 1)
    .replace(
        "created_at = EXCLUDED.created_at;",
        "created_at = EXCLUDED.created_at;" + _FILL,
        1,
    )
)


def _triggers(table: str, named: str, columns: tuple[str, ...], prefix: str) -> str:
    """Frozen `key_triggers.trigger_sql` refresh function for *table*."""
    old, new = f"{prefix}_old_rows", f"{prefix}_new_rows"
    listed = ", ".join(columns)
    moved = f"""(
                (SELECT {listed} FROM {old}
                    EXCEPT SELECT {listed} FROM {new})
                UNION ALL
                (SELECT {listed} FROM {new}
                    EXCEPT SELECT {listed} FROM {old})
            )"""
    column = "user_id" if prefix == "user_permissions" else "task_id"
    target = (
        "refresh_user_permissions"
        if prefix == "user_permissions"
        else f"refresh_{prefix}"
    )

    def refresh(rows: str) -> str:
        """Refresh every id *rows* name."""
        return f"""PERFORM {target}(ARRAY(
            SELECT DISTINCT named.{column} FROM {rows} r
            CROSS JOIN LATERAL ({named}) AS named({column})))"""

    return f"""CREATE FUNCTION {prefix}_{table}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        {refresh(new)};
    ELSIF TG_OP = 'DELETE' THEN
        {refresh(old)};
    ELSE
        {refresh(moved)};
    END IF;
    RETURN NULL;
END;
$$"""


def _share_watch(columns: tuple[str, ...]) -> str:
    """The shares table's account-key refresh function, watching *columns*."""
    function = _triggers(
        "custom_benchmark_shares", "SELECT r.user_id", columns, "user_permissions"
    )
    return function.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)


def upgrade() -> None:
    """Add counts and readiness to custom members and carry them in the projection,
    then store run keys and grant `bench_edit:` to edit-share holders."""
    for column in _COUNTS:
        op.add_column(
            _MEMBERS,
            sa.Column(
                column, sa.Integer(), server_default=sa.text("0"), nullable=False
            ),
        )
    op.add_column(
        _MEMBERS, sa.Column("run_readiness", JSONB(none_as_null=True), nullable=True)
    )
    for name, expr in _CHECKS:
        op.create_check_constraint(op.f(name), _MEMBERS, expr)
    op.create_index(
        "ix_custom_benchmark_task_members_family", _MEMBERS, ["org", "name"]
    )
    # Every row reads as pending until the startup reconcile (`canonical_task_counts`)
    # fills it, in chunks of `CUSTOM_REPAIR_FAMILIES` families.
    # bounded: DDL only; defines functions or triggers and touches no rows.
    op.execute(MEMBER_REFRESH)

    # No foreign key to `tasks`, for the reason `task_keys` gives.
    op.create_table(
        "task_run_keys",
        sa.Column("task_id", sa.Uuid(), primary_key=True),
        sa.Column("key", sa.Text(), primary_key=True),
    )
    op.execute(ROWS)
    op.execute(REFRESH)
    # bounded: 595 member tasks, about three keys each, on 2026-12-04.
    op.execute(BACKFILL)
    op.create_index("ix_task_run_keys_key", "task_run_keys", ["key", "task_id"])
    for table, named, columns in SOURCES:
        # bounded: DDL only; defines functions or triggers and touches no rows.
        op.execute(_triggers(table, named, columns, "task_run_keys"))
        for event, rows in EVENTS:
            # bounded: DDL only; defines functions or triggers and touches no rows.
            op.execute(
                f"CREATE TRIGGER task_run_keys_{event.lower()} AFTER {event}"
                f" ON {table}\n    REFERENCING {rows}\n"
                f"    FOR EACH STATEMENT EXECUTE FUNCTION task_run_keys_{table}()"
            )
    # bounded: rewrites only rows a commit changed since the backfill's read.
    op.execute(CATCH_UP)

    # bounded: DDL only; defines functions or triggers and touches no rows.
    op.execute(KEYS)
    # bounded: DDL only; defines functions or triggers and touches no rows.
    op.execute(_share_watch(SHARE_COLUMNS))
    # bounded: one stored list per account (8 active on 2026-12-04).
    op.execute("SELECT refresh_user_permissions(ARRAY(SELECT user_id FROM users))")


def downgrade() -> None:
    """Restore the account keys and projection, then drop run keys and the columns."""
    # bounded: DDL only; defines functions or triggers and touches no rows.
    op.execute(_share_watch(PREVIOUS_SHARE_COLUMNS))
    # bounded: DDL only; defines functions or triggers and touches no rows.
    op.execute(PREVIOUS_KEYS)
    # bounded: one stored list per account.
    op.execute("SELECT refresh_user_permissions(ARRAY(SELECT user_id FROM users))")
    for table, _named, _columns in reversed(SOURCES):
        for event, _rows in EVENTS:
            # bounded: DDL only; defines functions or triggers and touches no rows.
            op.execute(f"DROP TRIGGER task_run_keys_{event.lower()} ON {table}")
        # bounded: DDL only; defines functions or triggers and touches no rows.
        op.execute(f"DROP FUNCTION task_run_keys_{table}()")
    op.execute("DROP FUNCTION refresh_task_run_keys(uuid[])")
    op.execute("DROP FUNCTION task_run_key_rows(uuid[])")
    op.drop_index("ix_task_run_keys_key", table_name="task_run_keys")
    op.drop_table("task_run_keys")

    op.execute(PREVIOUS_MEMBER_REFRESH)
    op.drop_index("ix_custom_benchmark_task_members_family", table_name=_MEMBERS)
    for name, _ in reversed(_CHECKS):
        op.drop_constraint(op.f(name), _MEMBERS, type_="check")
    for column in ("run_readiness", *reversed(_COUNTS)):
        op.drop_column(_MEMBERS, column)
