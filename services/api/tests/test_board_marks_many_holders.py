"""One change marks every owner holding its family in a fixed number of statements, and
each owner's boards exactly as its own builder may count the change (issue 1830)."""

from datetime import UTC, datetime
from typing import cast
from uuid import UUID, uuid4

import asyncpg
import pytest
import sqlalchemy as sa
from leaderboard_groups_support import store_groups
from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_dbapi
from sqlalchemy.ext.asyncio import AsyncSession
from test_analyze_board_public import _dataset, _group, _round
from test_board_marks_privacy import _private, _public
from test_custom_benchmark_rounds_api import ADMIN, OWNER, STRANGER, _trial
from test_custom_benchmark_rounds_api import _benchmark as _bench
from test_custom_benchmark_rounds_api import _group as _run_group
from test_dataset_reads_api import CURATOR, READER, _publication, _run, _score
from test_fork_run_returns import _fork
from test_leaderboard_model_refresh import _settings

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    AnalyzeBoardPart,
    AnalyzeDatasetJudgeStats,
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    Identity,
    IdentityDeletion,
    LeaderboardGroup,
    ScoreRefreshQueue,
    Task,
    Trial,
    User,
)
from ge_api.services import analyze_parts, analyze_stats
from ge_api.services.analyze_parts import (
    DATA,
    MARK,
    SCORE,
    CountedBy,
    _counted_families,
)
from ge_api.services.analyze_stats import mark_family_boards
from ge_api.services.group_owners import dataset_owner
from ge_api.services.identity import DatabasePrincipalRepository, read_principals
from ge_api.services.leaderboard_groups import saved_groups
from ge_api.services.leaderboard_model_refresh import (
    mark_model_settings_of,
    mark_setups,
)
from ge_api.services.lock_order import forget_for_harness
from ge_api.services.run_visibility import counted_trials
from ge_api.testing import as_user, drain_score_queue
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus


async def _listing(session, owner: str, tasks) -> CustomBenchmark:
    """Another benchmark of *owner* listing these tasks, with no saved groups."""
    benchmark = CustomBenchmark(
        owner_id=owner,
        name=f"holder-{uuid4().hex}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    session.add_all(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=index,
            task_id=task.task_id,
            task_digest=task.digest,
        )
        for index, task in enumerate(tasks)
    )
    await session.flush()
    return benchmark


async def _statements(session, families, jobs) -> tuple[int, set]:
    """How many statements one mark of these families for *jobs* runs, after a first
    mark has placed every holder's boards, and the owners whose boards it marked."""
    await session.commit()
    await mark_family_boards(session, families, jobs=jobs)
    # Owners come from the marks written; the mark's return could list one it skipped.
    await session.execute(
        sa.delete(AnalyzeBoardPart).where(AnalyzeBoardPart.part == MARK)
    )
    await session.commit()
    seen = []
    connection = (await session.connection()).sync_connection
    count = lambda *_args: seen.append(1)  # noqa: E731
    sa.event.listen(connection, "before_cursor_execute", count)
    try:
        await mark_family_boards(session, families, jobs=jobs)
    finally:
        sa.event.remove(connection, "before_cursor_execute", count)
    await session.commit()
    return len(seen), await _marked_owners(session)


async def _one_arm_answer(session, jobs, principal, family) -> bool:
    """The answer the pre-2026-11-28 read gave one builder for one family: the same
    predicate and families in a single-arm statement, one key at a time."""
    counted = sa.and_(
        Trial.job_id == sa.any_(uuid_array(jobs)), counted_trials(principal)
    )
    keyed = (
        sa.func.unnest(
            sa.literal([0], sa.ARRAY(sa.Integer)),
            sa.literal([family[0]], sa.ARRAY(sa.Text)),
            sa.literal([family[1]], sa.ARRAY(sa.Text)),
        )
        .table_valued(
            sa.column("i", sa.Integer),
            sa.column("org", sa.Text),
            sa.column("name", sa.Text),
        )
        .render_derived(name="keyed")
    )
    ran = _counted_families(counted)
    on = sa.and_(ran.c.org == keyed.c.org, ran.c.name == keyed.c.name)
    arm = sa.select(keyed.c.i).distinct().join_from(keyed, ran, on)
    return await session.scalar(arm.limit(1)) is not None


async def _marked_owners(session) -> set:
    """Each benchmark or dataset whose group or judge board carries a written mark."""
    marked = sa.select(AnalyzeBoardPart.board_id).where(AnalyzeBoardPart.part == MARK)
    owners = [
        sa.select(table.benchmark_id).where(table.board_id.in_(marked))
        for table in (AnalyzeGroupStats, AnalyzeJudgeStats)
    ] + [
        sa.select(table.dataset_id).where(table.board_id.in_(marked))
        for table in (AnalyzeDatasetStats, AnalyzeDatasetJudgeStats)
    ]
    return set(await session.scalars(sa.union(*owners)))


def _saved(tasks) -> dict:
    """A saved group comparing these tasks, as the group save writes it."""
    return {
        "group_id": str(uuid4()),
        "name": "Saved group",
        "legacy": False,
        "task_ids": [str(task.task_id) for task in tasks],
        "run_group_ids": None,
        "task_version_from": 1,
        "task_version_to": 1,
        "harness_versions": {"codex": ["1.0.0"]},
        "task_versions": "combine",
        "harnesses": "combine",
        "harness_version_mode": "combine",
    }


async def _holder(session, tasks, distinct: bool) -> UUID:
    """One more holder: the owner's listing, or a new account's with a saved group
    comparing these tasks, as holders by different users are in production."""
    if not distinct:
        return (await _listing(session, OWNER, tasks)).benchmark_id
    user = User(user_id=f"holder-{uuid4().hex}", role=Role.CONTRIBUTOR)
    session.add(user)
    await session.flush()
    benchmark = await _listing(session, user.user_id, tasks)
    await store_groups(session, benchmark, [_saved(tasks)])
    await session.flush()
    return benchmark.benchmark_id


@pytest.mark.parametrize("distinct", [False, True])
async def test_a_change_asks_each_holder_one_statement_and_reads_rows_once(
    session, users, distinct
):
    """One holder or six, one owner's or each a different user's: one statement per
    builder plus the same fixed reads, and no more rows for the added holders."""
    benchmark, tasks = await _bench(session, 2)
    await _public(session, tasks)
    run = await _run_group(session, benchmark, tasks)
    job, _ = await _trial(session, run, tasks[0], submitted_by=STRANGER)
    family = {(tasks[0].org, tasks[0].name)}
    held = [await _holder(session, tasks, distinct)]
    few, _ = await _statements(session, family, [job.job_id])
    held += [await _holder(session, tasks, distinct) for _ in range(5)]
    many, marked = await _statements(session, family, [job.job_id])
    # Exactly the fixed reads plus one statement per builder, at two holder counts: six
    # listings by one owner are one builder and add nothing, six accounts add five.
    assert many == few + (5 if distinct else 0)
    # A count that grows by one per holder must not come from skipping any of them.
    assert set(held) <= marked


async def test_a_group_counts_only_the_change_on_the_families_it_compares(
    session, users
):
    """One change holds a run its owner may read on one task and a private one on the
    other: the group comparing the first is marked, the one comparing the second not."""
    benchmark, tasks = await _bench(session, 2)
    await _public(session, tasks)
    seen, unseen = _saved(tasks[:1]), _saved(tasks[1:])
    await store_groups(session, benchmark, [seen, unseen])
    run = await _run_group(session, benchmark, tasks)
    public, _ = await _trial(session, run, tasks[0], submitted_by=STRANGER)
    hidden, trial = await _trial(session, run, tasks[1], submitted_by=STRANGER)
    await _private(session, hidden, trial)
    families = {(task.org, task.name) for task in tasks}
    await mark_family_boards(session, families, jobs=[public.job_id, hidden.job_id])
    boards = {
        group: set(
            await session.scalars(
                sa.select(AnalyzeGroupStats.board_id).where(
                    AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
                    AnalyzeGroupStats.group_id == UUID(saved["group_id"]),
                )
            )
        )
        for group, saved in (("seen", seen), ("unseen", unseen))
    }
    marks = await analyze_parts.marks_of(session, [*boards["seen"], *boards["unseen"]])
    assert boards["seen"] and set(marks) == boards["seen"]


async def _boards(session, holders) -> dict:
    """Every stored board of these (kind, owner) holders, by holder."""
    tables = {
        "benchmark": ((AnalyzeGroupStats, AnalyzeJudgeStats), "benchmark_id"),
        "dataset": ((AnalyzeDatasetStats, AnalyzeDatasetJudgeStats), "dataset_id"),
    }
    found = {}
    for kind, owner in holders:
        kinds, column = tables[kind]
        found[kind, owner] = {
            board
            for table in kinds
            for board in await session.scalars(
                sa.select(table.board_id).where(getattr(table, column) == owner)
            )
        }
    return found


async def _held(session):
    """A public dataset with a public group and a reader's custom one, listed by an
    owner's benchmark and a stranger's, every board built and clean."""
    dataset, members, _ = await _dataset(session)
    await _group(session, dataset, members)
    custom = await _group(session, dataset, members, kind="custom", creator=READER)
    mine = await _listing(session, OWNER, members)
    theirs = await _listing(session, STRANGER, members)
    first = await _run(session, members[0], status=RunStatus.SUCCEEDED)
    await _score(session, first, members[0], seed="first", config_version="1.0.0")
    await drain_score_queue(session)
    holders = {
        "mine": ("benchmark", mine.benchmark_id),
        "theirs": ("benchmark", theirs.benchmark_id),
        "pool": ("dataset", dataset),
    }
    boards = await _boards(session, holders.values())
    by_name = {name: boards[holder] for name, holder in holders.items()}
    by_name["custom"] = set(
        await session.scalars(
            sa.select(AnalyzeDatasetStats.board_id).where(
                AnalyzeDatasetStats.dataset_id == dataset,
                AnalyzeDatasetStats.group_id == custom,
            )
        )
    )
    by_name["pool"] -= by_name["custom"]
    assert all(by_name.values())
    every = [b for found in by_name.values() for b in found]
    assert not await analyze_parts.marks_of(session, every)
    holders["custom"] = holders["pool"]
    return members, holders, by_name


@pytest.mark.parametrize(
    ("submitter", "owner_only", "marked"),
    [
        (STRANGER, False, {"mine", "theirs", "pool", "custom"}),
        (STRANGER, True, {"theirs"}),
        (READER, True, {"mine", "custom"}),
    ],
)
async def test_one_change_marks_each_holder_only_as_its_builder_counts_it(
    session, users, submitter, owner_only, marked
):
    """Three builders hold one family: the owner (also the custom group's reader), a
    stranger and the community pool; a private run marks only its submitter's boards."""
    members, holders, boards = await _held(session)
    job = await _run(
        session, members[0], status=RunStatus.SUCCEEDED, submitted_by=submitter
    )
    trial = await _score(session, job, members[0], seed="late", config_version="1.0.0")
    if owner_only:
        await _private(session, job, trial)
    family = {(members[0].org, members[0].name)}
    owners = await mark_family_boards(session, family, jobs=[job.job_id])
    assert set(owners) == {holders[name] for name in marked}
    every = [b for found in boards.values() for b in found]
    marks = await analyze_parts.marks_of(session, every)
    assert set(marks) == {b for name in marked for b in boards[name]}


async def test_a_score_on_a_returned_fork_marks_every_holder_of_its_parent(
    client, session, users
):
    """A returned fork's run counts as its parent's, so its late score marks every
    board holding the parent's family, each builder's included."""
    members, _, boards = await _held(session)
    fork = await _fork(session, members[0])
    returned = await client.post(
        f"/forks/{fork.task_id}/return-runs", headers=as_user(CURATOR)
    )
    assert returned.status_code == 200, returned.text
    await drain_score_queue(session)
    every = [b for found in boards.values() for b in found]
    assert not await analyze_parts.marks_of(session, every)
    job = await _run(session, fork, status=RunStatus.SUCCEEDED)
    await _score(session, job, fork, seed="after-return", config_version="1.0.0")
    await drain_score_queue(session, rebuild=False)
    assert set(await analyze_parts.marks_of(session, every)) == set(every)


@pytest.mark.parametrize("held_only", [True, False])
async def test_a_held_only_mark_reaches_only_holders_with_a_score_mark(
    session, users, held_only
):
    """A pause marks only boards a score mark holds (the owner's), not the stranger's
    data-marked ones or the clean dataset; a mark without `held_only` marks them all."""
    members, holders, boards = await _held(session)
    family = (members[0].org, members[0].name)
    mine = sorted(boards["mine"])
    await analyze_parts.mark_boards(session, mine, SCORE, [(*family, ["d"])])
    await analyze_parts.mark_boards(session, sorted(boards["theirs"]), DATA)
    await session.commit()
    job = await _run(
        session, members[0], status=RunStatus.SUCCEEDED, submitted_by=STRANGER
    )
    await _score(session, job, members[0], seed="late", config_version="1.0.0")
    owners = await mark_family_boards(
        session, {family}, jobs=[job.job_id], held_only=held_only
    )
    every = [b for found in boards.values() for b in found]
    marks = await analyze_parts.marks_of(session, every)
    if held_only:
        assert owners == [holders["mine"]]
        assert set(marks) == {*mine, *boards["theirs"]}
    else:
        assert set(owners) == set(holders.values())
        assert set(marks) == set(every)


async def test_one_mark_takes_more_boards_than_one_statement_can_bind(session, users):
    """A mark over more boards than asyncpg's 32,767 parameters writes and reads them
    all, as a family's holders now share one statement."""
    boards = [uuid4() for _ in range(33_000)]
    await analyze_parts.mark_boards(session, boards)
    assert set(await analyze_parts.marks_of(session, boards)) == set(boards)


async def test_a_score_read_takes_more_boards_than_one_statement_can_bind(
    session, users
):
    """Score marks on more boards than asyncpg's 32,767 parameters read back as each
    board's changes, as a rebuild reads all its holders' marked boards at once."""
    boards = [uuid4() for _ in range(33_000)]
    scored = [("org", "a", ["d1"])]
    await analyze_parts.mark_boards(session, boards, SCORE, scored)
    found = await analyze_parts.scored_changes(session, boards)
    families = {
        board: [(o, n) for o, n, _ in changes] for board, changes in found.items()
    }
    assert families == {board: [("org", "a")] for board in boards}


async def test_a_change_finds_more_benchmark_holders_than_one_statement_can_bind(
    session, users
):
    """A family listed by more benchmarks than asyncpg's 32,767 parameters still reads
    each holder's saved groups: one over the family is found, one over another not."""
    benchmark, tasks = await _bench(session, 2)
    await _public(session, tasks)
    run = await _run_group(session, benchmark, tasks)
    job, _ = await _trial(session, run, tasks[0], submitted_by=STRANGER)
    family = {(tasks[0].org, tasks[0].name)}
    held = await _holder(session, tasks[:1], True)
    other = await _holder(session, tasks[1:], True)
    await _statements(session, family, [job.job_id])
    many = [uuid4() for _ in range(32_768)]
    await session.execute(
        sa.insert(CustomBenchmark),
        [
            {
                "benchmark_id": b,
                "owner_id": STRANGER,
                "name": f"holder-{b.hex}",
                "domain_keys": ["software_computing"],
                "capability_keys": ["coding_software_maintenance"],
                "taxonomy_version": "v1",
            }
            for b in many
        ],
    )
    holders = dict.fromkeys([held, other, *many])
    boards = await analyze_stats._benchmark_boards(session, holders, family)
    assert held in boards
    # An unread saved group falls back to the legacy group, which compares every task.
    assert other not in boards


async def test_a_thousand_holders_are_each_answered_from_their_own_access(
    session, users
):
    """A family held by 1,000 contributors' saved groups: no statement is refused, each
    holder's answer is what its own access decides, and the connection stays usable."""
    _, tasks = await _bench(session, 1)
    await _public(session, tasks)
    holders = [await _holder(session, tasks, True) for _ in range(1000)]
    # The setup's job-less rows drain first, as their own commits would, so the score
    # takes the branch that passes its jobs (`_project_and_mark`) and asks each builder.
    await drain_score_queue(session, rebuild=False)
    # That drain marked every holder; only the scored drain's marks may remain.
    await session.execute(
        sa.delete(AnalyzeBoardPart).where(AnalyzeBoardPart.part == MARK)
    )
    await session.commit()
    connection = (await session.connection()).sync_connection
    before = connection.connection.dbapi_connection
    refused: list[str] = []

    def note(context):
        """Keep each driver error the drain meets."""
        refused.append(str(context.original_exception))

    sa.event.listen(connection.engine, "handle_error", note)
    try:
        job = await _run(
            session, tasks[0], status=RunStatus.SUCCEEDED, submitted_by=STRANGER
        )
        trial = await _score(session, job, tasks[0], seed="many", config_version="1")
        await drain_score_queue(session, rebuild=False)
    finally:
        sa.event.remove(connection.engine, "handle_error", note)
    # One statement per builder binds its keys as arrays, so nothing is refused.
    assert not [error for error in refused if "query arguments cannot exceed" in error]
    failed = sa.select(sa.func.count()).where(ScoreRefreshQueue.failed_at.is_not(None))
    assert await session.scalar(failed) == 0
    # Projected rows are dequeued, so an empty queue is the projection's outcome.
    left = sa.select(sa.func.count()).select_from(ScoreRefreshQueue)
    assert await session.scalar(left) == 0
    last = (await _boards(session, [("benchmark", holders[-1])]))[
        "benchmark", holders[-1]
    ]
    assert last and set(await analyze_parts.marks_of(session, list(last))) == last
    # None answered on another holder's statement, so none may go unmarked.
    assert set(holders) <= await _marked_owners(session)
    # Each holder's answer is the one its own access decides: a sample re-asks with the
    # pre-change one-arm statement (the gone account and the private case are in
    # test_every_builder_gets_the_answer_its_own_access_decides).
    family = (tasks[0].org, tasks[0].name)
    sample = holders[::100]
    owners = list(
        await session.scalars(
            sa.select(CustomBenchmark.owner_id).where(
                CustomBenchmark.benchmark_id.in_(sample)
            )
        )
    )
    principals = await read_principals(session, owners)
    for owner in owners:
        assert await _one_arm_answer(session, [job.job_id], principals[owner], family)
    assert await session.scalar(sa.text("SELECT 1")) == 1
    after = (await session.connection()).sync_connection
    assert not after.invalidated and after.connection.dbapi_connection is before
    await session.commit()
    found = sa.select(Trial.trial_id).where(Trial.trial_id == trial.trial_id)
    assert await session.scalar(found) == trial.trial_id


async def test_a_driver_error_other_than_the_bind_limit_is_sent_once():
    """asyncpg's "another operation is in progress" under the adapter's InterfaceError
    leaves after one send; widening the check (always, or by type) sends it again."""
    cause = asyncpg.exceptions.InterfaceError(
        "cannot perform operation: another operation is in progress"
    )
    # Review finding answered: this is the chain SQLAlchemy's `_handle_exception` raises
    # (`raise translated from error`), and since 2026-11-28 this send is the only one a
    # builder's error can take, as no statement is refused for its bind count.
    orig = AsyncAdapt_asyncpg_dbapi.InterfaceError(f"{type(cause)}: {cause}")
    orig.__cause__ = cause
    refused = sa.exc.InterfaceError("SELECT", None, orig)
    sent: list[sa.CompoundSelect] = []

    class Failing:
        """A session whose connection fails every statement sent on it."""

        async def scalars(self, statement: sa.CompoundSelect) -> None:
            """Record *statement*, then fail it as SQLAlchemy's asyncpg adapter does."""
            sent.append(statement)
            raise refused

    arms = [sa.select(sa.literal(1)), sa.select(sa.literal(2))]
    with pytest.raises(sa.exc.InterfaceError) as caught:
        await analyze_parts._answered(cast(AsyncSession, Failing()), arms)
    assert caught.value is refused
    assert len(sent) == 1


def test_each_saved_group_reads_only_its_own_task_rows(monkeypatch):
    """Each of 30 saved groups gets only its own 10 task rows, as a drain hands every
    holder's rows to one pass: the work grows with the rows, not groups times rows."""
    owner = uuid4()
    groups = [
        [Task(task_id=uuid4(), org="org", name=f"g{g}-t{i}") for i in range(10)]
        for g in range(30)
    ]
    stored = {owner: [_saved(tasks) for tasks in groups]}
    saved = {owner: saved_groups(stored[owner])}
    handed: list[int] = []
    real = analyze_stats._saved_compared

    def counted(stored, group, rows):
        """The real comparison, noting how many task rows it was handed."""
        handed.append(len(rows))
        return real(stored, group, rows)

    monkeypatch.setattr(analyze_stats, "_saved_compared", counted)
    rows = [(task,) for tasks in groups for task in tasks]
    compared = analyze_stats._groups_compared(stored, saved, rows)
    expected = {frozenset((t.org, t.name) for t in tasks) for tasks in groups}
    assert {frozenset(families or ()) for families in compared.values()} == expected
    assert sum(handed) == len(rows)


class Visited(list):
    """A benchmark's stored group definitions, counting each one a reader visits."""

    visits = 0

    def __iter__(self):
        """Every definition, each counted as visited."""
        for definition in super().__iter__():
            self.visits += 1
            yield definition


def _definition_visits(groups: int) -> int:
    """How many stored definitions one pass over *groups* saved groups visits, after
    checking each group compares its own task's family."""
    owner = uuid4()
    tasks = [Task(task_id=uuid4(), org="org", name=f"g{g}") for g in range(groups)]
    stored = Visited(_saved([task]) for task in tasks)
    saved = {owner: saved_groups(list(stored))}
    stored.visits = 0
    rows = [(task,) for task in tasks]
    compared = analyze_stats._groups_compared({owner: stored}, saved, rows)
    families = [compared[owner, group.group_id] for group in saved[owner]]
    assert families == [{(task.org, task.name)} for task in tasks]
    return stored.visits


def test_a_pass_reads_each_saved_group_definition_a_fixed_number_of_times():
    """Four times the saved groups visit four times the stored definitions, as a drain
    looks each group's definition up rather than scanning every group per group."""
    few, many = _definition_visits(30), _definition_visits(120)
    assert few >= 30
    assert many <= 4 * few, (few, many)


async def test_one_setup_mark_takes_more_setups_than_one_statement_can_bind(
    session, users
):
    """Marking more setups than asyncpg's 32,767 parameters runs, as every holder's
    setups now share one statement."""
    await mark_setups(session, "benchmark", [uuid4() for _ in range(33_000)])


async def test_one_ask_of_two_changes_answers_each_from_its_own_jobs(session, users):
    """Asked together, a change with no trials and one with a pool-counted trial each
    keep their own answer for the pool."""
    benchmark, tasks = await _bench(session, 1)
    await _public(session, tasks)
    run = await _run_group(session, benchmark, tasks)
    job, _ = await _trial(session, run, tasks[0], submitted_by=STRANGER)
    empty, counted = CountedBy([uuid4()]), CountedBy([job.job_id])
    await CountedBy.read_all(session, [(empty, "nobody"), (counted, None)])
    assert await counted(session, None) is True
    assert await empty(session, None) is False


async def test_one_ask_on_more_families_than_one_statement_can_bind(session, users):
    """A change narrowed to more families than asyncpg's 32,767 parameters still
    answers, as every holder's families share one select."""
    benchmark, tasks = await _bench(session, 1)
    await _public(session, tasks)
    run = await _run_group(session, benchmark, tasks)
    job, _ = await _trial(session, run, tasks[0], submitted_by=STRANGER)
    held = {(tasks[0].org, tasks[0].name), *((f"org-{i}", "t") for i in range(8_200))}
    assert await CountedBy([job.job_id]).on(held)(session, None) is True


async def _dataset_copy(session, first: UUID, group: UUID, seed: str) -> UUID:
    """Another published dataset pinning *first*'s member tasks and saving its public
    group under the same id: a second holder of its families."""
    definition = await session.scalar(
        sa.select(LeaderboardGroup.definition).where(
            LeaderboardGroup.dataset_id == first
        )
    )
    second = await _publication(session, name=f"copy-{seed}", seed=seed, task_count=2)
    pinned = await session.scalars(
        sa.select(CanonicalDatasetTask).where(CanonicalDatasetTask.dataset_id == first)
    )
    columns = CanonicalDatasetTask.__table__.columns.keys()
    for row in pinned.all():
        values = {c: getattr(row, c) for c in columns}
        session.add(CanonicalDatasetTask(**{**values, "dataset_id": second}))
    session.add(dataset_owner(second, "public", None).row(group, 0, definition))
    await session.flush()
    return second


async def test_two_datasets_saving_one_group_id_each_mark_their_board(session, users):
    """A group id is unique only within its dataset, so two datasets holding a scored
    family and saving one id over it each get a board to mark."""
    first, members, families = await _dataset(session)
    group = await _group(session, first, members)
    second = await _dataset_copy(session, first, group, "q")
    held = await analyze_stats._dataset_holdings(session, families)
    boards = await analyze_stats._dataset_boards(session, dict.fromkeys(held), families)
    stored = dict(
        (
            await session.execute(
                sa.select(
                    AnalyzeDatasetStats.dataset_id, AnalyzeDatasetStats.board_id
                ).where(AnalyzeDatasetStats.group_id == group)
            )
        )
        .tuples()
        .all()
    )
    assert set(stored) == {first, second}
    assert all(board in boards[owner] for owner, board in stored.items())


async def test_a_change_marks_every_dataset_holder_in_statements_that_do_not_grow(
    session, users
):
    """Two datasets holding a scored family or seven, each saving a group over it, cost
    one change the same reads and writes."""
    first, members, families = await _dataset(session)
    group = await _group(session, first, members)
    jobs = [job for _, job in await _round(session, members)]
    held = [first, await _dataset_copy(session, first, group, "q0")]
    few, _ = await _statements(session, families, jobs)
    held += [await _dataset_copy(session, first, group, f"q{i}") for i in range(1, 6)]
    many, marked = await _statements(session, families, jobs)
    assert many == few
    # A flat count must not come from skipping the added holders.
    assert set(held) <= marked


async def test_one_ask_of_more_answers_than_a_select_has_columns(session, users):
    """A change asked for more (builder, families) keys than a select's 1,664 columns,
    as saved groups over distinct task sets ask, answers each one."""
    benchmark, tasks = await _bench(session, 1)
    await _public(session, tasks)
    run = await _run_group(session, benchmark, tasks)
    job, _ = await _trial(session, run, tasks[0], submitted_by=STRANGER)
    real, change = (tasks[0].org, tasks[0].name), CountedBy([job.job_id])
    views = [change.on({real, (f"org-{i}", "t")}) for i in range(1_700)]
    views.append(change.on({("org-none", "t")}))
    await CountedBy.read_all(session, [(view, None) for view in views])
    assert [await view(session, None) for view in views] == [True] * 1_700 + [False]


@pytest.mark.parametrize("builder", [None, OWNER], ids=["public", "signed-in"])
async def test_one_ask_of_more_family_sets_than_a_statement_binds(
    session, users, builder
):
    """A change asked for more family sets than asyncpg's 32,767 binds hold at two per
    set answers each one, for a public board and for a signed-in builder's own run."""
    benchmark, tasks = await _bench(session, 1)
    if builder is None:
        await _public(session, tasks)
    run = await _run_group(session, benchmark, tasks)
    job, _ = await _trial(session, run, tasks[0], submitted_by=builder or STRANGER)
    real, change = (tasks[0].org, tasks[0].name), CountedBy([job.job_id])
    views = [change.on({real, (f"org-{i}", "t")}) for i in range(16_400)]
    views.append(change.on({("org-none", "t")}))
    await CountedBy.read_all(session, [(view, builder) for view in views])
    found = [await view(session, builder) for view in views]
    assert found == [True] * 16_400 + [False]


async def test_idle_holders_each_return_for_their_own_family_run(session, users):
    """Idle benchmarks each holding a family their own run covers return, and one
    holding a family only another benchmark ran does not."""
    first, (one,) = await _bench(session, 1)
    second, (two,) = await _bench(session, 1)
    third, _ = await _bench(session, 1)
    await _run_group(session, first, [one])
    await _run_group(session, second, [two])
    await _run_group(session, third, [two])
    idle = {
        first.benchmark_id: ({(one.org, one.name)}, None),
        second.benchmark_id: ({(two.org, two.name)}, None),
        third.benchmark_id: ({(one.org, one.name)}, None),
    }
    found = await analyze_stats._rounds_owners(session, idle, False)
    assert found == {first.benchmark_id, second.benchmark_id}


async def test_one_principal_read_leaves_out_accounts_that_cannot_sign_in(
    session, users
):
    """Of three accounts read at once, the inactive and the tombstoned are left out,
    as `read_principal` leaves each out alone."""
    active, inactive, gone = (f"rp-{uuid4().hex}" for _ in range(3))
    session.add_all(
        [
            User(user_id=active, role=Role.CONTRIBUTOR),
            User(user_id=inactive, role=Role.CONTRIBUTOR, is_active=False),
            User(user_id=gone, role=Role.CONTRIBUTOR),
        ]
    )
    await session.flush()
    session.add(Identity(provider="workos:test", subject=gone, user_id=gone))
    await session.flush()
    session.add(
        IdentityDeletion(
            provider="workos:test",
            subject=gone,
            event_id=f"event-{gone}",
            deleted_at=datetime.now(UTC),
        )
    )
    await session.flush()
    found = await read_principals(session, [active, inactive, gone])
    assert list(found) == [active]
    for uid in (inactive, gone):
        assert await DatabasePrincipalRepository.read_principal(session, uid) is None


@pytest.mark.parametrize("owner_only", [False, True])
async def test_two_owners_setups_each_count_a_change_as_their_own_builder(
    session, users, owner_only
):
    """Two owners' setups save one family and are asked together: a run anyone may
    read marks both, a private one only its submitter's."""
    mine, tasks = await _bench(session, 1)
    await _public(session, tasks)
    theirs = await _listing(session, OWNER, tasks)
    await _settings(session, mine, tasks)
    await _settings(session, theirs, tasks)
    theirs.owner_id = STRANGER
    # Production saves a setup and scores its trials in separate requests.
    forget_for_harness(session)
    run = await _run_group(session, mine, tasks)
    job, trial = await _trial(session, run, tasks[0], submitted_by=STRANGER)
    if owner_only:
        await _private(session, job, trial)
    family = {(tasks[0].org, tasks[0].name)}
    change = CountedBy([job.job_id]).on(family)
    owners = {mine.benchmark_id: change, theirs.benchmark_id: change}
    marked = await mark_model_settings_of(session, "benchmark", owners, families=family)
    every = {mine.benchmark_id, theirs.benchmark_id}
    assert marked == ({theirs.benchmark_id} if owner_only else every)


async def test_every_builder_gets_the_answer_its_own_access_decides(
    session, users
) -> None:
    """Each builder's execution answers its key as `counted_trials` decides it for that
    builder: the public pool, an owner, a member, an admin, a gone account, and a member
    who cannot open a private run's trial all agree with one reference query per key."""
    benchmark, tasks = await _bench(session, 2)
    await _public(session, tasks)
    run = await _run_group(session, benchmark, tasks)
    public_job, _ = await _trial(session, run, tasks[0], submitted_by=STRANGER)
    private_job, private_trial = await _trial(
        session, run, tasks[1], submitted_by=OWNER
    )
    await _private(session, private_job, private_trial)
    await session.commit()
    jobs = [public_job.job_id, private_job.job_id]
    private_family = {(tasks[1].org, tasks[1].name)}
    public_family = {(tasks[0].org, tasks[0].name)}
    gone = f"gone-{uuid4().hex}"
    builders: list[str | None] = [None, OWNER, STRANGER, ADMIN, gone]
    families: list[frozenset[tuple[str, str]] | None] = [
        public_family,
        private_family,
        public_family | private_family,
        None,
    ]
    change = CountedBy(jobs)
    asks = [
        (change if family is None else change.on(family), builder)
        for builder in builders
        for family in families
    ]
    await CountedBy.read_all(session, asks)

    job_filter = Trial.job_id == sa.any_(uuid_array(jobs))
    for view, builder in asks:
        key = (builder, view.families)
        if builder == gone:
            # A gone account counts nothing, and nothing is asked for it.
            assert view._cache.counts[key] is False
            continue
        principal = None if builder is None else change._cache.principals[builder]
        counted = sa.and_(job_filter, counted_trials(principal))
        # The reference is the one-arm statement this read sent before 2026-11-28: same
        # predicate, same families, one key at a time.
        if view.families is None:
            expected = bool(await session.scalar(sa.select(sa.exists().where(counted))))
        else:
            expected = False
            for index, family in enumerate(sorted(view.families)):
                keyed = (
                    sa.func.unnest(
                        sa.literal([index], sa.ARRAY(sa.Integer)),
                        sa.literal([family[0]], sa.ARRAY(sa.Text)),
                        sa.literal([family[1]], sa.ARRAY(sa.Text)),
                    )
                    .table_valued(
                        sa.column("i", sa.Integer),
                        sa.column("org", sa.Text),
                        sa.column("name", sa.Text),
                    )
                    .render_derived(name="keyed")
                )
                ran = _counted_families(counted)
                on = sa.and_(ran.c.org == keyed.c.org, ran.c.name == keyed.c.name)
                arm = sa.select(keyed.c.i).distinct().join_from(keyed, ran, on)
                found = await session.scalar(arm.limit(1))
                expected = expected or found is not None
        assert view._cache.counts[key] is expected, (builder, view.families)
