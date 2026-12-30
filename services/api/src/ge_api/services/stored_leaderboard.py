"""A saved group's leaderboard page, stored by its board refresh, read from the row."""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID, uuid5

import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    AnalyzeBoardPart,
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    CustomBenchmark,
    RunGroup,
    Task,
)
from ge_api.leaderboard_model_schemas import LeaderboardModelPage
from ge_api.schemas import (
    BenchmarkLeaderboardPage,
    BenchmarkLeaderboardRow,
    LeaderboardComparisonGroup,
    LeaderboardGroupsSummary,
)
from ge_api.services.analyze_parts import EVIDENCE, marks_of, serves_stored_page
from ge_api.services.analyze_rebuild import Owner
from ge_api.services.group_owners import benchmark_owner
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.leaderboard_evidence_parts import restore_evidence
from ge_api.services.leaderboard_facets import (
    FacetFilter,
    filtered_rows,
    requires_workflow_enrichment,
)
from ge_api.services.leaderboard_groups import (
    UNKNOWN_PARTITION,
    saved_groups,
    visible_run_scope,
)
from ge_api.services.leaderboard_scoring import BenchmarkRevisionNotFound
from ge_api.services.leaderboard_sort import COLUMNS, SortKey, sort_rows
from ge_api.services.leaderboard_workflows import WORKFLOW_ENRICHED, workflow_descriptor
from ge_api.services.observability import (
    authorize_trial_set,
    readable_trial_sets,
    trial_set_readable,
)
from ge_api.services.score_state import scores_state
from ge_api.services.visibility import public_history, visible_to
from ge_core.ports.identity import Principal
from ge_core.process_logging import info_line

#: Its `leaderboard_live_read`, `leaderboard_store_read` and `leaderboard_building`
#: lines are counted in production, so they reach the log under the API's WARNING root.
logger = info_line(__name__)

#: Namespaces the ids of stored pages, so a page id is reproducible from its coverage.
PAGE_NAMESPACE = UUID("6f0b5a3e-21c4-4f0e-9d2a-5b1c7e8a4d30")


def page_id_for(
    benchmark_id: UUID,
    group_id: UUID,
    partition_id: str,
    trials: Iterable[UUID],
    runs: Iterable[UUID],
    named: Iterable[UUID],
    tasks: Iterable[UUID],
    audience: str = "",
) -> UUID:
    """The id of a stored page, derived from its partition, coverage and audience (none
    for the owner's), so no allow list matches another coverage or audience."""
    digest = hashlib.sha256()
    for ids in (trials, runs, named, tasks):
        digest.update(b"|" + b",".join(sorted(str(i).encode() for i in ids)))
    name = f"{benchmark_id}/{group_id}/{partition_id}/{digest.hexdigest()}"
    return uuid5(PAGE_NAMESPACE, f"{name}/{audience}" if audience else name)


def page_orders(items: Sequence[BenchmarkLeaderboardRow]) -> dict[str, list[int]]:
    """Each single-column order of the page as row indexes, built by `sort_rows`
    (one `pass@<k>` column for each k some row estimated)."""
    columns = [
        *COLUMNS,
        *(f"pass@{k}" for k in sorted({k for row in items for k in row.pass_at_k})),
    ]
    position = {id(row): index for index, row in enumerate(items)}
    return {
        f"{column}:{direction}": [
            position[id(row)] for row in sort_rows(list(items), [(column, descending)])
        ]
        for column in columns
        for direction, descending in (("asc", False), ("desc", True))
    }


async def viewer_reads_all(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    trial_ids: Collection[UUID],
    run_ids: Collection[UUID],
) -> bool:
    """Whether the viewer can read every trial (the trial-set rule) and see every run
    (the leaderboard's run rule: one private job makes a run owner-only)."""
    try:
        await authorize_trial_set(session, principal, frozenset(trial_ids))
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        return False
    return set(run_ids) <= await _visible_runs(session, principal, benchmark, run_ids)


async def _visible_runs(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    run_ids: Collection[UUID],
) -> set[UUID]:
    """Those of *run_ids* the viewer's leaderboard counts."""
    return set(
        await session.scalars(
            sa.select(RunGroup.group_id).where(
                *visible_run_scope(benchmark, principal),
                RunGroup.group_id == sa.any_(uuid_array(list(run_ids))),
            )
        )
    )


async def boards_viewer_reads(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    boards: Mapping[UUID, Any],
) -> set[UUID]:
    """The keys of *boards* `viewer_reads_all` admits, asked together."""
    readable = await readable_trial_sets(
        session, principal, {key: board.trial_ids for key, board in boards.items()}
    )
    runs = {run_id for key in readable for run_id in boards[key].run_group_ids}
    if not runs:
        return readable
    visible = await _visible_runs(session, principal, benchmark, runs)
    return {key for key in readable if visible.issuperset(boards[key].run_group_ids)}


@dataclass(frozen=True)
class StoredCoverage:
    """What a stored page covers, which is all a viewer's right to it depends on."""

    trial_ids: Sequence[UUID]
    run_group_ids: Sequence[UUID]
    named_run_group_ids: Sequence[UUID]
    task_ids: Sequence[UUID]
    #: None for a row stored before it was kept: the counted `trial_ids` stand in.
    page_trial_ids: Sequence[UUID] | None = None


#: The stored columns a `StoredCoverage` is read from.
COVERAGE_COLUMNS = (
    AnalyzeGroupStats.trial_ids,
    AnalyzeGroupStats.run_group_ids,
    AnalyzeGroupStats.named_run_group_ids,
    AnalyzeGroupStats.task_ids,
    AnalyzeGroupStats.page_trial_ids,
)


def stored_columns(table: Any) -> tuple[Any, ...]:
    """The columns of *table* a stored page's read needs, its coverage among them."""
    return (
        table.page,
        table.page_id,
        table.computed_at,
        table.board_id,
        *(getattr(table, column.key) for column in COVERAGE_COLUMNS),
    )


def coverage_of(row: Any) -> StoredCoverage | None:
    """The coverage of a row selected with `COVERAGE_COLUMNS`; None for a row stored
    before it was kept."""
    if row.task_ids is None or row.named_run_group_ids is None:
        return None
    return StoredCoverage(
        row.trial_ids,
        row.run_group_ids,
        row.named_run_group_ids,
        row.task_ids,
        row.page_trial_ids,
    )


async def viewer_sees_no_extra_run(
    session: AsyncSession, principal: Principal, benchmark: CustomBenchmark
) -> bool:
    """Whether the viewer sees no run of the benchmark its owner does not (their own
    owner-only or draft run), which the owner's page cannot count."""
    if principal.user_id == benchmark.owner_id:
        return True
    owner = await DatabasePrincipalRepository.read_principal(
        session, benchmark.owner_id
    )
    if owner is None:
        return False
    extra = await session.scalar(
        sa.select(
            sa.exists().where(
                *visible_run_scope(benchmark, principal),
                ~sa.and_(*visible_run_scope(benchmark, owner)),
            )
        )
    )
    return not extra


async def viewer_may_read_stored_page(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    coverage: StoredCoverage,
    *,
    include_history: bool = False,
) -> bool:
    """Check the page's runs, trials and tasks. Run scores handles historical
    versions separately through its counted trials."""
    if not await viewer_reads_all(
        session,
        principal,
        benchmark,
        coverage.trial_ids
        if coverage.page_trial_ids is None
        else coverage.page_trial_ids,
        [*coverage.run_group_ids, *coverage.named_run_group_ids],
    ):
        return False
    if not await viewer_sees_no_extra_run(session, principal, benchmark):
        return False
    if include_history:
        return await viewer_sees_every_task(
            session, principal, coverage.task_ids, benchmark_id=benchmark.benchmark_id
        )
    return await viewer_sees_every_task(session, principal, coverage.task_ids)


async def viewer_sees_every_task(
    session: AsyncSession,
    principal: Principal,
    task_ids: Iterable[UUID],
    *,
    benchmark_id: UUID | None = None,
) -> bool:
    """Check task visibility, including the named benchmark's public history."""
    history = [] if benchmark_id is None else [~public_history(benchmark_id)]
    hidden = await session.scalar(
        sa.select(
            sa.exists().where(
                Task.task_id == sa.any_(uuid_array(list(task_ids))),
                ~visible_to(principal),
                *history,
            )
        )
    )
    return not hidden


async def viewer_reads_dataset_page(
    session: AsyncSession, principal: Principal, coverage: StoredCoverage
) -> bool:
    """Whether the viewer reads every trial and sees every task a dataset's stored page
    covers; its pool is the same for everyone, so no run rule applies."""
    # Review findings (PR 1382: a page kept after a task turns private, or one missing
    # a task made public) do not hold. A task's visibility or state change queues its
    # family, and the score drain marks and rebuilds each page holding it. An admin may
    # read a private task meanwhile, as on Standard's boards (`zero_readable_boards`).
    return await trial_set_readable(
        session, principal, frozenset(coverage.page_trial_ids or coverage.trial_ids)
    ) and await viewer_sees_every_task(session, principal, coverage.task_ids)


def _selected(
    benchmark: CustomBenchmark, group_id: UUID | None, partition_id: str | None
) -> tuple[sa.ColumnElement[bool], ...]:
    """The row a read names: the group (the first saved one when none) and partition
    (the group's default when none)."""
    return (
        AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
        AnalyzeGroupStats.group_id == group_id
        if group_id is not None
        else AnalyzeGroupStats.group_position == 0,
        AnalyzeGroupStats.partition_id == partition_id
        if partition_id
        else AnalyzeGroupStats.is_default.is_(True),
        AnalyzeGroupStats.page.is_not(None),
        AnalyzeGroupStats.page_id.is_not(None),
    )


async def _flagged_row(
    session: AsyncSession, table: Any, where: Sequence[sa.ColumnElement[bool]]
) -> tuple[Any, tuple[bool, bool]] | None:
    """The stored row *where* names and its tasks' score flags, None for no such row;
    flags come first, so a commit between the reads shows as updating, not current."""
    flagged = await session.scalar(sa.select(table.task_ids).where(*where))
    if flagged is None:
        return None
    flags = await scores_state(session, flagged)
    # Review: on the 10×330 fixture the page is 19,328 bytes; the full projection took
    # 2.42/1.47 ms fresh/reused, about 2% of the stored read, so it stands.
    row = (
        await session.execute(sa.select(*stored_columns(table)).where(*where))
    ).first()
    return None if row is None else (row, flags)


def reads_live(owner: Owner, reason: str) -> None:
    """Log why a read that could have come from the store is computed live."""
    logger.info("leaderboard_live_read kind=%s owner=%s reason=%s", *owner, reason)


def store_read(owner: Owner, answer: str) -> None:
    """Log which stored page answers a read (`readers` for the readers' own, `stored`
    for the owner's), or why none does and the caller reads elsewhere."""
    logger.info("leaderboard_store_read kind=%s owner=%s answer=%s", *owner, answer)


async def benchmark_read_evidence(
    session: AsyncSession, benchmark: CustomBenchmark, principal: Principal
) -> sa.CTE | None:
    """The benchmark's folded totals for *principal*'s read; None, logged, for a reader
    other than its owner, whose scope may be narrower (STA-156b), or a rowless owner."""
    if principal.user_id != benchmark.owner_id:
        reads_live(("benchmark", benchmark.benchmark_id), "viewer")
        return None
    return await _read_folded(
        session, ("benchmark", benchmark.benchmark_id, ""), principal
    )


async def dataset_read_evidence(
    session: AsyncSession, dataset_id: UUID, creator: str, principal: Principal | None
) -> sa.CTE | None:
    """A dataset's folded totals, the community's or *creator*'s own pool; None, logged,
    while that pool keeps no rows or for a reader it does not serve."""
    if principal is None:
        reads_live(("dataset", dataset_id), "viewer")
        return None
    if creator and not await _keeps_creator_rows(session, dataset_id, creator):
        reads_live(("dataset", dataset_id), "totals")
        return None
    return await _read_folded(session, ("dataset", dataset_id, creator), principal)


async def _keeps_creator_rows(
    session: AsyncSession, dataset_id: UUID, creator: str
) -> bool:
    """Whether a drain keeps *creator*'s rows on the dataset current: only while they
    have a saved custom group or setup there (`with_creators`, `_store_creators`)."""
    from ge_api.services.leaderboard_totals import with_creators

    listed = await with_creators(session, [("dataset", dataset_id)])
    return ("dataset", dataset_id, creator) in listed


async def _read_folded(
    session: AsyncSession, owner: tuple[str, UUID, str], principal: Principal
) -> sa.CTE | None:
    """*owner*'s folded totals; None, logged, while it has none (before the start pass
    stores it, or ever with no attempts) or a trial in it is hidden from *principal*."""
    from ge_api.services.leaderboard_totals import folded_evidence

    folded = await folded_evidence(session, owner)
    if folded is None:
        reads_live((owner[0], owner[1]), "totals")
        return None
    if not await _reads_folded_trials(session, principal, folded):
        reads_live((owner[0], owner[1]), "viewer")
        return None
    return folded


async def _reads_folded_trials(
    session: AsyncSession, principal: Principal, folded: sa.CTE
) -> bool:
    """Whether *principal* reads every trial *folded* holds: its last drain's trials,
    as a stored page's, so the stored page's rule applies (`trial_set_readable`)."""
    trial_ids = await session.scalars(sa.select(folded.c.trial_id).distinct())
    return await trial_set_readable(session, principal, frozenset(trial_ids))


def building_page[PageT: (BenchmarkLeaderboardPage, LeaderboardModelPage)](
    model: type[PageT], owner: Owner, reason: str, **identity: Any
) -> PageT:
    """An empty page marked Building and logged; it reads no evidence (KD2). The stored
    page arrives over Zero, or by a re-read when the owner's `leaderboard:` fires."""
    logger.info("leaderboard_building kind=%s owner=%s reason=%s", *owner, reason)
    empty: dict[str, list[Any]] = {
        "items": [],
        "incomplete": [],
        "revisions": [],
        "unresolved_group_ids": [],
    }
    return model.model_validate(
        {"total": 0, "revision": "", **empty, **identity, "building": True}
    )


async def _build_pending(
    session: AsyncSession,
    table: Any,
    rows: Sequence[sa.ColumnElement[bool]],
    owed: bool = False,
) -> bool:
    """Whether a build will store this page: a board of *rows* is marked (a save's
    placeholder is), asked by the mark's write or its run's end; with *owed*, now."""
    boards = list(await session.scalars(sa.select(table.board_id).where(*rows)))
    return bool(boards) and bool(await marks_of(session, boards, owed=owed))


def stored_page_window[PageT: BenchmarkLeaderboardPage](
    page: PageT,
    *,
    sort: Sequence[SortKey],
    offset: int,
    limit: int,
    updating: bool,
    stale: bool,
    computed_at: datetime,
    board_computed_at: datetime | None,
    filters: FacetFilter | None = None,
) -> PageT:
    """Sort and slice an authorized page while preserving its saved descriptor."""
    rows = filtered_rows(page.items, filters)
    return page.model_copy(
        update={
            "items": sort_rows(rows, sort)[offset : offset + limit],
            "total": len(rows) if filters is not None else page.total,
            "incomplete": filtered_rows(page.incomplete, filters),
            "limit": limit,
            "offset": offset,
            "scores_updating": updating,
            "scores_stale": stale,
            "computed_at": computed_at,
            "board_computed_at": board_computed_at,
        }
    )


async def answer_from_store[PageT: (BenchmarkLeaderboardPage, LeaderboardModelPage)](
    session: AsyncSession,
    stored: Any,
    readable: bool,
    model: type[PageT],
    owner: Owner,
    flags: tuple[bool, bool],
    *,
    sort: Sequence[SortKey],
    offset: int,
    limit: int,
    table: Any,
    filters: FacetFilter | None = None,
) -> PageT | None:
    """A stored row's page cut for this read, asking nothing; Building while a build
    replaces it; None, logged, for a viewer, damaged evidence or an old schema."""
    if not readable:
        store_read(owner, "viewer")
        return None
    # Every Building caller names the owner as `benchmark_id`; a row stored before pages
    # has no page to take it from.
    identity = {"benchmark_id": owner[1]} | {
        key: stored.page[key]
        for key in ("benchmark_id", "group_id", "partition_id")
        if isinstance(stored.page, dict) and key in stored.page
    }

    def building(reason: str) -> PageT:
        """This page as Building, for *reason*; the next build wakes the reader."""
        return building_page(
            model, owner, reason, **identity, limit=limit, offset=offset
        )

    marks = await marks_of(session, [stored.board_id])
    # A changed definition returns Building without reading the previous page's parts.
    if (
        isinstance(stored.page, dict)
        and marks
        and not serves_stored_page(marks[stored.board_id][1])
    ):
        return building("definition")
    # The same coverage id preserves authorization across a rebuild; read its page
    # and evidence in one statement so a concurrent commit cannot mix revisions.
    parts = (
        sa.select(
            sa.func.jsonb_object_agg(
                AnalyzeBoardPart.part,
                sa.func.jsonb_build_object(
                    "digest",
                    AnalyzeBoardPart.digest,
                    "content",
                    AnalyzeBoardPart.content,
                ),
            )
        )
        .where(
            AnalyzeBoardPart.board_id == table.board_id,
            AnalyzeBoardPart.part.startswith(EVIDENCE, autoescape=True),
        )
        .correlate(table)
        .scalar_subquery()
    )
    # Review (T49): page ids hash coverage; a changed id returns Building,
    # so this read cannot serve a page with newly ungated coverage.
    current = (
        await session.execute(
            sa.select(table.page, table.computed_at, parts).where(
                table.board_id == stored.board_id, table.page_id == stored.page_id
            )
        )
    ).one_or_none()
    if current is None:
        # A build replaced the page between the reads; its `leaderboard:` wake follows.
        return building("coverage")
    if (
        requires_workflow_enrichment(filters)
        and isinstance(current[0], dict)
        and not current[0].get(WORKFLOW_ENRICHED)
    ):
        store_read(owner, "workflows")
        return None
    page_data = deepcopy(current[0])
    if not isinstance(page_data, dict) or not await restore_evidence(
        session, stored.board_id, page_data, stored.page_id, parts=current[2] or {}
    ):
        # No build is coming for damaged parts: the caller scores the folded totals.
        store_read(owner, "evidence")
        return None
    try:
        page = model.model_validate(page_data)
    except ValidationError:
        # Review finding (PR 1382, request a rebuild on an invalid page) does not hold:
        # the page models ignore unknown fields, so only a breaking page-schema change
        # fails here, and the caller scores the folded totals until its next build.
        store_read(owner, "schema")
        return None
    store_read(owner, "stored")
    updating, stale = flags
    return stored_page_window(
        page,
        filters=filters,
        sort=sort,
        offset=offset,
        limit=limit,
        updating=updating or bool(marks),
        stale=stale,
        computed_at=current[1],
        board_computed_at=current[1],
    )


async def stored_leaderboard_page(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal,
    *,
    revision: str | None,
    group_id: UUID | None,
    partition_id: str | None,
    sort: Sequence[SortKey],
    offset: int,
    limit: int,
    filters: FacetFilter | None = None,
) -> BenchmarkLeaderboardPage | None:
    """The stored page cut for this read; Building while its build runs; None for an
    older revision, no group, an unsaved group or a narrower viewer."""
    owner: Owner = ("benchmark", benchmark.benchmark_id)
    if group_id is None:
        return None
    listed = await benchmark_owner(benchmark).definitions(session)
    if group_id not in {g.group_id for g in saved_groups(listed)}:
        return None
    selection = _selected(benchmark, group_id, partition_id)
    if revision is not None:
        selection = (*selection, AnalyzeGroupStats.revision == revision)
    found = await _flagged_row(session, AnalyzeGroupStats, selection)
    if found is None and revision is not None:
        # A retained older revision is stored nowhere; the caller folds it from totals.
        return None

    def building(reason: str) -> BenchmarkLeaderboardPage:
        """This group's page as Building, for *reason*."""
        return building_page(
            BenchmarkLeaderboardPage,
            owner,
            reason,
            benchmark_id=benchmark.benchmark_id,
            group_id=group_id,
            partition_id=partition_id,
            limit=limit,
            offset=offset,
        )

    if found is None:
        # Any of the group's boards, named partition or not: a save's placeholder and a
        # blanked group's row (partition "") stand for every partition its build stores.
        rows = (
            AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
            AnalyzeGroupStats.group_id == group_id,
        )
        # Read before the marks and the re-read: a build commits the default page with
        # its partitions, so a 404 below matches one moment of the store.
        default = (
            await _flagged_row(
                session,
                AnalyzeGroupStats,
                (*rows, AnalyzeGroupStats.is_default.is_(True)),
            )
            if partition_id
            else None
        )
        # Review finding (STA-148 pre-push, a placeholder default counts as built) does
        # not hold: a row with no `task_ids` (a heal placeholder, a blanked row) reads
        # as None, so a found default is a stored page listing every partition its build
        # stored, and a held mark's run adds none a reader can name before it ends.
        built = default is not None
        # Review finding (PR 1597, live for a narrower viewer) does not hold: with no
        # page there is no coverage to judge, Building is for every viewer (U10), and
        # the build's `leaderboard:` wake re-reads into `answer_from_store`, which sends
        # a viewer narrower than the stored page to live.
        if await _build_pending(session, AnalyzeGroupStats, rows, owed=built):
            return building("missing")
        # Review finding (#3168, a run ending between these reads 404s) does not hold: a
        # build storing the page between them cleared its mark and is served here, else
        # the partition was missing while no build was owed; a third read only moves
        # that moment, since the run can end after any recheck.
        named = (
            AnalyzeGroupStats.partition_id == partition_id
            if partition_id
            else AnalyzeGroupStats.is_default.is_(True)
        )
        # One statement reads the partition and the default, so a rebuild committing
        # between two reads cannot pair the partition's absence with an older coverage.
        group = (
            await session.execute(
                sa.select(
                    AnalyzeGroupStats.partition_id,
                    AnalyzeGroupStats.is_default,
                    *COVERAGE_COLUMNS,
                ).where(
                    *rows,
                    sa.or_(named, AnalyzeGroupStats.is_default.is_(True)),
                    AnalyzeGroupStats.page.is_not(None),
                    AnalyzeGroupStats.page_id.is_not(None),
                )
            )
        ).all()
        # As in `_flagged_row`, a row with no `task_ids` stores no page.
        if any(
            row.task_ids is not None
            and (row.partition_id == partition_id if partition_id else row.is_default)
            for row in group
        ):
            # Review (pre-push, a found partition's coverage read twice) kept: that is
            # only when a build lands between reads; `_flagged_row` reads flags first.
            found = await _flagged_row(session, AnalyzeGroupStats, selection)
            if found is None:
                # A build dropped it since the statement, and its wake has fired.
                return None
        else:
            # The owner's build cannot store what only the viewer's own runs add.
            if not await viewer_sees_no_extra_run(session, principal, benchmark):
                return None
            # A heal placeholder (20261126) looks like a blanked row, so the caller's
            # read answers both, as on main: the group's page or its unavailable 404.
            current = next((row for row in group if row.is_default), None)
            if current is None or (coverage := coverage_of(current)) is None:
                return None
            # A viewer narrower than the page names partitions by their own aliases.
            if not await viewer_may_read_stored_page(
                session, principal, benchmark, coverage, include_history=True
            ):
                return None
            raise BenchmarkRevisionNotFound(UNKNOWN_PARTITION)
    # Review finding (PR 3077, a page without `task_ids` 404s) does not hold: every
    # page writer since #1260 sets `page` and each coverage column in one update, and
    # nothing clears them, so this branch guards a row no writer produces.
    if (coverage := coverage_of(found[0])) is None:
        return building("coverage")
    row, flags = found
    return await answer_from_store(
        session,
        row,
        await viewer_may_read_stored_page(
            session, principal, benchmark, coverage, include_history=True
        ),
        BenchmarkLeaderboardPage,
        owner,
        flags,
        sort=sort,
        offset=offset,
        limit=limit,
        table=AnalyzeGroupStats,
        filters=filters,
    )


async def stored_dataset_page(
    session: AsyncSession,
    dataset_id: UUID,
    group_id: UUID,
    principal: Principal,
    *,
    partition_id: str | None,
    sort: Sequence[SortKey],
    offset: int,
    limit: int,
    filters: FacetFilter | None = None,
) -> BenchmarkLeaderboardPage | None:
    """A dataset group's stored page cut for this read; Building while its build runs;
    None when the caller's fold answers. A group has one partition."""
    owner: Owner = ("dataset", dataset_id)
    group = (
        AnalyzeDatasetStats.dataset_id == dataset_id,
        AnalyzeDatasetStats.group_id == group_id,
    )
    selection = (
        *group,
        AnalyzeDatasetStats.partition_id == partition_id if partition_id else sa.true(),
    )
    found = await _flagged_row(
        session,
        AnalyzeDatasetStats,
        (
            *selection,
            AnalyzeDatasetStats.page.is_not(None),
            AnalyzeDatasetStats.page_id.is_not(None),
        ),
    )
    if found is None or (coverage := coverage_of(found[0])) is None:
        if await _build_pending(session, AnalyzeDatasetStats, selection):
            return building_page(
                BenchmarkLeaderboardPage,
                owner,
                "missing",
                benchmark_id=dataset_id,
                group_id=group_id,
                partition_id=partition_id,
                limit=limit,
                offset=offset,
            )
        return None
    row, flags = found
    return await answer_from_store(
        session,
        row,
        await viewer_reads_dataset_page(session, principal, coverage),
        BenchmarkLeaderboardPage,
        owner,
        flags,
        sort=sort,
        offset=offset,
        limit=limit,
        table=AnalyzeDatasetStats,
        filters=filters,
    )


def _union_coverage(coverages: Sequence[StoredCoverage]) -> StoredCoverage:
    """Combine each row's effective page trials, runs and tasks for one check."""
    return StoredCoverage(
        trial_ids=tuple(
            dict.fromkeys(
                trial_id
                for coverage in coverages
                for trial_id in (
                    coverage.trial_ids
                    if coverage.page_trial_ids is None
                    else coverage.page_trial_ids
                )
            )
        ),
        run_group_ids=tuple(
            dict.fromkeys(
                run_id for coverage in coverages for run_id in coverage.run_group_ids
            )
        ),
        named_run_group_ids=tuple(
            dict.fromkeys(
                run_id
                for coverage in coverages
                for run_id in coverage.named_run_group_ids
            )
        ),
        task_ids=tuple(
            dict.fromkeys(
                task_id for coverage in coverages for task_id in coverage.task_ids
            )
        ),
    )


async def stored_groups_summary(
    session: AsyncSession, benchmark: CustomBenchmark, principal: Principal
) -> LeaderboardGroupsSummary | None:
    """The groups summary from the stored entries; None when the live read must
    answer (a group with no stored page, or one the viewer cannot see all of)."""
    groups = saved_groups(await benchmark_owner(benchmark).definitions(session))
    rows = (
        await session.execute(
            sa.select(
                AnalyzeGroupStats.group_id,
                AnalyzeGroupStats.board_id,
                AnalyzeGroupStats.group_summary,
                *COVERAGE_COLUMNS,
            ).where(
                AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
                AnalyzeGroupStats.is_default.is_(True),
                AnalyzeGroupStats.page_id.is_not(None),
                AnalyzeGroupStats.group_summary.is_not(None),
            )
        )
    ).all()
    stored = {row.group_id: row for row in rows}
    selected: list[Any] = []
    coverages: list[StoredCoverage] = []
    for group in groups:
        row = stored.get(group.group_id)
        if row is None or (coverage := coverage_of(row)) is None:
            return None
        selected.append(row)
        coverages.append(coverage)
    if not await viewer_may_read_stored_page(
        session, principal, benchmark, _union_coverage(coverages), include_history=True
    ):
        return None
    entries = [
        LeaderboardComparisonGroup.model_validate(row.group_summary) for row in selected
    ]
    boards = [row.board_id for row in stored.values()]
    marks = await marks_of(session, boards)
    if not all(serves_stored_page(why) for _, why in marks.values()):
        return None

    async def readable(boards: Mapping[UUID, Any]) -> set[UUID]:
        """The boards the viewer reads too: one held while its page moved on can count a
        trial the page's check above never saw."""
        held = {
            group_id: row
            for group_id, row in boards.items()
            if row.page_trial_ids is not None
            and not set(row.trial_ids) <= set(row.page_trial_ids)
        }
        rest = boards.keys() - held.keys()
        if not held:
            return rest
        return rest | await boards_viewer_reads(session, principal, benchmark, held)

    from ge_api.services.leaderboard_groups import visible_benchmark_group_tasks

    saved = {tid for group in groups for tid in group.task_ids}
    tasks = await visible_benchmark_group_tasks(session, benchmark, principal, saved)
    return LeaderboardGroupsSummary(
        archived=benchmark.archived_at is not None,
        groups=entries,
        opens_group_id=await first_ranked_group(entries, stored, readable),
        workflows=workflow_descriptor(tasks),
    )


#: Which of the boards it is given a viewer may read, by group id.
type ReadableBoards = Callable[[Mapping[UUID, Any]], Awaitable[Collection[UUID]]]


async def first_ranked_group(
    groups: Sequence[LeaderboardComparisonGroup],
    boards: Mapping[UUID, Any],
    readable: ReadableBoards,
) -> UUID | None:
    """The first of *groups* whose stored board counts a trial and is *readable*; None
    says as much of a refused group as of an empty one."""
    ranked = {
        group.group_id: boards[group.group_id]
        for group in groups
        if not group.unavailable
        and group.group_id in boards
        and boards[group.group_id].trial_ids
    }
    # Most viewers read the first, so it is asked alone; each check has a fixed cost
    # (about 45 ms, 2026-12-22), so the others are asked together.
    first = next(iter(ranked), None)
    if first is None or await readable({first: ranked.pop(first)}):
        return first
    others = await readable(ranked) if ranked else ()
    return next((group_id for group_id in ranked if group_id in others), None)


async def _live_opening_group(
    session: AsyncSession,
    table: Any,
    groups: Sequence[LeaderboardComparisonGroup],
    readable: ReadableBoards,
    *owned: sa.ColumnElement[bool],
) -> UUID | None:
    """`first_ranked_group` over the boards *table* stores for *groups*; one group alone
    leaves nothing to choose, so its board is not read."""
    if len(groups) < 2:
        return None
    rows = await session.execute(
        sa.select(table.group_id, table.trial_ids, table.run_group_ids).where(
            *owned, table.group_id == sa.any_(uuid_array([g.group_id for g in groups]))
        )
    )
    boards = {row.group_id: row for row in rows.all()}
    return await first_ranked_group(groups, boards, readable)


async def benchmark_opening_group(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal,
    groups: Sequence[LeaderboardComparisonGroup],
) -> UUID | None:
    """The benchmark group Analyze opens when the stored summary does not answer this
    viewer, under the board read's own trial and run rules."""
    # Review finding (the judge pairing is not checked) shown invalid: a pairing the
    # viewer may not read is left out of the board (`_checked_group`) and refuses none.
    return await _live_opening_group(
        session,
        AnalyzeGroupStats,
        groups,
        lambda boards: boards_viewer_reads(session, principal, benchmark, boards),
        AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
        AnalyzeGroupStats.is_default.is_(True),
    )


async def dataset_opening_group(
    session: AsyncSession,
    dataset_id: UUID,
    principal: Principal,
    groups: Sequence[LeaderboardComparisonGroup],
) -> UUID | None:
    """The dataset group Analyze opens for this viewer; the trial-set rule is a dataset
    board's whole read rule."""
    return await _live_opening_group(
        session,
        AnalyzeDatasetStats,
        groups,
        lambda boards: readable_trial_sets(
            session, principal, {key: board.trial_ids for key, board in boards.items()}
        ),
        AnalyzeDatasetStats.dataset_id == dataset_id,
    )


def group_entry(summary: LeaderboardGroupsSummary, group_id: UUID) -> dict[str, Any]:
    """One group's entry of the summary as JSON, for the row that stores it."""
    entry = next(g for g in summary.groups if g.group_id == group_id)
    return entry.model_dump(mode="json")
