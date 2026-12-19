"""Read a private team's launch choices and count trials without creating jobs."""

import asyncio
from collections.abc import Callable, Coroutine
from itertools import batched
from typing import Any
from uuid import UUID

import tomlkit
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, PositiveInt, field_validator

from ge_api.deps import CurrentUser, DbSession, Storage
from ge_api.schemas import TASK_ID_PAGE_SIZE
from ge_api.services.authoring import MAX_FILE_BYTES
from ge_api.services.task_tree import (
    MAX_CONCURRENT_MANIFEST_READS,
    ManifestReadBudget,
    TaskTreeNotFound,
    TaskTreeUnavailable,
    read_visible_task_digests,
)
from ge_cli_core.team import (
    Experiment,
    LineupPlan,
    SeatChoices,
    TeamJudge,
    command_inputs,
    workflow,
)

# 2026-12-18: 32,768 minimal overrides peaked at 28.5 MiB before planning.
# Half that page still fits every member of a 256 KiB imported task.toml.
MAX_PAGE_OVERRIDES = 16_384


class PreviewRoute(APIRoute):
    """Apply the authoring file budget before FastAPI decodes a preview."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """Count actual bytes even for a chunked request."""
        handler = super().get_route_handler()

        async def bounded(request: Request) -> Response:
            """Buffer at most one page of lineup choices."""
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_FILE_BYTES:
                    raise HTTPException(413, "Preview request is too large")
                body.extend(chunk)
            request._body = bytes(body)
            return await handler(request)

        return bounded


router = APIRouter(prefix="/tasks", tags=["tasks"], route_class=PreviewRoute)


class TeamPlanRequest(BaseModel, extra="forbid"):
    """Run-wide settings with separate choices for each immutable version."""

    tasks: dict[UUID, SeatChoices] = Field(max_length=TASK_ID_PAGE_SIZE)
    rounds: PositiveInt = 1
    concurrency: PositiveInt = 1
    judge: TeamJudge | None = None

    @field_validator("tasks", mode="before")
    @classmethod
    def count_overrides(cls, tasks: object) -> object:
        """Count all supplied choices before constructing individual seat models."""
        if isinstance(tasks, dict):
            count = 0
            for task in tasks.values():
                if isinstance(task, dict) and isinstance(
                    seats := task.get("seats"), dict
                ):
                    count += len(seats)
                    if count > MAX_PAGE_OVERRIDES:
                        raise HTTPException(
                            413, "Too many seat choices in one preview page"
                        )
        return tasks


class TeamSeat(BaseModel):
    """Public seat fields only. Prompts, commands and environment stay in the task."""

    name: str
    cli: str
    model_in_command: bool
    reasoning_in_command: bool
    model: str | None = None
    reasoning: str | None = None
    start: str | None = None
    role: str | None = None

    @classmethod
    def from_member(cls, member: dict[str, object]) -> "TeamSeat":
        """Describe editable fields without exposing the template."""
        model, reasoning = command_inputs(member)
        return cls.model_validate(
            {**member, "model_in_command": model, "reasoning_in_command": reasoning}
        )


class PlannedTask(BaseModel):
    """Use decimal strings because a grid can exceed JavaScript's safe integers."""

    members: list[TeamSeat]
    experiment: str
    lineups: str
    trials: str


class TeamPreview(BaseModel):
    """An ordinary task has no team plan and contributes no team trials."""

    tasks: dict[UUID, PlannedTask | None]
    trials: str
    next_offset: PositiveInt | None = None


def plan_version(
    raw: bytes,
    choices: SeatChoices,
    rounds: int,
    concurrency: int,
    judge: TeamJudge | None = None,
) -> PlannedTask | None:
    """Count unique runtimes with the CLI planner without expanding the grid."""
    team = workflow(raw)
    if not team:
        return None
    plan = Experiment(
        **choices.model_dump(), rounds=rounds, concurrency=concurrency, judge=judge
    )
    grid = LineupPlan(team, plan)
    return PlannedTask(
        members=[TeamSeat.from_member(member) for member in team["members"]],
        experiment=tomlkit.dumps(
            {
                "rounds": rounds,
                "concurrency": concurrency,
                **plan.model_dump(
                    mode="json", exclude_none=True, exclude_defaults=True
                ),
            }
        ),
        lineups=str(grid.count),
        trials=str(grid.count * rounds),
    )


@router.post(
    "/team-plans",
    response_model=TeamPreview,
    summary="Preview team lineups without launching",
)
async def plan_tasks(
    body: TeamPlanRequest, principal: CurrentUser, session: DbSession, storage: Storage
) -> TeamPreview:
    """Authorize the selection before reading verified task files in batches."""
    output: dict[UUID, PlannedTask | None] = {}
    trials = used_bytes = member_count = 0
    try:
        digests = await read_visible_task_digests(session, principal, list(body.tasks))
        await session.close()
        budget = ManifestReadBudget()
        for batch in batched(body.tasks, MAX_CONCURRENT_MANIFEST_READS):
            with budget.working_set():
                manifests = await budget.read(storage, [digests[k] for k in batch])
                entries = {}
                for task_id in batch:
                    entry = next(
                        (
                            e
                            for e in manifests[digests[task_id]]
                            if e.path == "task.toml"
                        ),
                        None,
                    )
                    if (
                        not entry
                        or not entry.digest
                        or entry.size is None
                        or entry.link is not None
                    ):
                        raise TaskTreeUnavailable(f"Missing task.toml for {task_id}")
                    entries[task_id] = entry
                await budget.read_files(
                    storage, list(entries.values()), max_bytes=MAX_FILE_BYTES
                )
                for task_id, entry in entries.items():
                    raw = await budget.read_file(
                        storage, entry, max_bytes=MAX_FILE_BYTES
                    )
                    used_bytes += len(raw)
                    if output and used_bytes > MAX_FILE_BYTES:
                        return TeamPreview(
                            tasks=output, trials=str(trials), next_offset=len(output)
                        )
                    try:
                        task = await asyncio.to_thread(
                            plan_version,
                            raw,
                            body.tasks[task_id],
                            body.rounds,
                            body.concurrency,
                            body.judge,
                        )
                    except (ValueError, TypeError) as exc:
                        raise HTTPException(
                            422,
                            detail=f"Check the team configuration for {task_id}",
                        ) from exc
                    # Return an oversized roster whole when it starts the page.
                    member_count += len(task.members) if task else 0
                    if output and member_count > TASK_ID_PAGE_SIZE:
                        return TeamPreview(
                            tasks=output, trials=str(trials), next_offset=len(output)
                        )
                    output[task_id] = task
                    if task:
                        trials += int(task.trials)
    except TaskTreeNotFound as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except TaskTreeUnavailable as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    return TeamPreview(tasks=output, trials=str(trials))
