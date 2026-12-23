"""What a reader sees of measured verdicts: only a comparison measure whose every run
group they read, since each row's Holm-adjusted p carries its siblings'."""

from __future__ import annotations

import functools
import math
from collections.abc import Iterable, Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import ComparisonOrigin, ComparisonVerdict, RunGroup
from ge_api.schemas import ComparisonVerdictRead
from ge_api.services.analyze_statistics import gap_error, match_holm, paired_p
from ge_api.services.metric_registry import VERDICT_MEASURES
from ge_api.services.run_group_visibility import (
    BoundViewer,
    group_trial_data_readable_to,
)
from ge_api.services.run_groups import RunGroupNotFound, evidence_readable_group_ids
from ge_core.ports.identity import Principal

_LABELS = {measure.key: measure.label for measure in VERDICT_MEASURES}
_ORDER = {measure.key: index for index, measure in enumerate(VERDICT_MEASURES)}


def _paired(row: ComparisonVerdict) -> dict[str, Any]:
    """A stored row's paired test, its raw p taken back from the gap and its spread."""
    # Review finding (PR 4310, a stored `mde` is already widened) does not hold: rows
    # hold `pair()`'s plain figures, and only the boards and `_read` call `match_holm`.
    p_t = None
    if row.delta is not None and row.mde is not None:
        sd = gap_error(row.mde, row.tasks) * math.sqrt(row.tasks)
        p_t = paired_p(row.delta, sd, row.tasks)
    return {
        "n": row.tasks,
        "delta": row.delta,
        "ci_low": row.ci_low,
        "ci_high": row.ci_high,
        "mde": row.mde,
        "p_t": p_t,
        "p_holm": row.p_holm,
    }


def _read(row: ComparisonVerdict) -> ComparisonVerdictRead:
    """One stored row, labeled from the registry (a retired measure shows its key), its
    plain 95% interval and detectable gap restated at the level its Holm p was held."""
    paired = _paired(row)
    # Where either p underflowed to 0 the plain interval stays; it excludes zero too.
    match_holm(paired, family=1)
    return ComparisonVerdictRead(
        comparison_id=row.comparison_id,
        group_id=row.group_id,
        baseline_group_id=row.baseline_group_id,
        measure=row.measure,
        label=_LABELS.get(row.measure, row.measure),
        verdict=row.verdict,
        tasks=row.tasks,
        delta=row.delta,
        ci_low=paired["ci_low"],
        ci_high=paired["ci_high"],
        mde=paired["mde"],
        wins=row.wins,
        losses=row.losses,
        p_holm=row.p_holm,
        computed_at=row.computed_at,
    )


@functools.cache
def _open_groups_statement(*, admin: bool) -> sa.Select[tuple[RunGroup]]:
    """The groups whose every trial a viewer of this kind may open, built once as
    `_shared_grants_statement` is, the viewer and the groups bound on each call."""
    return sa.select(RunGroup).where(
        RunGroup.group_id.in_(sa.bindparam("group_ids", type_=sa.Uuid, expanding=True)),
        group_trial_data_readable_to(BoundViewer(is_admin=admin)),
    )


async def _readable(
    session: AsyncSession, principal: Principal, rows: Sequence[ComparisonVerdict]
) -> set[tuple[UUID, str]]:
    """The (comparison, measure) families of *rows* whose every group and contributing
    trial this reader may open, since Holm adjusts each row's p by its siblings'."""
    if not rows:
        return set()
    wanted = {group for row in rows for group in (row.group_id, row.baseline_group_id)}
    groups = await session.scalars(
        _open_groups_statement(admin=principal.is_admin),
        {"viewer_id": principal.user_id, "group_ids": sorted(wanted)},
    )
    read = await evidence_readable_group_ids(session, list(groups), principal)
    hidden = {
        (row.comparison_id, row.measure)
        for row in rows
        if not {row.group_id, row.baseline_group_id} <= read
    }
    return {(row.comparison_id, row.measure) for row in rows} - hidden


async def group_verdicts(
    session: AsyncSession, principal: Principal, group_id: UUID
) -> list[ComparisonVerdictRead]:
    """The verdicts of the comparison *group_id* sits in, mean reward first: none for a
    lone run, or until every job of the comparison is done."""
    group = await session.get(RunGroup, group_id)
    if group is None or group_id not in await evidence_readable_group_ids(
        session, [group], principal
    ):
        raise RunGroupNotFound(f"no run group {group_id}")
    if group.comparison_id is None:
        return []
    rows = list(
        await session.scalars(
            sa.select(ComparisonVerdict).where(
                ComparisonVerdict.comparison_id == group.comparison_id
            )
        )
    )
    readable = await _readable(session, principal, rows)
    return sorted(
        (_read(row) for row in rows if (row.comparison_id, row.measure) in readable),
        key=lambda found: (
            found.group_id,
            _ORDER.get(found.measure, len(_ORDER)),
        ),
    )


async def _by_origin(
    session: AsyncSession, principal: Principal, chosen: sa.ColumnElement[bool]
) -> list[tuple[ComparisonOrigin, ComparisonVerdict]]:
    """The verdict rows of the comparisons *chosen* picks that this reader reads, oldest
    first, each with its origin."""
    found = list(
        (
            await session.execute(
                sa.select(ComparisonOrigin, ComparisonVerdict)
                .join(
                    ComparisonVerdict,
                    ComparisonVerdict.comparison_id == ComparisonOrigin.comparison_id,
                )
                .where(chosen)
                .order_by(ComparisonVerdict.computed_at)
            )
        ).tuples()
    )
    readable = await _readable(session, principal, [row for _, row in found])
    return [
        (origin, row)
        for origin, row in found
        if (row.comparison_id, row.measure) in readable
    ]


async def measured_by_issue(
    session: AsyncSession, principal: Principal, issue_ids: Iterable[UUID]
) -> dict[UUID, list[ComparisonVerdictRead]]:
    """The verdicts on each of *issue_ids* this reader reads, oldest first."""
    wanted = set(issue_ids)
    if not wanted:
        return {}
    measured: dict[UUID, list[ComparisonVerdictRead]] = {}
    for origin, row in await _by_origin(
        session, principal, ComparisonOrigin.issue_id.in_(wanted)
    ):
        assert origin.issue_id is not None
        measured.setdefault(origin.issue_id, []).append(_read(row))
    return measured


async def measured_for_analysis(
    session: AsyncSession, principal: Principal, analysis_id: UUID
) -> list[ComparisonVerdictRead]:
    """The verdicts of comparisons launched from *analysis_id* with no one issue named,
    since an issue's own verdicts stand beside that issue."""
    found = await _by_origin(
        session,
        principal,
        sa.and_(
            ComparisonOrigin.analysis_id == analysis_id,
            ComparisonOrigin.issue_id.is_(None),
        ),
    )
    return [_read(row) for _, row in found]
