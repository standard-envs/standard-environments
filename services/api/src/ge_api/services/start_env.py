"""What a version's own `start.sh` is offered and told, and whether it grades."""

from __future__ import annotations

import asyncio
import re
import tomllib
from collections.abc import Callable, Mapping
from fnmatch import fnmatchcase
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task, UserCredential
from ge_api.schemas import (
    StartEnvAgentLoginRead,
    StartEnvJudgeLoginRead,
    StartEnvLoginRead,
    StartEnvNameRead,
    TaskStartEnvRead,
)
from ge_api.services.api_proxy import proxy_address, proxy_catalog
from ge_api.services.credentials import (
    CredentialShapeRejected,
    credential_health,
    list_credentials,
    login_parts,
    read_credential,
)
from ge_api.services.owner_trust import start_sh_refusal
from ge_api.services.regrade import stored_task_toml
from ge_api.services.task_storage import task_storage_reachable
from ge_api.services.task_tree import TaskTreeNotFound, TaskTreeUnavailable
from ge_api.services.visibility import visible_to
from ge_cli_core.models.job_env import (
    JOB_ENV_SELECTOR_NAMES,
    with_default_judge_effort,
)
from ge_cli_core.models.model_providers import MODEL_PROVIDERS, ModelSurface
from ge_cli_core.repo_manifest import LAUNCHER
from ge_core.bundle import (
    CorruptBundleObject,
    LegacyTarballBundle,
    read_bundle_files,
)
from ge_core.gcp_batch.manifest import GRADED_IN_PLACE
from ge_core.harbor.provider_support import (
    PINNED_HARNESS_PROVIDER_SUPPORT,
    gateway_channel_for,
    names_no_level,
    provider_address,
    team_cli_route,
)
from ge_core.harbor.task_env import (
    JUDGE_FILL_NAMES,
    required_host_vars,
    verifier_vars,
)
from ge_core.layer_manifest import LayerManifestError
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    CredentialKind,
    CredentialNotMaterialisable,
    CredentialProvider,
    env_for,
)
from ge_core.models.start_env import (
    ENV_EXAMPLES,
    JUDGE_ENV_PREFIX,
    declared_names,
)
from ge_core.models.task_secrets import TASK_SECRET_ENV_NAMES
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import TooLarge

_START = f"{LAUNCHER}/start.sh"
_TASK = "task.toml"
#: What `judge_login_env` fills a CLI's names with to see which takes what.
_KEY, _ADDRESS = "key", "https://address"


def agent_login_env(
    agent: str,
    cli: str,
    credential_id: UUID,
    provider: CredentialProvider,
    kind: CredentialKind,
) -> dict[str, Any]:
    """The names that give *agent*, on *cli*, a saved login: its address, key and how it
    is sent. The worker refuses by name a login with no address to write."""
    route = team_cli_route(cli, provider, kind)
    saved = {"credential": str(credential_id)}
    # Another maker's key goes to that maker's own API: no gateway of ours is there.
    byok = route.mode == "byok"
    address = (
        None
        if route.mode == "proxy"
        else provider_address(provider, route.protocol if byok else None)
    )
    sent = {"proxy": "bearer", "byok": "bearer", "login": "oauth"}.get(
        route.mode, "provider"
    )
    # Review findings answered in PR 4762, neither with a new refusal (Code rule 14):
    # two agents whose names end up as one get one login, as the guide says, and a key
    # with no address, which the page never offers, stops the run by name.
    prefix = "TEAM_SEAT_" + re.sub("[^A-Z0-9]", "_", agent.upper())
    return {
        f"{prefix}_URL": {"value": address} if address else saved | {"part": "address"},
        f"{prefix}_KEY": saved | {"part": "key"},
        f"{prefix}_AUTH": {"value": sent},
    }


def agent_clis(key: UserCredential) -> list[str]:
    """The harnesses and programs whose agent can take *key*, by `agent_login_env`."""
    parts = login_parts(key)
    rows = PINNED_HARNESS_PROVIDER_SUPPORT.values()
    clis = []
    for cli in sorted({n for row in rows for n in (row.harness, *row.programs)}):
        try:
            names = agent_login_env(
                "", cli, key.credential_id, key.provider, key.kind
            ).values()
        except ValueError:
            continue
        if all("value" in entry or entry["part"] in parts for entry in names):
            clis.append(cli)
    return clis


def _no_effort(key: UserCredential, clis: list[str]) -> dict[str, list[str]]:
    """The harnesses of *clis* that take a level by the model's name, each with the
    models of *key* that have none there, though its own list gives them levels."""
    if key.kind is not CredentialKind.API_PROXY:
        return {}
    listed = [m.provider_model_id for m in proxy_catalog(key).models if m.efforts]
    bare = {cli: [name for name in listed if names_no_level(cli, name)] for cli in clis}
    return {cli: names for cli, names in bare.items() if names}


def judge_login_env(key: UserCredential) -> dict[str, Any] | None:
    """The names that give the package's judge *key*, or None when its CLI's variables
    hold more than a key and an address as they are."""
    parts = login_parts(key)
    if "address" in parts:
        harness = next(
            (
                row.harness
                for row in MODEL_PROVIDERS.values()
                if row.credential_provider is key.provider
                and row.harness
                and row.serves(ModelSurface.JUDGE)
            ),
            None,
        )
        if harness is None:
            return None
        names = gateway_channel_for(harness).runtime_env(key=_KEY, base_url=_ADDRESS)
    else:
        try:
            names = env_for(key.provider, key.kind, _KEY).env if parts else {}
        except CredentialNotMaterialisable:
            return None
    if not names or any(value.startswith(f"{_ADDRESS}/") for value in names.values()):
        return None
    saved = {"credential": str(key.credential_id)}
    filled = {_KEY: saved | {"part": "key"}, _ADDRESS: saved | {"part": "address"}}
    return {
        f"{JUDGE_ENV_PREFIX}{name}": filled.get(value, {"value": value})
        for name, value in names.items()
    }


async def start_sh_grading(
    session: AsyncSession,
    storage: ObjectStorage,
    task: Task,
    start_sh: dict[str, Any],
    sandbox: dict[str, Any],
    *,
    judge: Mapping[str, str],
    judge_credential_id: UUID | None,
    user_id: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The `start_sh` and *sandbox* a launch stores. Its script is told the *judge*, and
    grades with its login when our grader cannot or would miss a value it was given."""
    env: dict[str, Any] = start_sh["env"]
    login = (
        judge_login_env(
            await read_credential(
                session, credential_id=judge_credential_id, user_id=user_id
            )
        )
        if judge_credential_id is not None
        else None
    ) or {}
    told = with_default_judge_effort(judge) or {}
    # Review finding (a changed roster must keep the grading here) shown invalid: Harbor
    # gives a verifier the `tests` folders alone, never the roster in `task.toml`.
    in_place = bool(sandbox.get(GRADED_IN_PLACE) or start_sh["args"])
    if not in_place:
        # What the ordinary fields give our grader, so a name for it is no loss. Review
        # finding (another login under that name) shown invalid: the ordinary field's
        # grades either way, as `env |= login` below puts it over the script's.
        given = {name.removeprefix(JUDGE_ENV_PREFIX) for name in login}
        given |= login.keys() | told.keys()
        toml = await stored_task_toml(task, storage=storage) or ""
        read = verifier_vars(toml)
        # A required name an ordinary run leaves unfilled stops our grader; only the
        # script can have a value of its own for it.
        needs = {v.var for v in required_host_vars(toml) if v.section == "verifier"}
        filled = given | JUDGE_FILL_NAMES | TASK_SECRET_ENV_NAMES
        in_place = bool(needs - filled) or any(
            name in read
            or name in JOB_ENV_SELECTOR_NAMES
            or name.startswith(JUDGE_ENV_PREFIX)
            for name in env.keys() - given
        )
    env = env | {name: {"value": value} for name, value in told.items()}
    if in_place:
        env |= login
        sandbox = {k: v for k, v in sandbox.items() if k != "images"}
        sandbox[GRADED_IN_PLACE] = True
    return start_sh | {"env": env}, sandbox


def verifier_reaches(task_toml: bytes) -> Callable[[str | None], bool]:
    """Whether the task's verifier may call an address, by Harbor's own reading of its
    network; an unknown address counts only on an open one."""
    from harbor.models.task.config import NetworkMode, TaskConfig
    from harbor.models.task.verifier_mode import resolve_effective_verifier_env_config
    from harbor.trial.network_policy import resolve_verifier_phase_policy

    raw = tomllib.loads(task_toml.decode())
    config = TaskConfig.model_validate(
        {key: raw[key] for key in ("environment", "verifier") if key in raw}
    )
    own = resolve_effective_verifier_env_config(config, None) or config.environment
    policy = resolve_verifier_phase_policy(config, baseline=own.resolve_baseline())

    def reaches(address: str | None) -> bool:
        """Match the address's host as the network does."""
        host = (urlsplit(address or "").hostname or "").lower()
        if policy.network_mode is NetworkMode.PUBLIC:
            return not any(fnmatchcase(host, entry) for entry in policy.blocked_hosts)
        return any(fnmatchcase(host, entry) for entry in policy.allowed_hosts)

    return reaches


def _judge_logins(
    keys: list[UserCredential], task_toml: bytes
) -> list[StartEnvJudgeLoginRead]:
    """The logins of *keys* that can be written as names and whose host the task's
    verifier may call; none when Harbor cannot read its network."""
    # Review finding (other errors, or no file) shown invalid: Harbor's reader raised
    # only `ValueError` on 22,554 odd tables, and ingest requires a task.toml.
    try:
        reaches = verifier_reaches(task_toml)
    except ValueError:
        return []
    offered = []
    for key in keys:
        env = judge_login_env(key)
        try:
            proxy = key.kind is CredentialKind.API_PROXY
            address = proxy_address(key) if proxy else provider_address(key.provider)
        except CredentialShapeRejected:
            continue
        if env and reaches(address):
            offered.append(
                StartEnvJudgeLoginRead(credential_id=key.credential_id, env=env)
            )
    return offered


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
    keys = [
        credential
        for credential in await list_credentials(session, user_id=principal.user_id)
        if credential_health(credential) in RUNNABLE_HEALTH and login_parts(credential)
    ]
    await session.close()
    try:
        with task_storage_reachable(storage):
            files = await read_bundle_files(
                storage, digest, (_START, _TASK, *ENV_EXAMPLES)
            )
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
        logins=[
            StartEnvLoginRead(
                credential_id=key.credential_id, label=key.label, part=part
            )
            for key in keys
            for part in login_parts(key)
        ],
        agent_logins=[
            StartEnvAgentLoginRead(
                credential_id=key.credential_id,
                clis=clis,
                no_effort=_no_effort(key, clis),
            )
            for key in keys
            if (clis := agent_clis(key))
        ],
        # Off the event loop: its first call imports Harbor's task models.
        judge_logins=await asyncio.to_thread(
            _judge_logins, keys, files.get(_TASK, b"")
        ),
    )
