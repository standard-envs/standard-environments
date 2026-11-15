"""Live retry state: `run_group_retry:<group id>` is sent by the writes that can change
a group's retry state, and heard by whoever may read the group."""

from __future__ import annotations

import re
from decimal import Decimal
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_analyses_api import _custom_run_group
from test_custom_benchmark_rounds_api import OWNER, _benchmark, _digest, _group
from test_live_changes import _heard, _job, _registry, _sent, _shadow, _subjects
from test_migrations import _alembic_config

from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    GcpZoneStockout,
    Job,
    JobGatewayRoute,
    JobProviderPhase,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupPlacementDecision,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    Task,
    Trial,
    TrialReward,
    User,
)
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.live_changes import readable_subjects
from ge_api.services.run_group_retries import read_run_group_operator_retry_state
from ge_api.services.run_group_summaries import store_run_group
from ge_api.services.run_groups import _run_group_reads
from ge_api.services.run_outputs import LOCAL_SHIP_PHASE
from ge_api.testing import temporary_migrated_database
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.models.task import TaskVisibility
from ge_core.models.trial import CredentialSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

MIGRATIONS = Path(__file__).parents[1] / "migrations/versions"
RETRY_MIGRATION = MIGRATIONS / "20261115_retry_state_missed_wakes.py"
#: The retry triggers as first released, which the current migration replaces.
PREVIOUS_MIGRATION = MIGRATIONS / "20261114_live_run_group_retry.py"
PREVIOUS_REVISION = "f0d2dd002eee"

#: What `read_run_group_operator_retry_state` and its helpers read that a write after
#: insert can change, by table and column; a table with none counts its rows alone.
RETRY_READ: dict[str, dict[str, str]] = {
    "job_submissions": {
        "status": "every count filters on the current execution's run status",
        "finished_at": "a reopened group compares a cancelled run's finish to it",
        "cancel_requested_at": "a cancelled run is neither pending, failed nor kept",
        "terminal_status": "a recoverable result is a failed run whose VM succeeded",
        "failure_stage": "the registry's retryable pair; a Regrade needs `grader`",
        "failure_reason": "the registry's retryable pair",
        "failure_retryable": "a registry failure retries only when flagged",
        "retained_output_ref": "a Regrade's agent output; a remote lane's run tree",
        "purged_at": "a purged run recovers no result and fills no void rerun",
    },
    "jobs": {},  # Harbor's row: its presence ends a recoverable result
    "job_gateway_routes": {},  # a route stops a Regrade
    "job_provider_phases": {
        "output_digest": "a local lane's shipped run tree lets a void trial regrade",
    },
    "trials": {
        "job_id": "a job's trials are its void reruns and its Regrade's trial",
        "finished_at": "the order void trials take a job's free slots",
        "exception_type": "a void trial; Harbor's recorded regrade refusal",
        "harbor_payload": "a failed attempt, its agent output and regrade refusal",
    },
    "trial_rewards": {
        "dimension": "a complete grade needs a scored primary `reward`",
        "status": "an errored reward voids its trial",
    },
    "run_groups": {
        "cancel_requested_at": "a cancelled group retries what its cancel stopped",
        "reopened_at": "a reopened group retries what its cancel stopped before",
        "launch_request": "a rerun's `rerun_of`, set after its insert, holds its "
        "tasks; the whole column, as a QA evaluation's `qa_proposal_id` wakes one "
        "group once",
    },
    "custom_benchmark_tasks": {
        "ordinal": "newer versions are listed in member order, which a reorder moves",
        "task_id": "a member's version: a newer one is offered as the latest",
        "task_digest": "a member joins its exact task version by digest",
    },
    "campaign_tasks": {
        "task_id": "a tile's task: retried for joiners, offered when newer",
        "state = 'open'": "a newer version is offered only while its tile is open, and "
        "no other tile state is read",
    },
    "campaigns": {
        "status": "a live campaign's tiles are offered and its tasks retry",
    },
    "run_group_attempt_executions": {
        "job_id": "the current execution's job, and a Regrade's one-slot rule",
        "automatic_retry_decision": "undecided is pending, decided is the operator's",
        "replaces_trial_id": "a replaced trial owes no void rerun",
    },
    "run_group_attempt_current_executions": {
        "attempt_number": "which execution a slot counts",
        "job_id": "which execution a slot counts",
    },
}

#: What the read uses that no row watches because no later write can change a returned
#: field: each reason names its only writers, so a new writer moves it to `RETRY_READ`.
RETRY_FIXED: dict[str, dict[str, str]] = {
    "job_submissions": {
        "environment": "set at submission; nothing assigns it later",
        "estimated_usd": "set at submission (store.py enqueue, the retry clone)",
        "sandbox_graded_in_place": "set at submission (jobs, retries, harbor_checks)",
        "retry_of_trial_id": "set when a regrade job is created (jobs.py:2221)",
        "grading_purpose": "set when a regrade job is created (jobs.py:2222)",
        "output_dir": "`record_handle` writes it while the job runs and the read keeps "
        "only succeeded runs' trees; CLI imports' jobs join no group",
        "harbor_job_config": "later writes stamp lanes, the runner image, analysis and "
        "CLI keys, or a local regrade's source; the read uses `agents`, `n_attempts` "
        "and a `cas` regrade source",
    },
    "job_model_routes": {"row": "written with its job; nothing updates it"},
    "job_model_targets": {"row": "written with its route; nothing updates it"},
    "tasks": {
        "org": "a task row is one version: no writer changes its identity",
        "name": "a task row is one version: no writer changes its identity",
        "version": "a task row is one version: no writer changes its identity",
        "digest": "a task row is one version: no writer changes its identity",
        "archive_digest": "its one later writer (`bundle_restore`) re-stores the "
        "same verified bytes, so a Regrade refusal reads the same `task.toml`",
    },
    "canonical_dataset_tasks": {
        "row": "a publish inserts a new dataset's members; nothing updates them"
    },
    "run_group_tasks": {"row": "a rerun's tasks commit with its `rerun_of`"},
    "run_group_attempt_slots": {
        "target_ordinal": "set when the slot is planned",
        "sample_ordinal": "set when the slot is planned",
    },
    "run_group_attempt_executions": {"task_id": "set when the execution is made"},
}

#: The asker's access wakes nothing: each read checks it and so does every action, and
#: an open row can show a stale answer until its next read (on its group's facts).
RETRY_ACCESS: dict[str, dict[str, str]] = {
    "users": {"role": "an admin runs any task; a contributor may edit a grant"},
    "tasks": {
        "visibility": "`runnable_to`: a public, listed or shared task",
        "contributor_id": "`runnable_to`: the asker's own task",
        "state": "`runnable_to`: a listed task runs once accepted",
    },
    "task_shares": {"row": "`runnable_to`: a task shared with the asker"},
    "custom_benchmark_shares": {"row": "a benchmark grant: its members and launch"},
    "custom_benchmarks": {
        "owner_id": "Run again needs Edit access, which the owner has",
        "visibility": "a published benchmark's members run for any account",
        "archived_at": "an archived benchmark launches nothing",
        "deletion_started_at": "a benchmark being deleted launches nothing",
    },
    "skill2env_task_origins": {
        "security_approved_at": "an unapproved generated task runs for no one else"
    },
    "run_groups": {
        "submitted_by": "only its submitter, or an admin, reads retry state",
        "owner_only": "an owner-only group shuts an admin out",
    },
}


async def test_a_retry_state_hears_the_groups_of_each_written_row(session) -> None:
    """A retry's job, its Harbor row, route, trials and rewards name the group they run
    for, as do a trial-page regrade of its trial and that regrade's trials, rewards."""
    group, job, trial, slot = uuid4(), uuid4(), uuid4(), uuid4()
    regrade, regraded, benchmark, campaign = uuid4(), uuid4(), uuid4(), uuid4()
    task = uuid4()
    await _shadow(session, "run_group_jobs", "group_id uuid, job_id uuid")
    await _shadow(
        session,
        "run_groups",
        "group_id uuid, custom_benchmark_id uuid, campaign_id uuid",
        ((group, "uuid"), (benchmark, "uuid"), (campaign, "uuid")),
        ((uuid4(), "uuid"), (uuid4(), "uuid"), (uuid4(), "uuid")),
    )
    await _shadow(
        session,
        "run_group_attempt_executions",
        "group_id uuid, job_id uuid",
        ((group, "uuid"), (job, "uuid")),
    )
    await _shadow(
        session,
        "run_group_attempt_slots",
        "slot_id uuid, group_id uuid, task_id uuid",
        ((slot, "uuid"), (group, "uuid"), (task, "uuid")),
    )
    await _shadow(
        session,
        "tasks",
        "task_id uuid, org text, name text, version integer",
        ((task, "uuid"), ("o", "text"), ("t", "text"), (1, "integer")),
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
        "job_provider_phases": [
            f"SELECT {uid(j)} AS job_id, 'grader' AS phase" for j in (job, regrade)
        ],
        "trials": [
            f"SELECT {uid(t)} AS trial_id, {uid(j)} AS job_id"
            for t, j in ((trial, job), (regraded, regrade))
        ],
        "trial_rewards": [f"SELECT {uid(t)} AS trial_id" for t in (trial, regraded)],
        "run_groups": [
            f"SELECT {uid(group)} AS group_id, CAST(NULL AS jsonb) AS launch_request"
        ],
        "custom_benchmark_tasks": [f"SELECT {uid(benchmark)} AS benchmark_id"],
        "campaign_tasks": [
            f"SELECT {uid(campaign)} AS campaign_id, {uid(task)} AS task_id"
        ],
        "campaigns": [f"SELECT {uid(campaign)} AS campaign_id"],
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
        # An entry is a column or an expression led by one (`state = 'open'`).
        named = list(dict.fromkeys(column.split()[0] for column in columns))
        assert f"after update of {', '.join(named)} on" in update, table
        assert set(re.findall(r"new\.(\w+)", update)) == set(named), table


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


def test_the_retry_registry_watches_every_fact_the_retry_read_uses() -> None:
    """`RETRY_TABLES` watches exactly the tables and columns `RETRY_READ` names: a fact
    it drops leaves a page stale, and one it adds needs its reason written here."""
    watched = {
        table: set(columns)
        for table, _, columns in _registry(RETRY_MIGRATION, "RETRY_TABLES")
    }
    assert watched == {table: set(facts) for table, facts in RETRY_READ.items()}


def test_each_retry_read_fact_has_one_place() -> None:
    """A fact the read uses is watched, fixed or the asker's access, never two of them:
    one listed twice would hide a trigger it needs or keep one it does not."""
    places = [
        {(table, column) for table, facts in place.items() for column in facts}
        for place in (RETRY_READ, RETRY_FIXED, RETRY_ACCESS)
    ]
    assert all(not a & b for a, b in combinations(places, 2))


def _job_of(task: Task, status: RunStatus = RunStatus.PENDING) -> JobSubmission:
    """A run of *task* by its owner, as submission writes it."""
    return JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        task_id=task.task_id,
        status=status,
        harbor_job_config={},
    )


def _trial_of(job: JobSubmission, task: Task, name: str) -> Trial:
    """One ingested trial of *job*, with no reward yet."""
    return Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name=name,
        task_id=task.task_id,
        task_name=task.name,
        agent_name="codex",
        harbor_payload={},
        credential_source=CredentialSource.BYO_API_KEY,
    )


def _campaign_row(benchmark: CustomBenchmark, status: str = "open") -> dict[str, Any]:
    """An owner's campaign on *benchmark*, as a start writes it."""
    return dict(
        campaign_id=uuid4(),
        custom_benchmark_id=benchmark.benchmark_id,
        started_by=OWNER,
        status=status,
        setup={},
        harness="codex",
        harness_version="0.155.0",
        provider="openai",
        model="gpt-5.4-mini",
        task_total=2,
    )


def _tile(campaign: Campaign, task: Task, ordinal: int) -> CampaignTask:
    """*campaign*'s open tile for *task*, as a start writes it."""
    return CampaignTask(
        campaign_id=campaign.campaign_id,
        task_id=task.task_id,
        ordinal=ordinal,
        task_name=task.name,
        state="open",
    )


async def _retry_group(factory) -> SimpleNamespace:
    """A campaign group: slot A ran `j1` (current) then `j2`, slot B `j3`; `j1` kept
    `tr`; `j4`, `j5` run for no slot; `t3`, `t4` (`t2`'s next version) are a groupless
    benchmark's members."""
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark, (t1, t2) = await _benchmark(seed, count=2)
        groupless, (t3, t4) = await _benchmark(seed, count=2)
        # A tile moves only to its task's newer version (`follow_new_versions`).
        t4.name, t4.version = t2.name, t2.version + 1
        campaign = Campaign(**_campaign_row(benchmark))
        seed.add(campaign)
        await seed.flush()
        seed.add(_tile(campaign, t1, 0))
        group = await _group(seed, benchmark, [t1, t2])
        group.campaign_id = campaign.campaign_id
        seed.add(RunGroupTarget(group_id=group.group_id, ordinal=0, harness="codex"))
        seed.add(
            RunGroupSampleOrdinal(
                group_id=group.group_id, sample_ordinal=0, n_attempts=1
            )
        )
        j1, j2, j4 = _job_of(t1, RunStatus.RUNNING), _job_of(t1), _job_of(t1)
        j3, j5 = _job_of(t2), _job_of(t2)
        seed.add_all((j1, j2, j3, j4, j5))
        await seed.flush()
        slots = {}
        for name, task, job in (("a", t1, j1), ("b", t2, j3)):
            slot = RunGroupAttemptSlot(
                slot_id=uuid4(),
                group_id=group.group_id,
                task_id=task.task_id,
                target_ordinal=0,
                sample_ordinal=0,
            )
            seed.add(slot)
            seed.add(
                RunGroupJob(
                    group_id=group.group_id, task_id=task.task_id, job_id=job.job_id
                )
            )
            await seed.flush()
            ids = dict(
                slot_id=slot.slot_id, group_id=group.group_id, task_id=task.task_id
            )
            seed.add(RunGroupAttemptInitialJob(**ids, job_id=job.job_id))
            seed.add(
                RunGroupAttemptExecution(**ids, attempt_number=0, job_id=job.job_id)
            )
            slots[name] = slot
        await seed.flush()
        a = slots["a"]
        seed.add(
            RunGroupAttemptExecution(
                slot_id=a.slot_id,
                group_id=group.group_id,
                task_id=t1.task_id,
                attempt_number=1,
                job_id=j2.job_id,
                predecessor_attempt_number=0,
                predecessor_job_id=j1.job_id,
            )
        )
        seed.add(
            RunGroupAttemptCurrentExecution(
                slot_id=a.slot_id, attempt_number=0, job_id=j1.job_id
            )
        )
        # Ingest writes Harbor's row before its trials; `j3` has none yet.
        seed.add_all(Job(job_id=j.job_id, harbor_payload={}) for j in (j1, j2))
        await seed.flush()
        tr = _trial_of(j1, t1, "kept")
        seed.add(tr)
        await seed.commit()
    return SimpleNamespace(
        group=group,
        campaign=campaign,
        groupless=groupless,
        t1=t1,
        t2=t2,
        t3=t3,
        t4=t4,
        a=a,
        b=slots["b"],
        tr=tr,
        j1=j1,
        j2=j2,
        j3=j3,
        j4=j4,
        j5=j5,
    )


#: One write: its label, the watched columns it changes, the statement, and the group
#: whose retry state it must wake (None: it must wake none).
RetryWrite = tuple[str, frozenset[str], Any, UUID | None]


def _retry_writes(s: SimpleNamespace) -> dict[str, list[RetryWrite]]:
    """Per table, writes to `_retry_group`'s rows as production makes them: an insert,
    an unrelated column, each watched column changed, and a delete."""
    g, now = s.group.group_id, sa.func.now()
    j1, tr, other = s.j1.job_id, s.tr.trial_id, uuid4()

    def watched(statement: Any, *columns: str, group: UUID = g) -> RetryWrite:
        """A write of *columns* (none: an insert or delete) that must wake *group*."""
        label = ", ".join(columns) or type(statement).__name__.lower()
        return label, frozenset(columns), statement, group

    def unrelated(statement: Any, column: str) -> RetryWrite:
        """A write that must wake no retry state: of an unwatched *column*, or of a
        row no group reads."""
        return f"unrelated {column}", frozenset(), statement, None

    job = sa.update(JobSubmission).where(JobSubmission.job_id == j1)
    route = sa.update(JobGatewayRoute).where(JobGatewayRoute.job_id == j1)
    phase = sa.update(JobProviderPhase).where(JobProviderPhase.job_id == j1)
    agent = phase.where(JobProviderPhase.phase == "agent")
    trial = sa.update(Trial).where(Trial.trial_id == other)
    reward = sa.update(TrialReward).where(TrialReward.trial_id == tr)
    group = sa.update(RunGroup).where(RunGroup.group_id == g)
    replacement = (
        RunGroupAttemptExecution.slot_id == s.a.slot_id,
        RunGroupAttemptExecution.attempt_number == 1,
    )
    execution = sa.update(RunGroupAttemptExecution).where(*replacement)
    b_retry = (
        RunGroupAttemptExecution.slot_id == s.b.slot_id,
        RunGroupAttemptExecution.attempt_number == 1,
    )
    current = sa.update(RunGroupAttemptCurrentExecution)
    bench, c = s.group.custom_benchmark_id, s.campaign.campaign_id
    member = sa.update(CustomBenchmarkTask).where(
        CustomBenchmarkTask.benchmark_id == bench
    )
    tile = sa.update(CampaignTask).where(CampaignTask.campaign_id == c)
    joinless = _campaign_row(s.groupless, status="starting")
    return {
        "custom_benchmark_tasks": [
            watched(
                sa.insert(CustomBenchmarkTask).values(
                    benchmark_id=bench,
                    ordinal=2,
                    task_id=s.t3.task_id,
                    task_digest=s.t3.digest,
                )
            ),
            unrelated(
                sa.update(CustomBenchmarkTask)
                .where(
                    CustomBenchmarkTask.benchmark_id == s.groupless.benchmark_id,
                    CustomBenchmarkTask.task_id == s.t4.task_id,
                )
                .values(ordinal=5),
                "ordinal of a benchmark no group ran",
            ),
            watched(
                member.where(CustomBenchmarkTask.task_id == s.t1.task_id).values(
                    ordinal=5
                ),
                "ordinal",
            ),
            # A task fix moves a member's task and digest together (FK).
            watched(
                member.where(CustomBenchmarkTask.task_id == s.t2.task_id).values(
                    task_id=s.t4.task_id, task_digest=s.t4.digest
                ),
                "task_id",
                "task_digest",
            ),
            watched(
                sa.delete(CustomBenchmarkTask).where(
                    CustomBenchmarkTask.benchmark_id == bench,
                    CustomBenchmarkTask.task_id == s.t3.task_id,
                )
            ),
        ],
        "campaign_tasks": [
            watched(
                sa.insert(CampaignTask).values(
                    campaign_id=c,
                    task_id=s.t2.task_id,
                    ordinal=1,
                    task_name=s.t2.name,
                    state="open",
                )
            ),
            unrelated(
                tile.where(CampaignTask.task_id == s.t1.task_id).values(return_count=1),
                "return_count",
            ),
            # A claim names its contributor with the state (CHECK).
            watched(
                tile.where(CampaignTask.task_id == s.t1.task_id).values(
                    state="claimed", contributor_user_id=OWNER
                ),
                "state = 'open'",
            ),
            unrelated(
                tile.where(CampaignTask.task_id == s.t1.task_id).values(
                    state="running"
                ),
                "state claimed to running",
            ),
            unrelated(
                tile.where(CampaignTask.task_id == s.t1.task_id).values(
                    state="finished", reward=1.0
                ),
                "state running to finished",
            ),
            watched(
                tile.where(CampaignTask.task_id == s.t2.task_id).values(
                    task_id=s.t4.task_id
                ),
                "task_id",
            ),
            watched(
                sa.delete(CampaignTask).where(
                    CampaignTask.campaign_id == c,
                    CampaignTask.task_id == s.t4.task_id,
                )
            ),
        ],
        "campaigns": [
            unrelated(
                sa.insert(Campaign).values(**joinless), "campaign no group joined"
            ),
            unrelated(
                sa.update(Campaign)
                .where(Campaign.campaign_id == c)
                .values(running_count=1),
                "running_count",
            ),
            watched(
                sa.update(Campaign)
                .where(Campaign.campaign_id == c)
                .values(status="complete"),
                "status",
            ),
            unrelated(
                sa.delete(Campaign).where(
                    Campaign.campaign_id == joinless["campaign_id"]
                ),
                "delete of a campaign no group joined",
            ),
        ],
        "job_submissions": [
            # A trial-page regrade of the group's trial joins no group itself.
            watched(
                sa.insert(JobSubmission).values(
                    job_id=other,
                    kind="harbor_run",
                    submitted_by=OWNER,
                    status=RunStatus.PENDING,
                    harbor_job_config={},
                    retry_of_trial_id=tr,
                )
            ),
            unrelated(
                job.values(external_ref="batch/projects/p/jobs/j"), "external_ref"
            ),
            watched(job.values(status=RunStatus.FAILED), "status"),
            watched(job.values(finished_at=now), "finished_at"),
            watched(job.values(cancel_requested_at=now), "cancel_requested_at"),
            watched(job.values(terminal_status=RunStatus.SUCCEEDED), "terminal_status"),
            watched(job.values(failure_stage="grader"), "failure_stage"),
            watched(
                job.values(failure_reason="terminal_result_processing_failed"),
                "failure_reason",
            ),
            watched(job.values(failure_retryable=True), "failure_retryable"),
            watched(
                job.values(retained_output_ref="cas://agent-output"),
                "retained_output_ref",
            ),
            watched(job.values(purged_at=now), "purged_at"),
            watched(sa.delete(JobSubmission).where(JobSubmission.job_id == other)),
        ],
        "jobs": [
            watched(sa.insert(Job).values(job_id=s.j3.job_id, harbor_payload={})),
            unrelated(
                sa.update(Job)
                .where(Job.job_id == s.j3.job_id)
                .values(n_total_trials=2),
                "n_total_trials",
            ),
            watched(sa.delete(Job).where(Job.job_id == s.j3.job_id)),
        ],
        "job_gateway_routes": [
            watched(
                sa.insert(JobGatewayRoute).values(
                    job_id=j1,
                    gateway_id="https://gateway.example",
                    key_alias=str(j1),
                    model="model",
                    secret_ref=f"secret://gateway/{j1}",
                )
            ),
            unrelated(route.values(model="other"), "model"),
            watched(sa.delete(JobGatewayRoute).where(JobGatewayRoute.job_id == j1)),
        ],
        "job_provider_phases": [
            watched(
                sa.insert(JobProviderPhase).values(
                    job_id=j1,
                    phase=LOCAL_SHIP_PHASE,
                    provider="docker",
                    external_job_name=str(j1),
                )
            ),
            unrelated(phase.values(state="SUCCEEDED"), "state"),
            # A remote lane reports its other phases; the read keeps the grader's tree.
            unrelated(
                sa.insert(JobProviderPhase).values(
                    job_id=j1, phase="agent", provider="gcpbatch", external_job_name="a"
                ),
                "insert of another phase",
            ),
            unrelated(
                agent.values(output_digest=_digest("agent-tree")),
                "output_digest of another phase",
            ),
            unrelated(
                sa.delete(JobProviderPhase).where(
                    JobProviderPhase.job_id == j1, JobProviderPhase.phase == "agent"
                ),
                "delete of another phase",
            ),
            watched(phase.values(output_digest=_digest("run-tree")), "output_digest"),
            watched(sa.delete(JobProviderPhase).where(JobProviderPhase.job_id == j1)),
        ],
        "trials": [
            watched(
                sa.insert(Trial).values(
                    trial_id=other,
                    job_id=j1,
                    trial_name="another",
                    task_id=s.t1.task_id,
                    task_name=s.t1.name,
                    agent_name="codex",
                    harbor_payload={},
                    credential_source=CredentialSource.BYO_API_KEY,
                )
            ),
            unrelated(trial.values(n_output_tokens=7), "n_output_tokens"),
            watched(trial.values(job_id=s.j2.job_id), "job_id"),
            watched(trial.values(finished_at=now), "finished_at"),
            watched(
                trial.values(exception_type="TaskImageBuildError"), "exception_type"
            ),
            watched(
                trial.values(harbor_payload={"attempt_outcome": "failed"}),
                "harbor_payload",
            ),
            watched(sa.delete(Trial).where(Trial.trial_id == other)),
        ],
        "trial_rewards": [
            watched(
                sa.insert(TrialReward).values(
                    trial_id=tr, dimension="reward", value=1, status="scored"
                )
            ),
            unrelated(reward.values(value=0.5), "value"),
            watched(reward.values(dimension="accuracy"), "dimension"),
            watched(
                reward.values(
                    status="errored", value=None, error="judge died", kind="judge"
                ),
                "status",
            ),
            watched(sa.delete(TrialReward).where(TrialReward.trial_id == tr)),
        ],
        "run_groups": [
            watched(
                sa.insert(RunGroup).values(
                    group_id=other,
                    custom_benchmark_id=s.group.custom_benchmark_id,
                    dataset_manifest_digest=_digest("manifest"),
                    submitted_by=OWNER,
                    idempotency_key=uuid4().hex,
                    request_digest=_digest(f"request-{other}"),
                    task_set_digest=_digest("set"),
                    n_attempts=1,
                    selected_task_count=1,
                    target_count=1,
                    retry_max_retries=0,
                    retry_spend_ceiling_usd=Decimal(0),
                    planned_trial_count=1,
                    environment="docker",
                ),
                group=other,
            ),
            unrelated(group.values(paused_at=now), "paused_at"),
            watched(group.values(cancel_requested_at=now), "cancel_requested_at"),
            watched(group.values(reopened_at=now), "reopened_at"),
            watched(
                group.values(launch_request={"selection_mode": "all", "run": {}}),
                "launch_request",
            ),
            watched(sa.delete(RunGroup).where(RunGroup.group_id == other), group=other),
        ],
        "run_group_attempt_executions": [
            watched(
                sa.insert(RunGroupAttemptExecution).values(
                    slot_id=s.b.slot_id,
                    group_id=g,
                    task_id=s.t2.task_id,
                    attempt_number=1,
                    job_id=s.j5.job_id,
                    predecessor_attempt_number=0,
                    predecessor_job_id=s.j3.job_id,
                )
            ),
            unrelated(execution.values(next_attempt_at=now), "next_attempt_at"),
            watched(execution.values(job_id=s.j4.job_id), "job_id"),
            watched(
                execution.values(
                    automatic_retry_decision="retry_count_exhausted",
                    automatic_retry_evaluated_at=now,
                ),
                "automatic_retry_decision",
            ),
            watched(execution.values(replaces_trial_id=tr), "replaces_trial_id"),
            watched(sa.delete(RunGroupAttemptExecution).where(*b_retry)),
        ],
        "run_group_attempt_current_executions": [
            watched(
                sa.insert(RunGroupAttemptCurrentExecution).values(
                    slot_id=s.b.slot_id, attempt_number=0, job_id=s.j3.job_id
                )
            ),
            unrelated(
                current.where(
                    RunGroupAttemptCurrentExecution.slot_id == s.a.slot_id
                ).values(updated_at=now),
                "updated_at",
            ),
            # A slot's current execution moves its attempt and job together (FK).
            watched(
                current.where(
                    RunGroupAttemptCurrentExecution.slot_id == s.a.slot_id
                ).values(attempt_number=1, job_id=s.j2.job_id),
                "attempt_number",
                "job_id",
            ),
            watched(
                sa.delete(RunGroupAttemptCurrentExecution).where(
                    RunGroupAttemptCurrentExecution.slot_id == s.b.slot_id
                )
            ),
        ],
    }


@pytest.mark.parametrize("table", sorted(RETRY_READ))
async def test_each_watched_write_wakes_its_groups_retry_state_alone(
    isolated_engine, table: str
) -> None:
    """A committed write of each `RETRY_READ` fact, an insert and a delete each send the
    right group's `run_group_retry:`; a write of an unrelated column sends none."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    writes = _retry_writes(await _retry_group(factory))[table]
    assert {c for _, columns, _, _ in writes for c in columns} == set(RETRY_READ[table])
    assert {type(statement) for _, _, statement, _ in writes} == {
        sa.Insert,
        sa.Update,
        sa.Delete,
    }
    assert any(group is None for *_, group in writes), table
    wrong = []
    async with _heard(isolated_engine) as heard, factory() as writer:
        for label, _, statement, group in writes:
            await writer.execute(statement)
            await writer.commit()
            sent = await _sent(writer, heard)
            retry = {s for s in sent if s.startswith("run_group_retry:")}
            if retry != ({f"run_group_retry:{group}"} if group else set()):
                wrong.append(f"{label} sent {sorted(retry)}")
    assert not wrong, f"{table}: " + "; ".join(wrong)


async def _woken(engine, factory, statement: Any) -> set[str]:
    """The `run_group_retry:` subjects one committed *statement* sends."""
    async with _heard(engine) as heard, factory() as writer:
        await writer.execute(statement)
        await writer.commit()
        sent = await _sent(writer, heard)
    return {s for s in sent if s.startswith("run_group_retry:")}


async def test_a_member_write_wakes_compared_and_cancelled_groups_too(
    isolated_engine, tmp_path: Path
) -> None:
    """A compared or cancelled group's Run again reads its benchmark's members, so a
    member write wakes every group on the benchmark and no other."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    s = await _retry_group(factory)
    async with factory() as seed:
        benchmark = await seed.get(CustomBenchmark, s.group.custom_benchmark_id)
        assert benchmark is not None
        compared = await _group(seed, benchmark, [s.t1])
        compared.comparison_id = uuid4()
        cancelled = await _group(seed, benchmark, [s.t1])
        cancelled.cancel_requested_at = sa.func.now()
        elsewhere = await _group(seed, s.groupless, [s.t3])
        await seed.commit()
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    storage = LocalFileStorage(tmp_path)

    async def can_run_again() -> list[bool]:
        """Run again for the compared and the cancelled group, as the owner reads it."""
        async with factory() as reader:
            return [
                (
                    await read_run_group_operator_retry_state(
                        reader, group.group_id, owner, storage
                    )
                ).can_run_again
                for group in (compared, cancelled)
            ]

    assert await can_run_again() == [True, True]
    woken = await _woken(
        isolated_engine,
        factory,
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id
        ),
    )
    assert woken == {
        f"run_group_retry:{g}"
        for g in (s.group.group_id, compared.group_id, cancelled.group_id)
    }
    assert f"run_group_retry:{elsewhere.group_id}" not in woken
    assert await can_run_again() == [False, False]


@pytest.mark.parametrize(
    "write", ["tile delete", "claimed tile delete", "campaign complete"]
)
async def test_a_campaign_write_wakes_a_cancelled_joiners_group_it_retries(
    isolated_engine, tmp_path: Path, write: str
) -> None:
    """A cancelled joiner's group retries a pinned tile, open or not, that it may not
    otherwise run: unpinning the tile wakes it; a campaign write wakes every group."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    s = await _retry_group(factory)
    joiner = "joiner"
    async with factory() as seed:
        seed.add(User(user_id=joiner, role=Role.CONTRIBUTOR, display_name="Joiner"))
        benchmark = await seed.get(CustomBenchmark, s.group.custom_benchmark_id)
        assert benchmark is not None
        # Published, so its campaign is readable; private `t3` is pinned, not a member.
        benchmark.visibility, benchmark.published_at = "public", sa.func.now()
        pinned = await seed.get(Task, s.t3.task_id)
        assert pinned is not None
        pinned.visibility = TaskVisibility.PRIVATE
        tile = _tile(s.campaign, s.t3, 1)
        if write == "claimed tile delete":
            tile.state, tile.contributor_user_id = "claimed", OWNER
        seed.add(tile)
        joined = await _group(seed, benchmark, [s.t3], submitted_by=joiner)
        joined.campaign_id = s.campaign.campaign_id
        joined.cancel_requested_at = sa.func.now()
        seed.add(RunGroupTarget(group_id=joined.group_id, ordinal=0, harness="codex"))
        seed.add(
            RunGroupSampleOrdinal(
                group_id=joined.group_id, sample_ordinal=0, n_attempts=1
            )
        )
        failed = _job_of(s.t3, RunStatus.FAILED)
        failed.submitted_by = joiner
        seed.add(failed)
        await seed.flush()
        slot = RunGroupAttemptSlot(
            slot_id=uuid4(),
            group_id=joined.group_id,
            task_id=s.t3.task_id,
            target_ordinal=0,
            sample_ordinal=0,
        )
        seed.add(slot)
        seed.add(
            RunGroupJob(
                group_id=joined.group_id, task_id=s.t3.task_id, job_id=failed.job_id
            )
        )
        await seed.flush()
        ids = dict(slot_id=slot.slot_id, group_id=joined.group_id, task_id=s.t3.task_id)
        seed.add(RunGroupAttemptInitialJob(**ids, job_id=failed.job_id))
        seed.add(
            RunGroupAttemptExecution(**ids, attempt_number=0, job_id=failed.job_id)
        )
        await seed.flush()
        seed.add(
            RunGroupAttemptCurrentExecution(
                slot_id=slot.slot_id, attempt_number=0, job_id=failed.job_id
            )
        )
        await seed.commit()
    reader_principal = Principal(user_id=joiner, role=Role.CONTRIBUTOR)
    storage = LocalFileStorage(tmp_path)

    async def counts() -> tuple[int, int]:
        """The joiner's retryable and unavailable counts for its cancelled group."""
        async with factory() as reader:
            state = await read_run_group_operator_retry_state(
                reader, joined.group_id, reader_principal, storage
            )
        return state.retryable_count, state.unavailable_count

    assert await counts() == (1, 0)
    c = s.campaign.campaign_id
    statement = (
        sa.delete(CampaignTask).where(
            CampaignTask.campaign_id == c, CampaignTask.task_id == s.t3.task_id
        )
        if write != "campaign complete"
        else sa.update(Campaign)
        .where(Campaign.campaign_id == c)
        .values(status="complete")
    )
    woken = await _woken(isolated_engine, factory, statement)
    # `s.group` holds no slot for `t3`, so only the campaign's own write wakes it.
    groups = [joined] if write != "campaign complete" else [s.group, joined]
    assert woken == {f"run_group_retry:{g.group_id}" for g in groups}
    assert await counts() == (0, 1)


async def test_only_a_tile_leaving_or_entering_open_wakes_the_groups_holding_it(
    isolated_engine,
) -> None:
    """The read asks only whether a tile is open: a claim and a return wake the groups
    with a slot for its task once, and none else; running or finishing wakes none."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    s = await _retry_group(factory)
    async with factory() as seed:
        benchmark = await seed.get(CustomBenchmark, s.group.custom_benchmark_id)
        assert benchmark is not None
        other = await _group(seed, benchmark, [s.t1])
        other.campaign_id = s.campaign.campaign_id
        await seed.commit()
    tile = sa.update(CampaignTask).where(
        CampaignTask.campaign_id == s.campaign.campaign_id,
        CampaignTask.task_id == s.t1.task_id,
    )
    claim = tile.values(state="claimed", contributor_user_id=OWNER)
    back = tile.values(state="open", contributor_user_id=None)
    # `other` is on the campaign with `t1` as a task but holds no slot for it.
    holding = [f"run_group_retry:{s.group.group_id}"]
    for statement, expected in (
        (claim, holding),
        (back, holding),
        (claim, holding),
        (tile.values(state="running"), []),
        (tile.values(state="finished", reward=1.0), []),
    ):
        async with _heard(isolated_engine) as heard, factory() as writer:
            await writer.execute(statement)
            await writer.commit()
            sent = await _sent(writer, heard)
        assert sorted(x for x in sent if x.startswith("run_group_retry:")) == expected


async def test_a_rerun_launch_wakes_its_source_group(isolated_engine) -> None:
    """A rerun stores `rerun_of` after its insert; its tasks leave the source's newer
    versions, so that write wakes the source as well as the rerun."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    s = await _retry_group(factory)
    async with factory() as seed:
        benchmark = await seed.get(CustomBenchmark, s.group.custom_benchmark_id)
        assert benchmark is not None
        rerun = await _group(seed, benchmark, [s.t1])
        await seed.commit()
    woken = await _woken(
        isolated_engine,
        factory,
        sa.update(RunGroup)
        .where(RunGroup.group_id == rerun.group_id)
        .values(
            launch_request={
                "selection_mode": "all",
                "run": {},
                "rerun_of": str(s.group.group_id),
            }
        ),
    )
    assert woken == {f"run_group_retry:{g}" for g in (s.group.group_id, rerun.group_id)}
