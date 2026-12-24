"""Leave a waiting public Analyze outcome where a regrade or rebuild moves a board
(STA-1034, ADR-0061)."""

import sqlalchemy as sa
from alembic import op

revision = "5b0e71c4da92"
down_revision = "9d3e5b7a41c8"
branch_labels = None
depends_on = None

#: Revision 1034ad5e001a's compared fields and emitted ids, frozen, for the sources
#: whose rows can be a public regrade's or run-group re-run's.
_RERUNS = {
    "job_submissions": (
        "job_id, task_id, retry_of_trial_id, source_agent_job_id, retry_of_job_id, "
        "grading_purpose, purged_at, submitted_at, status, source_evidence_digest, "
        "retained_output_ref, harbor_job_config->'owner_only' AS private, "
        "harbor_job_config->'skill_overlay'->'owner_only' AS skill_private",
        "job_id, retry_of_trial_id",
    ),
    "trials": (
        "trial_id, job_id, task_id, task_digest, owner_only",
        "trial_id, job_id",
    ),
    "trial_rewards": ("trial_id, dimension, status", "trial_id"),
    "run_group_attempt_executions": (
        "group_id, job_id, task_id",
        "group_id, job_id",
    ),
}
#: The same for the stored boards, which only a rebuild writes.
_REBUILDS = {
    "analyze_group_stats": (
        "board_id, benchmark_id, group_id, partition_id, computed_at, "
        "trial_ids, run_group_ids, task_ids, is_default",
        "board_id, md5(benchmark_id::text || '/' || group_id::text)::uuid",
    ),
    "analyze_model_stats": (
        "board_id, benchmark_id, settings_id, computed_at, "
        "trial_ids, run_group_ids, task_ids",
        "board_id",
    ),
    "analyze_judge_stats": (
        "board_id, benchmark_id, computed_at, trial_ids, run_group_ids",
        "board_id, md5('judge/' || benchmark_id::text)::uuid",
    ),
    "analyze_board_parts": (
        "board_id, part, digest, CASE WHEN part = '[\"stale\"]' "
        "THEN value->>'why' END AS reason",
        "board_id",
    ),
}
_SOURCES = {**_RERUNS, **_REBUILDS}
#: The fields of a job that its status steps leave alone.
_JOB_ACCESS = (
    "job_id, task_id, retry_of_trial_id, source_agent_job_id, retry_of_job_id, "
    "grading_purpose, purged_at, harbor_job_config->'owner_only' AS private, "
    "harbor_job_config->'skill_overlay'->'owner_only' AS skill_private"
)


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
    """Whether a changed row withdraws: always, unless *job* is such a job and none of
    its trials is owner-only."""
    return f"""(NOT {_shared(job)} OR EXISTS (
            SELECT 1 FROM trials o WHERE o.job_id = {job} AND o.owner_only))"""


def _lost(rows: str, where: str) -> str:
    """Withdraw through the regraded trial and the run group of each of *rows*' jobs: a
    board keeps its charts when the job is saved, before it watches the job itself."""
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


def _queue(table: str, rows: str, withdraw: str | None) -> str:
    """Record *rows*' ids, a rebuild's in its own table when *withdraw* is None."""
    ids = _SOURCES[table][1]
    into, bit = (
        ("public_analyze_rebuilds (txid, source_id)", "")
        if withdraw is None
        else ("public_analyze_pending (txid, source_id, withdraw)", f", {withdraw}")
    )
    return f"""
        INSERT INTO {into}
        SELECT DISTINCT txid_current(), changed.id{bit} FROM ({rows}) delta
        CROSS JOIN LATERAL unnest(ARRAY[{ids}]) changed(id)
        WHERE changed.id IS NOT NULL ON CONFLICT DO NOTHING;
        IF FOUND THEN
            INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
            ON CONFLICT DO NOTHING;
        END IF;"""


def _changed(columns: str, where: str = "") -> dict[str, str]:
    """Each event's rows whose *columns* changed, old and new."""
    old = f"SELECT {columns} FROM removed {where}"
    new = f"SELECT {columns} FROM inserted {where}"
    both = f"({old} EXCEPT ALL {new}) UNION ALL ({new} EXCEPT ALL {old})"
    return {"INSERT": new, "DELETE": old, "UPDATE": both}


def _function(table: str, body: dict[str, str]) -> str:
    """One source's capture with a branch per event."""
    return f"""CREATE OR REPLACE FUNCTION pa_{table}() RETURNS trigger
LANGUAGE plpgsql SET jit = off AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN {body["INSERT"]}
    ELSIF TG_OP = 'DELETE' THEN {body["DELETE"]}
    ELSE {body["UPDATE"]}
    END IF;
    RETURN NULL;
END $$"""


def _rerun_capture(table: str) -> str:
    """Keep the answer for a public regrade's or re-run's rows, else withdraw it."""
    rows = _changed(_SOURCES[table][0])
    job = "delta.job_id"
    if table == "trial_rewards":
        job = "(SELECT t.job_id FROM trials t WHERE t.trial_id = delta.trial_id)"
    hides = _hides(job)
    withdraw = {"INSERT": hides, "DELETE": "true", "UPDATE": "true"}
    if table == "trial_rewards":
        withdraw = dict.fromkeys(rows, hides)
    body = {event: _queue(table, rows[event], withdraw[event]) for event in rows}
    if table == "job_submissions":
        # A status step keeps the answer; a change to any other field withdraws it.
        access = _changed(_JOB_ACCESS)["UPDATE"]
        body["UPDATE"] = (
            _queue(table, rows["UPDATE"], hides)
            + _queue(table, access, "true")
            + _lost(access, hides)
        )
    if table == "trials":
        # Only the trial that hides a job no one had hidden yet, so a private job's own
        # trials withdraw nothing more.
        turned = f"delta.owner_only AND {_shared(job)}"
        body["INSERT"] += _lost(rows["INSERT"], turned)
        body["UPDATE"] += _lost(rows["UPDATE"], turned)
    return _function(table, body)


def _rebuild_capture(table: str) -> str:
    """Record a stored board's change as a rebuild; a mark alone only asks again."""
    columns = _SOURCES[table][0]
    if table != "analyze_board_parts":
        rows = _changed(columns)
        return _function(table, {e: _queue(table, rows[e], None) for e in rows})
    mark = _changed(columns, """WHERE part = '["stale"]'""")
    parts = _changed(
        columns,
        """WHERE part <> '["stale"]' AND part NOT LIKE '["pageEvidence"%'""",
    )
    return _function(
        table,
        {
            e: _queue(table, mark[e], "false") + _queue(table, parts[e], None)
            for e in mark
        },
    )


#: Access withdraws an answer and its waiting outcome; a rebuild alone swaps the answer
#: for a waiting outcome, which later status changes and rebuilds leave in place.
#: Review finding (a denied row beside the answer blocks the insert) shown invalid: the
#: worker writes one and deletes the other, and a wait is added only as its answer goes.
_AFTER = """CREATE OR REPLACE FUNCTION settle_public_analyze() RETURNS trigger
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
    )
    INSERT INTO public_analyze_asks (board_id)
    SELECT board_id FROM targets
    ON CONFLICT (board_id) DO UPDATE SET generation = excluded.generation;
    RETURN NULL;
END $$"""

#: Revision 1e2ab0933b2e's `settle_public_analyze()` body, frozen.
_BEFORE = """CREATE OR REPLACE FUNCTION settle_public_analyze() RETURNS trigger
LANGUAGE plpgsql SET jit = off AS $$
DECLARE
    changed uuid[];
    withdraw_ids uuid[];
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
    SELECT array_agg(source_id),
           COALESCE(array_agg(source_id) FILTER (WHERE withdraw), '{}'::uuid[])
    INTO changed, withdraw_ids FROM events;
    IF changed IS NULL THEN RETURN NULL; END IF;
    PERFORM pg_advisory_xact_lock(1034, 1);
    WITH affected AS (
        SELECT i.board_id, i.source_id = ANY(withdraw_ids) AS withdraw
        FROM public_analyze_inputs i
        WHERE i.source_id = ANY(changed)
        UNION ALL
        SELECT board_id, false FROM analyze_group_stats
        WHERE board_id = ANY(changed) OR benchmark_id = ANY(changed)
        UNION ALL
        SELECT board_id, false FROM analyze_model_stats
        WHERE board_id = ANY(changed) OR benchmark_id = ANY(changed)
    ), targets AS (
        SELECT board_id, bool_or(withdraw) AS withdraw FROM affected GROUP BY board_id
    ), closed AS (
        DELETE FROM public_analyze_boards b USING targets t
        WHERE b.board_id = t.board_id AND t.withdraw
    ), stale AS (
        DELETE FROM public_analyze_states s USING targets t
        WHERE s.board_id = t.board_id
    )
    INSERT INTO public_analyze_asks (board_id)
    SELECT board_id FROM targets
    ON CONFLICT (board_id) DO UPDATE SET generation = excluded.generation;
    RETURN NULL;
END $$"""


def _capture_before(table: str) -> str:
    """Revision 1034ad5e001a's `_capture` for *table*, frozen."""
    columns, ids = _SOURCES[table]
    withdraw = "true"
    predicate = ""
    if table == "analyze_board_parts":
        withdraw = """part <> '["stale"]'"""
        predicate = """WHERE part NOT LIKE '["pageEvidence"%'"""
    rows = _changed(columns, predicate)

    def queue(source: str) -> str:
        """Only the ids and withdrawal bit leave the transition tables."""
        return f"""
        INSERT INTO public_analyze_pending (txid, source_id, withdraw)
        SELECT DISTINCT txid_current(), changed.id, {withdraw} FROM ({source}) delta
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


def upgrade() -> None:
    """Add the private rebuild queue, then swap the bodies that write and drain it."""
    op.create_table(
        "public_analyze_rebuilds",
        sa.Column("txid", sa.BigInteger, primary_key=True),
        sa.Column("source_id", sa.Uuid, primary_key=True),
    )
    # bounded: nine function bodies, no rows read and no existing table locked.
    op.execute(_AFTER)
    for table in _RERUNS:
        # bounded: one function body.
        op.execute(_rerun_capture(table))
    for table in _REBUILDS:
        # bounded: one function body.
        op.execute(_rebuild_capture(table))


def downgrade() -> None:
    """Restore the nine bodies, then drop the queue nothing writes any more."""
    for table in _SOURCES:
        # bounded: one function body.
        op.execute(_capture_before(table))
    # bounded: one function body.
    op.execute(_BEFORE)
    op.drop_table("public_analyze_rebuilds")
