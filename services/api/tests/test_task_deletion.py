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


async def test_version_removal_rechecks_only_scopes_that_held_it(monkeypatch):
    """A surviving pin is reset only in a scope that held the deleted version."""
    from unittest.mock import AsyncMock, Mock

    from ge_api.services import task_deletion

    benchmark_id = uuid4()
    session = AsyncMock()
    scopes = Mock(
        all=Mock(return_value=[(benchmark_id, "owner-1", False, "local", False)])
    )
    empty = Mock(all=Mock(return_value=[]))

    def answer(statement, *_a, **_k):
        """The scope read selects the benchmark first; the run read selects org."""
        first = (
            next(iter(statement.selected_columns), None)
            if isinstance(statement, sa.Select)
            else None
        )
        return (
            scopes if getattr(first, "name", None) == "custom_benchmark_id" else empty
        )

    session.execute = AsyncMock(side_effect=answer)
    session.scalars.return_value = []
    monkeypatch.setattr(task_deletion, "_shrink_run_groups", AsyncMock())
    monkeypatch.setattr(task_deletion, "undo_return", AsyncMock())
    task = Task(task_id=uuid4(), org="acme", name="report", version=2)
    await task_deletion.remove_version(session, task, [])
    (reset,) = [
        call.args[0]
        for call in session.execute.await_args_list
        if isinstance(call.args[0], sa.Update)
        and getattr(call.args[0].table, "name", None) == "run_group_tasks"
    ]
    compiled = " ".join(str(reset.compile()).split())
    assert benchmark_id in reset.compile().params.values()
    assert "NOT (run_groups.owner_only IS true" in compiled
    assert "submitted_by" not in compiled


async def test_version_removal_rechecks_the_shared_scope_a_private_group_joins(
    monkeypatch,
):
    """A private captured scope also resets the benchmark's shared groups."""
    from unittest.mock import AsyncMock, Mock

    from ge_api.services import task_deletion

    benchmark_id = uuid4()
    session = AsyncMock()
    scopes = Mock(
        all=Mock(return_value=[(benchmark_id, "owner-1", True, "local", True)])
    )
    empty = Mock(all=Mock(return_value=[]))

    def answer(statement, *_a, **_k):
        """The scope read selects the benchmark first; the run read selects org."""
        first = (
            next(iter(statement.selected_columns), None)
            if isinstance(statement, sa.Select)
            else None
        )
        return (
            scopes if getattr(first, "name", None) == "custom_benchmark_id" else empty
        )

    session.execute = AsyncMock(side_effect=answer)
    session.scalars.return_value = []
    monkeypatch.setattr(task_deletion, "_shrink_run_groups", AsyncMock())
    monkeypatch.setattr(task_deletion, "undo_return", AsyncMock())
    task = Task(task_id=uuid4(), org="acme", name="report", version=2)
    await task_deletion.remove_version(session, task, [])
    (reset,) = [
        call.args[0]
        for call in session.execute.await_args_list
        if isinstance(call.args[0], sa.Update)
        and getattr(call.args[0].table, "name", None) == "run_group_tasks"
    ]
    compiled = " ".join(str(reset.compile()).split())
    assert "submitted_by = :submitted_by_1" in compiled
    assert "NOT (run_groups.owner_only IS true" in compiled


async def test_version_removal_leaves_the_shared_scope_when_the_group_stays_private(
    monkeypatch,
):
    """A group that stays private after the deletion resets no shared group."""
    from unittest.mock import AsyncMock, Mock

    from ge_api.services import task_deletion

    benchmark_id = uuid4()
    session = AsyncMock()
    scopes = Mock(
        all=Mock(return_value=[(benchmark_id, "owner-1", True, "local", False)])
    )
    empty = Mock(all=Mock(return_value=[]))

    def answer(statement, *_a, **_k):
        """The scope read selects the benchmark first; the run read selects org."""
        first = (
            next(iter(statement.selected_columns), None)
            if isinstance(statement, sa.Select)
            else None
        )
        return (
            scopes if getattr(first, "name", None) == "custom_benchmark_id" else empty
        )

    session.execute = AsyncMock(side_effect=answer)
    session.scalars.return_value = []
    monkeypatch.setattr(task_deletion, "_shrink_run_groups", AsyncMock())
    monkeypatch.setattr(task_deletion, "undo_return", AsyncMock())
    task = Task(task_id=uuid4(), org="acme", name="report", version=2)
    await task_deletion.remove_version(session, task, [])
    (reset,) = [
        call.args[0]
        for call in session.execute.await_args_list
        if isinstance(call.args[0], sa.Update)
        and getattr(call.args[0].table, "name", None) == "run_group_tasks"
    ]
    compiled = " ".join(str(reset.compile()).split())
    assert "NOT (run_groups.owner_only IS true" not in compiled


async def test_version_removal_skips_the_reset_when_no_scope_held_it(monkeypatch):
    """No captured pin of the deleted version means no surviving pin is reset."""
    from unittest.mock import AsyncMock, Mock

    from ge_api.services import task_deletion

    session = AsyncMock()
    session.scalars.return_value = []
    session.execute.return_value = Mock(all=Mock(return_value=[]))
    monkeypatch.setattr(task_deletion, "_shrink_run_groups", AsyncMock())
    monkeypatch.setattr(task_deletion, "undo_return", AsyncMock())
    task = Task(task_id=uuid4(), org="acme", name="report", version=2)
    await task_deletion.remove_version(session, task, [])
    assert [
        call.args[0]
        for call in session.execute.await_args_list
        if isinstance(call.args[0], sa.Update)
        and getattr(call.args[0].table, "name", None) == "run_group_tasks"
    ] == []


async def test_version_removal_invalidates_outstanding_review_claims(monkeypatch):
    """Rearming surviving versions invalidates claims even for an already-null stamp."""
    from unittest.mock import AsyncMock, Mock

    from ge_api.services import task_deletion

    session = AsyncMock()
    empty = Mock(all=Mock(return_value=[]))
    held_scope = Mock(
        all=Mock(return_value=[(uuid4(), "owner-1", False, "local", False)])
    )
    answers = iter([empty, held_scope])
    session.execute = AsyncMock(side_effect=lambda *_a, **_k: next(answers, empty))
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


async def _removal(monkeypatch, unhidden: set[tuple[str, str]]) -> list[object]:
    """Remove one version whose runs hid the tasks *unhidden*: the run query, pin
    delete, marks, recounts and campaign follow, in the order they ran."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.services import (
        canonical_task_counts,
        publication_ranking,
        task_deletion,
    )

    seen: list[object] = []

    async def execute(statement):
        """Record the run query, which finds *unhidden*, and the pin delete."""
        sql = str(statement)
        if sql.startswith("DELETE FROM run_group_tasks"):
            seen.append("pin deleted")
        if sql.startswith("SELECT DISTINCT tasks.org"):
            seen.append("runs read")
            return SimpleNamespace(all=lambda: sorted(unhidden))
        if "review_snapshot IS NOT NULL" in sql:
            return SimpleNamespace(all=lambda: [])
        return AsyncMock()

    async def project(_session, mark, _owners, *, recounts):
        """Run the removal's marks between its projection, which locks for *recounts*
        too, and its campaign follow."""
        seen.append(("projected", set(recounts)))
        await mark()
        seen.append("campaigns followed")

    def recount(name):
        """A recount that records its *name* and families."""

        async def run(_session, *, families):
            """Record the families recounted."""
            seen.append((name, set(families)))

        return run

    async def mark_boards(*_args, **_named):
        """Record the owner lock and mark of one benchmark."""
        seen.append("board marked")

    session = AsyncMock()
    session.scalars.return_value = [SimpleNamespace(benchmark_id=uuid4())]
    session.execute = execute
    for module, name, fake in (
        (task_deletion, "_shrink_run_groups", AsyncMock()),
        (task_deletion, "undo_return", AsyncMock()),
        (task_deletion, "project_then_mark", project),
        (task_deletion, "mark_member_boards", mark_boards),
        (canonical_task_counts, "refresh_canonical_task_counts", recount("tasks")),
        (publication_ranking, "refresh_publication_run_counts", recount("published")),
    ):
        monkeypatch.setattr(module, name, fake)
    await task_deletion.remove_version(
        session, Task(task_id=uuid4(), org="acme", name="a", version=1)
    )
    return seen


async def test_a_removal_recounts_the_tasks_of_the_runs_it_unhides(monkeypatch) -> None:
    """The runs are read before the version leaves them, and their other tasks recount
    once, after the owner locks and before any campaign, as in a score commit."""
    beside = {("acme", "b"), ("acme", "c")}
    assert await _removal(monkeypatch, beside) == [
        "runs read",
        "pin deleted",
        ("projected", beside),
        "board marked",
        ("published", beside),
        ("tasks", beside),
        "campaigns followed",
    ]


async def test_a_removal_that_unhides_no_run_recounts_no_other_task(
    monkeypatch,
) -> None:
    """A version no one was kept from seeing changes no count of the tasks beside it."""
    assert await _removal(monkeypatch, set()) == [
        "runs read",
        "pin deleted",
        ("projected", set()),
        "board marked",
        "campaigns followed",
    ]


async def test_only_an_unapproved_version_hides_the_tasks_beside_it() -> None:
    """The query pairs each pinned task with an unapproved version among those removed,
    and leaves out those versions and any run another unapproved one still hides."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from sqlalchemy.dialects import postgresql

    from ge_api.services import task_deletion

    gone = uuid4()
    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(all=lambda: [("acme", "b")])

    assert await task_deletion._hidden_beside(session, [gone]) == {("acme", "b")}

    sql = str(
        session.execute.await_args.args[0].compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "pinned.group_id = run_group_tasks.group_id" in sql
    assert "version.task_id = pinned.task_id" in sql
    assert "version.generated_origin = 'unapproved'" in sql
    assert f"version.task_id IN ('{gone}')" in sql
    assert f"(tasks.task_id NOT IN ('{gone}'))" in sql
    still = sql[sql.index("NOT (EXISTS") :]
    assert "kept.group_id = pinned.group_id" in still
    assert f"(kept.task_id NOT IN ('{gone}'))" in still
    assert "hiding.generated_origin = 'unapproved'" in still
