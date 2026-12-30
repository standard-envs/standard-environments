"""`POST /tasks/{id}/delete`: an owner deletes a task version and its runs.

Rows follow what a repository import and a benchmark launch write: a private task
version, its custom benchmark membership and import row (repo_imports.py), a run
group pinning it (`run_group_tasks`), and a harbor job with a scored trial.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import AsyncMock, Mock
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
from ge_api.services import task_deletion as deletion
from ge_api.services.task_deletion import (
    ACCOUNT_CASCADES,
    CASCADE_OWNERS,
    CHILDREN_OF_OWNERS,
    CLEARED,
    HELD_BY_OTHERS,
    OWNERS_OWN,
    _blocking_columns,
)
from ge_core.models.market import CredentialSource
from ge_core.models.task import TaskVisibility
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


def _mapping(task: Task) -> Mock:
    """The fresh row holds the values referenced by the schema's foreign keys."""
    result = Mock()
    result.mappings.return_value.one_or_none.return_value = {
        "task_id": task.task_id,
        "digest": task.digest,
        "source_draft_revision_id": None,
    }
    return result


async def test_blockers_batch_preserves_distinct_counts_and_analysis_reasons(
    monkeypatch,
):
    """A composite reference can repeat a count or give different counts per column."""
    task = Task(task_id=uuid4(), digest=_digest("sample"))
    columns = [
        ref
        for name in ("task_drafts", "gate_history")
        for ref in _blocking_columns()
        if ref[0].name == name
    ]
    monkeypatch.setattr(deletion, "_blocking_columns", lambda: columns)
    session = AsyncMock()
    session.scalar.return_value = 0
    counts = Mock()
    counts.one.return_value = (1, 2, 3, 3, 3, 3, 4, 5, True)
    session.execute.side_effect = [_mapping(task), counts]

    assert await deletion._blockers(session, task) == [
        "gate_history (3)",
        "saved analyses; delete them first",
        "saved analysis comparisons (4)",
        "saved analysis follow-ups (5)",
        "task_drafts (1)",
        "task_drafts (2)",
    ]
    session.scalar.assert_not_awaited()
    mapping, batch = session.execute.await_args_list
    assert mapping.args[0].whereclause.compare(
        Base.metadata.tables["tasks"].c.task_id == task.task_id
    )
    *references, comparisons, followups, sources = batch.args[0].selected_columns
    applicable = [ref for ref in columns if ref[2] != "source_draft_revision_id"]
    for query, (_, column, target) in zip(references, applicable, strict=True):
        assert query.element.whereclause.compare(column == getattr(task, target))
    assert "baseline_analysis_id IN" in str(comparisons)
    assert "analysis_sources.source_analysis_id IN" in str(comparisons)
    assert "previous_analysis_id IN" in str(followups)
    assert "NOT IN" in str(followups)
    assert "EXISTS" in str(sources)


async def test_disappearing_task_stops_before_counting():
    """A missing fresh row means the version went away during admission."""
    task = Task(task_id=uuid4())
    session = AsyncMock()
    result = Mock()
    result.mappings.return_value.one_or_none.return_value = None
    session.execute.return_value = result
    with pytest.raises(deletion.TaskDeletionNotFound, match=str(task.task_id)):
        await deletion._blockers(session, task)
    session.execute.assert_awaited_once()
    session.scalar.assert_not_awaited()


@pytest.mark.parametrize("admin", [True, False])
async def test_ownership_batch_preserves_refusals_and_judge_exemptions(admin):
    """Count foreign holdings in order and check the owner's publication separately."""
    session = AsyncMock()
    session.scalar.return_value = 1
    result = Mock()
    result.one.return_value = (2, 3, 0, 0, 0, 4, 0, 5, 0)
    session.execute.return_value = result
    task_id = uuid4()
    expected = [
        "2 of other people's runs",
        "3 of other people's trials",
        "4 of other people's mcp_intake",
        "5 of other people's analyses",
    ]
    if not admin:
        expected.append("1 published benchmark")
    assert await deletion._others(session, task_id, OWNER, is_admin=admin) == expected
    session.execute.assert_awaited_once()
    assert session.scalar.await_count == (0 if admin else 1)
    checks = list(session.execute.await_args.args[0].selected_columns)
    assert len(checks) == 5 + len(CASCADE_OWNERS)
    for check in checks:
        assert "IS DISTINCT FROM" in str(check)
    runs, trials = [
        str(check.compile(compile_kwargs={"literal_binds": True}))
        for check in checks[:2]
    ]
    assert "NOT (job_submissions.grading_purpose" in runs
    assert "NOT (EXISTS" in trials
    assert "job_submissions.job_id = trials.job_id" in trials
    for sql in (runs, trials):
        assert "grading_purpose = 'additional'" in sql
        assert "trial_id = job_submissions.retry_of_trial_id" in sql
        assert f"submitted_by IN ('{OWNER}')" in sql


async def test_confirm_rechecks_blockers_after_locking(monkeypatch):
    """A submission arriving before the locks must keep the version."""
    task = Task(
        task_id=uuid4(),
        org="acme",
        name="task",
        version=1,
        contributor_id=OWNER,
        visibility=TaskVisibility.PRIVATE,
        digest=_digest("task"),
    )
    session = AsyncMock()
    session.get.return_value = task
    session.scalars.return_value = []
    session.scalar.return_value = 0
    refs = [ref for ref in _blocking_columns() if ref[0].name == "submissions"]
    monkeypatch.setattr(deletion, "_blocking_columns", lambda: refs)
    blockers, holdings = _mapping(task), Mock()
    blockers.one.return_value = (0, 0, 0, False)
    holdings.one.return_value = (0,) * (5 + len(CASCADE_OWNERS))
    session.execute.side_effect = [_mapping(task), blockers, holdings] * 2

    async def lock(*args):
        """The other transaction committed its submission before the lock."""
        blockers.one.return_value = (1, 0, 0, False)

    monkeypatch.setattr(deletion, "lock_versions", lock)
    remove = AsyncMock()
    monkeypatch.setattr(deletion, "remove_version", remove)
    with pytest.raises(
        deletion.TaskDeletionRefused, match=r"still used by submissions \(1\)"
    ):
        await deletion.delete_task(
            session,
            OWNER,
            task.task_id,
            None,
            live_relay_store=AsyncMock(),
            data_root=Path("."),
            is_admin=True,
        )
    remove.assert_not_awaited()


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
    assert set(tables) >= ACCOUNT_CASCADES
    assert ACCOUNT_CASCADES.isdisjoint(reached)


async def _review_resets(monkeypatch, before, after):
    """Return scope and family triples selected for reset across the real deletion."""
    from unittest.mock import AsyncMock, Mock

    from ge_api.services import task_deletion

    session = AsyncMock()
    session.scalars.return_value = []
    task = Task(task_id=uuid4(), org="acme", name="report", version=2)
    cleared = []
    reads = []
    resets = []
    shrink = AsyncMock()

    async def execute(statement):
        """Serve one snapshot before shrink and surviving pins after the cascades."""
        if isinstance(statement, sa.Delete):
            cleared.append(getattr(statement.table, "name", None))
        elif (
            isinstance(statement, sa.Update)
            and getattr(statement.table, "name", None) == "run_group_tasks"
        ):
            assert cleared == [model.__tablename__ for model in CLEARED]
            resets.append(statement)
        elif isinstance(statement, sa.Select) and "review_snapshot" in str(statement):
            reads.append(statement)
            if not shrink.await_count:
                assert "review_snapshot" not in str(statement.whereclause)
                return Mock(all=Mock(return_value=before))
            assert cleared == [model.__tablename__ for model in CLEARED]
            return Mock(all=Mock(return_value=after))
        return Mock(all=Mock(return_value=[]))

    session.execute = execute
    monkeypatch.setattr(task_deletion, "_shrink_run_groups", shrink)
    monkeypatch.setattr(task_deletion, "undo_return", AsyncMock())
    await task_deletion.remove_version(session, task, [])
    first = reads[0]
    assert task.task_id in first.compile().params.values()
    assert "run_groups.deployment IS NULL" in str(first)
    assert "run_groups.custom_benchmark_id IS NOT NULL" in str(first)
    assert "run_group_task_revisions" in str(first)
    candidates = {group for group, _, _, check in before if check}
    if candidates:
        _, moved = reads
        assert (
            set(next(v for v in moved.compile().params.values() if isinstance(v, list)))
            == candidates
        )
        filters = str(moved.whereclause)
        assert "NOT (run_groups.owner_only IS true" in filters
        assert "run_groups.deployment IS NULL" in filters
        assert "review_snapshot IS NOT NULL" in filters
    else:
        assert len(reads) == 1
    if not resets:
        return set()
    (reset,) = resets
    sql = str(reset)
    assert "review_snapshot IS NOT NULL" in sql
    assert "run_group_task_revisions" in sql
    assert "tasks.org, tasks.name" in sql
    assert "run_groups.submitted_by" in sql
    assert "run_groups.deployment" in sql
    assert (
        "ORDER BY run_group_tasks.group_id, run_group_tasks.ordinal FOR UPDATE" in sql
    )
    assert "review_prepared_at IS NOT NULL" not in sql
    values = reset.compile().params
    assert values["review_prepared_at"] is None
    assert values["review_claim_token"] is None
    arrays = [value for value in values.values() if isinstance(value, list)]
    assert len(arrays) == 3
    triples = list(zip(*arrays, strict=True))
    assert triples and len(triples) == len(set(triples))
    return set(triples)


async def test_version_removal_rechecks_other_families_without_a_snapshot(monkeypatch):
    """A draft on an unreviewed task can move another task's comparison."""
    group = uuid4()
    shared = f"benchmark:{uuid4()}"
    old, new = shared + ":owner:me:deployment:local", shared + ":deployment:local"
    before = [(group, old, False, True)]
    after = [(group, new, "other", "summary")]
    assert await _review_resets(monkeypatch, before, after) == {
        (old, "other", "summary"),
        (new, "other", "summary"),
    }


async def test_version_removal_rechecks_the_shared_scope_a_private_group_joins(
    monkeypatch,
):
    """One update includes the old comparison once, even when two versions move."""
    group = uuid4()
    shared = f"benchmark:{uuid4()}"
    old, new = shared + ":owner:me:deployment:local", shared + ":deployment:local"
    before = [(group, old, True, True), (uuid4(), new, False, False)]
    after = [(group, new, "acme", "report")] * 2
    assert await _review_resets(monkeypatch, before, after) == {
        (old, "acme", "report"),
        (new, "acme", "report"),
    }


@pytest.mark.parametrize("private", [True, False])
async def test_version_removal_rechecks_only_scopes_that_held_it(monkeypatch, private):
    """A deleted or still-private group cannot introduce a new shared comparison."""
    owner = ":owner:me" if private else ""
    key = f"benchmark:{uuid4()}{owner}:deployment:local"
    before = [(uuid4(), key, True, private)]
    assert await _review_resets(monkeypatch, before, []) == {(key, "acme", "report")}


async def test_version_removal_keeps_families_paired_with_their_deployment(monkeypatch):
    """Legacy first-job changes move only the reviewed families of each group."""
    a, b = uuid4(), uuid4()
    old, new = "owner:me:deployment:local", "owner:me:deployment:remote"
    before = [(a, old, False, True), (b, new, True, True)]
    after = [(a, new, "other", "report"), (b, new, "other", "unchanged")]
    assert await _review_resets(monkeypatch, before, after) == {
        (old, "other", "report"),
        (new, "other", "report"),
        (new, "acme", "report"),
    }


async def test_version_removal_skips_the_reset_when_no_scope_held_it(monkeypatch):
    """Empty, unreviewed and unrouteable pin sets leave stamps and claims alone."""
    assert await _review_resets(monkeypatch, [], []) == set()
    assert await _review_resets(monkeypatch, [(uuid4(), None, True, True)], []) == set()
    key = "owner:me:deployment:local"
    assert (
        await _review_resets(monkeypatch, [(uuid4(), key, False, False)], []) == set()
    )


async def test_version_removal_invalidates_outstanding_review_claims(monkeypatch):
    """Rearming surviving versions invalidates claims even for an already-null stamp."""
    key = "owner:me:deployment:local"
    assert await _review_resets(monkeypatch, [(uuid4(), key, True, False)], []) == {
        (key, "acme", "report")
    }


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
