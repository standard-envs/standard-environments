"""Launch a team the way its version names in task.toml (ADR-0098)."""

from __future__ import annotations

import tomllib

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.schemas import (
    JobSubmitRequest,
    RunGroupLaunchRequest,
    RunGroupSubmitRequest,
    SandboxSelection,
    StartShLaunchRequest,
)
from ge_api.services.run_groups import RunGroupRefused, select_tasks
from ge_api.services.sandbox import GCPBATCH
from ge_api.services.start_env import START_SH_PATH
from ge_api.services.task_storage import task_storage_reachable
from ge_cli_core.repo_manifest import PACKAGE_TAG, task_launcher
from ge_cli_core.team import TEAM_HARNESS
from ge_core.bundle import LegacyTarballBundle, read_bundle_files
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage


async def _runs_its_package(storage: ObjectStorage, archive_digest: str | None) -> bool:
    """Whether a stored version starts its own agents. One that cannot be read is left
    to the launch, which reads it again and says why."""
    if archive_digest is None:
        return False
    try:
        with task_storage_reachable(storage):
            files = await read_bundle_files(
                storage, archive_digest, (START_SH_PATH, "task.toml")
            )
        raw = tomllib.loads(files.get("task.toml", b"").decode())
    except (LegacyTarballBundle, OSError, ValueError):
        return False
    return task_launcher(raw, holds_start_sh=START_SH_PATH in files) == "package"


def asks_for_its_team(run: JobSubmitRequest | RunGroupLaunchRequest) -> bool:
    """Whether a launch asks for a task's own team without saying how it starts."""
    team = run.team_lineup is not None or run.agents == [TEAM_HARNESS]
    return team and run.start_sh is None


async def job_as_its_task_runs(
    storage: ObjectStorage, body: JobSubmitRequest, archive_digest: str | None
) -> JobSubmitRequest:
    """A team launch of a version that starts its own agents, as the start.sh run it is;
    any other as sent. Raises `ValueError` for a field start.sh never sees."""
    # Review findings shown invalid: one who did not add the version is refused with
    # that reason, never given another team instead, and so is a version that names
    # `package` but holds no start.sh. A request naming `start_sh` asks for that script.
    if not await _runs_its_package(storage, archive_digest):
        return body
    sent = body.model_dump(exclude_unset=True)
    sent.setdefault("sandbox", SandboxSelection(provider=GCPBATCH))
    return JobSubmitRequest.model_validate(
        sent | {"agents": [TEAM_HARNESS], "start_sh": StartShLaunchRequest()}
    )


async def group_as_its_tasks_run(
    session: AsyncSession,
    principal: Principal,
    storage: ObjectStorage,
    body: RunGroupSubmitRequest,
) -> RunGroupSubmitRequest:
    """The same for a benchmark launch, whose tasks must then all start their own."""
    if not asks_for_its_team(body.run):
        return body
    selection = await select_tasks(session, principal, body, for_share=False)
    tasks = [selected.task for selected in selection.tasks]
    # Indexing tags every version that can, so a large benchmark opens none of the rest.
    packages = [
        not {TEAM_HARNESS, PACKAGE_TAG}.isdisjoint(task.tags)
        and await _runs_its_package(storage, task.archive_digest)
        for task in tasks
    ]
    if not any(packages):
        return body
    if not all(packages):
        own = ", ".join(t.name for t, runs in zip(tasks, packages, strict=True) if runs)
        raise RunGroupRefused(
            f"launch the tasks that run their own start.sh apart: {own}"
        )
    sent = body.run.model_dump(exclude_unset=True) | {
        "start_sh": {task.task_id: StartShLaunchRequest() for task in tasks}
    }
    try:
        run = RunGroupLaunchRequest.model_validate(sent)
    except ValidationError as exc:
        raise RunGroupRefused(exc.errors()[0]["msg"]) from exc
    return body.model_copy(update={"run": run})
