"""A dataset's leaderboard rounds, built from one scoring read into stored rows."""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, aggregate_order_by, insert
from sqlalchemy.dialects.postgresql import array as postgresql_array
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.base import in_arrays, text_array, uuid_array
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
from ge_api.schemas import (
    DatasetLeaderboardProgressRead,
    DatasetRoundKey,
    LeaderboardWorkflowsRead,
)
from ge_api.services.analyze_parts import (
    MARK,
    Part,
    _stored_digests,
    _write_parts,
    marks_of,
    serves_stored_page,
)
from ge_api.services.dataset_leaderboard import (
    ROUND_KEYS,
    DatasetLeaderboard,
    community_scope,
    complete_round_order,
    dataset_rounds,
    incomplete_round_order,
    numbered_stored_trials,
    pinned_task,
    progress_configuration,
    progress_read,
    read_round_page,
    round_identity,
    round_input,
    round_matches,
    round_row,
    round_shares,
)
from ge_api.services.effective_effort import observed_efforts
from ge_api.services.leaderboard_facets import (
    SEAT_FIELDS,
    FacetFilter,
    requires_workflow_enrichment,
)
from ge_api.services.leaderboard_workflows import (
    WORKFLOW_ENRICHED,
    TaskWorkflowFlag,
    enriched_metadata,
    workflow_descriptor,
)
from ge_api.services.score_state import scores_state
from ge_api.services.visibility import public_task_clause, trial_readable_to
from ge_core.process_logging import info_line

#: Its `leaderboard_building` lines are counted in production, so they reach the log
#: under the API's WARNING root.
logger = info_line(__name__)

WORKFLOWS = '["workflows"]'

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
        "counted",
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


#: A reread that left these projections alone can skip a settled plain header
#: (`mark_family_boards`, STA-1537).
ROUND_PROJECTED = frozenset({TrialOutcome.__tablename__})
#: Other inputs must trigger a mark through projection, a write or the reread's
#: member and step checks in `_settled_headers`.
ROUND_FIELDS: Mapping[str, frozenset[str]] = {
    table: frozenset(fields.split())
    for table, fields in {
        "canonical_dataset_tasks": "dataset_id ordinal task_digest task_id",
        "draft_revision_runs": "job_id",
        "job_submissions": "harbor_job_config job_id kind purged_at retry_of_trial_id"
        " source_agent_job_id",
        "job_team_seats": "job_id",
        "task_run_returns": "fork_digest fork_task_id parent_name parent_org"
        " parent_task_id parent_version",
        "tasks": "digest generated_origin name org state task_id version visibility",
        # No projected row shows `judge` or `credential_source` in `evaluation_config`:
        # only the row their writer queues marks the rounds.
        "trials": "agent_name cost_usd evaluation_config evaluation_config_digest"
        " finished_at harbor_payload job_id n_cache_tokens n_input_tokens"
        " n_output_tokens owner_only task_digest task_id trial_id",
        "trial_team_members": "trial_id role labels seat_name planned_cli planned_model"
        " planned_reasoning observed_cli observed_model observed_reasoning"
        " observed_version",
        "trial_rewards": "trial_id status dimension value",
        "users": "display_name user_id",
    }.items()
}


#: What REST fills in when it reads a row, so no public row holds it: contributor names,
#: the round registry and its analyses, and the missing-task window and count it pages.
_READ_TIME = frozenset(
    (
        "contributors",
        "round_id",
        "latest_analysis_id",
        "missing_tasks",
        "missing_task_total",
        "missing_task_limit",
        "missing_task_offset",
    )
)
#: The row columns a rebuild rewrites; a row equal in all of them takes no write.
_ROW_VALUES = (
    "complete",
    "score",
    "completed_at",
    "covered_tasks",
    "payload",
    "missing_ordinals",
    "public_row",
)


@dataclass(frozen=True, slots=True)
class StoredDatasetBuild:
    """A dataset's stored rounds with their member, trial, and gap task ids."""

    task_ids: list[UUID]
    trial_ids: list[UUID]
    rounds: list[StoredRound]
    gap_task_ids: list[UUID] = field(default_factory=list)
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
    """Score rounds, shares and gaps together, then enrich the offered rounds
    from their counted grades and roots."""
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
    relation = dataset_rounds(
        dataset_id, sa.true(), numbered=numbered, include_counted=True
    )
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
    ordinals = list(fetched[0]["member_ordinals"] or []) if fetched else []
    ordinal_to_task = dict(zip(ordinals, task_ids, strict=True))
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
    offered = {
        round_identity(row): round_input(row)
        for row in rows
        if row["complete"] or row["missing_ordinals"]
    }
    metadata = await enriched_metadata(session, list(offered.values()))
    facets = {
        key: meta.model_dump(mode="json")
        for key, meta in zip(offered, metadata, strict=True)
    }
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
                payload={
                    **round_payload(row),
                    **facets.get(round_identity(row), {}),
                    WORKFLOW_ENRICHED: True,
                },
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
    session: AsyncSession, dataset_id: UUID, built: StoredDatasetBuild
) -> None:
    """Replace the dataset's stored rows with *built*, scored on another session."""
    await _lock_header(session, dataset_id)
    await _replace_rows(session, dataset_id, built)


async def _replace_rows(
    session: AsyncSession, dataset_id: UUID, built: StoredDatasetBuild
) -> None:
    """Write *built* over the dataset's header and rows; its header row is locked. A
    kept row keeps its `row_id` and takes a write only when a value moved."""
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
            public_rows=True,
            task_modes=_task_modes(uuid_array(built.task_ids)),
            scores_updating=updating or bool(marks),
            scores_stale=stale if built.task_ids else False,
            computed_at=now,
            stored_at=now,
        )
    )
    rounds = built.rounds
    offered = [r.payload for r in rounds if r.complete or r.missing_ordinals]
    observed = await observed_efforts(session, {s.config_digest for s in rounds})
    table = StoredDatasetRoundRow
    await session.execute(
        sa.delete(table)
        .where(
            table.dataset_id == dataset_id,
            ~in_arrays(
                (table.config_digest, table.round_pool, table.round_number),
                text_array(stored.config_digest for stored in rounds),
                text_array(stored.round_pool for stored in rounds),
                sa.literal([s.round_number for s in rounds], sa.ARRAY(sa.Integer)),
            ),
        )
        .execution_options(synchronize_session=False)
    )
    if rounds:
        upsert = insert(table)
        await session.execute(
            upsert.on_conflict_do_update(
                index_elements=list(table.__table__.primary_key),
                set_={name: upsert.excluded[name] for name in _ROW_VALUES},
                where=sa.or_(
                    *(
                        table.__table__.c[name].is_distinct_from(upsert.excluded[name])
                        for name in _ROW_VALUES
                    )
                ),
            ),
            [
                {
                    "dataset_id": dataset_id,
                    "config_digest": stored.config_digest,
                    "round_pool": stored.round_pool,
                    "round_number": stored.round_number,
                    "complete": stored.complete,
                    "score": stored.score,
                    "completed_at": stored.completed_at,
                    "covered_tasks": stored.covered_tasks,
                    "payload": stored.payload,
                    "missing_ordinals": stored.missing_ordinals,
                    "public_row": public_round(
                        stored, task_count=len(built.task_ids), observed=observed
                    ),
                }
                for stored in rounds
            ],
        )
    assert board_id is not None
    workflows = workflow_descriptor(rows=offered)
    await _write_parts(
        session,
        board_id,
        await _stored_digests(session, board_id),
        [Part(WORKFLOWS, workflows.model_dump())],
        (),
    )
    await session.execute(_stored_round_ids(dataset_id))
    await session.execute(_tie_ranks(dataset_id))
    await session.flush()


def _stored_round_ids(dataset_id: UUID) -> sa.Update:
    """Give each complete stored row its registered round's id, as REST joins the
    registry when it reads; the build and each registration run it."""
    table = StoredDatasetRoundRow
    registered = (
        sa.select(CompletedRound.round_id)
        .where(
            CompletedRound.dataset_id == table.dataset_id,
            CompletedRound.config_digest == table.config_digest,
            CompletedRound.round_pool == table.round_pool,
            CompletedRound.round_number == table.round_number,
        )
        .scalar_subquery()
    )
    value = sa.case((table.complete, registered), else_=sa.null())
    return (
        sa.update(table)
        .where(table.dataset_id == dataset_id, table.round_id.is_distinct_from(value))
        .values(round_id=value)
        .execution_options(synchronize_session=False)
    )


async def _hold_headers(
    session: AsyncSession, which: sa.ColumnElement[bool]
) -> dict[UUID, int]:
    """Lock the built headers *which* names in id order, as a rebuild's write locks its
    header before its rows; returns each one's task count."""
    held = await session.execute(
        sa.select(StoredDatasetRounds.dataset_id, StoredDatasetRounds.task_count)
        .where(which, StoredDatasetRounds.task_count.is_not(None))
        .order_by(StoredDatasetRounds.dataset_id)
        .with_for_update(key_share=True)
    )
    # The query keeps only headers with a task count, so none is null.
    return cast(dict[UUID, int], dict(held.tuples().all()))


async def refresh_task_modes(
    session: AsyncSession, which: sa.ColumnElement[bool]
) -> None:
    """Bring the built headers *which* names to the modes their public tasks declare
    now, locking only those whose modes moved."""
    header = StoredDatasetRounds
    modes = _task_modes(header.task_ids)
    moved = header.task_modes.is_distinct_from(modes)
    if held := await _hold_headers(session, sa.and_(which, moved)):
        await session.execute(
            sa.update(header)
            .where(header.dataset_id == sa.any_(uuid_array(held)))
            .values(task_modes=modes)
            .execution_options(synchronize_session=False)
        )


async def ask_task_modes(session: AsyncSession, task_ids: Collection[UUID]) -> None:
    """After a re-index moved what these tasks declare, ask for their datasets' rebuild,
    which refreshes the modes; the write itself takes no header lock (ADR-0053)."""
    from ge_api.services.analyze_rebuild import request_rebuilds

    # Review (ask on a visibility or state change too) does not hold: `tasks` queues the
    # family with no job on either, and `mark_family_boards` then marks this header.
    if not task_ids:
        return
    held = await session.scalars(
        sa.select(StoredDatasetRounds.dataset_id)
        .join(
            CanonicalDatasetTask,
            CanonicalDatasetTask.dataset_id == StoredDatasetRounds.dataset_id,
        )
        .where(CanonicalDatasetTask.task_id == sa.any_(uuid_array(task_ids)))
        .distinct()
    )
    request_rebuilds(session, [("dataset", each) for each in held], cause="task_modes")


async def refresh_round_ids(session: AsyncSession, dataset_id: UUID) -> None:
    """Bring the dataset's stored complete rows to the registry's round ids in the
    registering transaction, which Zero publishes and REST joins when it reads."""
    if await _hold_headers(session, StoredDatasetRounds.dataset_id == dataset_id):
        await session.execute(_stored_round_ids(dataset_id))


async def refresh_public_rows(session: AsyncSession, digest: str) -> None:
    """Serialize *digest*'s stored rows again once a level is newly logged for it, from
    the follow ask that logging leaves, as REST labels the effort when it reads."""
    table = StoredDatasetRoundRow
    counts = await _hold_headers(
        session,
        StoredDatasetRounds.dataset_id.in_(
            sa.select(table.dataset_id).where(table.config_digest == digest)
        ),
    )
    if not counts:
        return
    observed = await observed_efforts(session, {digest})
    changed = []
    for row in await session.scalars(
        sa.select(table).where(
            table.config_digest == digest, table.dataset_id.in_(list(counts))
        )
    ):
        shown = public_round(row, task_count=counts[row.dataset_id], observed=observed)
        if shown != row.public_row:
            changed.append({"row": row.row_id, "shown": shown})
    if changed:
        rows = cast(sa.Table, table.__table__)
        await session.execute(
            sa.update(rows)
            .where(rows.c.row_id == sa.bindparam("row"))
            .values(public_row=sa.bindparam("shown")),
            changed,
        )


def _tie_ranks(dataset_id: UUID) -> sa.Update:
    """Rank each row among those REST's visible order keys tie, in REST's own order, so
    Zero orders by those keys and then `tie_rank` as REST orders by the digest."""
    table = StoredDatasetRoundRow
    keys = (table.config_digest, table.round_pool, table.round_number)

    def ranked(complete: bool, tied: tuple[Any, ...], order: Any) -> sa.Select[Any]:
        """One side's rows, each with its place among rows tied on *tied*."""
        place = sa.func.row_number().over(partition_by=tied, order_by=order) - 1
        return sa.select(*keys, place.label("tie_rank")).where(
            table.dataset_id == dataset_id, table.complete.is_(complete)
        )

    ranks = sa.union_all(
        ranked(True, (table.score, table.completed_at), complete_round_order(table)),
        ranked(
            False,
            (table.covered_tasks, table.round_number, table.completed_at),
            incomplete_round_order(table),
        ),
    ).subquery("tie_ranks")
    return (
        sa.update(table)
        .where(
            table.dataset_id == dataset_id,
            *(column == ranks.c[column.key] for column in keys),
            table.tie_rank.is_distinct_from(ranks.c.tie_rank),
        )
        .values(tie_rank=ranks.c.tie_rank)
        .execution_options(synchronize_session=False)
    )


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


def stored_round(row: StoredDatasetRoundRow | StoredRound) -> dict[str, Any]:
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


def public_round(
    stored: StoredDatasetRoundRow | StoredRound,
    *,
    task_count: int,
    observed: Mapping[str, Iterable[str]],
) -> dict[str, Any]:
    """Publish the round without read-time fields, with the enrichment marker
    and credited contributor IDs for Zero."""
    shares = stored.payload["contributors"]
    row = {
        **stored_round(stored),
        "contributors": [{**share, "display_name": None} for share in shares],
    }
    read = (
        round_row(row, task_count=task_count, observed=observed)
        if stored.complete
        else progress_read(
            {**row, "missing_tasks": []},
            task_count=task_count,
            observed=observed,
            missing_limit=1,
            missing_offset=0,
        )
    )
    exclude = set(_READ_TIME)
    # An effort refresh can infer a kind from a legacy config before the rebuild
    # supplies the seat labels and step scores Zero needs for filtered reads.
    enriched = stored.payload.get(WORKFLOW_ENRICHED) is True
    if not enriched:
        exclude.update(("competitor_kind", "team", "step_scores"))
    return {
        **read.model_dump(mode="json", exclude=exclude),
        **({WORKFLOW_ENRICHED: True} if enriched else {}),
        "contributor_shares": [
            {
                "user_id": share["user_id"] if share["attributed"] else None,
                "attributed": share["attributed"],
                "task_count": share["task_count"],
            }
            for share in shares
        ],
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


def _workflow_flags(flags: Mapping[str, Any]) -> list[TaskWorkflowFlag]:
    """Represent each declared mode in the scalar SQL summary."""
    multi = bool(flags.get("multi"))
    out = [TaskWorkflowFlag(("team-harness",), multi)] if flags.get("team") else []
    if flags.get("single") or (multi and not out):
        out.append(TaskWorkflowFlag((), multi))
    return out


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


def round_matches_facets(
    payload: Any,
    score: Any,
    filters: FacetFilter | None,
) -> sa.ColumnElement[bool]:
    """Apply filter_competitors to stored rounds inside the page and count snapshot."""
    if filters is None:
        return sa.true()
    terms: list[sa.ColumnElement[bool]] = []
    if filters.min_score is not None or filters.max_score is not None:
        if filters.step:
            # A missing verifier step is unscored even when the round has a score.
            score = sa.cast(payload["step_scores"][filters.step].astext, sa.Float)
        bounds = []
        if filters.min_score is not None:
            bounds.append(score >= filters.min_score)
        if filters.max_score is not None:
            bounds.append(score <= filters.max_score)
        inside = sa.and_(*bounds)
        terms.append(
            sa.or_(score.is_(None), inside) if filters.include_unscored else inside
        )
    if filters.competitor_kind != "all":
        terms.append(payload["competitor_kind"].astext == filters.competitor_kind)
    for predicate in filters.seat_filters:
        seats = sa.func.jsonb_array_elements(payload["team"]["seats"]).table_valued(
            sa.column("value", JSONB)
        )
        seat = seats.c.value
        fields = [
            seat[key].astext == sa.any_(text_array(values))
            for field, key in SEAT_FIELDS.items()
            if (values := getattr(predicate, field))
        ]
        if predicate.labels:
            allowed = sa.func.jsonb_each(
                sa.cast(sa.literal(json.dumps(predicate.labels)), JSONB)
            ).table_valued(sa.column("key", sa.Text), sa.column("value", JSONB))
            label = seat["labels"][allowed.c.key]
            valid = sa.and_(
                sa.func.jsonb_typeof(label) == "string",
                sa.func.jsonb_exists(allowed.c.value, label.astext),
            )
            # A missing label gives SQL NULL, which must fail the predicate too.
            fields.append(
                ~sa.exists(sa.select(1).where(valid.is_not(True)).correlate(seats))
            )
        terms.append(sa.exists(sa.select(1).select_from(seats).where(*fields)))
    return sa.and_(sa.true(), *terms)


def _nearest_stored_cte(
    dataset_id: UUID,
    incomplete_offset: int,
    *,
    section: Literal["all", "completed", "progress"],
    held_round: DatasetRoundKey | None,
    digests: list[str],
    matches: sa.ColumnElement[bool],
) -> sa.CTE:
    """One-row CTE picking the held or offset stored incomplete round and its offset."""
    table = StoredDatasetRoundRow
    selectable_incomplete = (
        matches,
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


def _declared_flags() -> dict[str, sa.ColumnElement[bool]]:
    """Whether any task read declares each mode, as `workflow_descriptor` decides it."""
    team = sa.literal("team-harness") == sa.any_(Task.tags)
    return {
        "single": sa.func.bool_or(sa.not_(team)),
        "team": sa.func.bool_or(team),
        "multi_step": sa.func.bool_or(
            sa.or_(
                sa.literal("multi-step") == sa.any_(Task.tags),
                Task.runtime_has_explicit_steps.is_(True),
            )
        ),
    }


def _task_modes(task_ids: Any) -> sa.ScalarSelect[Any]:
    """The modes the public tasks among *task_ids* declare, none if none is public."""
    named = [
        sa.case((flag, sa.literal(mode, sa.Text)))
        for mode, flag in _declared_flags().items()
    ]
    modes = sa.func.array_remove(postgresql_array(named), sa.null())
    return (
        # The driver binds each name as varchar, and the column is `text[]`.
        sa.select(sa.cast(modes, sa.ARRAY(sa.Text)))
        .where(Task.task_id == sa.any_(task_ids), public_task_clause())
        .correlate(StoredDatasetRounds)
        .scalar_subquery()
    )


def _workflow_columns(dataset_id: UUID) -> tuple[sa.ColumnElement[Any], ...]:
    """Read public task flags and the header's compact facets once per statement."""
    declared = _declared_flags()
    team, single, multi = (declared[m] for m in ("team", "single", "multi_step"))
    flags_select = sa.select(
        sa.func.jsonb_build_object("team", team, "single", single, "multi", multi)
    )
    flags = (
        flags_select.where(
            StoredDatasetRounds.dataset_id == dataset_id,
            Task.task_id == sa.any_(StoredDatasetRounds.task_ids),
            public_task_clause(),
        )
        .correlate(None)
        .scalar_subquery()
    )
    part = (
        sa.select(AnalyzeBoardPart.content)
        .where(
            StoredDatasetRounds.dataset_id == dataset_id,
            AnalyzeBoardPart.board_id == StoredDatasetRounds.board_id,
            AnalyzeBoardPart.part == WORKFLOWS,
        )
        .correlate(None)
        .scalar_subquery()
    )
    return flags.label("workflow_flags"), part.label("workflows")


def _snapshot_workflows(first: Mapping[Any, Any]) -> LeaderboardWorkflowsRead:
    """Combine the offered rounds' facets with the currently public task modes."""
    stored = LeaderboardWorkflowsRead.model_validate(first.get("workflows") or {})
    flags = _workflow_flags(first.get("workflow_flags") or {})
    return workflow_descriptor(flags, base=stored)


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
    filters: FacetFilter | None = None,
) -> sa.Select[Any]:
    """One SQL statement reading header, dependency validity, counts, completed page,
    nearest incomplete round and SQL-paged public missing tasks in one snapshot."""
    table = StoredDatasetRoundRow
    mine = table.dataset_id == dataset_id
    matches = round_matches_facets(table.payload, table.score, filters)
    complete_total = (
        sa.select(sa.func.count())
        .select_from(table)
        .where(mine, table.complete, matches)
        .scalar_subquery()
        if section != "progress"
        else sa.literal(0)
    )
    incomplete_total_sq = (
        sa.select(sa.func.count())
        .select_from(table)
        .where(mine, ~table.complete, matches, _has_public_missing_task(dataset_id))
        .scalar_subquery()
        if section != "completed"
        else sa.literal(0)
    )
    ranked = sa.select(
        table.config_digest,
        table.round_pool,
        table.round_number,
        table.score,
        table.completed_at,
        table.covered_tasks,
        table.payload,
    ).where(mine, table.complete, sa.true() if section != "progress" else sa.false())
    if filters is not None:
        # Window over the entire order before dropping any nonmatching round.
        ordered = ranked.add_columns(
            sa.func.row_number()
            .over(order_by=complete_round_order(table))
            .label("rank"),
            matches.label("matches"),
        ).subquery()
        ranked = sa.select(ordered).where(ordered.c.matches).order_by(ordered.c.rank)
    else:
        ranked = ranked.add_columns(sa.null().label("rank")).order_by(
            *complete_round_order(table)
        )
    ranked_page = ranked.limit(limit).offset(offset).cte("stored_round_page")
    nearest = _nearest_stored_cte(
        dataset_id,
        incomplete_offset,
        section=section,
        held_round=held_round,
        digests=held_digests,
        matches=matches,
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
            *_workflow_columns(dataset_id),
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
            ranked_page.c.rank,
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
    filters: FacetFilter | None = None,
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
    if requires_workflow_enrichment(filters):
        # Earlier builds stored the summary before rounds carried counted step
        # scores. A missing score is ambiguous until the row has been rebuilt.
        rebuilt = sa.exists().where(
            AnalyzeBoardPart.board_id == header.board_id,
            AnalyzeBoardPart.part == WORKFLOWS,
        ) & ~sa.exists().where(
            StoredDatasetRoundRow.dataset_id == dataset_id,
            StoredDatasetRoundRow.payload[WORKFLOW_ENRICHED].is_(None),
        )
        if not await session.scalar(sa.select(rebuilt)):
            logger.info(
                "leaderboard_building kind=dataset owner=%s reason=workflows",
                dataset_id,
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
            workflows=workflow_descriptor(),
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
    table = StoredDatasetRoundRow
    offered = sa.select(
        table.config_digest,
        table.round_pool,
        table.round_number,
        table.payload["config"].label("config"),
    ).where(
        table.dataset_id == dataset_id,
        sa.or_(table.complete, _has_public_missing_task(dataset_id)),
    )
    fetched, metadata = await read_round_page(
        session,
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
            filters=filters,
        ),
        offered.subquery(),
    )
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
            workflows=workflow_descriptor(),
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
    for row in raw_rounds:
        row.update(metadata.get(round_identity(row), {}))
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
    if filters is not None:
        for item, source in zip(rows, ranked_rows, strict=True):
            item.rank = source["rank"]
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
        workflows=_snapshot_workflows(first),
    )
