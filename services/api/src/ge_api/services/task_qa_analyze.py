"""Freeze Analyze row and run selections from canonical leaderboard evidence."""

import dataclasses
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CustomBenchmark
from ge_api.leaderboard_budget import MAX_READ_ROWS, LeaderboardCapacityExceeded
from ge_api.schemas import BenchmarkLeaderboardRow
from ge_api.services.custom_benchmark_leaderboard import (
    BenchmarkRevisionNotFound,
    read_leaderboard,
)
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound, load_owned
from ge_api.services.group_owners import benchmark_owner
from ge_api.services.leaderboard_groups import saved_groups
from ge_api.services.leaderboard_model_groups import (
    ModelGroupOwner,
    model_group_context,
    model_group_page,
)
from ge_api.task_qa_schemas import QaAnalyzeSelection, QaContext
from ge_core.ports.identity import Principal


@dataclass(frozen=True)
class ResolvedRows:
    """The rows one grouping shows for a selection, and the revision read."""

    revision: str
    partition_id: str | None
    group_name: str
    rows: Mapping[str, BenchmarkLeaderboardRow]
    #: Fields a frozen row adds beyond the shared ones, by row id.
    extras: Mapping[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    #: The page is Building: its build has not stored the rows yet.
    building: bool = False


async def _standard_rows(
    db: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    selection: QaAnalyzeSelection,
) -> ResolvedRows:
    """The saved Standard group's rows, by configuration."""
    page = await read_leaderboard(
        db,
        benchmark,
        principal,
        revision=selection.revision,
        group_id=selection.group_id,
        partition_id=selection.partition_id,
        limit=MAX_READ_ROWS,
        offset=0,
        include_usage=False,
    )
    stored = await benchmark_owner(benchmark).definitions(db)
    group = next(
        (g for g in saved_groups(stored) if g.group_id == selection.group_id), None
    )
    return ResolvedRows(
        page.revision,
        page.partition_id,
        group.name if group else "Leaderboard group",
        {f"row:{row.configuration_id}": row for row in [*page.items, *page.incomplete]},
        building=page.building,
    )


async def _model_rows(
    db: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    selection: QaAnalyzeSelection,
) -> ResolvedRows:
    """The saved model groups' rows, keyed by group since two can share a model."""
    context = await model_group_context(
        db, ModelGroupOwner(benchmark.benchmark_id, principal, benchmark)
    )
    page = await model_group_page(db, context, limit=MAX_READ_ROWS, include_usage=False)
    rows = {
        f"group:{row.model_group_id}": row for row in [*page.incomplete, *page.items]
    }
    return ResolvedRows(
        page.revision,
        None,
        "Model groups",
        rows,
        {key: {"model_group": row.model_group_name} for key, row in rows.items()},
        building=page.building,
    )


#: One row source per grouping; the next grouping is a row here.
ROW_SOURCES = {"standard": _standard_rows, "models": _model_rows}


async def analyze_context(
    db: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    selection: QaAnalyzeSelection,
) -> dict[str, Any]:
    """Resolve selected rows without widening their exact eligible attempt set."""
    try:
        benchmark = await load_owned(db, principal, benchmark_id)
        resolved = await ROW_SOURCES[selection.grouping](
            db, principal, benchmark, selection
        )
    except CustomBenchmarkNotFound as exc:
        raise HTTPException(404, "Private benchmark not found") from exc
    except BenchmarkRevisionNotFound as exc:
        raise HTTPException(
            409, "Analyze group changed; refresh Analyze and select evidence again"
        ) from exc
    except LeaderboardCapacityExceeded as exc:
        raise HTTPException(
            503, "Could not resolve Analyze evidence; retry after refreshing Analyze"
        ) from exc
    if resolved.building:
        # A Building page has no revision yet; it is not a changed group.
        raise HTTPException(
            409,
            "This Analyze group is still building; select evidence once rows appear",
        )
    if (
        resolved.revision != selection.revision
        or resolved.partition_id != selection.partition_id
    ):
        raise HTTPException(
            409, "Analyze group changed; refresh Analyze and select evidence again"
        )
    rows = resolved.rows
    chosen = []
    jobs: dict[str, set[str]] = {}
    tasks: set[str] = set()
    trials: set[str] = set()
    for candidate_id in dict.fromkeys(selection.candidate_ids):
        row_id, _, run_id = candidate_id.partition("/run:")
        row = rows.get(row_id)
        if row is None:
            raise HTTPException(409, "An Analyze row is unavailable; refresh Analyze")
        evidence = [
            item for item in row.evidence if not run_id or str(item.group_id) == run_id
        ]
        # A whole row with no graded attempts (a saved group not run yet) adds none.
        if not evidence and run_id:
            raise HTTPException(
                409, "An Analyze row or run is unavailable; refresh Analyze"
            )
        for item in evidence:
            jobs.setdefault(str(item.group_id), set()).add(str(item.job_id))
            tasks.add(str(item.task_id))
            trials.add(str(item.trial_id))
        scores = [item.score for item in evidence if item.included]
        chosen.append(
            {
                "id": candidate_id,
                "mean_score": sum(scores) / len(scores) if scores else None,
                "scored_attempts": len(scores),
                "configuration": row.configuration.model_dump(
                    mode="json",
                    include={
                        "model_name",
                        "model_provider",
                        "reasoning_effort",
                        "effective_reasoning_effort",
                        "harness",
                        "harness_version",
                    },
                ),
                "run_ids": sorted({str(item.group_id) for item in evidence}),
                "trial_ids": sorted({str(item.trial_id) for item in evidence}),
                # Extras are keyed by the base row, so a candidate narrowed to one
                # of its runs keeps them.
                **resolved.extras.get(row_id, {}),
            }
        )
    if not trials:
        raise HTTPException(
            409, "The selected Analyze rows have no graded attempts yet"
        )
    digest = hashlib.sha256(
        json.dumps(sorted(trials), separators=(",", ":")).encode()
    ).hexdigest()
    if digest != selection.evidence_digest:
        raise HTTPException(
            409, "Analyze attempts changed; refresh Analyze before using this selection"
        )
    return {
        **QaContext().model_dump(mode="json"),
        "task_ids": sorted(tasks),
        "group_ids": sorted(jobs),
        "selected_jobs": {key: sorted(values) for key, values in jobs.items()},
        "trial_ids": sorted(trials),
        "analysis_ids": list(map(str, selection.analysis_ids)),
        "analyze_selection": selection.model_dump(mode="json"),
        "analyze_snapshot": {"group_name": resolved.group_name, "rows": chosen},
    }


async def freeze_analyze_context(
    db: AsyncSession,
    principal: Principal,
    benchmark_id: UUID | None,
    context: dict[str, Any],
) -> dict[str, Any]:
    """Only server resolution creates provenance; retained snapshots stay immutable."""
    if (
        not context.get("analyze_selection")
        or context.get("analyze_snapshot") is not None
    ):
        return context
    if benchmark_id is None:
        raise HTTPException(422, "Analyze selections require a private benchmark")
    resolved = await analyze_context(
        db,
        principal,
        benchmark_id,
        QaAnalyzeSelection.model_validate(context["analyze_selection"]),
    )
    # Report IDs must agree between the two request scopes; authorize_context
    # separately verifies readiness, visibility and selected-run membership.
    for field in ("task_ids", "group_ids", "trial_ids", "analysis_ids"):
        if set(context.get(field) or []) != set(resolved[field]):
            raise HTTPException(
                422, "Evidence must match the selected Analyze rows and runs"
            )
    requested = {
        key: set(values) for key, values in (context.get("selected_jobs") or {}).items()
    }
    if requested != {
        key: set(values) for key, values in resolved["selected_jobs"].items()
    } or context.get("job_ids"):
        raise HTTPException(
            422, "Executions must match the selected Analyze rows and runs"
        )
    return {**context, "analyze_snapshot": resolved["analyze_snapshot"]}


def retain_analyze_snapshot(
    context: dict[str, Any], previous: dict[str, Any]
) -> dict[str, Any]:
    """Permission-only updates may retain server provenance for unchanged evidence."""
    fields = (
        "analyze_selection",
        "task_ids",
        "group_ids",
        "job_ids",
        "trial_ids",
        "analysis_ids",
        "selected_jobs",
    )
    # Permission-only edits retain immutable evidence and its source revision,
    # including after the group changes or disappears.
    if previous.get("analyze_snapshot") and all(
        _selection_form(context.get(field)) == _selection_form(previous.get(field))
        for field in fields
    ):
        return {**context, "analyze_snapshot": previous["analyze_snapshot"]}
    return context


def _selection_form(value: Any) -> Any:
    """A selection stored with a baseline and no grouping equals its current form."""
    if isinstance(value, dict) and "candidate_ids" in value:
        return QaAnalyzeSelection.model_validate(value).model_dump(mode="json")
    return value
