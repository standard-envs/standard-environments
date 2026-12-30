"""Stored Model and Standard pages for authorized ordinary readers (ADR-0056)."""

from collections.abc import Callable, Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.tables import (
    AnalyzeGroupStats,
    AnalyzeReaderGroupStats,
    AnalyzeReaderModelStats,
    CustomBenchmark,
    JobSubmission,
    LeaderboardTotalsAudience,
    RunGroup,
    Task,
    Trial,
    TrialOutcome,
)
from ge_api.leaderboard_model_schemas import LeaderboardModelPage
from ge_api.schemas import BenchmarkLeaderboardPage
from ge_api.services.benchmark_access import private_group, unapproved_group
from ge_api.services.leaderboard_evidence_parts import restore_evidence
from ge_api.services.leaderboard_facets import FacetFilter, requires_workflow_enrichment
from ge_api.services.leaderboard_sort import SortKey
from ge_api.services.leaderboard_workflows import WORKFLOW_ENRICHED
from ge_api.services.organization_access import own_organizations
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.score_state import scores_state
from ge_api.services.stored_leaderboard import stored_page_window
from ge_api.services.task_access import benchmark_grant, public_benchmark, visible_to
from ge_api.services.visibility import job_evidence_allowed
from ge_core.ports.identity import Principal
from ge_core.process_logging import info_line

logger = info_line(__name__)


def _miss(reason: str) -> None:
    """Log why a reader reads as before: the reason only, no account or benchmark."""
    # Review (log at DEBUG or count) shown invalid: `leaderboard_live_read`, a line of
    # the same kind on this read, is INFO and counted in production (`info_line`).
    logger.info("leaderboard_reader_miss reason=%s", reason)


def stored_page_statement(benchmark_id: UUID, settings_id: UUID) -> sa.Select[Any]:
    """The setup's readers' row with a page built on the current answer and owner build;
    none otherwise, as `reader_page_stamp` returns none unless `reader_fresh`."""
    # Local: `analyze_stats` loads `leaderboard_model_refresh`, which loads
    # `leaderboard_model_groups` and so this module (a top-level import is circular).
    from ge_api.services.analyze_stats import reader_page_stamp

    row = AnalyzeReaderModelStats
    built_on = sa.tuple_(
        row.reader_generation, row.base_generation, row.owner_computed_at
    )
    return sa.select(
        row.page,
        row.page_id,
        row.board_id,
        row.computed_at,
        row.evidence_parts,
        row.owner_computed_at,
    ).where(
        row.settings_id == settings_id,
        row.page.is_not(None),
        built_on.in_(reader_page_stamp(benchmark_id, settings_id)),
    )


def audience_statement(principal: Principal, benchmark_id: UUID) -> sa.Select[Any]:
    """One row: `granted` (a grant or published), `member` (in the benchmark's
    organization), `live` (published and live); the stamp is left to the page read."""
    granted = sa.or_(
        public_benchmark(), benchmark_grant(principal, CustomBenchmark.benchmark_id)
    )
    member = sa.func.coalesce(
        CustomBenchmark.organization_id.in_(own_organizations(principal.user_id)), False
    )
    return sa.select(
        granted.label("granted"),
        member.label("member"),
        public_benchmark().label("live"),
    ).where(CustomBenchmark.benchmark_id == benchmark_id)


def extra_terms(
    principal: Principal, benchmark_id: UUID, settings_id: UUID
) -> list[sa.ColumnElement[bool]]:
    """Ways a Model reader can hold evidence the ordinary audience lacks."""
    covered = sa.select(sa.func.unnest(AnalyzeReaderModelStats.task_ids)).where(
        AnalyzeReaderModelStats.settings_id == settings_id
    )
    return _extra_terms(principal, benchmark_id, covered)


def _extra_terms(
    principal: Principal, benchmark_id: UUID, covered: sa.Select[Any]
) -> list[sa.ColumnElement[bool]]:
    """Find extra evidence from the reader's own runs, trials, jobs or task access."""

    def own(column: Any) -> sa.ColumnElement[bool]:
        """Select evidence submitted by this reader."""
        return column == principal.user_id

    return [
        *extra_run_terms(benchmark_id, own),
        extra_task_version(benchmark_id, covered, visible_to(principal)),
    ]


def extra_run_terms(
    benchmark_id: UUID, submitter: Callable[[Any], sa.ColumnElement[bool]]
) -> list[sa.ColumnElement[bool]]:
    """Find private groups, trials and jobs attributed to the selected submitters."""
    launched = group_job_membership(
        group_ids=sa.select(RunGroup.group_id).where(
            RunGroup.custom_benchmark_id == benchmark_id
        )
    )
    rooted_here = TrialOutcome.root_agent_job_id.in_(sa.select(launched.c.job_id))
    own_group = sa.exists().where(
        RunGroup.custom_benchmark_id == benchmark_id,
        submitter(RunGroup.submitted_by),
        sa.or_(private_group(RunGroup), unapproved_group(RunGroup)),
    )
    own_trial = sa.exists().where(
        submitter(Trial.submitted_by),
        Trial.owner_only.is_(True),
        TrialOutcome.trial_id == Trial.trial_id,
        rooted_here,
    )
    own_job = sa.exists().where(
        submitter(JobSubmission.submitted_by),
        ~job_evidence_allowed(None),
        Trial.job_id == JobSubmission.job_id,
        TrialOutcome.trial_id == Trial.trial_id,
        rooted_here,
    )
    return [own_group, own_trial, own_job]


def extra_task_version(
    benchmark_id: UUID, covered: sa.Select[Any], readable: sa.ColumnElement[bool]
) -> sa.Exists:
    """Find a family version a reader can see outside the identity-free scope."""
    page_task = aliased(Task)
    families = (
        sa.select(page_task.org, page_task.name)
        .where(page_task.task_id.in_(covered))
        .distinct()
        .subquery("page_families")
    )
    return sa.exists().where(
        Task.org == families.c.org,
        Task.name == families.c.name,
        ~visible_to(None, benchmark_id=benchmark_id),
        readable,
    )


def no_extra_statement(
    principal: Principal, benchmark_id: UUID, settings_id: UUID
) -> sa.Select[Any]:
    """True when *principal* holds nothing the ordinary audience lacks."""
    return sa.select(~sa.or_(*extra_terms(principal, benchmark_id, settings_id)))


async def reader_stored_page(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    settings_id: UUID,
    flags: tuple[bool, bool],
    *,
    sort: Sequence[SortKey],
    offset: int,
    limit: int,
    filters: FacetFilter | None = None,
) -> LeaderboardModelPage | None:
    """The page stored for the ordinary readers, cut for this read, when *principal* is
    one; None, logged by reason, leaves the caller its own path, never Building."""
    if principal.is_admin:
        _miss("operator")
        return None
    admission = (
        await session.execute(audience_statement(principal, benchmark_id))
    ).one_or_none()
    granted, member, live = admission or (False, False, False)
    for reason, failed in (("no_grant", not granted), ("organization", member)):
        if failed:
            _miss(reason)
            return None
    # A live published benchmark scores every account on the shared scope
    # (`visible_benchmark_runs`), so none of a reader's own rows is in their live read.
    # Review (lineage differs) shown invalid: on a live benchmark `~live` is false, so
    # the live read keeps `shared_ok` as readers do (`leaderboard_groups.py:381`); a
    # benchmark that is not live skips it, and still takes the extra check (scratch
    # PG18, 2026-12-17).
    # Review (read the stamp first) shown invalid: this check took 0.6 ms for an
    # ordinary reader and 37.8 ms for the heaviest, `reader_fresh` about 124 ms at 5,800
    # reader rows, so a refused reader never pays it (scratch PG18, 2026-12-17).
    if not live and not await session.scalar(
        no_extra_statement(principal, benchmark_id, settings_id)
    ):
        _miss("extra")
        return None
    # Review (read the owner's marks here) shown invalid: a change marking the owner's
    # board also makes `reader_fresh` false in its own commit, so a stale page leaves no
    # row and the caller reads as before, never Building from here (scratch PG18,
    # 2026-12-17).
    row = (
        await session.execute(stored_page_statement(benchmark_id, settings_id))
    ).one_or_none()
    return await _answer_reader_page(
        session,
        row,
        LeaderboardModelPage,
        flags,
        sort=sort,
        offset=offset,
        limit=limit,
        filters=filters,
    )


def _group_selection(
    benchmark_id: UUID, group_id: UUID, partition_id: str | None
) -> tuple[sa.ColumnElement[bool], ...]:
    """Select a saved group's named or default reader partition if it has a page."""
    row = AnalyzeReaderGroupStats
    return (
        row.benchmark_id == benchmark_id,
        row.group_id == group_id,
        row.partition_id == partition_id if partition_id else row.is_default.is_(True),
        row.page.is_not(None),
        row.page_id.is_not(None),
    )


def stored_group_page_statement(
    principal: Principal, benchmark_id: UUID, group_id: UUID, partition_id: str | None
) -> sa.Select[Any]:
    """Check admission, extra evidence and freshness in the snapshot of the page."""
    # Both modules load analyze_stats, which imports the page readers.
    from ge_api.services.benchmark_reader_totals import ORDINARY_AUDIENCE
    from ge_api.services.reader_changes import reader_fresh

    row, owner, manifest = (
        AnalyzeReaderGroupStats,
        AnalyzeGroupStats,
        LeaderboardTotalsAudience,
    )
    audience = (
        audience_statement(principal, benchmark_id)
        .where(CustomBenchmark.owner_id != principal.user_id)
        .subquery()
    )
    # A response also names the other partitions, so check the families of the group.
    covered = sa.select(sa.func.unnest(row.task_ids)).where(
        row.benchmark_id == benchmark_id, row.group_id == group_id
    )
    owner_time = (
        sa.select(owner.computed_at)
        .where(
            owner.benchmark_id == row.benchmark_id,
            owner.group_id == row.group_id,
            owner.partition_id == row.partition_id,
            owner.page_id.is_not(None),
        )
        .scalar_subquery()
    )
    return (
        sa.select(
            row.page,
            row.page_id,
            row.board_id,
            row.computed_at,
            row.evidence_parts,
            owner_time.label("owner_computed_at"),
        )
        .select_from(row)
        .join(manifest, manifest.benchmark_id == row.benchmark_id)
        .join(audience, sa.true())
        .where(
            *_group_selection(benchmark_id, group_id, partition_id),
            manifest.audience == ORDINARY_AUDIENCE,
            row.reader_generation == manifest.generation,
            row.base_generation == manifest.base_generation,
            audience.c.granted,
            ~audience.c.member,
            sa.or_(
                audience.c.live,
                ~sa.or_(*_extra_terms(principal, benchmark_id, covered)),
            ),
            reader_fresh(benchmark_id),
        )
    )


async def reader_stored_group_page(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    group_id: UUID,
    partition_id: str | None,
    *,
    sort: Sequence[SortKey],
    offset: int,
    limit: int,
    filters: FacetFilter | None = None,
) -> BenchmarkLeaderboardPage | None:
    """Read a fresh Standard partition for an ordinary non-owner reader."""
    if principal.is_admin:
        _miss("operator")
        return None
    task_ids = await session.scalar(
        sa.select(AnalyzeReaderGroupStats.task_ids).where(
            *_group_selection(benchmark_id, group_id, partition_id)
        )
    )
    if task_ids is None:
        _miss("stored")
        return None
    flags = await scores_state(session, task_ids)
    statement = stored_group_page_statement(
        principal, benchmark_id, group_id, partition_id
    )
    # Read flags first and keep them paired with the coverage they describe.
    row = (
        await session.execute(
            statement.where(AnalyzeReaderGroupStats.task_ids == task_ids)
        )
    ).one_or_none()
    return await _answer_reader_page(
        session,
        row,
        BenchmarkLeaderboardPage,
        flags,
        sort=sort,
        offset=offset,
        limit=limit,
        filters=filters,
    )


async def _answer_reader_page[PageT: BenchmarkLeaderboardPage](
    session: AsyncSession,
    row: Any,
    model: type[PageT],
    flags: tuple[bool, bool],
    *,
    sort: Sequence[SortKey],
    offset: int,
    limit: int,
    filters: FacetFilter | None,
) -> PageT | None:
    """Restore and validate stored evidence before applying the request's window."""
    page = None
    if (
        row is not None
        and isinstance(row.page, dict)
        and (
            not requires_workflow_enrichment(filters) or row.page.get(WORKFLOW_ENRICHED)
        )
        and await restore_evidence(
            session, row.board_id, row.page, row.page_id, parts=row.evidence_parts or {}
        )
    ):
        try:
            page = model.model_validate(row.page)
        except ValidationError:
            page = None
    if row is None or page is None:
        _miss("stored")
        return None
    updating, stale = flags
    return stored_page_window(
        page,
        filters=filters,
        sort=sort,
        offset=offset,
        limit=limit,
        updating=updating,
        stale=stale,
        computed_at=row.computed_at,
        # This page is stored after the owner's board, which the status names.
        board_computed_at=row.owner_computed_at,
    )
