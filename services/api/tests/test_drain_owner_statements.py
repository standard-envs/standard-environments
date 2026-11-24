"""A score drain's work under its owner locks does not grow with the owners it marks."""

from __future__ import annotations

from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_custom_benchmark_rounds_api import OWNER
from test_custom_benchmark_rounds_api import _benchmark as _score_benchmark
from test_custom_benchmark_rounds_api import _group as _score_group
from test_custom_benchmark_rounds_api import _trial as _score_trial

from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, User
from ge_api.services import analyze_parts, analyze_stats, score_projection
from ge_api.services.identity import DatabasePrincipalRepository
from ge_core.ports.identity import Role


async def _held_by(session, task, owners: list[str]) -> None:
    """One more benchmark per entry of *owners*, each listing *task*."""
    for owner in owners:
        if await session.get(User, owner) is None:
            session.add(User(user_id=owner, role=Role.CONTRIBUTOR))
            await session.flush()
        other = CustomBenchmark(
            owner_id=owner,
            name=f"holder-{uuid4().hex}",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        session.add(other)
        await session.flush()
        session.add(
            CustomBenchmarkTask(
                benchmark_id=other.benchmark_id,
                ordinal=0,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
        await session.flush()


async def _after_owner_locks(session, monkeypatch, owners: list[str]) -> int:
    """Score one trial of a family the scored benchmark and *owners* hold; returns the
    statements its drain sent after `lock_family_owners` returned."""
    benchmark, tasks = await _score_benchmark(session, count=1)
    group = await _score_group(session, benchmark, tasks)
    await _held_by(session, tasks[0], owners)
    await session.commit()
    connection = (await session.connection()).sync_connection
    locked, seen = [False], [0]
    real_lock = analyze_stats.lock_family_owners
    real_drain = score_projection._drain

    async def lock(session, families):  # noqa: ANN001, ANN202
        """Take the real owner locks, then start counting."""
        await real_lock(session, families)
        locked[0] = True

    async def drain(session, queued, tally):  # noqa: ANN001, ANN202
        """Run the real drain and stop counting when it returns."""
        try:
            return await real_drain(session, queued, tally)
        finally:
            locked[0] = False

    def count(*_args: object) -> None:
        """Count one statement sent while the owner locks are held."""
        if locked[0]:
            seen[0] += 1

    monkeypatch.setattr(analyze_stats, "lock_family_owners", lock)
    monkeypatch.setattr(score_projection, "_drain", drain)
    sa.event.listen(connection, "before_cursor_execute", count)
    try:
        await _score_trial(session, group, tasks[0], reward=0.5)
        await session.commit()
    finally:
        sa.event.remove(connection, "before_cursor_execute", count)
        monkeypatch.undo()
    return seen[0]


@pytest.mark.parametrize("builder", ["stranger", "owner"])
async def test_owner_locked_statements_do_not_grow_with_holders(
    session, users, monkeypatch, builder
) -> None:
    """Every owner holding the scored family is marked in statements shared by all of
    them, so a drain's statements under the owner locks no longer grow per holder."""

    def holders(n: int) -> list[str]:
        """*n* holding benchmarks, each owned by a new account, or all by the scorer."""
        if builder == "owner":
            return [OWNER] * n
        return [f"holder-{uuid4().hex[:8]}" for _ in range(n)]

    few = await _after_owner_locks(session, monkeypatch, holders(1))
    many = await _after_owner_locks(session, monkeypatch, holders(4))
    assert many == few


async def test_one_mark_of_many_boards_stays_under_the_parameter_limit(
    session, users
) -> None:
    """A drain marks every holder's boards in one statement, which asyncpg refuses past
    32767 parameters; the boards bind as one array, so any number are marked."""
    boards = [uuid4() for _ in range(9000)]
    changes = [("org", "name", ["d1"])]
    await analyze_parts.mark_boards(session, boards, analyze_parts.SCORE, changes)
    marks = await analyze_parts.marks_of(session, boards)
    assert set(marks) == set(boards)
    assert {why for _, why in marks.values()} == {analyze_parts.SCORE}


async def test_one_read_of_many_accounts_stays_under_the_parameter_limit(
    session, users
) -> None:
    """The batch account read names every holder's builder in one statement; the ids
    bind as one array, so it answers for any number, leaving unknown ones out."""
    asked = [OWNER, *(f"absent-{n}" for n in range(33000))]
    principals = await DatabasePrincipalRepository.read_principals(session, asked)
    assert set(principals) == {OWNER}


async def test_one_visibility_ask_of_many_families_stays_under_the_parameter_limit(
    session, users
) -> None:
    """A visibility ask binds the families it compares as arrays, so one naming
    thousands is answered, and only an ask holding the trial's family counts it."""
    benchmark, tasks = await _score_benchmark(session, count=1)
    group = await _score_group(session, benchmark, tasks)
    job, _ = await _score_trial(session, group, tasks[0], reward=0.5)
    await session.flush()
    others = {(f"org-{n}", f"name-{n}") for n in range(9000)}
    change = analyze_parts.CountedBy([job.job_id])
    held = change.on(others | {(tasks[0].org, tasks[0].name)})
    missed = change.on(others)
    await analyze_parts.read_counts(session, [(held, OWNER), (missed, OWNER)])
    assert await held(session, OWNER) is True
    assert await missed(session, OWNER) is False
