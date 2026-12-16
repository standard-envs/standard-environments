"""A dataset's leaderboard rounds, built from one scoring read into stored rows."""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import aggregate_order_by, insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.base import text_array, uuid_array
from ge_api.db.tables import (
    Analysis,
    AnalyzeBoardPart,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CompletedRound,
    JobSubmission,
    StoredDatasetRoundRow,
    StoredDatasetRounds,
    Task,
    Trial,
    TrialOutcome,
    User,
)
from ge_api.schemas import DatasetLeaderboardProgressRead, DatasetRoundKey
from ge_api.services.analyze_parts import MARK, marks_of, serves_stored_page
from ge_api.services.dataset_leaderboard import (
    ROUND_KEYS,
    DatasetLeaderboard,
    community_scope,
    dataset_rounds,
    incomplete_round_order,
    numbered_stored_trials,
    pinned_task,
    progress_configuration,
    progress_read,
    round_matches,
    round_row,
    round_shares,
)
from ge_api.services.effective_effort import observed_efforts
from ge_api.services.score_state import scores_state
from ge_api.services.visibility import public_task_clause, trial_readable_to
from ge_core.process_logging import info_line

#: Its `leaderboard_building` lines are counted in production, so they reach the log
#: under the API's WARNING root.
logger = info_line(__name__)

# What a row holds in its own columns or only in the statement, so not in its payload.
# Review: `round_id` and `latest_analysis_id` are joined when a row is read, because the
# round registry and new analyses change after a build.
_NOT_PAYLOAD = frozenset(
    (
        *ROUND_KEYS,
        "score",
        "completed_at",
        "covered_tasks",
        "member_count",
        "member_ids",
        "members",
        "complete",
        "missing_ordinals",
        "dependencies",
    )
)


@dataclass(frozen=True, slots=True)
class StoredRound:
    """One round as the build stores it: its columns, payload and the tasks it lacks."""

    config_digest: str
    round_pool: str
    round_number: int
    complete: bool
    score: float
    completed_at: datetime
    covered_tasks: int
    payload: dict[str, Any]
    missing_ordinals: list[int] | None


@dataclass(frozen=True, slots=True)
class StoredDatasetBuild:
    """A dataset's stored rounds with their member, trial, and gap task ids."""

    task_ids: list[UUID]
    trial_ids: list[UUID]
    rounds: list[StoredRound]
    gap_task_ids: list[UUID] = ()  # type: ignore[assignment]
    complete_round_count: int = 0


def _encode(value: Any) -> Any:
    """Turn a Decimal, datetime or UUID into its JSON number or string."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    raise TypeError(f"cannot store {type(value).__name__}")


def round_payload(row: Mapping[Any, Any]) -> dict[str, Any]:
    """The fields of a round row that no column holds; a contributor keeps its user id,
    and its name is read when the row is read."""
    # Review: a NaN cost or runtime fails here as on the live board, whose JSONResponse
    # refuses NaN; the fix belongs where a measurement is accepted, not in this write.
    payload = {
        key: json.loads(json.dumps(value, default=_encode))
        for key, value in row.items()
        if key not in _NOT_PAYLOAD
    }
    payload["contributors"] = [
        {key: share[key] for key in ("user_id", "attributed", "task_count")}
        for share in row["contributors"]
    ]
    return payload


async def dataset_rounds_for_store(
    session: AsyncSession, dataset_id: UUID
) -> StoredDatasetBuild:
    """Score the dataset's rounds in one statement: its members, the rounds a signed-in
    reader is offered, their shares and gaps, and every trial their numbering uses."""
    member_ids = (
        sa.select(
            sa.func.array_agg(
                aggregate_order_by(
                    CanonicalDatasetTask.task_id, CanonicalDatasetTask.ordinal
                )
            )
        )
        .where(CanonicalDatasetTask.dataset_id == dataset_id)
        .scalar_subquery()
    )
    member_ordinals = (
        sa.select(
            sa.func.array_agg(
                aggregate_order_by(
                    CanonicalDatasetTask.ordinal, CanonicalDatasetTask.ordinal
                )
            )
        )
        .where(CanonicalDatasetTask.dataset_id == dataset_id)
        .scalar_subquery()
    )
    numbered = numbered_stored_trials(community_scope(dataset_id))
    relation = dataset_rounds(dataset_id, sa.true(), numbered=numbered)
    stored = sa.union_all(
        sa.select(*relation.complete.c, sa.true().label("complete")),
        sa.select(*relation.incomplete.c, sa.false().label("complete")),
    ).cte("stored_round_set")
    contributors, judges = round_shares(relation.eligible, stored)
    gap_eligible = relation.eligible.alias("gap_eligible_trial")
    gaps = (
        sa.select(
            *(stored.c[key] for key in ROUND_KEYS),
            sa.func.array_agg(
                aggregate_order_by(
                    CanonicalDatasetTask.ordinal, CanonicalDatasetTask.ordinal
                )
            ).label("missing_ordinals"),
        )
        .select_from(stored)
        .join(CanonicalDatasetTask, CanonicalDatasetTask.dataset_id == dataset_id)
        .join(Task, pinned_task())
        .outerjoin(
            gap_eligible,
            sa.and_(
                round_matches(gap_eligible, stored),
                gap_eligible.c.task_id == CanonicalDatasetTask.task_id,
            ),
        )
        .where(
            ~stored.c.complete, gap_eligible.c.task_id.is_(None), public_task_clause()
        )
        .group_by(*(stored.c[key] for key in ROUND_KEYS))
        .cte("stored_round_gaps")
    )
    pairs = sa.union_all(
        *(
            sa.select(
                *(numbered.c[key] for key in ROUND_KEYS),
                numbered.c[column].label("trial"),
            ).where(numbered.c[column].is_not(None))
            for column in ("trial_id", "root_trial_id")
        )
    ).cte("round_dependency_pairs")
    dependencies = (
        sa.select(
            *(pairs.c[key] for key in ROUND_KEYS),
            sa.func.array_agg(sa.distinct(pairs.c.trial)).label("dependencies"),
        )
        .group_by(*(pairs.c[key] for key in ROUND_KEYS))
        .cte("round_dependencies")
    )
    result = await session.execute(
        sa.select(
            relation.total.c.member_count.label("members"),
            member_ids.label("member_ids"),
            member_ordinals.label("member_ordinals"),
            *stored.c,
            judges.c.judges,
            contributors.c.contributors,
            gaps.c.missing_ordinals,
            dependencies.c.dependencies,
        )
        .select_from(relation.total)
        .outerjoin(stored, sa.true())
        .outerjoin(judges, round_matches(stored, judges))
        .outerjoin(contributors, round_matches(stored, contributors))
        .outerjoin(gaps, round_matches(stored, gaps))
        .outerjoin(dependencies, round_matches(stored, dependencies))
    )
    fetched = result.mappings().all()
    rows = [row for row in fetched if row["config_digest"] is not None]
    task_ids = list(fetched[0]["member_ids"] or []) if fetched else []
    ordinals = list(fetched[0].get("member_ordinals") or []) if fetched else []
    ordinal_to_task = (
        dict(zip(ordinals, task_ids, strict=True))
        if len(ordinals) == len(task_ids)
        else {idx + 1: task_id for idx, task_id in enumerate(task_ids)}
    )
    trial_ids = {trial for row in rows for trial in row["dependencies"]}
    # Review finding (hidden member enters `gap_task_ids`) does not hold: `gaps` CTE
    # filters `public_task_clause()` before aggregating `missing_ordinals`, so hidden
    # members never appear in `missing_ordinals` or `gap_task_ids`.
    gap_task_ids = sorted(
        {
            ordinal_to_task[ordinal]
            for row in rows
            if not row["complete"]
            for ordinal in (row["missing_ordinals"] or ())
            if ordinal in ordinal_to_task
        }
    )
    complete_round_count = sum(1 for row in rows if row["complete"])
    return StoredDatasetBuild(
        task_ids=task_ids,
        trial_ids=sorted(trial_ids),
        gap_task_ids=gap_task_ids,
        complete_round_count=complete_round_count,
        rounds=[
            StoredRound(
                config_digest=row["config_digest"],
                round_pool=row["round_pool"],
                round_number=row["round_number"],
                complete=row["complete"],
                score=float(row["score"]),
                completed_at=row["completed_at"],
                covered_tasks=row["covered_tasks"],
                payload=round_payload(row),
                missing_ordinals=row["missing_ordinals"],
            )
            for row in rows
        ],
    )


async def _lock_header(session: AsyncSession, dataset_id: UUID) -> int:
    """Take the dataset's header row, an empty one if it has none, until the commit;
    returns its current `withdrawal_seq`."""
    seq = await session.scalar(
        insert(StoredDatasetRounds)
        .values(dataset_id=dataset_id, task_ids=[], trial_ids=[])
        .on_conflict_do_update(
            index_elements=["dataset_id"], set_={"computed_at": sa.func.now()}
        )
        .returning(StoredDatasetRounds.withdrawal_seq)
    )
    return int(seq or 0)


async def build_dataset_rounds(
    session: AsyncSession, dataset_id: UUID
) -> StoredDatasetBuild:
    """Replace the dataset's stored rows with a fresh build on one session, keeping its
    board id."""
    # Lock the header first: a later build waits here, then scores what the earlier
    # one committed, so it never overwrites newer rows with older ones.
    await _lock_header(session, dataset_id)
    built = await dataset_rounds_for_store(session, dataset_id)
    await _replace_rows(session, dataset_id, built)
    return built


async def write_dataset_rounds(
    session: AsyncSession,
    dataset_id: UUID,
    built: StoredDatasetBuild,
    *,
    clearing_mark_digest: str | None = None,
) -> None:
    """Replace the dataset's stored rows with *built*, scored on another session."""
    await _lock_header(session, dataset_id)
    await _replace_rows(
        session, dataset_id, built, clearing_mark_digest=clearing_mark_digest
    )


async def _replace_rows(
    session: AsyncSession,
    dataset_id: UUID,
    built: StoredDatasetBuild,
    *,
    clearing_mark_digest: str | None = None,
) -> None:
    """Write *built* over the dataset's header and rows; its header row is locked."""
    now = sa.func.now()
    public_task_ids = (
        list(
            await session.scalars(
                sa.select(Task.task_id).where(
                    Task.task_id == sa.any_(uuid_array(built.task_ids)),
                    public_task_clause(),
                )
            )
        )
        if built.task_ids
        else []
    )
    updating, stale = (
        await scores_state(session, public_task_ids)
        if public_task_ids
        else (False, False)
    )
    board_id = await session.scalar(
        sa.select(StoredDatasetRounds.board_id).where(
            StoredDatasetRounds.dataset_id == dataset_id
        )
    )
    marks = await marks_of(session, [board_id]) if board_id is not None else {}
    mark = marks.get(board_id) if board_id is not None else None
    remaining_mark = mark is not None and (
        clearing_mark_digest is None or mark[0] != clearing_mark_digest
    )
    await session.execute(
        sa.update(StoredDatasetRounds)
        .where(StoredDatasetRounds.dataset_id == dataset_id)
        .values(
            task_ids=built.task_ids,
            trial_ids=built.trial_ids,
            gap_task_ids=list(built.gap_task_ids),
            complete_round_count=built.complete_round_count,
            task_count=len(built.task_ids),
            published=True,
            scores_updating=updating or remaining_mark,
            scores_stale=stale if built.task_ids else False,
            computed_at=now,
            stored_at=now,
        )
    )
    await session.execute(
        sa.delete(StoredDatasetRoundRow).where(
            StoredDatasetRoundRow.dataset_id == dataset_id
        )
    )
    session.add_all(
        StoredDatasetRoundRow(
            dataset_id=dataset_id,
            config_digest=stored.config_digest,
            round_pool=stored.round_pool,
            round_number=stored.round_number,
            complete=stored.complete,
            score=stored.score,
            completed_at=stored.completed_at,
            covered_tasks=stored.covered_tasks,
            payload=stored.payload,
            missing_ordinals=stored.missing_ordinals,
        )
        for stored in built.rounds
    )
    await session.flush()


async def create_dataset_headers(
    session: AsyncSession, dataset_ids: Collection[UUID] | None = None
) -> int:
    """Insert an unbuilt header (no rows, `stored_at` null) for each published dataset
    without one, all or *dataset_ids*, in one statement; returns how many."""
    empty: sa.ColumnClause[Any] = sa.literal_column("'{}'::uuid[]")
    missing = sa.select(CanonicalDatasetPublication.dataset_id, empty, empty).where(
        ~sa.exists().where(
            StoredDatasetRounds.dataset_id == CanonicalDatasetPublication.dataset_id
        )
    )
    if dataset_ids is not None:
        missing = missing.where(
            CanonicalDatasetPublication.dataset_id == sa.any_(uuid_array(dataset_ids))
        )
    # The server fills `board_id` per row; a Python default would run once for all.
    made = await session.execute(
        insert(StoredDatasetRounds)
        .from_select(
            ["dataset_id", "task_ids", "trial_ids"], missing, include_defaults=False
        )
        .on_conflict_do_nothing(index_elements=["dataset_id"])
    )
    return made.rowcount  # type: ignore[attr-defined]


def stored_round(row: StoredDatasetRoundRow) -> dict[str, Any]:
    """A stored row as the leaderboard assemblers read a round: columns and payload."""
    return {
        **row.payload,
        "config_digest": row.config_digest,
        "round_pool": row.round_pool,
        "round_number": row.round_number,
        "score": row.score,
        "completed_at": row.completed_at,
        "covered_tasks": row.covered_tasks,
    }


async def with_names(
    session: AsyncSession, rounds: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Each round's contributor shares with the display name its user has now."""
    users = {
        share["user_id"]
        for round_ in rounds
        for share in round_["contributors"]
        if share["user_id"] is not None
    }
    names: dict[Any, str | None] = {}
    if users:
        named = await session.execute(
            sa.select(User.user_id, User.display_name).where(
                User.user_id == sa.any_(text_array(users))
            )
        )
        names = dict(named.tuples().all())
    return [
        {
            **round_,
            "contributors": [
                {**share, "display_name": names.get(share["user_id"])}
                for share in round_["contributors"]
            ],
        }
        for round_ in rounds
    ]


def _unpack_stored_row(row: Mapping[Any, Any], *, prefix: str = "") -> dict[str, Any]:
    """Unpack one stored round's columns and JSON payload from a query mapping."""
    return {
        **row[f"{prefix}payload"],
        "config_digest": row[f"{prefix}config_digest"],
        "round_pool": row[f"{prefix}round_pool"],
        "round_number": row[f"{prefix}round_number"],
        "score": row[f"{prefix}score"],
        "completed_at": row[f"{prefix}completed_at"],
        "covered_tasks": row[f"{prefix}covered_tasks"],
    }


def _has_public_missing_task(dataset_id: UUID) -> sa.ColumnElement[bool]:
    """Whether a stored incomplete row still has at least one public missing task."""
    return sa.exists(
        sa.select(sa.literal(1))
        .select_from(CanonicalDatasetTask)
        .join(Task, pinned_task())
        .where(
            CanonicalDatasetTask.dataset_id == dataset_id,
            CanonicalDatasetTask.ordinal
            == sa.any_(StoredDatasetRoundRow.missing_ordinals),
            public_task_clause(),
        )
    )


def _has_hidden_pinned_member(dataset_id: UUID) -> sa.ColumnElement[bool]:
    """Whether any pinned dataset member is missing or no longer public."""
    return sa.exists(
        sa.select(sa.literal(1))
        .select_from(CanonicalDatasetTask)
        .outerjoin(Task, pinned_task())
        .where(
            CanonicalDatasetTask.dataset_id == dataset_id,
            sa.or_(Task.task_id.is_(None), ~public_task_clause()),
        )
    )


def _has_board_mark() -> sa.ColumnElement[bool]:
    """Whether this stored board currently holds any pending rebuild mark."""
    return sa.exists(
        sa.select(sa.literal(1))
        .select_from(AnalyzeBoardPart)
        .where(
            AnalyzeBoardPart.board_id == StoredDatasetRounds.board_id,
            AnalyzeBoardPart.part == MARK,
        )
    )


def _has_queued_scores(dataset_id: UUID) -> sa.ColumnElement[bool]:
    """Whether any direct or returned-fork family of `dataset_id` is queued."""
    # Deferred to break `analyze_stats -> stored_dataset_rounds -> leaderboard_totals`.
    from ge_api.services.leaderboard_totals import _dataset_queued

    return _dataset_queued(sa.literal(dataset_id, sa.Uuid))


def _dependencies_revoked_expr() -> sa.ColumnElement[bool]:
    """Whether any stored dependency trial lost public visibility or was purged."""
    unpurged = ~sa.exists().where(
        JobSubmission.job_id == Trial.job_id,
        JobSubmission.purged_at.is_not(None),
    ).correlate(Trial)
    # A lineage root whose surviving regrade is still in `trial_ids` remains admitted
    # on rebuild (`_scoped_stored_trials` enforces visibility/purge on the regrade).
    root_of_kept_regrade = (
        sa.exists()
        .where(
            TrialOutcome.trial_id == sa.any_(StoredDatasetRounds.trial_ids),
            TrialOutcome.trial_id != Trial.trial_id,
            TrialOutcome.root_trial_id == Trial.trial_id,
        )
        .correlate(Trial, StoredDatasetRounds)
    )
    public_trials = (
        sa.select(sa.func.count())
        .select_from(Trial)
        .where(
            Trial.trial_id == sa.any_(StoredDatasetRounds.trial_ids),
            sa.or_(
                sa.and_(Trial.job_id.is_not(None), trial_readable_to(None), unpurged),
                root_of_kept_regrade,
            ),
        )
        .correlate(StoredDatasetRounds)
        .scalar_subquery()
    )
    return public_trials < sa.func.coalesce(
        sa.func.cardinality(StoredDatasetRounds.trial_ids), 0
    )


async def _held_stored_digests(
    session: AsyncSession, dataset_id: UUID, held_round: DatasetRoundKey
) -> list[str]:
    """Stored digests of incomplete rounds matching *held_round*'s published digest."""
    table = StoredDatasetRoundRow
    candidates = (
        (
            await session.execute(
                sa.select(table.config_digest, table.payload["config"]).where(
                    table.dataset_id == dataset_id,
                    ~table.complete,
                    _has_public_missing_task(dataset_id),
                    table.round_pool == held_round.round_pool,
                    table.round_number == held_round.round_number,
                )
            )
        )
        .tuples()
        .all()
    )
    return [
        digest
        for digest, config in candidates
        if progress_configuration(config, digest, [], [], levels=()).digest
        == held_round.config_digest
    ]


def _nearest_stored_cte(
    dataset_id: UUID,
    incomplete_offset: int,
    *,
    section: Literal["all", "completed", "progress"],
    held_round: DatasetRoundKey | None,
    digests: list[str],
) -> sa.CTE:
    """One-row CTE picking the held or offset stored incomplete round and its offset."""
    table = StoredDatasetRoundRow
    selectable_incomplete = (
        table.dataset_id == dataset_id,
        ~table.complete,
        _has_public_missing_task(dataset_id),
    )
    columns = (
        table.config_digest,
        table.round_pool,
        table.round_number,
        table.score,
        table.completed_at,
        table.covered_tasks,
        table.payload,
        table.missing_ordinals,
    )
    order = incomplete_round_order(table)
    if held_round is not None and digests and section != "completed":
        ranked_inc = (
            sa.select(
                *columns,
                (sa.func.row_number().over(order_by=order) - 1).label("position"),
            )
            .where(*selectable_incomplete)
            .subquery("ranked_stored_incomplete")
        )
        is_held = sa.and_(
            ranked_inc.c.config_digest == sa.any_(text_array(digests)),
            ranked_inc.c.round_pool == held_round.round_pool,
            ranked_inc.c.round_number == held_round.round_number,
        )
        return (
            sa.select(ranked_inc)
            .where(sa.or_(is_held, ranked_inc.c.position == incomplete_offset))
            .order_by(sa.case((is_held, 0), else_=1), ranked_inc.c.position)
            .limit(1)
            .cte("nearest_stored_incomplete")
        )
    return (
        sa.select(*columns, sa.literal(incomplete_offset).label("position"))
        .where(
            *selectable_incomplete,
            sa.true() if section != "completed" else sa.false(),
        )
        .order_by(*order)
        .limit(1)
        .offset(incomplete_offset)
        .cte("nearest_stored_incomplete")
    )


def _stored_snapshot_query(
    dataset_id: UUID,
    *,
    limit: int,
    offset: int,
    incomplete_offset: int,
    missing_limit: int,
    missing_offset: int,
    section: Literal["all", "completed", "progress"],
    held_round: DatasetRoundKey | None,
    held_digests: list[str],
    require_settled_public: bool = False,
) -> sa.Select[Any]:
    """One SQL statement reading header, dependency validity, counts, completed page,
    nearest incomplete round and SQL-paged public missing tasks in one snapshot."""
    table = StoredDatasetRoundRow
    mine = table.dataset_id == dataset_id
    complete_total = (
        sa.select(sa.func.count())
        .select_from(table)
        .where(mine, table.complete)
        .scalar_subquery()
        if section != "progress"
        else sa.literal(0)
    )
    incomplete_total_sq = (
        sa.select(sa.func.count())
        .select_from(table)
        .where(mine, ~table.complete, _has_public_missing_task(dataset_id))
        .scalar_subquery()
        if section != "completed"
        else sa.literal(0)
    )
    ranked_page = (
        sa.select(
            table.config_digest,
            table.round_pool,
            table.round_number,
            table.score,
            table.completed_at,
            table.covered_tasks,
            table.payload,
        )
        .where(
            mine,
            table.complete,
            sa.true() if section != "progress" else sa.false(),
        )
        .order_by(
            table.score.desc(),
            table.completed_at.desc(),
            table.config_digest,
            table.round_pool,
            table.round_number,
        )
        .limit(limit)
        .offset(offset)
        .cte("stored_round_page")
    )
    nearest = _nearest_stored_cte(
        dataset_id,
        incomplete_offset,
        section=section,
        held_round=held_round,
        digests=held_digests,
    )
    latest_analysis = (
        sa.select(Analysis.analysis_id)
        .where(
            Analysis.round_id == CompletedRound.round_id,
            Analysis.status == AnalysisStatus.READY,
            ~Analysis.owner_only,
        )
        .order_by(
            Analysis.round_revision.desc(),
            Analysis.created_at.desc(),
            Analysis.analysis_id.desc(),
        )
        .limit(1)
        .correlate(CompletedRound)
        .scalar_subquery()
    )
    public_missing_where = (
        CanonicalDatasetTask.dataset_id == dataset_id,
        CanonicalDatasetTask.ordinal == sa.any_(nearest.c.missing_ordinals),
        public_task_clause(),
    )
    missing_window = (
        sa.select(
            CanonicalDatasetTask.task_id.label("missing_task_id"),
            CanonicalDatasetTask.harbor_name.label("missing_task_name"),
            CanonicalDatasetTask.ordinal.label("missing_task_ordinal"),
            Task.version.label("missing_task_version"),
        )
        .select_from(CanonicalDatasetTask)
        .join(Task, pinned_task())
        .join(nearest, sa.true())
        .where(*public_missing_where)
        .order_by(CanonicalDatasetTask.ordinal)
        .limit(missing_limit)
        .offset(missing_offset)
        .subquery("stored_missing_task_window")
    )
    missing_tasks_sq = (
        sa.select(
            sa.func.jsonb_agg(
                aggregate_order_by(
                    sa.func.jsonb_build_object(
                        "task_id",
                        missing_window.c.missing_task_id,
                        "name",
                        missing_window.c.missing_task_name,
                        "task_version",
                        missing_window.c.missing_task_version,
                    ),
                    missing_window.c.missing_task_ordinal,
                )
            )
        )
        .select_from(missing_window)
        .scalar_subquery()
    )
    missing_total_sq = (
        sa.select(sa.func.count())
        .select_from(CanonicalDatasetTask)
        .join(Task, pinned_task())
        .join(nearest, sa.true())
        .where(*public_missing_where)
        .scalar_subquery()
    )
    return (
        sa.select(
            StoredDatasetRounds.stored_at,
            StoredDatasetRounds.task_count,
            StoredDatasetRounds.published,
            _dependencies_revoked_expr().label("dependencies_revoked"),
            *(
                [
                    _has_hidden_pinned_member(dataset_id).label("has_hidden_member"),
                    _has_queued_scores(dataset_id).label("has_queued_scores"),
                    _has_board_mark().label("has_board_mark"),
                ]
                if require_settled_public
                else []
            ),
            complete_total.label("total"),
            incomplete_total_sq.label("progress_total"),
            ranked_page.c.config_digest,
            ranked_page.c.round_pool,
            ranked_page.c.round_number,
            ranked_page.c.score,
            ranked_page.c.completed_at,
            ranked_page.c.covered_tasks,
            ranked_page.c.payload,
            CompletedRound.round_id,
            latest_analysis.label("latest_analysis_id"),
            nearest.c.config_digest.label("progress_config_digest"),
            nearest.c.round_pool.label("progress_round_pool"),
            nearest.c.round_number.label("progress_round_number"),
            nearest.c.score.label("progress_score"),
            nearest.c.completed_at.label("progress_completed_at"),
            nearest.c.covered_tasks.label("progress_covered_tasks"),
            nearest.c.payload.label("progress_payload"),
            nearest.c.position.label("nearest_position"),
            (missing_tasks_sq if section != "completed" else sa.null()).label(
                "progress_missing_tasks"
            ),
            (missing_total_sq if section != "completed" else sa.literal(0)).label(
                "progress_missing_total"
            ),
        )
        .select_from(StoredDatasetRounds)
        .outerjoin(ranked_page, sa.true())
        .outerjoin(
            CompletedRound,
            sa.and_(
                CompletedRound.dataset_id == dataset_id,
                CompletedRound.config_digest == ranked_page.c.config_digest,
                CompletedRound.round_pool == ranked_page.c.round_pool,
                CompletedRound.round_number == ranked_page.c.round_number,
            ),
        )
        .outerjoin(nearest, sa.true())
        .where(StoredDatasetRounds.dataset_id == dataset_id)
        .order_by(
            ranked_page.c.score.desc(),
            ranked_page.c.completed_at.desc(),
            ranked_page.c.config_digest,
            ranked_page.c.round_pool,
            ranked_page.c.round_number,
        )
    )


def _project_stored_progress(
    first: Mapping[Any, Any],
    named_round: Mapping[str, Any],
    *,
    task_count: int,
    observed: Mapping[str, Iterable[str]],
    missing_limit: int,
    missing_offset: int,
) -> DatasetLeaderboardProgressRead:
    """Project the selected stored incomplete round with its SQL-filtered gap count."""
    progress = progress_read(
        {
            **named_round,
            "missing_tasks": list(first["progress_missing_tasks"] or []),
        },
        task_count=task_count,
        observed=observed,
        missing_limit=missing_limit,
        missing_offset=missing_offset,
    )
    public_missing_total = int(first["progress_missing_total"])
    if public_missing_total != progress.missing_task_total:
        return progress.model_copy(update={"missing_task_total": public_missing_total})
    return progress


async def stored_dataset_leaderboard(
    session: AsyncSession,
    dataset_id: UUID,
    *,
    limit: int,
    offset: int,
    incomplete_offset: int,
    missing_limit: int,
    missing_offset: int,
    section: Literal["all", "completed", "progress"] = "all",
    held_round: DatasetRoundKey | None = None,
    require_settled_public: bool = False,
) -> DatasetLeaderboard:
    """Read a public dataset's Standard leaderboard from stored rows only, or answer
    Building when unbuilt, definition-marked or revoked; every reader gets one board."""
    header = await session.get(StoredDatasetRounds, dataset_id)
    if header is None or header.stored_at is None or header.task_count is None:
        logger.info(
            "leaderboard_building kind=dataset owner=%s reason=missing", dataset_id
        )
        return DatasetLeaderboard([], 0, 0, None, building=True)
    marks = await marks_of(session, [header.board_id])
    if marks and not serves_stored_page(marks[header.board_id][1]):
        logger.info(
            "leaderboard_building kind=dataset owner=%s reason=definition", dataset_id
        )
        return DatasetLeaderboard([], 0, 0, None, building=True)
    if not header.published:
        logger.info(
            "leaderboard_building kind=dataset owner=%s reason=revoked", dataset_id
        )
        return DatasetLeaderboard([], 0, 0, None, building=True)
    has_mark = bool(marks)
    if header.task_count == 0 and not require_settled_public:
        return DatasetLeaderboard(
            [],
            0,
            0,
            None,
            scores_updating=has_mark,
            scores_stale=False,
            building=False,
            stored_at=header.stored_at,
        )
    public_task_ids = (
        list(
            await session.scalars(
                sa.select(Task.task_id).where(
                    Task.task_id == sa.any_(uuid_array(header.task_ids)),
                    public_task_clause(),
                )
            )
        )
        if header.task_ids
        else []
    )
    updating, stale = await scores_state(session, public_task_ids)
    scores_updating = updating or has_mark

    held_digests = (
        await _held_stored_digests(session, dataset_id, held_round)
        if held_round is not None and section != "completed"
        else []
    )
    result = await session.execute(
        _stored_snapshot_query(
            dataset_id,
            limit=limit,
            offset=offset,
            incomplete_offset=incomplete_offset,
            missing_limit=missing_limit,
            missing_offset=missing_offset,
            section=section,
            held_round=held_round,
            held_digests=held_digests,
            require_settled_public=require_settled_public,
        )
    )
    fetched = list(result.mappings().all())
    if (
        not fetched
        or fetched[0]["stored_at"] is None
        or fetched[0]["task_count"] is None
    ):
        logger.info(
            "leaderboard_building kind=dataset owner=%s reason=missing", dataset_id
        )
        return DatasetLeaderboard([], 0, 0, None, building=True)
    first = fetched[0]
    if not first.get("published", True):
        logger.info(
            "leaderboard_building kind=dataset owner=%s reason=revoked", dataset_id
        )
        return DatasetLeaderboard([], 0, 0, None, building=True)
    if first["dependencies_revoked"]:
        logger.warning(
            "stored_dataset_rounds published_parity_mismatch owner=%s", dataset_id
        )
        logger.info(
            "leaderboard_building kind=dataset owner=%s reason=revoked", dataset_id
        )
        return DatasetLeaderboard([], 0, 0, None, building=True)
    if require_settled_public and (
        first["has_hidden_member"]
        or first["has_queued_scores"]
        or first["has_board_mark"]
    ):
        return DatasetLeaderboard([], 0, 0, None, building=True)
    snapshot_stored_at: datetime = first["stored_at"]
    snapshot_task_count = int(first["task_count"])
    total = int(first["total"] or 0)
    incomplete_total = int(first["progress_total"] or 0)
    if snapshot_task_count == 0:
        return DatasetLeaderboard(
            [],
            0,
            0,
            None,
            scores_updating=scores_updating,
            scores_stale=stale,
            building=False,
            stored_at=snapshot_stored_at,
        )

    ranked_rows = [row for row in fetched if row["config_digest"] is not None]
    has_progress = first["progress_config_digest"] is not None
    resolved_offset = (
        int(first["nearest_position"])
        if first["nearest_position"] is not None
        else incomplete_offset
    )
    raw_rounds = [_unpack_stored_row(row) for row in ranked_rows]
    if has_progress:
        raw_rounds.append(_unpack_stored_row(first, prefix="progress_"))
    named_rounds = await with_names(session, raw_rounds) if raw_rounds else []
    observed = (
        await observed_efforts(
            session, {round_["config_digest"] for round_ in named_rounds}
        )
        if named_rounds
        else {}
    )
    rows = [
        round_row(
            {
                **named_rounds[index],
                "round_id": row["round_id"],
                "latest_analysis_id": row["latest_analysis_id"],
            },
            task_count=snapshot_task_count,
            observed=observed,
        )
        for index, row in enumerate(ranked_rows)
    ]
    progress = (
        _project_stored_progress(
            first,
            named_rounds[-1],
            task_count=snapshot_task_count,
            observed=observed,
            missing_limit=missing_limit,
            missing_offset=missing_offset,
        )
        if has_progress
        else None
    )
    return DatasetLeaderboard(
        rows,
        total,
        snapshot_task_count,
        progress,
        incomplete_total,
        resolved_offset,
        scores_updating,
        stale,
        building=False,
        stored_at=snapshot_stored_at,
    )
