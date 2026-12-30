"""Add authorized Analyze board grants tables and pass-five triggers
(STA-1034, ADR-0125)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "1034a9c2e4f1"
down_revision = "8b41e6d0c72f"
branch_labels = None
depends_on = None

_TRANSITIONS = {
    "INSERT": "NEW TABLE AS inserted",
    "DELETE": "OLD TABLE AS removed",
    "UPDATE": "OLD TABLE AS removed NEW TABLE AS inserted",
}

#: Simple hide-on-change captures updated in this revision (before -> after).
_UPDATED_SIMPLE = {
    "tasks": (
        (
            "task_id, visibility, state, generated_origin, org, name, version, "
            "digest, forked_from_digest, case_key",
            "task_id, md5(digest)::uuid",
        ),
        (
            "task_id, visibility, state, generated_origin, org, name, version, "
            "digest, forked_from_digest, case_key, organization_id, contributor_id",
            "task_id, md5(digest)::uuid",
        ),
    ),
    "run_groups": (
        ("group_id, owner_only, custom_benchmark_id", "group_id"),
        (
            "group_id, owner_only, custom_benchmark_id, organization_id, submitted_by",
            "group_id",
        ),
    ),
    "analyses": (
        (
            "analysis_id, owner_only, public_inputs, group_id, target_kind, status, "
            "created_at, ended_at, skill_overlay_id",
            "analysis_id",
        ),
        (
            "analysis_id, owner_only, public_inputs, group_id, target_kind, status, "
            "created_at, ended_at, skill_overlay_id, submitted_by",
            "analysis_id",
        ),
    ),
}

#: Rerun captures updated in this revision (before -> after).
_RERUNS_BEFORE = {
    "job_submissions": (
        "job_id, task_id, retry_of_trial_id, source_agent_job_id, retry_of_job_id, "
        "grading_purpose, purged_at, submitted_at, status, source_evidence_digest, "
        "retained_output_ref, harbor_job_config->'owner_only' AS private, "
        "harbor_job_config->'skill_overlay'->'owner_only' AS skill_private",
        "job_id, retry_of_trial_id",
        "job_id, task_id, retry_of_trial_id, source_agent_job_id, retry_of_job_id, "
        "grading_purpose, purged_at, harbor_job_config->'owner_only' AS private, "
        "harbor_job_config->'skill_overlay'->'owner_only' AS skill_private",
    ),
    "trials": (
        "trial_id, job_id, task_id, task_digest, owner_only",
        "trial_id, job_id",
        "",
    ),
}
_RERUNS_AFTER = {
    "job_submissions": (
        _RERUNS_BEFORE["job_submissions"][0] + ", submitted_by, organization_id, kind",
        _RERUNS_BEFORE["job_submissions"][1],
        _RERUNS_BEFORE["job_submissions"][2] + ", submitted_by, organization_id, kind",
    ),
    "trials": (
        _RERUNS_BEFORE["trials"][0] + ", submitted_by",
        _RERUNS_BEFORE["trials"][1],
        "",
    ),
}

#: Four new hide-on-change access tables added in this revision.
_NEW_HIDES = {
    "task_shares": ("task_id, user_id", "md5('user/' || user_id)::uuid"),
    "organization_members": (
        "organization_id, user_id",
        "md5('user/' || user_id)::uuid",
    ),
    "organizations": ("organization_id, kind", "organization_id"),
    "users": ("user_id, role, is_active", "md5('user/' || user_id)::uuid"),
}
_NEW_TABLES = (*_NEW_HIDES, "custom_benchmark_shares")


def _changed(columns: str) -> dict[str, str]:
    """Each event's rows whose *columns* changed, old and new."""
    old = f"SELECT {columns} FROM removed "
    new = f"SELECT {columns} FROM inserted "
    both = f"({old} EXCEPT ALL {new}) UNION ALL ({new} EXCEPT ALL {old})"
    return {"INSERT": new, "DELETE": old, "UPDATE": both}


def _simple_capture(table: str, columns: str, ids: str) -> str:
    """Create or replace a standard unconditional-withdrawal capture for *table*."""
    rows = _changed(columns)

    def queue(source: str) -> str:
        """Record affected ids with `withdraw = true`."""
        return f"""
        INSERT INTO public_analyze_pending (txid, source_id, withdraw)
        SELECT DISTINCT txid_current(), changed.id, true FROM ({source}) delta
        CROSS JOIN LATERAL unnest(ARRAY[{ids}]) changed(id)
        WHERE changed.id IS NOT NULL ON CONFLICT DO NOTHING;"""

    return f"""CREATE OR REPLACE FUNCTION pa_{table}() RETURNS trigger
LANGUAGE plpgsql SET jit = off AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN {queue(rows["INSERT"])}
    ELSIF TG_OP = 'DELETE' THEN {queue(rows["DELETE"])}
    ELSE {queue(rows["UPDATE"])}
    END IF;
    IF FOUND THEN
        INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
        ON CONFLICT DO NOTHING;
    END IF;
    RETURN NULL;
END $$"""


def _custom_benchmarks_before() -> str:
    """Revision 1034ad5e001a's `pa_custom_benchmarks()` body, frozen."""
    return _simple_capture(
        "custom_benchmarks",
        "benchmark_id, visibility, archived_at, deletion_started_at",
        "benchmark_id",
    )


def _custom_benchmarks_after() -> str:
    """Capture benchmark changes, routing archive-only updates selectively."""
    all_cols = (
        "benchmark_id, owner_id, organization_id, visibility, archived_at, "
        "deletion_started_at"
    )
    full_cols = (
        "benchmark_id, owner_id, organization_id, visibility, deletion_started_at"
    )
    all_rows = _changed(all_cols)
    full_update = _changed(full_cols)["UPDATE"]
    archive_update = _changed("benchmark_id, archived_at")["UPDATE"]

    def queue_pending(source: str) -> str:
        """Queue full withdrawal on benchmark identity, visibility, or deletion."""
        return f"""
        INSERT INTO public_analyze_pending (txid, source_id, withdraw)
        SELECT DISTINCT txid_current(), changed.id, true FROM ({source}) delta
        CROSS JOIN LATERAL unnest(ARRAY[benchmark_id]) changed(id)
        WHERE changed.id IS NOT NULL ON CONFLICT DO NOTHING;
        IF FOUND THEN
            INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
            ON CONFLICT DO NOTHING;
        END IF;"""

    queue_archive = f"""
        INSERT INTO public_analyze_archives (txid, source_id)
        SELECT DISTINCT txid_current(), changed.id FROM ({archive_update}) delta
        CROSS JOIN LATERAL unnest(ARRAY[benchmark_id]) changed(id)
        WHERE changed.id IS NOT NULL ON CONFLICT DO NOTHING;
        IF FOUND THEN
            INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
            ON CONFLICT DO NOTHING;
        END IF;"""

    return f"""CREATE OR REPLACE FUNCTION pa_custom_benchmarks() RETURNS trigger
LANGUAGE plpgsql SET jit = off AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN {queue_pending(all_rows["INSERT"])}
    ELSIF TG_OP = 'DELETE' THEN {queue_pending(all_rows["DELETE"])}
    ELSE {queue_pending(full_update)}{queue_archive}
    END IF;
    RETURN NULL;
END $$"""


def _benchmark_shares_capture() -> str:
    """Withdraw the affected user's own boards and ask the shared benchmark cleanly."""
    rows = _changed("benchmark_id, user_id")

    def queue_split(source: str) -> str:
        """Emit `withdraw=true` for the user id and `withdraw=false` for benchmark."""
        return f"""
        INSERT INTO public_analyze_pending (txid, source_id, withdraw)
        SELECT DISTINCT txid_current(), changed.id, true FROM ({source}) delta
        CROSS JOIN LATERAL unnest(ARRAY[md5('user/' || user_id)::uuid]) changed(id)
        WHERE changed.id IS NOT NULL ON CONFLICT DO NOTHING;
        IF FOUND THEN
            INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
            ON CONFLICT DO NOTHING;
        END IF;
        INSERT INTO public_analyze_pending (txid, source_id, withdraw)
        SELECT DISTINCT txid_current(), changed.id, false FROM ({source}) delta
        CROSS JOIN LATERAL unnest(ARRAY[benchmark_id]) changed(id)
        WHERE changed.id IS NOT NULL ON CONFLICT DO NOTHING;
        IF FOUND THEN
            INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
            ON CONFLICT DO NOTHING;
        END IF;"""

    return f"""CREATE OR REPLACE FUNCTION pa_custom_benchmark_shares() RETURNS trigger
LANGUAGE plpgsql SET jit = off AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN {queue_split(rows["INSERT"])}
    ELSIF TG_OP = 'DELETE' THEN {queue_split(rows["DELETE"])}
    ELSE {queue_split(rows["UPDATE"])}
    END IF;
    RETURN NULL;
END $$"""


def _shared(job: str) -> str:
    """Whether *job* itself is a public regrade or run-group re-run, trials aside."""
    return f"""EXISTS (
            SELECT 1 FROM job_submissions j WHERE j.job_id = {job}
            AND (j.retry_of_trial_id IS NOT NULL OR EXISTS (
                SELECT 1 FROM run_group_attempt_executions e
                WHERE e.job_id = j.job_id AND e.attempt_number > 0))
            AND j.purged_at IS NULL
            AND NOT coalesce((j.harbor_job_config->>'owner_only')::boolean, false)
            AND NOT coalesce((j.harbor_job_config->'skill_overlay'
                ->>'owner_only')::boolean, false))"""


def _hides(job: str) -> str:
    """Whether a changed row withdraws unless *job* is public with no private trial."""
    return f"""(NOT {_shared(job)} OR EXISTS (
            SELECT 1 FROM trials o WHERE o.job_id = {job} AND o.owner_only))"""


def _lost(rows: str, where: str) -> str:
    """Withdraw through the regraded trial and run group of each job in *rows*."""
    return f"""
        INSERT INTO public_analyze_pending (txid, source_id, withdraw)
        SELECT DISTINCT txid_current(), reached.id, true FROM ({rows}) delta
        CROSS JOIN LATERAL (
            SELECT r.retry_of_trial_id FROM job_submissions r
            WHERE r.job_id = delta.job_id
            UNION ALL
            SELECT e.group_id FROM run_group_attempt_executions e
            WHERE e.job_id = delta.job_id AND e.attempt_number > 0
        ) reached(id)
        WHERE reached.id IS NOT NULL AND {where} ON CONFLICT DO NOTHING;
        IF FOUND THEN
            INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
            ON CONFLICT DO NOTHING;
        END IF;"""


def _rerun_capture(table: str, spec: tuple[str, str, str]) -> str:
    """Revision 5b0e71c4da92's rerun capture parameterized by compared column lists."""
    columns, ids, job_access = spec
    rows = _changed(columns)
    job = "delta.job_id"
    hides = _hides(job)

    def queue(source: str, withdraw: str) -> str:
        """Record affected ids with the given withdrawal predicate."""
        return f"""
        INSERT INTO public_analyze_pending (txid, source_id, withdraw)
        SELECT DISTINCT txid_current(), changed.id, {withdraw} FROM ({source}) delta
        CROSS JOIN LATERAL unnest(ARRAY[{ids}]) changed(id)
        WHERE changed.id IS NOT NULL ON CONFLICT DO NOTHING;
        IF FOUND THEN
            INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
            ON CONFLICT DO NOTHING;
        END IF;"""

    withdraw = {"INSERT": hides, "DELETE": "true", "UPDATE": "true"}
    body = {event: queue(rows[event], withdraw[event]) for event in rows}
    if table == "job_submissions":
        access = _changed(job_access)["UPDATE"]
        body["UPDATE"] = (
            queue(rows["UPDATE"], hides) + queue(access, "true") + _lost(access, hides)
        )
    if table == "trials":
        turned = f"delta.owner_only AND {_shared(job)}"
        body["INSERT"] += _lost(rows["INSERT"], turned)
        body["UPDATE"] += _lost(rows["UPDATE"], turned)
    return f"""CREATE OR REPLACE FUNCTION pa_{table}() RETURNS trigger
LANGUAGE plpgsql SET jit = off AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN {body["INSERT"]}
    ELSIF TG_OP = 'DELETE' THEN {body["DELETE"]}
    ELSE {body["UPDATE"]}
    END IF;
    RETURN NULL;
END $$"""


#: Revision e7a2c94d1b06's `settle_public_analyze()` body, frozen for downgrade.
_SETTLE_BEFORE = """CREATE OR REPLACE FUNCTION settle_public_analyze() RETURNS trigger
LANGUAGE plpgsql SET jit = off AS $$
DECLARE
    changed uuid[];
    withdraw_ids uuid[];
    rebuilt_ids uuid[];
BEGIN
    DELETE FROM public_analyze_markers WHERE txid = NEW.txid AND stage = NEW.stage;
    IF NEW.stage < 5 THEN
        INSERT INTO public_analyze_markers VALUES (NEW.txid, NEW.stage + 1)
        ON CONFLICT DO NOTHING;
        RETURN NULL;
    END IF;
    WITH events AS (
        DELETE FROM public_analyze_pending WHERE txid = NEW.txid
        RETURNING source_id, withdraw
    )
    SELECT COALESCE(array_agg(source_id), '{}'::uuid[]),
           COALESCE(array_agg(source_id) FILTER (WHERE withdraw), '{}'::uuid[])
    INTO changed, withdraw_ids FROM events;
    WITH events AS (
        DELETE FROM public_analyze_rebuilds WHERE txid = NEW.txid RETURNING source_id
    )
    SELECT COALESCE(array_agg(source_id), '{}'::uuid[]) INTO rebuilt_ids FROM events;
    changed := changed || rebuilt_ids;
    IF cardinality(changed) = 0 THEN RETURN NULL; END IF;
    PERFORM pg_advisory_xact_lock(1034, 1);
    WITH affected AS (
        SELECT i.board_id, i.source_id = ANY(withdraw_ids) AS withdraw,
               i.source_id = ANY(rebuilt_ids) AS rebuilt
        FROM public_analyze_inputs i
        WHERE i.source_id = ANY(changed)
        UNION ALL
        SELECT board_id, false, false FROM analyze_group_stats
        WHERE board_id = ANY(changed) OR benchmark_id = ANY(changed)
        UNION ALL
        SELECT board_id, false, false FROM analyze_model_stats
        WHERE board_id = ANY(changed) OR benchmark_id = ANY(changed)
    ), targets AS (
        SELECT board_id, bool_or(withdraw) AS withdraw, bool_or(rebuilt) AS rebuilt
        FROM affected GROUP BY board_id
    ), closed AS (
        DELETE FROM public_analyze_boards b USING targets t
        WHERE b.board_id = t.board_id AND (t.withdraw OR t.rebuilt)
        RETURNING b.board_id, b.key, b.benchmark_id, b.settings_id, b.group_id,
                  b.partition_id, b.is_default, t.withdraw
    ), stale AS (
        DELETE FROM public_analyze_states s USING targets t
        WHERE s.board_id = t.board_id AND (t.withdraw OR NOT s.waiting)
    ), waits AS (
        INSERT INTO public_analyze_states (board_id, key, benchmark_id, settings_id,
                                           group_id, partition_id, is_default, waiting)
        SELECT board_id, key, benchmark_id, settings_id, group_id, partition_id,
               is_default, true
        FROM closed WHERE NOT withdraw
        ON CONFLICT (board_id) DO NOTHING
    ), asked AS (
        INSERT INTO public_analyze_asks (board_id)
        SELECT board_id FROM targets
        ON CONFLICT (board_id) DO UPDATE SET generation = excluded.generation
        RETURNING WITH (OLD AS was) board_id, was.board_id IS NULL AS added
    )
    INSERT INTO public_analyze_access (board_id)
    SELECT t.board_id FROM targets t JOIN asked a USING (board_id)
    WHERE t.withdraw OR t.rebuilt OR a.added
    ON CONFLICT (board_id) DO UPDATE SET access = excluded.access;
    RETURN NULL;
END $$"""

#: Pass five extended with parallel authorized grants settlement and selective archive.
_SETTLE_AFTER = """CREATE OR REPLACE FUNCTION settle_public_analyze() RETURNS trigger
LANGUAGE plpgsql SET jit = off AS $$
DECLARE
    changed uuid[];
    withdraw_ids uuid[];
    rebuilt_ids uuid[];
    archived_ids uuid[];
BEGIN
    DELETE FROM public_analyze_markers WHERE txid = NEW.txid AND stage = NEW.stage;
    IF NEW.stage < 5 THEN
        INSERT INTO public_analyze_markers VALUES (NEW.txid, NEW.stage + 1)
        ON CONFLICT DO NOTHING;
        RETURN NULL;
    END IF;
    WITH events AS (
        DELETE FROM public_analyze_pending WHERE txid = NEW.txid
        RETURNING source_id, withdraw
    )
    SELECT COALESCE(array_agg(source_id), '{}'::uuid[]),
           COALESCE(array_agg(source_id) FILTER (WHERE withdraw), '{}'::uuid[])
    INTO changed, withdraw_ids FROM events;
    WITH events AS (
        DELETE FROM public_analyze_rebuilds WHERE txid = NEW.txid RETURNING source_id
    )
    SELECT COALESCE(array_agg(source_id), '{}'::uuid[]) INTO rebuilt_ids FROM events;
    WITH events AS (
        DELETE FROM public_analyze_archives WHERE txid = NEW.txid RETURNING source_id
    )
    SELECT COALESCE(array_agg(source_id), '{}'::uuid[]) INTO archived_ids FROM events;
    changed := changed || rebuilt_ids || archived_ids;
    IF cardinality(changed) = 0 THEN RETURN NULL; END IF;
    PERFORM pg_advisory_xact_lock(1034, 1);
    WITH affected AS (
        SELECT i.board_id, i.source_id = ANY(withdraw_ids) AS withdraw,
               i.source_id = ANY(rebuilt_ids) AS rebuilt,
               i.source_id = ANY(archived_ids) AS archived
        FROM public_analyze_inputs i
        WHERE i.source_id = ANY(changed)
        UNION ALL
        SELECT g.board_id, false, false, false FROM analyze_group_stats g
        JOIN custom_benchmarks cb USING (benchmark_id)
        WHERE cb.deletion_started_at IS NULL
          AND (g.board_id = ANY(changed) OR g.benchmark_id = ANY(changed))
        UNION ALL
        SELECT m.board_id, false, false, false FROM analyze_model_stats m
        JOIN custom_benchmarks cb USING (benchmark_id)
        WHERE cb.deletion_started_at IS NULL
          AND (m.board_id = ANY(changed) OR m.benchmark_id = ANY(changed))
    ), targets AS (
        SELECT board_id, bool_or(withdraw) AS withdraw,
               bool_or(rebuilt) AS rebuilt, bool_or(archived) AS archived
        FROM affected GROUP BY board_id
    ), closed AS (
        DELETE FROM public_analyze_boards b USING targets t
        WHERE b.board_id = t.board_id AND (t.withdraw OR t.archived OR t.rebuilt)
        RETURNING b.board_id, b.key, b.benchmark_id, b.settings_id, b.group_id,
                  b.partition_id, b.is_default, (t.withdraw OR t.archived) AS withdraw
    ), stale AS (
        DELETE FROM public_analyze_states s USING targets t
        WHERE s.board_id = t.board_id
          AND (t.withdraw OR t.archived OR NOT s.waiting)
    ), waits AS (
        INSERT INTO public_analyze_states (board_id, key, benchmark_id, settings_id,
                                           group_id, partition_id, is_default, waiting)
        SELECT board_id, key, benchmark_id, settings_id, group_id, partition_id,
               is_default, true
        FROM closed WHERE NOT withdraw
        ON CONFLICT (board_id) DO NOTHING
    ), closed_grants AS (
        DELETE FROM analyze_board_grants g USING targets t
        WHERE g.board_id = t.board_id
          AND (
              t.withdraw
              OR t.rebuilt
              OR (
                  t.archived
                  AND (
                      g.key LIKE 'member:%'
                      OR NOT (
                          g.owner_kind = 'benchmark'
                          AND g.owner_id = ANY(archived_ids)
                      )
                  )
              )
          )
        RETURNING g.board_id, g.key, g.priority, g.owner_kind, g.owner_id,
                  g.settings_id, g.group_id, g.partition_id, g.is_default,
                  (
                      t.withdraw
                      OR (
                          t.archived
                          AND (
                              g.key LIKE 'member:%'
                              OR NOT (
                                  g.owner_kind = 'benchmark'
                                  AND g.owner_id = ANY(archived_ids)
                              )
                          )
                      )
                  ) AS withdraw
    ), stale_grant_states AS (
        DELETE FROM analyze_board_states s USING targets t
        WHERE s.board_id = t.board_id
          AND (
              t.withdraw
              OR NOT s.waiting
              OR (
                  t.archived
                  AND (
                      s.key LIKE 'member:%'
                      OR NOT (
                          s.owner_kind = 'benchmark'
                          AND s.owner_id = ANY(archived_ids)
                      )
                  )
              )
          )
    ), grant_waits AS (
        INSERT INTO analyze_board_states (
            board_id, key, priority, owner_kind, owner_id,
            settings_id, group_id, partition_id, is_default, waiting
        )
        SELECT board_id, key, priority, owner_kind, owner_id,
               settings_id, group_id, partition_id, is_default, true
        FROM closed_grants WHERE NOT withdraw
        ON CONFLICT (board_id, key) DO NOTHING
    ), asked AS (
        INSERT INTO public_analyze_asks (board_id)
        SELECT board_id FROM targets
        ON CONFLICT (board_id) DO UPDATE SET generation = excluded.generation
        RETURNING WITH (OLD AS was) board_id, was.board_id IS NULL AS added
    )
    INSERT INTO public_analyze_access (board_id)
    SELECT t.board_id FROM targets t JOIN asked a USING (board_id)
    WHERE t.withdraw OR t.rebuilt OR t.archived OR a.added
    ON CONFLICT (board_id) DO UPDATE SET access = excluded.access;
    RETURN NULL;
END $$"""


def upgrade() -> None:
    """Create grant/state/archive tables, update pass-five functions, add triggers."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.create_table(
        "analyze_board_grants",
        sa.Column("board_id", sa.Uuid, primary_key=True),
        sa.Column("key", sa.Text, primary_key=True),
        sa.Column("priority", sa.SmallInteger, nullable=False),
        sa.Column("owner_kind", sa.Text, nullable=False),
        sa.Column("owner_id", sa.Uuid, nullable=False),
        sa.Column("settings_id", sa.Uuid),
        sa.Column("group_id", sa.Uuid),
        sa.Column("partition_id", sa.Text),
        sa.Column("is_default", sa.Boolean, nullable=False),
        sa.Column("computed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("judge_board_id", sa.Uuid),
        sa.Column("judge_computed_at", sa.DateTime(timezone=True)),
        sa.Column("status", JSONB, nullable=False),
    )
    op.create_index(
        "ix_analyze_board_grants_selection",
        "analyze_board_grants",
        [
            "owner_kind",
            "owner_id",
            "settings_id",
            "group_id",
            "partition_id",
            "priority",
            "key",
        ],
    )
    op.create_table(
        "analyze_board_states",
        sa.Column("board_id", sa.Uuid, primary_key=True),
        sa.Column("key", sa.Text, primary_key=True),
        sa.Column("priority", sa.SmallInteger, nullable=False),
        sa.Column("owner_kind", sa.Text, nullable=False),
        sa.Column("owner_id", sa.Uuid, nullable=False),
        sa.Column("settings_id", sa.Uuid),
        sa.Column("group_id", sa.Uuid),
        sa.Column("partition_id", sa.Text),
        sa.Column("is_default", sa.Boolean, nullable=False),
        sa.Column("waiting", sa.Boolean, nullable=False),
    )
    op.create_index(
        "ix_analyze_board_states_selection",
        "analyze_board_states",
        [
            "owner_kind",
            "owner_id",
            "settings_id",
            "group_id",
            "partition_id",
            "priority",
            "key",
        ],
    )
    op.create_table(
        "public_analyze_archives",
        sa.Column("txid", sa.BigInteger, primary_key=True),
        sa.Column("source_id", sa.Uuid, primary_key=True),
    )
    # bounded: function replacements lock no existing table.
    op.execute(_SETTLE_AFTER)
    # bounded: one function body.
    op.execute(_custom_benchmarks_after())
    for table, (_, after) in _UPDATED_SIMPLE.items():
        # bounded: one function body.
        op.execute(_simple_capture(table, *after))
    for table, spec in _RERUNS_AFTER.items():
        # bounded: one function body.
        op.execute(_rerun_capture(table, spec))
    for table, (columns, ids) in _NEW_HIDES.items():
        # bounded: one function body.
        op.execute(_simple_capture(table, columns, ids))
    # bounded: one function body.
    op.execute(_benchmark_shares_capture())
    for table in _NEW_TABLES:
        # bounded: DDL creating one statement trigger on the new access source.
        op.execute(
            f"CREATE TRIGGER pa_truncate_{table} AFTER TRUNCATE ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION pa_truncate()"
        )
        for event, transition in _TRANSITIONS.items():
            # bounded: DDL creating one statement trigger on the new access source.
            op.execute(
                f"CREATE TRIGGER pa_{event.lower()}_{table} "
                f"AFTER {event} ON {table} REFERENCING {transition} "
                f"FOR EACH STATEMENT EXECUTE FUNCTION pa_{table}()"
            )
    # bounded: one ask id per existing non-deleting non-public or denied-public board.
    op.execute("""INSERT INTO public_analyze_asks (board_id)
        SELECT m.board_id FROM (
            SELECT board_id, benchmark_id FROM analyze_group_stats
            UNION ALL SELECT board_id, benchmark_id FROM analyze_model_stats
        ) m JOIN custom_benchmarks b USING (benchmark_id)
        WHERE b.deletion_started_at IS NULL
          AND (
              NOT (b.visibility = 'public' AND b.archived_at IS NULL)
              OR EXISTS (
                  SELECT 1 FROM public_analyze_states s
                  WHERE s.board_id = m.board_id AND NOT s.waiting
              )
          )
        ON CONFLICT DO NOTHING""")


def downgrade() -> None:
    """Drop the new triggers and tables and restore all replaced pass-five bodies."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    for table in _NEW_TABLES:
        for event in (*_TRANSITIONS, "TRUNCATE"):
            # bounded: DDL dropping one named trigger installed by this revision.
            op.execute(f"DROP TRIGGER pa_{event.lower()}_{table} ON {table}")
        # bounded: DDL dropping one function installed by this revision.
        op.execute(f"DROP FUNCTION pa_{table}()")
    # bounded: restores exact prior function bodies.
    op.execute(_custom_benchmarks_before())
    for table, (before, _) in _UPDATED_SIMPLE.items():
        # bounded: one function body.
        op.execute(_simple_capture(table, *before))
    for table, spec in _RERUNS_BEFORE.items():
        # bounded: one function body.
        op.execute(_rerun_capture(table, spec))
    # bounded: one function body.
    op.execute(_SETTLE_BEFORE)
    op.drop_table("public_analyze_archives")
    op.drop_table("analyze_board_states")
    op.drop_table("analyze_board_grants")
