"""remove historical unsafe job environments and enforce the exact registry

The original ``job_env`` CHECK rejected known provider credential variable
*names*.  It still admitted arbitrary plaintext beneath an innocent name, an
opaque value beneath ``REWARDKIT_JUDGE``, and incomplete selector mappings such
as ``REWARDKIT_MODEL`` without the Codex judge.  Application reads and worker
claiming refused those mappings, but the bytes remained in the primary
database, replicas, and backups.

This migration treats the complete mapping as the security unit:

* the four reviewed mappings (empty, Claude, Codex, Codex plus gpt-5.2) survive;
* every row belonging to any other mapping is deleted, so cleanup cannot turn
  an unsafe request into a different valid request by retaining a subset;
* affected pending jobs are failed without spending an attempt, using only a
  sorted name list and row count in the diagnostic; and
* a row CHECK plus deferred constraint trigger makes those exact complete
  mappings the database invariant for future raw writes.

Downgrade restores the preceding schema constraints so the historical Alembic
chain remains operable.  It intentionally cannot restore deleted plaintext or
requeue terminalized jobs: reconstructing either would undo the security
remediation and the original values no longer exist.

This removes live rows and therefore future logical backups.  Pre-migration
physical backups and WAL archives remain an operational retention concern; a
schema migration cannot rewrite already-created backup media safely.

Revision ID: 022a1b2c3d4e
Revises: 101b2c3d4e5f
Create Date: 2026-08-18 11:00:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "022a1b2c3d4e"
down_revision: str | None = "101b2c3d4e5f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen copy from 101b2c3d4e5f.  A migration describes the schema it actually
# replaces; importing live provider policy would make old downgrades mutable.
_PREVIOUS_PROVIDER_ENV_SURFACE = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_FORCE_OAUTH",
    "OPENAI_API_KEY",
    "CODEX_AUTH_JSON",
    "CODEX_AUTH_JSON_B64",
    "CODEX_ACCESS_TOKEN",
    "CODEX_FORCE_AUTH_JSON",
    "CODEX_AUTH_JSON_PATH",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
)

_EXACT_SELECTOR_CHECK = """
(
    name = 'REWARDKIT_JUDGE'
    AND value IN ('claude-code', 'codex')
)
OR (
    name = 'REWARDKIT_MODEL'
    AND value = 'gpt-5.2'
)
"""


def upgrade() -> None:
    # Materialize only identifiers and names.  Values are consulted by the
    # HAVING predicate but are never copied into the temporary table or an
    # operational diagnostic.
    op.execute(
        """
        CREATE TEMPORARY TABLE ge_unsafe_job_env ON COMMIT DROP AS
        SELECT
            job_id,
            array_agg(name ORDER BY name) AS selector_names,
            count(*)::integer AS selector_count
        FROM job_env
        GROUP BY job_id
        HAVING NOT (
            (
                count(*) = 1
                AND count(*) FILTER (
                    WHERE name = 'REWARDKIT_JUDGE'
                      AND value IN ('claude-code', 'codex')
                ) = 1
            )
            OR (
                count(*) = 2
                AND count(*) FILTER (
                    WHERE name = 'REWARDKIT_JUDGE' AND value = 'codex'
                ) = 1
                AND count(*) FILTER (
                    WHERE name = 'REWARDKIT_MODEL' AND value = 'gpt-5.2'
                ) = 1
            )
        )
        """
    )
    op.execute(
        """
        DO $$
        DECLARE
            affected_jobs bigint;
            affected_rows bigint;
        BEGIN
            SELECT count(*), coalesce(sum(selector_count), 0)
            INTO affected_jobs, affected_rows
            FROM ge_unsafe_job_env;
            RAISE NOTICE
                'job_env security sweep: % affected job(s), % deleted row(s)',
                affected_jobs,
                affected_rows;
        END;
        $$
        """
    )

    # Pending work has never launched, so terminalize it without consuming an
    # attempt.  Defensive lease cleanup prevents a malformed historical row
    # from retaining contradictory queue state.  Running and terminal jobs are
    # not rewritten; their unsafe environment rows are still removed below.
    op.execute(
        """
        UPDATE job_submissions AS job
        SET
            status = 'failed'::run_status,
            finished_at = now(),
            lease_token = NULL,
            lease_expires_at = NULL,
            last_error = format(
                'unsupported historical job environment removed; '
                'selector row count: %s; selector name(s): %s',
                unsafe.selector_count,
                array_to_string(unsafe.selector_names, ', ')
            )
        FROM ge_unsafe_job_env AS unsafe
        WHERE job.job_id = unsafe.job_id
          AND job.status = 'pending'::run_status
        """
    )
    op.execute(
        """
        DELETE FROM job_env AS env
        USING ge_unsafe_job_env AS unsafe
        WHERE env.job_id = unsafe.job_id
        """
    )

    op.drop_constraint(op.f("ck_job_env_not_a_credential"), "job_env", type_="check")
    op.create_check_constraint(
        op.f("ck_job_env_exact_selector"), "job_env", _EXACT_SELECTOR_CHECK
    )

    # Serialize changes to one job's mapping on its durable parent row.  A
    # deferred cross-row constraint without this lock is vulnerable to write
    # skew: concurrent transactions could each validate against the other's
    # uncommitted judge/model change and commit an invalid final mapping.
    op.execute(
        """
        CREATE FUNCTION serialize_job_env_mapping_change()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            candidate_job_id uuid;
        BEGIN
            FOR candidate_job_id IN
                SELECT DISTINCT checked_job_id
                FROM (
                    VALUES
                        (CASE WHEN TG_OP <> 'DELETE' THEN NEW.job_id END),
                        (CASE WHEN TG_OP <> 'INSERT' THEN OLD.job_id END)
                ) AS affected(checked_job_id)
                WHERE checked_job_id IS NOT NULL
                ORDER BY checked_job_id
            LOOP
                PERFORM 1
                FROM job_submissions
                WHERE job_id = candidate_job_id
                FOR UPDATE;
            END LOOP;
            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER serialize_job_env_mapping_change
        BEFORE INSERT OR UPDATE OR DELETE ON job_env
        FOR EACH ROW
        EXECUTE FUNCTION serialize_job_env_mapping_change()
        """
    )

    # The row CHECK proves every stored pair is reviewed.  This deferred
    # trigger proves the mapping as a whole is reviewed while allowing the
    # two-row Codex/model mapping to be inserted in either order.
    op.execute(
        """
        CREATE FUNCTION enforce_job_env_complete_mapping()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            candidate_job_id uuid;
        BEGIN
            FOR candidate_job_id IN
                SELECT DISTINCT checked_job_id
                FROM (
                    VALUES
                        (CASE WHEN TG_OP <> 'DELETE' THEN NEW.job_id END),
                        (CASE WHEN TG_OP <> 'INSERT' THEN OLD.job_id END)
                ) AS affected(checked_job_id)
                WHERE checked_job_id IS NOT NULL
            LOOP
                IF EXISTS (
                    SELECT 1 FROM job_env
                    WHERE job_id = candidate_job_id
                      AND name = 'REWARDKIT_MODEL'
                ) AND NOT EXISTS (
                    SELECT 1 FROM job_env
                    WHERE job_id = candidate_job_id
                      AND name = 'REWARDKIT_JUDGE'
                      AND value = 'codex'
                ) THEN
                    RAISE EXCEPTION
                        'job environment mapping refused; selector name(s): '
                        'REWARDKIT_JUDGE, REWARDKIT_MODEL'
                        USING ERRCODE = '23514';
                END IF;
            END LOOP;
            RETURN NULL;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER ck_job_env_complete_mapping
        AFTER INSERT OR UPDATE OR DELETE ON job_env
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW
        EXECUTE FUNCTION enforce_job_env_complete_mapping()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS ck_job_env_complete_mapping ON job_env")
    op.execute("DROP FUNCTION IF EXISTS enforce_job_env_complete_mapping()")
    op.execute("DROP TRIGGER IF EXISTS serialize_job_env_mapping_change ON job_env")
    op.execute("DROP FUNCTION IF EXISTS serialize_job_env_mapping_change()")
    op.drop_constraint(op.f("ck_job_env_exact_selector"), "job_env", type_="check")
    op.create_check_constraint(
        op.f("ck_job_env_not_a_credential"),
        "job_env",
        "name NOT IN ("
        + ", ".join(f"'{name}'" for name in _PREVIOUS_PROVIDER_ENV_SURFACE)
        + ")",
    )
    # Data rollback is intentionally impossible.  Deleted plaintext is not
    # retained in a quarantine table or migration log, and terminalized jobs
    # remain failed rather than being silently requeued after a downgrade.
