"""The migration that adds the stored refusal bit and queues the families holding a
scored refusal (`20261122_trial_outcome_refusal.py`)."""

from __future__ import annotations

from hashlib import sha256
from uuid import UUID

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.orm import Session
from test_attempt_outcome_backfill import _trial
from test_migrations import _alembic_config
from test_replacement_failure_messages_migration import _job

from ge_api.db.tables import User
from ge_api.testing import temporary_migrated_database
from ge_core.harbor.attempt_outcome import REFUSAL, SCORE_REASON_KEY
from ge_core.ports.identity import Role

BEFORE = "c8204f59a7e6"
REVISION = "5e7a1c9d2b4f"


def _task(session: Session, name: str) -> UUID:
    """Seed a task using the columns present before the refusal revision."""
    return session.execute(
        sa.text(
            "INSERT INTO tasks (org, name, version, digest, state, provenance, "
            "visibility, contributor_id, title) VALUES ('acme', :name, 1, :digest, "
            "'draft', 'contributed', 'benchmark', 'a', :name) RETURNING task_id"
        ),
        {"name": name, "digest": "sha256:" + sha256(name.encode()).hexdigest()},
    ).scalar_one()


def _store(
    session: Session, *, job_task: UUID | None, trial_task: UUID | None, reason: str
) -> None:
    """A trial scored with *reason*, linked to a task by its job, by itself, or both."""
    job_id = _job(session, "a", task_id=job_task)
    trial = _trial(412, payload_extra={SCORE_REASON_KEY: reason})
    trial.job_id, trial.task_id, trial.submitted_by = job_id, trial_task, "a"
    session.add(trial)
    session.flush()


def _seed(engine) -> None:
    """Store a refusal linked to its task by the job, one linked by the trial, and a
    scored trial of a third task that was no refusal."""
    with Session(engine) as session:
        session.add(User(user_id="a", role=Role.CONTRIBUTOR, display_name="a"))
        session.flush()
        by_job, by_trial, plain = (
            _task(session, name) for name in ("by-job", "by-trial", "plain")
        )
        _store(session, job_task=by_job, trial_task=None, reason=REFUSAL)
        _store(session, job_task=None, trial_task=by_trial, reason=REFUSAL)
        _store(session, job_task=plain, trial_task=plain, reason="no_answer")
        session.execute(sa.text("DELETE FROM score_refresh_queue"))
        session.commit()


@pytest.mark.parametrize("committed", [False, True], ids=["fresh", "column-committed"])
def test_the_upgrade_queues_each_refusal_family_and_stamps_its_revision(
    database_url, committed
) -> None:
    """Upgrading from the prior revision queues the families holding a scored refusal
    and records the revision, also when an earlier attempt committed the column only."""
    with temporary_migrated_database(database_url, purpose="refusal-bit") as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            _seed(engine)
            if committed:
                with engine.begin() as connection:
                    connection.execute(
                        sa.text(
                            "ALTER TABLE trial_outcomes "
                            "ADD COLUMN refusal BOOLEAN NOT NULL DEFAULT false"
                        )
                    )

            command.upgrade(config, REVISION)

            with engine.connect() as connection:
                queued = set(
                    connection.execute(
                        sa.text("SELECT task_org, task_name FROM score_refresh_queue")
                    ).tuples()
                )
                stamped = connection.scalar(
                    sa.text("SELECT version_num FROM alembic_version")
                )
            assert queued == {("acme", "by-job"), ("acme", "by-trial")}
            assert stamped == REVISION
        finally:
            engine.dispose()
