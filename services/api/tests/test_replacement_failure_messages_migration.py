"""The migration clears the agent failure text a replacement stored for a source another
user ran, by the rule ingest now applies, and leaves every other payload as it was."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from alembic import command
from sqlalchemy.orm import Session
from test_attempt_outcome_backfill import _trial
from test_migrations import _alembic_config

from ge_api.db.tables import Job, JobSubmission, Trial, User
from ge_api.testing import temporary_migrated_database
from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, ATTEMPT_OUTCOME_KEY
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus

BEFORE = "0fe4b2a49b67"
TEXT = "RuntimeError: refused by 10.0.0.5"
_PATH = (
    Path(__file__).parents[1]
    / "migrations"
    / "versions"
    / "20261122_replacement_failure_messages.py"
)


def _migration():
    """The migration module, loaded from its file as Alembic loads it."""
    spec = importlib.util.spec_from_file_location("replacement_failure_messages", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _job(session: Session, owner: str | None, **links) -> UUID:
    """A stored job *owner* submitted, grading what *links* name."""
    job = JobSubmission(
        submitted_by=owner,
        status=RunStatus.SUCCEEDED,
        environment="gcpbatch",
        harbor_job_config={"jobs": []},
        **links,
    )
    session.add(job)
    session.flush()
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    session.flush()
    return job.job_id


def _stored(
    session: Session,
    job_id: UUID,
    owner: str | None,
    phase: str = "agent",
    text: str | None = TEXT,
    code: str = "agent_environment_error",
) -> UUID:
    """A trial in *job_id* that *owner* submitted, failed in *phase* as *code*."""
    trial = _trial(
        412,
        payload_extra={
            ATTEMPT_OUTCOME_KEY: "failed",
            ATTEMPT_FAILURE_KEY: {
                "phase": phase,
                "code": code,
                "message": text,
                "retryable": False,
            },
        },
    )
    trial.job_id = job_id
    trial.submitted_by = owner
    session.add(trial)
    session.flush()
    return trial.trial_id


def _seed(engine) -> tuple[dict[str, UUID], set[str]]:
    """Store one agent source of A and replacements of it in every shape, each with
    text; returns their ids by name and the names whose text must go."""
    ids: dict[str, UUID] = {}
    with Session(engine) as session:
        for name in ("a", "b"):
            session.add(User(user_id=name, role=Role.CONTRIBUTOR, display_name=name))
        session.flush()
        source_job = _job(session, "a")
        ids["source"] = _stored(session, source_job, "a")
        for name, owner, links in (
            ("same", "a", {"retry_of_trial_id": ids["source"]}),
            ("other", "b", {"retry_of_trial_id": ids["source"]}),
            ("nobody", None, {"retry_of_trial_id": ids["source"]}),
            ("job_same", "a", {"source_agent_job_id": source_job}),
            ("job_other", "b", {"source_agent_job_id": source_job}),
        ):
            ids[name] = _stored(session, _job(session, owner, **links), owner)
        # B retried A's source, then B again retried B's: A still ran the agent.
        ids["chain"] = _stored(
            session, _job(session, "b", retry_of_trial_id=ids["other"]), "b"
        )
        # A retried B's retry of A's source: the agent run is A's, so A keeps it.
        ids["back"] = _stored(
            session, _job(session, "a", retry_of_trial_id=ids["other"]), "a"
        )
        ids["grader"] = _stored(
            session,
            _job(session, "b", retry_of_trial_id=ids["source"]),
            "b",
            phase="verifier",
        )
        ids["quiet"] = _stored(
            session,
            _job(session, "b", retry_of_trial_id=ids["source"]),
            "b",
            text=None,
        )
        # The platform's own withheld-grade text is no source's exception text.
        ids["withheld"] = _stored(
            session,
            _job(session, "b", retry_of_trial_id=ids["source"]),
            "b",
            code="source_agent_outcome_unknown",
        )
        loop = _job(session, "b")
        ids["loop"] = _stored(session, loop, "b")
        session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == loop)
            .values(retry_of_trial_id=ids["loop"])
        )
        session.commit()
    return ids, {"other", "nobody", "job_other", "chain", "loop"}


def _messages(engine, ids: dict[str, UUID]) -> dict[str, object]:
    """Each stored trial's failure text, by name; absent when the key is gone."""
    with Session(engine) as session:
        rows = session.execute(
            sa.select(Trial.trial_id, Trial.harbor_payload).where(
                Trial.trial_id.in_(ids.values())
            )
        )
        by_id = {trial_id: payload[ATTEMPT_FAILURE_KEY] for trial_id, payload in rows}
    return {
        name: by_id[trial_id].get("message", "<absent>")
        for name, trial_id in ids.items()
    }


def _expected(cleared: set[str], ids: dict[str, UUID]) -> dict[str, object]:
    """What each trial's text is once *cleared* lost it: the seeded text, or none."""
    return {
        name: "<absent>" if name in cleared else (None if name == "quiet" else TEXT)
        for name in ids
    }


def test_the_upgrade_clears_the_text_another_submitters_replacements_stored(
    database_url,
) -> None:
    """Only a grading-only agent failure whose submitter did not submit the agent run
    loses its text; the code, phase and every other key stay."""
    with temporary_migrated_database(database_url, purpose="replacement-text") as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            ids, cleared = _seed(engine)
            before = _messages(engine, ids)
            with engine.connect() as conn:
                matched = conn.scalar(
                    sa.text(_migration().MATCHED_COUNT), {"after": UUID(int=0)}
                )

            command.upgrade(config, "head")

            assert before == _expected(set(), ids)
            assert matched == len(cleared)
            assert _messages(engine, ids) == _expected(cleared, ids)
            with Session(engine) as session:
                kept = session.scalar(
                    sa.select(Trial.harbor_payload[ATTEMPT_FAILURE_KEY]).where(
                        Trial.trial_id == ids["other"]
                    )
                )
            assert kept == {
                "phase": "agent",
                "code": "agent_environment_error",
                "retryable": False,
            }
        finally:
            engine.dispose()


def test_a_batch_boundary_inside_the_matches_changes_each_row_once(
    database_url,
) -> None:
    """Stepping the statement two trials at a time, from each batch's last key, clears
    exactly the rows the count query matched."""
    with temporary_migrated_database(
        database_url, purpose="replacement-batches"
    ) as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        migration = _migration()
        try:
            ids, cleared = _seed(engine)
            after, changed, rounds = UUID(int=0), 0, 0
            with engine.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as conn:
                while True:
                    last, count = conn.execute(
                        sa.text(migration._CLEAR), {"after": after, "size": 2}
                    ).one()
                    if last is None:
                        break
                    after, changed, rounds = last, changed + count, rounds + 1

            assert rounds > 2
            assert changed == len(cleared)
            assert _messages(engine, ids) == _expected(cleared, ids)
        finally:
            engine.dispose()
