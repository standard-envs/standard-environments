"""A comparison's measure that fails, or waits on a retry decision, is finished by the
worker from the ask its commit kept, never from the sweep."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import (
    USER,
    _comparison,
    _versioned_codex_launch,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_campaign_cells import _finish, _grading, _land, _trial
from test_campaign_follow_asks import _committed, _fail_once
from test_comparison_verdicts import (
    VERSIONS,
    _arms,
    _group_of,
    _issue,
    _land_arm,
    _launched,
    _reward,
    _verdicts,
)
from test_run_group_summary_consumer import WAKE_DEADLINE_SECONDS
from test_transaction_lock_order import _cross, _deadlocks, _pause_follow

from ge_api.analysis_targets import IssueState, MeasuredVerdict
from ge_api.db.session import ask_at_commit
from ge_api.db.tables import (
    ComparisonAsk,
    ComparisonVerdict,
    ImprovementIssue,
    JobSubmission,
    RunGroupAttemptExecution,
    RunGroupOperatorRetryRequest,
)
from ge_api.services import (
    ask_consumer,
    comparison_asks,
    comparison_verdicts,
    score_projection,
)
from ge_api.services.comparison_asks import drain_comparison_asks, finish_ask
from ge_api.services.comparison_verdicts import ask_for_comparisons, measure_owed
from ge_api.services.run_ends import run_families
from ge_api.services.run_group_retries import (
    OperatorRetryResult,
    retry_run_group_failures,
)
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.worker_wakes import LIVE_CHANNEL, WorkerWakes
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

#: A failure the registry retries on its own, so the job awaits a retry decision.
RETRYABLE = {
    "failure_stage": "agent",
    "failure_reason": "runner_transport",
    "failure_retryable": True,
}


def _worker(session: AsyncSession) -> async_sessionmaker[AsyncSession]:
    """The worker's sessions on the test's connection, each commit a savepoint."""
    return async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        autoflush=False,
        join_transaction_mode="create_savepoint",
    )


async def _asks(session: AsyncSession) -> list[tuple[list[UUID], list[UUID]]]:
    """Every ask as stored: its jobs, then its comparisons."""
    rows = await session.execute(
        sa.select(ComparisonAsk.job_ids, ComparisonAsk.comparison_ids).order_by(
            ComparisonAsk.ask_id
        )
    )
    return [(list(jobs), list(comparisons)) for jobs, comparisons in rows]


def _no_sweep(monkeypatch) -> None:
    """Fail the test if the five-minute sweep is asked to measure anything."""

    async def swept(*_args, **_kwargs) -> int:
        """Raise, so a measure the sweep did shows as a failure."""
        raise AssertionError("the sweep measured a comparison")

    monkeypatch.setattr(comparison_verdicts, "reconcile_comparisons", swept)


async def _failed_measure(session, client, fake_catalogs, monkeypatch):
    """A comparison whose last job lands while its first measure fails: its id, its
    arms, and the issue it set out to fix, still open."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    issue = await _issue(session, comparison_id, base[0])
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, edit[:2], [0.7, 0.8])
    _fail_once(monkeypatch, comparison_verdicts, "measure_comparison")
    await _land(session, edit[2], reward=0.75)
    return comparison_id, (base, edit), issue


async def test_a_failed_comparison_measure_survives_drain_commit_and_restarts_by_id(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """The score commits with one ask naming the comparison; a fresh worker measures it
    by id, moves the issue once and deletes the ask, with the sweep never asked."""
    comparison_id, (_base, edit), issue = await _failed_measure(
        session, client, fake_catalogs, monkeypatch
    )

    assert await _verdicts(session, comparison_id) == {}
    assert await _asks(session) == [([], [comparison_id])]
    await session.refresh(issue)
    assert issue.state == IssueState.OPEN

    _no_sweep(monkeypatch)
    assert await drain_comparison_asks(_worker(session)) == (True, False)

    row = await _reward(session, comparison_id, edit[0])
    assert (row.verdict, row.tasks) == (MeasuredVerdict.IMPROVED, 3)
    assert await _asks(session) == []
    await session.refresh(issue)
    assert issue.state == IssueState.RESOLVED


async def test_a_measure_that_fails_after_writing_leaves_no_rows_and_stays_asked(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A measure that writes its verdicts and the issue's move, then raises, leaves
    neither; its ask stays on that comparison and the next pass finishes it."""
    comparison_id, _arms, issue = await _failed_measure(
        session, client, fake_catalogs, monkeypatch
    )
    measure = comparison_verdicts.measure_comparison
    wrote: list[bool] = []

    async def writes_then_fails(worker, owed_id) -> bool:
        """Run the real measure, note that it wrote verdict rows, then raise."""
        await measure(worker, owed_id)
        wrote.append(await _verdicts(worker, owed_id) != {})
        raise RuntimeError("fails after writing")

    _no_sweep(monkeypatch)
    monkeypatch.setattr(comparison_verdicts, "measure_comparison", writes_then_fails)
    assert await drain_comparison_asks(_worker(session)) == (True, True)

    assert wrote == [True]
    assert await _verdicts(session, comparison_id) == {}
    assert await _asks(session) == [([], [comparison_id])]
    await session.refresh(issue)
    assert issue.state == IssueState.OPEN

    monkeypatch.setattr(comparison_verdicts, "measure_comparison", measure)
    assert await drain_comparison_asks(_worker(session)) == (True, False)
    assert await _verdicts(session, comparison_id) != {}
    assert await _asks(session) == []
    await session.refresh(issue)
    assert issue.state == IssueState.RESOLVED


async def test_a_failed_comparison_lookup_leaves_an_ask_for_its_jobs(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A regrade whose comparison lookup fails keeps its job in an ask, and the worker
    brings the stale verdict to the regraded number."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    trials = await _land_arm(session, edit, [0.7, 0.8, 0.75])
    before = await _reward(session, comparison_id, edit[0])
    assert before.delta == pytest.approx(0.55)

    regrade = await _grading(session, edit[0], trials[0])
    _fail_once(monkeypatch, comparison_verdicts, "_comparisons_of")
    await _land(session, regrade, reward=0.25)

    assert await _asks(session) == [([regrade.job_id], [])]
    stale = await _reward(session, comparison_id, edit[0])
    assert stale.delta == pytest.approx(0.55)

    _no_sweep(monkeypatch)
    assert await drain_comparison_asks(_worker(session)) == (True, False)
    fresh = await _reward(session, comparison_id, edit[0])
    assert fresh.delta == pytest.approx(0.4)
    assert await _asks(session) == []


async def _awaiting_retry(session, client, fake_catalogs):
    """A comparison whose last edit job failed on a retryable reason nobody decided on:
    its id and arms."""
    comparison_id, (base, edit) = await _launched(
        client, session, fake_catalogs, tasks=2
    )
    await _land_arm(session, base, [0.2, 0.3])
    await _land(session, edit[0], reward=0.9)
    await _finish(session, edit[1], RunStatus.FAILED, **RETRYABLE)
    return comparison_id, (base, edit)


async def test_comparison_waits_for_its_retry_decision_and_ignores_unrelated_input(
    client, session, users, fake_catalogs
) -> None:
    """A last attempt awaiting its retry measures nothing and leaves no ask; its
    decision's commit leaves one, and an ask for another comparison writes nothing."""
    comparison_id, (_base, edit) = await _awaiting_retry(session, client, fake_catalogs)
    assert (await _asks(session), await _verdicts(session, comparison_id)) == ([], {})
    assert await drain_comparison_asks(_worker(session)) == (False, False)

    await ask_for_comparisons(session, comparison_ids=[UUID(int=7)])
    await session.commit()
    assert await drain_comparison_asks(_worker(session)) == (True, False)
    assert (await _asks(session), await _verdicts(session, comparison_id)) == ([], {})

    execution = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.job_id == edit[1].job_id
        )
    )
    execution.automatic_retry_decision = "replacement_refused"
    execution.automatic_retry_error = "capacity unavailable"
    execution.automatic_retry_evaluated_at = datetime.now(UTC)
    ask_at_commit(session, [edit[1].job_id])
    await session.commit()
    assert await _asks(session) == [([], [comparison_id])]

    assert await drain_comparison_asks(_worker(session)) == (True, False)
    row = await _reward(session, comparison_id, edit[0])
    assert (row.verdict, row.tasks) == (MeasuredVerdict.TOO_FEW, 1)
    assert await _asks(session) == []


async def test_cancelling_a_group_awaiting_a_retry_asks_for_its_comparison(
    client, session, users, fake_catalogs
) -> None:
    """A cancel settles a failed job awaiting its retry with no status change, so its
    commit asks for the comparison and the worker measures it."""
    comparison_id, (_base, edit) = await _awaiting_retry(session, client, fake_catalogs)
    assert await _asks(session) == []

    group = await _group_of(session, edit[1])
    cancelled = await client.post(
        f"/run-groups/{group.group_id}/cancel", headers=as_user(USER)
    )
    assert cancelled.status_code == 202, cancelled.text
    await session.commit()
    assert await _asks(session) == [([], [comparison_id])]

    assert await drain_comparison_asks(_worker(session)) == (True, False)
    row = await _reward(session, comparison_id, edit[0])
    assert (row.verdict, row.tasks) == (MeasuredVerdict.TOO_FEW, 1)
    assert await _asks(session) == []


async def test_an_ask_for_a_running_comparison_is_released_with_no_failure(
    client, session, users, fake_catalogs
) -> None:
    """A comparison with a job still going is not measured, and its ask is deleted so
    the worker rests no backoff on it."""
    comparison_id, (base, _edit) = await _launched(client, session, fake_catalogs)
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await ask_for_comparisons(session, comparison_ids=[comparison_id])
    await session.commit()

    assert await drain_comparison_asks(_worker(session)) == (True, False)
    assert (await _asks(session), await _verdicts(session, comparison_id)) == ([], {})


async def test_an_ask_present_before_the_worker_starts_is_finished_with_no_new_event(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """The ask a worker finds at start is measured by its first pass, with no notice
    sent after it."""
    comparison_id, _arms, _issue_row = await _failed_measure(
        session, client, fake_catalogs, monkeypatch
    )
    assert await _asks(session) == [([], [comparison_id])]
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(
        "ge_api.services.ask_consumer.worker_wakes", wakes, raising=True
    )
    stop, passed = asyncio.Event(), asyncio.Event()
    original = comparison_asks.drain_comparison_asks

    async def once(factory) -> tuple[bool, bool]:
        """Run the real pass, then stop the loop."""
        result = await original(factory)
        passed.set()
        stop.set()
        return result

    monkeypatch.setattr(comparison_asks, "drain_comparison_asks", once)
    await asyncio.wait_for(comparison_asks.comparison_asks(_worker(session), stop), 60)

    assert passed.is_set() and await _asks(session) == []
    assert await _verdicts(session, comparison_id) != {}


async def test_a_failing_ask_stays_and_the_ask_behind_it_finishes_with_one_backoff(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A pass whose first ask fails whole keeps it and measures the one behind it, which
    names another comparison; the consumer rests exactly 1.0 s, with no second pass."""
    comparison_id, _pair, _issue_row = await _failed_measure(
        session, client, fake_catalogs, monkeypatch
    )
    # The ask behind names another comparison, so it is not merged with the first.
    behind_comparison = uuid4()
    await ask_for_comparisons(session, comparison_ids=[behind_comparison])
    await session.commit()
    measure = _Measure(monkeypatch, set())
    failing, _behind = list(
        await session.scalars(
            sa.select(ComparisonAsk.ask_id).order_by(ComparisonAsk.ask_id)
        )
    )
    _fail_once(monkeypatch, comparison_verdicts, "_siblings")
    rests: list[float] = []
    passes: list[tuple[bool, bool]] = []
    drain = comparison_asks.drain_comparison_asks

    async def resting(stop: asyncio.Event, seconds: float) -> None:
        """Note the rest a failed pass asks for and end the loop."""
        rests.append(seconds)
        stop.set()

    async def counting(factory) -> tuple[bool, bool]:
        """Run the real pass and note what it reported."""
        passes.append(await drain(factory))
        return passes[-1]

    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(ask_consumer, "worker_wakes", wakes)
    monkeypatch.setattr(ask_consumer, "rest", resting)
    monkeypatch.setattr(comparison_asks, "drain_comparison_asks", counting)
    await asyncio.wait_for(
        comparison_asks.comparison_asks(_worker(session), asyncio.Event()), 60
    )

    assert passes == [(True, True)]
    assert rests == [1.0]
    assert list(await session.scalars(sa.select(ComparisonAsk.ask_id))) == [failing]
    assert measure.asked == [behind_comparison]
    assert await _verdicts(session, comparison_id) == {}


class _Measure:
    """`measure_comparison` noting each id asked, failing for the ids in `fails`."""

    def __init__(self, monkeypatch, fails: set[UUID]) -> None:
        """Stand in for the real measure, which runs for every id not in *fails*."""
        self.asked: list[UUID] = []
        self.fails = fails
        self._real = comparison_verdicts.measure_comparison
        monkeypatch.setattr(comparison_verdicts, "measure_comparison", self)

    async def __call__(self, session, comparison_id: UUID, **named) -> bool:
        """Note the comparison, then fail or measure it for real."""
        self.asked.append(comparison_id)
        if comparison_id in self.fails:
            raise RuntimeError("measure_comparison failed")
        return await self._real(session, comparison_id, **named)


async def test_a_measure_that_keeps_failing_leaves_one_ask_and_is_measured_once_a_pass(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Three score events of a comparison whose measure never succeeds leave one ask
    for it, and one worker pass measures it once, not once per event."""
    comparison_id, (base, _edit) = await _launched(client, session, fake_catalogs)
    measure = _Measure(monkeypatch, {comparison_id})
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    assert measure.asked == [comparison_id] * 3
    measure.asked.clear()

    assert await drain_comparison_asks(_worker(session)) == (True, True)

    asks = await _asks(session)
    assert (len(asks), len(measure.asked)) == (1, 1)
    assert asks == [([], [comparison_id])]


async def test_a_pass_that_measures_a_comparison_deletes_every_ask_it_merged(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Six asks left by a failing measure are all gone after the one pass that
    measures the comparison, and its verdicts are written."""
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    await _issue(session, comparison_id, base[0])
    measure = _Measure(monkeypatch, {comparison_id})
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, edit, [0.7, 0.8, 0.75])
    assert len(await _asks(session)) == 6
    measure.fails.clear()
    measure.asked.clear()

    assert await drain_comparison_asks(_worker(session)) == (True, False)

    assert await _asks(session) == []
    assert measure.asked == [comparison_id]
    assert await _verdicts(session, comparison_id) != {}


async def test_a_failed_merge_keeps_the_first_ask_naming_only_what_failed(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Of the asks merged for a failing comparison and one that has since been deleted,
    one ask stays: the first, naming the failing comparison and no other."""
    comparison_id, (base, _edit) = await _launched(client, session, fake_catalogs)
    gone = uuid4()
    measure = _Measure(monkeypatch, {comparison_id})
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await ask_for_comparisons(session, comparison_ids=[comparison_id, gone])
    await session.commit()
    first = await session.scalar(sa.select(sa.func.min(ComparisonAsk.ask_id)))
    measure.asked.clear()

    assert await drain_comparison_asks(_worker(session)) == (True, True)

    assert sorted(measure.asked) == sorted([comparison_id, gone])
    left = await session.execute(
        sa.select(
            ComparisonAsk.ask_id, ComparisonAsk.job_ids, ComparisonAsk.comparison_ids
        )
    )
    assert [(ask_id, list(jobs), list(named)) for ask_id, jobs, named in left] == [
        (first, [], [comparison_id])
    ]


async def test_an_ask_committed_while_the_worker_measures_is_kept_for_the_next_pass(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """An ask a second session commits after the worker locked its asks survives the
    worker's commit, and the next pass measures it."""
    factory, comparison_id, _issue_id, _jobs = await _committed_comparison(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    async with factory() as seed:
        for _ in range(2):
            await ask_for_comparisons(seed, comparison_ids=[comparison_id])
        await seed.commit()
        seed_ids = list(
            await seed.scalars(
                sa.select(ComparisonAsk.ask_id).order_by(ComparisonAsk.ask_id)
            )
        )
    async with factory() as worker, worker.begin():
        reached, release, _measured = await _holding(monkeypatch, worker)
        finishing = asyncio.create_task(finish_ask(worker, seed_ids[0]))
        await asyncio.wait_for(reached.wait(), 30)
        async with factory() as event:
            await ask_for_comparisons(event, comparison_ids=[comparison_id])
            await event.commit()
        release.set()
        assert await finishing is True
    async with factory() as check:
        left = list(await check.scalars(sa.select(ComparisonAsk.ask_id)))
    assert len(left) == 1
    assert left[0] not in seed_ids

    assert await drain_comparison_asks(factory) == (True, False)
    async with factory() as check:
        assert await _asks(check) == []


async def test_the_consumer_locks_every_family_a_drain_of_its_jobs_locks(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Each drain of a job of the comparison locks that task's family, and the worker's
    `measure_owed` locks that same set."""
    drained: set[tuple[str, str]] = set()
    owed: set[tuple[str, str]] = set()

    def watch(module, found: set[tuple[str, str]]) -> None:
        """Record the families *module* locks, then lock them."""
        original = module.lock_families

        async def watched(session, families) -> None:
            """Note the families, then lock them."""
            families = list(families)
            found.update(families)
            await original(session, families)

        monkeypatch.setattr(module, "lock_families", watched)

    watch(score_projection, drained)
    watch(comparison_verdicts, owed)
    comparison_id, (base, edit) = await _launched(client, session, fake_catalogs)
    await _land_arm(session, base, [0.2, 0.3, 0.1])
    await _land_arm(session, edit, [0.7, 0.8, 0.75])
    assert not owed

    assert await measure_owed(session, [], [comparison_id]) == []
    groups = await comparison_verdicts._siblings(session, comparison_id)
    assert drained and owed == drained == await run_families(session, groups)
    assert len(drained) == 3


async def _committed_launch(client, seed, fake_catalogs):
    """`_launched` with its fixtures committed first, so the API's sessions see them."""
    request = await _versioned_codex_launch(
        client, seed, fake_catalogs, enabled=True, count=3
    )
    await seed.commit()
    runs = [{"harness_versions": {"codex": version}} for version in VERSIONS[:2]]
    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(request, "verdicts", *runs),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    return UUID(created.json()["comparison_id"]), await _arms(seed, created)


async def _committed_comparison(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
):
    """A committed comparison with all but its last job landed: the session factory, the
    comparison id, the issue id and the edit arm's job ids."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        comparison_id, (base, edit) = await _committed_launch(
            client, seed, fake_catalogs
        )
        issue = await _issue(seed, comparison_id, base[0])
        issue_id, base_ids, edit_ids = (
            issue.issue_id,
            [job.job_id for job in base],
            [job.job_id for job in edit],
        )
    async with factory() as landing:
        await _land_ids(landing, base_ids, [0.2, 0.3, 0.1])
        await _land_ids(landing, edit_ids[:2], [0.7, 0.8])
    return factory, comparison_id, issue_id, edit_ids


async def _committed_failed_measure(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
):
    """`_failed_measure` on committed rows, so two worker connections see its ask: the
    same four values as `_committed_comparison`."""
    factory, comparison_id, issue_id, edit_ids = await _committed_comparison(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    async with factory() as landing:
        _fail_once(monkeypatch, comparison_verdicts, "measure_comparison")
        await _land_ids(landing, edit_ids[2:], [0.75])
    return factory, comparison_id, issue_id, edit_ids


async def _committed_refused_retry(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs, unmeasured=False
):
    """Commit a comparison whose last edit job failed retryably, its retry declined and
    its ask left, with no verdict rows when `unmeasured` (its first measure failed)."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        comparison_id, (base, edit) = await _committed_launch(
            client, seed, fake_catalogs
        )
        group_id = (await _group_of(seed, edit[2])).group_id
        base_ids, edit_ids = (
            [job.job_id for job in base],
            [job.job_id for job in edit],
        )
    async with factory() as landing:
        await _land_ids(landing, base_ids, [0.2, 0.3, 0.1])
        await _land_ids(landing, edit_ids[:2], [0.7, 0.8])
        await _finish(
            landing,
            await landing.get_one(JobSubmission, edit_ids[2]),
            RunStatus.FAILED,
            **RETRYABLE,
        )
        execution = await landing.scalar(
            sa.select(RunGroupAttemptExecution).where(
                RunGroupAttemptExecution.job_id == edit_ids[2]
            )
        )
        execution.automatic_retry_decision = "replacement_refused"
        execution.automatic_retry_error = "capacity unavailable"
        execution.automatic_retry_evaluated_at = datetime.now(UTC)
        ask_at_commit(landing, [edit_ids[2]])
        if unmeasured:
            _fail_once(monkeypatch, comparison_verdicts, "measure_comparison")
        await landing.commit()
    return factory, comparison_id, group_id


async def _land_ids(session, job_ids, rewards) -> None:
    """Land one trial per job id with the given rewards, each in its own commit."""
    for job_id, reward in zip(job_ids, rewards, strict=True):
        await _land(
            session, await session.get_one(JobSubmission, job_id), reward=reward
        )


async def test_operator_retry_rejects_an_undecided_automatic_failure(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """An uncancelled operator retry cannot decide the scheduler's failed job."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        _, (_base, edit) = await _committed_launch(client, seed, fake_catalogs)
        group = await _group_of(seed, edit[0])
        group_id, job_id = group.group_id, edit[0].job_id
        assert group.cancel_requested_at is None
        await _finish(seed, edit[0], RunStatus.FAILED, **RETRYABLE)
        execution = await seed.scalar(
            sa.select(RunGroupAttemptExecution).where(
                RunGroupAttemptExecution.job_id == job_id
            )
        )
        assert execution is not None and execution.automatic_retry_decision is None
        asks_before = await _asks(seed)
        requests_before = await seed.scalar(
            sa.select(sa.func.count()).select_from(RunGroupOperatorRetryRequest)
        )

    refused = await client.post(
        f"/run-groups/{group_id}/retry",
        json={"idempotency_key": "undecided-retry-guard", "max_replacements": 1},
        headers=as_user(USER),
    )
    assert refused.status_code == 409, refused.text
    async with factory() as check:
        execution = await check.scalar(
            sa.select(RunGroupAttemptExecution).where(
                RunGroupAttemptExecution.job_id == job_id
            )
        )
        assert execution is not None
        assert execution.automatic_retry_decision is None
        assert execution.automatic_retry_error is None
        assert await _asks(check) == asks_before
        assert (
            await check.scalar(
                sa.select(sa.func.count()).select_from(RunGroupOperatorRetryRequest)
            )
            == requests_before
        )


async def _holding(monkeypatch, holder):
    """Pause *holder*'s measure after the worker has locked the families, once."""
    reached, release = asyncio.Event(), asyncio.Event()
    original = comparison_verdicts.measure_comparison
    measured: list[AsyncSession] = []

    async def paused(session, comparison_id, **named):
        """Wait where the worker holds its ask and families; other sessions go on."""
        measured.append(session)
        if session is holder:
            reached.set()
            await release.wait()
        return await original(session, comparison_id, **named)

    monkeypatch.setattr(comparison_verdicts, "measure_comparison", paused)
    return reached, release, measured


@pytest.mark.parametrize("extra_asks", [0, 2])
async def test_two_workers_of_one_comparison_ask_measure_it_once(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs, extra_asks
) -> None:
    """A second worker, starting from the comparison's last ask, waits on the asks the
    first holds, finds them deleted and measures nothing, so the issue moves once."""
    factory, comparison_id, issue_id, _jobs = await _committed_failed_measure(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    async with factory() as probe:
        for _ in range(extra_asks):
            await ask_for_comparisons(probe, comparison_ids=[comparison_id])
        await probe.commit()
        # Review finding shown invalid (PR 2761): this test inserts the extra asks, so
        # extra_asks=2 always has distinct ids; locking only the selected ask fails it,
        # which it could not if both workers shared one ask.
        ask_ids = list(
            await probe.scalars(
                sa.select(ComparisonAsk.ask_id).order_by(ComparisonAsk.ask_id)
            )
        )
    with _deadlocks(isolated_engine) as deadlocks:
        async with factory() as first, factory() as second, factory() as observer:
            reached, release, measured = await _holding(monkeypatch, first)
            pid = await second.scalar(sa.text("SELECT pg_backend_pid()"))

            async def finish(session, ask_id) -> None:
                """Finish the ask as the worker does and commit."""
                async with session.begin_nested():
                    await finish_ask(session, ask_id)
                await session.commit()

            await _cross(
                lambda: finish(first, ask_ids[0]),
                lambda: finish(second, ask_ids[-1]),
                reached,
                release,
                observer,
                pid,
            )
            assert not deadlocks, deadlocks
    assert measured == [first]
    async with factory() as check:
        assert await _asks(check) == []
        assert (await _verdicts(check, comparison_id)) != {}
        issue = await check.get_one(ImprovementIssue, issue_id)
        assert issue.state == IssueState.RESOLVED


async def test_the_worker_and_a_score_drain_of_one_comparison_finish_without_deadlock(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """The worker holds the comparison's families while a regrade's drain waits on them:
    neither deadlocks nor breaks the lock order, and both commit."""
    factory, comparison_id, _issue_id, edit_ids = await _committed_failed_measure(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    async with factory() as seed:
        job = await seed.get_one(JobSubmission, edit_ids[0])
        trial = await _trial(seed, job, reward=0.7)
        regrade = await _grading(seed, job, trial)
        await seed.commit()
    async with factory() as probe:
        (ask_id,) = await probe.scalars(sa.select(ComparisonAsk.ask_id))
    with _deadlocks(isolated_engine) as deadlocks:
        async with factory() as worker, factory() as drain, factory() as observer:
            reached, release, _measured = await _holding(monkeypatch, worker)
            pid = await drain.scalar(sa.text("SELECT pg_backend_pid()"))

            async def finish() -> None:
                """Finish the ask as the worker does and commit."""
                async with worker.begin_nested():
                    await finish_ask(worker, ask_id)
                await worker.commit()

            async def regrade_lands() -> None:
                """Land the regrade, whose drain needs the worker's families."""
                await _land(
                    drain,
                    await drain.get_one(JobSubmission, regrade.job_id),
                    reward=0.25,
                )

            await _cross(finish, regrade_lands, reached, release, observer, pid)
            assert not deadlocks, deadlocks
    async with factory() as check:
        assert await _asks(check) == []
        rows = await check.scalars(
            sa.select(ComparisonVerdict).where(
                ComparisonVerdict.comparison_id == comparison_id
            )
        )
        assert list(rows)


async def test_the_operator_retry_and_the_worker_finish_one_comparison_without_deadlock(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """The operator retry locks a group row, then its replacement's families at commit;
    the worker takes the group first, so its verdict insert and the retry commit."""
    factory, comparison_id, group_id = await _committed_refused_retry(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    async with factory() as probe:
        (ask_id,) = await probe.scalars(sa.select(ComparisonAsk.ask_id))
    retried: list[OperatorRetryResult] = []
    with _deadlocks(isolated_engine) as deadlocks:
        async with factory() as worker, factory() as retry, factory() as observer:
            reached, release, _measured = await _holding(monkeypatch, worker)
            pid = await retry.scalar(sa.text("SELECT pg_backend_pid()"))

            async def finish() -> None:
                """Finish the ask as the worker does and commit."""
                async with worker.begin_nested():
                    await finish_ask(worker, ask_id)
                await worker.commit()

            async def retries() -> None:
                """Press Retry on the failed group as the operator does, and commit."""
                retried.append(
                    await retry_run_group_failures(
                        retry,
                        group_id,
                        Principal(user_id=USER, role=Role.CONTRIBUTOR),
                        meter=api_app.state.services.meter,
                        idempotency_key="operator-retry",
                        reason_codes=None,
                        max_replacements=1,
                        now=datetime.now(UTC),
                        may_spend_owner_keys=True,
                    )
                )
                await retry.commit()

            await _cross(finish, retries, reached, release, observer, pid)
        assert not deadlocks, deadlocks
    assert [(r.created_count, r.skipped_count) for r in retried] == [(1, 0)]
    async with factory() as check:
        assert await _asks(check) == []
        rows = await check.scalars(
            sa.select(ComparisonVerdict).where(
                ComparisonVerdict.comparison_id == comparison_id
            )
        )
        assert list(rows)


async def _regrade_crossing_retry(
    client,
    api_app,
    isolated_engine,
    monkeypatch,
    fake_catalogs,
    unmeasured,
    partial=False,
):
    """A regrade's drain follows the comparison while the operator's retry holds its
    failed group (`partial`: one measure dropped first); returns ids and times."""
    factory, comparison_id, group_id = await _committed_refused_retry(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs, unmeasured
    )
    async with factory() as seed:
        failed_task = await seed.scalar(
            sa.select(JobSubmission.task_id)
            .join(
                RunGroupAttemptExecution,
                RunGroupAttemptExecution.job_id == JobSubmission.job_id,
            )
            .where(
                RunGroupAttemptExecution.group_id == group_id,
                JobSubmission.status == RunStatus.FAILED,
            )
        )
        job = (
            await seed.scalars(
                sa.select(JobSubmission).where(
                    JobSubmission.task_id == failed_task,
                    JobSubmission.status == RunStatus.SUCCEEDED,
                )
            )
        ).one()
        regrade = await _grading(seed, job, await _trial(seed, job, reward=0.7))
        await seed.commit()
        # That commit's drain measured the comparison, or failed to when `unmeasured`.
        if partial:
            # A deploy added a measure: the last one's rows are the ones not yet stored.
            dropped = comparison_verdicts.VERDICT_MEASURES[-1].key
            await seed.execute(
                sa.delete(ComparisonVerdict).where(
                    ComparisonVerdict.comparison_id == comparison_id,
                    ComparisonVerdict.measure == dropped,
                )
            )
            await seed.commit()
        rows = await _verdicts(seed, comparison_id)
        shown = {key: row.computed_at for key, row in rows.items()}
        assert bool(shown) is not unmeasured
    retried: list[OperatorRetryResult] = []
    with _deadlocks(isolated_engine) as deadlocks:
        async with factory() as drain, factory() as retry, factory() as observer:
            reached, release = _pause_follow(monkeypatch, drain)
            pid = await retry.scalar(sa.text("SELECT pg_backend_pid()"))

            async def regrade_lands() -> None:
                """Land the regrade; its commit drains the family, then follows the
                comparison."""
                await _land(
                    drain,
                    await drain.get_one(JobSubmission, regrade.job_id),
                    reward=0.25,
                )

            async def retries() -> None:
                """Press Retry on the failed group as the operator does, and commit."""
                retried.append(
                    await retry_run_group_failures(
                        retry,
                        group_id,
                        Principal(user_id=USER, role=Role.CONTRIBUTOR),
                        meter=api_app.state.services.meter,
                        idempotency_key="operator-retry",
                        reason_codes=None,
                        max_replacements=1,
                        now=datetime.now(UTC),
                        may_spend_owner_keys=True,
                    )
                )
                await retry.commit()

            await _cross(regrade_lands, retries, reached, release, observer, pid)
        assert not deadlocks, deadlocks
    assert [(r.created_count, r.skipped_count) for r in retried] == [(1, 0)]
    return factory, comparison_id, group_id, shown


async def test_a_regrade_drain_and_the_operator_retry_finish_without_deadlock(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """A regrade's drain holds a family and would key-share the group the operator retry
    holds while wanting it: it fails at once, and the verdict follows the retry."""
    factory, comparison_id, group_id, shown = await _regrade_crossing_retry(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs, unmeasured=True
    )
    assert not shown
    async with factory() as check:
        assert await _verdicts(check, comparison_id) == {}
        # The seed's settled ask, the setup commit's failed measure, the refused insert.
        assert await _asks(check) == [([], [comparison_id])] * 3
    # The retry's job is still going: the pass measures nothing and keeps no ask.
    assert await drain_comparison_asks(factory) == (True, False)
    async with factory() as check:
        assert await _verdicts(check, comparison_id) == {}
        assert await _asks(check) == []
    async with factory() as landing:
        replacement = (
            await landing.scalars(
                sa.select(JobSubmission)
                .join(
                    RunGroupAttemptExecution,
                    RunGroupAttemptExecution.job_id == JobSubmission.job_id,
                )
                .where(
                    RunGroupAttemptExecution.group_id == group_id,
                    JobSubmission.status.not_in(
                        (RunStatus.FAILED, RunStatus.SUCCEEDED)
                    ),
                )
            )
        ).one()
        # Settling it is the next score event: its drain writes the verdict rows.
        await _land(landing, replacement, reward=0.9)
    async with factory() as check:
        assert set(await _verdicts(check, comparison_id)) == {
            (group_id, measure.key) for measure in comparison_verdicts.VERDICT_MEASURES
        }
        assert await _asks(check) == []


async def test_a_regrade_drain_measures_in_place_while_the_operator_retry_holds_a_group(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """With every key stored the drain's upsert checks no group, so the retry's hold
    neither refuses it nor costs the verdict rows shown."""
    factory, comparison_id, _group_id, shown = await _regrade_crossing_retry(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs, unmeasured=False
    )
    async with factory() as check:
        stored = await _verdicts(check, comparison_id)
        assert set(stored) == set(shown)
        assert all(stored[key].computed_at > shown[key] for key in shown)
        assert await _asks(check) == [([], [comparison_id])]


async def test_a_drain_with_a_new_measure_fails_at_once_beside_the_operator_retry(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """One measure's rows are not stored, so the upsert would check the group the retry
    holds: the drain fails at once, drops the stale rows and leaves an ask."""
    factory, comparison_id, _group_id, shown = await _regrade_crossing_retry(
        client,
        api_app,
        isolated_engine,
        monkeypatch,
        fake_catalogs,
        unmeasured=False,
        partial=True,
    )
    assert shown
    async with factory() as check:
        assert await _verdicts(check, comparison_id) == {}
        # The seed's settled ask and the refused insert's.
        assert await _asks(check) == [([], [comparison_id])] * 2


async def test_the_worker_locks_its_families_before_it_measures_and_reports_the_hold(
    client, session, users, fake_catalogs, monkeypatch, record_property
) -> None:
    """The worker takes the families before its first measure; the seconds between that
    lock and the pass's end are recorded as `worker_family_hold_seconds`."""
    _comparison, _arms, _issue_row = await _failed_measure(
        session, client, fake_catalogs, monkeypatch
    )
    events: list[tuple[str, float]] = []
    lock, measure = (
        comparison_verdicts.lock_families,
        comparison_verdicts.measure_comparison,
    )

    async def locked(session, families) -> None:
        """Take the families, then note when they were held."""
        await lock(session, families)
        events.append(("locked", time.perf_counter()))

    async def measured(session, comparison_id):
        """Note the measure's start, then run it."""
        events.append(("measure", time.perf_counter()))
        return await measure(session, comparison_id)

    monkeypatch.setattr(comparison_verdicts, "lock_families", locked)
    monkeypatch.setattr(comparison_verdicts, "measure_comparison", measured)
    assert await drain_comparison_asks(_worker(session)) == (True, False)
    ended = time.perf_counter()

    assert [name for name, _at in events] == ["locked", "measure"]
    record_property("worker_family_hold_seconds", f"{ended - events[0][1]:.4f}")


async def _listening(isolated_engine, monkeypatch):
    """The consumer's wake, fed by a real listener on the test database and in sync:
    the wake and the listener."""
    wakes = WorkerWakes()
    monkeypatch.setattr(ask_consumer, "worker_wakes", wakes)
    listener = TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False),
        channels={LIVE_CHANNEL: wakes.receive},
        on_reconnect=(wakes.resync,),
        on_disconnect=(wakes.disconnect,),
    )
    await listener.start()
    assert listener.connected
    wakes.resync()
    return wakes, listener


async def test_a_committed_ask_wakes_the_consumer_and_measures_the_comparison(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """The ask's trigger reaches the running consumer through a real listener, and its
    pass measures the comparison whose last measure failed."""
    factory, comparison_id, issue_id, edit_ids = await _committed_comparison(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    _wakes, listener = await _listening(isolated_engine, monkeypatch)
    stop, idle, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    drain = comparison_asks.drain_comparison_asks

    async def draining(factory_):
        """Report the empty start pass and the pass that served an ask."""
        result = await drain(factory_)
        if result == (True, False):
            finished.set()
        elif result == (False, False):
            idle.set()
        return result

    monkeypatch.setattr(comparison_asks, "drain_comparison_asks", draining)
    running = asyncio.create_task(comparison_asks.comparison_asks(factory, stop))
    try:
        # Scored after the start pass found nothing, so only the trigger can serve it.
        await asyncio.wait_for(idle.wait(), WAKE_DEADLINE_SECONDS)
        _fail_once(monkeypatch, comparison_verdicts, "measure_comparison")
        async with factory() as landing:
            await _land_ids(landing, edit_ids[2:], [0.75])
        await asyncio.wait_for(finished.wait(), WAKE_DEADLINE_SECONDS)
        async with factory() as check:
            assert await _asks(check) == []
            assert await _verdicts(check, comparison_id) != {}
            issue = await check.get_one(ImprovementIssue, issue_id)
            assert issue.state == IssueState.RESOLVED
    finally:
        stop.set()
        await asyncio.wait_for(running, 3)
        await listener.close()


async def test_a_failing_comparison_is_narrowed_in_place_with_no_wake_and_one_rest(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """The ask trigger fires on insert only, so narrowing an ask to its failed one wakes
    nothing; the good verdict commits and the consumer rests exactly 1.0 s."""
    factory, comparison_id, issue_id, _jobs = await _committed_failed_measure(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    failing, sentinel_subject = UUID(int=7), "queue:wake-test-sentinel"
    async with factory() as setup, setup.begin():
        await setup.execute(sa.delete(ComparisonAsk))
        await ask_for_comparisons(setup, comparison_ids=[failing, comparison_id])
        ask_id = await setup.scalar(sa.select(ComparisonAsk.ask_id))
    measure = comparison_verdicts.measure_comparison
    drain = comparison_asks.drain_comparison_asks
    rests: list[float] = []
    passes: list[tuple[bool, bool]] = []

    async def poisoned(session, owed_id) -> bool:
        """Fail for the one comparison, measure the others as written."""
        if owed_id == failing:
            raise RuntimeError("measure failed")
        return await measure(session, owed_id)

    async def resting(stop: asyncio.Event, seconds: float) -> None:
        """Note the rest a failed pass asks for and end the loop."""
        rests.append(seconds)
        stop.set()

    async def counting(factory_) -> tuple[bool, bool]:
        """Run the real pass and note what it reported."""
        passes.append(await drain(factory_))
        return passes[-1]

    monkeypatch.setattr(comparison_verdicts, "measure_comparison", poisoned)
    monkeypatch.setattr(ask_consumer, "rest", resting)
    monkeypatch.setattr(comparison_asks, "drain_comparison_asks", counting)
    wakes, listener = await _listening(isolated_engine, monkeypatch)
    try:
        with (
            wakes.subscription([comparison_asks.COMPARISON_SUBJECT]) as woke,
            wakes.subscription([sentinel_subject]) as sentinel,
        ):
            await asyncio.wait_for(
                comparison_asks.comparison_asks(factory, asyncio.Event()), 60
            )
            # Notices reach the listener in commit order, so the sentinel's arrival
            # means the narrowing's notice, had it sent one, has already been seen.
            async with factory() as notifier, notifier.begin():
                await notifier.execute(
                    sa.select(sa.func.pg_notify(LIVE_CHANNEL, sentinel_subject))
                )
            await asyncio.wait_for(sentinel.wait(), WAKE_DEADLINE_SECONDS)
            assert not woke.is_set()
    finally:
        await listener.close()

    async with factory() as check:
        assert await _verdicts(check, comparison_id) != {}
        assert await _asks(check) == [([], [failing])]
        assert await check.scalar(sa.select(ComparisonAsk.ask_id)) == ask_id
        issue = await check.get_one(ImprovementIssue, issue_id)
        assert issue.state == IssueState.RESOLVED
    assert (passes, rests) == ([(True, True)], [1.0])

    monkeypatch.setattr(comparison_verdicts, "measure_comparison", measure)
    assert await drain_comparison_asks(factory) == (True, False)
    async with factory() as check:
        assert await _asks(check) == []
