"""Live retry state: `run_group_retry:<group id>` is sent by the writes that can change
a group's retry state, and heard by whoever may read the group."""

from __future__ import annotations

from itertools import combinations
from pathlib import Path
from typing import Any
from uuid import uuid4

import sqlalchemy as sa
from alembic import command
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_analyses_api import _custom_run_group
from test_custom_benchmark_rounds_api import OWNER, _benchmark, _group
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
from ge_api.services.custom_benchmarks import _rewrite_members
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
RETRY_WATCH_MIGRATION = MIGRATIONS / "20261122_retry_watch_source_proof.py"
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
    "jobs": {
        "n_total_trials": "a source's planned trials decide if its calls prove one",
    },  # Harbor's row itself ends a recoverable result
    "job_gateway_routes": {
        "judge_model": "a judge on the agent's gateway withholds the job's calls",
    },  # a route stops a Regrade
    "job_provider_phases": {
        "output_digest": "a local lane's shipped run tree lets a void trial regrade",
    },
    "trials": {
        "job_id": "a job's trials are its void reruns and its Regrade's trial",
        "finished_at": "the order void trials take a job's free slots",
        "exception_type": "a void trial; Harbor's recorded regrade refusal",
        "harbor_payload": "a failed attempt, its agent output and regrade refusal",
        "task_id": "joins a Regrade's task and feeds `recorded_version_refusal`; the "
        "ingest upsert writes it",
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
        "campaign_id": "pins a joiner's tile task and offers a newer version; its "
        "key nulls it when a start whose last commit lost its ack deletes the campaign",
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
        "kind": "enqueue (store.py) and retry clones set it on insert; no later writer",
        "environment": "set at submission; nothing assigns it later",
        "estimated_usd": "set at submission (store.py enqueue, the retry clone)",
        "sandbox_graded_in_place": "set at submission (jobs, retries, harbor_checks)",
        "retry_of_trial_id": "set when a regrade job is created (jobs.py:2221)",
        "source_agent_job_id": "set on regrade creation; its source FK is RESTRICT",
        "source_agent_provenance": "set once when a regrade job is created",
        "grading_purpose": "set when a regrade job is created (jobs.py:2222)",
        "output_dir": "`record_handle` writes it while the job runs and the read keeps "
        "only succeeded runs' trees; CLI imports' jobs join no group",
        "harbor_job_config": "later writes stamp lanes, the runner image, analysis and "
        "CLI keys, or a local regrade's source; the read uses `agents`, `n_attempts` "
        "and a `cas` regrade source",
        "submitted_at": "set at submission (its `created_at` default); nothing "
        "assigns it later",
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
        "runtime_has_explicit_steps": "set from the version's `task.toml` when it is "
        "stored; the submit index, `_refresh_indexed` and the runtime backfill derive "
        "it again from the same bytes, so only a new `RUNTIME_INDEX_REVISION` moves it",
    },
    "canonical_dataset_tasks": {
        "row": "a publish inserts a new dataset's members; nothing updates them"
    },
    "run_group_tasks": {"row": "a rerun's tasks commit with its `rerun_of`"},
    "run_group_attempt_slots": {
        "group_id": "set when the slot is planned",
        "target_ordinal": "set when the slot is planned",
        "sample_ordinal": "set when the slot is planned",
    },
    "run_group_attempt_executions": {
        "group_id": "set when the execution is made",
        "task_id": "set when the execution is made",
    },
    "run_groups": {
        "comparison_id": "set at launch (run_groups.py:1231); nothing assigns it later",
        "agent_credential_id": "set at launch (run_groups.py:1248), no foreign key; "
        "nothing assigns it later",
        "judge_credential_id": "set at launch (run_groups.py:1249), no foreign key; "
        "nothing assigns it later",
        "custom_benchmark_id": "set at launch; its RESTRICT key keeps the benchmark",
        "dataset_id": "set at launch; its RESTRICT key keeps the dataset",
    },
    "campaigns": {
        "custom_benchmark_id": "set when the campaign is reserved; a benchmark "
        "delete cascades to the campaign row, which its row trigger hears",
        "dataset_id": "set when the campaign is reserved; a dataset delete cascades "
        "to the campaign row, which its row trigger hears",
    },
}

#: Tables SQLAlchemy loads with each job (`selectin`) on their join column; no other
#: column has a place, so the guard's raising pass fails if the read uses a value.
RETRY_LOADED: dict[str, dict[str, str]] = {
    "job_credentials": {"job_id": "loaded with each job; no value read"},
    "job_env": {"job_id": "loaded with each job; no value read"},
    "job_sandbox_gpus": {"job_id": "loaded with each job; no value read"},
    "job_sandbox_images": {"job_id": "loaded with each job; no value read"},
}

#: The asker's access wakes nothing: each read checks it and so does every action, and
#: an open row can show a stale answer until its next read (on its group's facts).
RETRY_ACCESS: dict[str, dict[str, str]] = {
    "users": {"role": "an admin runs any task; a contributor may edit a grant"},
    "tasks": {
        "visibility": "`runnable_to`: a public, listed or shared task",
        "contributor_id": "`runnable_to`: the asker's own task",
        "state": "`runnable_to`: a listed task runs once accepted",
        "generated_origin": "an unapproved generated task runs for no one else",
    },
    "task_shares": {"row": "`runnable_to`: a task shared with the asker"},
    "task_run_returns": {"row": "`visible_to`: a fork whose runs returned to a parent"},
    "custom_benchmark_shares": {"row": "a benchmark grant: its members and launch"},
    "custom_benchmarks": {
        "owner_id": "Run again needs Edit access, which the owner has",
        "visibility": "a published benchmark's members run for any account",
        "archived_at": "an archived benchmark launches nothing",
        "deletion_started_at": "a benchmark being deleted launches nothing",
    },
    "run_groups": {
        "submitted_by": "only its submitter, or an admin, reads retry state",
        "owner_only": "an owner-only group shuts an admin out",
    },
    "draft_revision_runs": {
        "job_id": "draft job evidence stays with its permitted readers",
    },
    "run_group_task_revisions": {
        "group_id": "benchmark grants cannot open a group that ran private drafts",
    },
    "run_group_jobs": {"group_id": "a job can use the grant of its benchmark group"},
    "job_submissions": {
        "submitted_by": "a press regrades as the job's owner, under that owner's "
        "`visible_to`, which the read and the press each check",
        "retry_of_job_id": "retry lineage can inherit a benchmark grant",
        "task_id": "a trial-less job checks access to the task it runs",
    },
    "trials": {
        "owner_only": "a private trial requires its owner's authority",
        "submitted_by": "a trial's submitter can check its privacy and group access",
    },
}
#: Each column written with an already watched column by its production writer.
RETRY_CO_WRITTEN: dict[str, dict[str, str]] = {
    "trials": {"trial_name": "harbor_payload"},
}
_PLACED = (RETRY_READ, RETRY_FIXED, RETRY_ACCESS, RETRY_LOADED, RETRY_CO_WRITTEN)
#: Each table's columns with a place, a fact's leading word (`row` for the whole row).
RETRY_PLACES: dict[str, set[str]] = {
    table: {fact.split()[0] for place in _PLACED for fact in place.get(table, {})}
    for table in set().union(*_PLACED)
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
    retry = [(t, s, c) for t, s, _key, c in _registry(RETRY_MIGRATION, "RETRY_TABLES")]
    assert set(rows) == {table for table, _, _ in retry}
    for table, written in rows.items():
        for row in written:
            heard = await _subjects(session, table, row, retry)
            assert heard == {f"run_group_retry:{group}"}, (table, row)


async def test_every_retry_table_names_real_columns_and_has_its_triggers(
    session: AsyncSession,
) -> None:
    """A wrong column in a retry subject query or key would fail every write to that
    table; an update pairs old and new rows by primary key and compares the watched."""
    functions = await session.execute(
        sa.text(
            "SELECT proname, prosrc FROM pg_proc "
            "WHERE proname LIKE 'live_run_group_retry_%'"
        )
    )
    sources: dict[str, str] = {name: source for name, source in functions}
    for table, subjects, key, columns in _registry(RETRY_MIGRATION, "RETRY_TABLES"):
        await session.execute(
            sa.text(f"SELECT {', '.join(('1', *columns))} FROM {table} LIMIT 0")
        )
        await session.execute(
            sa.text(
                f"SELECT t.subject FROM (SELECT * FROM {table} LIMIT 0) AS r "
                f"CROSS JOIN LATERAL ({subjects}) AS t(subject)"
            )
        )
        primary = await session.scalars(
            sa.text(
                "SELECT a.attname FROM pg_index i JOIN pg_attribute a "
                "ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
                "WHERE i.indrelid = CAST(:t AS regclass) AND i.indisprimary"
            ),
            {"t": table},
        )
        assert set(primary) == set(key), table
        names = await session.scalars(
            sa.text(
                "SELECT tgname FROM pg_trigger WHERE tgrelid = CAST(:t AS regclass) "
                "AND tgname LIKE 'live_run_group_retry_%'"
            ),
            {"t": table},
        )
        later = dict(_registry(RETRY_WATCH_MIGRATION, "WATCHED")).get(table, ())
        events = ("insert", "delete", "update")[: 2 + bool(columns or later)]
        assert set(names) == {f"live_run_group_retry_{e}" for e in events}, table
        # An entry is a column or an expression led by one (`state = 'open'`), and each
        # new trigger's body compares exactly the columns this migration added.
        new = ", ".join(f"n.{column}" for column in (*columns, *later))
        source = sources[f"live_run_group_retry_{table}"]
        assert not new or f"IS NOT DISTINCT FROM ({new})" in source, table


async def test_every_retry_trigger_fires_per_statement_with_its_transition_tables(
    session: AsyncSession,
) -> None:
    """A statement names each subject once whatever rows it touched: per row, one
    330-member reorder on 127 groups called `pg_notify` 41,910 times."""
    wanted = {
        "live_run_group_retry_insert": (None, "retry_new"),
        "live_run_group_retry_delete": ("retry_old", None),
        "live_run_group_retry_update": ("retry_old", "retry_new"),
    }
    triggers = (
        await session.execute(
            sa.text(
                "SELECT tgrelid::regclass::text, tgname, tgtype & 1, tgoldtable, "
                "tgnewtable FROM pg_trigger WHERE tgname LIKE 'live_run_group_retry_%' "
                "ORDER BY 1, 2"
            )
        )
    ).all()
    assert triggers
    assert [
        f"{table}.{name}"
        for table, name, per_row, old, new in triggers
        if (per_row, old, new) != (0, *wanted.get(name, (None, None)))
    ] == []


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


def _named(
    tables: Any, writes: tuple[str, ...]
) -> tuple[set[tuple[str, str]], set[str]]:
    """The trigger and function names a retry registry creates: its insert and delete
    triggers named by *writes*, and an update trigger where it watches a column."""
    triggers = {
        (table, f"live_run_group_retry_{name}")
        for table, *_, columns in tables
        for name in (*writes, "update")[: len(writes) + bool(columns)]
    }
    return triggers, {f"live_run_group_retry_{table}" for table, *_ in tables}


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
    # `4b8e2c1d9a70` watches the planned trial count and the route's judge, so those
    # two tables gain the update trigger the registry left out.
    assert ({(t, n) for t, n, _ in triggers}, {n for n, _ in functions}) == (
        _named(_registry(RETRY_MIGRATION, "RETRY_TABLES"), ("insert", "delete"))[0]
        | {
            (table, "live_run_group_retry_update")
            for table in ("jobs", "job_gateway_routes")
        },
        _named(_registry(RETRY_MIGRATION, "RETRY_TABLES"), ("insert", "delete"))[1],
    )
    sources = dict(functions)
    for table, subjects, *_ in _registry(RETRY_MIGRATION, "RETRY_TABLES"):
        assert subjects in sources[f"live_run_group_retry_{table}"], table
    previous = _registry(PREVIOUS_MIGRATION, "RETRY_TABLES")
    assert _registry(RETRY_MIGRATION, "PREVIOUS_TABLES") == previous
    assert ({(t, n) for t, n, _ in restored[0]}, {n for n, _ in restored[1]}) == (
        _named(previous, ("write",))
    )


async def test_every_retry_function_body_runs_on_a_statement_of_each_kind(
    isolated_engine,
) -> None:
    """Plpgsql plans a body's statements only when they first run, so each table takes a
    zero-row insert, delete and (where watched) update: none may raise or notify."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    failed: list[str] = []
    async with _heard(isolated_engine) as heard, factory() as writer:
        for table, _, key, columns in _registry(RETRY_MIGRATION, "RETRY_TABLES"):
            statements = [
                f"INSERT INTO {table} SELECT * FROM {table} WHERE false",
                f"DELETE FROM {table} WHERE false",
            ]
            if columns:
                statements.append(f"UPDATE {table} SET {key[0]} = {key[0]} WHERE false")
            for statement in statements:
                try:
                    await writer.execute(sa.text(statement))
                    await writer.commit()
                except sa.exc.DBAPIError as error:
                    await writer.rollback()
                    failed.append(f"{statement}: {error.orig}")
        sent = await _sent(writer, heard)
    assert failed == []
    assert sent == []


async def test_a_member_reorder_wakes_each_group_on_its_benchmark_once(
    isolated_engine,
) -> None:
    """`_rewrite_members` renumbers the members whose place moved in one UPDATE, which
    delivers one notification per group on the benchmark: none missed and none twice."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark, tasks = await _benchmark(seed, count=20)
        groups = [await _group(seed, benchmark, tasks[:1]) for _ in range(5)]
        await seed.commit()
    async with _heard(isolated_engine) as heard, factory() as writer:
        order = [task.task_id for task in reversed(tasks)]
        await _rewrite_members(writer, benchmark.benchmark_id, order)
        await writer.commit()
        sent = await _sent(writer, heard)
    assert sorted(s for s in sent if s.startswith("run_group_retry:")) == sorted(
        f"run_group_retry:{group.group_id}" for group in groups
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
        for table, *_, columns in _registry(RETRY_MIGRATION, "RETRY_TABLES")
    }
    for table, columns in _registry(RETRY_WATCH_MIGRATION, "WATCHED"):
        watched[table] |= set(columns)
    assert watched == {table: set(facts) for table, facts in RETRY_READ.items()}


def test_each_retry_read_fact_has_one_place() -> None:
    """A fact the read uses has one place, including a co-written watched fact;
    one listed twice would hide a trigger it needs or keep one it does not."""
    places = [
        {(table, column) for table, facts in place.items() for column in facts}
        for place in _PLACED
    ]
    assert all(not a & b for a, b in combinations(places, 2))
    assert all(
        watched in RETRY_READ.get(table, {})
        for table, columns in RETRY_CO_WRITTEN.items()
        for watched in columns.values()
    )
