"""`POST /tasks/{id}/delete`: an owner deletes a task version and its runs.

Rows follow what a repository import and a benchmark launch write: a private task
version, its custom benchmark membership and import row (repo_imports.py), a run
group pinning it (`run_group_tasks`), and a harbor job with a scored trial.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.base import Base
from ge_api.db.tables import (
    AccessGrant,
    Analysis,
    CustomBenchmark,
    CustomBenchmarkTask,
    Job,
    JobSubmission,
    Listing,
    ListingSampleTask,
    McpIntake,
    RunGroup,
    RunGroupTask,
    Submission,
    Task,
    Trial,
    TrialReward,
    ValidityGateRun,
)
from ge_api.db.tables.repo_sources import RepoImport, RepoImportTask, RepoSource
from ge_api.db.tables.run_groups import (
    RunGroupAttemptExecution,
    RunGroupAttemptRetryRequest,
    RunGroupAttemptSlot,
    RunGroupOperatorRetryRequest,
    RunGroupSampleOrdinal,
    RunGroupTarget,
)
from ge_api.services import owned_run_deletion, task_deletion
from ge_api.services.gate import GATE_KIND
from ge_api.services.task_deletion import (
    CASCADE_OWNERS,
    CHILDREN_OF_OWNERS,
    CLEARED,
    HELD_BY_OTHERS,
    OWNERS_OWN,
    _blocking_columns,
)
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus
from ge_core.retry_policy import SystemErrorKind

OWNER = "dev-contributor"
STRANGER = "dev-reviewer"


def _digest(seed: str) -> str:
    """A well-formed sha256 digest derived from `seed`."""
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _no_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run deletion's bucket and local steps succeed without real storage."""

    async def freed(*_args) -> int:
        """Nothing to free in a test."""
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", freed)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", freed)


async def _imported_task(session, *, visibility=TaskVisibility.PRIVATE) -> Task:
    """A private version a repository import wrote, in a benchmark and a run group."""
    task = Task(
        org="code-review-team",
        name=f"ge-d{uuid4().hex[:4]}",
        version=2,
        digest=_digest(f"task-{uuid4()}"),
        archive_digest=_digest(f"archive-{uuid4()}"),
        contributor_id=OWNER,
        title="Team review",
    )
    task.visibility = visibility
    benchmark = CustomBenchmark(
        owner_id=OWNER,
        name=f"repo-{uuid4().hex[:6]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    source = RepoSource(
        owner_id=OWNER,
        installation_id=1,
        github_repo_id=uuid4().int % 2**62,
        github_user_id=3,
        full_name="davidbzyk/general-environments",
        default_branch="main",
        manifest_path="packages/plugins/code-review/se.toml",
    )
    session.add_all([task, benchmark, source])
    await session.flush()
    imported = RepoImport(source_id=source.source_id, commit_sha="a" * 40)
    session.add(imported)
    await session.flush()
    group = RunGroup(
        custom_benchmark_id=benchmark.benchmark_id,
        dataset_manifest_digest=_digest("manifest"),
        submitted_by=OWNER,
        idempotency_key=uuid4().hex,
        request_digest=_digest(f"request-{uuid4()}"),
        task_set_digest=_digest("set"),
        n_attempts=1,
        selected_task_count=1,
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=Decimal(0),
        planned_trial_count=1,
        environment="gcpbatch",
    )
    session.add(group)
    await session.flush()
    session.add_all(
        [
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=0,
                task_id=task.task_id,
                task_digest=task.digest,
            ),
            RepoImportTask(
                import_id=imported.import_id,
                path="packages/plugins/code-review/evals/team-tasks/ge-d02",
                tree_sha="b" * 40,
                state="done",
                task_id=task.task_id,
            ),
            RunGroupTask(
                group_id=group.group_id,
                ordinal=0,
                task_id=task.task_id,
                task_digest=task.digest,
                archive_digest=task.archive_digest,
            ),
        ]
    )
    await session.flush()
    return task


async def _run(
    session, task: Task, *, status=RunStatus.SUCCEEDED, job_id: UUID | None = None
) -> JobSubmission:
    """A harbor job on `task` with one scored trial, as a finished run leaves it;
    `job_id` pins the id where a test depends on the order ids sort in."""
    job = JobSubmission(
        job_id=job_id or uuid4(),
        submitted_by=OWNER,
        kind="harbor_run",
        status=status,
        environment="gcpbatch",
        task_id=task.task_id,
        harbor_job_config={},
    )
    session.add(job)
    await session.flush()
    session.add(Job(job_id=job.job_id, harbor_payload={}))
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name="ge-d02__1",
        task_id=task.task_id,
        task_name=f"{task.org}/{task.name}",
        task_digest=task.digest,
        agent_name="claude-code",
        submitted_by=OWNER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id, dimension="reward", value=0.5, status="scored"
        )
    )
    await session.commit()
    return job


async def _references(session, row: dict) -> dict[str, int]:
    """Every row any foreign key still points at the task `row` with, by column."""
    tasks = Base.metadata.tables["tasks"]
    found = {}
    for table in Base.metadata.tables.values():
        for fk in table.foreign_keys:
            if fk.column.table is not tasks or row[fk.column.name] is None:
                continue
            value = row[fk.column.name]
            count = await session.scalar(
                sa.select(sa.func.count()).select_from(table).where(fk.parent == value)
            )
            if count:
                found[f"{table.name}.{fk.parent.name}"] = count
    return found














def test_what_refuses_a_delete_is_read_from_the_schema() -> None:
    """A reference that would block the delete or take someone else's rows refuses;
    what the delete clears itself, and what the database nulls, does not."""
    blocking = {table.name for table, _column, _target in _blocking_columns()}

    assert {"listings", "access_grants", "submissions", "prompt_workspace_drafts"} <= (
        blocking
    )
    assert not blocking & {
        "custom_benchmark_tasks",
        "run_group_tasks",
        "repo_import_tasks",
        "job_submissions",
        "trials",
        "tasks",
    }










async def _held(session, task: Task, table: str) -> None:
    """One row of `table` referencing `task`, as the marketplace writes it."""
    if table == "submissions":
        session.add(Submission(contributor_id=STRANGER, task_id=task.task_id))
    else:
        listing = Listing(
            task_id=task.task_id,
            contributor_id=OWNER,
            title="Team review",
            price_usd_cents=100,
            license="non_exclusive",
        )
        session.add(listing)
        await session.flush()
        if table == "listing_sample_tasks":
            session.add(
                ListingSampleTask(listing_id=listing.listing_id, task_id=task.task_id)
            )
        elif table == "access_grants":
            # A sample grant names the listing it came from (its check constraint).
            session.add(
                AccessGrant(
                    task_id=task.task_id,
                    lab_id=STRANGER,
                    source="sample",
                    listing_id=listing.listing_id,
                )
            )
    await session.flush()












#: Column names that say whose row it is; a cascading table carrying one is classified.
_PERSON_COLUMNS = {
    "submitted_by",
    "owner_id",
    "user_id",
    "contributor_id",
    "lab_id",
    "reviewer_id",
    "trusted_by",
    "granted_by",
    "created_by",
}


def test_every_cascading_table_naming_a_person_is_classified() -> None:
    """Security review (PR task-delete): any table a delete reaches by cascade, at any
    depth, that names a person fails here until one of the classified sets has it."""
    tables = Base.metadata.tables
    reached: set[str] = set()
    frontier = ["tasks", "run_groups", *(model.__tablename__ for model in CLEARED)]
    while frontier:
        parent = frontier.pop()
        for table in tables.values():
            cascades = any(
                fk.column.table.name == parent
                and (fk.ondelete or "").upper() == "CASCADE"
                for fk in table.foreign_keys
            )
            if cascades and table.name not in reached | {parent}:
                reached.add(table.name)
                # A held table refuses the delete, so nothing below it cascades.
                if table.name not in HELD_BY_OTHERS:
                    frontier.append(table.name)
    naming = {name for name in reached if _PERSON_COLUMNS & set(tables[name].c.keys())}

    classified = set(CASCADE_OWNERS) | OWNERS_OWN | HELD_BY_OTHERS | CHILDREN_OF_OWNERS
    assert naming - classified == set()










#: Job ids where a regrade's source sorts first, so only child-first ordering frees it.
SOURCE_FIRST = UUID(int=1)
REGRADE_LAST = UUID(int=2**128 - 1)














async def _retry_request(session, task: Task, table: str) -> None:
    """Another person's retry request on the version's sole-member group, as the
    operator retry and the per-slot retry write them."""
    group_id = await session.scalar(
        sa.select(RunGroupTask.group_id).where(RunGroupTask.task_id == task.task_id)
    )
    if table == "run_group_operator_retry_requests":
        session.add(
            RunGroupOperatorRetryRequest(
                group_id=group_id,
                submitted_by=STRANGER,
                idempotency_key=uuid4().hex,
                request_digest=_digest("operator-retry"),
                max_replacements=1,
                affected_count=0,
                created_count=0,
                skipped_count=0,
            )
        )
        await session.commit()
        return
    source, replacement = await _run(session, task), await _run(session, task)
    session.add_all(
        [
            RunGroupTarget(group_id=group_id, ordinal=0, harness="claude-code"),
            RunGroupSampleOrdinal(group_id=group_id, sample_ordinal=0, n_attempts=1),
        ]
    )
    await session.flush()
    slot = RunGroupAttemptSlot(
        group_id=group_id, task_id=task.task_id, target_ordinal=0, sample_ordinal=0
    )
    session.add(slot)
    await session.flush()
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot.slot_id,
            attempt_number=0,
            group_id=group_id,
            task_id=task.task_id,
            job_id=source.job_id,
        )
    )
    await session.flush()
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot.slot_id,
            attempt_number=1,
            group_id=group_id,
            task_id=task.task_id,
            job_id=replacement.job_id,
            predecessor_attempt_number=0,
            predecessor_job_id=source.job_id,
        )
    )
    await session.flush()
    session.add(
        RunGroupAttemptRetryRequest(
            slot_id=slot.slot_id,
            group_id=group_id,
            task_id=task.task_id,
            submitted_by=STRANGER,
            idempotency_key=uuid4().hex,
            request_digest=_digest("attempt-retry"),
            source_attempt_number=0,
            source_job_id=source.job_id,
            reason_code=SystemErrorKind.RATE_LIMIT,
            next_attempt_at=datetime.now(UTC),
            max_retries=1,
            replacement_attempt_number=1,
            replacement_job_id=replacement.job_id,
        )
    )
    await session.commit()










