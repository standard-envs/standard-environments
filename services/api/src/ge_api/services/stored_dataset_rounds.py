"""A dataset's leaderboard rounds, built from one scoring read into stored rows."""

from __future__ import annotations

import json
import logging
from collections.abc import Collection, Mapping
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
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CompletedRound,
    StoredDatasetRoundRow,
    StoredDatasetRounds,
    Task,
    User,
)
from ge_api.schemas import DatasetRoundKey
from ge_api.services.analyze_parts import marks_of, serves_stored_page
from ge_api.services.dataset_leaderboard import (
    ROUND_KEYS,
    DatasetLeaderboard,
    community_scope,
    dataset_rounds,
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
from ge_api.services.visibility import public_task_clause

logger = logging.getLogger(__name__)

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
    """A dataset's stored rounds with the member tasks and trials they depend on."""

    task_ids: list[UUID]
    trial_ids: list[UUID]
    rounds: list[StoredRound]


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
    trial_ids = {trial for row in rows for trial in row["dependencies"]}
    return StoredDatasetBuild(
        task_ids=list(fetched[0]["member_ids"] or []) if fetched else [],
        trial_ids=sorted(trial_ids),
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


async def _lock_header(session: AsyncSession, dataset_id: UUID) -> None:
    """Take the dataset's header row, an empty one if it has none, until the commit."""
    await session.execute(
        insert(StoredDatasetRounds)
        .values(dataset_id=dataset_id, task_ids=[], trial_ids=[])
        .on_conflict_do_update(
            index_elements=["dataset_id"], set_={"computed_at": sa.func.now()}
        )
    )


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
    session: AsyncSession, dataset_id: UUID, built: StoredDatasetBuild
) -> None:
    """Replace the dataset's stored rows with *built*, scored on another session."""
    await _lock_header(session, dataset_id)
    await _replace_rows(session, dataset_id, built)


async def _replace_rows(
    session: AsyncSession, dataset_id: UUID, built: StoredDatasetBuild
) -> None:
    """Write *built* over the dataset's header and rows; its header row is locked."""
    now = sa.func.now()
    await session.execute(
        sa.update(StoredDatasetRounds)
        .where(StoredDatasetRounds.dataset_id == dataset_id)
        .values(
            task_ids=built.task_ids,
            trial_ids=built.trial_ids,
            task_count=len(built.task_ids),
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


def _nearest_stored_order() -> tuple[Any, ...]:
    """Incomplete-round order matching `ix_stored_dataset_round_rows_nearest`."""
    table = StoredDatasetRoundRow
    return (
        table.covered_tasks.desc(),
        table.round_number,
        table.completed_at.desc(),
        table.config_digest,
        table.round_pool,
    )


async def _read_nearest_incomplete(
    session: AsyncSession,
    dataset_id: UUID,
    incomplete_offset: int,
    held_round: DatasetRoundKey | None,
) -> tuple[StoredDatasetRoundRow | None, int, int | None]:
    """Read the nearest stored incomplete round, offset, and snapshot task count."""
    table = StoredDatasetRoundRow
    mine = table.dataset_id == dataset_id
    if held_round is not None:
        candidates = (
            (
                await session.execute(
                    sa.select(table.config_digest, table.payload["config"]).where(
                        mine,
                        ~table.complete,
                        table.round_pool == held_round.round_pool,
                        table.round_number == held_round.round_number,
                    )
                )
            )
            .tuples()
            .all()
        )
        digests = [
            digest
            for digest, config in candidates
            if progress_configuration(config, digest, [], [], levels=()).digest
            == held_round.config_digest
        ]
        if digests:
            ranked_inc = (
                sa.select(
                    table,
                    StoredDatasetRounds.task_count.label("snapshot_task_count"),
                    (
                        sa.func.row_number().over(order_by=_nearest_stored_order()) - 1
                    ).label("position"),
                )
                .join(
                    StoredDatasetRounds,
                    StoredDatasetRounds.dataset_id == table.dataset_id,
                )
                .where(mine, ~table.complete)
                .subquery("ranked_stored_incomplete")
            )
            row_alias = sa.orm.aliased(table, ranked_inc)
            is_held = sa.and_(
                ranked_inc.c.config_digest == sa.any_(text_array(digests)),
                ranked_inc.c.round_pool == held_round.round_pool,
                ranked_inc.c.round_number == held_round.round_number,
            )
            picked = (
                await session.execute(
                    sa.select(
                        row_alias,
                        ranked_inc.c.position,
                        ranked_inc.c.snapshot_task_count,
                    )
                    .where(sa.or_(is_held, ranked_inc.c.position == incomplete_offset))
                    .order_by(sa.case((is_held, 0), else_=1), ranked_inc.c.position)
                    .limit(1)
                )
            ).first()
            if picked is None:
                return None, incomplete_offset, None
            return picked[0], int(picked[1]), picked[2]
    found = (
        await session.execute(
            sa.select(table, StoredDatasetRounds.task_count)
            .join(
                StoredDatasetRounds,
                StoredDatasetRounds.dataset_id == table.dataset_id,
            )
            .where(mine, ~table.complete)
            .order_by(*_nearest_stored_order())
            .limit(1)
            .offset(incomplete_offset)
        )
    ).first()
    if found is None:
        return None, incomplete_offset, None
    return found[0], incomplete_offset, found[1]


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
) -> DatasetLeaderboard:
    """Read a public dataset's Standard leaderboard from stored rows only, or answer
    Building when unbuilt or definition-marked; every reader sees the same board."""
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
    has_mark = bool(marks)
    if header.task_count == 0:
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

    table = StoredDatasetRoundRow
    mine = table.dataset_id == dataset_id
    total = 0
    ranked_entries: list[Any] = []
    if section != "progress":
        total = int(
            await session.scalar(sa.select(sa.func.count()).where(mine, table.complete))
            or 0
        )
        if total > 0:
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
            ranked_entries = list(
                (
                    await session.execute(
                        sa.select(
                            table,
                            CompletedRound.round_id,
                            latest_analysis.label("latest_analysis_id"),
                        )
                        .outerjoin(
                            CompletedRound,
                            sa.and_(
                                CompletedRound.dataset_id == table.dataset_id,
                                CompletedRound.config_digest == table.config_digest,
                                CompletedRound.round_pool == table.round_pool,
                                CompletedRound.round_number == table.round_number,
                            ),
                        )
                        .where(mine, table.complete)
                        .order_by(
                            table.score.desc(),
                            table.completed_at.desc(),
                            table.config_digest,
                            table.round_pool,
                            table.round_number,
                        )
                        .limit(limit)
                        .offset(offset)
                    )
                ).all()
            )

    incomplete_total = 0
    resolved_offset = incomplete_offset
    nearest_row: StoredDatasetRoundRow | None = None
    nearest_task_count: int | None = None
    gaps: list[Mapping[Any, Any]] = []
    if section != "completed":
        incomplete_total = int(
            await session.scalar(
                sa.select(sa.func.count()).where(mine, ~table.complete)
            )
            or 0
        )
        if incomplete_total > 0:
            (
                nearest_row,
                resolved_offset,
                nearest_task_count,
            ) = await _read_nearest_incomplete(
                session, dataset_id, incomplete_offset, held_round
            )
            if nearest_row is not None:
                ordinals = (nearest_row.missing_ordinals or [])[
                    missing_offset : missing_offset + missing_limit
                ]
                if ordinals:
                    gaps = list(
                        (
                            await session.execute(
                                sa.select(
                                    CanonicalDatasetTask.task_id,
                                    CanonicalDatasetTask.harbor_name.label("name"),
                                    Task.version.label("task_version"),
                                )
                                .join(Task, pinned_task())
                                .where(
                                    CanonicalDatasetTask.dataset_id == dataset_id,
                                    CanonicalDatasetTask.ordinal
                                    == sa.any_(
                                        sa.literal(list(ordinals), sa.ARRAY(sa.Integer))
                                    ),
                                    public_task_clause(),
                                )
                                .order_by(CanonicalDatasetTask.ordinal)
                            )
                        )
                        .mappings()
                        .all()
                    )

    raw_rounds = [stored_round(row) for row, _, _ in ranked_entries]
    if nearest_row is not None:
        raw_rounds.append(stored_round(nearest_row))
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
                "round_id": round_id,
                "latest_analysis_id": analysis_id,
            },
            task_count=header.task_count,
            observed=observed,
        )
        for index, (_, round_id, analysis_id) in enumerate(ranked_entries)
    ]
    progress_task_count = (
        nearest_task_count if nearest_task_count is not None else header.task_count
    )
    progress = (
        progress_read(
            {**named_rounds[-1], "missing_tasks": [dict(gap) for gap in gaps]},
            task_count=progress_task_count,
            observed=observed,
            missing_limit=missing_limit,
            missing_offset=missing_offset,
        )
        if nearest_row is not None
        else None
    )
    return DatasetLeaderboard(
        rows,
        total,
        header.task_count,
        progress,
        incomplete_total,
        resolved_offset,
        scores_updating,
        stale,
        building=False,
        stored_at=header.stored_at,
    )
