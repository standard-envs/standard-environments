"""`POST /tasks/{id}/delete`: an owner deletes a task version and its runs.

Rows follow what a repository import and a benchmark launch write: a private task
version, its custom benchmark membership and import row (repo_imports.py), a run
group pinning it (`run_group_tasks`), and a harbor job with a scored trial.
"""

from __future__ import annotations

import hashlib
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.base import Base
from ge_api.db.tables import (
    AccessGrant,
    Job,
    JobSubmission,
    Listing,
    ListingSampleTask,
    Submission,
    Task,
    Trial,
    TrialReward,
)
from ge_api.services import owned_run_deletion
from ge_api.services.task_deletion import (
    CASCADE_OWNERS,
    CHILDREN_OF_OWNERS,
    CLEARED,
    HELD_BY_OTHERS,
    OWNERS_OWN,
    _blocking_columns,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import RunStatus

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


async def test_version_removal_invalidates_outstanding_review_claims(monkeypatch):
    """Rearming surviving versions invalidates claims even for an already-null stamp."""
    from unittest.mock import AsyncMock

    from ge_api.services import task_deletion

    session = AsyncMock()
    session.scalars.return_value = []
    monkeypatch.setattr(task_deletion, "_shrink_run_groups", AsyncMock())
    monkeypatch.setattr(task_deletion, "undo_return", AsyncMock())
    task = Task(task_id=uuid4(), org="acme", name="report", version=1)
    await task_deletion.remove_version(session, task, [])
    (reset,) = [
        call.args[0]
        for call in session.execute.await_args_list
        if isinstance(call.args[0], sa.Update)
        and getattr(call.args[0].table, "name", None) == "run_group_tasks"
    ]
    values = reset.compile().params
    assert values["review_prepared_at"] is None
    assert values["review_claim_token"] is None
