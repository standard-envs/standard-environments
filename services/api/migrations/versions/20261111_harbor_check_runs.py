"""Harbor checks: one row per press, its live subject, and sealing its one-job evidence.

A Harbor-checks gate job runs nop and oracle together (`rung` NULL), so gate history
may now take both rungs from that one job when it has a `harbor_check_runs` row.
"""

import sqlalchemy as sa
from alembic import op

revision = "c4e8a1f2b7d3"
down_revision = "a7d1c3e5f9b2"
branch_labels = None
depends_on = None

#: The card's page: a task version by id, a draft by its draft id (stable across revisions).
_SUBJECTS = """SELECT 'harbor_checks:' || COALESCE(
        g.task_id,
        (SELECT d.draft_id FROM draft_revisions d WHERE d.revision_id = g.draft_revision_id))
    FROM validity_gate_runs g WHERE g.job_id = r.job_id"""

_RUNG_CHECK = """gate_run.rung = NEW.rung"""
_RUNG_CHECK_COMBINED = """(gate_run.rung = NEW.rung OR (gate_run.rung IS NULL
                  AND EXISTS (SELECT 1 FROM harbor_check_runs h WHERE h.job_id = NEW.job_id)))"""


def _validate_rung(rung_check: str) -> str:
    """`validate_gate_history_rung` with *rung_check* deciding the run's rung."""
    return f"""
CREATE OR REPLACE FUNCTION validate_gate_history_rung() RETURNS trigger AS $$
        BEGIN
          PERFORM 1 FROM validity_gate_runs WHERE job_id = NEW.job_id FOR SHARE;
          IF NEW.job_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM gate_history AS history
            JOIN validity_gate_runs AS gate_run ON gate_run.job_id = NEW.job_id
             AND gate_run.digest = history.digest AND {rung_check}
             AND gate_run.draft_revision_id IS NOT DISTINCT FROM
                 history.draft_revision_id
             AND (gate_run.task_id IS NOT DISTINCT FROM history.task_id
                  OR (history.task_id IS NOT NULL AND gate_run.task_id IS NULL))
            WHERE history.history_id = NEW.history_id
          ) THEN RAISE EXCEPTION 'gate history rung job is outside exact gate run'
            USING ERRCODE = 'foreign_key_violation'; END IF;
          IF NEW.job_credential_source IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM job_submissions AS job
            WHERE job.job_id = NEW.job_id
              AND job.credential_source IS NOT DISTINCT FROM NEW.job_credential_source
          ) THEN RAISE EXCEPTION 'gate history rung credential provenance mismatch'
            USING ERRCODE = 'integrity_constraint_violation'; END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql;
"""


def upgrade() -> None:
    """Add the table, notify the card's subject on insert and record, widen the seal."""
    op.create_table(
        "harbor_check_runs",
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("validity_gate_runs.job_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("agent", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("harbor_version", sa.Text(), nullable=False),
        sa.Column("report", sa.dialects.postgresql.JSONB(), nullable=True),
        sa.Column("passed", sa.Boolean(), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.execute(
        f"""
CREATE FUNCTION live_change_harbor_check_runs() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    r harbor_check_runs%ROWTYPE;
    subject text;
BEGIN
    IF TG_OP = 'DELETE' THEN r := OLD; ELSE r := NEW; END IF;
    FOR subject IN {_SUBJECTS} LOOP
        IF subject IS NOT NULL THEN
            PERFORM pg_notify('ge_live_changes', subject);
        END IF;
    END LOOP;
    RETURN NULL;
END;
$$;
"""
    )
    op.execute(
        """CREATE TRIGGER live_change_write AFTER INSERT OR DELETE ON harbor_check_runs
           FOR EACH ROW EXECUTE FUNCTION live_change_harbor_check_runs()"""
    )
    op.execute(
        """CREATE TRIGGER live_change_update AFTER UPDATE ON harbor_check_runs
           FOR EACH ROW WHEN ((OLD.passed, OLD.recorded_at)
                              IS DISTINCT FROM (NEW.passed, NEW.recorded_at))
           EXECUTE FUNCTION live_change_harbor_check_runs()"""
    )
    op.execute(_validate_rung(_RUNG_CHECK_COMBINED))
    # Still each job's rung in one snapshot; a combined run seals two rungs.
    op.drop_constraint(
        op.f("uq_gate_history_rungs_job_id"), "gate_history_rungs", type_="unique"
    )
    op.create_unique_constraint(
        op.f("uq_gate_history_rungs_job_id_rung"),
        "gate_history_rungs",
        ["job_id", "rung"],
    )
    # A draft's check pass must name its evidence: the old check job, or this run.
    op.add_column(
        "draft_revision_gate_results",
        sa.Column(
            "harbor_checks_job_id",
            sa.Uuid(),
            sa.ForeignKey(
                "harbor_check_runs.job_id",
                name="fk_draft_revision_gate_results_harbor_checks_job",
                ondelete="RESTRICT",
            ),
            nullable=True,
        ),
    )
    op.drop_constraint(
        op.f("ck_draft_revision_gate_results_quality_pass_requires_job"),
        "draft_revision_gate_results",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_draft_revision_gate_results_quality_pass_requires_job"),
        "draft_revision_gate_results",
        "NOT quality_check_passed OR quality_check_job_id IS NOT NULL "
        "OR harbor_checks_job_id IS NOT NULL",
    )


def downgrade() -> None:
    """Restore the one-rung-per-job seal and drop the table with its triggers."""
    # A run seals both rungs under one job id, which the old seal cannot hold, and
    # dropping the table would delete every card: refuse before changing anything.
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM harbor_check_runs)")):
        raise RuntimeError("cannot downgrade after a Harbor checks run exists")
    op.drop_constraint(
        op.f("ck_draft_revision_gate_results_quality_pass_requires_job"),
        "draft_revision_gate_results",
        type_="check",
    )
    op.drop_column("draft_revision_gate_results", "harbor_checks_job_id")
    op.create_check_constraint(
        op.f("ck_draft_revision_gate_results_quality_pass_requires_job"),
        "draft_revision_gate_results",
        "NOT quality_check_passed OR quality_check_job_id IS NOT NULL",
    )
    op.drop_constraint(
        op.f("uq_gate_history_rungs_job_id_rung"), "gate_history_rungs", type_="unique"
    )
    op.create_unique_constraint(
        op.f("uq_gate_history_rungs_job_id"), "gate_history_rungs", ["job_id"]
    )
    op.execute(_validate_rung(_RUNG_CHECK))
    op.execute("DROP TRIGGER live_change_update ON harbor_check_runs")
    op.execute("DROP TRIGGER live_change_write ON harbor_check_runs")
    op.execute("DROP FUNCTION live_change_harbor_check_runs()")
    op.drop_table("harbor_check_runs")
