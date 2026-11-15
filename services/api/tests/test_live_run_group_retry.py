"""Live retry state: `run_group_retry:<group id>` is sent by the writes that can change
a group's retry state, and heard by whoever may read the group."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from uuid import uuid4

import sqlalchemy as sa
from alembic import command
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_analyses_api import _custom_run_group
from test_live_changes import _heard, _job, _registry, _sent, _shadow, _subjects
from test_migrations import _alembic_config

from ge_api.db.tables import (
    GcpZoneStockout,
    Job,
    JobGatewayRoute,
    JobSubmission,
    RunGroup,
    RunGroupPlacementDecision,
    Trial,
    TrialReward,
    User,
)
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.live_changes import readable_subjects
from ge_api.services.run_group_summaries import store_run_group
from ge_api.services.run_groups import _run_group_reads
from ge_api.testing import temporary_migrated_database
from ge_core.models.trial import CredentialSource
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus

MIGRATIONS = Path(__file__).parents[1] / "migrations/versions"
RETRY_MIGRATION = MIGRATIONS / "20261115_retry_state_missed_wakes.py"
#: The retry triggers as first released, which the current migration replaces.
PREVIOUS_MIGRATION = MIGRATIONS / "20261114_live_run_group_retry.py"
PREVIOUS_REVISION = "f0d2dd002eee"


async def test_a_retry_state_hears_the_groups_of_each_written_row(session) -> None:
    """A retry's job, its Harbor row, route, trials and rewards name the group they run
    for, as do a trial-page regrade of its trial and that regrade's trials, rewards."""
    group, job, trial, slot = uuid4(), uuid4(), uuid4(), uuid4()
    regrade, regraded = uuid4(), uuid4()
    await _shadow(session, "run_group_jobs", "group_id uuid, job_id uuid")
    await _shadow(
        session,
        "run_group_attempt_executions",
        "group_id uuid, job_id uuid",
        ((group, "uuid"), (job, "uuid")),
    )
    await _shadow(
        session,
        "run_group_attempt_slots",
        "slot_id uuid, group_id uuid",
        ((slot, "uuid"), (group, "uuid")),
    )
    await _shadow(
        session,
        "trials",
        "trial_id uuid, job_id uuid",
        ((trial, "uuid"), (job, "uuid")),
        ((regraded, "uuid"), (regrade, "uuid")),
    )
    await _shadow(
        session,
        "job_submissions",
        "job_id uuid, retry_of_trial_id uuid",
        ((regrade, "uuid"), (trial, "uuid")),
    )

    def uid(value) -> str:
        """*value* as a uuid literal."""
        return f"CAST('{value}' AS uuid)"

    rows = {
        "job_submissions": [
            f"SELECT {uid(job)} AS job_id, CAST(NULL AS uuid) AS retry_of_trial_id",
            f"SELECT {uid(regrade)} AS job_id, {uid(trial)} AS retry_of_trial_id",
        ],
        "jobs": [f"SELECT {uid(j)} AS job_id" for j in (job, regrade)],
        "job_gateway_routes": [f"SELECT {uid(j)} AS job_id" for j in (job, regrade)],
        "trials": [
            f"SELECT {uid(t)} AS trial_id, {uid(j)} AS job_id"
            for t, j in ((trial, job), (regraded, regrade))
        ],
        "trial_rewards": [f"SELECT {uid(t)} AS trial_id" for t in (trial, regraded)],
        "run_groups": [f"SELECT {uid(group)} AS group_id"],
        "run_group_attempt_executions": [f"SELECT {uid(group)} AS group_id"],
        "run_group_attempt_current_executions": [f"SELECT {uid(slot)} AS slot_id"],
    }
    retry = _registry(RETRY_MIGRATION, "RETRY_TABLES")
    assert set(rows) == {table for table, _, _ in retry}
    for table, written in rows.items():
        for row in written:
            heard = await _subjects(session, table, row, retry)
            assert heard == {f"run_group_retry:{group}"}, (table, row)


async def test_every_retry_table_names_real_columns_and_has_its_triggers(
    session: AsyncSession,
) -> None:
    """A wrong column in a retry subject query would fail every write to that table, and
    an update fires only when a statement sets a watched column (`UPDATE OF`)."""
    for table, subjects, columns in _registry(RETRY_MIGRATION, "RETRY_TABLES"):
        await session.execute(
            sa.text(f"SELECT {', '.join(('1', *columns))} FROM {table} LIMIT 0")
        )
        await session.execute(
            sa.text(
                f"SELECT t.subject FROM (SELECT * FROM {table} LIMIT 0) AS r "
                f"CROSS JOIN LATERAL ({subjects}) AS t(subject)"
            )
        )
        rows = await session.execute(
            sa.text(
                "SELECT tgname, pg_get_triggerdef(oid) FROM pg_trigger "
                "WHERE tgrelid = CAST(:t AS regclass) "
                "AND tgname LIKE 'live_run_group_retry_%' ORDER BY tgname"
            ),
            {"t": table},
        )
        triggers = {name: definition.lower() for name, definition in rows.all()}
        assert "insert or delete" in triggers.pop("live_run_group_retry_write"), table
        if not columns:
            assert triggers == {}, table
            continue
        update = triggers.pop("live_run_group_retry_update")
        assert triggers == {}, table
        assert f"after update of {', '.join(columns)} on" in update, table
        assert set(re.findall(r"new\.(\w+)", update)) == set(columns), table


def _retry_objects(url: str) -> tuple[set[tuple[str, str, str]], set[tuple[str, str]]]:
    """The database's retry triggers (table, name, definition) and notify functions."""
    engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
    try:
        with engine.connect() as connection:
            triggers = connection.execute(
                sa.text(
                    "SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid) "
                    "FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                    "WHERE t.tgname LIKE 'live_run_group_retry_%'"
                )
            )
            functions = connection.execute(
                sa.text(
                    "SELECT proname, prosrc FROM pg_proc "
                    "WHERE proname LIKE 'live_run_group_retry_%'"
                )
            )
            return {tuple(r) for r in triggers}, {tuple(r) for r in functions}
    finally:
        engine.dispose()


def _named(tables: Any) -> tuple[set[tuple[str, str]], set[str]]:
    """The trigger and function names a retry registry creates."""
    triggers = {(t, "live_run_group_retry_write") for t, _, _ in tables} | {
        (t, "live_run_group_retry_update") for t, _, columns in tables if columns
    }
    return triggers, {f"live_run_group_retry_{t}" for t, _, _ in tables}


def test_the_head_leaves_exactly_its_registrys_retry_triggers(database_url) -> None:
    """Upgrading from `f0d2dd002eee` leaves only the registry's triggers, and the
    downgrade rebuilds byte for byte what `f0d2dd002eee` itself created."""
    with temporary_migrated_database(database_url, purpose="retry-triggers") as url:
        config = _alembic_config(url)
        command.downgrade(config, PREVIOUS_REVISION)
        restored = _retry_objects(url)
        command.downgrade(config, "-1")
        assert _retry_objects(url) == (set(), set())
        command.upgrade(config, PREVIOUS_REVISION)
        assert _retry_objects(url) == restored
        command.upgrade(config, "head")
        triggers, functions = _retry_objects(url)
    assert ({(t, n) for t, n, _ in triggers}, {n for n, _ in functions}) == _named(
        _registry(RETRY_MIGRATION, "RETRY_TABLES")
    )
    sources = dict(functions)
    for table, subjects, _ in _registry(RETRY_MIGRATION, "RETRY_TABLES"):
        assert subjects in sources[f"live_run_group_retry_{table}"], table
    previous = _registry(PREVIOUS_MIGRATION, "RETRY_TABLES")
    assert _registry(RETRY_MIGRATION, "PREVIOUS_TABLES") == previous
    assert ({(t, n) for t, n, _ in restored[0]}, {n for n, _ in restored[1]}) == (
        _named(previous)
    )


async def test_a_running_groups_routine_writes_leave_its_retry_state_alone(
    isolated_engine,
) -> None:
    """A run's stage, placement, a stockout and its stored row's cost wake the group's
    pages but not its retry state; its failure and the group's cancel wake both."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.commit()
    async with factory() as seed:
        group = await _custom_run_group(seed, "owner")
        [read] = await _run_group_reads(seed, (group,))
    job = _job("owner")
    page, retry = f"run_group:{group.group_id}", f"run_group_retry:{group.group_id}"
    update = sa.update(JobSubmission).where(JobSubmission.job_id == job.job_id)
    async with (
        _heard(isolated_engine) as heard,
        isolated_engine.connect() as connection,
        AsyncSession(connection, expire_on_commit=False) as writer,
    ):
        # The job runs for the group: this connection's triggers read the shadow.
        await _shadow(
            writer,
            "run_group_jobs",
            "group_id uuid, job_id uuid",
            ((group.group_id, "uuid"), (job.job_id, "uuid")),
        )
        writer.add(job)
        await writer.commit()
        await writer.execute(update.values(status=RunStatus.RUNNING))
        await writer.commit()
        await _sent(writer, heard)
        routine = (
            update.values(started_at=sa.func.now()),
            update.values(wait_reason="capacity"),
            update.values(external_ref="batch/projects/p/jobs/j"),
            update.values(wait_reason=None, placement_held_at=sa.func.now()),
            sa.insert(RunGroupPlacementDecision).values(
                group_id=group.group_id,
                candidate_index=0,
                region="us-east1",
                machine_type="n2-standard-4",
            ),
            sa.update(RunGroupPlacementDecision)
            .where(RunGroupPlacementDecision.group_id == group.group_id)
            .values(candidate_index=1),
            sa.insert(GcpZoneStockout).values(
                zone="us-east1-b",
                machine_type="n2-standard-4",
                reason_code="ZONE_RESOURCE_POOL_EXHAUSTED",
            ),
        )
        for write in routine:
            await writer.execute(write)
            await writer.commit()
            sent = await _sent(writer, heard)
            assert page in sent and retry not in sent, write

        # A failure, then the group's cancel: each changes what retry state counts.
        await writer.execute(
            update.values(status=RunStatus.FAILED, finished_at=sa.func.now())
        )
        await writer.commit()
        assert (await _sent(writer, heard)).count(retry) == 1
        await writer.execute(
            sa.update(RunGroup)
            .where(RunGroup.group_id == group.group_id)
            .values(cancel_requested_at=sa.func.now())
        )
        await writer.commit()
        assert (await _sent(writer, heard)).count(retry) == 1

    # The stored row's own write (a cost or token tick moves its digest).
    async with _heard(isolated_engine) as heard, factory() as storer:
        stored = await storer.get(RunGroup, group.group_id)
        assert stored is not None
        await store_run_group(storer, stored, read)
        sent = await _sent(storer, heard)
        assert page in sent and retry not in sent


async def test_each_fact_retry_state_reads_wakes_it_when_written_alone(
    isolated_engine,
) -> None:
    """Each committed write that alone changes what retry state reads wakes it, down to
    a retry flag, a Harbor job row, a route, a reward, or a trial-page regrade."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.commit()
    async with factory() as seed:
        group = await _custom_run_group(seed, "owner")
    job, trial_id, regrade_id = _job("owner"), uuid4(), uuid4()
    retry = f"run_group_retry:{group.group_id}"
    update = sa.update(JobSubmission).where(JobSubmission.job_id == job.job_id)
    reward = sa.update(TrialReward).where(TrialReward.trial_id == trial_id)
    writes = {
        "failure_retryable": update.values(failure_retryable=True),
        "retained_output_ref": update.values(retained_output_ref="cas://agent-output"),
        "jobs insert": sa.insert(Job).values(job_id=job.job_id, harbor_payload={}),
        "job_gateway_routes insert": sa.insert(JobGatewayRoute).values(
            job_id=job.job_id,
            gateway_id="https://gateway.example",
            key_alias=str(job.job_id),
            model="model",
            secret_ref=f"secret://gateway/{job.job_id}",
        ),
        "trials insert": sa.insert(Trial).values(
            trial_id=trial_id,
            job_id=job.job_id,
            trial_name="trial",
            task_name="task",
            agent_name="agent",
            harbor_payload={},
            credential_source=CredentialSource.BYO_API_KEY,
        ),
        "trials harbor_payload": sa.update(Trial)
        .where(Trial.trial_id == trial_id)
        .values(harbor_payload={"attempt_outcome": "failed"}),
        "trial_rewards insert": sa.insert(TrialReward).values(
            trial_id=trial_id, dimension="reward", value=1
        ),
        "trial_rewards status": reward.values(
            status="errored", value=None, error="judge died", kind="judge"
        ),
        "trial-page regrade insert": sa.insert(JobSubmission).values(
            job_id=regrade_id,
            kind="harbor_run",
            submitted_by="owner",
            status=RunStatus.PENDING,
            harbor_job_config={},
            retry_of_trial_id=trial_id,
        ),
        "trial-page regrade status": sa.update(JobSubmission)
        .where(JobSubmission.job_id == regrade_id)
        .values(status=RunStatus.SUCCEEDED),
        "trial_rewards delete": sa.delete(TrialReward).where(
            TrialReward.trial_id == trial_id
        ),
    }
    async with (
        _heard(isolated_engine) as heard,
        isolated_engine.connect() as connection,
        AsyncSession(connection, expire_on_commit=False) as writer,
    ):
        # The job runs for the group: this connection's triggers read the shadow.
        await _shadow(
            writer,
            "run_group_jobs",
            "group_id uuid, job_id uuid",
            ((group.group_id, "uuid"), (job.job_id, "uuid")),
        )
        writer.add(job)
        await writer.commit()
        await writer.execute(
            update.values(status=RunStatus.FAILED, finished_at=sa.func.now())
        )
        await writer.commit()
        await _sent(writer, heard)
        missed = []
        for fact, write in writes.items():
            await writer.execute(write)
            await writer.commit()
            if (await _sent(writer, heard)).count(retry) != 1:
                missed.append(fact)
        assert not missed, "; ".join(missed)


async def test_a_retry_state_subject_is_heard_by_whoever_may_read_its_group(
    session, users
) -> None:
    """`run_group_retry:` follows the group's own read rule."""
    mine = await _custom_run_group(session, users["contributor"])
    theirs = await _custom_run_group(session, users["reviewer"])
    viewer = await DatabasePrincipalRepository.read_principal(
        session, users["contributor"]
    )
    assert viewer is not None
    asked = [
        f"run_group_retry:{mine.group_id}",
        f"run_group_retry:{theirs.group_id}",
        "run_group_retry:not-a-uuid",
    ]
    assert await readable_subjects(session, viewer, asked) == {
        f"run_group_retry:{mine.group_id}"
    }
