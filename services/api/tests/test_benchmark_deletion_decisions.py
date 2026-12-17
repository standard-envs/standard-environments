"""Mock benchmark deletion decisions and operation order; no real deletion."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import ADMIN, OWNER
from selected_reads_support import Reads, asked, bound

from ge_api.db.tables import CustomBenchmark, JobSubmission, RunGroup
from ge_api.db.tables.run_purges import RunPurge
from ge_api.db.tables.skill_refinements import SkillActivation
from ge_api.services import benchmark_deletion as deletion
from ge_api.services import campaigns, canonical_task_counts, owned_run_deletion
from ge_api.services.run_purge import PreviewExpired
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

NOW = datetime(2026, 12, 8, tzinfo=UTC)
STRANGER = Principal(user_id="other", role=Role.CONTRIBUTOR)


class FixedDatetime(datetime):
    """A clock fixed for the abandonment threshold and deletion fence tests."""

    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        """Return the same instant for every read."""
        return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)


def benchmark_row(*, public: bool = False) -> Any:
    """A benchmark with its stored ownership, publication and deletion fields."""
    row = Mock(spec=CustomBenchmark)
    row.benchmark_id = uuid4()
    row.owner_id = OWNER.user_id
    row.visibility = "public" if public else "private"
    row.published_at = NOW - timedelta(days=1) if public else None
    row.archived_at = None
    row.deletion_started_at = None
    row.updated_at = NOW - timedelta(days=2)
    return row


def attach(
    trace: Mock, owner: Any, name: str, op: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Record an awaited boundary on the shared trace."""
    trace.attach_mock(op, name)
    monkeypatch.setattr(owner, name, op)


@pytest.mark.parametrize("offset", [None, -1, 1])
async def test_last_activity_uses_later_edit_or_run(offset: int | None) -> None:
    """The benchmark remains active until its newest edit or run."""
    row = benchmark_row()
    newest = None if offset is None else row.updated_at + timedelta(days=offset)
    session = Reads({("max",): [newest]})

    result = await deletion.last_activity(session, row)

    assert result == (row.updated_at if offset is None or offset < 0 else newest)
    (query,) = session.asked[("max",)]
    assert bound(query) == [row.benchmark_id]


@pytest.mark.parametrize(
    ("public", "principal", "idle_days", "expected"),
    [
        (False, OWNER, 0, True),
        (False, STRANGER, 90, False),
        (False, ADMIN, 30, False),
        (False, ADMIN, 31, True),
        (True, OWNER, 90, False),
        (True, ADMIN, 0, True),
    ],
)
def test_delete_permission_requires_owner_or_idle_admin_unless_published(
    monkeypatch: pytest.MonkeyPatch,
    public: bool,
    principal: Principal,
    idle_days: int,
    expected: bool,
) -> None:
    """Private abandonment uses a strict thirty-day boundary; public is admin-only."""
    monkeypatch.setattr(deletion, "datetime", FixedDatetime)
    assert (
        deletion.can_delete(
            principal, benchmark_row(public=public), NOW - timedelta(days=idle_days)
        )
        is expected
    )


@pytest.mark.parametrize("lock", [True, False], ids=["locked", "unlocked"])
@pytest.mark.parametrize(
    ("kind", "principal", "error"),
    [
        ("missing", OWNER, deletion.CustomBenchmarkNotFound),
        ("private", STRANGER, deletion.CustomBenchmarkNotFound),
        ("public", OWNER, deletion.CustomBenchmarkConflict),
    ],
)
async def test_deletable_refusals_do_not_check_pins(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    principal: Principal,
    error: type[Exception],
    lock: bool,
) -> None:
    """A missing/refused row stops before checking unrelated pins, and the unlocked
    check refuses the same callers from a fresh read that locks nothing (STA-900)."""
    row = benchmark_row(public=kind == "public")
    session = Reads(
        {
            ("CustomBenchmark",): [None if kind == "missing" else row],
            ("max",): [None],
        }
    )
    skills, reports = AsyncMock(), AsyncMock()
    monkeypatch.setattr(deletion, "_refuse_pinned_skills", skills)
    monkeypatch.setattr(deletion, "_refuse_pinned_reports", reports)

    with pytest.raises(error):
        await deletion._deletable(session, principal, row.benchmark_id, lock=lock)

    (query,) = session.asked[("CustomBenchmark",)]
    assert bound(query) == [row.benchmark_id]
    assert (query._for_update_arg is not None) is lock
    assert query.get_execution_options()["populate_existing"] is True
    skills.assert_not_awaited()
    reports.assert_not_awaited()


async def test_unlocked_deletable_allows_from_a_fresh_read_and_locks_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The unlocked check passes a caller the rule allows from a fresh, unlocked read,
    leaving the reference guards, which lock rows, to the locked check (STA-900)."""
    row = benchmark_row()
    newest = NOW - timedelta(hours=1)
    session = Reads({("CustomBenchmark",): [row], ("max",): [newest]})
    skills, reports = AsyncMock(), AsyncMock()
    monkeypatch.setattr(deletion, "_refuse_pinned_skills", skills)
    monkeypatch.setattr(deletion, "_refuse_pinned_reports", reports)

    result = await deletion._deletable(session, OWNER, row.benchmark_id, lock=False)

    assert result == (row, newest)
    (query,) = session.asked[("CustomBenchmark",)]
    assert query._for_update_arg is None
    assert query.get_execution_options()["populate_existing"] is True
    skills.assert_not_awaited()
    reports.assert_not_awaited()


@pytest.mark.parametrize("no_key_update", [False, True])
async def test_deletable_checks_pins_after_fresh_row_and_activity(
    monkeypatch: pytest.MonkeyPatch, no_key_update: bool
) -> None:
    """The locked read uses the caller's mode, then both reference guards."""
    row = benchmark_row()
    newest = NOW - timedelta(hours=1)
    session = Reads({("CustomBenchmark",): [row], ("max",): [newest]})
    trace = Mock()
    attach(trace, session, "scalar", AsyncMock(wraps=session.scalar), monkeypatch)
    attach(trace, deletion, "_refuse_pinned_skills", AsyncMock(), monkeypatch)
    attach(trace, deletion, "_refuse_pinned_reports", AsyncMock(), monkeypatch)

    result = await deletion._deletable(
        session, OWNER, row.benchmark_id, for_no_key_update=no_key_update
    )

    assert result == (row, newest)
    assert [entry[0] for entry in trace.mock_calls] == [
        "scalar",
        "scalar",
        "_refuse_pinned_skills",
        "_refuse_pinned_reports",
    ]
    trace._refuse_pinned_skills.assert_awaited_once_with(session, row.benchmark_id)
    trace._refuse_pinned_reports.assert_awaited_once_with(session, row.benchmark_id)
    (query,) = session.asked[("CustomBenchmark",)]
    assert query._for_update_arg.read is False
    assert query._for_update_arg.key_share is no_key_update


class ReportReads(Reads):
    """Return reference counts by the source relation actually queried."""

    def __init__(
        self, benchmark: UUID, comparisons: int, followups: int, saved: bool
    ) -> None:
        """Each reference kind is a separately stored answer."""
        super().__init__({})
        self.benchmark = benchmark
        self.comparisons = comparisons
        self.followups = followups
        self.saved = saved

    async def scalar(self, statement: Any) -> Any:
        """Match a comparison, follow-up or source existence read."""
        key, _ = asked(statement)
        self.asked[key].append(statement)
        assert self.benchmark in bound(statement)
        if key == ("_no_label",):
            return self.saved
        assert key == ("count",)
        fields = {
            node.key
            for node in sa.sql.visitors.iterate(statement.whereclause)
            if isinstance(node, sa.Column)
        }
        if "baseline_analysis_id" in fields:
            return self.comparisons
        assert "previous_analysis_id" in fields
        return self.followups


@pytest.mark.parametrize(
    ("comparisons", "followups", "saved", "message"),
    [
        (2, 1, True, "saved analysis comparisons"),
        (0, 3, True, "saved analysis follow-ups"),
        (0, 0, True, "saved analyses prevent"),
        (0, 0, False, None),
    ],
)
async def test_analysis_pins_checked_after_locks(
    monkeypatch: pytest.MonkeyPatch,
    comparisons: int,
    followups: int,
    saved: bool,
    message: str | None,
) -> None:
    """The source groups and reports lock before references can refuse deletion."""
    benchmark = uuid4()
    session = ReportReads(benchmark, comparisons, followups, saved)
    trace = Mock()
    attach(trace, session, "execute", AsyncMock(wraps=session.execute), monkeypatch)
    attach(trace, session, "scalar", AsyncMock(wraps=session.scalar), monkeypatch)

    if message:
        with pytest.raises(deletion.CustomBenchmarkConflict, match=message):
            await deletion._refuse_pinned_reports(session, benchmark)
    else:
        await deletion._refuse_pinned_reports(session, benchmark)

    names = [entry[0] for entry in trace.mock_calls]
    assert names == ["execute", "execute", "scalar", "scalar"] + (
        [] if comparisons or followups else ["scalar"]
    )
    group, report = [args.args[0] for args in trace.execute.await_args_list]
    assert asked(group)[0] == ("group_id",)
    assert asked(report)[0] == ("analysis_id",)
    for statement, key in [(group, "group_id"), (report, "analysis_id")]:
        assert statement._for_update_arg is not None
        assert tuple(col.key for col in statement._order_by_clauses) == (key,)
        assert benchmark in bound(statement)


@pytest.mark.parametrize("kind", ["none", "pending", "active", "rollback", "reset"])
async def test_skill_pins_follow_active_rollback_chain(
    kind: str,
) -> None:
    """Only queued refinements or reachable activation revisions keep their source."""
    benchmark, refinement, current = (uuid4() for _ in range(3))
    activation = Mock(spec=SkillActivation)
    activation.refinement_id = refinement if kind == "active" else current
    activation.history = (
        [
            {
                "decision": "activate",
                "refinement_id": str(current),
                "previous_id": str(refinement),
            }
        ]
        if kind in ("rollback", "reset")
        else []
    )
    if kind == "reset":
        activation.history.append({"decision": "reset"})
    session = Reads(
        {
            ("refinement_id",): [[] if kind == "none" else [refinement]],
            ("analysis_id",): [uuid4() if kind == "pending" else None],
            ("SkillActivation",): [[activation]],
        }
    )

    if kind in ("pending", "active", "rollback"):
        message = (
            "running refinement" if kind == "pending" else "Roll back the active skill"
        )
        with pytest.raises(deletion.CustomBenchmarkConflict, match=message):
            await deletion._refuse_pinned_skills(session, benchmark)
    else:
        await deletion._refuse_pinned_skills(session, benchmark)

    (read,) = session.asked[("refinement_id",)]
    assert bound(read) == [benchmark]
    if kind == "none":
        assert set(session.asked) == {("refinement_id",)}
    else:
        (queued,) = session.asked[("analysis_id",)]
        assert [refinement] in bound(queued)
        assert "queued" in bound(queued)
        assert (("SkillActivation",) in session.asked) is (kind != "pending")


def job_row(status: RunStatus) -> Any:
    """A stored, not-yet-purged job returned by the deletion preview."""
    job = Mock(spec=JobSubmission)
    job.job_id = uuid4()
    job.status = status
    job.purged_at = None
    return job


async def test_preview_freezes_only_finished_runs_and_reports_all_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The preview separates frozen, later, running and held-back jobs, and takes no
    review key: writers keep going until a confirm starts the deletion."""
    row = benchmark_row()
    jobs = [
        job_row(status)
        for status in (
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
            RunStatus.SUCCEEDED,
            RunStatus.RUNNING,
        )
    ]
    session = Reads(
        {("JobSubmission",): [jobs], ("submitted_by",): [["editor", "admin"]]}
    )
    trace = Mock()
    attach(
        trace,
        deletion,
        "_deletable",
        AsyncMock(return_value=(row, row.updated_at)),
        monkeypatch,
    )
    attach(trace, session, "scalars", AsyncMock(wraps=session.scalars), monkeypatch)
    attach(
        trace,
        deletion,
        "freeze_deletable_runs",
        AsyncMock(return_value=("preview", NOW, [jobs[0].job_id, jobs[1].job_id], 3)),
        monkeypatch,
    )
    attach(trace, session, "commit", AsyncMock(wraps=session.commit), monkeypatch)
    attach(trace, deletion, "lock_benchmark_reviews", AsyncMock(), monkeypatch)

    preview = await deletion.preview_benchmark_deletion(
        session, OWNER, row.benchmark_id
    )

    assert preview == deletion.BenchmarkDeletionPreview(
        "preview", NOW, 2, 1, 1, 1, row.updated_at
    )
    assert [entry[0] for entry in trace.mock_calls] == [
        "_deletable",
        "scalars",
        "scalars",
        "freeze_deletable_runs",
        "commit",
    ]
    trace._deletable.assert_awaited_once_with(session, OWNER, row.benchmark_id)
    trace.freeze_deletable_runs.assert_awaited_once_with(
        session,
        row.owner_id,
        [job.job_id for job in jobs[:4]],
        submitters={row.owner_id, "editor", "admin"},
    )
    for statement in (
        session.asked[("JobSubmission",)][0],
        session.asked[("submitted_by",)][0],
    ):
        assert row.benchmark_id in bound(statement)


class DeleteReads(Reads):
    """A mock deletion session; the row delete records the passed identity."""

    def __init__(
        self, answers: dict[tuple[str, ...], list[Any]], **kwargs: Any
    ) -> None:
        """Queue only the selected rows and keep deleted objects."""
        super().__init__(answers, **kwargs)
        self.deleted: list[Any] = []

    async def delete(self, row: CustomBenchmark) -> None:
        """Record a row deletion without touching storage."""
        self.deleted.append(row)


def deletion_case(
    monkeypatch: pytest.MonkeyPatch,
    *,
    public: bool = False,
    remaining: bool = False,
    recheck: Exception | None = None,
    gone: bool = False,
    qa_rows: list[tuple[UUID, int, str]] | None = None,
    owner: bool = True,
    purge: bool = True,
) -> SimpleNamespace:
    """Mock each external purge boundary; use keyed reads for stored identities. With
    *purge* false the actual `delete_owned_runs` runs; *owner* false finds no row."""
    row = benchmark_row(public=public)
    principal = ADMIN if public else OWNER
    finished, failed = uuid4(), uuid4()
    groups = [Mock(spec=RunGroup), Mock(spec=RunGroup)]
    for group in groups:
        group.group_id = uuid4()
        group.custom_benchmark_id = row.benchmark_id
    unpurged = [job_row(RunStatus.FAILED)] if remaining else []
    session = DeleteReads(
        {
            ("owner_id",): [row.owner_id if owner else None],
            ("submitted_by",): [["editor"]],
            ("job_id",): [[finished, failed]],
            ("RunGroup",): [groups],
            ("JobSubmission",): [unpurged],
            ("delete", "TaskQaSession"): [qa_rows or []],
        },
        gets={} if gone else {(CustomBenchmark, row.benchmark_id): row},
    )
    trace = Mock()
    held = {("acme", "alpha")}
    for name in (
        "scalar",
        "scalars",
        "execute",
        "delete",
        "flush",
        "commit",
        "rollback",
        "get",
    ):
        attach(
            trace, session, name, AsyncMock(wraps=getattr(session, name)), monkeypatch
        )
    mocks = {
        "preview_job_ids": AsyncMock(return_value=[finished, failed]),
        "lock_job_identities": AsyncMock(return_value=held),
        "_deletable": AsyncMock(
            side_effect=[
                (row, row.updated_at),
                (row, row.updated_at),
                (row, row.updated_at),
                recheck if recheck else (row, row.updated_at),
            ]
        ),
        "drop_benchmark_board_keys": AsyncMock(),
        "publication_changed": AsyncMock(),
        "close_listing": AsyncMock(),
        "delete_owned_runs": AsyncMock(
            return_value={
                "deleted_job_ids": [str(finished)],
                "failed_job_ids": [str(failed)],
            }
        ),
        "store_benchmark_board_keys": AsyncMock(),
        "lock_benchmark_reviews": AsyncMock(),
        "request_group_cancel": AsyncMock(),
        "lock_owners": AsyncMock(),
    }
    if not purge:
        del mocks["delete_owned_runs"]
    for name, op in mocks.items():
        attach(trace, deletion, name, op, monkeypatch)
    attach(
        trace, canonical_task_counts, "lock_benchmark_writes", AsyncMock(), monkeypatch
    )
    attach(
        trace,
        canonical_task_counts,
        "queue_benchmark_families",
        AsyncMock(),
        monkeypatch,
    )
    attach(trace, campaigns, "end_benchmark_campaigns", AsyncMock(), monkeypatch)
    monkeypatch.setattr(deletion, "datetime", FixedDatetime)
    return SimpleNamespace(
        row=row,
        principal=principal,
        session=session,
        trace=trace,
        held=held,
        finished=finished,
        failed=failed,
        groups=groups,
        relay=object(),
        data_root=Path("not-opened"),
    )


async def confirm(case: SimpleNamespace) -> deletion.BenchmarkDeletionResult:
    """Run the actual deletion decision and check admission's exact arguments."""
    result = await deletion.delete_benchmark(
        case.session,
        case.principal,
        case.row.benchmark_id,
        "preview",
        live_relay_store=case.relay,
        data_root=case.data_root,
    )
    trace = case.trace
    trace.preview_job_ids.assert_awaited_once_with(
        case.session, "preview", owner_id=case.row.owner_id
    )
    trace.lock_job_identities.assert_awaited_once_with(
        case.session, [case.finished, case.failed]
    )
    unlocked = call(case.session, case.principal, case.row.benchmark_id, lock=False)
    assert trace._deletable.await_args_list == [
        unlocked,
        call(
            case.session,
            case.principal,
            case.row.benchmark_id,
            for_no_key_update=True,
        ),
        unlocked,
        call(case.session, case.principal, case.row.benchmark_id),
    ]
    trace.delete_owned_runs.assert_awaited_once_with(
        case.session,
        case.row.owner_id,
        "preview",
        live_relay_store=case.relay,
        data_root=case.data_root,
        requested_by=case.principal.user_id,
        submitters={case.row.owner_id, "editor"},
        within_job_ids={case.finished, case.failed},
        held_identities=case.held,
    )
    (runs,) = case.session.asked[("job_id",)]
    assert case.row.benchmark_id in bound(runs)
    return result


async def test_published_deletion_closes_keys_campaigns_then_archives_remaining_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The publication closes before purge admission, and unpurged runs keep the row."""
    case = deletion_case(monkeypatch, public=True, remaining=True)
    bid = case.row.benchmark_id
    earlier = NOW - timedelta(hours=2)
    case.row.deletion_started_at = earlier

    result = await confirm(case)

    assert result == deletion.BenchmarkDeletionResult(
        [case.finished], [case.failed], 1, "archived"
    )
    assert case.row.deletion_started_at == earlier
    assert case.row.archived_at == NOW
    assert case.session.deleted == []
    assert [entry[0] for entry in case.trace.mock_calls] == [
        "scalar",
        "preview_job_ids",
        "lock_job_identities",
        "_deletable",
        "lock_benchmark_reviews",
        "_deletable",
        "lock_benchmark_writes",
        "scalars",
        "scalars",
        "drop_benchmark_board_keys",
        "end_benchmark_campaigns",
        "publication_changed",
        "close_listing",
        "delete_owned_runs",
        "store_benchmark_board_keys",
        "commit",
        "_deletable",
        "lock_benchmark_reviews",
        "_deletable",
        "scalars",
        "lock_benchmark_writes",
        "request_group_cancel",
        "request_group_cancel",
        "queue_benchmark_families",
        "scalars",
        "commit",
    ]
    case.trace.end_benchmark_campaigns.assert_awaited_once_with(case.session, bid)
    case.trace.publication_changed.assert_awaited_once_with(case.session)
    case.trace.request_group_cancel.assert_has_awaits(
        [call(case.session, group) for group in case.groups]
    )
    case.trace.lock_benchmark_writes.assert_has_awaits(
        [call(case.session, bid), call(case.session, bid)]
    )
    case.trace.queue_benchmark_families.assert_awaited_once_with(case.session, bid)
    (groups_read,) = case.session.asked[("RunGroup",)]
    assert groups_read._for_update_arg is not None
    assert bound(groups_read) == [bid]


@pytest.mark.parametrize("gone", [False, True])
async def test_deletion_rechecks_and_keeps_or_reports_concurrent_removal(
    monkeypatch: pytest.MonkeyPatch, gone: bool
) -> None:
    """After purge commits, a refused recheck rolls back and reports current state."""
    error = (
        deletion.CustomBenchmarkNotFound("gone")
        if gone
        else deletion.CustomBenchmarkConflict("pinned")
    )
    case = deletion_case(monkeypatch, remaining=not gone, recheck=error, gone=gone)

    result = await confirm(case)

    assert result == deletion.BenchmarkDeletionResult(
        [case.finished], [case.failed], 0 if gone else 1, "deleted" if gone else "kept"
    )
    assert [entry[0] for entry in case.trace.mock_calls][-7:] == [
        "commit",
        "_deletable",
        "lock_benchmark_reviews",
        "_deletable",
        "rollback",
        "scalars",
        "get",
    ]
    case.trace.get.assert_awaited_once_with(CustomBenchmark, case.row.benchmark_id)
    case.trace.request_group_cancel.assert_not_awaited()
    case.trace.delete.assert_not_awaited()
    assert case.row.archived_at is None


async def test_a_final_check_refused_unlocked_takes_no_second_review_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A benchmark that went public during the runs refuses its owner at the unlocked
    check, so the final transaction keeps it without taking the review key again."""
    case = deletion_case(monkeypatch, remaining=True)
    allowed = (case.row, case.row.updated_at)
    published = deletion.CustomBenchmarkConflict(deletion.PUBLISHED_LOCKED)
    case.trace._deletable.side_effect = [allowed, allowed, published]

    result = await deletion.delete_benchmark(
        case.session,
        case.principal,
        case.row.benchmark_id,
        "preview",
        live_relay_store=case.relay,
        data_root=case.data_root,
    )

    assert result.outcome == "kept"
    assert [entry[0] for entry in case.trace.mock_calls][-5:] == [
        "commit",
        "_deletable",
        "rollback",
        "scalars",
        "get",
    ]
    case.trace.lock_benchmark_reviews.assert_awaited_once_with(
        case.session, case.row.benchmark_id
    )
    assert case.trace._deletable.await_args_list[-1] == call(
        case.session, case.principal, case.row.benchmark_id, lock=False
    )


async def test_final_deletion_returns_only_active_qa_workflow_generations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deleting the last run collects only starting/running positive QA generations."""
    starting, running, idle, fresh = (uuid4() for _ in range(4))
    case = deletion_case(
        monkeypatch,
        qa_rows=[
            (starting, 2, "starting"),
            (running, 3, "running"),
            (idle, 4, "idle"),
            (fresh, 0, "starting"),
        ],
    )
    bid = case.row.benchmark_id

    result = await confirm(case)

    assert result == deletion.BenchmarkDeletionResult(
        [case.finished],
        [case.failed],
        0,
        "deleted",
        [f"task-qa/{starting}/2", f"task-qa/{running}/3"],
    )
    assert case.session.deleted == [case.row]
    assert case.row.deletion_started_at == NOW
    assert case.row.archived_at is None
    case.trace.end_benchmark_campaigns.assert_not_awaited()
    (qa_delete,) = case.session.asked[("delete", "TaskQaSession")]
    assert bound(qa_delete) == [bid]
    assert tuple(col.key for col in qa_delete._returning) == (
        "session_id",
        "generation",
        "status",
    )
    (group_delete,) = case.session.asked[("delete", "RunGroup")]
    assert bound(group_delete) == [bid]
    first, second = case.session.asked[("delete", "LeaderboardTaskTotals")]
    assert bound(first) == ["benchmark", bid] and bound(second) == ["benchmark", bid]
    # Each totals delete is followed by its audience rows' delete (STA-878b).
    audiences = case.session.asked[("delete", "LeaderboardTotalsAudience")]
    assert [bound(audience) for audience in audiences] == [[bid], [bid]]
    # Then the readers' routed debt (STA-878c).
    drops = [entry.args[0] for entry in case.trace.execute.await_args_list[-6:]]
    assert [drop.table.name for drop in drops] == [
        "leaderboard_task_totals",
        "leaderboard_totals_audiences",
        "reader_change_debts",
    ] * 2
    assert [entry[0] for entry in case.trace.mock_calls][-7:] == [
        "delete",
        "commit",
        "lock_owners",
        "execute",
        "execute",
        "execute",
        "commit",
    ]
    case.trace.lock_owners.assert_awaited_once_with(case.session, [bid])


async def test_both_deletion_transactions_hold_the_review_key_before_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deletion start and the final transaction each take the benchmark's review key
    between the unlocked delete check and the locked row, after the identities."""
    case = deletion_case(monkeypatch)

    await confirm(case)

    calls = [entry[0] for entry in case.trace.mock_calls]
    assert calls[2:6] == [
        "lock_job_identities",
        "_deletable",
        "lock_benchmark_reviews",
        "_deletable",
    ]
    fence = calls.index("commit")
    assert calls[fence + 1 : fence + 4] == [
        "_deletable",
        "lock_benchmark_reviews",
        "_deletable",
    ]
    key = call(case.session, case.row.benchmark_id)
    assert case.trace.lock_benchmark_reviews.await_args_list == [key, key]


@pytest.mark.parametrize(
    ("owner", "before"),
    [
        (False, ["scalar"]),
        (True, ["scalar", "preview_job_ids", "lock_job_identities"]),
    ],
    ids=["gone", "forbidden"],
)
async def test_a_refused_deletion_never_takes_the_review_key(
    monkeypatch: pytest.MonkeyPatch, owner: bool, before: list[str]
) -> None:
    """A gone benchmark, or a caller the delete rule refuses, is refused by the unlocked
    check before the review key, so it holds off no review writer (STA-900)."""
    case = deletion_case(monkeypatch, owner=owner)
    case.trace._deletable.side_effect = deletion.CustomBenchmarkNotFound("refused")

    with pytest.raises(deletion.CustomBenchmarkNotFound):
        await deletion.delete_benchmark(
            case.session,
            case.principal,
            case.row.benchmark_id,
            "preview",
            live_relay_store=case.relay,
            data_root=case.data_root,
        )

    assert [entry[0] for entry in case.trace.mock_calls] == [*before, "_deletable"]
    case.trace._deletable.assert_awaited_once_with(
        case.session, case.principal, case.row.benchmark_id, lock=False
    )
    case.trace.lock_benchmark_reviews.assert_not_awaited()
    assert case.session.log == []


def admission_case(
    monkeypatch: pytest.MonkeyPatch, consume: Exception | None = None
) -> SimpleNamespace:
    """A deletion whose actual purge admission runs on a valid, empty preview, or one
    whose consume raises *consume*; each commit notes the row's deletion start."""
    case = deletion_case(monkeypatch, purge=False)
    entry = SimpleNamespace(job_ids=[])
    purge_mocks = {
        "preview_job_ids": AsyncMock(return_value=[]),
        "lock_job_identities": AsyncMock(return_value=set()),
        "_consume_preview": AsyncMock(side_effect=consume, return_value=entry),
        "_eligible": AsyncMock(return_value=[]),
        "_children_first": AsyncMock(return_value=[]),
    }
    for name, op in purge_mocks.items():
        case.trace.attach_mock(op, f"purge_{name}")
        monkeypatch.setattr(owned_run_deletion, name, op)
    add = Mock(wraps=case.session.add)
    case.trace.attach_mock(add, "add")
    monkeypatch.setattr(case.session, "add", add)
    case.started_at_commits = []
    case.trace.commit.side_effect = lambda: case.started_at_commits.append(
        case.row.deletion_started_at
    )
    return case


async def test_deletion_start_commits_its_flag_under_the_review_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Purge admission's own commit carries the deletion start, with no commit between
    the review key and it; the final transaction takes the key again after."""
    case = admission_case(monkeypatch)

    result = await deletion.delete_benchmark(
        case.session,
        case.principal,
        case.row.benchmark_id,
        "preview",
        live_relay_store=case.relay,
        data_root=case.data_root,
    )

    assert result.outcome == "deleted"
    calls = [entry[0] for entry in case.trace.mock_calls]
    key = calls.index("lock_benchmark_reviews")
    first_commit = calls.index("commit")
    assert calls[key - 2 : key + 2] == [
        "lock_job_identities",
        "_deletable",
        "lock_benchmark_reviews",
        "_deletable",
    ]
    assert calls[first_commit - 3 : first_commit + 5] == [
        "purge__children_first",
        "add",
        "flush",
        "commit",
        "store_benchmark_board_keys",
        "commit",
        "_deletable",
        "lock_benchmark_reviews",
    ]
    assert key < first_commit and "commit" not in calls[key:first_commit]
    (audit,) = [entry.args[0] for entry in case.trace.add.call_args_list]
    assert isinstance(audit, RunPurge)
    assert audit.job_ids == []
    assert case.started_at_commits[0] == NOW


async def test_a_refused_admission_commits_nothing_after_taking_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A preview that no longer consumes refuses after the key and the locked check,
    before any audit or commit, so its deletion start rolls back with it."""
    case = admission_case(monkeypatch, consume=PreviewExpired("expired"))

    with pytest.raises(ValueError, match="preview again"):
        await deletion.delete_benchmark(
            case.session,
            case.principal,
            case.row.benchmark_id,
            "preview",
            live_relay_store=case.relay,
            data_root=case.data_root,
        )

    calls = [entry[0] for entry in case.trace.mock_calls]
    key = calls.index("lock_benchmark_reviews")
    assert calls[key - 1 : key + 2] == [
        "_deletable",
        "lock_benchmark_reviews",
        "_deletable",
    ]
    assert calls[-1] == "purge__consume_preview"
    assert "commit" not in calls and "add" not in calls
