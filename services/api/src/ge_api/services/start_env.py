"""The names and logins the task page offers for a version's own `start.sh`."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task
from ge_api.schemas import StartEnvLoginRead, StartEnvNameRead, TaskStartEnvRead
from ge_api.services.credentials import (
    credential_health,
    list_credentials,
    login_parts,
)
from ge_api.services.owner_trust import start_sh_refusal
from ge_api.services.task_storage import task_storage_reachable
from ge_api.services.task_tree import TaskTreeNotFound, TaskTreeUnavailable
from ge_api.services.visibility import visible_to
from ge_cli_core.repo_manifest import LAUNCHER
from ge_core.bundle import (
    CorruptBundleObject,
    LegacyTarballBundle,
    read_bundle_files,
)
from ge_core.layer_manifest import LayerManifestError
from ge_core.models.credential import RUNNABLE_HEALTH
from ge_core.models.start_env import ENV_EXAMPLES, declared_names
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import TooLarge

_START = f"{LAUNCHER}/start.sh"


async def read_start_env(
    session: AsyncSession, storage: ObjectStorage, principal: Principal, task_id: UUID
) -> TaskStartEnvRead:
    """What *principal* can fill in for this version's launcher; `TaskTreeNotFound` when
    it has none or another person added it, `TaskTreeUnavailable` when unreadable."""
    task = await session.scalar(
        sa.select(Task).where(Task.task_id == task_id, visible_to(principal))
    )
    if (
        task is None
        or task.archive_digest is None
        or start_sh_refusal(task.contributor_id, principal)
    ):
        raise TaskTreeNotFound(f"no start.sh to run for task {task_id}")
    digest = task.archive_digest
    logins = [
        StartEnvLoginRead(
            credential_id=credential.credential_id, label=credential.label, part=part
        )
        for credential in await list_credentials(session, user_id=principal.user_id)
        if credential_health(credential) in RUNNABLE_HEALTH
        for part in login_parts(credential)
    ]
    await session.close()
    try:
        with task_storage_reachable(storage):
            files = await read_bundle_files(storage, digest, (_START, *ENV_EXAMPLES))
    except LegacyTarballBundle:
        # It is not read file by file, so its page shows no option and no error.
        files = {}
    except (
        FileNotFoundError,
        CorruptBundleObject,
        LayerManifestError,
        TooLarge,
    ) as exc:
        raise TaskTreeUnavailable("task bundle is unavailable") from exc
    if _START not in files:
        raise TaskTreeNotFound(f"no start.sh to run for task {task_id}")
    example = b"\n".join(files[path] for path in ENV_EXAMPLES if path in files)
    return TaskStartEnvRead(
        names=[
            StartEnvNameRead(name=declared.name, optional=declared.optional)
            for declared in declared_names(example.decode("utf-8", "replace"))
        ],
        logins=logins,
    )
