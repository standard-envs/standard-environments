"""The migration clears the agent failure text a replacement stored for a source another
user ran, by the rule ingest now applies, and leaves every other payload as it was."""

from __future__ import annotations

import asyncio
import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from alembic import command
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from test_attempt_outcome_backfill import _trial
from test_migrations import _alembic_config

from ge_api.db.tables import Job, JobSubmission, Trial, TrialReward, User
from ge_api.services.attempt_outcome_backfill import backfill_attempt_outcomes
from ge_api.testing import temporary_migrated_database
from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, ATTEMPT_OUTCOME_KEY
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus

BEFORE = "4b8e2c1d9a70"
TEXT = "RuntimeError: refused by 10.0.0.5"
#: How ingest stored a refusal, whose reward Harbor counts (trial 804d2bd2, trimmed).
REFUSAL = "AgentSafetyRefusalError: Command failed (exit 1): claude --print"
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
    retryable: bool = False,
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
                "retryable": retryable,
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
        # The graded repair reads a refusal's type back, so B's replacement keeps it.
        ids["graded"] = _stored(
            session,
            _job(session, "b", retry_of_trial_id=ids["source"]),
            "b",
            text=REFUSAL,
        )
        loop = _job(session, "b")
        ids["loop"] = _stored(session, loop, "b")
        session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == loop)
            .values(retry_of_trial_id=ids["loop"])
        )
        session.commit()
    return ids, {"other", "nobody", "job_other", "chain", "loop", "graded"}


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
    """What each trial's text is once *cleared* lost it: the seeded text, or none, or
    for a refusal its type name alone."""
    seeded = {name: TEXT for name in ids} | {"quiet": None, "graded": REFUSAL}
    cut = {name: "<absent>" for name in cleared}
    if "graded" in cleared:
        cut["graded"] = "AgentSafetyRefusalError"
    return {name: cut.get(name, seeded[name]) for name in ids}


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
                        sa.text(migration._CLEAR),
                        {"after": after, "size": 2, "graded": migration.GRADED},
                    ).one()
                    if last is None:
                        break
                    after, changed, rounds = last, changed + count, rounds + 1

            assert rounds > 2
            assert changed == len(cleared)
            assert _messages(engine, ids) == _expected(cleared, ids)
        finally:
            engine.dispose()


def _failed_refusal(session: Session) -> tuple[UUID, UUID]:
    """B's failed run that retried A's source: its grader trial stores the refusal as
    ingest wrote it, its job repeats it, and its rewards are errored."""
    for name in ("a", "b"):
        session.add(User(user_id=name, role=Role.CONTRIBUTOR, display_name=name))
    session.flush()
    source = _stored(session, _job(session, "a"), "a", text=REFUSAL)
    finished = datetime(2026, 11, 2, 14, 35, tzinfo=UTC)
    job = JobSubmission(
        kind="harbor_run",
        status=RunStatus.FAILED,
        terminal_status=RunStatus.FAILED,
        submitted_by="b",
        environment="gcpbatch",
        harbor_job_config={"jobs": []},
        retry_of_trial_id=source,
        finished_at=finished,
        failure_stage="agent",
        failure_reason="agent_environment_error",
        failure_retryable=True,
        last_error=REFUSAL,
        terminal_error=REFUSAL,
    )
    session.add(job)
    session.flush()
    session.add(Job(job_id=job.job_id, n_total_trials=1, n_errored_trials=0))
    trial = _trial(
        1291,
        payload_extra={
            "finished_at": finished.isoformat(),
            "exception_info": None,
            "verifier": {"started_at": "2026-11-02T14:38:35Z"},
            "verifier_result": {"rewards": {"reward": 0.0, "l1_pass_rate": 0.375}},
            "_ge_evidence_authority": "batch_attested",
            ATTEMPT_OUTCOME_KEY: "failed",
            ATTEMPT_FAILURE_KEY: {
                "code": "agent_environment_error",
                "phase": "agent",
                "message": REFUSAL,
                "retryable": False,
            },
        },
    )
    trial.job_id, trial.finished_at, trial.submitted_by = job.job_id, finished, "b"
    session.add(trial)
    session.flush()
    for dimension in ("reward", "l1_pass_rate"):
        session.add(
            TrialReward(
                trial_id=trial.trial_id,
                dimension=dimension,
                value=None,
                status="errored",
                error="agent_environment_error",
                kind="agent_failed",
            )
        )
    session.commit()
    return job.job_id, trial.trial_id


async def _repair(url: str, job_id: UUID):
    """Run the graded-timeout repair over *job_id* and commit what it did."""
    engine = create_async_engine(url)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            report = await backfill_attempt_outcomes(
                session, job_id=job_id, include_graded_timeouts=True
            )
            await session.commit()
            return report
    finally:
        await engine.dispose()


def test_a_refusal_the_upgrade_trimmed_is_still_repaired(database_url) -> None:
    """After the upgrade another submitter's failed refusal keeps only its type name,
    and `--include-graded-timeouts` still gives the attempt its grade back."""
    with temporary_migrated_database(database_url, purpose="replacement-repair") as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with Session(engine) as session:
                job_id, trial_id = _failed_refusal(session)

            command.upgrade(config, "head")
            report = asyncio.run(_repair(url, job_id))

            assert report.rescored_agent_exit_trial_ids == [trial_id]
            assert report.repaired_job_ids == [job_id]
            with Session(engine) as session:
                rows = session.execute(
                    sa.select(TrialReward.dimension, TrialReward.status).where(
                        TrialReward.trial_id == trial_id
                    )
                ).all()
                payload = session.scalar(
                    sa.select(Trial.harbor_payload).where(Trial.trial_id == trial_id)
                )
            assert sorted(rows) == [("l1_pass_rate", "scored"), ("reward", "scored")]
            assert payload is not None and ATTEMPT_FAILURE_KEY not in payload
        finally:
            engine.dispose()
