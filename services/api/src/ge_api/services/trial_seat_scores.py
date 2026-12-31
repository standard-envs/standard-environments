"""Each team trial's per-agent score parts, which the run-list pass rebuilds: activity
for readers of the root, and the counted grade's overlay for readers of both."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any, NamedTuple
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    JobSubmission,
    RunListAsk,
    Trial,
    TrialSeatGrade,
    TrialSeatGradeReport,
    TrialSeatScorePart,
    TrialSeatScorePending,
    TrialTeamMember,
)
from ge_api.services.regrade import resolve_regrade_roots
from ge_api.services.seat_grade_resolution import resolve_seat_grade
from ge_api.services.trial_policy import counted_grade

#: The payload shape a reader accepts; any other version reads as ungraded.
PAYLOAD_VERSION = 1

#: A seat's grader number and whether the grader marked it not used.
SeatGrade = tuple[float | None, bool]


class SeatScoreScope(NamedTuple):
    """What one pass answers: the markers it read, the roots they touch, each root's
    trials (itself and its regrades) and the jobs of those trials."""

    markers: tuple[tuple[UUID, str, int], ...]
    roots: frozenset[UUID]
    trials: tuple[sa.Row[Any], ...]
    jobs: frozenset[UUID]


def activity_payload(members: Mapping[str, str | None]) -> dict[str, Any]:
    """Each seat as a reader of the root alone sees it: not used, or ungraded."""
    return {
        "version": PAYLOAD_VERSION,
        "seats": [
            {
                "seat": seat,
                "status": resolve_seat_grade(
                    activity_state=members[seat], has_counted_grade=False
                ).status,
            }
            for seat in sorted(members)
        ],
    }


def counted_payload(
    members: Mapping[str, str | None],
    report_status: str | None,
    grades: Mapping[str, SeatGrade],
) -> dict[str, Any] | None:
    """What the counted grade adds to the activity part, by seat: a score or a
    conflict, never an idle seat's number; None when it adds nothing."""
    seats: list[dict[str, Any]] = []
    for seat in sorted(members):
        score, not_used = grades.get(seat, (None, False))
        verdict = resolve_seat_grade(
            activity_state=members[seat],
            report_status=report_status,
            score=score,
            grader_not_used=not_used,
        )
        if verdict.score is not None:
            seats.append({"seat": seat, "score": verdict.score})
        elif verdict.conflict:
            seats.append({"seat": seat, "conflict": True})
    return {"version": PAYLOAD_VERSION, "seats": seats} if seats else None


def _has_team(trial_id: Any) -> sa.ColumnElement[bool]:
    """Whether the trial has stored team members."""
    return sa.exists().where(TrialTeamMember.trial_id == trial_id)


def _touched(job_ids: Collection[UUID]) -> sa.CompoundSelect[Any]:
    """The trials whose root a write to *job_ids* may have changed: their team trials
    and regrades, the trials they regrade, and the roots of parts stored from them."""
    asked = sa.any_(uuid_array(job_ids))
    part = TrialSeatScorePart
    return sa.union(
        sa.select(Trial.trial_id).where(
            Trial.job_id == asked, _has_team(Trial.trial_id)
        ),
        sa.select(Trial.trial_id)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .where(Trial.job_id == asked, JobSubmission.retry_of_trial_id.is_not(None)),
        sa.select(JobSubmission.retry_of_trial_id).where(
            JobSubmission.job_id == asked, JobSubmission.retry_of_trial_id.is_not(None)
        ),
        *(
            sa.select(part.root_trial_id).where(column == asked)
            for column in (part.root_job_id, part.grade_job_id, part.subject_job_id)
        ),
    )


def _lineage(roots: Collection[UUID]) -> sa.Select[Any]:
    """Each team root of *roots* with every regrade below it, its job, whether that is
    purged, and whether the Grades panel counts it for the root."""
    below = (
        sa.select(Trial.trial_id, Trial.trial_id.label("root_id"))
        .where(
            Trial.trial_id == sa.any_(uuid_array(roots)),
            Trial.job_id.is_not(None),
            _has_team(Trial.trial_id),
        )
        .cte("below", recursive=True)
    )
    regrade, job = aliased(Trial), aliased(JobSubmission)
    below = below.union(
        sa.select(regrade.trial_id, below.c.root_id)
        .join(job, job.job_id == regrade.job_id)
        .join(below, below.c.trial_id == job.retry_of_trial_id)
    )
    # `trial_gradings` weighs the root and its direct regrades, never a deeper one.
    weighed = sa.or_(
        Trial.trial_id == below.c.root_id,
        JobSubmission.retry_of_trial_id == below.c.root_id,
    )
    return (
        sa.select(
            below.c.root_id,
            Trial.trial_id,
            Trial.job_id,
            JobSubmission.purged_at.is_not(None).label("purged"),
            sa.and_(weighed, counted_grade(Trial)).label("counted"),
        )
        .join(Trial, Trial.trial_id == below.c.trial_id)
        .outerjoin(JobSubmission, JobSubmission.job_id == Trial.job_id)
    )


async def seat_score_scope(
    session: AsyncSession, job_ids: Collection[UUID]
) -> SeatScoreScope:
    """Read what a pass over *job_ids* answers, under its lock: the markers first, so a
    write that commits after them keeps its own and stays hidden until the next pass."""
    pending = TrialSeatScorePending
    markers = await session.execute(
        sa.select(pending.job_id, pending.scope, pending.ask_id).where(
            pending.job_id == sa.any_(uuid_array(job_ids))
        )
    )
    captured = tuple((job_id, scope, ask_id) for job_id, scope, ask_id in markers)
    touched = set(await session.scalars(_touched(job_ids)))
    if not touched:
        return SeatScoreScope(captured, frozenset(), (), frozenset())
    trials = await session.scalars(
        sa.select(Trial).where(Trial.trial_id == sa.any_(uuid_array(touched)))
    )
    resolved = await resolve_regrade_roots(session, list(trials), check_source=False)
    roots = {root.trial.trial_id for root in resolved.values() if not root.cyclic}
    rows = tuple((await session.execute(_lineage(roots))).all()) if roots else ()
    # A touched trial that is no root now may still have the parts it had as one.
    return SeatScoreScope(
        captured,
        frozenset(roots | touched),
        rows,
        frozenset(row.job_id for row in rows),
    )


async def _payloads(
    session: AsyncSession, counted: Mapping[UUID, UUID | None]
) -> dict[UUID, tuple[dict[str, Any], dict[str, Any] | None]]:
    """The activity and counted payloads of each root in *counted*, which names the
    trial holding its counted grade, or None."""
    members: dict[UUID, dict[str, str | None]] = {}
    member = TrialTeamMember
    for root, seat, state in await session.execute(
        sa.select(member.trial_id, member.seat_name, member.activity_state).where(
            member.trial_id == sa.any_(uuid_array(counted))
        )
    ):
        members.setdefault(root, {})[seat] = state
    statuses: dict[UUID, str] = {}
    grades: dict[UUID, dict[str, SeatGrade]] = {}
    report, grade = TrialSeatGradeReport, TrialSeatGrade
    graded = [trial_id for trial_id in counted.values() if trial_id is not None]
    if graded:
        for trial_id, status, seat, score, not_used in await session.execute(
            sa.select(
                report.grade_trial_id,
                report.status,
                grade.seat_name,
                grade.score,
                grade.grader_not_used,
            )
            .outerjoin(grade, grade.grade_trial_id == report.grade_trial_id)
            .where(report.grade_trial_id == sa.any_(uuid_array(graded)))
        ):
            statuses[trial_id] = status
            if seat is not None:
                grades.setdefault(trial_id, {})[seat] = (score, not_used)
    return {
        root: (
            activity_payload(members[root]),
            None
            if graded_by is None
            else counted_payload(
                members[root], statuses.get(graded_by), grades.get(graded_by, {})
            ),
        )
        for root, graded_by in counted.items()
        if root in members
    }


async def _parts(
    session: AsyncSession, trials: Collection[sa.Row[Any]]
) -> dict[tuple[UUID, str], dict[str, Any]]:
    """Every part the *trials* of a scope should have, by its primary key."""
    roots = {row.root_id: row for row in trials if row.trial_id == row.root_id}
    counting: dict[UUID, list[sa.Row[Any]]] = {root: [] for root in roots}
    for row in trials:
        if row.counted:
            counting[row.root_id].append(row)
    # Two counted trials in one replacing job leave no rule to choose by: none counts.
    chosen = {
        root: held[0] if len(held) == 1 else None for root, held in counting.items()
    }
    payloads = await _payloads(
        session,
        {root: None if row is None else row.trial_id for root, row in chosen.items()},
    )
    blank = dict.fromkeys(TrialSeatScorePart.__table__.columns.keys())
    parts: dict[tuple[UUID, str], dict[str, Any]] = {}

    def add(subject: UUID, part: str, root: UUID, **values: Any) -> None:
        """Add one part of *root* with the root's own job and purge state."""
        parts[subject, part] = {
            **blank,
            "subject_trial_id": subject,
            "part": part,
            "root_trial_id": root,
            "root_job_id": roots[root].job_id,
            "root_purged": roots[root].purged,
            **values,
        }

    for root, (activity, overlay) in payloads.items():
        add(root, "activity", root, payload=activity)
        if overlay is not None and (grade := chosen[root]) is not None:
            add(
                root,
                "counted",
                root,
                grade_trial_id=grade.trial_id,
                grade_job_id=grade.job_id,
                grade_purged=grade.purged,
                payload=overlay,
            )
    for row in trials:
        if row.trial_id != row.root_id and row.root_id in payloads:
            add(
                row.trial_id,
                "root_link",
                row.root_id,
                subject_job_id=row.job_id,
                subject_purged=row.purged,
            )
    return parts


async def store_seat_scores(session: AsyncSession, scope: SeatScoreScope) -> None:
    """Make the stored parts of *scope*'s roots the calculated ones and delete exactly
    its markers, in the pass's transaction; an unchanged part is not written."""
    table = TrialSeatScorePart.__table__
    key = (table.c.subject_trial_id, table.c.part)
    if scope.roots:
        wanted = await _parts(session, scope.trials) if scope.trials else {}
        held = await session.execute(
            sa.select(table).where(
                table.c.root_trial_id == sa.any_(uuid_array(scope.roots))
            )
        )
        stored = {
            (row["subject_trial_id"], row["part"]): dict(row) for row in held.mappings()
        }
        if gone := list(set(stored) - set(wanted)):
            await session.execute(
                sa.delete(TrialSeatScorePart).where(
                    in_arrays(
                        key,
                        uuid_array(subject for subject, _part in gone),
                        text_array(part for _subject, part in gone),
                    )
                )
            )
        if moved := [row for name, row in wanted.items() if stored.get(name) != row]:
            statement = insert(TrialSeatScorePart)
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=list(key),
                    set_={
                        column.name: statement.excluded[column.name]
                        for column in table.columns
                        if not column.primary_key
                    },
                ),
                moved,
            )
    if scope.markers:
        pending = TrialSeatScorePending
        await session.execute(
            sa.delete(pending).where(
                in_arrays(
                    (pending.job_id, pending.scope, pending.ask_id),
                    uuid_array(job_id for job_id, _scope, _ask in scope.markers),
                    text_array(name for _job, name, _ask in scope.markers),
                    sa.literal(
                        [ask for _job, _scope, ask in scope.markers],
                        sa.ARRAY(sa.BigInteger),
                    ),
                )
            )
        )


def orphaned_jobs() -> sa.Select[Any]:
    """The jobs with a marker and no ask: a worker older than this writer answered the
    ask and left the marker, which would hide the job's parts for good."""
    pending = TrialSeatScorePending
    return (
        sa.select(pending.job_id)
        .where(~sa.exists().where(RunListAsk.job_id == pending.job_id))
        .distinct()
    )


def unseeded_jobs() -> sa.Select[Any]:
    """The jobs of the team trials that root a run and have no activity part yet."""
    part = TrialSeatScorePart
    stored = sa.exists().where(
        part.subject_trial_id == Trial.trial_id, part.part == "activity"
    )
    return (
        sa.select(Trial.job_id)
        .outerjoin(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .where(
            Trial.job_id.is_not(None),
            JobSubmission.retry_of_trial_id.is_(None),
            _has_team(Trial.trial_id),
            ~stored,
        )
        .distinct()
    )
