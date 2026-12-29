"""Leaderboard reads answer from the stored page or Building, else return None, quietly,
for the caller to score the folded totals (STA-125, STA-156)."""

import logging
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import AnalyzeGroupStats
from ge_api.leaderboard_model_schemas import LeaderboardModelPage
from ge_api.schemas import BenchmarkLeaderboardPage
from ge_api.services import (
    dataset_groups,
    leaderboard_model_groups,
    leaderboard_totals,
    stored_leaderboard,
)
from ge_api.services.leaderboard_groups import UNKNOWN_PARTITION
from ge_api.services.leaderboard_scoring import BenchmarkRevisionNotFound
from ge_core.ports.identity import Principal, Role

BENCHMARK, GROUP = uuid4(), uuid4()
BUILT = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)
OWNER = ("benchmark", BENCHMARK)


def _stored(page: object) -> SimpleNamespace:
    """A stored row as `stored_columns` selects it."""
    return SimpleNamespace(board_id=uuid4(), page_id=uuid4(), page=page)


def _identity() -> dict[str, str]:
    """The identity a stored page carries."""
    return {"benchmark_id": str(BENCHMARK), "group_id": str(GROUP), "partition_id": "p"}


def _session(current: object) -> SimpleNamespace:
    """A session whose page-and-parts read returns *current*."""
    result = SimpleNamespace(one_or_none=lambda: current)
    return SimpleNamespace(execute=AsyncMock(return_value=result))


async def _answer(
    session: object, stored: object, readable: bool = True
) -> BenchmarkLeaderboardPage | None:
    """`answer_from_store` for a reader who may read the page, or may not."""
    return await stored_leaderboard.answer_from_store(
        session,
        stored,
        readable,
        BenchmarkLeaderboardPage,
        OWNER,
        (False, False),
        sort=(),
        offset=0,
        limit=50,
        table=AnalyzeGroupStats,
    )


@pytest.fixture
def unmarked(monkeypatch):
    """No board holds a mark."""
    monkeypatch.setattr(stored_leaderboard, "marks_of", AsyncMock(return_value={}))


async def test_moved_coverage_is_building_not_live(unmarked, caplog):
    """A rebuild that replaced the page between the two reads answers Building, logged
    as that alone."""
    caplog.set_level(logging.INFO, logger=stored_leaderboard.logger.name)
    page = await _answer(_session(None), _stored(_identity()))
    # The newer coverage was never authorized for this reader: none of it is served.
    assert page is not None and page.building and page.items == []
    assert (page.benchmark_id, page.group_id, page.partition_id) == (
        BENCHMARK,
        GROUP,
        "p",
    )
    assert caplog.messages == [
        f"leaderboard_building kind=benchmark owner={BENCHMARK} reason=coverage"
    ]


async def test_a_moved_row_without_a_page_is_building_for_its_owner(unmarked):
    """A row stored before pages carries no page identity; Building names the owner."""
    page = await _answer(_session(None), _stored(None))
    assert page is not None and page.building and page.items == []
    assert page.benchmark_id == BENCHMARK


async def test_missing_evidence_falls_to_the_fold(unmarked, monkeypatch):
    """Damaged evidence has no build coming, so the caller scores the folded totals."""
    monkeypatch.setattr(
        stored_leaderboard, "restore_evidence", AsyncMock(return_value=False)
    )
    current = (_identity(), datetime.now(UTC), {})
    assert await _answer(_session(current), _stored(_identity())) is None


async def test_an_unreadable_schema_falls_to_the_fold(unmarked, monkeypatch):
    """A page that no longer validates falls to the caller's fold until rebuilt."""
    monkeypatch.setattr(
        stored_leaderboard, "restore_evidence", AsyncMock(return_value=True)
    )
    current = ({**_identity(), "items": "not rows"}, datetime.now(UTC), {})
    assert await _answer(_session(current), _stored(_identity())) is None


async def test_a_narrower_viewer_falls_to_the_callers_read(unmarked):
    """A viewer the stored page does not serve gets None for the caller's read."""
    assert await _answer(_session(None), _stored(_identity()), readable=False) is None


@pytest.mark.parametrize(
    ("answer", "readable", "restored", "items"),
    [
        ("stored", True, True, []),
        ("viewer", False, True, []),
        ("evidence", True, False, []),
        ("schema", True, True, "not rows"),
    ],
)
async def test_the_store_logs_its_answer_once(
    unmarked, monkeypatch, caplog, answer, readable, restored, items
):
    """A served page and each reason one is not served log their own `answer`."""
    monkeypatch.setattr(
        stored_leaderboard, "restore_evidence", AsyncMock(return_value=restored)
    )
    lists = {"incomplete": [], "revisions": [], "unresolved_group_ids": []}
    window = {"total": 0, "revision": "", "limit": 50, "offset": 0}
    page = {**_identity(), **lists, **window, "items": items}
    caplog.set_level(logging.INFO, logger=stored_leaderboard.logger.name)
    session = _session((page, datetime.now(UTC), {}))

    got = await _answer(session, _stored(_identity()), readable)

    assert (got is not None) is (answer == "stored")
    assert caplog.messages == [
        f"leaderboard_store_read kind=benchmark owner={BENCHMARK} answer={answer}"
    ]


async def test_a_stored_page_names_its_own_build_as_its_boards(unmarked, monkeypatch):
    """The page and its Analyze board are one row, so they name one build."""
    monkeypatch.setattr(
        stored_leaderboard, "restore_evidence", AsyncMock(return_value=True)
    )
    empty = {"items": [], "incomplete": [], "revisions": [], "unresolved_group_ids": []}
    window = {"total": 0, "revision": "", "limit": 50, "offset": 0}
    session = _session(({**_identity(), **empty, **window}, BUILT, {}))
    page = await _answer(session, _stored(_identity()))
    assert page is not None
    assert (page.computed_at, page.board_computed_at) == (BUILT, BUILT)


def _revision_of(where, column: str = "revision") -> str | None:
    """The revision (or other *column*) a stored-row selection names, if any."""
    for clause in where:
        left = getattr(clause, "left", None)
        if getattr(left, "key", None) == column:
            return clause.right.value
    return None


@pytest.fixture
def saved(monkeypatch):
    """The benchmark saves GROUP, and `answer_from_store` returns a marker page."""
    listing = SimpleNamespace(definitions=AsyncMock(return_value=[]))
    monkeypatch.setattr(stored_leaderboard, "benchmark_owner", lambda b: listing)
    monkeypatch.setattr(
        stored_leaderboard,
        "saved_groups",
        lambda listed: [SimpleNamespace(group_id=GROUP)],
    )
    monkeypatch.setattr(
        stored_leaderboard, "viewer_may_read_stored_page", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        stored_leaderboard, "viewer_sees_no_extra_run", AsyncMock(return_value=True)
    )
    answered = object()
    monkeypatch.setattr(
        stored_leaderboard, "answer_from_store", AsyncMock(return_value=answered)
    )
    return answered


def _stored_revision(monkeypatch, revision: str) -> None:
    """Store one page of *revision*: `_flagged_row` finds it only when asked for it or
    for no revision."""
    row = SimpleNamespace(
        trial_ids=[], run_group_ids=[], named_run_group_ids=[], task_ids=[]
    )
    row.page_trial_ids = None

    async def flagged(session, table, where):
        """The stored row when *where* names its revision or none."""
        asked = _revision_of(where)
        return (row, (False, False)) if asked in (None, revision) else None

    monkeypatch.setattr(stored_leaderboard, "_flagged_row", flagged)


async def _read(revision: str | None, partition: str | None = None, **session):
    """A saved group's stored read, naming *revision* and *partition*."""
    return await stored_leaderboard.stored_leaderboard_page(
        SimpleNamespace(**session),
        SimpleNamespace(benchmark_id=BENCHMARK),
        SimpleNamespace(user_id="viewer"),
        revision=revision,
        group_id=GROUP,
        partition_id=partition,
        sort=(),
        offset=0,
        limit=50,
    )


async def test_the_stored_revision_answers_from_the_store(saved, monkeypatch):
    """`revision=` naming the stored page's revision reads the store, not live."""
    _stored_revision(monkeypatch, "sha256:current")
    assert await _read("sha256:current") is saved


async def test_an_older_revision_falls_to_the_fold(saved, monkeypatch):
    """A retained older revision has no stored page; the caller folds it (STA-156)."""
    _stored_revision(monkeypatch, "sha256:current")
    assert await _read("sha256:older") is None


def _covered_row() -> SimpleNamespace:
    """A stored default row with every coverage column a page writer sets."""
    row = SimpleNamespace(
        trial_ids=[], run_group_ids=[], named_run_group_ids=[], task_ids=[]
    )
    row.page_trial_ids = None
    return row


@pytest.mark.parametrize(
    "source", ["model", "standard", "summary", "dataset", "rounds"]
)
async def test_stored_task_check_scopes_public_history_to_its_benchmark(
    monkeypatch, source
):
    """A public benchmark includes approved older versions in coverage. Datasets
    still require direct visibility for each covered task."""
    viewer = Principal(user_id="reader", role=Role.CONTRIBUTOR)
    benchmark = SimpleNamespace(benchmark_id=BENCHMARK, archived_at=None)
    row = _covered_row()
    row.task_ids = [uuid4()]
    row.group_id, row.board_id = GROUP, uuid4()
    row.group_summary = {}
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=True),
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [row])),
    )
    for check in ("viewer_reads_all", "viewer_sees_no_extra_run", "trial_set_readable"):
        monkeypatch.setattr(stored_leaderboard, check, AsyncMock(return_value=True))
    listing = SimpleNamespace(definitions=AsyncMock(return_value=[]))
    monkeypatch.setattr(stored_leaderboard, "benchmark_owner", lambda b: listing)
    monkeypatch.setattr(stored_leaderboard, "saved_groups", lambda _: [row])
    if source == "summary":
        assert (
            await stored_leaderboard.stored_groups_summary(session, benchmark, viewer)
            is None
        )
    elif source == "standard":
        monkeypatch.setattr(
            stored_leaderboard,
            "_flagged_row",
            AsyncMock(return_value=(row, (False, False))),
        )
        assert (
            await stored_leaderboard.stored_leaderboard_page(
                session,
                benchmark,
                viewer,
                revision=None,
                group_id=GROUP,
                partition_id=None,
                sort=(),
                offset=0,
                limit=50,
            )
            is None
        )
    elif source == "rounds":
        assert not await stored_leaderboard.viewer_may_read_stored_page(
            session, viewer, benchmark, stored_leaderboard.coverage_of(row)
        )
    else:
        assert not await leaderboard_model_groups.reads_stored_setup(
            session, viewer, None if source == "dataset" else benchmark, row
        )
    session.scalar.assert_awaited_once()
    statement = session.scalar.await_args.args[0].compile(dialect=postgresql.dialect())
    sql = str(statement)
    assert "tasks.task_id = ANY" in sql
    if source in {"dataset", "rounds"}:
        assert "held_version" not in sql
        return
    assert BENCHMARK in statement.params.values()
    assert "AND NOT (tasks.case_key IS NULL AND NOT (EXISTS" in sql
    history = sql.split("tasks.case_key IS NULL", 1)[1]
    assert history.count(".generated_origin =") == 2
    assert "held_version.org = tasks.org AND held_version.name = tasks.name" in history
    assert "held_version.version > tasks.version" in sql
    assert "held_version.digest = custom_benchmark_tasks.task_digest" in sql
    assert "custom_benchmarks.archived_at IS NULL" in history
    assert "custom_benchmarks.deletion_started_at IS NULL" in history


async def test_model_setup_rechecks_task_coverage_on_withdrawal_and_recovery(
    monkeypatch,
):
    """A prior answer cannot mask loss or restoration of access on the next read."""
    viewer = Principal(user_id="reader", role=Role.CONTRIBUTOR)
    benchmark = SimpleNamespace(benchmark_id=BENCHMARK)
    row = _covered_row()
    row.task_ids = [uuid4()]
    session = SimpleNamespace(scalar=AsyncMock(side_effect=[False, True, False]))
    for check in ("viewer_reads_all", "viewer_sees_no_extra_run"):
        monkeypatch.setattr(stored_leaderboard, check, AsyncMock(return_value=True))
    for readable in (True, False, True):
        assert (
            await leaderboard_model_groups.reads_stored_setup(
                session, viewer, benchmark, row
            )
            is readable
        )
    assert session.scalar.await_count == 3


def _group_row(
    partition: str, default: bool = False, task_ids: Sequence[UUID] = ()
) -> SimpleNamespace:
    """A row of the group's default-and-partition re-read, with its coverage columns."""
    row = _covered_row()
    row.partition_id, row.is_default, row.task_ids = partition, default, list(task_ids)
    return row


def _group_rows(*rows: SimpleNamespace) -> dict[str, AsyncMock]:
    """Session fields whose one default-and-partition re-read returns *rows*."""
    return {"execute": AsyncMock(return_value=SimpleNamespace(all=lambda: list(rows)))}


#: The re-read of a group whose built default page is stored (partition "p0").
DEFAULT_ONLY = (_group_row("p0", default=True),)


async def test_a_never_built_group_falls_to_the_fold(saved, monkeypatch, caplog):
    """A group with no stored page and no build coming falls to the caller's read: a
    heal placeholder looks like a blanked row, and that read answers either one."""
    _no_build_coming(monkeypatch, None, None)
    caplog.set_level(logging.INFO, logger=stored_leaderboard.logger.name)
    assert await _read(None, **_group_rows()) is None
    stored_leaderboard.viewer_sees_no_extra_run.assert_awaited_once()
    stored_leaderboard.viewer_may_read_stored_page.assert_not_awaited()
    assert "leaderboard_live_read" not in caplog.text


async def test_a_narrower_viewers_partition_falls_to_the_callers_read(
    saved, monkeypatch, caplog
):
    """A viewer the stored page is too wide for names partitions by their own family
    aliases (`_visible_aliases`), so one the store lacks reads elsewhere, not a 404."""
    _no_build_coming(monkeypatch, None, (_covered_row(), (False, False)), None)
    refused = AsyncMock(return_value=False)
    monkeypatch.setattr(stored_leaderboard, "viewer_may_read_stored_page", refused)
    caplog.set_level(logging.INFO, logger=stored_leaderboard.logger.name)
    assert await _read(None, "theirs", **_group_rows(*DEFAULT_ONLY)) is None
    refused.assert_awaited_once()
    assert "leaderboard_live_read" not in caplog.text


def _no_build_coming(monkeypatch, *found) -> None:
    """`_flagged_row` answers *found* in turn (the named row; with a partition named,
    the default row; then the named row if the re-read finds it); nothing is marked."""
    monkeypatch.setattr(
        stored_leaderboard, "_flagged_row", AsyncMock(side_effect=list(found))
    )
    monkeypatch.setattr(
        stored_leaderboard, "_build_pending", AsyncMock(return_value=False)
    )


async def test_a_build_landing_between_the_reads_serves_its_page(saved, monkeypatch):
    """A build that stores the page and clears its mark between the reads is served,
    never refused as unavailable."""
    row = SimpleNamespace(
        trial_ids=[], run_group_ids=[], named_run_group_ids=[], task_ids=[]
    )
    row.page_trial_ids = None
    _no_build_coming(monkeypatch, None, (row, (False, False)))
    assert await _read(None, **_group_rows(*DEFAULT_ONLY)) is saved


async def test_a_build_landing_after_the_default_read_serves_its_partition(
    saved, monkeypatch
):
    """A build commits the default page and its partitions together, so one landing
    after the default read is seen by the re-read: served, not refused as unknown."""
    reads: list[object] = []

    async def flagged(session, table, where):
        """The rows as stored at this read; the build commits after the second one."""
        reads.append(where)
        if _revision_of(where, "partition_id") != "p1":
            return (_covered_row(), (False, False))
        return (_covered_row(), (False, False)) if len(reads) > 2 else None

    monkeypatch.setattr(stored_leaderboard, "_flagged_row", flagged)
    monkeypatch.setattr(
        stored_leaderboard, "_build_pending", AsyncMock(return_value=False)
    )
    built = _group_rows(*DEFAULT_ONLY, _group_row("p1"))
    assert await _read(None, "p1", **built) is saved


def _marked(monkeypatch, held: bool) -> None:
    """Every board read is marked: *held*, a going run's score mark that owes no pass
    until that run ends, or one that owes a pass now."""

    async def marks_of(session, boards, owed=False):
        """The marks `marks_of` returns, an owed read leaving out a held one."""
        return {} if held and owed else {board: ("d", "score") for board in boards}

    monkeypatch.setattr(stored_leaderboard, "marks_of", marks_of)


@pytest.mark.parametrize(
    ("held", "built", "building"),
    [(True, True, False), (False, True, True), (True, False, True)],
)
async def test_a_held_sibling_keeps_a_dropped_partition_building_only_unbuilt(
    saved, monkeypatch, held, built, building
):
    """A built default page lists every stored partition, so a held mark leaves a
    dropped one its 404; an owed mark, or a held one on a group never built, Builds."""
    _marked(monkeypatch, held)
    default = (_covered_row(), (False, False)) if built else None
    monkeypatch.setattr(
        stored_leaderboard,
        "_flagged_row",
        AsyncMock(side_effect=[None, default, None]),
    )
    read = _read(
        None,
        "gone",
        scalars=AsyncMock(return_value=[uuid4()]),
        **_group_rows(*(DEFAULT_ONLY if built else ())),
    )
    if building:
        page = await read
        assert page is not None and page.building
    else:
        with pytest.raises(BenchmarkRevisionNotFound, match=UNKNOWN_PARTITION):
            await read


async def test_a_held_dataset_page_not_yet_built_stays_building(monkeypatch):
    """A dataset group's pending check names its partition, so only its own board's
    mark holds it: held by a going run, it is Building until that run ends."""
    _marked(monkeypatch, held=True)
    monkeypatch.setattr(
        stored_leaderboard, "_flagged_row", AsyncMock(return_value=None)
    )
    page = await stored_leaderboard.stored_dataset_page(
        SimpleNamespace(scalars=AsyncMock(return_value=[uuid4()])),
        uuid4(),
        GROUP,
        SimpleNamespace(user_id="viewer"),
        partition_id=None,
        sort=(),
        offset=0,
        limit=50,
    )
    assert page is not None and page.building


async def test_a_dropped_partition_refuses_as_unknown(saved, monkeypatch):
    """A partition id the group's last build dropped, missing from a stored page the
    viewer may read, keeps its own 404."""
    _no_build_coming(monkeypatch, None, (_covered_row(), (False, False)), None)
    with pytest.raises(BenchmarkRevisionNotFound, match=UNKNOWN_PARTITION):
        await _read(None, "gone", **_group_rows(*DEFAULT_ONLY))


async def test_a_partition_dropped_after_the_re_read_falls_to_the_fold(
    saved, monkeypatch, caplog
):
    """A partition the re-read found but a build dropped before its flagged read falls
    to the caller: that build's wake has fired and none is owed, so Building stays."""
    _no_build_coming(monkeypatch, None, (_covered_row(), (False, False)), None)
    caplog.set_level(logging.INFO, logger=stored_leaderboard.logger.name)
    built = _group_rows(*DEFAULT_ONLY, _group_row("p1"))
    assert await _read(None, "p1", **built) is None
    assert stored_leaderboard._flagged_row.await_count == 3
    stored_leaderboard.viewer_sees_no_extra_run.assert_not_awaited()
    assert "leaderboard_live_read" not in caplog.text


async def test_a_placeholder_partition_row_counts_as_absent(saved, monkeypatch):
    """A partition row with no `task_ids` stores no page, as `_flagged_row` reads it, so
    the re-read refuses it as unknown beside a default the viewer may read."""
    _no_build_coming(monkeypatch, None, (_covered_row(), (False, False)), None)
    placeholder = _group_row("p1")
    placeholder.task_ids = None
    with pytest.raises(BenchmarkRevisionNotFound, match=UNKNOWN_PARTITION):
        await _read(None, "p1", **_group_rows(*DEFAULT_ONLY, placeholder))


async def test_a_rebuild_after_the_default_read_routes_an_excluded_viewer_live(
    saved, monkeypatch, caplog
):
    """A rebuild committing after the first default read can drop the partition and
    exclude the viewer: the re-read takes the new page's coverage, so it reads live."""
    hidden = uuid4()
    _no_build_coming(monkeypatch, None, (_covered_row(), (False, False)), None)

    asked = []

    async def may_read(session, principal, benchmark, coverage, *, include_history):
        """The viewer may read the first page, not the new one covering *hidden*."""
        assert include_history
        asked.append(coverage.task_ids)
        return hidden not in coverage.task_ids

    monkeypatch.setattr(stored_leaderboard, "viewer_may_read_stored_page", may_read)
    caplog.set_level(logging.INFO, logger=stored_leaderboard.logger.name)
    rebuilt = _group_rows(_group_row("p0", default=True, task_ids=[hidden]))
    assert await _read(None, "gone", **rebuilt) is None
    assert asked == [[hidden]]
    assert "leaderboard_live_read" not in caplog.text


async def test_the_re_read_takes_the_partition_and_the_default_in_one_statement(
    saved, monkeypatch
):
    """The partition and the default come from one statement with the columns telling
    them apart, so no rebuild can commit between the two."""
    _no_build_coming(monkeypatch, None, (_covered_row(), (False, False)), None)
    fields = _group_rows(*DEFAULT_ONLY)
    with pytest.raises(BenchmarkRevisionNotFound, match=UNKNOWN_PARTITION):
        await _read(None, "p1", **fields)
    fields["execute"].assert_awaited_once()
    statement = fields["execute"].await_args_list[0].args[0]
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert re.search(r"partition_id = %\(\w+\)s OR \w+\.is_default IS true", sql), sql
    assert "p1" in statement.compile().params.values()
    selected = {column.name for column in statement.selected_columns}
    assert {"partition_id", "is_default", "task_ids"} <= selected


async def test_a_named_partition_waits_on_the_groups_marked_blank_row(
    saved, monkeypatch
):
    """A group made readable again keeps its marked blank row (partition ""), so a read
    naming one of its old partitions is Building while that build runs, not a 404."""

    async def pending(session, table, rows, owed=False):
        """Marked only where the selection takes in the blank row's partition."""
        return _revision_of(rows, "partition_id") in (None, "")

    monkeypatch.setattr(
        stored_leaderboard, "_flagged_row", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(stored_leaderboard, "_build_pending", pending)
    page = await _read(None, "p1", scalar=AsyncMock(return_value=False))
    assert page is not None and page.building


async def test_a_partition_only_the_viewer_sees_falls_to_the_callers_read(
    saved, monkeypatch, caplog
):
    """A viewer whose own run adds a partition the owner's build never stored reads
    it elsewhere, as before, instead of a 404."""
    _no_build_coming(monkeypatch, None, None, None)
    extra = AsyncMock(return_value=False)
    monkeypatch.setattr(stored_leaderboard, "viewer_sees_no_extra_run", extra)
    caplog.set_level(logging.INFO, logger=stored_leaderboard.logger.name)
    read = _read(None, "theirs", scalar=AsyncMock(return_value=True), **_group_rows())
    assert await read is None
    extra.assert_awaited_once()
    stored_leaderboard.viewer_may_read_stored_page.assert_not_awaited()
    assert "leaderboard_live_read" not in caplog.text


def _unbuilt_setup(monkeypatch, *, dirty: bool) -> tuple[SimpleNamespace, AsyncMock]:
    """A saved setup with no stored page, *dirty* or built; returns its context and the
    stubbed scorer."""
    monkeypatch.setattr(leaderboard_model_groups, "_definition", lambda c: None)
    monkeypatch.setattr(
        leaderboard_model_groups, "_families", lambda c, d: {("o", "n"): "o/n"}
    )
    monkeypatch.setattr(
        leaderboard_model_groups, "_stored_model_page", AsyncMock(return_value=None)
    )
    scored = AsyncMock()
    monkeypatch.setattr(leaderboard_model_groups, "score_samples", scored)
    row = SimpleNamespace(
        id=uuid4(),
        dirty=dirty,
        computed_at=datetime.now(UTC),
        custom_benchmark_id=BENCHMARK,
    )
    context = SimpleNamespace(
        row=row,
        tasks=[
            SimpleNamespace(
                org="o",
                name="n",
                tags=["team-harness"],
                runtime_has_explicit_steps=False,
            )
        ],
        groups=[SimpleNamespace(group_id=uuid4())],
        owner=SimpleNamespace(
            owner_id=BENCHMARK,
            benchmark=SimpleNamespace(benchmark_id=BENCHMARK, owner_id="owner"),
            principal=SimpleNamespace(user_id="owner"),
        ),
        evidence=None,
    )
    return context, scored


async def test_a_marked_setup_without_a_page_is_building_not_live(monkeypatch):
    """A saved setup with no page whose build is asked answers Building, scoring
    nothing."""
    context, scored = _unbuilt_setup(monkeypatch, dirty=True)
    session = _session((False, datetime.now(UTC)))
    page = await leaderboard_model_groups.model_group_page(session, context)
    assert isinstance(page, LeaderboardModelPage) and page.building
    assert page.workflows is None and "workflows" not in page.model_dump()
    scored.assert_not_called()


async def test_a_built_setup_without_a_page_scores_the_folded_totals(
    monkeypatch, caplog
):
    """A setup built with no page (a saved task became unavailable) has no build coming,
    so it scores its owner's folded totals, as a saved group does (STA-148, STA-156)."""
    context, _ = _unbuilt_setup(monkeypatch, dirty=False)
    folded = AsyncMock(return_value=None)
    monkeypatch.setattr(leaderboard_totals, "folded_evidence", folded)

    class Scored(Exception):
        """The scoring began."""

    def scoring(families):
        """The scoring's first step: stop the read there."""
        raise Scored

    monkeypatch.setattr(leaderboard_model_groups, "selected_family_rows", scoring)
    session = _session((False, datetime.now(UTC)))
    with pytest.raises(Scored):
        await leaderboard_model_groups.model_group_page(session, context)
    folded.assert_awaited_once_with(session, ("benchmark", BENCHMARK, ""))


@pytest.mark.parametrize("found", [(True, BUILT), (False, BUILT), None])
async def test_model_rows_scored_live_name_the_stored_board(monkeypatch, found):
    """Rows no stored page serves name the setup's board, from the one row their read
    already looks up; a setup with no board names none."""
    context, _ = _unbuilt_setup(monkeypatch, dirty=False)
    monkeypatch.setattr(leaderboard_model_groups, "_definition", lambda c: {})
    monkeypatch.setattr(leaderboard_model_groups, "_families", lambda c, d: {})
    monkeypatch.setattr(leaderboard_model_groups, "_model_rows", Mock(return_value=[]))
    monkeypatch.setattr(
        leaderboard_model_groups, "order_page", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        leaderboard_model_groups, "scores_state", AsyncMock(return_value=(False, False))
    )
    context.groups[0].model_dump = lambda mode: {}
    session = _session(found)

    page = await leaderboard_model_groups.model_group_page(session, context)

    assert not page.building and page.computed_at is None
    assert page.board_computed_at == (found and BUILT)
    session.execute.assert_awaited_once()


@pytest.mark.parametrize("built", [BUILT, None])
async def test_dataset_rows_scored_live_name_the_stored_board(monkeypatch, built):
    """A dataset group's rows scored live name its board by one read of its whole
    primary key; a group with no board names none."""
    dataset = uuid4()
    live = stored_leaderboard.building_page(
        BenchmarkLeaderboardPage, OWNER, "", benchmark_id=dataset, limit=50, offset=0
    ).model_copy(update={"building": False})
    for name, answer in (
        ("readable_group", SimpleNamespace(kind="public")),
        ("stored_dataset_page", None),
        ("dataset_read_evidence", None),
        ("score_saved_group", live),
    ):
        monkeypatch.setattr(dataset_groups, name, AsyncMock(return_value=answer))
    session = SimpleNamespace(scalar=AsyncMock(return_value=built))

    page = await dataset_groups.dataset_group_page(
        session,
        dataset,
        GROUP,
        Principal(user_id="reader", role=Role.CONTRIBUTOR),
        partition_id=None,
        limit=50,
        offset=0,
    )

    assert page.board_computed_at == built and page.computed_at is None
    session.scalar.assert_awaited_once()
    where = session.scalar.await_args.args[0].whereclause
    keys = {clause.left.name: clause.right.value for clause in where.clauses}
    assert keys == {"dataset_id": dataset, "group_id": GROUP, "partition_id": ""}
