"""The in-VM half of the GCP Batch lane.

Runs as the Batch job's container: reads its `PhaseManifest`, materialises the
task (and, for the grader, the agent phase's output tree), runs the very same
`LocalHarborRunner` the worker uses locally, then ships the whole runner job
dir back as one layered CAS tree and writes `PhaseDone`. The Batch task exits
0 only once `done.json` is written; a job that ends without it is an
infrastructure failure, never a graded result.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import tomllib
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Iterable,
    Mapping,
)
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import IO, Any, Protocol, TypeGuard, cast
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from ge_cli_core.harbor.pin import running_harbor_commit
from ge_cli_core.harbor.safe_read import (
    _O_CLOEXEC,
    _O_NOFOLLOW,
    _O_NONBLOCK,
    MAX_INGEST_JSON_BYTES,
    _open_dir_nofollow,
    resolve_chosen_root,
)
from ge_cli_core.scrubber import Scrubber, scrub_materials
from ge_cli_core.task_path import TaskPath
from ge_core.adapters.local_runner import (
    LocalHarborRunner,
    _credential_bearing,
    _runner_state_event,
    compose_interpolation_layers,
)
from ge_core.bundle import bundle_path, materialise_bundle, skill_reference_parts
from ge_core.filesystem_events import _AsyncTreeChanges
from ge_core.gcp_batch.client import WORK_DIR, read_secret_version
from ge_core.gcp_batch.manifest import (
    SECRET_ENV_NAME,
    SECRET_VERSION_ENV_NAME,
    SOURCE_PATH_PLACEHOLDER,
    TASK_PATH_SCHEME,
    BatchPhase,
    CasLocation,
    ContainerLimits,
    PhaseDone,
    PhaseManifest,
    SecretPayload,
    done_object,
    manifest_object,
    usage_object,
)
from ge_core.gcp_batch.objects import NamedObjectStore
from ge_core.gcp_batch.operator_exec import (
    OperatorLaunch,
    matches_operator,
    operator_container,
    pull_operator,
    recover_operator,
)
from ge_core.gcp_batch.registry import (
    _DEFAULT_VARIANT,
    _FULL_DIGEST,
    ObservedLayerBytes,
    PullEvidence,
    _requested_platform,
    registry_region_for,
)
from ge_core.gcp_batch.shape import declared_task
from ge_core.gcp_batch.start_sh import (
    START_SH_KEY,
    StartShLaunch,
    adopt_job_folder,
    launched_folder,
    literal_start_sh_args,
    start_sh_args,
    start_sh_container,
)
from ge_core.gcp_batch.usage import (
    PhaseUsage,
    UsageSampler,
    agent_output_counts,
    failed_collection_count,
    net_dev_delta,
    read_net_dev,
    verifier_timeouts,
)
from ge_core.harbor.evidence import LOCAL_JOBS_SUBDIR
from ge_core.harbor.guarded_environment import CONTAINER_CPUS_ENV, CONTAINER_MEMORY_ENV
from ge_core.harbor.image_build import cleanup_image_builds
from ge_core.harbor.local_image_staging import validate_digest_aliases
from ge_core.harbor_runtime import (
    LAUNCH_INTENT_TIMEOUT_SECONDS,
    launch_intent_remaining,
    read_runtime_record,
)
from ge_core.layer_manifest import put_run_tree
from ge_core.live.vm import VmLivePublication
from ge_core.models.sandbox_images import CENTRAL_REGISTRY_PLATFORM
from ge_core.models.start_env import (
    judge_address_host,
    launcher_gateway_env_names,
    login_texts,
    start_env_text,
)
from ge_core.models.task_secrets import TASK_SECRET_ENV_NAMES
from ge_core.ports.model_gateway import ModelRoute
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus
from ge_core.ports.storage import ObjectStorage
from ge_core.runner_images import TeamOperatorBinding
from ge_core.source_token_channel import PullToken, SourceTokenChannel
from ge_core.thread_work import joined, shielded_thread

logger = logging.getLogger(__name__)

_MODEL_ROUTE: TypeAdapter[ModelRoute] = TypeAdapter(ModelRoute)
_TERMINAL = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)


async def _phase_change(
    events: list[asyncio.Event], tasks: list[asyncio.Task[None]]
) -> None:
    """Wait for a phase event, group transition, or watcher retry."""
    waits = [asyncio.create_task(event.wait()) for event in events]
    try:
        await asyncio.wait([*waits, *tasks], return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in waits:
            task.cancel()
        await asyncio.gather(*waits, return_exceptions=True)


async def _runtime_group_exit(
    job_dir: Path,
    interval: float,
    timeout_seconds: float = LAUNCH_INTENT_TIMEOUT_SECONDS,
) -> None:
    """Wake on runtime group absence or the existing launch-intent expiry."""
    try:
        record = await asyncio.to_thread(read_runtime_record, job_dir / "runtime.json")
    except (OSError, UnicodeError, ValueError):
        delay = await asyncio.to_thread(
            launch_intent_remaining,
            job_dir / "runtime.json",
            timeout_seconds=timeout_seconds,
        )
        if delay is None:
            await asyncio.Future()
        else:
            await asyncio.sleep(delay)
        return
    # Safety sampling checks the whole kernel group, not receipt state; a leader
    # exit event alone cannot prove that all descendants have exited.
    while True:
        try:
            os.killpg(record.pgid, 0)
        except ProcessLookupError:
            return
        except (PermissionError, OSError):
            pass
        await asyncio.sleep(max(interval, 0.05))


class PhaseSetupError(RuntimeError):
    """The manifest cannot be turned into a runnable Harbor job."""


#: Where a trial-level regrade links its one source trial for Harbor to grade.
ONE_TRIAL_SUBDIR = "one-trial"


def _source_trial(manifest: PhaseManifest) -> str | None:
    """The one trial a trial-level regrade names, refused unless it is a single
    folder of the source tree."""
    name = manifest.source_trial_name
    if name is not None and (name in {"", ".", ".."} or "/" in name or "\\" in name):
        raise PhaseSetupError("regrade names a trial outside its source tree")
    return name


def resolve_job_config(
    manifest: PhaseManifest, *, bundle_root: Path, source_root: Path
) -> dict[str, Any]:
    """Replace manifest placeholders with VM-local paths. Pure; no IO."""
    config = copy.deepcopy(manifest.harbor_job_config)
    for task in config.get("tasks") or []:
        path = str(task.get("path", ""))
        if path.startswith(TASK_PATH_SCHEME):
            digest = path[len(TASK_PATH_SCHEME) :]
            if digest not in manifest.task_archive_digests:
                raise PhaseSetupError(f"task path names an undeclared digest: {digest}")
            task["path"] = str(bundle_path(bundle_root, digest))
    for agent in config.get("agents") or []:
        skills = agent.get("skills") if isinstance(agent, dict) else None
        if not isinstance(skills, list):
            continue
        for index, entry in enumerate(skills):
            parts = skill_reference_parts(entry)
            if parts is None:
                continue
            if parts[0] not in manifest.skill_overlay_digests:
                raise PhaseSetupError(
                    f"agent names an undeclared skill overlay: {parts[0]}"
                )
            skills[index] = str(bundle_path(bundle_root, parts[0]) / parts[1])
    for source in config.get("source_jobs") or []:
        if source.get("path") == SOURCE_PATH_PLACEHOLDER:
            if manifest.phase is not BatchPhase.GRADER:
                raise PhaseSetupError("only the grader phase regrades a source job")
            # 182: a regrade of a foreign job's output resolves under that
            # job's own id -- the CAS tree's directory layout never changes.
            source_job_id = manifest.source_job_id or manifest.job_id
            source["path"] = str(
                source_root / ONE_TRIAL_SUBDIR
                if _source_trial(manifest) is not None
                else source_root / LOCAL_JOBS_SUBDIR / str(source_job_id)
            )
    return config


def _build_spec(
    manifest: PhaseManifest, config: dict[str, Any], secret: SecretPayload | None
) -> JobSpec:
    """Reassemble the public and private inputs before exposing either to Harbor."""
    payload = secret or SecretPayload()
    try:
        payload.check_team(manifest.job_id, manifest.team_execution)
    except ValueError as exc:
        raise PhaseSetupError(str(exc)) from None
    if manifest.phase is BatchPhase.GRADER:
        # The regrade runs no agent: only the judge's credential may enter, and
        # an agent channel against an agent-less config is refused at launch.
        # A launcher's logins share the secret, and none of them is the grader's either.
        # Review finding (a login picked for HF_TOKEN stays) shown invalid: the worker
        # resolves that name once, from the pick, and the task's environment needs it.
        payload = payload.model_copy(
            update={
                "credential": None,
                "team_roles": None,
                "task_secrets": {
                    name: value
                    for name, value in payload.task_secrets.items()
                    if name in TASK_SECRET_ENV_NAMES
                },
            }
        )
    route = (
        _MODEL_ROUTE.validate_python(manifest.model_route)
        if manifest.model_route is not None
        else None
    )
    # 233b review: the typed field wins when present; a legacy manifest without
    # it keeps whatever raw mapping `harbor_job_config` already carried.
    if manifest.gateway_channel is not None:
        config["gateway_channel"] = manifest.gateway_channel
    return JobSpec(
        job_id=manifest.job_id,
        team_execution=manifest.team_execution,
        team_regrade=manifest.team_regrade is not None,
        team_contract=payload.approval.contract if payload.approval else None,
        team_roles=payload.team_roles,
        harbor_job_config=config,
        # The VM is the Docker host; Harbor runs its docker provider there.
        environment="docker",
        submitted_by=manifest.submitted_by,
        litellm_key=payload.litellm_key,
        gateway_runtime=payload.gateway_runtime,
        judge_gateway_runtime=payload.judge_gateway_runtime,
        extra_env=dict(manifest.extra_env),
        credential=payload.credential,
        judge_credential=payload.judge_credential,
        task_secrets=dict(payload.task_secrets),
        model_route=route,
    )


_PULL_TIMEOUT_SECONDS: float = 1800
#: The image store QA-STA-988-STORE verified (2026-12-18); no other gives evidence.
_CONTAINERD_STORE = ["driver-type", "io.containerd.snapshotter.v1"]
_DOCKER_INFO_FORMAT = "{{json .DriverStatus}}\t{{.OSType}}/{{.Architecture}}"
# Statuses the runner image's pinned Docker CLI (images/batch-runner/Dockerfile:16)
# prints without a terminal; any other line withholds its pull.
_PULL_LAYER_STATUSES = frozenset(
    {
        "Pulling fs layer",
        "Waiting",
        "Downloading",
        "Verifying Checksum",
        "Download complete",
        "Extracting",
        "Pull complete",
        "Already exists",
    }
)
_PULL_LAYER_LINE = re.compile(r"^([0-9a-f]{12}): (.+)$")
_PULL_FROM_LINE = re.compile(r"^\S+: Pulling from \S+$")
_PULL_DIGEST_LINE = re.compile(r"^Digest: (sha256:[0-9a-f]{64})$")


def _docker_store_platform(docker: str) -> str | None:
    """The daemon's platform when its image store is the verified containerd one, else
    None; a failed, hung or malformed `docker info` is no evidence."""
    try:
        out = subprocess.run(
            [docker, "info", "--format", _DOCKER_INFO_FORMAT],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    status, _, platform = out.stdout.strip().partition("\t")
    try:
        rows = json.loads(status) if out.returncode == 0 else None
    except json.JSONDecodeError:
        return None
    if not isinstance(rows, list) or _CONTAINERD_STORE not in rows:
        return None
    return _canonical_platform(platform)


def _pull_evidence(
    lines: Iterable[str], remote: str, platform: str
) -> PullEvidence | None:
    """The layers one containerd-store pull of *remote* printed as fetched, or None
    when any line, layer outcome or digest is ambiguous."""
    seen: dict[str, set[str]] = {}
    digests: set[str] = set()
    up_to_date = newer = ambiguous = False
    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line or line == remote or _PULL_FROM_LINE.fullmatch(line):
            continue
        if layer := _PULL_LAYER_LINE.fullmatch(line):
            ambiguous |= layer[2] not in _PULL_LAYER_STATUSES
            seen.setdefault(layer[1], set()).add(layer[2])
        elif digest := _PULL_DIGEST_LINE.fullmatch(line):
            digests.add(digest[1])
        elif line == f"Status: Image is up to date for {remote}":
            up_to_date = True
        elif line == f"Status: Downloaded newer image for {remote}":
            newer = True
        else:
            ambiguous = True
    fetched = {i for i, statuses in seen.items() if "Download complete" in statuses}
    cached = {i for i, statuses in seen.items() if "Already exists" in statuses}
    if (
        ambiguous
        or len(digests) > 1
        or fetched & cached
        or fetched | cached != seen.keys()
        or (not seen and not up_to_date)
        or (up_to_date and (newer or bool(fetched)))
    ):
        return None
    return PullEvidence(
        reference=remote,
        platform=platform,
        manifest_digest=next(iter(digests), None),
        layers=frozenset(fetched),
    )


def _pull(docker: str, remote: str, platform: str | None) -> PullEvidence | None:
    """`docker pull` *remote*, raising as `subprocess.run(check=True, timeout=...)`
    did; stdout is parsed line by line and stderr stays on the VM log."""
    cmd = [docker, "pull", remote]
    expired = threading.Event()
    with subprocess.Popen(
        cmd, stdout=subprocess.PIPE, text=True, errors="replace"
    ) as proc:
        stdout = cast(IO[str], proc.stdout)

        def expire() -> None:
            """Kill the pull at its one-shot deadline."""
            expired.set()
            proc.kill()

        deadline = threading.Timer(_PULL_TIMEOUT_SECONDS, expire)
        deadline.start()
        try:
            found = _pull_evidence(stdout, remote, platform or "")
        except BaseException:
            proc.kill()
            raise
        finally:
            deadline.cancel()
            code = proc.wait()
    if expired.is_set() and code:
        raise subprocess.TimeoutExpired(cmd, _PULL_TIMEOUT_SECONDS)
    if code:
        raise subprocess.CalledProcessError(code, cmd)
    return found if platform is not None else None


def stage_images(
    images: dict[str, str],
    *,
    docker: str = "docker",
    login: Callable[[], None] | None = None,
) -> list[PullEvidence | None] | None:
    """Pull and tag each image (*login* first, as a registry token lasts about an hour);
    return each pull's evidence, None where withheld, or None off the verified store."""
    validate_digest_aliases(images)
    platform = _docker_store_platform(docker) if images else None
    pulls: list[PullEvidence | None] = []
    for local, remote in sorted(images.items()):
        if login is not None:
            login()
        pulls.append(_pull(docker, remote, platform))
        if "@" not in local:
            subprocess.run([docker, "tag", remote, local], check=True, timeout=60)
        logger.info("staged image %s <- %s", local, remote)
    return pulls if platform is not None or not images else None


_COMPOSE_BRACE_OP_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(:-|:\+|:\?|-|\+|\?)")
_COMPOSE_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _is_pinned_ref(reference: str) -> bool:
    """Whether *reference* names a repository with a full 64-hex sha256 pin."""
    base, at, digest = reference.partition("@")
    return bool(at and "/" in base and _FULL_DIGEST.fullmatch(digest))


def _active_direct_ar_roles(
    raw: Mapping[str, Any] | None,
    *,
    phase: BatchPhase | None,
    verifier_disabled: bool,
) -> tuple[bool, bool]:
    """Return `(include_environment, include_verifier)` for *phase* and *raw*."""
    include_verifier = not verifier_disabled
    # Review (PR 4230): graded-in-place AGENT jobs run verifiers (including separate
    # step verifiers) on the agent VM with verifier.disable unset; two-phase AGENT
    # jobs set verifier.disable=True, so verifier_disabled is the authoritative gate.
    if phase is not BatchPhase.GRADER:
        return True, include_verifier
    if not include_verifier:
        return False, False
    if raw is None:
        return True, True
    from ge_cli_core.harbor.task_instruction import declared_step_names, is_step_name
    from ge_cli_core.task_layout import step_verifier_separate

    verifier = raw.get("verifier")
    verifier_map = verifier if isinstance(verifier, Mapping) else {}
    declared = raw.get("steps")
    if isinstance(declared, list) and declared:
        step_by_name = {
            step.get("name"): step
            for step in declared
            if isinstance(step, Mapping) and isinstance(step.get("name"), str)
        }
        names = [name for name in declared_step_names(raw) if is_step_name(name)]
        if not names:
            return True, True
        any_shared = any(
            not step_verifier_separate(
                verifier_map,
                (
                    step_verifier
                    if isinstance(
                        (step_verifier := step_by_name.get(name, {}).get("verifier")),
                        Mapping,
                    )
                    else {}
                ),
            )
            for name in names
        )
        return any_shared, True
    separate = step_verifier_separate(verifier_map, {})
    has_own_verifier_env = isinstance(verifier_map.get("environment"), Mapping)
    return (not separate or not has_own_verifier_env), True


def _resolve_compose_image_interpolation(
    value: str,
    env: Mapping[str, str] | None = None,
    report: Callable[[str, str | None], None] | None = None,
) -> str:
    """Resolve Docker Compose `${VAR:-default}` and `$VAR` in a single pass without
    re-interpolating values; *report* hears each name looked up and its operator."""
    if "$" not in value:
        return value
    lookup = env or {}
    sentinel = "\x00DOLLAR\x00"
    while sentinel in value:
        sentinel += "\x00"
    text = value.replace("$$", sentinel)
    ends = _compose_brace_ends(text)
    out: list[str] = []
    stack = [(0, len(text))]
    while stack:
        i, n = stack.pop()
        while i < n:
            if text[i] == "$" and i + 1 < n:
                if text[i + 1] == "{":
                    if (close := ends.get(i)) is not None:
                        operation = _COMPOSE_BRACE_OP_RE.match(text, i + 2, close)
                        if operation is None:
                            result = _plain_compose_brace(
                                text[i + 2 : close], lookup, report
                            )
                        else:
                            name, op = operation.groups()
                            if report is not None:
                                report(name, op)
                            resolved = _eval_compose_operator(op, lookup.get(name))
                            if resolved is None:
                                stack.append((close + 1, n))
                                stack.append((operation.end(), close))
                                break
                            result = resolved
                        out.append(result)
                        i = close + 1
                        continue
                elif text[i + 1].isalpha() or text[i + 1] == "_":
                    j = i + 2
                    while j < n and (text[j].isalnum() or text[j] == "_"):
                        j += 1
                    name = text[i + 1 : j]
                    if report is not None:
                        report(name, None)
                    out.append(lookup.get(name, ""))
                    i = j
                    continue
            out.append(text[i])
            i += 1
    return "".join(out).replace(sentinel, "$")


def _compose_brace_ends(text: str) -> dict[int, int]:
    """Where each closed `${` of *text* ends, by where it starts."""
    ends: dict[int, int] = {}
    opened: list[int] = []
    for mark in re.finditer(r"\$\{|\}", text):
        if mark.group() != "}":
            opened.append(mark.start())
        elif opened:
            ends[opened.pop()] = mark.start()
    return ends


def _plain_compose_brace(
    expr: str,
    env: Mapping[str, str],
    report: Callable[[str, str | None], None] | None,
) -> str:
    """The value of `${NAME}`; anything else in braces stays as written."""
    if not _COMPOSE_VAR_NAME_RE.match(expr):
        return "${" + expr + "}"
    if report is not None:
        report(expr, None)
    return env.get(expr, "")


def _eval_compose_operator(op: str, value: str | None) -> str | None:
    """What a `${NAME<op>word}` gives for the name's *value*, or None for its word."""
    if op == ":-":
        return value or None
    if op == "-":
        return value
    if op == ":+":
        return None if value else ""
    if op == "+":
        return None if value is not None else ""
    return value or ""


def _canonical_platform(value: object) -> str | None:
    """Canonical `os/arch[/variant]` via `registry._requested_platform`, else None."""
    if not isinstance(value, str):
        return None
    key = _requested_platform(value.strip())
    if key is None:
        return None
    os_name, arch, variant = key
    if variant and variant != _DEFAULT_VARIANT.get(arch, ""):
        return f"{os_name}/{arch}/{variant}"
    return f"{os_name}/{arch}"


def _norm_platform(platform: str | None) -> str:
    """Normalize an optional Compose platform, defaulting to the central platform."""
    return _canonical_platform(platform) or CENTRAL_REGISTRY_PLATFORM


class _HostConfinedTaskPath:
    """Host-owned, link-free `TaskPath` view over *root* for `executed_build_roles`."""

    def __init__(self, root: Path, current: Path | None = None) -> None:
        """Bind confinement *root* and optional child path *current*."""
        self._root = root
        self._path = root if current is None else current

    def __truediv__(self, other: str) -> _HostConfinedTaskPath:
        """Return a confined child view under the same root."""
        return _HostConfinedTaskPath(self._root, self._path / other)

    def is_dir(self) -> bool:
        """True iff every component from root to self is a host-owned directory."""
        try:
            parts = self._path.relative_to(self._root).parts
        except ValueError:
            return False
        if any(not part or part in {".", ".."} or "\x00" in part for part in parts):
            return False
        euid = os.geteuid()
        try:
            cur_fd = _open_dir_nofollow(
                os.fspath(self._root), path=self._path, label=f"root {self._root}"
            )
        except OSError:
            return False
        try:
            if os.fstat(cur_fd).st_uid != euid:
                return False
            for part in parts:
                nxt_fd = _open_dir_nofollow(
                    part, path=self._path, label=part, dir_fd=cur_fd
                )
                os.close(cur_fd)
                cur_fd = nxt_fd
                if os.fstat(cur_fd).st_uid != euid:
                    return False
            return True
        except OSError:
            return False
        finally:
            os.close(cur_fd)

    def is_file(self) -> bool:
        """True iff self is a host-owned, link-free regular file under root."""
        fd = _open_host_owned_confined_fd(self._path, root=self._root)
        if fd is None:
            return False
        os.close(fd)
        return True


def _task_direct_ar_targets(
    task_root: Path,
    *,
    phase: BatchPhase | None = None,
    verifier_disabled: bool = False,
    env: Mapping[str, str] | None = None,
    service_env: Mapping[str, str] | None = None,
    volumes_only: bool = False,
) -> set[tuple[str, str | None]]:
    """Direct full-digest AR `(ref, compose_platform)` pairs active for *phase*;
    when *volumes_only* is True, collect only Compose `type: image` mounts."""
    from ge_core.harbor.image_sources import (
        EXECUTED_COMPOSE_FILE,
        executed_build_roles,
        parse_compose,
        step_verifier_roles,
    )

    found: set[tuple[str, str | None]] = set()
    try:
        resolved_root = resolve_chosen_root(task_root)
    except OSError:
        return found
    task_toml_text = _read_host_owned_evidence_text(
        resolved_root / "task.toml", root=resolved_root
    )
    raw: dict[str, Any] | None = None
    if task_toml_text is not None:
        with suppress(tomllib.TOMLDecodeError):
            parsed = tomllib.loads(task_toml_text)
            if isinstance(parsed, dict):
                raw = parsed
    include_environment, include_verifier = _active_direct_ar_roles(
        raw, phase=phase, verifier_disabled=verifier_disabled
    )
    # Harbor executes only `docker-compose.yaml` for roles in `executed_build_roles`.
    compose_paths: list[Path] = []
    if raw is not None:
        confined = cast(TaskPath, _HostConfinedTaskPath(resolved_root))
        executed_roles = executed_build_roles(confined, raw)
        seen_roles: set[str] = set()
        for role, config in executed_roles:
            seen_roles.add(role)
            if role == "environment" and not include_environment:
                continue
            if role != "environment" and not include_verifier:
                continue
            if not volumes_only:
                ref = config.get("docker_image")
                if (
                    isinstance(ref, str)
                    and _is_pinned_ref(ref)
                    and registry_region_for(ref) is not None
                ):
                    found.add((ref, None))
            compose_paths.append(resolved_root / role / EXECUTED_COMPOSE_FILE)
        if include_verifier and not volumes_only:
            # Separate step verifiers with an explicit docker_image need no folder.
            for role, config in step_verifier_roles(raw):
                if role in seen_roles:
                    continue
                ref = config.get("docker_image")
                if (
                    isinstance(ref, str)
                    and _is_pinned_ref(ref)
                    and registry_region_for(ref) is not None
                ):
                    found.add((ref, None))
    elif include_environment:
        compose_paths.append(resolved_root / "environment" / EXECUTED_COMPOSE_FILE)
    seen_paths: set[Path] = set()
    child_env = dict(env or {})
    overlay_env = {
        k: ("1" if _credential_bearing(v) else v)
        for k, v in (service_env or {}).items()
        if isinstance(k, str) and k and isinstance(v, str)
    }
    default_env = {**child_env, **overlay_env}
    env_compose_path = resolved_root / "environment" / EXECUTED_COMPOSE_FILE
    task_env: dict[str, str] | None = None
    if raw is not None:
        env_table = raw.get("environment")
        declared_env = env_table.get("env") if isinstance(env_table, Mapping) else None
        if isinstance(declared_env, Mapping) and declared_env:
            task_env = {}
            for k, v in declared_env.items():
                if not isinstance(k, str) or not k or not isinstance(v, str):
                    continue
                resolved_val = _resolve_compose_image_interpolation(v, child_env)
                task_env[k] = "1" if _credential_bearing(resolved_val) else resolved_val
            # Match GuardedDockerEnvironment._compose_process_env: Harbor's process wins
            # over the task's own values, and service_env wins last.
            task_env.update(default_env)
    for compose_path in compose_paths:
        if compose_path in seen_paths:
            continue
        seen_paths.add(compose_path)
        compose_text = _read_host_owned_evidence_text(compose_path, root=resolved_root)
        if compose_text is None:
            continue
        path_env = (
            task_env
            if task_env is not None and compose_path == env_compose_path
            else default_env
        )
        with suppress(OSError, UnicodeDecodeError):
            doc = parse_compose(compose_text)
            services = doc.get("services")
            if not isinstance(services, Mapping):
                continue
            for cfg in services.values():
                if not isinstance(cfg, Mapping) or cfg.get("profiles"):
                    continue
                raw_platform = cfg.get("platform")
                service_platform = (
                    _canonical_platform(
                        _resolve_compose_image_interpolation(raw_platform, path_env)
                    )
                    if isinstance(raw_platform, str)
                    else None
                )
                raw_policy = cfg.get("pull_policy")
                pull_policy = (
                    _resolve_compose_image_interpolation(raw_policy, path_env)
                    .strip()
                    .lower()
                    if isinstance(raw_policy, str)
                    else ""
                )
                raw_refs: list[tuple[str, str | None]] = []
                compose_ref: object = cfg.get("image")
                if (
                    not volumes_only
                    and isinstance(compose_ref, str)
                    and "build" not in cfg
                    and pull_policy not in {"never", "build"}
                ):
                    raw_refs.append((compose_ref, service_platform))
                volumes = cfg.get("volumes")
                if isinstance(volumes, list):
                    for vol in volumes:
                        if (
                            isinstance(vol, Mapping)
                            and vol.get("type") == "image"
                            and isinstance(vol.get("source"), str)
                        ):
                            raw_refs.append((vol["source"], None))
                for raw_ref, target_plat in raw_refs:
                    resolved_ref = _resolve_compose_image_interpolation(
                        raw_ref, path_env
                    ).strip()
                    if (
                        _is_pinned_ref(resolved_ref)
                        and registry_region_for(resolved_ref) is not None
                    ):
                        found.add((resolved_ref, target_plat))
    return found


def _task_direct_ar_refs(
    task_root: Path,
    *,
    phase: BatchPhase | None = None,
    verifier_disabled: bool = False,
    env: Mapping[str, str] | None = None,
    service_env: Mapping[str, str] | None = None,
) -> set[str]:
    """Direct digest-pinned AR image refs active for *phase* in *task_root*."""
    return {
        ref
        for ref, _ in _task_direct_ar_targets(
            task_root,
            phase=phase,
            verifier_disabled=verifier_disabled,
            env=env,
            service_env=service_env,
        )
    }


def _compose_interpolation_layers(
    manifest: PhaseManifest,
    secret: SecretPayload | None,
    *,
    spec: JobSpec | None = None,
    container_cpus: int | None = None,
    container_memory_mib: int | None = None,
    base_env: Mapping[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Sanitized `(child_env, service_env)` from `local_runner`, never ambient
    `os.environ` or raw secret values."""
    resolved_spec = (
        spec
        if spec is not None
        else _build_spec(manifest, manifest.harbor_job_config, secret)
    )
    return compose_interpolation_layers(
        resolved_spec,
        assume_egress_kernel_support=True,
        container_cpus=container_cpus,
        container_memory_mib=container_memory_mib,
        base_env=base_env,
    )


def _compose_interpolation_env(
    manifest: PhaseManifest,
    secret: SecretPayload | None,
    *,
    spec: JobSpec | None = None,
    container_cpus: int | None = None,
    container_memory_mib: int | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Sanitized Compose variables from `local_runner.compose_interpolation_layers`,
    never ambient `os.environ` or raw secret values."""
    child, service = _compose_interpolation_layers(
        manifest,
        secret,
        spec=spec,
        container_cpus=container_cpus,
        container_memory_mib=container_memory_mib,
        base_env=base_env,
    )
    return {**child, **service}


def _open_host_owned_confined_fd(path: Path, *, root: Path) -> int | None:
    """Open *path* under *root* without following links, verifying host UID on
    every traversed directory and the regular file itself."""
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return None
    if not parts or any(
        not part or part in {".", ".."} or "\x00" in part for part in parts
    ):
        return None
    euid = os.geteuid()
    try:
        cur_fd = _open_dir_nofollow(os.fspath(root), path=path, label=f"root {root}")
    except OSError:
        return None
    try:
        if os.fstat(cur_fd).st_uid != euid:
            return None
        for index, part in enumerate(parts[:-1]):
            traversed = root.joinpath(*parts[: index + 1])
            nxt_fd = _open_dir_nofollow(
                part, path=path, label=f"parent {traversed}", dir_fd=cur_fd
            )
            os.close(cur_fd)
            cur_fd = nxt_fd
            if os.fstat(cur_fd).st_uid != euid:
                return None
        fd = os.open(
            parts[-1],
            os.O_RDONLY | _O_NONBLOCK | _O_NOFOLLOW | _O_CLOEXEC,
            dir_fd=cur_fd,
        )
    except OSError:
        return None
    finally:
        os.close(cur_fd)
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != euid
            or st.st_size > MAX_INGEST_JSON_BYTES
        ):
            os.close(fd)
            return None
        os.set_blocking(fd, True)
    except OSError:
        os.close(fd)
        return None
    return fd


def _read_host_owned_evidence_text(path: Path, *, root: Path) -> str | None:
    """Read *path* under *root* iff every traversed dir and regular file is
    host-owned, link-free, and within `MAX_INGEST_JSON_BYTES`."""
    try:
        resolved_root = resolve_chosen_root(root)
        try:
            target = resolved_root / path.relative_to(root)
        except ValueError:
            target = path
    except OSError:
        return None
    fd = _open_host_owned_confined_fd(target, root=resolved_root)
    if fd is None:
        return None
    try:
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_INGEST_JSON_BYTES:
                return None
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        os.close(fd)


def _is_host_owned_dir(path: Path) -> bool:
    """Whether *path* is a real (non-symlink) directory owned by this uid."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid()


def _host_owned_trial_files(
    job_dir: Path, filename_glob: str, *, job_id: UUID | None = None
) -> tuple[Path, list[Path]]:
    """Return `(root, paths)` for host-owned trial-root files only, never
    recursing into container-mounted subdirectories such as `agent/`."""
    try:
        resolved_job = resolve_chosen_root(job_dir)
    except OSError:
        return job_dir, []
    if job_id is not None:
        output_dir = resolved_job / LOCAL_JOBS_SUBDIR / str(job_id)
        if not _is_host_owned_dir(output_dir):
            return resolved_job, []
        found: list[Path] = []
        with suppress(OSError):
            for trial_dir in sorted(output_dir.iterdir()):
                if not _is_host_owned_dir(trial_dir):
                    continue
                for candidate in sorted(trial_dir.glob(filename_glob)):
                    if candidate.parent == trial_dir and not candidate.is_symlink():
                        found.append(candidate)
        return resolved_job, found
    jobs_root = resolved_job / LOCAL_JOBS_SUBDIR
    if _is_host_owned_dir(jobs_root):
        found = []
        with suppress(OSError):
            for run_dir in sorted(jobs_root.iterdir()):
                if not _is_host_owned_dir(run_dir):
                    continue
                for trial_dir in sorted(run_dir.iterdir()):
                    if not _is_host_owned_dir(trial_dir):
                        continue
                    for candidate in sorted(trial_dir.glob(filename_glob)):
                        if candidate.parent == trial_dir and not candidate.is_symlink():
                            found.append(candidate)
        return resolved_job, found
    if not _is_host_owned_dir(resolved_job):
        return resolved_job, []
    found = []
    with suppress(OSError):
        for candidate in sorted(resolved_job.glob(filename_glob)):
            if candidate.parent == resolved_job and not candidate.is_symlink():
                found.append(candidate)
        for trial_dir in sorted(resolved_job.iterdir()):
            if not _is_host_owned_dir(trial_dir):
                continue
            for candidate in sorted(trial_dir.glob(filename_glob)):
                if candidate.parent == trial_dir and not candidate.is_symlink():
                    found.append(candidate)
    return resolved_job, found


@dataclass(frozen=True)
class SourceBuildStoreEvidence:
    """Reconciled BuildKit pull evidence for one builder store in one phase;
    `pulls` is None when no confirmed layer or confirmed cache hit exists."""

    builder: str
    pulls: tuple[PullEvidence, ...] | None
    withheld: frozenset[str] = frozenset()
    incomplete: bool = False


@dataclass
class _BuilderStoreState:
    """Chronological per-builder layer history across `image-build-*.jsonl` rows."""

    proven: dict[str, tuple[str, str]] = field(default_factory=dict)
    prior_sources: dict[str, set[tuple[str, str | None, str | None]]] = field(
        default_factory=dict
    )
    withheld: set[str] = field(default_factory=set)
    cached: set[tuple[str, str]] = field(default_factory=set)
    other_incomplete: bool = False
    history_compromised: bool = False


def _is_valid_observations(observations: object) -> TypeGuard[list[str]]:
    """Whether *observations* is a list of observation kind strings."""
    return isinstance(observations, list) and all(
        isinstance(item, str) for item in observations
    )


def _is_reuse_only_row(row: Mapping[str, Any]) -> bool:
    """Whether *row* is a non-confirmed reuse observation with no `ingest`."""
    observations = row.get("observations")
    return (
        _is_valid_observations(observations)
        and "ingest" not in observations
        and row.get("delivery") != "confirmed"
    )


def _has_ingest_before_commit(observations: object) -> bool:
    """Whether *observations* records active `ingest` strictly before `commit`."""
    if not _is_valid_observations(observations):
        return False
    first_ingest = next(
        (idx for idx, item in enumerate(observations) if item == "ingest"), None
    )
    if first_ingest is None:
        return False
    return any(item == "commit" for item in observations[first_ingest + 1 :])


# Review note (PR 4230): STA-986 (Part 5A) ships these pure discovery and host-owned
# reconciliation helpers; STA-988 (Part 5B) wires them into run_phase accounting
# (`okf/architectures/two-vm-gcp-batch.md`).
def _source_build_pull_plan(
    job_dir: Path,
    approved_refs: Collection[str],
    *,
    job_id: UUID | None = None,
) -> list[SourceBuildStoreEvidence]:
    """Reconcile host-owned `image-build-*.jsonl` `pull_candidates` per builder
    store into STA-984 `PullEvidence`, withholding ambiguous or unproved layers."""
    all_approved = {
        ref for ref in approved_refs if isinstance(ref, str) and _is_pinned_ref(ref)
    }
    if not any(registry_region_for(ref) is not None for ref in all_approved):
        return []
    evidence_root, log_paths = _host_owned_trial_files(
        job_dir, "image-build-*.jsonl", job_id=job_id
    )
    stores: dict[str, _BuilderStoreState] = {}
    for log_path in log_paths:
        text = _read_host_owned_evidence_text(log_path, root=evidence_root)
        unknown_builder = f"unknown:{log_path.name}"
        file_corrupt_seen = text is None
        active_builders: dict[str, str] = {}
        file_builders: set[str] = set()
        for raw_line in (text or "").splitlines():
            if not raw_line.strip():
                continue
            try:
                event = json.loads(raw_line)
            except json.JSONDecodeError:
                file_corrupt_seen = True
                for name in file_builders:
                    stores[name].other_incomplete = True
                continue
            if not isinstance(event, dict):
                file_corrupt_seen = True
                for name in file_builders:
                    stores[name].other_incomplete = True
                continue
            status = event.get("status")
            raw_recipe = event.get("recipe")
            recipe = raw_recipe if isinstance(raw_recipe, str) else None
            if status == "building" and recipe:
                image = event.get("image")
                if isinstance(image, str) and ":" in image:
                    active_builders[recipe] = image.partition(":")[0]
            elif status in {"built", "failed"} and recipe:
                active_builders.pop(recipe, None)
            cmd = event.get("command")
            is_build = isinstance(cmd, list) and cmd[:2] == ["buildx", "build"]
            if "pull_candidates" not in event and not is_build:
                continue
            raw_builder = event.get("builder")
            builder = (
                raw_builder.strip()
                if isinstance(raw_builder, str) and raw_builder.strip()
                else None
            )
            expected = active_builders.get(recipe) if recipe else None
            builder_conflict = builder is None or (
                expected is not None and builder != expected
            )
            store_key = builder or expected or unknown_builder
            state = stores.setdefault(store_key, _BuilderStoreState())
            file_builders.add(store_key)
            if file_corrupt_seen:
                state.history_compromised = True
                state.other_incomplete = True
            if builder_conflict:
                state.other_incomplete = True
            raw_candidates = event.get("pull_candidates")
            if not isinstance(raw_candidates, list) or not raw_candidates:
                state.other_incomplete = True
                continue
            by_digest: dict[str, list[dict[str, Any]]] = {}
            for row in raw_candidates:
                if not isinstance(row, dict):
                    state.other_incomplete = True
                    continue
                row_builder = row.get("builder")
                row_bad_builder = row_builder is not None and row_builder != builder
                if row_bad_builder:
                    state.other_incomplete = True
                if row.get("delivery") == "cached" and row.get("digest") is None:
                    ref = row.get("reference")
                    plat = _canonical_platform(row.get("platform"))
                    if (
                        not builder_conflict
                        and not row_bad_builder
                        and not state.history_compromised
                        and row.get("source") == "remote"
                        and isinstance(ref, str)
                        and ref in all_approved
                        and registry_region_for(ref) is not None
                        and plat is not None
                    ):
                        state.cached.add((ref, plat))
                    else:
                        state.other_incomplete = True
                    continue
                raw_digest = row.get("digest")
                if not isinstance(raw_digest, str) or not _FULL_DIGEST.fullmatch(
                    raw_digest
                ):
                    state.other_incomplete = True
                    continue
                by_digest.setdefault(raw_digest, []).append(row)
            for digest, rows in by_digest.items():
                if digest in state.proven:
                    if all(_is_reuse_only_row(row) for row in rows):
                        continue
                    proven_source: tuple[str, str | None, str | None] = (
                        "remote",
                        *state.proven[digest],
                    )
                    conflict = builder_conflict or state.history_compromised
                    prior = state.prior_sources.setdefault(digest, {proven_source})
                    for row in rows:
                        raw_source = row.get("source")
                        source = (
                            raw_source if isinstance(raw_source, str) else "unknown"
                        )
                        raw_ref = row.get("reference")
                        ref = raw_ref if isinstance(raw_ref, str) else None
                        plat = _canonical_platform(row.get("platform"))
                        row_builder = row.get("builder")
                        row_bad_builder = (
                            row_builder is not None and row_builder != builder
                        )
                        candidate_source = (source, ref, plat)
                        prior.add(candidate_source)
                        if (
                            row_bad_builder
                            or not _is_valid_observations(row.get("observations"))
                            or candidate_source != proven_source
                        ):
                            conflict = True
                    if conflict:
                        prior.add(("unknown", None, None))
                        state.proven.pop(digest, None)
                        state.withheld.add(digest)
                    continue
                cmd_sources: set[tuple[str, str | None, str | None]] = set()
                confirmed_targets: set[tuple[str, str]] = set()
                for row in rows:
                    raw_source = row.get("source")
                    source = raw_source if isinstance(raw_source, str) else "unknown"
                    raw_ref = row.get("reference")
                    ref = raw_ref if isinstance(raw_ref, str) else None
                    plat = _canonical_platform(row.get("platform"))
                    row_builder = row.get("builder")
                    row_bad_builder = row_builder is not None and row_builder != builder
                    cmd_sources.add((source, ref, plat))
                    if (
                        not builder_conflict
                        and not row_bad_builder
                        and not state.history_compromised
                        and row.get("delivery") == "confirmed"
                        and source == "remote"
                        and ref is not None
                        and ref in all_approved
                        and plat is not None
                        and _has_ingest_before_commit(row.get("observations"))
                    ):
                        confirmed_targets.add((ref, plat))
                prior = state.prior_sources.setdefault(digest, set())
                all_sources = prior | cmd_sources
                state.prior_sources[digest] = all_sources
                sole = next(iter(all_sources)) if len(all_sources) == 1 else None
                if (
                    not builder_conflict
                    and not state.history_compromised
                    and sole is not None
                    and sole[0] == "remote"
                    and sole[1] is not None
                    and sole[1] in all_approved
                    and sole[2] is not None
                    and (sole[1], sole[2]) in confirmed_targets
                ):
                    state.proven[digest] = (sole[1], sole[2])
                    state.withheld.discard(digest)
                else:
                    state.withheld.add(digest)
        if file_corrupt_seen and not file_builders:
            state = stores.setdefault(unknown_builder, _BuilderStoreState())
            state.other_incomplete = True
    out: list[SourceBuildStoreEvidence] = []
    for builder, state in stores.items():
        incomplete = state.other_incomplete or bool(state.withheld)
        layers_by_target: dict[tuple[str, str], set[str]] = {}
        for digest, target in state.proven.items():
            layers_by_target.setdefault(target, set()).add(digest)
        has_confirmed_ar = any(
            registry_region_for(ref) is not None for ref, _ in layers_by_target
        )
        if not incomplete:
            for target in state.cached:
                layers_by_target.setdefault(target, set())
        if has_confirmed_ar or (not incomplete and state.cached):
            pulls: tuple[PullEvidence, ...] | None = tuple(
                PullEvidence(
                    reference=ref,
                    platform=plat,
                    manifest_digest=None,
                    layers=frozenset(layers_by_target[(ref, plat)]),
                )
                for ref, plat in sorted(layers_by_target)
            )
        else:
            pulls = None
        out.append(
            SourceBuildStoreEvidence(
                builder=builder,
                pulls=pulls,
                withheld=frozenset(state.withheld),
                incomplete=incomplete,
            )
        )
    return out


def _lock_ar_refs(job_dir: Path, *, job_id: UUID | None = None) -> set[str]:
    """Artifact Registry refs in host-owned `lock.json` files (discovery only,
    never proof of a registry transfer)."""
    found: set[str] = set()
    evidence_root, lock_paths = _host_owned_trial_files(
        job_dir, "lock.json", job_id=job_id
    )
    for lock_path in lock_paths:
        text = _read_host_owned_evidence_text(lock_path, root=evidence_root)
        if text is None:
            continue
        with suppress(json.JSONDecodeError):
            lock = json.loads(text)
            env = lock.get("environment") if isinstance(lock, dict) else None
            if not isinstance(env, dict):
                continue
            for key in ("docker_image", "image", "prebuilt_image"):
                value = env.get(key)
                if isinstance(value, str) and registry_region_for(value) is not None:
                    found.add(value)
    return found


def image_digests(
    job_dir: Path, staged: Iterable[str] = (), *, job_id: UUID | None = None
) -> dict[str, str]:
    """`docker image inspect` ids for staged images and host-owned lock files."""
    references = {
        ref: staged[ref] if isinstance(staged, Mapping) and "@" in ref else ref
        for ref in staged
    }
    evidence_root, lock_paths = _host_owned_trial_files(
        job_dir, "lock.json", job_id=job_id
    )
    for lock_path in lock_paths:
        text = _read_host_owned_evidence_text(lock_path, root=evidence_root)
        if text is None:
            continue
        try:
            lock = json.loads(text)
        except json.JSONDecodeError:
            continue
        env = lock.get("environment") if isinstance(lock, dict) else None
        if isinstance(env, dict):
            for key in ("docker_image", "image", "prebuilt_image"):
                value = env.get(key)
                if isinstance(value, str) and value:
                    references.setdefault(value, value)
    digests: dict[str, str] = {}
    for reference, inspect_ref in sorted(references.items()):
        try:
            out = subprocess.run(
                ["docker", "image", "inspect", "--format", "{{.Id}}", inspect_ref],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if out.returncode == 0 and out.stdout.strip():
            digests[reference] = out.stdout.strip()
    return digests


class ImageDigestCollector(Protocol):
    """Collector for staged and host-owned trial lock image IDs."""

    def __call__(
        self, job_dir: Path, staged: Iterable[str], /, *, job_id: UUID | None = None
    ) -> dict[str, str]: ...


@dataclass(frozen=True)
class HostedTeamImage:
    """One daemon ID for the hub and roster, with separate verifier inputs."""

    image_id: str
    verifier_images: dict[str, str]


@asynccontextmanager
async def hosted_team_image(
    manifest: PhaseManifest,
    task_cas: ObjectStorage,
    work: Path,
    *,
    timeout: float | None = None,
    source_build_gcp_registry_host: str | None = None,
    channel: SourceTokenChannel | None = None,
) -> AsyncIterator[HostedTeamImage]:
    """Prepare one attempt's image without starting the hosted operator or a trial."""
    from ge_core.harbor.image_build import TaskImageBuilder, make_task_image_builder
    from ge_core.harbor.source_approval import (
        approved_team_images,
        team_verifier_images,
    )

    team = manifest.team_execution
    if (
        team is None and manifest.team_regrade is None
    ) or manifest.source_build_protocol != 3:
        raise PhaseSetupError(
            "hosted team image requires a descriptor and source-build protocol 3"
        )
    (digest,) = manifest.task_archive_digests
    root = await materialise_bundle(task_cas, digest, work / "bundles")
    if team is None:
        yield HostedTeamImage(
            "", await asyncio.to_thread(team_verifier_images, root, manifest.images)
        )
        return
    approved = await asyncio.to_thread(
        approved_team_images, root, digest, team, manifest.images
    )
    if timeout is None:
        timeout = declared_task((root / "task.toml").read_bytes()).build_sec
    job = str(manifest.job_id)
    host = channel.host if channel else source_build_gcp_registry_host
    builder = await make_task_image_builder(
        TaskImageBuilder,
        approved,
        "environment",
        work / "runner" / job / "image-build-environment.jsonl",
        state=work / "runner" / ".image-builds" / job,
        registry_hosts=(host,) if host else (),
        gcp_registry_host=None if channel else source_build_gcp_registry_host,
        registry_token_path=str(channel.path) if channel and channel.path else None,
    )
    completed = False
    try:
        await builder.build(timeout)
        yield HostedTeamImage(
            builder.local_image_id("environment/main"), approved.verifier_images
        )
        completed = True
    finally:
        try:
            await joined(asyncio.create_task(builder.close()))
        except Exception:
            if completed:
                raise
            logger.exception("hosted team image cleanup failed during error handling")


async def _operator_step[T](
    operation: Coroutine[Any, Any, T],
    stop: asyncio.Event | None,
    channel: SourceTokenChannel | None = None,
) -> T:
    """Interrupt setup on Stop or failed token renewal and drain it before teardown."""
    events = [stop] if stop is not None else []
    if channel is not None:
        events.append(channel.failure)
    if not events:
        return await operation
    work = asyncio.create_task(operation)
    waits = [asyncio.create_task(event.wait()) for event in events]
    try:
        if not any(event.is_set() for event in events):
            await asyncio.wait([work, *waits], return_when=asyncio.FIRST_COMPLETED)
        if any(event.is_set() for event in events):
            raise PhaseSetupError("operator stopped before submission")
        return work.result()
    finally:
        for task in (work, *waits):
            task.cancel()
        await joined(asyncio.gather(work, *waits, return_exceptions=True))


@asynccontextmanager
async def _operator_submission(
    runner: LocalHarborRunner, spec: JobSpec, exited: asyncio.Event
) -> AsyncIterator[RunHandle]:
    """Join the submit thread and its owned supervisor even on outer cancellation."""
    submit = asyncio.create_task(runner.submit(spec))

    async def finish(cancel: bool) -> None:
        """A cancelled waiter cannot prevent the submission thread from launching."""
        try:
            try:
                handle = await submit
            except (Exception, asyncio.CancelledError):
                return
            if cancel and not exited.is_set():
                await runner.cancel(handle)
            await exited.wait()
        finally:
            runner.on_supervisor_exit = None

    completed = False
    try:
        yield await asyncio.shield(submit)
        completed = True
    finally:
        await joined(asyncio.create_task(finish(not completed)))


#: One store's `PullEvidence` in, `RegistryImageResolver.observed_layer_bytes` out.
ObserveRegistry = Callable[
    [Collection[PullEvidence] | None], Awaitable[ObservedLayerBytes | None]
]


def _cas_read_bytes(stores: Iterable[ObjectStorage]) -> int | None:
    """CAS payload bytes the phase's distinct adapters read, or None when one keeps
    no `bytes_read` count."""
    distinct = {id(store): store for store in stores}.values()
    counts = [getattr(store, "bytes_read", None) for store in distinct]
    if any(not isinstance(count, int) for count in counts):
        return None
    return sum(cast(list[int], counts))


async def _registry_pull_bytes(
    observe: ObserveRegistry,
    docker_pulls: list[PullEvidence | None] | None,
    builders: Iterable[SourceBuildStoreEvidence],
    *,
    unobserved: bool,
) -> dict[str, int] | None:
    """AR layer bytes per region over the phase's Docker and BuildKit stores, one call
    per store; None when any pull, layer or store is unknown (STA-988 ruling (a))."""
    unknown = unobserved or docker_pulls is None
    stores: list[Collection[PullEvidence]] = []
    if docker_pulls is not None:
        stores.append([pull for pull in docker_pulls if pull is not None])
        unknown |= None in docker_pulls
    for builder in builders:
        unknown |= builder.incomplete or builder.pulls is None
        if builder.pulls is not None:
            stores.append(builder.pulls)
    by_region: dict[str, int] = {}
    for evidence in stores:
        observed = await observe(evidence)
        unknown |= observed is None or bool(observed.withheld)
        for region, size in observed.by_region.items() if observed else ():
            by_region[region] = by_region.get(region, 0) + size
    return None if unknown else by_region


async def run_phase(
    *,
    job_id: UUID,
    phase: BatchPhase,
    named: NamedObjectStore,
    task_cas_for: Callable[[CasLocation], ObjectStorage],
    work: Path,
    secret: SecretPayload | None,
    harbor_bin: str = "harbor",
    poll_seconds: float = 5.0,
    live_poll_seconds: float = 1.0,
    stop: asyncio.Event | None = None,
    runner_image: str | None = None,
    operator: TeamOperatorBinding | None = None,
    source_build_gcp_registry_host: str | None = None,
    source_build_token_source: Callable[[], Awaitable[PullToken]] | None = None,
    collect_image_digests: ImageDigestCollector = image_digests,
    stage: Callable[[dict[str, str]], list[PullEvidence | None] | None] = stage_images,
    observe_registry: ObserveRegistry | None = None,
    net_dev: Callable[[], Mapping[str, tuple[int, int]] | None] = read_net_dev,
    before_submit: Callable[[], Awaitable[None]] | None = None,
    on_started: Callable[[RunHandle], Awaitable[None]] | None = None,
    usage: UsageSampler | None = None,
    limits: ContainerLimits | None = None,
) -> PhaseDone:
    """Run one Harbor phase with pinned image aliases and publish its evidence."""
    started_at = datetime.now(UTC)
    net_start = net_dev()
    raw = await named.read(manifest_object(job_id, phase))
    manifest = PhaseManifest.model_validate_json(raw)
    if manifest.job_id != job_id or manifest.phase is not phase:
        raise PhaseSetupError("manifest does not describe this job and phase")
    if secret and secret.approval:
        try:
            operator = secret.approval.bind(manifest)
        except ValueError:
            raise PhaseSetupError("invalid hosted operator approval") from None
    # A launcher builds its own images and trial, so nothing is approved or staged here.
    start_args = start_sh_args(manifest.harbor_job_config)
    if start_args is not None and (
        phase is not BatchPhase.AGENT
        or runner_image is None
        or len(manifest.task_archive_digests) != 1
    ):
        raise PhaseSetupError("start.sh runs one task, once, in the runner's image")
    mounted = operator is not None or start_args is not None
    work = Path(work).resolve() if mounted else Path(work)
    bundle_root = work / "bundles"
    source_root = work / "source"

    def phase_spec() -> JobSpec:
        """Resolve paths without storage access so grants can be checked first."""
        config = resolve_job_config(
            manifest, bundle_root=bundle_root, source_root=source_root
        )
        return _build_spec(manifest, config, secret)

    spec = None
    team = manifest.team_execution or manifest.team_regrade
    if (
        operator is not None
        or team is not None
        or (secret and secret.team_roles and secret.team_roles.roster is None)
    ):
        if (
            operator is None
            or team is None
            or (manifest.team_regrade is not None and not (secret and secret.approval))
            or operator.runner_image != runner_image
            or not matches_operator(manifest, operator)
        ):
            raise PhaseSetupError("hosted team execution is not enabled for this phase")
        spec = phase_spec()
    validate_digest_aliases(manifest.images)

    task_cas = task_cas_for(manifest.task_cas)
    if manifest.tree_cas is None:
        raise PhaseSetupError("manifest names no shared CAS for its trees")
    tree_cas = task_cas_for(manifest.tree_cas)
    build_state = work / "runner" / ".image-builds" / str(job_id)
    if operator is not None:
        await joined(asyncio.create_task(recover_operator(work, job_id)))
        await joined(asyncio.create_task(cleanup_image_builds(build_state)))
    from ge_core.gcp_batch.egress import sidecar_local_name
    from ge_core.harbor.image_sources import ImageSourceError, inspect_image_sources
    from ge_core.harbor.source_approval import (
        approved_mirrors,
        approved_source_images,
        image_digest,
    )

    approvals = []
    shared_tasks = False
    source_registry_hosts: list[str] = []
    dependency_hosts: set[str] = set()
    task_roots: list[Path] = []
    approved_refs: set[str] = set()
    for digest in manifest.task_archive_digests:
        task_root = await materialise_bundle(task_cas, digest, bundle_root)
        if start_args is not None:
            continue
        task_roots.append(task_root)
        sources = await asyncio.to_thread(inspect_image_sources, task_root)
        if sources is not None:
            if manifest.source_build_protocol != 3:
                raise PhaseSetupError("source task requires source-build protocol 3")
            images = approved_mirrors(
                await asyncio.to_thread(approved_source_images, task_root, sources),
                manifest.images,
            )
            approvals.append({"task_archive_digest": digest, "images": images})
            approved_refs.update(images.values())
            dependency_hosts.update(ref.split("/", 1)[0] for ref in images.values())
        else:
            shared_tasks = True
    if operator is not None and not approvals:
        raise PhaseSetupError("hosted team execution requires source approvals")
    staged_images = manifest.images if start_args is None else {}
    if approvals:
        if shared_tasks:
            raise PhaseSetupError(
                "source and shared-image tasks require separate phase manifests"
            )
        sidecar = manifest.images.get(sidecar_local_name(), "")
        try:
            image_digest(sidecar)
        except ImageSourceError as exc:
            raise PhaseSetupError(
                "source builds require a pinned trusted egress sidecar in the manifest"
            ) from exc
        staged_images = {sidecar_local_name(): sidecar}
        # GCP may host its public bootstrap outside the configured private registry.
        source_registry_hosts = [
            source_build_gcp_registry_host or sidecar.split("/", 1)[0]
        ]
    for digest in manifest.skill_overlay_digests:
        await materialise_bundle(task_cas, digest, bundle_root)
    if phase is BatchPhase.GRADER:
        if manifest.source_output_digest is None:
            raise PhaseSetupError("grader manifest names no source output digest")
        await tree_cas.materialise_dir(manifest.source_output_digest, source_root)
        source_job = (
            source_root / LOCAL_JOBS_SUBDIR / str(manifest.source_job_id or job_id)
        )
        if not (source_job / "result.json").is_file():
            raise PhaseSetupError(f"agent output has no job result at {source_job}")
        if (trial_name := _source_trial(manifest)) is not None:
            # Harbor regrades every trial its source holds, so it sees only this one.
            trial = source_job / trial_name
            if not trial.is_dir():
                raise PhaseSetupError(f"agent output has no trial {trial_name}")
            (source_root / ONE_TRIAL_SUBDIR).mkdir()
            (source_root / ONE_TRIAL_SUBDIR / trial_name).symlink_to(
                trial, target_is_directory=True
            )

    if spec is None:
        spec = phase_spec()
    digest_aliases = {
        local: remote
        for local, remote in staged_images.items()
        if "@" in local and local != remote
    }
    if digest_aliases:
        spec.environment_kwargs["images"] = digest_aliases
    # Task source dependencies are fetched only inside the isolated builder; a hosted
    # team's verifier images are staged below, once its task image is built.
    if operator is None:
        staged_pulls = await asyncio.to_thread(stage, staged_images)
    else:
        staged_pulls = await _operator_step(shielded_thread(stage, staged_images), stop)
        await _operator_step(pull_operator(operator), stop)
    disk_used = {"staged": _disk_gib(work)[0]}

    token_channel = (
        SourceTokenChannel(source_registry_hosts[0], source_build_token_source)
        if source_build_token_source is not None
        and dependency_hosts.intersection(source_registry_hosts)
        else None
    )
    cleanup_error: str | None = None
    observer_cancelled = False
    measured: PhaseUsage | None = None
    async with (
        token_channel if token_channel is not None else nullcontext() as channel,
        AsyncExitStack() as resources,
    ):
        launch: OperatorLaunch | StartShLaunch | None = None
        if start_args is not None:
            assert runner_image is not None
            chosen = manifest.harbor_job_config[START_SH_KEY]
            saved = secret.task_secrets if secret else {}
            launcher_env = dict(chosen.get("env") or {}) | {
                name: {"value": saved[name]}
                for name in sorted(launcher_gateway_env_names(chosen))
            }
            launch = await resources.enter_async_context(
                start_sh_container(
                    work,
                    job_id,
                    task_root,
                    runner_image,
                    literal_start_sh_args(chosen),
                    start_env_text(launcher_env, saved),
                    chosen.get("members"),
                    grades=not (spec.harbor_job_config.get("verifier") or {}).get(
                        "disable"
                    ),
                    judge_host=judge_address_host(launcher_env, saved),
                )
            )
        elif operator is not None:
            build = hosted_team_image(
                manifest,
                task_cas,
                work,
                source_build_gcp_registry_host=source_build_gcp_registry_host,
                channel=channel,
            )
            image = await _operator_step(
                resources.enter_async_context(build), stop, channel
            )
            # The operator builds the grader on this daemon, from these local names.
            await _operator_step(
                shielded_thread(stage, image.verifier_images), stop, channel
            )
            staged_images = staged_images | image.verifier_images
            container = operator_container(work, operator, spec, image)
            launch = await _operator_step(
                resources.enter_async_context(container), stop, channel
            )
        runner = LocalHarborRunner(
            work / "runner",
            operator=launch,
            harbor_bin=harbor_bin,
            environment="docker",
            n_concurrent_trials=manifest.n_concurrent_trials,
            # The VM is ours: no Docker Hub probe of a kernel we already know.
            assume_egress_kernel_support=True,
            source_image_builds=bool(approvals),
            source_build_images=manifest.images,
            source_build_registry_hosts=source_registry_hosts,
            source_build_gcp_registry_host=source_build_gcp_registry_host,
            source_build_registry_token_path=str(channel.path) if channel else None,
            container_cpus=limits.cpus if limits else None,
            container_memory_mib=limits.memory_mib if limits else None,
        )
        exited = asyncio.Event()
        loop = asyncio.get_running_loop()

        def supervisor_exited(ended_job: UUID) -> None:
            """Deliver the reaper thread's exit notice to this phase's event loop."""
            if ended_job == job_id:
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(exited.set)

        runner.on_supervisor_exit = supervisor_exited
        job_dir = runner.job_dir(job_id)
        initial_changes = _AsyncTreeChanges(
            [job_dir], predicate=partial(_runner_state_event, job_dir)
        )
        changes: _AsyncTreeChanges | None = initial_changes
        try:
            # Watching before Harbor starts, so no early out-of-memory kill goes unseen.
            if usage is not None:
                usage.start()
            if before_submit is not None:
                await before_submit()
            if operator is None:
                handle: RunHandle = await runner.submit(spec)
            else:
                if (stop and stop.is_set()) or (channel and channel.failed):
                    raise PhaseSetupError("operator stopped before submission")
                handle = await resources.enter_async_context(
                    _operator_submission(runner, spec, exited)
                )
        except BaseException:
            runner.on_supervisor_exit = None
            await initial_changes.close()
            if usage is not None:
                await usage.stop()
            raise
        # 414: the agent phase publishes live steps to the job's prefix as it
        # runs; the grader phase streams nothing new.
        live: VmLivePublication | None = None
        live_stop = asyncio.Event()
        live_task: asyncio.Task[None] | None = None
        if phase is BatchPhase.AGENT:
            jobs = runner.job_dir(job_id) / LOCAL_JOBS_SUBDIR
            # A start.sh run's `.env` can hold a login in another text than its own.
            shown = [
                t for login in spec.task_secrets.values() for t in login_texts(login)
            ]
            live = VmLivePublication(
                named,
                job_id=job_id,
                phase=phase.value,
                output_dir=jobs / str(job_id),
                harbor_log=runner.job_dir(job_id) / "harbor.log",
                scrub=Scrubber([*scrub_materials(spec), *shown]),
                poll_seconds=live_poll_seconds,
                find_output=partial(launched_folder, jobs, job_id)
                if start_args is not None
                else None,
            )
            live_task = asyncio.create_task(live.run(live_stop))
        # Wake sources can coalesce; run_phase owns cancellation, status, and rearming.
        # _phase_change waits without choosing one reason or owning the monitors.
        group: asyncio.Task[None] | None = None
        retry_wait: asyncio.Task[None] | None = None
        try:
            if on_started is not None:
                try:
                    await on_started(handle)
                except BaseException:
                    if operator is None:
                        await runner.cancel(handle)
                    raise
            cancelled = False
            exit_seen = False
            retry = 0.05
            while handle.status not in _TERMINAL:
                if channel is not None and channel.failed:
                    cleanup_error = "source registry authentication renewal failed"
                if not cancelled and (
                    (channel is not None and channel.failed)
                    or (stop is not None and stop.is_set())
                    or (changes is not None and changes.error is not None)
                ):
                    observer_cancelled = bool(
                        changes is not None
                        and changes.error is not None
                        and not (stop is not None and stop.is_set())
                        and not (channel is not None and channel.failed)
                    )
                    cancelled = True
                    handle = await runner.cancel(handle)
                    if handle.status in _TERMINAL:
                        break
                if changes is not None and changes.error is not None:
                    with suppress(Exception):
                        await changes.close()
                    changes = None
                    retry_wait = asyncio.create_task(asyncio.sleep(retry))
                    retry = min(retry * 2, 1.0)
                if retry_wait is not None and retry_wait.done():
                    retry_wait = None
                    try:
                        changes = _AsyncTreeChanges(
                            [job_dir], predicate=partial(_runner_state_event, job_dir)
                        )
                        changes.changed.set()
                        retry = 0.05
                    except (OSError, RuntimeError):
                        retry_wait = asyncio.create_task(asyncio.sleep(retry))
                        retry = min(retry * 2, 1.0)
                changed = changes is not None and changes.changed.is_set()
                if changes is not None:
                    changes.changed.clear()
                group_exited = group is not None and group.done()
                if exited.is_set() and not exit_seen:
                    exit_seen = True
                    changed = True
                if changed or group_exited:
                    if group is not None:
                        group.cancel()
                        await asyncio.gather(group, return_exceptions=True)
                        group = None
                    read_status = (
                        getattr(runner, "_status_after_supervisor_exit", runner.status)
                        if exit_seen
                        else runner.status
                    )
                    handle = await read_status(handle)
                    if handle.status in _TERMINAL:
                        break
                    remaining = None
                    if exit_seen and group_exited:
                        remaining = await asyncio.to_thread(
                            launch_intent_remaining,
                            job_dir / "runtime.json",
                            timeout_seconds=getattr(
                                runner,
                                "_launch_intent_timeout_seconds",
                                LAUNCH_INTENT_TIMEOUT_SECONDS,
                            ),
                        )
                    if exit_seen and (
                        not group_exited
                        or changed
                        or (remaining is not None and remaining > 0)
                    ):
                        group = asyncio.create_task(
                            _runtime_group_exit(
                                job_dir,
                                poll_seconds,
                                getattr(
                                    runner,
                                    "_launch_intent_timeout_seconds",
                                    LAUNCH_INTENT_TIMEOUT_SECONDS,
                                ),
                            )
                        )
                events = [changes.changed] if changes is not None else []
                if not exit_seen:
                    events.append(exited)
                if not cancelled:
                    if stop is not None:
                        events.append(stop)
                    if channel is not None:
                        events.append(channel.failure)
                await _phase_change(
                    events, [task for task in (group, retry_wait) if task is not None]
                )
            if channel is not None and channel.failed:
                cleanup_error = "source registry authentication renewal failed"
        finally:
            if operator is None:
                runner.on_supervisor_exit = None
            try:
                if group is not None:
                    group.cancel()
                    await asyncio.gather(group, return_exceptions=True)
                if retry_wait is not None:
                    retry_wait.cancel()
                    await asyncio.gather(retry_wait, return_exceptions=True)
                if changes is not None:
                    with suppress(Exception):
                        closing = asyncio.create_task(changes.close())
                        try:
                            await asyncio.shield(closing)
                        except asyncio.CancelledError:
                            with suppress(Exception):
                                await closing
                            raise
            finally:
                try:
                    if live is not None and live_task is not None:
                        live_stop.set()
                        try:
                            try:
                                await asyncio.shield(live_task)
                            except asyncio.CancelledError:
                                await live_task
                                raise
                        finally:
                            await live.finish()
                finally:
                    # Only the role-credential material goes; the evidence state dir is
                    # part of the receipt and must ship (`discard_secrets` would GC it).
                    disk_used["before_cleanup"] = _disk_gib(work)[0]
                    measured = await usage.stop() if usage is not None else None
                    try:
                        if operator is None:
                            await cleanup_image_builds(build_state)
                    except Exception as exc:
                        cleanup_error = "; ".join(
                            filter(
                                None,
                                (cleanup_error, f"task image cleanup failed: {exc}"),
                            )
                        )
                        logger.exception("task image cleanup failed")
                    shutil.rmtree(
                        runner.job_dir(job_id) / "secrets", ignore_errors=True
                    )

    job_dir = runner.job_dir(job_id)
    if start_args is not None:
        adopt_job_folder(job_dir / LOCAL_JOBS_SUBDIR, job_id)
    if approvals:
        (job_dir / "source-image-approvals.json").write_text(
            json.dumps(approvals), encoding="utf-8"
        )
    digests = collect_image_digests(job_dir, staged_images, job_id=job_id)
    disk_used["finished"], disk_total = _disk_gib(work)
    # In the shipped tree, not done.json: a worker's `PhaseDone` refuses unknown keys.
    (job_dir / "disk.json").write_text(
        json.dumps({"used_gib": disk_used, "total_gib": disk_total}), encoding="utf-8"
    )
    stored = await put_run_tree(tree_cas, job_dir)
    if measured is not None:
        if limits is not None:
            measured.limit_cpus, measured.limit_memory_mib = (
                limits.cpus,
                limits.memory_mib,
            )
        measured.disk_used_gib, measured.disk_total_gib = (
            max(disk_used.values()),
            disk_total,
        )
        harbor_job = job_dir / LOCAL_JOBS_SUBDIR / str(job_id)
        measured.verifier_timeouts = verifier_timeouts(harbor_job)
        measured.trials, measured.trials_without_agent_output = agent_output_counts(
            harbor_job
        )
        if phase is BatchPhase.AGENT:
            # Only the agent phase's transition reads it; a grader skips the manifests.
            measured.trials_with_failed_collection = failed_collection_count(harbor_job)
        # Untrusted VM observations, stored and never billed (STA-987, ADR-0048).
        measured.cas_read_bytes = _cas_read_bytes((task_cas, tree_cas))
        net_end = net_dev()
        if net_start is not None and net_end is not None:
            measured.net_rx_bytes, measured.net_tx_bytes = net_dev_delta(
                net_start, net_end
            )
        # The operator pull and a start.sh launcher's own pulls bypass staging.
        if observe_registry is not None and launch is None:
            try:
                used: set[tuple[str, str | None]] = {
                    (ref, None) for ref in _lock_ar_refs(job_dir, job_id=job_id)
                }
                child_env, service_env = _compose_interpolation_layers(
                    manifest,
                    secret,
                    spec=spec,
                    container_cpus=limits.cpus if limits else None,
                    container_memory_mib=limits.memory_mib if limits else None,
                )
                verifier = spec.harbor_job_config.get("verifier")
                for root in task_roots:
                    used |= _task_direct_ar_targets(
                        root,
                        phase=phase,
                        verifier_disabled=isinstance(verifier, Mapping)
                        and bool(verifier.get("disable")),
                        env=child_env,
                        service_env=service_env,
                    )
                observed = {
                    (pull.reference, platform)
                    for pull in staged_pulls or ()
                    if pull is not None
                    for platform in (None, pull.platform)
                }
                by_region = await _registry_pull_bytes(
                    observe_registry,
                    staged_pulls,
                    _source_build_pull_plan(job_dir, approved_refs, job_id=job_id),
                    unobserved=any(
                        (staged_images.get(ref, ref), platform) not in observed
                        for ref, platform in used
                    ),
                )
            except Exception:  # noqa: BLE001 -- unknown, never a failed phase
                logger.warning("registry pull bytes not collected", exc_info=True)
                by_region = None
            if by_region is not None:
                measured.registry_pull_bytes_by_region = by_region
                measured.registry_pull_bytes = sum(by_region.values())
        try:
            await named.write(
                usage_object(job_id, phase), measured.model_dump_json().encode()
            )
        except Exception:  # noqa: BLE001 -- usage is a measurement, never the result
            logger.warning("usage.json not written", exc_info=True)
    code = _read_exit_code(job_dir / "exit_code")
    observer_failure = observer_cancelled and handle.status is RunStatus.CANCELLED
    done = PhaseDone(
        job_id=job_id,
        phase=phase,
        status=(
            RunStatus.FAILED
            if observer_failure
            or (
                cleanup_error
                and (
                    handle.status is RunStatus.SUCCEEDED
                    or (token_channel is not None and token_channel.failed)
                )
            )
            else handle.status
        ),
        harbor_exit_code=code,
        error="; ".join(
            filter(
                None,
                (
                    handle.error,
                    "native runner state watch failed" if observer_failure else None,
                    cleanup_error,
                ),
            )
        )
        or None,
        output_digest=stored.digest,
        started_at=started_at,
        finished_at=datetime.now(UTC),
        runner_image=runner_image,
        image_digests=digests,
        # A launcher brings its own Harbor, whose commit nothing here knows.
        harbor_commit=running_harbor_commit() if start_args is None else None,
    )
    await named.write(done_object(job_id, phase), done.model_dump_json().encode())
    return done


def _disk_gib(path: Path) -> tuple[int, int]:
    """GiB used and total on the disk holding *path* (the VM's boot disk)."""
    usage = shutil.disk_usage(path)
    return usage.used // 1024**3, usage.total // 1024**3


def _read_exit_code(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def _load_secret_from_env(environ: dict[str, str]) -> SecretPayload | None:
    """Resolve the version inside the VM, with legacy payload compatibility."""
    raw = environ.pop(SECRET_ENV_NAME, None)
    version = environ.pop(SECRET_VERSION_ENV_NAME, None)
    if not raw and version:
        raw = read_secret_version(version)
    if not raw:
        return None
    try:
        return SecretPayload.model_validate_json(raw)
    except ValidationError as exc:
        # Preserve legacy field diagnostics without printing private role identifiers.
        fields: list[str] = []
        with suppress(ValueError):
            data = json.loads(raw)
            if isinstance(data, dict) and "team_roles" in data:
                fields = ["team_roles"]
            else:
                fields = sorted(
                    {
                        str(e["loc"][0])
                        for e in exc.errors(include_input=False)
                        if e["loc"]
                    }
                )
        raise PhaseSetupError(
            f"secret payload does not match this runner image (fields: {fields}); "
            "rebuild and repin GE_GCPBATCH__RUNNER_IMAGE"
        ) from None


def _docker_login_artifact_registry(host: str) -> None:
    """Authenticate the Docker CLI to Artifact Registry with the VM's token.

    The VM service account is the identity; no key material is involved.
    """
    import urllib.request

    req = urllib.request.Request(
        "http://metadata/computeMetadata/v1/instance/service-accounts/default/token",
        headers={"Metadata-Flavor": "Google"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 -- metadata server
        token = json.load(resp)["access_token"]
    subprocess.run(
        ["docker", "login", "-u", "oauth2accesstoken", "--password-stdin", host],
        input=token.encode(),
        check=True,
        capture_output=True,
        timeout=60,
    )


def container_limits(env: Mapping[str, str]) -> ContainerLimits | None:
    """The lowered limits a grader's Batch job carries in *env*, else None."""
    cpus, memory = (env.get(k, "") for k in (CONTAINER_CPUS_ENV, CONTAINER_MEMORY_ENV))
    if not (cpus.isdigit() or memory.isdigit()):
        return None
    return ContainerLimits(
        cpus=int(cpus) if cpus.isdigit() else None,
        memory_mib=int(memory) if memory.isdigit() else None,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ge-batch-runner")
    parser.add_argument("--phase", required=True, choices=[p.value for p in BatchPhase])
    parser.add_argument("--job-id", required=True, type=UUID)
    parser.add_argument("--bucket", required=True, help="batch bucket")
    parser.add_argument("--project", required=True)
    parser.add_argument("--work", type=Path, default=Path(WORK_DIR))
    parser.add_argument("--harbor-bin", default="harbor")
    parser.add_argument("--registry-host", default=None)
    parser.add_argument("--runner-image", default=os.environ.get("GE_RUNNER_IMAGE"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)

    from ge_core.adapters.gcs_storage import GcsStorage
    from ge_core.gcp_batch.objects import GcsNamedObjectStore

    secret = _load_secret_from_env(os.environ)  # type: ignore[arg-type]
    stage = (
        partial(
            stage_images,
            login=partial(_docker_login_artifact_registry, args.registry_host),
        )
        if args.registry_host
        else stage_images
    )

    named = GcsNamedObjectStore(args.bucket, project=args.project)

    def task_cas_for(location: CasLocation) -> ObjectStorage:
        return GcsStorage(location.bucket, project=location.project)

    async def observe_registry(
        evidence: Collection[PullEvidence] | None,
    ) -> ObservedLayerBytes | None:
        """Read pinned AR manifests as the VM's service account, as `factory.py`'s
        resolver does; `run_phase` turns a failure into unknown."""
        import google.auth

        from ge_core.gcp_batch.registry import RegistryImageResolver

        credentials, _ = google.auth.default()
        resolver = RegistryImageResolver(credentials=credentials)
        return await resolver.observed_layer_bytes(evidence)

    stop = asyncio.Event()

    async def _run() -> PhaseDone:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        return await run_phase(
            job_id=args.job_id,
            phase=BatchPhase(args.phase),
            named=named,
            task_cas_for=task_cas_for,
            work=args.work,
            secret=secret,
            harbor_bin=args.harbor_bin,
            stop=stop,
            runner_image=args.runner_image,
            source_build_gcp_registry_host=args.registry_host,
            stage=stage,
            observe_registry=observe_registry,
            usage=UsageSampler(disk=args.work),
            limits=container_limits(os.environ),
        )

    done = asyncio.run(_run())
    logger.info(
        "phase %s finished: %s (%s)", done.phase, done.status, done.output_digest
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
