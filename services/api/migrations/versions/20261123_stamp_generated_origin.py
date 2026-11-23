"""Stamp tasks.generated_origin and preserve its guards during the read cutover.
Revision ID: d1a7c3e59b24. Revises: 5e7a1c9d2b4f."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d1a7c3e59b24"
down_revision: str | None = "5e7a1c9d2b4f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KIND = "generated_origin IS NULL OR generated_origin IN ('approved', 'unapproved')"
_MARK = "NULL is never generated; approved and unapproved both keep today's refusals."

# October's guard_skill2env_task, same body, so a downgrade puts that function back.
_OCTOBER_TASK = """
CREATE OR REPLACE FUNCTION guard_skill2env_task() RETURNS trigger
    LANGUAGE plpgsql AS $$
DECLARE parent skill2env_task_origins; successor tasks; blocked boolean;
BEGIN
  IF TG_OP = 'INSERT' THEN
    SELECT origin.* INTO parent FROM skill2env_task_origins origin JOIN tasks t
    ON t.task_id=origin.task_id
      WHERE t.digest=NEW.forked_from_digest OR
      (t.org=NEW.org AND t.name=NEW.name AND t.version < NEW.version)
      ORDER BY t.version DESC LIMIT 1;
    IF parent.task_id IS NULL AND NEW.source_draft_revision_id IS NOT NULL THEN
      SELECT origin.* INTO parent FROM skill2env_task_origins origin JOIN
    task_drafts d ON d.base_task_id=origin.task_id
      JOIN draft_revisions r ON r.draft_id=d.draft_id WHERE
    r.revision_id=NEW.source_draft_revision_id LIMIT 1;
    END IF;
    IF parent.task_id IS NOT NULL THEN
      IF NEW.visibility <> 'private' OR NEW.state = 'accepted' THEN RAISE
    EXCEPTION 'Skill2Env publication requires security approval'; END IF;
      INSERT INTO
    skill2env_task_origins(task_id,digest,generation_id,source_task_id)
        VALUES(NEW.task_id,NEW.digest,parent.generation_id,parent.task_id);
    END IF;
  ELSE
    IF NEW.superseded_by_task_id IS DISTINCT FROM OLD.superseded_by_task_id
      AND NEW.superseded_by_task_id IS NOT NULL THEN
      SELECT * INTO parent FROM skill2env_task_origins WHERE task_id=NEW.task_id;
      IF parent.task_id IS NOT NULL THEN
        SELECT * INTO successor FROM tasks
          WHERE task_id=NEW.superseded_by_task_id FOR UPDATE;
        IF successor.visibility <> 'private' OR successor.state = 'accepted' THEN
          RAISE EXCEPTION 'Skill2Env publication requires security approval';
        END IF;
        INSERT INTO skill2env_task_origins
          (task_id,digest,generation_id,source_task_id)
          VALUES(successor.task_id,successor.digest,parent.generation_id,parent.task_id)
          ON CONFLICT(task_id) DO NOTHING;
      END IF;
    END IF;
    SELECT EXISTS(SELECT 1 FROM skill2env_task_origins WHERE task_id=NEW.task_id
    AND security_approved_at IS NULL) INTO blocked;
    IF blocked AND (NEW.visibility <> 'private' OR NEW.state = 'accepted') THEN
    RAISE EXCEPTION 'Skill2Env publication requires security approval'; END IF;
  END IF;
  RETURN NEW;
END $$"""

_OCTOBER_TASK_TRIGGER = """
CREATE TRIGGER trg_skill2env_task AFTER INSERT OR UPDATE ON tasks FOR EACH ROW
    EXECUTE FUNCTION guard_skill2env_task()"""

_OCTOBER_EXPOSURE = """
CREATE OR REPLACE FUNCTION guard_skill2env_exposure() RETURNS trigger
    LANGUAGE plpgsql AS $$
BEGIN
  IF EXISTS(SELECT 1 FROM skill2env_task_origins WHERE task_id=NEW.task_id AND
    security_approved_at IS NULL) THEN
    RAISE EXCEPTION 'Skill2Env publication requires security approval';
  END IF;
  RETURN NEW;
END $$"""

_TASK_GUARD = """
CREATE OR REPLACE FUNCTION guard_skill2env_task() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    parent skill2env_task_origins;
    successor tasks;
    marked_task_id uuid;
    mark text;
    previous_mark_task text;
BEGIN
    -- The conversion API removed in #2571 was the only direct origin writer.
    -- The deployed code has no writer for an existing origin's approval.
    IF TG_OP = 'INSERT' THEN
        SELECT origin.* INTO parent FROM skill2env_task_origins origin JOIN tasks t
        ON t.task_id=origin.task_id
          WHERE t.digest=NEW.forked_from_digest OR
          (t.org=NEW.org AND t.name=NEW.name AND t.version < NEW.version)
          ORDER BY t.version DESC LIMIT 1;
        IF parent.task_id IS NULL AND NEW.source_draft_revision_id IS NOT NULL THEN
            SELECT origin.* INTO parent FROM skill2env_task_origins origin JOIN
            task_drafts d ON d.base_task_id=origin.task_id
            JOIN draft_revisions r ON r.draft_id=d.draft_id
            WHERE r.revision_id=NEW.source_draft_revision_id LIMIT 1;
        END IF;
        IF parent.task_id IS NOT NULL THEN
            IF NEW.visibility <> 'private' OR NEW.state = 'accepted' THEN
                RAISE EXCEPTION 'Skill2Env publication requires security approval';
            END IF;
            INSERT INTO skill2env_task_origins
                (task_id, digest, generation_id, source_task_id)
                VALUES (NEW.task_id, NEW.digest, parent.generation_id, parent.task_id)
                RETURNING task_id INTO marked_task_id;
            mark := 'unapproved';
        END IF;
    ELSE
        IF NEW.superseded_by_task_id IS DISTINCT FROM OLD.superseded_by_task_id
            AND NEW.superseded_by_task_id IS NOT NULL THEN
            SELECT * INTO parent FROM skill2env_task_origins WHERE task_id=NEW.task_id;
            IF parent.task_id IS NOT NULL THEN
                SELECT * INTO successor FROM tasks
                    WHERE task_id=NEW.superseded_by_task_id FOR UPDATE;
                IF successor.visibility <> 'private'
                    OR successor.state = 'accepted' THEN
                    RAISE EXCEPTION 'Skill2Env publication requires security approval';
                END IF;
                INSERT INTO skill2env_task_origins
                    (task_id, digest, generation_id, source_task_id)
                    VALUES (
                        successor.task_id, successor.digest, parent.generation_id,
                        parent.task_id
                    )
                    ON CONFLICT (task_id) DO NOTHING;
                SELECT task_id, CASE WHEN security_approved_at IS NULL
                    THEN 'unapproved' ELSE 'approved' END
                    INTO marked_task_id, mark
                    FROM skill2env_task_origins WHERE task_id = successor.task_id;
            END IF;
        END IF;
        -- The backfill and both lineage branches set the mark before exposure.
        IF NEW.generated_origin = 'unapproved'
            AND (NEW.visibility <> 'private' OR NEW.state = 'accepted') THEN
            RAISE EXCEPTION 'Skill2Env publication requires security approval';
        END IF;
    END IF;
    IF marked_task_id IS NOT NULL THEN
        -- Exclude exactly this nested mark write from the task guard's trigger.
        previous_mark_task := current_setting('ge.skill2env_mark_task', true);
        PERFORM set_config('ge.skill2env_mark_task', marked_task_id::text, true);
        UPDATE tasks SET generated_origin = mark
            WHERE task_id = marked_task_id AND generated_origin IS DISTINCT FROM mark;
        PERFORM set_config(
            'ge.skill2env_mark_task', coalesce(previous_mark_task, ''), true
        );
    END IF;
    RETURN NEW;
END $$"""

_TASK_TRIGGER = """
CREATE TRIGGER trg_skill2env_task AFTER INSERT OR UPDATE ON tasks FOR EACH ROW
    WHEN (
        pg_trigger_depth() = 0
        OR current_setting('ge.skill2env_mark_task', true)
            IS DISTINCT FROM NEW.task_id::text
    )
    EXECUTE FUNCTION guard_skill2env_task()"""

_EXPOSURE_GUARD = """
CREATE OR REPLACE FUNCTION guard_skill2env_exposure() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM tasks
        WHERE task_id = NEW.task_id AND generated_origin = 'unapproved'
    ) THEN
        RAISE EXCEPTION 'Skill2Env publication requires security approval';
    END IF;
    RETURN NEW;
END $$"""

_STAMP = """
WITH stamped AS (
    UPDATE tasks t SET generated_origin =
        CASE WHEN o.security_approved_at IS NULL THEN 'unapproved' ELSE 'approved' END
    FROM skill2env_task_origins o WHERE o.task_id = t.task_id
    RETURNING 1
)
SELECT count(*) FROM stamped
"""


# The lineage walk and task and origin seeds are frozen from the November asks.
_LINEAGE_STEP = """
    SELECT s.retry_of_job_id FROM job_submissions s WHERE s.job_id = walked.job_id
    UNION ALL SELECT s.source_agent_job_id FROM job_submissions s
        WHERE s.job_id = walked.job_id
    UNION ALL SELECT t.job_id FROM job_submissions s
        JOIN trials t ON t.trial_id = s.retry_of_trial_id WHERE s.job_id = walked.job_id
    UNION ALL SELECT s.job_id FROM job_submissions s
        WHERE s.retry_of_job_id = walked.job_id
    UNION ALL SELECT s.job_id FROM job_submissions s
        WHERE s.source_agent_job_id = walked.job_id
    UNION ALL SELECT s.job_id FROM trials t
        JOIN job_submissions s ON s.retry_of_trial_id = t.trial_id
        WHERE t.job_id = walked.job_id
    UNION ALL SELECT a.predecessor_job_id FROM run_group_attempt_executions a
        WHERE a.job_id = walked.job_id
    UNION ALL SELECT peer.job_id FROM run_group_attempt_executions a
        JOIN run_group_attempt_executions peer ON peer.slot_id = a.slot_id
        WHERE a.job_id = walked.job_id"""
_GROUP_JOBS = """SELECT m.job_id FROM run_group_jobs m WHERE m.group_id = {group}
    UNION SELECT a.job_id FROM run_group_attempt_executions a
        WHERE a.group_id = {group}"""
#: A task's runs: the submissions naming it, and the imported runs naming none whose
#: trial does, as the calculator reads the task through the trial (`Trial.task_id`).
_TASK_RUNS = """SELECT s.job_id FROM job_submissions s WHERE s.task_id = {task}
    UNION SELECT t.job_id FROM trials t WHERE t.task_id = {task}"""
#: A generated task keys its own runs and every run in a group holding it.
_ORIGIN_RUNS = f"""{_TASK_RUNS.format(task="{r}.task_id")}
        UNION SELECT g.job_id FROM run_group_tasks t
        CROSS JOIN LATERAL ({_GROUP_JOBS.format(group="t.group_id")}) g
        WHERE t.task_id = {{r}}.task_id"""
#: Runs of every version of a task family and of the forks returned to it: what
#: `run_family` counts for a dataset pin and a `family:` key.
_FAMILY_RUNS = f"""SELECT x.job_id FROM tasks v
        CROSS JOIN LATERAL ({_TASK_RUNS.format(task="v.task_id")}) x
        WHERE v.org = {{org}} AND v.name = {{name}}
    UNION SELECT x.job_id FROM task_run_returns f
        CROSS JOIN LATERAL ({_TASK_RUNS.format(task="f.fork_task_id")}) x
        WHERE f.parent_org = {{org}} AND f.parent_name = {{name}}"""
#: Runs of a task and of every task forked from it by digest, which take its reward
#: map row (`reward_keys`), started from the written row's own digest.
_FORK_RUNS = f"""SELECT forked.job_id FROM (WITH RECURSIVE forks(task_id, digest) AS (
            SELECT {{task}}, {{digest}}
            UNION SELECT c.task_id, c.digest FROM forks
                JOIN tasks c ON c.forked_from_digest = forks.digest
        ) SELECT x.job_id FROM forks
            CROSS JOIN LATERAL ({_TASK_RUNS.format(task="forks.task_id")}) x) forked"""
_TASK_LINE = f"""{_FAMILY_RUNS.format(org="{p}.org", name="{p}.name")}
        UNION {_FORK_RUNS.format(task="{p}.task_id", digest="{p}.digest")}"""
_TASK_COLUMNS = (
    "digest",
    "forked_from_digest",
    "name",
    "org",
    "state",
    "title",
    "version",
    "visibility",
)


def _walk(seeds: str) -> str:
    """Ask for every run *seeds* selects and every run its steps reach, at once and once
    per run in the commit: a share follows a lineage down, a regrade moves it up."""
    return f"""WITH RECURSIVE lineage(job_id) AS (
        SELECT seed.job_id FROM ({seeds}) AS seed(job_id)
        UNION
        SELECT step.job_id FROM lineage walked
        CROSS JOIN LATERAL ({_LINEAGE_STEP}) AS step(job_id)
        WHERE step.job_id IS NOT NULL
    )
    INSERT INTO run_list_asks (job_id)
    SELECT job_id FROM lineage WHERE job_id IS NOT NULL
    ON CONFLICT (job_id, asked_in) DO NOTHING"""


def tasks_ask_sql(*, marked: bool) -> str:
    """Build the frozen tasks ask before or after the mark is watched."""
    each = """SELECT asked.job_id FROM {rows} r
        CROSS JOIN LATERAL ({seeds}) AS asked(job_id)"""
    task_seeds = _TASK_LINE.format(p="r")
    old, new = "ask_old_rows", "ask_new_rows"

    def moved(rows: str, side: str, other: str, columns: tuple[str, ...]) -> str:
        """Rows with no twin sharing the task key and the compared columns."""
        theirs = ", ".join(f"twin.{column}" for column in columns)
        mine = ", ".join(f"{side}.{column}" for column in columns)
        return f"""(SELECT {side}.* FROM {rows} {side} WHERE NOT EXISTS (
        SELECT 1 FROM {other} twin WHERE twin.task_id = {side}.task_id
            AND ROW({theirs}) IS NOT DISTINCT FROM ROW({mine})))"""

    def changed(seeds: str, columns: tuple[str, ...]) -> str:
        """Ask from both sides of a changed row using the given seeds."""
        before = each.format(rows=moved(old, "o", new, columns), seeds=seeds)
        after = each.format(rows=moved(new, "n", old, columns), seeds=seeds)
        return f"{before}\n        UNION {after}"

    update_seeds = changed(task_seeds, _TASK_COLUMNS)
    if marked:
        # The origin INSERT already asked for these runs earlier in the transaction.
        mark_seeds = changed(_ORIGIN_RUNS.format(r="r"), ("generated_origin",))
        update_seeds = f"{update_seeds}\n        UNION {mark_seeds}"
    return f"""CREATE OR REPLACE FUNCTION run_list_ask_tasks() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        {_walk(each.format(rows=new, seeds=task_seeds))};
    ELSIF TG_OP = 'DELETE' THEN
        {_walk(each.format(rows=old, seeds=task_seeds))};
    ELSE
        {_walk(update_seeds)};
    END IF;
    RETURN NULL;
END;
$$"""


def _stamp_generated_origin() -> None:
    """Copy and count each retained origin using the old tasks ask."""
    if op.get_context().as_sql:
        op.execute(_STAMP)
    else:
        count = op.get_bind().execute(sa.text(_STAMP)).scalar_one()
        print(f"skill2env_task_origins {count}", flush=True)


def upgrade() -> None:
    """Add and stamp the mark, then install the guards and the marked ask."""
    op.add_column("tasks", sa.Column("generated_origin", sa.Text(), comment=_MARK))
    op.create_check_constraint(op.f("ck_tasks_generated_origin_kind"), "tasks", _KIND)
    op.execute("DROP TRIGGER trg_skill2env_task ON tasks")
    _stamp_generated_origin()
    op.execute(_TASK_GUARD)
    op.execute(_TASK_TRIGGER)
    op.execute(_EXPOSURE_GUARD)
    op.execute(tasks_ask_sql(marked=True))


def downgrade() -> None:
    """Restore the previous tasks ask and October guards, then drop the mark."""
    op.execute(tasks_ask_sql(marked=False))
    op.execute("DROP TRIGGER trg_skill2env_task ON tasks")
    op.execute(_OCTOBER_TASK)
    op.execute(_OCTOBER_TASK_TRIGGER)
    op.execute(_OCTOBER_EXPOSURE)
    op.drop_constraint(op.f("ck_tasks_generated_origin_kind"), "tasks", type_="check")
    op.drop_column("tasks", "generated_origin")
