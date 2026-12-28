"""What a version's own `start.sh` is offered and told, and whether it grades."""

from __future__ import annotations

import asyncio
import logging
import tomllib
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from fnmatch import fnmatchcase
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task, UserCredential
from ge_api.schemas import (
    SandboxSelection,
    StartEnvAgentLoginRead,
    StartEnvJudgeLoginRead,
    StartEnvLoginRead,
    StartEnvNameRead,
    TaskStartEnvRead,
)
from ge_api.services.api_proxy import proxy_address
from ge_api.services.credentials import (
    CredentialShapeRejected,
    credential_health,
    list_credentials,
    login_parts,
    read_credential,
)
from ge_api.services.owner_trust import start_sh_refusal_for_subject
from ge_api.services.regrade import stored_task_toml
from ge_api.services.sandbox import GCPBATCH, ImageLiveness, resolve_sandbox
from ge_api.services.task_storage import task_storage_reachable
from ge_api.services.task_tree import TaskTreeNotFound, TaskTreeUnavailable
from ge_api.services.visibility import visible_to
from ge_cli_core.models.job_env import (
    JOB_ENV_SELECTOR_NAMES,
    with_default_judge_effort,
)
from ge_cli_core.models.model_providers import MODEL_PROVIDERS, ModelSurface
from ge_cli_core.repo_manifest import LAUNCHER, task_launcher
from ge_cli_core.team import workflow
from ge_core.adapters.litellm_proxy import (
    LiteLlmProxyContractError,
    validated_runtime_base_url,
)
from ge_core.bundle import (
    CorruptBundleObject,
    LegacyTarballBundle,
    read_bundle_files,
)
from ge_core.config import Settings
from ge_core.gcp_batch.manifest import GRADED_IN_PLACE
from ge_core.gcp_batch.start_sh import literal_start_sh_args
from ge_core.harbor.provider_support import (
    PINNED_HARNESS_PROVIDER_SUPPORT,
    gateway_channel_for,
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
    TEAM_PROXY_NAMES,
    declared_names,
    seat_login_names,
    with_verifier_host,
)
from ge_core.models.task_secrets import TASK_SECRET_ENV_NAMES
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import TooLarge

START_SH_PATH = f"{LAUNCHER}/start.sh"
_TASK = "task.toml"
#: What `judge_login_env` fills a CLI's names with to see which takes what.
_KEY, _ADDRESS = "key", "https://address"
logger = logging.getLogger(__name__)


def _verifier_rules(toml: str) -> tuple[frozenset[str], frozenset[str]]:
    """Verifier `.env` names forcing script grading, and required verifier vars
    outside `JUDGE_FILL_NAMES` and `TASK_SECRET_ENV_NAMES`."""
    in_place_names = frozenset(verifier_vars(toml) | JOB_ENV_SELECTOR_NAMES)
    needs = {v.var for v in required_host_vars(toml) if v.section == "verifier"}
    required = frozenset(needs - (JUDGE_FILL_NAMES | TASK_SECRET_ENV_NAMES))
    return in_place_names, required


def agent_login_env(
    agent: str,
    cli: str,
    credential_id: UUID,
    provider: CredentialProvider,
    kind: CredentialKind,
) -> dict[str, Any]:
    """The names that give *agent*, on *cli*, a saved login: its address, key and how it
    is sent. The worker refuses by name a login with no address to write."""
    mode = team_cli_route(cli, provider, kind).mode
    if mode == "byok":
        raise ValueError("gateway seats use a run-scoped login")
    saved = {"credential": str(credential_id)}
    address = None if mode == "proxy" else provider_address(provider)
    sent = {"proxy": "bearer", "login": "oauth"}.get(mode, "provider")
    # Review findings answered in PR 4762, neither with a new refusal (Code rule 14):
    # two agents whose names end up as one get one login, as the guide says, and a key
    # with no address, which the page never offers, stops the run by name.
    url, key, auth = seat_login_names(agent)
    return {
        url: {"value": address} if address else saved | {"part": "address"},
        key: saved | {"part": "key"},
        auth: {"value": sent},
    }


def agent_clis(key: UserCredential, *, gateway: bool = False) -> list[str]:
    """The harnesses and programs that can use the selected transport."""
    parts = login_parts(key)
    rows = PINNED_HARNESS_PROVIDER_SUPPORT.values()
    clis = []
    for cli in sorted({n for row in rows for n in (row.harness, *row.programs)}):
        try:
            if gateway:
                if team_cli_route(cli, key.provider, key.kind).mode == "byok":
                    clis.append(cli)
                continue
            names = agent_login_env(
                "", cli, key.credential_id, key.provider, key.kind
            ).values()
        except ValueError:
            continue
        if all("value" in entry or entry["part"] in parts for entry in names):
            clis.append(cli)
    return clis


def launcher_gateway_origin(settings: Settings | None) -> str | None:
    """Use the explicitly configured, VM-reachable inference origin for a launcher."""
    if settings is None or not settings.cheaperinference_byok_enabled:
        return None
    origin = settings.meter.runtime_base_url_for(GCPBATCH)
    if not origin or settings.meter.cloud_unreachable_host(GCPBATCH):
        return None
    try:
        origin = validated_runtime_base_url(origin)
    except LiteLlmProxyContractError:
        return None
    return origin if origin.startswith("https://") else None


def declared_gateway_seats(files: Mapping[str, bytes]) -> list[str]:
    """Find explicitly declared per-seat login tuples with distinct names."""
    try:
        members = workflow(files.get(_TASK, b"")).get("members", [])
    except (UnicodeError, ValueError):
        return []
    if not isinstance(members, list):
        return []
    seats = [
        m["name"]
        for m in members
        if isinstance(m, dict) and isinstance(m.get("name"), str)
    ]
    distinct = Counter(seat_login_names(name) for name in seats)
    example = b"\n".join(files[path] for path in ENV_EXAMPLES if path in files)
    names = {n.name for n in declared_names(example.decode("utf-8", "replace"))}
    return [
        name
        for name in seats
        if distinct[seat_login_names(name)] == 1
        and names.issuperset(seat_login_names(name))
    ]


async def runnable_logins(session: AsyncSession, user_id: str) -> list[UserCredential]:
    """The saved logins of *user_id* that can fill a name now."""
    return [
        credential
        for credential in await list_credentials(session, user_id=user_id)
        if credential_health(credential) in RUNNABLE_HEALTH and login_parts(credential)
    ]


def team_proxy_env(
    files: Mapping[str, bytes],
    keys: Sequence[UserCredential],
    picked: Collection[UUID] = (),
) -> dict[str, Any]:
    """The team's proxy for a package with live lines for both its names: one of *keys*
    *picked* for an agent, else a private one, a default before the newest."""
    example = b"\n".join(files[path] for path in ENV_EXAMPLES if path in files)
    names = declared_names(example.decode("utf-8", "replace"))
    live = {name.name for name in names if not name.optional}
    # `proxy_key` signs a private proxy's pass for this run alone. A public one goes out
    # as its own key, so nobody's script gets it unless they picked it.
    proxies = sorted(
        (
            key
            for key in keys
            if key.kind is CredentialKind.API_PROXY
            and (key.tailnet_id or key.credential_id in picked)
        ),
        key=lambda key: (key.credential_id not in picked, not key.is_default),
    )
    if not proxies or not live.issuperset(TEAM_PROXY_NAMES):
        return {}
    chosen = proxies[0]
    saved = {"credential": str(chosen.credential_id)}
    return {
        name: saved | {"part": part}
        for name, part in zip(TEAM_PROXY_NAMES, ("address", "key"), strict=True)
    }


async def with_team_proxy(
    session: AsyncSession,
    storage: ObjectStorage,
    task: Task,
    env: dict[str, Any],
    user_id: str,
    picked: Collection[UUID],
) -> dict[str, Any]:
    """*env* with the team's proxy, unless the launch already gave either name; *picked*
    are the logins it chose for its agents."""
    if not env.keys().isdisjoint(TEAM_PROXY_NAMES):
        return env
    keys = await runnable_logins(session, user_id)
    if not any(key.kind is CredentialKind.API_PROXY for key in keys):
        return env
    with task_storage_reachable(storage):
        files = await read_bundle_files(
            storage, task.archive_digest or "", ENV_EXAMPLES
        )
    return env | team_proxy_env(files, keys, picked)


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
    in_place = bool(
        sandbox.get(GRADED_IN_PLACE) or literal_start_sh_args(start_sh) is not None
    )
    if not in_place:
        # What the ordinary fields give our grader, so a name for it is no loss. Review
        # finding (another login under that name) shown invalid: the ordinary field's
        # grades either way, as `env |= login` below puts it over the script's.
        given = {name.removeprefix(JUDGE_ENV_PREFIX) for name in login}
        given |= login.keys() | told.keys()
        toml = await stored_task_toml(task, storage=storage) or ""
        in_place_names, required = _verifier_rules(toml)
        # A required name an ordinary run leaves unfilled stops our grader; only the
        # script can have a value of its own for it.
        in_place = bool(required - given) or any(
            name in in_place_names or name.startswith(JUDGE_ENV_PREFIX)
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
    """The logins of *keys* that fit in names and that the task's verifier may call, a
    proxy once the run adds its host; none when Harbor cannot read its network."""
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
        if (
            proxy
            and not reaches(address)
            and (host := urlsplit(address or "").hostname)
        ):
            opened = verifier_reaches(with_verifier_host(task_toml, host))(address)
        else:
            opened = reaches(address)
        if env and opened:
            offered.append(
                StartEnvJudgeLoginRead(credential_id=key.credential_id, env=env)
            )
    return offered


async def _can_site_grade(
    session: AsyncSession,
    storage: ObjectStorage,
    task: Task,
    required: frozenset[str],
    *,
    settings: Settings | None,
    image_liveness: ImageLiveness | None,
) -> bool:
    """Whether `resolve_sandbox` and static `[verifier.env]` needs allow platform
    grading for default `start.sh` launches; fails closed on transient errors."""
    if settings is None or (required - JOB_ENV_SELECTOR_NAMES):
        return False
    try:
        _, kwargs = await resolve_sandbox(
            SandboxSelection(provider=GCPBATCH),
            settings=settings,
            storage=storage,
            task=task,
            session=session,
            image_publisher=None,
            image_liveness=image_liveness,
            start_sh=True,
        )
    except Exception as exc:  # noqa: BLE001 -- transient/admission errors keep form usable
        logger.warning(
            "start-env site_grades probe failed for %s: %s", task.task_id, exc
        )
        return False
    finally:
        await session.close()
    return not bool(kwargs.get(GRADED_IN_PLACE))


def _runs_start_sh(task_toml: bytes) -> bool:
    """Whether a version that holds a start.sh is launched by it. One whose task.toml
    cannot be read keeps its form, and the launch says what is wrong."""
    try:
        raw = tomllib.loads(task_toml.decode())
    except ValueError:
        return True
    return task_launcher(raw, holds_start_sh=True) == "package"


async def read_start_env(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    task_id: UUID,
    *,
    settings: Settings | None = None,
    image_liveness: ImageLiveness | None = None,
    gateway_available: bool = False,
) -> TaskStartEnvRead:
    """What *principal* can fill in for this version's launcher; `TaskTreeNotFound` when
    it has none or another person added it, `TaskTreeUnavailable` when unreadable."""
    task = await session.scalar(
        sa.select(Task).where(Task.task_id == task_id, visible_to(principal))
    )
    if (
        task is None
        or task.archive_digest is None
        or await start_sh_refusal_for_subject(session, task, principal.user_id)
    ):
        raise TaskTreeNotFound(f"no start.sh to run for task {task_id}")
    digest = task.archive_digest
    keys = await runnable_logins(session, principal.user_id)
    await session.close()
    try:
        with task_storage_reachable(storage):
            files = await read_bundle_files(
                storage, digest, (START_SH_PATH, _TASK, *ENV_EXAMPLES)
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
    raw_toml = files.get(_TASK, b"")
    if START_SH_PATH not in files or not _runs_start_sh(raw_toml):
        raise TaskTreeNotFound(f"no start.sh to run for task {task_id}")
    example = b"\n".join(files[path] for path in ENV_EXAMPLES if path in files)
    gateway_seats = (
        declared_gateway_seats(files)
        if gateway_available and launcher_gateway_origin(settings)
        else []
    )
    in_place_names, required = _verifier_rules(raw_toml.decode("utf-8", "replace"))
    site_grades = await _can_site_grade(
        session,
        storage,
        task,
        required,
        settings=settings,
        image_liveness=image_liveness,
    )
    return TaskStartEnvRead(
        names=[
            StartEnvNameRead(name=declared.name, optional=declared.optional)
            for declared in declared_names(example.decode("utf-8", "replace"))
            if not declared.name.startswith(TEAM_PROXY_NAMES[0])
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
                credential_id=key.credential_id, clis=clis, gateway_clis=gateway_clis
            )
            for key in keys
            for clis in [agent_clis(key)]
            for gateway_clis in [
                agent_clis(key, gateway=True)
                if gateway_seats and key.kind is CredentialKind.API_KEY
                else []
            ]
            if clis or gateway_clis
        ],
        gateway_seats=gateway_seats,
        # Off the event loop: its first call imports Harbor's task models.
        judge_logins=await asyncio.to_thread(_judge_logins, keys, raw_toml),
        site_grades=site_grades,
        verifier_in_place_names=sorted(in_place_names),
        verifier_required_names=sorted(required),
        judge_env_prefix=JUDGE_ENV_PREFIX,
    )
