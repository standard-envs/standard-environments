"""In-transaction withdrawal, concurrency fencing, and flag triggers for stored dataset
rounds, plus `completed_rounds.latest_analysis_id` maintenance."""

from __future__ import annotations

#: Predicate matching `visibility.public_task_clause()` for a `tasks` alias.
PUBLIC_TASK = (
    "({t}.visibility = 'benchmark'"
    " OR ({t}.visibility = 'listed' AND {t}.state = 'accepted'))"
)

#: Predicate matching `visibility.job_evidence_allowed(None)` for `job_submissions`.
PRIVATE_JOB_CONFIG = (
    "(COALESCE(({j}.harbor_job_config->>'owner_only')::boolean, false)"
    " OR COALESCE(({j}.harbor_job_config->'skill_overlay'->>'owner_only')::boolean,"
    " false))"
)

#: Whether any trial in `s.trial_ids` is revoked (keeps `root_of_kept_regrade`).
TRIAL_DEPENDENCIES_REVOKED = (
    f"((SELECT count(*) FROM trials r WHERE r.trial_id = ANY(s.trial_ids) AND ("
    f"(r.job_id IS NOT NULL AND r.owner_only IS FALSE"
    f" AND NOT EXISTS (SELECT 1 FROM job_submissions j WHERE j.job_id = r.job_id"
    f" AND (j.purged_at IS NOT NULL OR {PRIVATE_JOB_CONFIG.format(j='j')}))"
    f" AND NOT EXISTS (SELECT 1 FROM draft_revision_runs dr WHERE dr.job_id = r.job_id)"
    f" AND EXISTS (SELECT 1 FROM tasks t WHERE t.task_id = r.task_id"
    f" AND t.generated_origin IS DISTINCT FROM 'unapproved' AND ("
    f"{PUBLIC_TASK.format(t='t')} OR EXISTS (SELECT 1 FROM task_run_returns trr"
    f" JOIN tasks p ON p.task_id = trr.parent_task_id"
    f" WHERE trr.fork_task_id = t.task_id AND p.visibility = 'benchmark'))))"
    f" OR EXISTS (SELECT 1 FROM trial_outcomes o WHERE o.trial_id = ANY(s.trial_ids)"
    f" AND o.trial_id <> r.trial_id AND o.root_trial_id = r.trial_id)))"
    f" < COALESCE(cardinality(s.trial_ids), 0))"
)

#: Whether any task in `s.gap_task_ids` lost public visibility.
GAP_TASKS_REVOKED = (
    f"(cardinality(s.gap_task_ids) > 0 AND EXISTS ("
    f"SELECT 1 FROM unnest(s.gap_task_ids) AS g(task_id) WHERE NOT EXISTS ("
    f"SELECT 1 FROM canonical_dataset_tasks m"
    f" JOIN tasks t ON t.task_id = m.task_id AND t.digest = m.task_digest"
    f" WHERE m.dataset_id = s.dataset_id AND m.task_id = g.task_id"
    f" AND {PUBLIC_TASK.format(t='t')})))"
)

#: Queue probes for stored-page tables (all tasks) and rounds headers (public tasks).
_PUBLIC_BY_FAMILY = (
    f"EXISTS (SELECT 1 FROM tasks t WHERE t.task_id = ANY(g.task_ids)"
    f" AND {PUBLIC_TASK.format(t='t')} AND EXISTS (SELECT 1 FROM score_refresh_queue q"
    " WHERE q.task_org = t.org AND q.task_name = t.name"
    " AND q.failed_at {failed} OFFSET 0))"
)
_ALL_BY_FAMILY = (
    "EXISTS (SELECT 1 FROM tasks t WHERE t.task_id = ANY(g.task_ids)"
    " AND EXISTS (SELECT 1 FROM score_refresh_queue q"
    " WHERE q.task_org = t.org AND q.task_name = t.name"
    " AND q.failed_at {failed} OFFSET 0))"
)
_MARKED = (
    "EXISTS (SELECT 1 FROM analyze_board_parts p"
    " WHERE p.board_id = g.board_id AND p.part = '[\"stale\"]')"
)
_PUBLIC_QUEUED = _PUBLIC_BY_FAMILY.format(failed="IS NULL")
_PUBLIC_STALE = _PUBLIC_BY_FAMILY.format(failed="IS NOT NULL")
_ALL_QUEUED = _ALL_BY_FAMILY.format(failed="IS NULL")
_ALL_STALE = _ALL_BY_FAMILY.format(failed="IS NOT NULL")
_STORED_PAGE_TABLES = (
    "analyze_group_stats",
    "analyze_model_stats",
    "analyze_dataset_model_stats",
    "analyze_dataset_stats",
)

#: Declarative trigger specs: `(fn_name, body, [(trigger_name, table, event_when)])`.
_ROW_TRIGGERS: tuple[tuple[str, str, tuple[tuple[str, str, str], ...]], ...] = (
    (
        "sdr_withdraw_tasks",
        "PERFORM queue_stored_dataset_rounds_pending('task', OLD.task_id);"
        " INSERT INTO stored_dataset_rounds_pending (txid, source, id)"
        " SELECT DISTINCT txid_current(), 'task', x.fork_task_id"
        " FROM task_run_returns x WHERE x.parent_task_id = OLD.task_id"
        " ON CONFLICT DO NOTHING;",
        (
            (
                "sdr_withdraw_tasks_update",
                "tasks",
                "AFTER UPDATE OF visibility, state, generated_origin, org, name,"
                f" version, digest ON tasks FOR EACH ROW WHEN ("
                f"({PUBLIC_TASK.format(t='OLD')} AND NOT {PUBLIC_TASK.format(t='NEW')})"
                " OR (OLD.generated_origin IS DISTINCT FROM 'unapproved'"
                " AND NEW.generated_origin = 'unapproved')"
                " OR OLD.org IS DISTINCT FROM NEW.org"
                " OR OLD.name IS DISTINCT FROM NEW.name"
                " OR OLD.version IS DISTINCT FROM NEW.version"
                " OR OLD.digest IS DISTINCT FROM NEW.digest)",
            ),
            (
                "sdr_withdraw_tasks_delete",
                "tasks",
                "AFTER DELETE ON tasks FOR EACH ROW",
            ),
        ),
    ),
    (
        "sdr_widen_tasks_flags",
        "PERFORM queue_stored_dataset_rounds_pending('task_flag', NEW.task_id);",
        (
            (
                "sdr_widen_tasks_flags",
                "tasks",
                "AFTER UPDATE OF visibility, state ON tasks FOR EACH ROW WHEN ("
                f"NOT {PUBLIC_TASK.format(t='OLD')} AND {PUBLIC_TASK.format(t='NEW')})",
            ),
        ),
    ),
    (
        "sdr_withdraw_jobs",
        "PERFORM queue_stored_dataset_rounds_pending("
        "'job', CASE WHEN TG_OP = 'DELETE' THEN OLD.job_id ELSE NEW.job_id END);",
        (
            (
                "sdr_withdraw_jobs_update",
                "job_submissions",
                "AFTER UPDATE OF purged_at, harbor_job_config ON job_submissions"
                " FOR EACH ROW WHEN ("
                "(OLD.purged_at IS NULL AND NEW.purged_at IS NOT NULL)"
                f" OR (NOT {PRIVATE_JOB_CONFIG.format(j='OLD')}"
                f" AND {PRIVATE_JOB_CONFIG.format(j='NEW')}))",
            ),
            (
                "sdr_withdraw_jobs_delete",
                "job_submissions",
                "AFTER DELETE ON job_submissions FOR EACH ROW",
            ),
        ),
    ),
    (
        "sdr_withdraw_trials",
        "PERFORM queue_stored_dataset_rounds_pending('trial', OLD.trial_id);"
        " PERFORM queue_stored_dataset_rounds_pending('task', OLD.task_id);",
        (
            (
                "sdr_withdraw_trials_update",
                "trials",
                "AFTER UPDATE OF owner_only, job_id, task_id, task_digest ON trials"
                " FOR EACH ROW WHEN ("
                "(OLD.owner_only IS FALSE AND NEW.owner_only IS TRUE)"
                " OR OLD.job_id IS DISTINCT FROM NEW.job_id"
                " OR OLD.task_id IS DISTINCT FROM NEW.task_id"
                " OR OLD.task_digest IS DISTINCT FROM NEW.task_digest)",
            ),
            (
                "sdr_withdraw_trials_delete",
                "trials",
                "AFTER DELETE ON trials FOR EACH ROW",
            ),
        ),
    ),
    (
        "sdr_withdraw_task_run_returns",
        "PERFORM queue_stored_dataset_rounds_pending('task', OLD.fork_task_id);"
        " PERFORM queue_stored_dataset_rounds_pending("
        "'family_task', OLD.parent_task_id);",
        (
            (
                "sdr_withdraw_task_run_returns",
                "task_run_returns",
                "AFTER UPDATE OR DELETE ON task_run_returns FOR EACH ROW",
            ),
        ),
    ),
    (
        "sdr_withdraw_draft_revision_runs",
        "PERFORM queue_stored_dataset_rounds_pending('job', NEW.job_id);",
        (
            (
                "sdr_withdraw_draft_revision_runs",
                "draft_revision_runs",
                "AFTER INSERT OR UPDATE OF job_id ON draft_revision_runs FOR EACH ROW",
            ),
        ),
    ),
    (
        "sdr_withdraw_canonical_dataset_tasks",
        "IF TG_OP = 'DELETE' THEN"
        " PERFORM queue_stored_dataset_rounds_pending('dataset', OLD.dataset_id);"
        " ELSIF TG_OP = 'INSERT' THEN"
        " PERFORM queue_stored_dataset_rounds_pending('dataset', NEW.dataset_id);"
        " ELSE PERFORM queue_stored_dataset_rounds_pending('dataset', OLD.dataset_id);"
        " PERFORM queue_stored_dataset_rounds_pending('dataset', NEW.dataset_id);"
        " END IF;",
        (
            (
                "sdr_withdraw_canonical_dataset_tasks",
                "canonical_dataset_tasks",
                "AFTER INSERT OR UPDATE OR DELETE ON canonical_dataset_tasks"
                " FOR EACH ROW",
            ),
        ),
    ),
    (
        "sdr_withdraw_definition_mark",
        "PERFORM queue_stored_dataset_rounds_pending('board', NEW.board_id);",
        (
            (
                "sdr_withdraw_definition_mark_insert",
                "analyze_board_parts",
                "AFTER INSERT ON analyze_board_parts FOR EACH ROW"
                " WHEN (NEW.part = '[\"stale\"]' AND NEW.value->>'why' = 'definition')",
            ),
            (
                "sdr_withdraw_definition_mark_update",
                "analyze_board_parts",
                "AFTER UPDATE OF value ON analyze_board_parts FOR EACH ROW"
                " WHEN (NEW.part = '[\"stale\"]' AND NEW.value->>'why' = 'definition'"
                " AND OLD.value->>'why' IS DISTINCT FROM 'definition')",
            ),
        ),
    ),
    (
        "live_leaderboard_published_change",
        "PERFORM pg_notify('ge_live_changes', 'leaderboard:' || NEW.dataset_id);",
        (
            (
                "live_leaderboard_published_change",
                "stored_dataset_rounds",
                "AFTER UPDATE OF published ON stored_dataset_rounds FOR EACH ROW"
                " WHEN (OLD.published IS DISTINCT FROM NEW.published)",
            ),
        ),
    ),
    (
        "trg_analyses_refresh_round_latest",
        "IF TG_OP = 'DELETE' THEN"
        " PERFORM refresh_completed_round_latest_analysis(OLD.round_id);"
        " ELSE IF TG_OP = 'UPDATE' AND OLD.round_id IS DISTINCT FROM NEW.round_id"
        " AND OLD.round_id IS NOT NULL THEN"
        " PERFORM refresh_completed_round_latest_analysis(OLD.round_id); END IF;"
        " IF NEW.round_id IS NOT NULL THEN"
        " PERFORM refresh_completed_round_latest_analysis(NEW.round_id); END IF;"
        " END IF;",
        (
            (
                "completed_rounds_latest_analysis_insert",
                "analyses",
                "AFTER INSERT ON analyses FOR EACH ROW"
                " WHEN (NEW.round_id IS NOT NULL AND NEW.status = 'ready'"
                " AND NOT NEW.owner_only)",
            ),
            (
                "completed_rounds_latest_analysis_update",
                "analyses",
                "AFTER UPDATE OF status, owner_only, round_id, round_revision,"
                " created_at ON analyses FOR EACH ROW WHEN ("
                "(NEW.round_id IS NOT NULL AND NEW.status = 'ready'"
                " AND NOT NEW.owner_only) OR (OLD.round_id IS NOT NULL"
                " AND OLD.status = 'ready' AND NOT OLD.owner_only))",
            ),
            (
                "completed_rounds_latest_analysis_delete",
                "analyses",
                "AFTER DELETE ON analyses FOR EACH ROW"
                " WHEN (OLD.round_id IS NOT NULL AND OLD.status = 'ready'"
                " AND NOT OLD.owner_only)",
            ),
        ),
    ),
)

QUEUE_FN = (
    "CREATE OR REPLACE FUNCTION queue_stored_dataset_rounds_pending("
    "p_source text, p_id uuid) RETURNS void LANGUAGE sql AS $$"
    " INSERT INTO stored_dataset_rounds_pending (txid, source, id)"
    " SELECT txid_current(), p_source, p_id WHERE p_id IS NOT NULL"
    " ON CONFLICT DO NOTHING $$"
)

LATEST_ANALYSIS_HELPER_FN = (
    "CREATE OR REPLACE FUNCTION refresh_completed_round_latest_analysis("
    "p_round_id uuid) RETURNS void LANGUAGE sql AS $$"
    " WITH picked AS (SELECT a.analysis_id FROM analyses a"
    " WHERE a.round_id = p_round_id AND a.status = 'ready' AND NOT a.owner_only"
    " ORDER BY a.round_revision DESC, a.created_at DESC, a.analysis_id DESC LIMIT 1)"
    " UPDATE completed_rounds c SET latest_analysis_id ="
    " (SELECT analysis_id FROM picked)"
    " WHERE c.round_id = p_round_id AND c.latest_analysis_id IS DISTINCT FROM"
    " (SELECT analysis_id FROM picked) $$"
)

#: Set-based deferred settlement locking headers in `ORDER BY s.dataset_id FOR UPDATE`
#: and never writing `analyze_board_parts`.
SETTLE_FN = f"""CREATE OR REPLACE FUNCTION settle_stored_dataset_rounds()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    v_has_task_change boolean;
    v_direct_datasets uuid[];
    v_withdrawal_datasets uuid[];
    v_affected uuid[];
BEGIN
    IF NOT EXISTS (SELECT 1 FROM stored_dataset_rounds_pending p
        WHERE p.txid = NEW.txid AND p.source = NEW.source AND p.id = NEW.id) THEN
        RETURN NULL;
    END IF;
    WITH taken AS (
        DELETE FROM stored_dataset_rounds_pending WHERE txid = NEW.txid
        RETURNING source, id
    ),
    queued_tasks AS (
        SELECT id AS task_id FROM taken WHERE source IN ('task', 'family_task')
        UNION SELECT r.task_id FROM trials r
            JOIN taken tk ON tk.source = 'trial' AND tk.id = r.trial_id
        UNION SELECT j.task_id FROM job_submissions j
            JOIN taken tk ON tk.source = 'job' AND tk.id = j.job_id
        UNION SELECT r.task_id FROM trials r
            JOIN taken tk ON tk.source = 'job' AND tk.id = r.job_id
    ),
    flag_tasks AS (SELECT id AS task_id FROM taken WHERE source = 'task_flag'),
    queued_trials AS (
        SELECT id AS trial_id FROM taken WHERE source = 'trial'
        UNION SELECT r.trial_id FROM trials r
            JOIN taken tk ON tk.source = 'job' AND tk.id = r.job_id
        UNION SELECT r.trial_id FROM trials r
            JOIN queued_tasks qt ON qt.task_id = r.task_id
    ),
    queued_families AS (
        SELECT DISTINCT t.org, t.name FROM tasks t
            JOIN queued_tasks qt ON qt.task_id = t.task_id
        UNION SELECT DISTINCT trr.parent_org AS org, trr.parent_name AS name
            FROM task_run_returns trr JOIN queued_tasks qt ON qt.task_id = trr.fork_task_id
    ),
    direct_ds AS (
        SELECT id AS dataset_id FROM taken WHERE source = 'dataset'
        UNION SELECT s.dataset_id FROM stored_dataset_rounds s
            JOIN taken tk ON tk.source = 'board' AND tk.id = s.board_id
    ),
    withdrawal_ds AS (
        SELECT dataset_id FROM direct_ds
        UNION SELECT DISTINCT m.dataset_id FROM canonical_dataset_tasks m
            JOIN tasks t ON t.task_id = m.task_id
            JOIN queued_families qf ON qf.org = t.org AND qf.name = t.name
        UNION SELECT s.dataset_id FROM stored_dataset_rounds s
            WHERE s.trial_ids && COALESCE((SELECT array_agg(trial_id) FROM queued_trials), '{{}}'::uuid[])
               OR s.gap_task_ids && COALESCE((SELECT array_agg(task_id) FROM queued_tasks), '{{}}'::uuid[])
               OR s.task_ids && COALESCE((SELECT array_agg(task_id) FROM queued_tasks), '{{}}'::uuid[])
    ),
    affected_ds AS (
        SELECT dataset_id FROM withdrawal_ds
        UNION SELECT s.dataset_id FROM stored_dataset_rounds s
            WHERE s.task_ids && COALESCE((SELECT array_agg(task_id) FROM flag_tasks), '{{}}'::uuid[])
    )
    SELECT
        EXISTS (SELECT 1 FROM taken WHERE source IN ('task', 'task_flag')),
        COALESCE((SELECT array_agg(DISTINCT dataset_id) FROM direct_ds), '{{}}'::uuid[]),
        COALESCE((SELECT array_agg(DISTINCT dataset_id) FROM withdrawal_ds), '{{}}'::uuid[]),
        COALESCE((SELECT array_agg(s.dataset_id ORDER BY s.dataset_id)
            FROM stored_dataset_rounds s WHERE s.dataset_id IN (SELECT dataset_id FROM affected_ds)), '{{}}'::uuid[])
    INTO v_has_task_change, v_direct_datasets, v_withdrawal_datasets, v_affected;
    IF cardinality(v_affected) = 0 THEN RETURN NULL; END IF;
    PERFORM 1 FROM stored_dataset_rounds s WHERE s.dataset_id = ANY(v_affected)
        ORDER BY s.dataset_id FOR UPDATE;
    UPDATE stored_dataset_rounds s SET
        withdrawal_seq = CASE WHEN s.dataset_id = ANY(v_withdrawal_datasets)
            THEN s.withdrawal_seq + 1 ELSE s.withdrawal_seq END,
        published = CASE
            WHEN s.dataset_id = ANY(v_direct_datasets) THEN false
            WHEN s.dataset_id = ANY(v_withdrawal_datasets) AND s.published
                 AND ({TRIAL_DEPENDENCIES_REVOKED} OR {GAP_TASKS_REVOKED}) THEN false
            ELSE s.published END,
        scores_updating = CASE WHEN v_has_task_change
            THEN ({_PUBLIC_QUEUED.replace("g.", "s.")} OR {_MARKED.replace("g.", "s.")})
            ELSE s.scores_updating END,
        scores_stale = CASE WHEN v_has_task_change
            THEN {_PUBLIC_STALE.replace("g.", "s.")} ELSE s.scores_stale END
    WHERE s.dataset_id = ANY(v_affected);
    RETURN NULL;
END;
$$"""  # noqa: E501

SETTLE_TRIGGER = (
    "CREATE CONSTRAINT TRIGGER stored_dataset_rounds_settle"
    " AFTER INSERT ON stored_dataset_rounds_pending DEFERRABLE INITIALLY DEFERRED"
    " FOR EACH ROW EXECUTE FUNCTION settle_stored_dataset_rounds()"
)


def flag_functions_sql(*, include_rounds: bool) -> tuple[str, str]:
    """Build `refresh_stored_page_flags` and `refresh_stored_page_mark_flag`,
    optionally updating `stored_dataset_rounds` in `dataset_id` order."""
    all_upd, pub_upd = f"{_ALL_QUEUED} OR {_MARKED}", f"{_PUBLIC_QUEUED} OR {_MARKED}"
    queue_parts = [
        f" UPDATE {t} g SET scores_updating = {all_upd}, scores_stale = {_ALL_STALE}"
        " WHERE g.task_ids && ARRAY(SELECT task_id FROM tasks WHERE tasks.org = v_org"
        " AND tasks.name = v_name) AND (g.scores_updating, g.scores_stale)"
        f" IS DISTINCT FROM ({all_upd}, {_ALL_STALE});"
        for t in _STORED_PAGE_TABLES
    ]
    mark_parts = [
        f" UPDATE {t} g SET scores_updating = {all_upd} WHERE g.board_id = v_board"
        f" AND g.scores_updating IS DISTINCT FROM ({all_upd});"
        for t in _STORED_PAGE_TABLES
    ]
    if include_rounds:
        queue_parts.append(
            " PERFORM 1 FROM stored_dataset_rounds s WHERE s.task_ids && ARRAY("
            "SELECT task_id FROM tasks WHERE tasks.org = v_org AND tasks.name = v_name)"
            " ORDER BY s.dataset_id FOR UPDATE;"
            f" UPDATE stored_dataset_rounds g SET scores_updating = {pub_upd},"
            f" scores_stale = {_PUBLIC_STALE} WHERE g.task_ids && ARRAY("
            "SELECT task_id FROM tasks WHERE tasks.org = v_org AND tasks.name = v_name)"
            " AND (g.scores_updating, g.scores_stale)"
            f" IS DISTINCT FROM ({pub_upd}, {_PUBLIC_STALE});"
        )
        mark_parts.append(
            " PERFORM 1 FROM stored_dataset_rounds s WHERE s.board_id = v_board"
            " ORDER BY s.dataset_id FOR UPDATE;"
            f" UPDATE stored_dataset_rounds g SET scores_updating = {pub_upd}"
            " WHERE g.board_id = v_board"
            f" AND g.scores_updating IS DISTINCT FROM ({pub_upd});"
        )
    return (
        "CREATE OR REPLACE FUNCTION refresh_stored_page_flags() RETURNS trigger"
        " LANGUAGE plpgsql AS $$ DECLARE v_org text; v_name text; BEGIN"
        " IF TG_OP = 'DELETE' THEN v_org := OLD.task_org; v_name := OLD.task_name;"
        " ELSE v_org := NEW.task_org; v_name := NEW.task_name; END IF;\n"
        + "\n".join(queue_parts)
        + "\n RETURN NULL; END $$;",
        "CREATE OR REPLACE FUNCTION refresh_stored_page_mark_flag() RETURNS trigger"
        " LANGUAGE plpgsql AS $$ DECLARE v_board uuid; BEGIN"
        " IF TG_OP = 'DELETE' THEN v_board := OLD.board_id;"
        " ELSE v_board := NEW.board_id; END IF;\n"
        + "\n".join(mark_parts)
        + "\n RETURN NULL; END $$;",
    )


BACKFILL_LATEST_ANALYSIS = (
    "UPDATE completed_rounds c SET latest_analysis_id = sub.analysis_id FROM ("
    "SELECT DISTINCT ON (a.round_id) a.round_id, a.analysis_id FROM analyses a"
    " WHERE a.round_id IS NOT NULL AND a.status = 'ready' AND NOT a.owner_only"
    " ORDER BY a.round_id, a.round_revision DESC, a.created_at DESC, a.analysis_id DESC"
    ") sub WHERE c.round_id = sub.round_id"
    " AND c.latest_analysis_id IS DISTINCT FROM sub.analysis_id"
)

BACKFILL_STORED_ROUNDS = (
    "UPDATE stored_dataset_rounds s SET"
    " complete_round_count = COALESCE((SELECT count(*)::integer"
    " FROM stored_dataset_round_rows r"
    " WHERE r.dataset_id = s.dataset_id AND r.complete), 0),"
    " gap_task_ids = COALESCE((SELECT array_agg(DISTINCT m.task_id ORDER BY m.task_id)"
    " FROM stored_dataset_round_rows r JOIN canonical_dataset_tasks m"
    " ON m.dataset_id = r.dataset_id AND m.ordinal = ANY(r.missing_ordinals)"
    " JOIN tasks t ON t.task_id = m.task_id AND t.digest = m.task_digest"
    " WHERE r.dataset_id = s.dataset_id AND NOT r.complete"
    f" AND {PUBLIC_TASK.format(t='t')}),"
    " '{}'::uuid[]),"
    f" scores_updating = ({_PUBLIC_QUEUED.replace('g.', 's.')}"
    f" OR {_MARKED.replace('g.', 's.')}),"
    f" scores_stale = {_PUBLIC_STALE.replace('g.', 's.')},"
    " published = (s.stored_at IS NOT NULL AND s.task_count IS NOT NULL"
    " AND NOT EXISTS (SELECT 1 FROM analyze_board_parts p WHERE p.board_id = s.board_id"
    " AND p.part = '[\"stale\"]' AND p.value->>'why' = 'definition')"
    f" AND NOT {TRIAL_DEPENDENCIES_REVOKED})"
)


def withdrawal_sql() -> tuple[str, ...]:
    """Every function and trigger DDL statement installing commit-time withdrawal,
    score flags, publish notifications, and latest-analysis maintenance."""
    statements: list[str] = [
        QUEUE_FN,
        LATEST_ANALYSIS_HELPER_FN,
        SETTLE_FN,
        SETTLE_TRIGGER,
    ]
    for fn_name, body, triggers in _ROW_TRIGGERS:
        statements.append(
            f"CREATE OR REPLACE FUNCTION {fn_name}() RETURNS trigger"
            f" LANGUAGE plpgsql AS $$ BEGIN {body} RETURN NULL; END; $$"
        )
        for trg_name, _table, event_when in triggers:
            statements.append(
                f"CREATE TRIGGER {trg_name} {event_when} EXECUTE FUNCTION {fn_name}()"
            )
    statements.extend(flag_functions_sql(include_rounds=True))
    return tuple(statements)


def withdrawal_downgrade_sql() -> tuple[str, ...]:
    """Every DDL statement restoring prior flag functions and dropping all triggers
    and functions added by `withdrawal_sql`."""
    statements: list[str] = [*flag_functions_sql(include_rounds=False)]
    for fn_name, _body, triggers in reversed(_ROW_TRIGGERS):
        for trg_name, table, _event_when in reversed(triggers):
            statements.append(f"DROP TRIGGER IF EXISTS {trg_name} ON {table}")
        statements.append(f"DROP FUNCTION IF EXISTS {fn_name}()")
    statements.extend(
        (
            "DROP TRIGGER IF EXISTS stored_dataset_rounds_settle"
            " ON stored_dataset_rounds_pending",
            "DROP FUNCTION IF EXISTS settle_stored_dataset_rounds()",
            "DROP FUNCTION IF EXISTS refresh_completed_round_latest_analysis(uuid)",
            "DROP FUNCTION IF EXISTS queue_stored_dataset_rounds_pending(text, uuid)",
        )
    )
    return tuple(statements)
