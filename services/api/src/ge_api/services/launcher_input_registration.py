"""Register a launcher input mapping on one stored team package version."""

import asyncio
from collections import defaultdict
from uuid import UUID

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from ge_api.db.tables import Task
from ge_api.services.owner_trust import start_sh_refusal
from ge_api.services.task_storage import task_storage_reachable
from ge_api.services.task_tree import TaskTreeNotFound, TaskTreeUnavailable
from ge_api.services.visibility import visible_to
from ge_cli_core.repo_manifest import LAUNCHER
from ge_core.bundle import LegacyTarballBundle, open_bundle
from ge_core.harbor.launcher_inputs import (
    LauncherInputDeclaration,
    LauncherInputError,
    MemberPick,
    resolve_launcher_inputs,
)
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage


async def register_launcher_inputs(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    task_id: UUID,
    declaration: LauncherInputDeclaration,
) -> None:
    """Check the declared locations before conditionally binding the exact archive."""
    version = Task.task_id == task_id, visible_to(principal)
    binding = Task.launcher_input_declaration
    task = await session.scalar(
        sa.select(Task).where(*version).options(undefer(binding))
    )
    missing = f"no start.sh to run for task {task_id}"
    if (
        task is None
        or task.archive_digest is None
        or start_sh_refusal(task.contributor_id, principal)
    ):
        raise TaskTreeNotFound(missing)
    digest = task.archive_digest
    if declaration.task_id != task_id or declaration.archive_digest != digest:
        raise TaskTreeUnavailable("the task version or archive does not match")
    previous = task.launcher_input_declaration
    if previous is not None:
        try:
            saved = LauncherInputDeclaration.model_validate(previous)
        except ValidationError as exc:
            raise TaskTreeUnavailable("unrecognized declaration") from exc
        if saved == declaration:
            return
        if saved.task_id != task_id or saved.archive_digest == digest:
            raise TaskTreeUnavailable("launcher inputs already registered")

    await session.close()
    paths: set[str] = set()
    fields: dict[str, set[str]] = defaultdict(set)
    for source in declaration.inputs:
        paths.update((source.path, *source.mirrors))
        for roster in source.rosters:
            for name, member in roster.members.items():
                fields[name].update(member.fields)
    picks = {name: MemberPick(frozenset(keys)) for name, keys in fields.items()}
    start = f"{LAUNCHER}/start.sh"
    try:
        with task_storage_reachable(storage):
            async with open_bundle(
                storage, digest, ("task.toml", start), expand=lambda _: paths
            ) as opened:
                if start not in opened.files:
                    raise TaskTreeNotFound(missing)
                await asyncio.to_thread(
                    resolve_launcher_inputs,
                    opened.root,
                    declaration,
                    task_id=task_id,
                    archive_digest=digest,
                    picks=picks,
                )
    except LegacyTarballBundle as exc:
        raise TaskTreeNotFound(missing) from exc
    except LauncherInputError as exc:
        raise TaskTreeUnavailable(f"invalid launcher inputs: {exc}") from exc
    except (FileNotFoundError, ValueError) as exc:
        raise TaskTreeUnavailable("task bundle is unavailable") from exc

    updated = await session.scalar(
        sa.update(Task)
        .where(
            *version,
            Task.contributor_id == principal.user_id,
            Task.archive_digest == digest,
            binding == previous,
        )
        .values(launcher_input_declaration=declaration.model_dump(mode="json"))
        .returning(Task.task_id)
    )
    if updated is None:
        raise TaskTreeUnavailable("task or launcher inputs changed during registration")
