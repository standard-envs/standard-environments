"""Stored run rows: every write the calculator reads asks for its runs, and a pass
stores exactly what the live list reads (runs plan §11, PR 2)."""

# Review finding (split the 1,060-line module) not taken: the owner ruled it a nit on
# 2026-11-15, and 148 test modules on `main` are over 1,000 lines.
from __future__ import annotations

import importlib.util
import itertools
import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import ADMIN, STRANGER, _benchmark, _group
from custom_benchmark_rounds_api_support import _trial as _graded_trial
from dataset_reads_api_support import _digest as _dataset_digest
from dataset_reads_api_support import _publication
from human_review_results_support import _save, _trial_of
from human_reviews_support import OWNER, _cohort, _open
from sqlalchemy.dialects import postgresql
from test_run_audience_keys import (
    LIVE_ONLY,
    STATES,
    STORED,
    VIEWERS,
    _corpus,
    _grant_state,
)

from ge_api.db.base import Base
from ge_api.db.tables import (
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    DatasetPipelineDefinition,
    DatasetPipelineRun,
    Job,
    JobEnv,
    JobGatewayRoute,
    JobSubmission,
    RunGroup,
    RunGroupJob,
    RunGroupTask,
    RunListAsk,
    RunListFloor,
    RunListKey,
    RunListPart,
    RunListRow,
    Skill2EnvTaskOrigin,
    Task,
    Trial,
    TrialReward,
    User,
)
from ge_api.db.tables.jobs import ADDITIONAL_GRADING, REPLACE_GRADING
from ge_api.services import run_list_rows as stored
from ge_api.services.benchmark_access import shared_job
from ge_api.services.custom_benchmarks import _rewrite_members
from ge_api.services.jobs import task_job_config
from ge_api.services.run_visibility import viewer_run_keys
from ge_api.services.runs import (
    RunFilters,
    list_runs,
    run_read,
    search_fields,
    text_search,
    viewer_owns,
    visitor_run_rows,
)
from ge_api.services.score_projection import drain_queued, project_family
from ge_api.testing import worker_sessions
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus

#: Tables the calculator reads that ask for nothing, each with the reason; none today.
NO_ASK: dict[str, str] = {}
#: Evidence tables whose guard refuses every update, and the refusals' SQLSTATEs.
IMMUTABLE_TABLES = [
    "human_review_samples",
    "human_review_presentations",
    "human_review_candidates",
    "human_review_decisions",
]
#: Tables whose seeds read child rows a delete cascades away and an insert precedes:
#: their insert names no run, and each child's own insert asks.
CHILD_SEEDED_TABLES = [
    "custom_benchmarks",
    "run_groups",
    "run_group_tasks",
    "run_group_attempt_slots",
]
IMMUTABLE, POINTED_AT = "23514", ("23503", "23001")
MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261114_run_list_rows.py"
)
MARK_MIGRATION = MIGRATION.with_name("20261123_stamp_generated_origin.py")
BENCHMARK_MIGRATION = MIGRATION.with_name("20261129_open_benchmark_key.py")


async def _reviewed_regrade(
    client, session, users, monkeypatch, bundle_storage, api_app
) -> list[UUID]:
    """A reviewed launch with a saved decision and a regrade of its chosen trial: the
    fixture that runs every statement the calculator sends."""
    _benchmark, group_id, task_id, _rows = await _cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        role="execution_integrity",
    )
    path, opened = await _open(client, group_id, task_id)
    favorite = opened["candidates"][0]["candidate_id"]
    await _save(client, path, opened, "favorite", [favorite])
    source = await session.get(Trial, await _trial_of(session, favorite))
    task = await session.get(Task, task_id)
    # As `retry_grading_job` writes the job and the score projection its grade row.
    job, _regrade = await _graded_trial(
        session,
        await session.get(RunGroup, group_id),
        task,
        member=False,
        submitted_by=OWNER,
    )
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(
            retry_of_trial_id=source.trial_id,
            source_agent_job_id=source.job_id,
            grading_purpose=REPLACE_GRADING,
        )
    )
    await project_family(session, task.org, task.name)
    await session.flush()
    launched = await session.scalars(
        sa.select(JobSubmission.job_id).where(JobSubmission.task_id == task_id)
    )
    return sorted({*launched, job.job_id})


def _columns_read(statements: list[str]) -> dict[str, set[str]]:
    """Each table and the columns *statements* name on it, aliases resolved."""
    known = set(Base.metadata.tables)
    sql = "\n".join(statements)
    aliases = {
        alias: table
        for table, alias in re.findall(r"\b([a-z_]+) AS ([a-z_0-9]+)\b", sql)
        if table in known
    }
    read: dict[str, set[str]] = {}
    for name, column in re.findall(r"\b([a-z_0-9]+)\.([a-z_]+)\b", sql):
        table = aliases.get(name, name)
        if table in known:
            read.setdefault(table, set()).add(column)
    return read


async def test_the_calculator_reads_no_column_without_an_ask_or_a_reason(
    client, session, users, monkeypatch, bundle_storage, api_app
) -> None:
    """A table or column the calculator starts reading fails here until it has an ask
    row, or a stated reason it never changes; a row no read needs fails too."""
    job_ids = await _reviewed_regrade(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    statements: list[str] = []
    connection = (await session.connection()).sync_connection

    def capture(_conn, _cursor, statement, _params, _context, _many) -> None:
        """Keep each read the calculator sends."""
        statements.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture)
    try:
        calculated = await stored.calculate_runs(session, job_ids)
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture)

    assert len(calculated) == len(job_ids) == 2
    read = _columns_read(statements)
    registry: dict[str, Any] = {
        table: set(cols) for table, _s, cols in stored.ASK_TABLES
    }
    assert set(read) - set(registry) == set(NO_ASK)
    # Old API versions still read origins during deploy and rollback.
    assert set(registry) - set(read) == {"skill2env_task_origins"}
    for table, columns in registry.items():
        if table not in read:
            continue
        # A row keeps its key for life: an insert or delete asks for that.
        missing = read[table] - columns - set(stored.ask_key(table))
        assert not missing, (table, sorted(missing))


def _migration(path: Path = MIGRATION) -> Any:
    """The run rows or generated origin migration, loaded from its file."""
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    installed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installed)
    return installed


def _unmarked_registry() -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """The live registry as its first migration installed it: no benchmark or outcome
    ask, the tasks ask before it tracked the mark, and grades before their job."""
    later = {"tasks": "generated_origin", "trial_grades": "grading_job_id"}
    return tuple(
        (table, seeds, tuple(column for column in columns if column != later[table]))
        if table in later
        else (table, seeds, columns)
        for table, seeds, columns in stored.ASK_TABLES
        if table not in ("custom_benchmarks", "trial_outcomes")
    )


def test_the_migration_installed_the_registry_and_its_templates() -> None:
    """The migration is a frozen copy: it installed the live registry's rows on the
    tables' keys with the same trigger SQL, so a change to either copy alone fails."""
    installed = _migration()
    expected = _unmarked_registry()

    assert expected == installed.ASK_TABLES
    for table, seeds, columns in expected:
        key = stored.ask_key(table)
        assert installed.ASK_KEYS[table] == key
        assert installed.ask_sql(table, key, seeds, columns) == stored.ask_sql(
            table, key, seeds, columns
        )


@pytest.mark.parametrize("marked", [False, True], ids=["downgrade", "upgrade"])
def test_the_origin_migration_replaces_only_the_tasks_ask(
    monkeypatch: pytest.MonkeyPatch, marked: bool
) -> None:
    """The mark migration installs the same tasks ask that the live generator emits."""
    installed = _migration(MARK_MIGRATION)
    steps = MagicMock()
    steps.get_context.return_value.as_sql = True
    monkeypatch.setattr(installed, "op", steps)
    if marked:
        installed.upgrade()
    else:
        installed.downgrade()

    registry = stored.ASK_TABLES if marked else _unmarked_registry()
    table, seeds, columns = next(row for row in registry if row[0] == "tasks")
    expected = stored.ask_sql(table, stored.ask_key(table), seeds, columns)[0]
    asks = [
        args[0]
        for name, args, _kwargs in steps.mock_calls
        if name == "execute" and "run_list_ask_" in args[0]
    ]
    assert asks == [
        expected.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)
    ]


def test_the_benchmark_migration_installs_the_live_ask(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The benchmark migration's ask function and triggers are the live `ask_sql` of
    the registry's `custom_benchmarks` row, whole statements in order."""
    installed = _migration(BENCHMARK_MIGRATION)
    steps = MagicMock()
    monkeypatch.setattr(installed, "op", steps)
    installed.upgrade()

    table, seeds, columns = next(
        row for row in stored.ASK_TABLES if row[0] == "custom_benchmarks"
    )
    asks = [
        args[0]
        for name, args, _kwargs in steps.mock_calls
        if name == "execute" and "run_list_ask_" in args[0]
    ]
    assert asks == list(stored.ask_sql(table, stored.ask_key(table), seeds, columns))
    # A benchmark write holds its table and then waits for account rows, so the
    # migration takes the table (its triggers) before it locks every account.
    ran = [args[0] for name, args, _kwargs in steps.mock_calls if name == "execute"]
    assert max(map(ran.index, asks)) < ran.index(installed._EVERY_ACCOUNT)


#: Rows written per asked table over 18 days in production (sample of 2026-11-15);
#: every other asked table wrote under 12,000.
PRODUCTION_WRITES = {
    "tasks": 594_774,
    "job_submissions": 479_707,
    "job_outcomes": 268_620,
    "trial_grades": 194_387,
    "dataset_pipeline_definitions": 143_620,
    "canonical_dataset_tasks": 113_280,
    "trials": 37_181,
    "trial_rewards": 25_051,
    "job_env": 20_484,
    "jobs": 12_941,
}


def test_upgrade_locks_the_busiest_tables_last_and_before_it_makes_its_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CREATE TRIGGER blocks a table's writers until the commit, so the triggers go on
    the least written tables first, before the new tables whose key locks a busy one."""
    installed = _migration()
    steps = MagicMock()
    monkeypatch.setattr(installed, "op", steps)
    installed.upgrade()

    order: list[str] = []
    made_tables = False
    for name, args, _kwargs in steps.mock_calls:
        found = re.match(r"CREATE TRIGGER run_list_ask_\w+ AFTER \w+ ON (\w+)", args[0])
        if name == "execute" and found:
            assert not made_tables, "a trigger on an existing table after a new table"
            if found[1] not in order:
                order.append(found[1])
        made_tables = made_tables or name == "create_table"

    assert set(order) == {table for table, _seeds, _columns in _unmarked_registry()}
    writes = [PRODUCTION_WRITES.get(table, 0) for table in order]
    assert writes == sorted(writes), order


def test_upgrade_runs_every_registry_rows_ask_sql_and_no_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ask functions and triggers `upgrade()` executes are the live `ask_sql` of
    every registry row, whole statements: none skipped and none beside them."""
    installed = _migration()
    steps = MagicMock()
    monkeypatch.setattr(installed, "op", steps)
    installed.upgrade()

    asks = ("CREATE FUNCTION run_list_ask_", "CREATE TRIGGER run_list_ask_")
    ran = sorted(
        args[0]
        for name, args, _kwargs in steps.mock_calls
        if name == "execute" and args[0].startswith(asks)
    )
    expected = sorted(
        statement
        for table, seeds, columns in _unmarked_registry()
        for statement in stored.ask_sql(table, stored.ask_key(table), seeds, columns)
    )
    assert ran == expected


async def _regrade(
    session, group: RunGroup, task: Task, source: Trial
) -> JobSubmission:
    """A regrade of *source*, written as `retry_grading_job` writes it and graded by the
    score projection."""
    job, _trial = await _graded_trial(session, group, task, member=False)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(
            retry_of_trial_id=source.trial_id,
            source_agent_job_id=source.job_id,
            grading_purpose=REPLACE_GRADING,
        )
    )
    await project_family(session, task.org, task.name)
    return job


async def _parity_corpus(session, *, include_unapproved_skill2env_cases: bool = True):
    """The complete `_corpus` plus submitter-only trials and a
    private shared-run regrade."""
    jobs, benchmark, successor = await _corpus(
        session,
        include_unapproved_skill2env_cases=include_unapproved_skill2env_cases,
    )
    group = await session.scalar(
        sa.select(RunGroup)
        .join(RunGroupJob, RunGroupJob.group_id == RunGroup.group_id)
        .where(RunGroupJob.job_id == jobs["launched"].job_id)
    )
    old = await session.get(Task, jobs["launched"].task_id)
    jobs["owner-only trial"], trial = await _graded_trial(session, group, old)
    trial.owner_only = True
    source = await session.scalar(
        sa.select(Trial).where(Trial.job_id == jobs["private in shared run"].job_id)
    )
    jobs["regrade of a hidden trial"] = await _regrade(session, group, old, source)
    orphan, _trial = await _graded_trial(session, group, old)
    jobs["submitter deleted"] = orphan
    # As deleting the submitter leaves the run and its trial (`ondelete="SET NULL"`).
    for table in (JobSubmission, Trial):
        await session.execute(
            sa.update(table)
            .where(table.job_id == orphan.job_id)
            .values(submitted_by=None)
        )
    await session.flush()
    return jobs, benchmark, successor


async def _stored(session) -> tuple[dict[UUID, Any], dict[UUID, list[RunListPart]]]:
    """Every run stored, then each stored row and its parts by run."""
    every = list(await session.scalars(sa.select(JobSubmission.job_id)))
    await stored.store_runs(session, every)
    rows = {row.job_id: row.row for row in await session.scalars(sa.select(RunListRow))}
    parts: dict[UUID, list[RunListPart]] = {}
    for part in await session.scalars(sa.select(RunListPart)):
        parts.setdefault(part.job_id, []).append(part)
    return rows, parts


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("viewer", list(VIEWERS))
async def test_each_viewer_reads_its_row_and_unlocked_parts_as_rest_reads_the_run(
    session, users, viewer, state
) -> None:
    """Row plus the parts a viewer's keys unlock, and the owner part where the viewer
    owns the run, is the whole `RunRead` REST sends, purged runs included."""
    jobs, benchmark, successor = await _parity_corpus(session)
    await _grant_state(session, benchmark, successor, state)
    principal = VIEWERS[viewer]
    rest, _total = await list_runs(
        session,
        principal,
        RunFilters(include_purged=principal is not None),
        limit=500,
        offset=0,
    )
    rows, parts = await _stored(session)
    keys = set(await viewer_run_keys(session, principal))
    if principal is not None:
        # The live check the reader runs for a share `run_live_checks` names.
        live = await session.scalars(
            sa.select(JobSubmission.job_id).where(
                shared_job(principal, JobSubmission.job_id)
            )
        )
        keys |= {f"live:{job_id}" for job_id in live}
    names = {job.job_id: name for name, job in jobs.items()}
    assert rest
    for row in rest:
        _assert_assembles_as_rest(row, principal, rows, parts, keys, names)


def _assert_assembles_as_rest(row, principal, rows, parts, keys, names) -> None:
    """The stored row with the parts *keys* unlock, and the owner part where
    *principal* owns the run, is the `RunRead` REST sends for *row*."""
    job_id = row.job.job_id
    expected = run_read(row, principal).model_dump(mode="json")
    bodies = [
        part.body
        for part in parts.get(job_id, [])
        if part.part != "owner_part" and part.key in keys
    ]
    if viewer_owns(row.job, principal):
        bodies += [p.body for p in parts[job_id] if p.part == "owner_part"]
    assembled = stored.assemble_run(rows[job_id], bodies)
    # The one per-viewer field never stored; the reader computes it per request.
    assembled["can_retry_agent"] = expected["can_retry_agent"]
    assert assembled == expected, names.get(job_id, job_id)


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("viewer", STORED)
async def test_a_stored_list_alone_reads_each_run_it_keys_as_rest_reads_it(
    session, users, viewer, state
) -> None:
    """With only `users.permissions` (no read-time key, no live check) the list keys
    every run REST lists but those only the live check lends, each read as REST's."""
    jobs, benchmark, successor = await _parity_corpus(session)
    await _grant_state(session, benchmark, successor, state)
    principal = VIEWERS[viewer]
    rest, _total = await list_runs(
        session, principal, RunFilters(include_purged=True), limit=500, offset=0
    )
    rows, parts = await _stored(session)
    keys = set(
        await session.scalar(
            sa.select(User.permissions).where(User.user_id == principal.user_id)
        )
    )
    keyed = set(
        await session.scalars(
            sa.select(RunListKey.job_id).where(RunListKey.key.in_(keys))
        )
    )
    names = {job.job_id: name for name, job in jobs.items()}
    listed = {row.job.job_id for row in rest}
    assert keyed <= listed
    assert {names[job_id] for job_id in listed - keyed} == LIVE_ONLY.get(
        (viewer, state), set()
    )
    for row in rest:
        if row.job.job_id in keyed:
            _assert_assembles_as_rest(row, principal, rows, parts, keys, names)


async def test_the_parity_corpus_stores_each_kind_of_part(session, users) -> None:
    """The parity corpus reaches each part the readers lay over a row: a hidden trial,
    a purged run's evidence, a hidden regrade source and a share answered live."""
    jobs, benchmark, successor = await _parity_corpus(session)
    await _grant_state(session, benchmark, successor, "successor readable")
    rows, parts = await _stored(session)

    def held(name: str) -> dict[str, dict]:
        """The parts of fixture run *name*, by `part key`."""
        return {f"{p.part} {p.key}": p.body for p in parts[jobs[name].job_id]}

    owner_only = held("owner-only trial")
    assert rows[jobs["owner-only trial"].job_id]["trial_rewards"] == {}
    assert set(owner_only) == {
        f"owner_part {stored.OWNER_KEY}",
        f"submitter_part user:{OWNER}",
    }
    purged = held("purged")
    assert rows[jobs["purged"].job_id]["trial_rewards"] == {}
    assert purged[f"evidence_part {stored.EVIDENCE_KEY}"]["trial_rewards"]
    regrade = held("regrade of a hidden trial")
    assert regrade[f"submitter_part user:{OWNER}"]["human_preference"] is not None
    live = jobs["retry of legacy parent"].job_id
    assert held("retry of legacy parent")[f"share_part live:{live}"]["trial_rewards"]


async def test_publishable_preference_tracks_the_part_without_exposing_other_fields(
    session, users
) -> None:
    """The projection exists on old and new parts, including an explicit null."""
    jobs, benchmark, successor = await _parity_corpus(session)
    await _grant_state(session, benchmark, successor, "successor readable")
    _, parts = await _stored(session)
    job_id = jobs["regrade of a hidden trial"].job_id
    part = next(p for p in parts[job_id] if p.key == f"user:{OWNER}")
    expected = part.body["human_preference"]
    assert expected is not None
    read = sa.text(
        "SELECT preference FROM run_list_parts "
        "WHERE job_id = :job AND part = :part AND key = :key"
    )
    parameters = {"job": job_id, "part": part.part, "key": part.key}
    assert await session.scalar(read, parameters) == {"human_preference": expected}
    has_preference = sa.text(
        "SELECT has_preference FROM run_list_parts "
        "WHERE job_id = :job AND part = :part AND key = :key"
    )
    assert await session.scalar(has_preference, parameters) is True
    await session.execute(
        sa.update(RunListPart)
        .where(
            RunListPart.job_id == job_id,
            RunListPart.part == part.part,
            RunListPart.key == part.key,
        )
        .values(
            body={
                **part.body,
                "human_preference": None,
                "trial_rewards": {"private": 0.5},
            }
        )
    )
    assert await session.scalar(read, parameters) == {"human_preference": None}
    await session.execute(
        sa.update(RunListPart)
        .where(
            RunListPart.job_id == job_id,
            RunListPart.part == part.part,
            RunListPart.key == part.key,
        )
        .values(body={"trial_rewards": {"private": 0.5}})
    )
    assert await session.scalar(has_preference, parameters) is False
    assert await session.scalar(read, parameters) is None


async def test_the_stored_keys_name_each_viewers_runs_and_each_runs_filters(
    session, users
) -> None:
    """Each viewer's keys find the stored runs REST lists it, shares answered live
    aside, and a run's filter keys are its datasets, benchmarks, families and agents."""
    jobs, benchmark, successor = await _parity_corpus(session)
    await _grant_state(session, benchmark, successor, "successor readable")
    launched, returned = jobs["launched"], jobs["returned fork"]
    old = await session.get(Task, launched.task_id)
    fork = await session.get(Task, returned.task_id)
    parent = await session.get(Task, jobs["visitor graded"].task_id)
    assert old is not None and fork is not None and parent is not None
    # As a publication and a benchmark pin their members, and a launch its agents.
    dataset = await _publication(session, name="keyed", seed="keyed", task_count=2)
    session.add_all(
        CanonicalDatasetTask(
            dataset_id=dataset,
            ordinal=ordinal,
            source_task_id=f"upstream-keyed-{ordinal}",
            harbor_name=f"harbor/keyed-{ordinal}",
            bundle_path=f"tasks/keyed/{ordinal}",
            task_id=task.task_id,
            task_digest=task.digest,
            bundle_manifest_digest=_dataset_digest(f"keyed-bundle-{ordinal}"),
            step_count=1,
            verifier_environment_mode="separate",
            environment_type="docker",
            criterion_count=1,
            dimensions=["reward"],
            app_identities=[],
        )
        for ordinal, task in enumerate((old, parent))
    )
    pinned, _none = await _benchmark(session, 0)
    session.add(
        CustomBenchmarkTask(
            benchmark_id=pinned.benchmark_id,
            ordinal=0,
            task_id=old.task_id,
            task_digest=old.digest,
        )
    )
    launched.harbor_job_config = task_job_config(
        old, agents=["codex", "claude-code"], models=["model-a", "model-b"]
    )
    await session.flush()
    await _stored(session)
    held: dict[UUID, set[str]] = {}
    for job_id, key in await session.execute(
        sa.select(RunListKey.job_id, RunListKey.key)
    ):
        held.setdefault(job_id, set()).add(key)

    for viewer, principal in VIEWERS.items():
        rest, _total = await list_runs(
            session,
            principal,
            RunFilters(include_purged=principal is not None),
            limit=500,
            offset=0,
        )
        listed = {row.job.job_id for row in rest}
        keys = set(await viewer_run_keys(session, principal))
        keyed = {job_id for job_id, have in held.items() if have & keys}
        lent: set[UUID] = set()
        if principal is not None:
            # A live-checked run holds no audience key; the reader asks `shared_job`.
            lent = set(
                await session.scalars(
                    sa.select(JobSubmission.job_id)
                    .join(RunListRow, RunListRow.job_id == JobSubmission.job_id)
                    .where(
                        RunListRow.live_check,
                        shared_job(principal, JobSubmission.job_id),
                    )
                )
            )
        assert listed
        assert keyed <= listed, viewer
        assert listed - keyed <= lent, viewer

    def filters(job: JobSubmission, *prefixes: str) -> set[str]:
        """The stored keys of *job* that start with one of *prefixes*."""
        return {key for key in held[job.job_id] if key.startswith(prefixes)}

    assert filters(launched, "dataset:", "cb:", "family:", "agent:") == {
        f"dataset:{dataset}",
        f"cb:{pinned.benchmark_id}",
        f"family:{old.org}/{old.name}",
        "agent:claude-code",
        "agent:codex",
    }
    # A returned fork's runs count as its parent's too, at the parent's version.
    assert filters(returned, "dataset:", "family:") == {
        f"dataset:{dataset}",
        f"family:{fork.org}/{fork.name}",
        f"family:{parent.org}/{parent.name}",
    }


def test_every_key_a_trial_reader_set_holds_is_taken_by_a_part() -> None:
    """Over each combination of the facts `_readers` reads, every key it emits maps to
    the part its prefix names; a prefix missing from `PARTS` fails here."""
    shares = {"bench:b", "bench:open", "bench_owner:b", "live:j"}
    expected = {
        stored.EVIDENCE_KEY: "evidence_part",
        "bench:b": "share_part",
        "bench:open": "share_part",
        "bench_owner:b": "share_part",
        "live:j": "share_part",
        "user:u": "submitter_part",
    }
    emitted: set[str] = set()
    for public, purged, owner_only, opened, own in itertools.product(
        [True, False], repeat=5
    ):
        fact = SimpleNamespace(
            public=public,
            purged=purged,
            owner_only=owner_only,
            open=opened,
            run_submitter="u" if own else "other",
            submitted_by="u",
        )
        emitted |= stored._readers(fact, shares) or set()
    assert emitted == set(expected)
    assert {key: stored._part_of(key) for key in emitted} == expected


def test_a_key_no_part_takes_is_an_error_naming_it() -> None:
    """A key outside every `PARTS` prefix raises an error that names the key, not a
    bare StopIteration from the lookup."""
    with pytest.raises(ValueError, match="mystery:1"):
        stored._part_of("mystery:1")


async def _both_reads(session, principal, job_id: UUID) -> tuple[dict, dict]:
    """*job_id* as REST reads it for *principal*, and as its stored row and the parts
    that principal's keys unlock assemble."""
    listed, _total = await list_runs(
        session,
        principal,
        RunFilters(include_purged=principal is not None),
        limit=500,
        offset=0,
    )
    row = next(row for row in listed if row.job.job_id == job_id)
    rows, parts = await _stored(session)
    keys = set(await viewer_run_keys(session, principal))
    held = parts.get(job_id, [])
    bodies = [p.body for p in held if p.part != "owner_part" and p.key in keys]
    if viewer_owns(row.job, principal):
        bodies += [p.body for p in held if p.part == "owner_part"]
    expected = run_read(row, principal).model_dump(mode="json")
    assembled = stored.assemble_run(rows[job_id], bodies)
    # The one per-viewer field never stored; the reader computes it per request.
    assembled["can_retry_agent"] = expected["can_retry_agent"]
    return expected, assembled


@pytest.mark.parametrize("private", ["owner-only trial", "owner-only run"])
async def test_an_admins_own_trial_read_only_by_ownership_has_no_key_once_purged(
    session, users, private
) -> None:
    """REST difference 1 (`run-submission.md`): an admin reads their own trial that only
    ownership opens, owner-only or in a private run, of a purged run; `user:` stops."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks, submitted_by=ADMIN)
    job, trial = await _graded_trial(session, group, tasks[0], submitted_by=ADMIN)
    if private == "owner-only trial":
        trial.owner_only = True
    else:
        job.harbor_job_config = {"owner_only": True}
    await session.flush()
    admin, reward = VIEWERS["operator"], {str(trial.trial_id): 1.0}

    expected, assembled = await _both_reads(session, admin, job.job_id)
    assert expected["trial_rewards"] == assembled["trial_rewards"] == reward

    job.purged_at = datetime.now(UTC)
    await session.flush()
    expected, assembled = await _both_reads(session, admin, job.job_id)
    assert expected["trial_rewards"] == reward
    assert assembled["trial_rewards"] == {}


async def test_a_trial_another_user_submitted_is_read_by_that_user(
    session, users
) -> None:
    """Only an owner-only trial's submitter reads its stored reward, matching REST,
    even when another user submitted the public run."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks, submitted_by=OWNER)
    job, trial = await _graded_trial(session, group, tasks[0], submitted_by=OWNER)
    tasks[0].visibility = TaskVisibility.BENCHMARK
    trial.owner_only = True
    trial.submitted_by = STRANGER
    await session.flush()
    reward = {str(trial.trial_id): 1.0}

    for name, sees in (
        ("benchmark grantee", True),
        ("benchmark owner", False),
        ("visitor", False),
        ("operator", False),
    ):
        expected, assembled = await _both_reads(session, VIEWERS[name], job.job_id)
        assert assembled["trial_rewards"] == expected["trial_rewards"], name
        assert (expected["trial_rewards"] == reward) is sees, name
    assert f"user:{STRANGER}" in {
        part.key
        for part in await session.scalars(
            sa.select(RunListPart).where(RunListPart.job_id == job.job_id)
        )
    }


async def test_a_reader_who_cannot_open_a_private_trial_gets_no_values_derived_from_it(
    session, users
) -> None:
    """A reader refused an owner-only trial gets no best reward, solved flag, config,
    effort, retained metrics or retained cost derived from it, live or stored."""
    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    task.visibility = TaskVisibility.BENCHMARK
    group = await _group(session, benchmark, tasks, submitted_by=OWNER)
    job, shown = await _graded_trial(
        session, group, task, model="model-a", reward=0.1, cost=0.1
    )
    extra, uncounted = await _graded_trial(
        session, group, task, model="model-a", reward=0.5, cost=0.1, member=False
    )
    uncounted.job_id = job.job_id
    uncounted.exception_type = "RuntimeError"
    other, hidden = await _graded_trial(
        session, group, task, model="model-b", reward=0.99, cost=0.9, member=False
    )
    hidden.job_id = job.job_id
    hidden.owner_only = True
    await session.delete(extra)
    await session.delete(other)
    stats = await session.get(Job, job.job_id)
    assert stats is not None
    stats.n_total_trials = stats.n_completed_trials = 3
    stats.harbor_payload = {
        "_ge_retained_metrics": {
            "total_trajectories": 3,
            "observed_trajectories": 3,
            "known_prompt_tokens": 100,
            "prompt_tokens_covered_trajectories": 3,
        }
    }
    for trial, effort, tokens in (
        (shown, "low", 5),
        (uncounted, "low", 5),
        (hidden, "high", 90),
    ):
        trial.harbor_payload = {
            **trial.harbor_payload,
            "agent_info": {"name": "codex"},
            "_ge_reasoning_efforts": [effort],
            "_ge_retained_metrics": {
                "total_trajectories": 1,
                "observed_trajectories": 1,
                "known_prompt_tokens": tokens,
                "prompt_tokens_covered_trajectories": 1,
            },
        }
    await session.flush()
    await project_family(session, task.org, task.name)

    for name in (
        "benchmark grantee",
        "grant-less account",
        "visitor",
        "operator",
    ):
        expected, assembled = await _both_reads(session, VIEWERS[name], job.job_id)
        assert assembled == expected, name
        assert expected["best_reward"] == 0.1, name
        assert expected["solved"] is False, name
        assert [c["model_name"] for c in expected["evaluation_configurations"]] == [
            "model-a"
        ], name
        assert expected["reasoning_efforts"] == ["low"], name
        assert expected["cost_usd"] == pytest.approx(0.2), name
        assert expected["retained_metrics"]["known_prompt_tokens"] == 10, name

    owner_live, owner_stored = await _both_reads(
        session, VIEWERS["benchmark owner"], job.job_id
    )
    assert owner_stored == owner_live
    assert owner_live["best_reward"] == 0.99
    assert owner_live["solved"] is False
    assert {c["model_name"] for c in owner_live["evaluation_configurations"]} == {
        "model-a",
        "model-b",
    }
    assert set(owner_live["reasoning_efforts"]) == {"low", "high"}
    assert owner_live["cost_usd"] == pytest.approx(1.1)
    assert owner_live["retained_metrics"]["known_prompt_tokens"] == 100


async def test_empty_open_subset_and_cross_submitter_shares_match_live_reads(
    session, users
) -> None:
    """Empty open subsets leak no job metrics, and multi-key or revoked shares match."""
    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    task.visibility = TaskVisibility.PRIVATE
    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare

    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    group = await _group(session, benchmark, tasks, submitted_by=OWNER)
    all_private_job, private_trial = await _graded_trial(
        session, group, task, model="model-a", reward=0.9, cost=0.4
    )
    private_trial.owner_only = True
    private_trial.evaluation_config = None
    private_trial.evaluation_config_digest = None
    private_trial.evaluation_config_unrecorded = "cli_version_missing"
    private_stats = await session.get(Job, all_private_job.job_id)
    assert private_stats is not None
    private_stats.harbor_payload = {
        "_ge_retained_metrics": {
            "total_trajectories": 1,
            "observed_trajectories": 1,
            "known_prompt_tokens": 77,
            "prompt_tokens_covered_trajectories": 1,
        }
    }
    shared_job_row, shared_trial = await _graded_trial(
        session,
        group,
        task,
        submitted_by=OWNER,
        model="model-a",
        reward=0.9,
        cost=0.3,
    )
    shared_job_row.submitted_by = STRANGER
    other, owner_only_trial = await _graded_trial(
        session,
        group,
        task,
        submitted_by=STRANGER,
        model="model-b",
        reward=0.2,
        cost=0.7,
        member=False,
    )
    owner_only_trial.job_id = shared_job_row.job_id
    owner_only_trial.owner_only = True
    await session.delete(other)
    shared_stats = await session.get(Job, shared_job_row.job_id)
    assert shared_stats is not None
    shared_stats.n_total_trials = shared_stats.n_completed_trials = 2
    await session.flush()
    await project_family(session, task.org, task.name)

    for name in ("benchmark grantee", "operator"):
        live, stored_read = await _both_reads(
            session, VIEWERS[name], all_private_job.job_id
        )
        assert stored_read == live, name
        assert stored_read["retained_metrics"] is None, name
        assert stored_read["best_reward"] is None, name
        assert stored_read["cost_usd"] is None, name
        assert stored_read["evaluation_configuration_unresolved_count"] == 0, name
        assert stored_read["evaluation_configuration_unrecorded"] == [], name
    owner_priv_live, owner_priv_stored = await _both_reads(
        session, VIEWERS["benchmark owner"], all_private_job.job_id
    )
    assert owner_priv_stored == owner_priv_live
    assert owner_priv_stored["cost_usd"] == pytest.approx(0.4)
    assert owner_priv_stored["evaluation_configuration_unresolved_count"] == 1
    assert (
        owner_priv_stored["evaluation_configuration_unrecorded"][0]["reason"]
        == "cli_version_missing"
    )

    for name in ("benchmark owner", "benchmark grantee", "operator"):
        live, stored_read = await _both_reads(
            session, VIEWERS[name], shared_job_row.job_id
        )
        assert stored_read == live, name
    grantee_live, grantee_stored = await _both_reads(
        session, VIEWERS["benchmark grantee"], shared_job_row.job_id
    )
    assert grantee_stored["best_reward"] == grantee_live["best_reward"] == 0.9
    assert {c["model_name"] for c in grantee_stored["evaluation_configurations"]} == {
        "model-a",
        "model-b",
    }
    owner_only_trial.cost_usd = None
    owner_only_trial.cost_measurement_source = None
    await session.flush()
    unmeasured_live, unmeasured_stored = await _both_reads(
        session, VIEWERS["benchmark grantee"], shared_job_row.job_id
    )
    assert unmeasured_stored == unmeasured_live
    assert unmeasured_stored["cost_usd"] is None
    shared_job_row.submitted_by = OWNER
    shared_trial.submitted_by = STRANGER
    await session.flush()
    same_sub_live, same_sub_stored = await _both_reads(
        session, VIEWERS["benchmark grantee"], shared_job_row.job_id
    )
    assert same_sub_stored == same_sub_live
    assert same_sub_stored["cost_usd"] is None
    shared_job_row.submitted_by = STRANGER
    shared_trial.submitted_by = OWNER
    await session.flush()
    await _grant_state(session, benchmark, task, "withdrawn")
    revoked_live, revoked_stored = await _both_reads(
        session, VIEWERS["benchmark grantee"], shared_job_row.job_id
    )
    assert revoked_stored == revoked_live
    assert revoked_stored["best_reward"] == 0.2
    assert [c["model_name"] for c in revoked_stored["evaluation_configurations"]] == [
        "model-b"
    ]


async def test_every_share_marker_beside_a_shared_fix_opens_the_run(
    session, users
) -> None:
    """Beside a `_shared` fix, each share and evidence part carries the marker, so no
    such part reads as outcome-only and `assemble_run` opens the run on it."""
    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare

    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    task.visibility = TaskVisibility.PRIVATE
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    group = await _group(session, benchmark, tasks, submitted_by=OWNER)
    shared, _trial = await _graded_trial(
        session, group, task, submitted_by=OWNER, model="model-a", reward=0.9
    )
    shared.submitted_by = STRANGER
    other, own_trial = await _graded_trial(
        session, group, task, submitted_by=STRANGER, model="model-b", reward=0.2
    )
    own_trial.job_id = shared.job_id
    own_trial.owner_only = True
    await session.delete(other)
    await session.flush()
    await project_family(session, task.org, task.name)
    await stored.store_runs(session, [shared.job_id])

    bodies = {
        part.key: part.body
        for part in await session.scalars(
            sa.select(RunListPart).where(RunListPart.job_id == shared.job_id)
        )
    }
    assert any("_shared" in body and body["_shared"] for body in bodies.values())
    markers = [f"bench:{benchmark.benchmark_id}", "audience:evidence"]
    assert all("_shared" in bodies[key] for key in markers), bodies.keys()


async def test_multi_family_subset_ranking_keeps_per_family_counted_fallback(
    session, users
) -> None:
    """Multi-family subset grading applies counted-first per family before combining."""
    benchmark, tasks = await _benchmark(session, 2)
    family_a, family_b = tasks
    group = await _group(session, benchmark, tasks, submitted_by=OWNER)
    job, uncounted_a = await _graded_trial(
        session, group, family_a, model="model-a", reward=1.0, cost=0.1
    )
    uncounted_a.exception_type = "RuntimeError"
    other_b, counted_b = await _graded_trial(
        session, group, family_b, model="model-a", reward=0.1, cost=0.1, member=False
    )
    counted_b.job_id = job.job_id
    other_hidden, hidden_b = await _graded_trial(
        session, group, family_b, model="model-b", reward=None, cost=0.1, member=False
    )
    hidden_b.job_id = job.job_id
    hidden_b.owner_only = True
    await session.delete(other_b)
    await session.delete(other_hidden)
    await session.flush()
    await project_family(session, family_a.org, family_a.name)
    await project_family(session, family_b.org, family_b.name)

    for name in ("benchmark grantee", "operator", "benchmark owner"):
        live, stored_read = await _both_reads(session, VIEWERS[name], job.job_id)
        assert stored_read == live, name
        assert live["best_reward"] == 1.0, name
        assert live["solved"] is True, name


async def test_the_stored_row_has_no_redirect_to_a_purged_source_for_a_visitor(
    client, session, users, monkeypatch, bundle_storage, api_app
) -> None:
    """REST difference 2 (`run-submission.md`): only REST's visitor path points a
    public regrade at its purged source (no unpurged check); other readers match."""
    job_ids = await _reviewed_regrade(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    regrade, source_id, task_id = (
        await session.execute(
            sa.select(
                JobSubmission.job_id,
                JobSubmission.source_agent_job_id,
                JobSubmission.task_id,
            ).where(
                JobSubmission.job_id.in_(job_ids),
                JobSubmission.retry_of_trial_id.is_not(None),
            )
        )
    ).one()
    task = await session.get(Task, task_id)
    assert task is not None
    task.visibility = TaskVisibility.BENCHMARK
    await session.flush()
    viewers = ("visitor", "grant-less account", "operator")
    for name in viewers:
        expected, assembled = await _both_reads(session, VIEWERS[name], regrade)
        assert expected["human_preference"] == assembled["human_preference"], name

    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == source_id)
        .values(purged_at=datetime.now(UTC))
    )
    for name in viewers[1:]:
        expected, assembled = await _both_reads(session, VIEWERS[name], regrade)
        assert expected["human_preference"] == assembled["human_preference"], name
    expected, assembled = await _both_reads(session, VIEWERS["visitor"], regrade)
    assert expected["human_preference"] is not None
    assert assembled["human_preference"] is None


async def _runs(session, count: int) -> list[tuple[JobSubmission, Trial]]:
    """*count* listed runs of one task, each with a graded trial."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    runs = [await _graded_trial(session, group, tasks[0]) for _ in range(count)]
    await session.flush()
    return runs


async def test_a_failed_pass_answers_each_run_alone_and_keeps_the_failed_runs_asks(
    session, users, monkeypatch
) -> None:
    """When the pass over every ask fails, each run is answered alone: the failing run
    keeps its asks and stores no row, the other stores its row and clears its asks."""
    (broken, _), (healthy, _) = await _runs(session, 2)
    calculate = stored.calculate_runs
    passes: list[set[UUID]] = []

    async def breaks_one(db, job_ids):
        """Fail every pass that includes the broken run."""
        passes.append(set(job_ids))
        if broken.job_id in job_ids:
            raise RuntimeError("the pass broke")
        return await calculate(db, job_ids)

    monkeypatch.setattr(stored, "calculate_runs", breaks_one)
    # A worker commit drains queued score refreshes, whose writes ask for runs too.
    await drain_queued(worker_sessions(session))

    outcome = await stored.drain_run_asks(worker_sessions(session))

    assert outcome == (True, True)
    assert passes[0] >= {broken.job_id, healthy.job_id}
    assert {broken.job_id} in passes[1:] and {healthy.job_id} in passes[1:]
    asked = await _asked(session)
    assert broken.job_id in asked
    assert healthy.job_id not in asked
    assert set(await session.scalars(sa.select(RunListRow.job_id))) == {healthy.job_id}


async def test_a_stored_run_whose_rewrite_fails_loses_its_stored_row_until_it_is_stored(
    session, users, monkeypatch
) -> None:
    """A stored run whose rewrite fails alone loses its row and keys, floored under its
    submitter's key, and keeps its ask; the pass that succeeds stores them again."""
    (broken, _), (healthy, _) = await _runs(session, 2)
    factory = worker_sessions(session)
    # A worker commit drains queued score refreshes, whose writes ask for runs too.
    await drain_queued(factory)
    assert await stored.drain_run_asks(factory) == (True, False)
    held, _parts = await _contents(session, broken.job_id)
    assert f"user:{broken.submitted_by}" in held
    for job in (broken, healthy):
        session.add(RunListAsk(job_id=job.job_id))
    await session.flush()
    calculate = stored.calculate_runs

    async def breaks_one(db, job_ids):
        """Fail every pass that includes the broken run."""
        if broken.job_id in job_ids:
            raise RuntimeError("the pass broke")
        return await calculate(db, job_ids)

    monkeypatch.setattr(stored, "calculate_runs", breaks_one)
    assert await stored.drain_run_asks(factory) == (True, True)

    assert set(await session.scalars(sa.select(RunListRow.job_id))) == {healthy.job_id}
    assert await _contents(session, broken.job_id) == (set(), {})
    floored = sa.select(RunListFloor.key).where(RunListFloor.job_id == broken.job_id)
    assert f"user:{broken.submitted_by}" in set(await session.scalars(floored))
    assert set(await session.scalars(sa.select(RunListAsk.job_id))) == {broken.job_id}

    monkeypatch.setattr(stored, "calculate_runs", calculate)
    assert await stored.drain_run_asks(factory) == (True, False)
    assert (await _contents(session, broken.job_id))[0] == held
    assert not set(await session.scalars(sa.select(RunListAsk.job_id)))


async def test_a_run_whose_rewrite_committed_before_it_failed_keeps_the_row_stored(
    session, users, monkeypatch
) -> None:
    """A rewrite that commits and then fails, as a lost reply does, has stored the run
    and cleared its asks: the row stays, since a drop would leave no row and no ask."""
    (lost, _), (other, _) = await _runs(session, 2)
    factory = worker_sessions(session)
    # A worker commit drains queued score refreshes, whose writes ask for runs too.
    await drain_queued(factory)
    await _asked(session)
    for job in (lost, other):
        session.add(RunListAsk(job_id=job.job_id))
    await session.flush()
    answer = stored._answer

    async def reply_lost(sessions, asked):
        """Fail the pass over both runs outright, and the lost run's own after it
        commits."""
        runs = {job_id for _ask, job_id in asked}
        if runs != {lost.job_id, other.job_id}:
            await answer(sessions, asked)
        if lost.job_id in runs:
            raise ConnectionError("the commit's reply never arrived")

    monkeypatch.setattr(stored, "_answer", reply_lost)
    assert await stored.drain_run_asks(factory) == (True, True)

    held, _parts = await _contents(session, lost.job_id)
    assert f"user:{lost.submitted_by}" in held
    stored_runs = set(await session.scalars(sa.select(RunListRow.job_id)))
    assert stored_runs == {lost.job_id, other.job_id}
    assert not set(await session.scalars(sa.select(RunListAsk.job_id)))


async def test_a_run_that_cannot_be_withheld_holds_up_no_run_after_it(
    session, users, monkeypatch
) -> None:
    """When a run's rewrite fails and dropping its row fails too, the pass still stores
    the runs after it, and the run keeps its old row, its keys and its ask."""
    broken, healthy = sorted(
        (job for job, _trial in await _runs(session, 2)), key=lambda job: job.job_id
    )
    factory = worker_sessions(session)
    # A worker commit drains queued score refreshes, whose writes ask for runs too.
    await drain_queued(factory)
    assert await stored.drain_run_asks(factory) == (True, False)
    # The healthy run's row is taken away, so only this pass storing it brings it back.
    await session.execute(
        sa.delete(RunListRow).where(RunListRow.job_id == healthy.job_id)
    )
    rows = sa.select(RunListRow.job_id)
    assert set(await session.scalars(rows)) == {broken.job_id}
    held_before = await _contents(session, broken.job_id)
    assert f"user:{broken.submitted_by}" in held_before[0]
    for job in (broken, healthy):
        session.add(RunListAsk(job_id=job.job_id))
    await session.flush()
    calculate = stored.calculate_runs

    async def breaks_one(db, job_ids):
        """Fail every pass that includes the broken run."""
        if broken.job_id in job_ids:
            raise RuntimeError("the pass broke")
        return await calculate(db, job_ids)

    async def drop_fails(db, job_ids, at=None):
        """Fail the drop of the broken run's row."""
        raise RuntimeError("the drop broke")

    monkeypatch.setattr(stored, "calculate_runs", breaks_one)
    monkeypatch.setattr(stored, "_drop", drop_fails)
    assert await stored.drain_run_asks(factory) == (True, True)

    assert set(await session.scalars(sa.select(RunListAsk.job_id))) == {broken.job_id}
    assert set(await session.scalars(rows)) == {broken.job_id, healthy.job_id}
    assert await _contents(session, broken.job_id) == held_before
    healthy_keys, _parts = await _contents(session, healthy.job_id)
    assert f"user:{healthy.submitted_by}" in healthy_keys


async def test_an_ask_committed_during_a_pass_outlives_it_and_the_next_answers_it(
    session, users, monkeypatch
) -> None:
    """A pass clears only the asks it read: one another session commits while the pass
    stores rows stays queued, and the next drain answers it."""
    (first, _), (second, _) = await _runs(session, 2)
    factory = worker_sessions(session)
    # A worker commit drains queued score refreshes, whose writes ask for runs too.
    await drain_queued(factory)
    await _asked(session)
    session.add(RunListAsk(job_id=first.job_id))
    await session.flush()
    store = stored.store_runs

    async def asked_meanwhile(db, job_ids, at=None):
        """Commit a write that asks for the other run, then store the asked runs."""
        async with factory() as other, other.begin():
            await other.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == second.job_id)
                .values(status=RunStatus.RUNNING, finished_at=None)
            )
        return await store(db, job_ids, at)

    monkeypatch.setattr(stored, "store_runs", asked_meanwhile)
    assert await stored.drain_run_asks(factory) == (True, False)
    assert set(await session.scalars(sa.select(RunListAsk.job_id))) == {second.job_id}
    assert set(await session.scalars(sa.select(RunListRow.job_id))) == {first.job_id}

    monkeypatch.setattr(stored, "store_runs", store)
    assert await stored.drain_run_asks(factory) == (True, False)
    assert not set(await session.scalars(sa.select(RunListAsk.job_id)))
    status = await session.scalar(
        sa.select(RunListRow.status).where(RunListRow.job_id == second.job_id)
    )
    assert status == RunStatus.RUNNING


async def test_a_pass_answers_the_queue_in_batches_of_runs_oldest_ask_first(
    session, users, monkeypatch
) -> None:
    """More asked runs than one batch are stored over several commits, oldest ask first,
    none above the batch, until every run has its row and no ask is left."""
    made = [job.job_id for job, _trial in await _runs(session, 5)]
    factory = worker_sessions(session)
    # A worker commit drains queued score refreshes, whose writes ask for runs too.
    await drain_queued(factory)
    await _asked(session)
    for job_id in reversed(made):
        session.add(RunListAsk(job_id=job_id))
        await session.flush()
    store = stored.store_runs
    batches: list[set[UUID]] = []

    async def recorded(db, job_ids, at=None):
        """Note each batch the pass stores, then store it."""
        batches.append(set(job_ids))
        return await store(db, job_ids, at)

    monkeypatch.setattr(stored, "store_runs", recorded)
    monkeypatch.setattr(stored, "RUN_BATCH", 2, raising=False)

    assert await stored.drain_run_asks(factory) == (True, False)
    assert batches == [{made[4], made[3]}, {made[2], made[1]}, {made[0]}]
    assert set(await session.scalars(sa.select(RunListRow.job_id))) == set(made)
    assert not set(await session.scalars(sa.select(RunListAsk.job_id)))


async def test_an_ask_committed_during_a_pass_is_answered_before_the_batches_left(
    session, users, monkeypatch
) -> None:
    """A run asked for while a pass works through its batches is stored in the next
    commit, newest first, a waiting batch after each; one asked again is stored once."""
    made = [job.job_id for job, _trial in await _runs(session, 5)]
    factory = worker_sessions(session)
    await drain_queued(factory)
    await _asked(session)
    for job_id in made[:3]:
        session.add(RunListAsk(job_id=job_id))
        await session.flush()
    store = stored.store_runs
    batches: list[set[UUID]] = []
    # Asked during the first batch: a run already waiting last, then a new one; and
    # during the batch after it, one more.
    late = {0: [made[2], made[3]], 1: [made[4]]}

    async def recorded(db, job_ids, at=None):
        """Note each batch the pass stores, and ask for the runs due during it."""
        # The test's sessions share one transaction; a second ask for a run names
        # another, as a later commit's would.
        for job_id in late.get(len(batches), []):
            await db.execute(sa.insert(RunListAsk).values(job_id=job_id, asked_in=0))
        batches.append(set(job_ids))
        return await store(db, job_ids, at)

    monkeypatch.setattr(stored, "store_runs", recorded)
    monkeypatch.setattr(stored, "RUN_BATCH", 1, raising=False)

    assert await stored.drain_run_asks(factory) == (True, False)
    assert batches == [{made[0]}, {made[2]}, {made[1]}, {made[4]}, {made[3]}]
    assert not set(await session.scalars(sa.select(RunListAsk.job_id)))


async def test_a_run_asked_for_during_every_commit_does_not_hold_the_waiting_runs(
    session, users, monkeypatch
) -> None:
    """A waiting batch follows each late one, so a run asked for again during every
    commit takes each other commit and the runs that waited are all stored meanwhile."""
    made = [job.job_id for job, _trial in await _runs(session, 4)]
    factory = worker_sessions(session)
    await drain_queued(factory)
    await _asked(session)
    for job_id in made[:3]:
        session.add(RunListAsk(job_id=job_id))
        await session.flush()
    store = stored.store_runs
    batches: list[set[UUID]] = []

    async def recorded(db, job_ids, at=None):
        """Note each batch stored, asking for the last run during the first five."""
        if len(batches) < 5:
            # Each ask names its own commit, as the trigger's transaction id does.
            asked = {"job_id": made[3], "asked_in": len(batches)}
            await db.execute(sa.insert(RunListAsk).values(**asked))
        batches.append(set(job_ids))
        return await store(db, job_ids, at)

    monkeypatch.setattr(stored, "store_runs", recorded)
    monkeypatch.setattr(stored, "RUN_BATCH", 1, raising=False)

    assert await stored.drain_run_asks(factory) == (True, False)
    late = {made[3]}
    assert batches == [{made[0]}, late, {made[1]}, late, {made[2]}, late]
    assert not set(await session.scalars(sa.select(RunListAsk.job_id)))


async def test_a_run_asked_during_a_pass_shares_its_commit_with_no_waiting_run(
    session, users, monkeypatch
) -> None:
    """A run asked for mid-pass is stored in a commit of its own, so one that fails
    whenever it is asked for sends no batch of waiting runs to one-at-a-time commits."""
    made = [job.job_id for job, _trial in await _runs(session, 5)]
    factory = worker_sessions(session)
    await drain_queued(factory)
    await _asked(session)
    for job_id in made[:4]:
        session.add(RunListAsk(job_id=job_id))
        await session.flush()
    store = stored.store_runs
    batches: list[set[UUID]] = []

    async def recorded(db, job_ids, at=None):
        """Note each batch the pass stores, asking for the last run during the first."""
        if not batches:
            await db.execute(sa.insert(RunListAsk).values(job_id=made[4], asked_in=0))
        batches.append(set(job_ids))
        return await store(db, job_ids, at)

    monkeypatch.setattr(stored, "store_runs", recorded)
    monkeypatch.setattr(stored, "RUN_BATCH", 2, raising=False)

    assert await stored.drain_run_asks(factory) == (True, False)
    assert batches == [{made[0], made[1]}, {made[4]}, {made[2], made[3]}]
    assert not set(await session.scalars(sa.select(RunListAsk.job_id)))


async def test_a_run_that_leaves_the_listed_set_loses_its_row_keys_and_parts(
    session, users
) -> None:
    """A stored run that becomes another judge's added grade is no longer listed: the
    next pass deletes its row with its keys and parts, and keeps the other run's."""
    (kept, kept_trial), (left, _) = await _runs(session, 2)
    both = [kept.job_id, left.job_id]
    assert await stored.store_runs(session, both) == 2
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == left.job_id)
        .values(
            grading_purpose=ADDITIONAL_GRADING, retry_of_trial_id=kept_trial.trial_id
        )
    )

    await stored.store_runs(session, both)

    for table in (RunListRow, RunListKey, RunListPart):
        held = set(await session.scalars(sa.select(table.job_id)))
        assert held == {kept.job_id}, table.__tablename__


async def _row_versions(
    session, job_id: UUID
) -> dict[tuple[str, ...], tuple[str, str]]:
    """Each stored key and part row of *job_id*, keyed by name, with its `(xmin, ctid)`;
    a row deleted and reinserted in a later worker commit gets new values for both."""
    keys = await session.execute(
        sa.text(
            "SELECT key, xmin::text, ctid::text FROM run_list_keys WHERE job_id = :job"
        ),
        {"job": job_id},
    )
    parts = await session.execute(
        sa.text(
            "SELECT part, key, xmin::text, ctid::text FROM run_list_parts"
            " WHERE job_id = :job"
        ),
        {"job": job_id},
    )
    return {
        **{("key", key): (xmin, ctid) for key, xmin, ctid in keys},
        **{("part", part, key): (xmin, ctid) for part, key, xmin, ctid in parts},
    }


async def _drained_run(session) -> tuple[JobSubmission, Task, Any]:
    """One private-task run stored by a drain, its task, and the worker factory."""
    benchmark, tasks = await _benchmark(session, 1)
    tasks[0].visibility = TaskVisibility.PRIVATE
    group = await _group(session, benchmark, tasks)
    job, _trial = await _graded_trial(session, group, tasks[0])
    await session.flush()
    factory = worker_sessions(session)
    # A worker commit drains queued score refreshes, whose writes ask for runs too.
    await drain_queued(factory)
    await stored.drain_run_asks(factory)
    return job, tasks[0], factory


async def _redrained(factory, table: Any, clause: Any, **changed: Any) -> None:
    """Commit one update of *table*'s rows matching *clause* in a worker, then drain."""
    async with factory() as writer, writer.begin():
        await writer.execute(sa.update(table).where(clause).values(**changed))
    await drain_queued(factory)
    await stored.drain_run_asks(factory)


async def test_a_token_only_commit_rewrites_the_row_and_no_key_or_part_row(
    session, users
) -> None:
    """A commit that moves only a run's token count rewrites its row and leaves every
    stored key and part row as it was, so Zero copies none of them."""
    job, _task, factory = await _drained_run(session)
    before = await _row_versions(session, job.job_id)
    assert {name[0] for name in before} == {"key", "part"}

    await _redrained(factory, Job, Job.job_id == job.job_id, n_input_tokens=1234)

    tokens = await session.scalar(
        sa.select(RunListRow.row["n_input_tokens"].as_integer()).where(
            RunListRow.job_id == job.job_id
        )
    )
    assert tokens == 1234
    assert await _row_versions(session, job.job_id) == before


async def test_a_moved_part_body_rewrites_that_part_alone(session, users) -> None:
    """A commit that moves only what the owner part shows updates that one part row;
    every key and every other part keeps its row."""
    job, _task, factory = await _drained_run(session)
    before = await _row_versions(session, job.job_id)
    assert sum(name[0] == "part" for name in before) > 1
    assert {"evidence_part", "submitter_part"} <= {
        name[1] for name in before if name[0] == "part"
    }

    await _redrained(
        factory,
        JobSubmission,
        JobSubmission.job_id == job.job_id,
        external_ref="lane-machine-2",
    )

    after = await _row_versions(session, job.job_id)
    owner = ("part", "owner_part", stored.OWNER_KEY)
    assert set(after) == set(before)
    assert {name for name in after if after[name] != before[name]} == {owner}
    body = await session.scalar(
        sa.select(RunListPart.body).where(
            RunListPart.job_id == job.job_id, RunListPart.part == "owner_part"
        )
    )
    assert body["external_ref"] == "lane-machine-2"


async def test_a_visibility_change_moves_only_its_key_and_ends_as_a_full_rebuild(
    session, users
) -> None:
    """A private task curated into the benchmark corpus moves only the audience key and
    trial-gated parts, and the rows end equal to storing the run from nothing."""
    job, task, factory = await _drained_run(session)
    before = await _row_versions(session, job.job_id)
    assert {"evidence_part", "submitter_part"} <= {
        name[1] for name in before if name[0] == "part"
    }

    await _redrained(
        factory,
        Task,
        Task.task_id == task.task_id,
        visibility=TaskVisibility.BENCHMARK,
        state=ReviewState.ACCEPTED,
    )

    after = await _row_versions(session, job.job_id)
    moved_keys = {name for name in set(before) ^ set(after) if name[0] == "key"}
    assert moved_keys and all(key.startswith("audience:") for _, key in moved_keys)
    assert {name for name in after if name[0] == "part"} < {
        name for name in before if name[0] == "part"
    }
    assert {name: after[name] for name in after if name in before} == {
        name: before[name] for name in after if name in before
    }

    diffed = await _contents(session, job.job_id)
    # A fresh worker session, as a pass uses, since the test session's identity map
    # still holds the task at its old visibility.
    async with factory() as writer, writer.begin():
        await writer.execute(
            sa.delete(RunListRow).where(RunListRow.job_id == job.job_id)
        )
        assert await stored.store_runs(writer, [job.job_id]) == 1
    assert await _contents(session, job.job_id) == diffed


async def test_a_publication_adds_the_open_key_and_part_and_its_end_takes_them(
    session, users
) -> None:
    """Publishing a benchmark adds `bench:open` and that key's share part to its
    groups' stored runs; unpublishing takes only those, and floors no run for it."""
    job, _task, factory = await _drained_run(session)
    benchmark_id = await session.scalar(
        sa.select(RunGroup.custom_benchmark_id)
        .join(RunGroupJob, RunGroupJob.group_id == RunGroup.group_id)
        .where(RunGroupJob.job_id == job.job_id)
    )
    own, benchmark = (
        f"bench:{benchmark_id}",
        CustomBenchmark.benchmark_id == benchmark_id,
    )

    async def shares() -> set[tuple[str, ...]]:
        """The run's stored benchmark keys and share parts, by name."""
        return {
            name
            for name in await _row_versions(session, job.job_id)
            if name[-1].startswith("bench")
        }

    private = {("key", own), ("part", "share_part", own)}
    assert await shares() == private

    await _redrained(
        factory,
        CustomBenchmark,
        benchmark,
        visibility="public",
        published_at=datetime.now(UTC),
    )
    assert await shares() == private | {
        ("key", "bench:open"),
        ("part", "share_part", "bench:open"),
    }

    floored = sa.select(RunListFloor.key).where(RunListFloor.job_id == job.job_id)
    # A narrowing while published still floors the holders of `bench:open`.
    narrowed = Trial.job_id == job.job_id
    await _redrained(factory, Trial, narrowed, owner_only=True)
    assert "bench:open" in set(await session.scalars(floored))
    await _redrained(factory, Trial, narrowed, owner_only=False)
    async with factory() as writer, writer.begin():
        await writer.execute(sa.delete(RunListFloor))

    await _redrained(
        factory, CustomBenchmark, benchmark, visibility="private", published_at=None
    )
    assert await shares() == private
    assert (await session.scalars(floored)).all() == []


async def test_a_publication_gives_member_runs_the_open_scope_key_and_its_end_takes_it(
    session, users
) -> None:
    """A published live benchmark's member-task runs, in its group or not, hold
    `cb:open:<id>` beside `cb:<id>`; unpublishing, archiving or deleting takes it."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    launched, _ = await _graded_trial(session, group, tasks[0])
    alone, _ = await _graded_trial(session, group, tasks[0], member=False)
    await session.flush()
    factory = worker_sessions(session)
    await drain_queued(factory)
    await stored.drain_run_asks(factory)
    member = f"cb:{benchmark.benchmark_id}"
    # Spelled out, not read from `OPEN_SCOPE_KEY`: Zero's `benchmarkRuns` names it too.
    opened = {member, f"cb:open:{benchmark.benchmark_id}"}
    chosen = CustomBenchmark.benchmark_id == benchmark.benchmark_id

    async def scopes() -> list[set[str]]:
        """Each run's stored `cb:` keys, the group's run first."""
        held = [await _contents(session, job.job_id) for job in (launched, alone)]
        return [{key for key in keys if key.startswith("cb:")} for keys, _parts in held]

    async def publish() -> None:
        """Publish the benchmark as its route writes it, and drain."""
        published = {"visibility": "public", "published_at": datetime.now(UTC)}
        await _redrained(factory, CustomBenchmark, chosen, **published)

    assert await scopes() == [{member}, {member}]
    await publish()
    assert await scopes() == [opened, opened]

    await _redrained(
        factory, CustomBenchmark, chosen, visibility="private", published_at=None
    )
    assert await scopes() == [{member}, {member}]
    floored = sa.select(RunListFloor.job_id).where(
        RunListFloor.job_id.in_([launched.job_id, alone.job_id])
    )
    assert (await session.scalars(floored)).all() == []

    await publish()
    archived = datetime.now(UTC)
    await _redrained(
        factory, CustomBenchmark, chosen, archived_at=archived, updated_at=archived
    )
    assert await scopes() == [{member}, {member}]
    assert (await session.scalars(floored)).all() == []

    await _redrained(factory, CustomBenchmark, chosen, archived_at=None)
    assert await scopes() == [opened, opened]
    started = {"deletion_started_at": datetime.now(UTC)}
    await _redrained(factory, CustomBenchmark, chosen, **started)
    assert await scopes() == [{member}, {member}]
    assert (await session.scalars(floored)).all() == []


@pytest.mark.parametrize("viewer", ["grant-less account", "published-benchmark reader"])
async def test_an_unpublish_closes_a_run_to_other_accounts_once_its_row_is_rewritten(
    session, users, viewer
) -> None:
    """An unrelated account's keys match a published run's stored keys by `bench:open`
    alone, and none of them once the unpublish pass has rewritten the row."""
    job, _task, factory = await _drained_run(session)
    benchmark_id = await session.scalar(
        sa.select(RunGroup.custom_benchmark_id)
        .join(RunGroupJob, RunGroupJob.group_id == RunGroup.group_id)
        .where(RunGroupJob.job_id == job.job_id)
    )
    benchmark = CustomBenchmark.benchmark_id == benchmark_id
    await _redrained(
        factory,
        CustomBenchmark,
        benchmark,
        visibility="public",
        published_at=datetime.now(UTC),
    )
    published, _parts = await _contents(session, job.job_id)
    assert published & set(await viewer_run_keys(session, VIEWERS[viewer])) == {
        "bench:open"
    }

    await _redrained(
        factory, CustomBenchmark, benchmark, visibility="private", published_at=None
    )

    rewritten, _parts = await _contents(session, job.job_id)
    assert not rewritten & set(await viewer_run_keys(session, VIEWERS[viewer]))


async def _contents(
    session, job_id: UUID
) -> tuple[set[str], dict[tuple[str, str], Any]]:
    """The run's stored keys and its part bodies by `(part, key)`."""
    keys = set(
        await session.scalars(
            sa.select(RunListKey.key).where(RunListKey.job_id == job_id)
        )
    )
    parts = await session.execute(
        sa.select(RunListPart.part, RunListPart.key, RunListPart.body).where(
            RunListPart.job_id == job_id
        )
    )
    return keys, {(part, key): body for part, key, body in parts}


async def test_a_rewrite_dropping_more_rows_than_binds_allow_deletes_them_all(
    session, users, monkeypatch
) -> None:
    """A rewrite that drops more key and part rows than one statement may bind (32767)
    deletes them all, and the rows end equal to a plain store's."""
    job, _task, factory = await _drained_run(session)
    plain = await _contents(session, job.job_id)
    calculate = stored.calculate_runs
    # One row past the limit for a key row's 2 values and a part row's 3.
    extra_keys = [f"dataset:{uuid4()}" for _ in range(32767 // 2 + 1)]
    extra_parts = [
        ("share_part", f"bench:{uuid4()}", {"trial_rewards": {}})
        for _ in range(32767 // 3 + 1)
    ]

    async def widened(db, job_ids):
        """The real calculation, with the extra keys and parts on every run."""
        return {
            job_id: (values, sorted([*held, *extra_keys]), [*bodies, *extra_parts])
            for job_id, (values, held, bodies) in (await calculate(db, job_ids)).items()
        }

    monkeypatch.setattr(stored, "calculate_runs", widened)
    async with factory() as writer, writer.begin():
        assert await stored.store_runs(writer, [job.job_id]) == 1
    widened_keys, widened_parts = await _contents(session, job.job_id)
    assert len(widened_keys) == len(plain[0]) + len(extra_keys)
    assert len(widened_parts) == len(plain[1]) + len(extra_parts)

    monkeypatch.setattr(stored, "calculate_runs", calculate)
    async with factory() as writer, writer.begin():
        assert await stored.store_runs(writer, [job.job_id]) == 1
    assert await _contents(session, job.job_id) == plain


async def test_a_rewrite_of_two_runs_deletes_only_the_rows_each_run_dropped(
    session, users, monkeypatch
) -> None:
    """Two runs rewritten in one store each drop the key and part the other keeps, and
    each keeps the other's: a delete matches whole rows, never column by column."""
    first, _, factory = await _drained_run(session)
    second, _, _ = await _drained_run(session)
    runs = [first.job_id, second.job_id]
    calculate = stored.calculate_runs
    pairs = [(f"dataset:{uuid4()}", f"bench:{uuid4()}") for _ in runs]
    dropped: dict[UUID, tuple[str, str]] = {}

    async def extended(db, job_ids):
        """The real calculation, with both extra keys and their parts on every run, less
        the one that run drops."""
        result = {}
        for job_id, (values, held, bodies) in (await calculate(db, job_ids)).items():
            extra = [pair for pair in pairs if pair != dropped.get(job_id)]
            keys = sorted([*held, *itertools.chain.from_iterable(extra)])
            # Review finding shown invalid (2026-11-27): every reader of these runs
            # reads their only trial, so open_ids == all_ids and calculate_runs
            # stores only its trial reward map under the benchmark share key.
            rewards = next(
                body["trial_rewards"]
                for _, key, body in bodies
                if key == stored.EVIDENCE_KEY
            )
            shares = [
                ("share_part", bench, {"trial_rewards": rewards}) for _, bench in extra
            ]
            result[job_id] = (values, keys, [*bodies, *shares])
        return result

    monkeypatch.setattr(stored, "calculate_runs", extended)
    async with factory() as writer, writer.begin():
        assert await stored.store_runs(writer, runs) == 2
    dropped.update(zip(runs, pairs, strict=True))
    async with factory() as writer, writer.begin():
        assert await stored.store_runs(writer, runs) == 2
    for job_id, (gone_key, gone_bench), (kept_key, kept_bench) in (
        (runs[0], *pairs),
        (runs[1], *reversed(pairs)),
    ):
        keys, parts = await _contents(session, job_id)
        assert kept_key in keys
        assert gone_key not in keys
        assert kept_bench in keys
        assert gone_bench not in keys
        assert ("share_part", kept_bench) in parts
        assert ("share_part", gone_bench) not in parts


async def test_worker_start_asks_for_each_run_with_no_row_or_an_older_shape(
    session, users
) -> None:
    """The start ask names a listed run with no row and one with a row of another
    shape; a run with a current row and a judge's added grade are left alone."""
    (missing, _), (older, _), (current, trial), (grade, _) = await _runs(session, 4)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == grade.job_id)
        .values(grading_purpose=ADDITIONAL_GRADING, retry_of_trial_id=trial.trial_id)
    )
    await stored.store_runs(session, [missing.job_id, older.job_id, current.job_id])
    await session.execute(
        sa.delete(RunListRow).where(RunListRow.job_id == missing.job_id)
    )
    await session.execute(
        sa.update(RunListRow)
        .where(RunListRow.job_id == older.job_id)
        .values(shape="sha256:older")
    )
    # A worker commit drains queued score refreshes, whose writes ask for runs too.
    await drain_queued(worker_sessions(session))
    await _asked(session)

    await stored.ask_for_stale_rows(worker_sessions(session))

    assert await _asked(session) == {missing.job_id, older.job_id}


async def _asked(session) -> set[UUID]:
    """The runs asked for since the last clear, then clear them."""
    asked = set(await session.scalars(sa.select(RunListAsk.job_id)))
    await session.execute(sa.delete(RunListAsk))
    return asked


async def _group_held_unapproved_origin(session, jobs) -> Skill2EnvTaskOrigin | None:
    """Find the unapproved origin held by the corpus's unapproved group run."""
    return await session.scalar(
        sa.select(Skill2EnvTaskOrigin)
        .join(RunGroupTask, RunGroupTask.task_id == Skill2EnvTaskOrigin.task_id)
        .join(RunGroupJob, RunGroupJob.group_id == RunGroupTask.group_id)
        .where(
            RunGroupJob.job_id == jobs["unapproved group run"].job_id,
            Skill2EnvTaskOrigin.security_approved_at.is_(None),
        )
    )


@pytest.mark.parametrize("source", ["origin deletion", "mark update"])
async def test_unapproved_group_origin_change_asks_group_run(
    session, users, source: str
) -> None:
    """A mark change asks group, direct and trial-only runs."""
    jobs, _benchmark, _successor = await _parity_corpus(session)
    group_job_id = jobs["unapproved group run"].job_id
    origin = await _group_held_unapproved_origin(session, jobs)
    assert origin is not None
    assert (
        await session.scalar(
            sa.select(JobSubmission.job_id)
            .where(JobSubmission.task_id == origin.task_id)
            .limit(1)
        )
    ) is None
    assert (
        await session.scalar(
            sa.select(Trial.job_id).where(Trial.task_id == origin.task_id).limit(1)
        )
    ) is None
    await _asked(session)
    if source == "origin deletion":
        await session.delete(origin)
        await session.flush()
        expected = {group_job_id}
    else:
        marked_task = await session.get(Task, origin.task_id)
        assert marked_task is not None
        direct = JobSubmission(
            job_id=uuid4(),
            kind="harbor_run",
            submitted_by=OWNER,
            task_id=marked_task.task_id,
            status=RunStatus.PENDING,
            harbor_job_config={},
            estimated_usd=None,
        )
        session.add(direct)

        group = await session.scalar(
            sa.select(RunGroup)
            .join(RunGroupJob, RunGroupJob.group_id == RunGroup.group_id)
            .where(RunGroupJob.job_id == group_job_id)
        )
        assert group is not None
        imported, imported_trial = await _graded_trial(
            session, group, marked_task, member=False, submitted_by=OWNER
        )
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == imported.job_id)
            .values(task_id=None)
        )
        await session.flush()
        assert (
            await session.scalar(
                sa.select(Trial.trial_id).where(Trial.job_id == direct.job_id)
            )
            is None
        )
        assert (
            await session.scalar(
                sa.select(RunGroupJob.job_id).where(RunGroupJob.job_id == direct.job_id)
            )
            is None
        )
        assert (
            await session.scalar(
                sa.select(JobSubmission.task_id).where(
                    JobSubmission.job_id == imported.job_id
                )
            )
            is None
        )
        assert imported_trial.task_id == marked_task.task_id
        assert (
            await session.scalar(
                sa.select(RunGroupJob.job_id).where(
                    RunGroupJob.job_id == imported.job_id
                )
            )
            is None
        )
        await _asked(session)
        await session.execute(
            sa.update(Task)
            .where(Task.task_id == origin.task_id)
            .values(generated_origin="approved")
        )
        expected = {group_job_id, direct.job_id, imported.job_id}
    assert await _asked(session) == expected


async def test_unapproved_task_publication_transition_hits_approval_guard(
    session, users
) -> None:
    """A minted private draft cannot be published before security approval."""
    from skill2env_support import generated_task

    task = await generated_task(session)
    assert task.visibility is TaskVisibility.PRIVATE
    assert task.state is ReviewState.DRAFT
    origin = await session.get(Skill2EnvTaskOrigin, task.task_id)
    assert origin is not None and origin.security_approved_at is None
    # Production import mints private/draft before adding the unapproved origin.
    with pytest.raises(sa.exc.DBAPIError) as refused:
        async with session.begin_nested():
            await session.execute(
                sa.update(Task)
                .where(Task.task_id == task.task_id)
                .values(
                    visibility=TaskVisibility.BENCHMARK,
                    state=ReviewState.ACCEPTED,
                )
            )
    assert getattr(refused.value.orig, "sqlstate", None) == "P0001"
    assert "Skill2Env publication requires security approval" in str(refused.value.orig)


async def test_every_asked_table_asks_from_a_real_write(
    client, session, users, monkeypatch, bundle_storage, api_app
) -> None:
    """Deletes and reinserts ask each row's seed runs; permitted no-op updates
    ask nothing."""
    await _reviewed_regrade(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    jobs, _benchmark, _successor = await _parity_corpus(session)
    await _rarer_sources(session, jobs)
    await _asked(session)
    unreached: list[str] = []
    held: list[str] = []
    bare: list[str] = []
    for table, seeds, columns in stored.ASK_TABLES:
        key = [c.name for c in Base.metadata.tables[table].primary_key]
        reached = seeds.format(r="r")
        if table == "skill2env_task_origins":
            origin = await _group_held_unapproved_origin(session, jobs)
            assert origin is not None
            found = (origin.task_id,)
        elif table == "tasks":
            found = (jobs["approved generated"].task_id,)
        elif table == "custom_benchmarks":
            # Rows come back in no order and a benchmark a group holds refuses its
            # delete: name the one no group holds, so the delete asks its members' runs.
            member = CustomBenchmarkTask.task_id == jobs["approved generated"].task_id
            found = (
                (
                    await session.execute(
                        sa.select(CustomBenchmarkTask.benchmark_id).where(member)
                    )
                ).scalar_one(),
            )
        else:
            found = (
                await session.execute(
                    sa.text(
                        f"SELECT {', '.join(f'r.{c}' for c in key)} "
                        f"FROM {table} r WHERE "
                        f"EXISTS (SELECT 1 FROM ({reached}) seed(job_id) "
                        "WHERE seed.job_id IS NOT NULL) LIMIT 1"
                    )
                )
            ).first()
        if found is None:
            unreached.append(table)
            continue
        match = " AND ".join(f"{c} = :{c}" for c in key)
        values = dict(zip(key, found, strict=True))
        on_row = " AND ".join(f"r.{c} = :{c}" for c in key)
        names = sa.text(
            f"SELECT seed.job_id FROM {table} r CROSS JOIN LATERAL "
            f"({reached}) seed(job_id) WHERE {on_row}"
        )
        named = set(await session.scalars(names, values))
        if table == "skill2env_task_origins":
            assert jobs["unapproved group run"].job_id in named
        elif table == "tasks":
            assert jobs["approved generated"].job_id in named
        if columns:
            same = ", ".join(f"{c} = {c}" for c in columns)
            try:
                async with session.begin_nested():
                    await session.execute(
                        sa.text(f"UPDATE {table} SET {same} WHERE {match}"), values
                    )
            except sa.exc.IntegrityError as refused:
                # The table's own guard refuses every update, so none ever asks.
                assert getattr(refused.orig, "sqlstate", None) == IMMUTABLE, (
                    table,
                    refused,
                )
                held.append(table)
            assert not await _asked(session), table
        try:
            async with session.begin_nested() as deleted:
                await session.execute(
                    sa.text(
                        f"CREATE TEMP TABLE ask_kept AS SELECT * FROM {table} "
                        f"WHERE {match}"
                    ),
                    values,
                )
                await session.execute(
                    sa.text(f"DELETE FROM {table} WHERE {match}"), values
                )
                asked = set(await session.scalars(sa.select(RunListAsk.job_id)))
                await session.execute(sa.delete(RunListAsk))
                await session.execute(
                    sa.text(f"INSERT INTO {table} SELECT * FROM ask_kept")
                )
                inserted = set(await session.scalars(sa.select(RunListAsk.job_id)))
                # A cascade took the row's children, so the seeds read what is left.
                named_back = set(await session.scalars(names, values))
                await deleted.rollback()
        except sa.exc.IntegrityError as refused:
            # Rows still point at it or it is evidence; its insert asked when written.
            assert getattr(refused.orig, "sqlstate", None) in (
                *POINTED_AT,
                IMMUTABLE,
            ), (table, refused)
            continue
        assert named - {None} <= asked, table
        assert named_back - {None} <= inserted, table
        if not named_back - {None}:
            bare.append(table)
    assert unreached == [], unreached
    assert bare == CHILD_SEEDED_TABLES, bare
    assert held == IMMUTABLE_TABLES, held


async def test_an_update_asks_only_when_a_read_column_moves(session, users) -> None:
    """A run's lease timer moving asks nothing; the run finishing, as the worker writes
    it later by update, asks for it and the runs its lineage reaches."""
    jobs, _benchmark, _successor = await _parity_corpus(session)
    job = jobs["regrade of a hidden trial"]
    await session.flush()
    await _asked(session)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(look_at=sa.func.now() + sa.text("interval '5 minutes'"))
    )
    assert await _asked(session) == set()
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(status=RunStatus.RUNNING, finished_at=None)
    )
    asked = await _asked(session)
    assert {job.job_id, jobs["private in shared run"].job_id} <= asked


async def test_an_update_that_changes_a_key_asks_for_the_runs_it_left_and_joined(
    session, users
) -> None:
    """Renaming a reward asks its run, moving it asks the run it left and the run it
    joined, and an update matching no row asks nothing and does not fail."""
    jobs, _benchmark, _successor = await _parity_corpus(session)
    left, joined = jobs["visitor graded"], jobs["accepted, not listed"]
    mine, theirs = [
        await session.scalar(
            sa.select(Trial.trial_id).where(Trial.job_id == job.job_id)
        )
        for job in (left, joined)
    ]
    await session.flush()
    await _asked(session)

    rename = sa.update(TrialReward).where(TrialReward.trial_id == mine)
    await session.execute(rename.values(dimension="renamed"))
    assert await _asked(session) == {left.job_id}
    await session.execute(rename.values(trial_id=theirs))
    assert await _asked(session) >= {left.job_id, joined.job_id}
    await session.execute(sa.update(TrialReward).where(sa.false()).values(value=0.5))
    assert await _asked(session) == set()


async def test_a_task_write_asks_for_a_run_that_names_the_task_only_through_its_trial(
    session, users
) -> None:
    """An imported run has no submission task but its trial names one: a write to that
    task, or to the trial's task, asks for the run that reads it through the trial."""
    benchmark, tasks = await _benchmark(session, 2)
    group = await _group(session, benchmark, tasks)
    imported, trial = await _graded_trial(session, group, tasks[0], member=False)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == imported.job_id)
        .values(task_id=None)
    )
    await session.flush()
    before, _keys, _parts = (await stored.calculate_runs(session, [imported.job_id]))[
        imported.job_id
    ]
    await _asked(session)

    await session.execute(
        sa.update(Task)
        .where(Task.task_id == tasks[0].task_id)
        .values(visibility=TaskVisibility.PRIVATE)
    )

    assert imported.job_id in await _asked(session)
    after, _keys, _parts = (await stored.calculate_runs(session, [imported.job_id]))[
        imported.job_id
    ]
    # The trial's reward leaves the part every viewer reads once its task is private.
    assert str(trial.trial_id) in before["row"]["trial_rewards"]
    assert str(trial.trial_id) not in after["row"]["trial_rewards"]
    await session.execute(
        sa.update(Trial)
        .where(Trial.trial_id == trial.trial_id)
        .values(task_id=tasks[1].task_id)
    )
    assert imported.job_id in await _asked(session)


async def test_reordering_a_benchmark_asks_nothing_and_repointing_asks_both_tasks(
    session, users
) -> None:
    """A reorder moves only positions, so no run's row changes and none is asked for;
    repointing a member to a newer version asks for the runs of the old and the new."""
    benchmark, tasks = await _benchmark(session, 3)
    _other, (newer,) = await _benchmark(session, 1)
    group = await _group(session, benchmark, [*tasks, newer])
    runs = {
        task.task_id: (await _graded_trial(session, group, task))[0].job_id
        for task in [*tasks, newer]
    }
    await session.flush()
    await _asked(session)

    await _rewrite_members(
        session, benchmark.benchmark_id, [task.task_id for task in reversed(tasks)]
    )
    assert await _asked(session) == set()

    await session.execute(
        sa.update(CustomBenchmarkTask)
        .where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
            CustomBenchmarkTask.task_id == tasks[0].task_id,
        )
        .values(task_id=newer.task_id, task_digest=newer.digest)
    )
    assert await _asked(session) >= {runs[tasks[0].task_id], runs[newer.task_id]}


async def _rarer_sources(session, jobs: dict[str, JobSubmission]) -> None:
    """Rows `_corpus` never writes, each as production writes it: an env selector, a
    gateway route and a dataset's pipeline (its draft-slot group has the revision)."""
    launched = jobs["launched"]
    session.add_all(
        [
            JobEnv(job_id=launched.job_id, name="REWARDKIT_JUDGE", value="claude-code"),
            JobGatewayRoute(
                job_id=launched.job_id,
                gateway_id="https://gateway.example",
                key_alias=f"ge-job-{launched.job_id}",
                model="model-a",
                secret_ref=f"secret://gateway/{launched.job_id}",
            ),
        ]
    )
    definition = DatasetPipelineDefinition(
        definition_id=uuid4(),
        catalog_dataset_id="example",
        dataset_root="bundle",
        tasks_path="bundle/tasks",
        manifest_path="bundle/tasks/dataset.toml",
        task_index_path="bundle/task-index.json",
        source_id="example/source",
        source_revision="r1",
        family="example",
        readiness="runnable",
        task_count=1,
        adapter_name="catalog-adoption",
        adapter_version="1",
        mapping_digest="sha256:" + "a" * 64,
        catalog_digest="sha256:" + "b" * 64,
        blocked_reasons=[],
    )
    session.add(definition)
    await session.flush()
    # A pipeline run names its publication only once it publishes, by update.
    run = DatasetPipelineRun(
        run_id=uuid4(),
        definition_id=definition.definition_id,
        requested_by=OWNER,
        conversion_identity="sha256:" + "c" * 64,
    )
    session.add(run)
    await session.flush()
    dataset = await session.scalar(
        sa.select(CanonicalDatasetTask.dataset_id)
        .join(JobSubmission, JobSubmission.task_id == CanonicalDatasetTask.task_id)
        .limit(1)
    )
    members = set(
        await session.scalars(
            sa.select(JobSubmission.job_id)
            .join(
                CanonicalDatasetTask,
                CanonicalDatasetTask.task_id == JobSubmission.task_id,
            )
            .where(CanonicalDatasetTask.dataset_id == dataset)
        )
    )
    assert members
    await _asked(session)
    run.publication_dataset_id = dataset
    await session.flush()
    assert await _asked(session) >= members, "a publication asks for its members' runs"


async def test_a_rebuild_leaves_rows_the_session_already_holds_whole(
    session, users
) -> None:
    """A run, its task and its dataset loaded whole before a rebuild still read every
    column after it: the projection must not narrow objects another caller holds."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    job, _trial = await _graded_trial(session, group, tasks[0], member=True)
    await session.flush()
    session.expunge_all()
    held = await session.get(JobSubmission, job.job_id)
    task = await session.get(Task, tasks[0].task_id)
    assert held is not None and task is not None
    await visitor_run_rows(session, [job.job_id])
    # Columns the projection never loads.
    assert held.sandbox_region == held.sandbox_region
    assert task.created_at is not None


async def test_each_stored_search_text_is_its_search_fields_on_separate_lines(
    session, users
) -> None:
    """The joined text the trigram index narrows by is the stored fields, one per line,
    and the lowered text `text_search` matches live."""
    await _parity_corpus(session)
    await _stored(session)
    live = dict(
        (
            await session.execute(
                sa.select(
                    JobSubmission.job_id,
                    sa.func.lower(sa.func.concat_ws("\n", *search_fields())),
                ).outerjoin(Task, Task.task_id == JobSubmission.task_id)
            )
        ).all()
    )
    rows = (
        await session.execute(
            sa.select(
                RunListRow.job_id, RunListRow.search_text, RunListRow.search_fields
            )
        )
    ).all()
    assert rows
    for job_id, text, fields in rows:
        assert text == "\n".join(fields) == live[job_id]


def test_the_facts_statement_builds_each_search_field_once() -> None:
    """The agent and model name arrays, the costly fields, appear once each in the facts
    statement: the joined text is made from the stored fields, not computed again."""
    sql = str(stored._facts([uuid4()]).compile(dialect=postgresql.dialect()))
    assert sql.count("jsonb_path_query_array") == 2


async def test_the_stored_match_names_the_runs_text_search_names(
    session, users
) -> None:
    """For each `q`, the stored match names the stored runs the live per-field match
    names; a `q` spanning two fields, which the joined text holds, matches neither."""
    jobs, _benchmark, _successor = await _parity_corpus(session)
    rows, _parts = await _stored(session)
    task = await session.get(Task, jobs["launched"].task_id)
    assert task is not None
    across = f"{task.org}\n{task.name}"
    queries = [task.org, task.name[1:], task.title.upper(), across, "%", "no-such-run"]
    queries.append(str(jobs["launched"].job_id)[:13])
    live_runs = sa.select(JobSubmission.job_id).outerjoin(
        Task, Task.task_id == JobSubmission.task_id
    )
    for q in queries:
        live = set(await session.scalars(live_runs.where(text_search(q))))
        found = set(
            await session.scalars(
                sa.select(RunListRow.job_id).where(stored.stored_text_search(q))
            )
        )
        assert found == live & set(rows), q
    assert not set(await session.scalars(live_runs.where(text_search(across))))


async def test_the_joined_text_never_narrows_the_per_field_match(
    session, users
) -> None:
    """A `q` ending in one backslash escapes the closing `%`, so a field ending in `%`
    matches it; the joined text, where no field ends, must pass it too."""
    jobs, _benchmark, _successor = await _parity_corpus(session)
    task = await session.get(Task, jobs["launched"].task_id)
    assert task is not None
    task.title = "Ends in %"
    await session.flush()
    rows, _parts = await _stored(session)
    live_runs = sa.select(JobSubmission.job_id).outerjoin(
        Task, Task.task_id == JobSubmission.task_id
    )
    for q in ("\\", "in \\"):
        live = set(await session.scalars(live_runs.where(text_search(q))))
        found = set(
            await session.scalars(
                sa.select(RunListRow.job_id).where(stored.stored_text_search(q))
            )
        )
        assert jobs["launched"].job_id in live, q
        assert found == live & set(rows), q


async def test_run_list_ask_functions_disable_jit(session):
    """Every run_list_ask_* function carries jit=off; a later CREATE OR REPLACE
    drops the setting, so it must restate it or this test fails at head."""
    rows = (
        await session.execute(
            sa.text(
                """
                SELECT p.proname, p.proconfig
                FROM pg_proc p
                WHERE p.proname ~ '^run_list_ask_'
                  AND p.pronamespace = 'public'::regnamespace
                ORDER BY p.proname
                """
            )
        )
    ).all()
    assert {name for name, _ in rows} == {
        f"run_list_ask_{table}" for table, _, _ in stored.ASK_TABLES
    }
    for name, config in rows:
        assert config is not None, name
        assert "jit=off" in config, (
            f"{name} lost jit=off; restate SET jit = off in CREATE OR REPLACE"
        )
