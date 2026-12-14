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
import inspect
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tomllib
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from contextlib import nullcontext, suppress
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from ge_cli_core.harbor.pin import running_harbor_commit
from ge_cli_core.harbor.safe_read import (
    MAX_INGEST_JSON_BYTES,
    _open_local_confined_fd,
    resolve_chosen_root,
)
from ge_cli_core.scrubber import Scrubber, scrub_materials
from ge_core.adapters.local_runner import (
    LocalHarborRunner,
    _runner_state_event,
    compose_interpolation_env,
)
from ge_core.bundle import (
    bundle_path,
    materialise_bundle,
    skill_reference_parts,
    step_compose_files,
)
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
from ge_core.gcp_batch.registry import (
    ImageResolveError,
    RegistryImageResolver,
    registry_region_for,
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
from ge_core.ports.model_gateway import ModelRoute
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus
from ge_core.ports.storage import ObjectStorage
from ge_core.source_token_channel import PullToken, SourceTokenChannel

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
    payload = secret or SecretPayload()
    if manifest.phase is BatchPhase.GRADER:
        # The regrade runs no agent: only the judge's credential may enter, and
        # an agent channel against an agent-less config is refused at launch.
        payload = payload.model_copy(update={"credential": None})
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


def stage_images(
    images: dict[str, str],
    *,
    docker: str = "docker",
    login: Callable[[], None] | None = None,
    net_dev: Path | None = None,
    on_pull_bytes: Callable[[str, int], None] | None = None,
) -> None:
    """Pull each registry digest and tag names that are not digest references;
    *login* runs before each pull, because a registry token lasts about an hour."""
    validate_digest_aliases(images)
    for local, remote in sorted(images.items()):
        if login is not None:
            login()
        before_net = (
            read_net_dev(net_dev)
            if net_dev is not None
            and on_pull_bytes is not None
            and registry_region_for(remote) is not None
            else None
        )
        subprocess.run([docker, "pull", "--quiet", remote], check=True, timeout=1800)
        if before_net is not None and net_dev is not None and on_pull_bytes is not None:
            after_net = read_net_dev(net_dev)
            if after_net is not None:
                on_pull_bytes(remote, net_dev_delta(before_net, after_net)[0])
        if "@" not in local:
            subprocess.run([docker, "tag", remote, local], check=True, timeout=60)
        logger.info("staged image %s <- %s", local, remote)


def _active_direct_ar_roles(
    raw: Mapping[str, Any] | None,
    *,
    phase: BatchPhase | None,
    verifier_disabled: bool,
) -> tuple[bool, bool]:
    """Return `(include_environment, include_verifier)` for *phase* and *raw*."""
    include_verifier = not verifier_disabled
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


_COMPOSE_BRACE_OP_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*)(:-|:\+|:\?|-|\+|\?)(.*)$", re.S
)
_COMPOSE_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _resolve_compose_image_interpolation(
    value: str, env: Mapping[str, str] | None = None
) -> str:
    """Resolve Docker Compose `${VAR:-default}` / `$VAR` interpolation in *value*
    to arbitrary nesting depth (single-pass Compose AST semantics)."""
    if "$" not in value:
        return value
    lookup = env or {}
    sentinel = "\x00DOLLAR\x00"
    while sentinel in value:
        sentinel += "\x00"
    out: list[str] = []
    stack: list[tuple[str, int]] = [(value.replace("$$", sentinel), 0)]
    while stack:
        raw, i = stack.pop()
        n = len(raw)
        while i < n:
            if raw[i] == "$" and i + 1 < n:
                if raw[i + 1] == "{":
                    depth = 1
                    j = i + 2
                    while j < n and depth > 0:
                        if raw[j] == "$" and j + 1 < n and raw[j + 1] == "{":
                            depth += 1
                            j += 2
                            continue
                        if raw[j] == "}":
                            depth -= 1
                            if depth == 0:
                                break
                        j += 1
                    if depth == 0:
                        result, should_expand = _eval_compose_brace(
                            raw[i + 2 : j], lookup
                        )
                        if should_expand:
                            if j + 1 < n:
                                stack.append((raw, j + 1))
                            stack.append((result, 0))
                            break
                        out.append(result)
                        i = j + 1
                        continue
                elif raw[i + 1].isalpha() or raw[i + 1] == "_":
                    j = i + 2
                    while j < n and (raw[j].isalnum() or raw[j] == "_"):
                        j += 1
                    out.append(lookup.get(raw[i + 1 : j], ""))
                    i = j
                    continue
            out.append(raw[i])
            i += 1
    return "".join(out).replace(sentinel, "$")


def _eval_compose_brace(expr: str, env: Mapping[str, str]) -> tuple[str, bool]:
    """Evaluate one Compose `${...}` expression against *env*.

    Returns `(text, should_expand)`: default/alternate words expand further,
    while substituted env values and literals never re-interpolate.
    """
    if match := _COMPOSE_BRACE_OP_RE.match(expr):
        name, op, word = match.group(1), match.group(2), match.group(3)
        val = env.get(name)
        if op == ":-":
            return (val, False) if val else (word, True)
        if op == "-":
            return (val, False) if val is not None else (word, True)
        if op == ":+":
            return (word, True) if val else ("", False)
        if op == "+":
            return (word, True) if val is not None else ("", False)
        if op == ":?":
            return (val, False) if val else ("", False)
        return (val, False) if val is not None else ("", False)
    if _COMPOSE_VAR_NAME_RE.match(expr):
        return env.get(expr, ""), False
    return "${" + expr + "}", False


def _task_direct_ar_targets(
    task_root: Path,
    *,
    phase: BatchPhase | None = None,
    verifier_disabled: bool = False,
    env: Mapping[str, str] | None = None,
    volumes_only: bool = False,
) -> set[tuple[str, str | None]]:
    """Direct digest-pinned `(ar_ref, compose_platform)` pairs active for *phase*.

    When *volumes_only* is True (on-demand source-build tasks where
    `TaskImageBuilder` owns service images and `SourceDockerEnvironment`
    rewrites them to local tags), skips `prebuilt_role_images` and service
    `image:` declarations and collects only Compose `type: image` volume mounts.
    """
    from ge_core.harbor.image_sources import (
        EXECUTED_COMPOSE_FILE,
        parse_compose,
        prebuilt_role_images,
    )

    found: set[tuple[str, str | None]] = set()
    task_toml = task_root / "task.toml"
    task_toml_bytes: bytes | None = None
    raw: dict[str, Any] | None = None
    if task_toml.is_file():
        with suppress(OSError):
            task_toml_bytes = task_toml.read_bytes()
    if task_toml_bytes is not None:
        with suppress(tomllib.TOMLDecodeError, UnicodeDecodeError):
            parsed = tomllib.loads(task_toml_bytes.decode("utf-8"))
            if isinstance(parsed, dict):
                raw = parsed
    include_environment, include_verifier = _active_direct_ar_roles(
        raw, phase=phase, verifier_disabled=verifier_disabled
    )
    if raw is not None and not volumes_only:
        for role, ref in prebuilt_role_images(raw).items():
            if role == "environment" and not include_environment:
                continue
            if role != "environment" and not include_verifier:
                continue
            if "@sha256:" in ref and registry_region_for(ref) is not None:
                found.add((ref, None))
    # Harbor executes only `docker-compose.yaml` (`EXECUTED_COMPOSE_FILE`) per
    # directory (`DockerEnvironment._environment_docker_compose_path`); never
    # scan or pre-pull unused `docker-compose.yml` sibling files.
    compose_paths: list[Path] = []
    if include_environment:
        compose_paths.append(task_root / "environment" / EXECUTED_COMPOSE_FILE)
    if include_verifier:
        compose_paths.append(task_root / "tests" / EXECUTED_COMPOSE_FILE)
        steps = (
            step_compose_files(task_toml_bytes) if task_toml_bytes is not None else ()
        )
        if steps:
            compose_paths.extend(
                task_root / name
                for name in steps
                if Path(name).name == EXECUTED_COMPOSE_FILE
            )
        else:
            compose_paths.extend(
                sorted(task_root.glob(f"steps/*/tests/{EXECUTED_COMPOSE_FILE}"))
            )
    seen_paths: set[Path] = set()
    base_env = env or {}
    env_compose_path = task_root / "environment" / EXECUTED_COMPOSE_FILE
    task_env: dict[str, str] | None = None
    if raw is not None:
        env_table = raw.get("environment")
        declared_env = env_table.get("env") if isinstance(env_table, Mapping) else None
        if isinstance(declared_env, Mapping) and declared_env:
            task_env = dict(base_env)
            for k, v in declared_env.items():
                if not isinstance(k, str) or not k or not isinstance(v, str):
                    continue
                resolved_val = _resolve_compose_image_interpolation(v, base_env)
                upper = k.upper()
                if any(tok in upper for tok in _SENSITIVE_ENV_TOKENS):
                    task_env[k] = "1" if resolved_val else ""
                else:
                    task_env[k] = resolved_val
    for compose_path in compose_paths:
        if compose_path in seen_paths or not compose_path.is_file():
            continue
        seen_paths.add(compose_path)
        path_env = (
            task_env
            if task_env is not None and compose_path == env_compose_path
            else base_env
        )
        with suppress(OSError, UnicodeDecodeError):
            doc = parse_compose(compose_path.read_text(encoding="utf-8"))
            services = doc.get("services")
            if not isinstance(services, Mapping):
                continue
            for cfg in services.values():
                if not isinstance(cfg, Mapping):
                    continue
                if cfg.get("profiles"):
                    continue
                raw_platform = cfg.get("platform")
                service_platform: str | None = None
                if isinstance(raw_platform, str):
                    resolved_plat = (
                        _resolve_compose_image_interpolation(raw_platform, path_env)
                        .strip()
                        .lower()
                    )
                    if resolved_plat and _SAFE_PLATFORM_RE.fullmatch(resolved_plat):
                        service_platform = resolved_plat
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
                        "@sha256:" in resolved_ref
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
) -> set[str]:
    """Direct digest-pinned AR image refs active for *phase* in *task_root*."""
    return {
        ref
        for ref, _ in _task_direct_ar_targets(
            task_root,
            phase=phase,
            verifier_disabled=verifier_disabled,
            env=env,
        )
    }


_SAFE_PLATFORM_RE = re.compile(r"^[a-z0-9._-]+/[a-z0-9._-]+(?:/[a-z0-9._-]+)?$")
_SENSITIVE_ENV_TOKENS = (
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "CREDENTIAL",
    "KEY",
    "AUTH",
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
    """Build the sanitized Compose interpolation variable set from
    `local_runner.compose_interpolation_env` (the single source of truth for
    Harbor's child-env allowlist + service channel — never ambient `os.environ`
    such as `GE_RUNNER_IMAGE` and never raw secret values)."""
    resolved_spec = (
        spec
        if spec is not None
        else _build_spec(manifest, manifest.harbor_job_config, secret)
    )
    return compose_interpolation_env(
        resolved_spec,
        assume_egress_kernel_support=True,
        container_cpus=container_cpus,
        container_memory_mib=container_memory_mib,
        base_env=base_env,
    )


def _norm_platform(platform: str | None) -> str:
    """Normalize an optional OCI platform string (None -> `linux/amd64`)."""
    raw = (platform or "linux/amd64").strip().lower() or "linux/amd64"
    parts = [p for p in raw.split("/") if p]
    if not parts:
        return "linux/amd64"
    os_name = parts[0]
    arch = parts[1] if len(parts) >= 2 else "amd64"
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(arch, arch)
    variant = parts[2] if len(parts) >= 3 else ""
    if (
        (arch == "amd64" and variant == "v1")
        or (arch == "arm64" and variant == "v8")
        or (arch == "arm" and variant == "v7")
    ):
        variant = ""
    return f"{os_name}/{arch}/{variant}" if variant else f"{os_name}/{arch}"


def _read_host_owned_evidence_text(path: Path, *, root: Path) -> str | None:
    """Read *path* under *root* iff it is a host-owned regular file with no links."""
    try:
        resolved_root = resolve_chosen_root(root)
        fd = _open_local_confined_fd(path, root=resolved_root)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.geteuid()
            or st.st_size > MAX_INGEST_JSON_BYTES
        ):
            return None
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
    """Return `(root, paths)` for host-owned Harbor trial-root evidence files only
    (`<job_dir>/jobs/<job_id>/<trial>/<filename_glob>`), never recursing into
    container-mounted or agent-writable subdirectories like `agent/` or `logs/`."""
    resolved_job = resolve_chosen_root(job_dir)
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
    # Standalone unit-test trial root(s): direct children or 1-level trial subdirs only.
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


def _source_build_pull_plan(
    job_dir: Path,
    approved_refs: Collection[str],
    *,
    job_id: UUID | None = None,
) -> list[
    tuple[
        list[tuple[str, str]],
        dict[tuple[str, str], set[str]],
        dict[tuple[str, str], int],
        dict[tuple[str, str], dict[str, int]],
    ]
]:
    """Per-builder `(ordered_completed, blobs_by_target, partial_by_target,
    partial_blobs_by_target)` from host-owned `image-build-*.jsonl` files.
    Preserves transfer order and reconciles partial blobs against completed blobs
    within each builder."""
    all_approved = {ref for ref in approved_refs if ref}
    candidates = {ref for ref in all_approved if registry_region_for(ref) is not None}
    if not candidates:
        return []
    builders: list[
        tuple[
            list[tuple[str, str]],
            dict[tuple[str, str], set[str]],
            dict[tuple[str, str], int],
            dict[tuple[str, str], dict[str, int]],
        ]
    ] = []
    evidence_root, log_paths = _host_owned_trial_files(
        job_dir, "image-build-*.jsonl", job_id=job_id
    )
    for log_path in log_paths:
        text = _read_host_owned_evidence_text(log_path, root=evidence_root)
        if text is None:
            continue
        completed_ordered: list[tuple[str, str]] = []
        completed_seen: set[tuple[str, str]] = set()
        blobs_by_target: dict[tuple[str, str], set[str]] = {}
        partial_by_target: dict[tuple[str, str], int] = {}
        partial_blobs_by_target: dict[tuple[str, str], dict[str, int]] = {}

        def _add_completed(
            ref: str,
            plat: str,
            *,
            seen: set[tuple[str, str]] = completed_seen,
            ordered: list[tuple[str, str]] = completed_ordered,
        ) -> None:
            norm = _norm_platform(plat)
            key = (ref, norm)
            if key not in seen:
                seen.add(key)
                ordered.append((ref, plat.strip() or "linux/amd64"))

        for raw_line in text.splitlines():
            with suppress(json.JSONDecodeError):
                event = json.loads(raw_line)
                if not isinstance(event, dict):
                    continue
                raw_platform = event.get("platform")
                default_platform = (
                    raw_platform.strip()
                    if isinstance(raw_platform, str) and raw_platform.strip()
                    else "linux/amd64"
                )
                pulled_targets = event.get("pulled_targets")
                if isinstance(pulled_targets, list):
                    for pair in pulled_targets:
                        if (
                            isinstance(pair, list)
                            and len(pair) == 2
                            and isinstance(pair[0], str)
                            and pair[0] in candidates
                            and isinstance(pair[1], str)
                            and pair[1].strip()
                        ):
                            _add_completed(pair[0], pair[1].strip())
                else:
                    ref_platforms = event.get("pulled_ref_platforms")
                    pulled = event.get("pulled_refs")
                    if isinstance(pulled, list):
                        for ref in pulled:
                            if isinstance(ref, str) and ref in candidates:
                                raw_ref_plat = (
                                    ref_platforms.get(ref)
                                    if isinstance(ref_platforms, Mapping)
                                    else None
                                )
                                if isinstance(raw_ref_plat, list):
                                    ref_plats = [
                                        p.strip()
                                        for p in raw_ref_plat
                                        if isinstance(p, str) and p.strip()
                                    ]
                                elif (
                                    isinstance(raw_ref_plat, str)
                                    and raw_ref_plat.strip()
                                ):
                                    ref_plats = [raw_ref_plat.strip()]
                                else:
                                    ref_plats = []
                                for ref_platform in ref_plats or [default_platform]:
                                    _add_completed(ref, ref_platform)
                pulled_blobs = event.get("pulled_ref_blobs")
                if isinstance(pulled_blobs, Mapping):
                    for ref, plat_blobs in pulled_blobs.items():
                        if not (
                            isinstance(ref, str)
                            and ref in all_approved
                            and isinstance(plat_blobs, Mapping)
                        ):
                            continue
                        for plat, digests in plat_blobs.items():
                            if not (
                                isinstance(plat, str)
                                and plat.strip()
                                and isinstance(digests, list)
                            ):
                                continue
                            valid = {
                                d
                                for d in digests
                                if isinstance(d, str) and d.startswith("sha256:")
                            }
                            if valid:
                                blobs_by_target.setdefault(
                                    (ref, _norm_platform(plat)), set()
                                ).update(valid)
                partial_blobs_map = event.get("partial_pull_blobs_by_platform")
                if isinstance(partial_blobs_map, Mapping):
                    for ref, plat_blob_map in partial_blobs_map.items():
                        if not (
                            isinstance(ref, str)
                            and ref in candidates
                            and isinstance(plat_blob_map, Mapping)
                        ):
                            continue
                        for plat, blob_sizes in plat_blob_map.items():
                            if not (
                                isinstance(plat, str)
                                and plat.strip()
                                and isinstance(blob_sizes, Mapping)
                            ):
                                continue
                            key = (ref, _norm_platform(plat))
                            dst = partial_blobs_by_target.setdefault(key, {})
                            for bdigest, n_bytes in blob_sizes.items():
                                if (
                                    isinstance(bdigest, str)
                                    and bdigest.startswith("sha256:")
                                    and isinstance(n_bytes, int)
                                    and not isinstance(n_bytes, bool)
                                    and n_bytes > 0
                                ):
                                    dst[bdigest] = max(dst.get(bdigest, 0), n_bytes)
                else:
                    partial_by_plat_map = event.get("partial_pull_bytes_by_platform")
                    if isinstance(partial_by_plat_map, Mapping):
                        for ref, plat_bytes in partial_by_plat_map.items():
                            if not (
                                isinstance(ref, str)
                                and ref in candidates
                                and isinstance(plat_bytes, Mapping)
                            ):
                                continue
                            for plat, n_bytes in plat_bytes.items():
                                if (
                                    isinstance(plat, str)
                                    and plat.strip()
                                    and isinstance(n_bytes, int)
                                    and not isinstance(n_bytes, bool)
                                    and n_bytes > 0
                                ):
                                    key = (ref, _norm_platform(plat))
                                    partial_by_target[key] = max(
                                        partial_by_target.get(key, 0), n_bytes
                                    )
                    else:
                        partial_map = event.get("partial_pull_bytes")
                        if isinstance(partial_map, Mapping):
                            norm_default = _norm_platform(default_platform)
                            for ref, n_bytes in partial_map.items():
                                if (
                                    isinstance(ref, str)
                                    and ref in candidates
                                    and isinstance(n_bytes, int)
                                    and not isinstance(n_bytes, bool)
                                    and n_bytes > 0
                                ):
                                    key = (ref, norm_default)
                                    partial_by_target[key] = max(
                                        partial_by_target.get(key, 0), n_bytes
                                    )
        completed_blob_set = {
            d for digests in blobs_by_target.values() for d in digests
        }
        for ref, norm_plat in completed_seen:
            partial_by_target.pop((ref, norm_plat), None)
            partial_blobs_by_target.pop((ref, norm_plat), None)
        # Deduplicate shared partial blobs by digest across the entire builder
        # (all platforms/refs share one BuildKit content store), retaining the
        # max observed byte count under one supplying target.
        dedup_partial_blobs: dict[tuple[str, str], dict[str, int]] = {}
        partial_blob_owner: dict[str, tuple[str, str]] = {}
        for key in sorted(partial_blobs_by_target):
            for bdigest, n_bytes in sorted(partial_blobs_by_target[key].items()):
                if bdigest in completed_blob_set or n_bytes <= 0:
                    continue
                owner = partial_blob_owner.setdefault(bdigest, key)
                owner_map = dedup_partial_blobs.setdefault(owner, {})
                owner_map[bdigest] = max(owner_map.get(bdigest, 0), n_bytes)
        for key in list(partial_blobs_by_target):
            partial_blobs_by_target.pop(key, None)
            partial_by_target.pop(key, None)
        for key, blobs_map in dedup_partial_blobs.items():
            partial_blobs_by_target[key] = blobs_map
            partial_by_target[key] = sum(blobs_map.values())
        if completed_ordered or partial_by_target or partial_blobs_by_target:
            builders.append(
                (
                    completed_ordered,
                    blobs_by_target,
                    partial_by_target,
                    partial_blobs_by_target,
                )
            )
    return builders


def _source_build_pull_evidence(
    job_dir: Path, approved_refs: Collection[str]
) -> list[tuple[dict[str, set[str]], dict[tuple[str, str], int]]]:
    """Per-builder `(completed_by_platform, partial_bytes_by_target)` view."""
    out: list[tuple[dict[str, set[str]], dict[tuple[str, str], int]]] = []
    for (
        completed_ordered,
        _blobs,
        partial_by_target,
        _partial_blobs,
    ) in _source_build_pull_plan(job_dir, approved_refs):
        completed_by_platform: dict[str, set[str]] = {}
        for ref, plat in completed_ordered:
            completed_by_platform.setdefault(plat, set()).add(ref)
        out.append((completed_by_platform, partial_by_target))
    return out


def _source_build_fetched_ar_refs(
    job_dir: Path, approved_refs: Collection[str]
) -> set[str]:
    """Distinct approved AR refs completed across all `image-build-*.jsonl` files."""
    fetched: set[str] = set()
    for completed_by_platform, _ in _source_build_pull_evidence(job_dir, approved_refs):
        for refs in completed_by_platform.values():
            fetched.update(refs)
    return fetched


def _cap_bytes_by_region(by_region: Mapping[str, int], limit: int) -> dict[str, int]:
    """Cap per-region fallback bytes to *limit* so estimates never exceed NIC rx."""
    if limit <= 0:
        return {}
    total = sum(max(n, 0) for n in by_region.values())
    if total <= limit:
        return {r: max(n, 0) for r, n in by_region.items() if n > 0}
    capped: dict[str, int] = {}
    remaining = limit
    for region in sorted(by_region):
        n = max(by_region[region], 0)
        if n <= 0 or remaining <= 0:
            continue
        take = min(n, remaining)
        capped[region] = take
        remaining -= take
    return capped


def _lock_ar_refs(job_dir: Path, *, job_id: UUID | None = None) -> set[str]:
    """Artifact Registry image refs recorded in host-owned Harbor `lock.json` files."""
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
    """`docker image inspect` ids for the staged images and host-owned locks."""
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
    source_build_gcp_registry_host: str | None = None,
    source_build_token_source: Callable[[], Awaitable[PullToken]] | None = None,
    collect_image_digests: Callable[[Path, Iterable[str]], dict[str, str]] = (
        image_digests
    ),
    stage: Callable[[dict[str, str]], None] = stage_images,
    before_submit: Callable[[], Awaitable[None]] | None = None,
    on_started: Callable[[RunHandle], Awaitable[None]] | None = None,
    usage: UsageSampler | None = None,
    limits: ContainerLimits | None = None,
    net_dev: Path = Path("/proc/net/dev"),
    measure_registry_pull: Callable[..., Awaitable[dict[str, int] | None]]
    | None = None,
    prepull_ar_image: Callable[..., int | tuple[bool, int | None] | None] | None = None,
    local_layer_diff_ids: Callable[[], Collection[str]] | None = None,
    local_repo_digests: Callable[[], Collection[str | tuple[str, str]]] | None = None,
) -> PhaseDone:
    """Run one Harbor phase with pinned image aliases and publish its evidence."""
    started_at = datetime.now(UTC)
    net_start = read_net_dev(net_dev)
    raw = await named.read(manifest_object(job_id, phase))
    manifest = PhaseManifest.model_validate_json(raw)
    if manifest.job_id != job_id or manifest.phase is not phase:
        raise PhaseSetupError("manifest does not describe this job and phase")
    validate_digest_aliases(manifest.images)

    work = Path(work)
    bundle_root = work / "bundles"
    source_root = work / "source"
    task_cas = task_cas_for(manifest.task_cas)
    if manifest.tree_cas is None:
        raise PhaseSetupError("manifest names no shared CAS for its trees")
    tree_cas = task_cas_for(manifest.tree_cas)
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
    cas_read_bytes = 0
    cas_tracked = isinstance(getattr(task_cas, "bytes_read", None), int)
    direct_ar_targets: set[tuple[str, str | None]] = set()

    def _add_cas_delta(store: ObjectStorage, before: int | None) -> None:
        """Accumulate *store*'s read byte delta when it tracks `bytes_read`."""
        nonlocal cas_read_bytes, cas_tracked
        after = getattr(store, "bytes_read", None)
        if isinstance(before, int) and isinstance(after, int):
            cas_tracked = True
            cas_read_bytes += max(after - before, 0)

    verifier_cfg = manifest.harbor_job_config.get("verifier")
    verifier_disabled = isinstance(verifier_cfg, Mapping) and bool(
        verifier_cfg.get("disable")
    )
    materialized_tasks: list[tuple[Path, bool]] = []
    for digest in manifest.task_archive_digests:
        before = getattr(task_cas, "bytes_read", None)
        task_root = await materialise_bundle(task_cas, digest, bundle_root)
        _add_cas_delta(task_cas, before)
        sources = await asyncio.to_thread(inspect_image_sources, task_root)
        materialized_tasks.append((task_root, sources is not None))
        if sources is not None:
            if manifest.source_build_protocol != 3:
                raise PhaseSetupError("source task requires source-build protocol 3")
            images = approved_mirrors(
                await asyncio.to_thread(approved_source_images, task_root, sources),
                manifest.images,
            )
            approvals.append({"task_archive_digest": digest, "images": images})
            dependency_hosts.update(ref.split("/", 1)[0] for ref in images.values())
        else:
            shared_tasks = True
    staged_images = manifest.images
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
        before = getattr(task_cas, "bytes_read", None)
        await materialise_bundle(task_cas, digest, bundle_root)
        _add_cas_delta(task_cas, before)
    if phase is BatchPhase.GRADER:
        if manifest.source_output_digest is None:
            raise PhaseSetupError("grader manifest names no source output digest")
        before = getattr(tree_cas, "bytes_read", None)
        await tree_cas.materialise_dir(manifest.source_output_digest, source_root)
        _add_cas_delta(tree_cas, before)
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

    config = resolve_job_config(
        manifest, bundle_root=bundle_root, source_root=source_root
    )
    spec = _build_spec(manifest, config, secret)
    compose_env = _compose_interpolation_env(
        manifest,
        secret,
        spec=spec,
        container_cpus=limits.cpus if limits else None,
        container_memory_mib=limits.memory_mib if limits else None,
    )
    for task_root, is_source_task in materialized_tasks:
        direct_ar_targets.update(
            await asyncio.to_thread(
                _task_direct_ar_targets,
                task_root,
                phase=phase,
                verifier_disabled=verifier_disabled,
                env=compose_env,
                volumes_only=is_source_task,
            )
        )
    digest_aliases = {
        local: remote
        for local, remote in staged_images.items()
        if "@" in local and local != remote
    }
    if digest_aliases:
        spec.environment_kwargs["images"] = digest_aliases
    pre_staging_diff_ids: frozenset[str] = frozenset()
    if measure_registry_pull is not None and local_layer_diff_ids is not None:
        with suppress(Exception):
            pre_staging_diff_ids = frozenset(
                await asyncio.to_thread(local_layer_diff_ids)
            )
    pull_by_region: dict[str, int] = {}
    pull_measured = False
    measured_pull_targets: set[tuple[str, str]] = set()

    def _record_pull(
        remote: str,
        n_bytes: int,
        *,
        platform: str | None = None,
        mark_measured: bool = True,
    ) -> None:
        """Accumulate actual wire rx bytes for *remote* under its AR region."""
        nonlocal pull_measured
        region = registry_region_for(remote)
        if region is None:
            return
        pull_measured = True
        if mark_measured:
            measured_pull_targets.add((remote, _norm_platform(platform)))
        pull_by_region[region] = pull_by_region.get(region, 0) + max(n_bytes, 0)

    stage_fn: Callable[[dict[str, str]], None]
    if stage is stage_images:
        stage_fn = partial(stage_images, net_dev=net_dev, on_pull_bytes=_record_pull)
    elif isinstance(stage, partial) and stage.func is stage_images:
        stage_fn = partial(
            stage_images,
            *stage.args,
            **stage.keywords,
            net_dev=net_dev,
            on_pull_bytes=_record_pull,
        )
    else:
        stage_fn = stage
    # Task source dependencies are fetched only inside the isolated builder.
    await asyncio.to_thread(stage_fn, staged_images)
    current_host_diff_ids = pre_staging_diff_ids
    if (
        (staged_images or measured_pull_targets)
        and measure_registry_pull is not None
        and local_layer_diff_ids is not None
    ):
        with suppress(Exception):
            current_host_diff_ids = frozenset(
                await asyncio.to_thread(local_layer_diff_ids)
            )
    resolved_direct_ar_targets: set[tuple[str, str | None]] = {
        (staged_images.get(ref, ref), plat)
        for ref, plat in direct_ar_targets
        if registry_region_for(staged_images.get(ref, ref)) is not None
    }
    failed_direct_ar_targets: set[tuple[str, str | None]] = set()
    failed_prepull_rx_by_target: dict[tuple[str, str], int] = {}
    failed_prepull_added_diff_ids: set[str] = set()
    if prepull_ar_image is not None:
        prepull_accepts_platform = False
        with suppress(TypeError, ValueError):
            psig = inspect.signature(prepull_ar_image)
            prepull_accepts_platform = "platform" in psig.parameters or any(
                p.kind is inspect.Parameter.VAR_KEYWORD
                for p in psig.parameters.values()
            )
        staged_targets = {(ref, _norm_platform(None)) for ref in staged_images.values()}
        for ref, plat in sorted(
            resolved_direct_ar_targets, key=lambda item: (item[0], item[1] or "")
        ):
            norm_plat = _norm_platform(plat)
            if (ref, norm_plat) in staged_targets or (
                ref,
                norm_plat,
            ) in measured_pull_targets:
                continue
            if prepull_accepts_platform and plat is not None:
                pulled = await asyncio.to_thread(
                    prepull_ar_image, ref, net_dev, platform=plat
                )
            else:
                pulled = await asyncio.to_thread(prepull_ar_image, ref, net_dev)
            if isinstance(pulled, tuple):
                succeeded, rx_bytes = pulled
            else:
                succeeded, rx_bytes = (pulled is not None), pulled
            if succeeded and rx_bytes is not None:
                _record_pull(ref, rx_bytes, platform=plat)
            else:
                failed_direct_ar_targets.add((ref, plat))
                if rx_bytes is not None:
                    # Preserve wire rx bytes transferred before failure.
                    recorded_rx = max(rx_bytes, 0)
                    key = (ref, norm_plat)
                    failed_prepull_rx_by_target[key] = (
                        failed_prepull_rx_by_target.get(key, 0) + recorded_rx
                    )
                    _record_pull(ref, recorded_rx, platform=plat, mark_measured=False)
            if measure_registry_pull is not None and local_layer_diff_ids is not None:
                with suppress(Exception):
                    after_pull_diff_ids = frozenset(
                        await asyncio.to_thread(local_layer_diff_ids)
                    )
                    if not (succeeded and rx_bytes is not None):
                        failed_prepull_added_diff_ids.update(
                            after_pull_diff_ids - current_host_diff_ids
                        )
                    current_host_diff_ids = after_pull_diff_ids

    def _norm_repo_digest_items(
        items: Collection[str | tuple[str, str]],
    ) -> frozenset[tuple[str, str | None]]:
        normalized: set[tuple[str, str | None]] = set()
        for item in items:
            if isinstance(item, tuple) and len(item) == 2:
                normalized.add((str(item[0]), _norm_platform(item[1])))
            elif isinstance(item, str):
                normalized.add((item, None))
        return frozenset(normalized)

    pre_harbor_digests: frozenset[tuple[str, str | None]] = frozenset()
    if local_repo_digests is not None:
        with suppress(Exception):
            pre_harbor_digests = _norm_repo_digest_items(
                await asyncio.to_thread(local_repo_digests)
            )
    pre_harbor_diff_ids = current_host_diff_ids
    pre_failed_baseline_diff_ids = pre_harbor_diff_ids - failed_prepull_added_diff_ids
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
    async with token_channel if token_channel is not None else nullcontext() as channel:
        runner = LocalHarborRunner(
            work / "runner",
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
            handle: RunHandle = await runner.submit(spec)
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
            live = VmLivePublication(
                named,
                job_id=job_id,
                phase=phase.value,
                output_dir=runner.job_dir(job_id) / LOCAL_JOBS_SUBDIR / str(job_id),
                harbor_log=runner.job_dir(job_id) / "harbor.log",
                scrub=Scrubber(scrub_materials(spec)),
                poll_seconds=live_poll_seconds,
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
                        await cleanup_image_builds(
                            work / "runner" / ".image-builds" / str(job_id)
                        )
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
    if approvals:
        (job_dir / "source-image-approvals.json").write_text(
            json.dumps(approvals), encoding="utf-8"
        )
    digests = (
        image_digests(job_dir, staged_images, job_id=job_id)
        if collect_image_digests is image_digests
        else collect_image_digests(job_dir, staged_images)
    )
    disk_used["finished"], disk_total = _disk_gib(work)
    # In the shipped tree, not done.json: a worker's `PhaseDone` refuses unknown keys.
    (job_dir / "disk.json").write_text(
        json.dumps({"used_gib": disk_used, "total_gib": disk_total}), encoding="utf-8"
    )
    lock_ar_refs = await asyncio.to_thread(_lock_ar_refs, job_dir, job_id=job_id)
    # Each entry is one independent disposable BuildKit builder:
    # `(ordered_targets, blobs_by_target, partial_by_target, partial_blobs_by_target)`.
    # Passing all targets of one builder in one resolver call deduplicates shared
    # blobs across all platforms and reconciles partial blobs against completed
    # manifest blobs within that builder while keeping independent builders separate.
    source_builders: list[
        tuple[
            list[tuple[str, str]],
            dict[tuple[str, str], set[str]],
            dict[tuple[str, str], int],
            dict[tuple[str, str], dict[str, int]],
        ]
    ] = []
    if approvals:
        source_dep_refs = {
            ref
            for entry in approvals
            if isinstance((imgs := entry.get("images")), Mapping)
            for ref in imgs.values()
            if isinstance(ref, str)
        }
        builder_plans = await asyncio.to_thread(
            _source_build_pull_plan, job_dir, source_dep_refs, job_id=job_id
        )
        for (
            completed_ordered,
            blobs_by_target,
            partial_by_target,
            partial_blobs_by_target,
        ) in builder_plans:
            # Each docker-container BuildKit builder has a content store separate
            # from host Docker, so never suppress builder pulls using host
            # `measured_pull_targets` or `staged_images`.
            builder_targets: list[tuple[str, str]] = []
            builder_blobs: dict[tuple[str, str], set[str]] = {
                key: set(digests) for key, digests in blobs_by_target.items() if digests
            }
            for ref, platform in completed_ordered:
                if registry_region_for(ref) is None:
                    continue
                builder_targets.append((ref, platform))
            filtered_partial: dict[tuple[str, str], int] = {}
            filtered_partial_blobs: dict[tuple[str, str], dict[str, int]] = {}
            for (ref, norm_plat), n_bytes in partial_by_target.items():
                if registry_region_for(ref) is not None and n_bytes > 0:
                    filtered_partial[(ref, norm_plat)] = n_bytes
                    if pblobs := partial_blobs_by_target.get((ref, norm_plat)):
                        filtered_partial_blobs[(ref, norm_plat)] = dict(pblobs)
            if builder_targets or filtered_partial:
                source_builders.append(
                    (
                        builder_targets,
                        builder_blobs,
                        filtered_partial,
                        filtered_partial_blobs,
                    )
                )
    newly_pulled_direct: set[tuple[str, str]] = set()
    if local_repo_digests is not None:
        with suppress(Exception):
            post_digests = _norm_repo_digest_items(
                await asyncio.to_thread(local_repo_digests)
            )
            added_digests = post_digests - pre_harbor_digests
            failed_by_ref: dict[str, set[str]] = {}
            for ref, plat in failed_direct_ar_targets:
                failed_by_ref.setdefault(ref, set()).add(_norm_platform(plat))
            for ref, plat in added_digests:
                if ref == runner_image or registry_region_for(ref) is None:
                    continue
                if plat is not None:
                    if (ref, plat) not in measured_pull_targets:
                        newly_pulled_direct.add((ref, plat))
                else:
                    failed_plats = failed_by_ref.get(ref)
                    target_plat = (
                        next(iter(failed_plats))
                        if failed_plats and len(failed_plats) == 1
                        else _norm_platform(None)
                    )
                    if (ref, target_plat) not in measured_pull_targets:
                        newly_pulled_direct.add((ref, target_plat))
    elif prepull_ar_image is None:
        newly_pulled_direct = {
            (ref, _norm_platform(plat)) for ref, plat in resolved_direct_ar_targets
        }
    host_ar_target_candidates: set[tuple[str, str]] = {
        (ref, _norm_platform(None))
        for ref in (set(staged_images.values()) | lock_ar_refs)
    } | newly_pulled_direct
    all_source_ar_targets = {
        (ref, _norm_platform(platform))
        for builder_targets, _blobs, _part, _pblobs in source_builders
        for ref, platform in builder_targets
    }
    all_host_ar_targets = {
        (ref, plat)
        for ref, plat in host_ar_target_candidates
        if registry_region_for(ref) is not None
    }
    all_ar_targets = all_source_ar_targets | all_host_ar_targets
    unmeasured_host_targets = all_host_ar_targets - measured_pull_targets
    stored = await put_run_tree(tree_cas, job_dir)
    net_end = read_net_dev(net_dev) if net_start is not None else None
    net_rx_delta: int | None = None
    net_tx_delta: int | None = None
    if net_start is not None and net_end is not None:
        net_rx_delta, net_tx_delta = net_dev_delta(net_start, net_end)

    def _add_capped_region_bytes(extra_map: Mapping[str, int]) -> None:
        """Add *extra_map* to `pull_by_region`, capped by remaining host NIC rx."""
        nonlocal pull_measured
        capped = extra_map
        if net_rx_delta is not None:
            wire_ar_rx = sum(pull_by_region.values())
            remaining_rx = max(
                net_rx_delta - (cas_read_bytes if cas_tracked else 0) - wire_ar_rx,
                0,
            )
            capped = _cap_bytes_by_region(capped, remaining_rx)
        pull_measured = True
        for region, n_bytes in capped.items():
            pull_by_region[region] = pull_by_region.get(region, 0) + max(n_bytes, 0)

    # Disposable BuildKit starts with an empty cache separate from host Docker;
    # each builder file is measured in one call so shared blobs deduplicate across
    # all platforms and partial pulls of that builder while independent builders
    # stay separate.
    builder_seen_blobs: list[set[str]] = [set() for _ in source_builders]
    if measure_registry_pull is not None:
        accepts_platforms = False
        accepts_targets = False
        accepts_transferred_blobs = False
        accepts_exclude_blobs = False
        accepts_seen_blobs_out = False
        with suppress(TypeError, ValueError):
            sig = inspect.signature(measure_registry_pull)
            has_varkw = any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            accepts_platforms = "platforms" in sig.parameters or has_varkw
            accepts_targets = "targets" in sig.parameters or has_varkw
            accepts_transferred_blobs = (
                "transferred_blobs" in sig.parameters or has_varkw
            )
            accepts_exclude_blobs = "exclude_blobs" in sig.parameters or has_varkw
            accepts_seen_blobs_out = "seen_blobs_out" in sig.parameters or has_varkw
        measure_batches: list[
            tuple[
                Collection[str],
                frozenset[str],
                Mapping[str, str] | None,
                list[tuple[str, str]] | None,
                Mapping[str, set[str]] | Mapping[tuple[str, str], set[str]] | None,
                set[str] | None,
                set[str] | None,
                dict[str, int],
            ]
        ] = []
        for idx, (builder_targets, builder_blobs, _part, _pblobs) in enumerate(
            source_builders
        ):
            if not builder_targets:
                continue
            seen_out = builder_seen_blobs[idx]
            if accepts_targets:
                ordered_refs = list(dict.fromkeys(ref for ref, _ in builder_targets))
                measure_batches.append(
                    (
                        ordered_refs,
                        frozenset(),
                        None,
                        builder_targets,
                        builder_blobs or None,
                        None,
                        seen_out,
                        {},
                    )
                )
            else:
                # Legacy test-double fallback when `measure_registry_pull` does not
                # accept `targets=...`.
                waves: list[tuple[list[str], dict[str, str], dict[str, set[str]]]] = []
                for ref, platform in builder_targets:
                    norm_plat = _norm_platform(platform)
                    placed = False
                    for wave_refs, wave_plats, wave_blobs in waves:
                        if ref not in wave_plats:
                            wave_refs.append(ref)
                            wave_plats[ref] = platform
                            if obs := builder_blobs.get((ref, norm_plat)):
                                wave_blobs[ref] = set(obs)
                            placed = True
                            break
                    if not placed:
                        init_blobs: dict[str, set[str]] = {}
                        if obs := builder_blobs.get((ref, norm_plat)):
                            init_blobs[ref] = set(obs)
                        waves.append(([ref], {ref: platform}, init_blobs))
                for wave_refs, wave_plats, wave_blobs in waves:
                    measure_batches.append(
                        (
                            wave_refs,
                            frozenset(),
                            wave_plats,
                            None,
                            wave_blobs or None,
                            None,
                            seen_out,
                            {},
                        )
                    )
        if unmeasured_host_targets:
            staged_ar_targets = {
                (ref, _norm_platform(None))
                for ref in staged_images.values()
                if registry_region_for(ref) is not None
            }
            unmeasured_staged_targets = unmeasured_host_targets & staged_ar_targets
            unmeasured_harbor_targets = unmeasured_host_targets - staged_ar_targets
            unmeasured_failed_targets = {
                target
                for target in unmeasured_harbor_targets
                if failed_prepull_rx_by_target.get(target, 0) > 0
            }
            unmeasured_clean_harbor_targets = (
                unmeasured_harbor_targets - unmeasured_failed_targets
            )
            # Reconcile each host fallback group against the exact cache baseline
            # before its unmeasured pull, ordered staged -> failed -> clean Harbor
            # while sharing `host_seen_blobs` across all groups so layers shared
            # between a completed failed pre-pull and another Harbor image are
            # deduplicated once across the host Docker daemon.
            host_seen_blobs: set[str] = set()
            host_fallback_groups: list[
                tuple[set[tuple[str, str]], frozenset[str], bool]
            ] = []
            if (
                not unmeasured_failed_targets
                and unmeasured_staged_targets
                and unmeasured_clean_harbor_targets
                and pre_staging_diff_ids == pre_harbor_diff_ids
            ):
                host_fallback_groups.append(
                    (
                        unmeasured_staged_targets | unmeasured_clean_harbor_targets,
                        pre_harbor_diff_ids,
                        False,
                    )
                )
            else:
                if unmeasured_staged_targets:
                    host_fallback_groups.append(
                        (unmeasured_staged_targets, pre_staging_diff_ids, False)
                    )
                if unmeasured_failed_targets:
                    host_fallback_groups.append(
                        (
                            unmeasured_failed_targets,
                            pre_failed_baseline_diff_ids,
                            True,
                        )
                    )
                if unmeasured_clean_harbor_targets:
                    host_fallback_groups.append(
                        (unmeasured_clean_harbor_targets, pre_harbor_diff_ids, False)
                    )
            for group_targets, group_cached, apply_prior_rx in host_fallback_groups:
                host_targets = sorted(group_targets)
                prior_host_rx_by_region: dict[str, int] = {}
                if apply_prior_rx:
                    for ref, plat in host_targets:
                        prev_rx = failed_prepull_rx_by_target.get((ref, plat), 0)
                        if (
                            prev_rx > 0
                            and (reg := registry_region_for(ref)) is not None
                        ):
                            prior_host_rx_by_region[reg] = (
                                prior_host_rx_by_region.get(reg, 0) + prev_rx
                            )
                if accepts_targets:
                    measure_batches.append(
                        (
                            list(dict.fromkeys(ref for ref, _ in host_targets)),
                            group_cached,
                            None,
                            host_targets,
                            None,
                            host_seen_blobs,
                            host_seen_blobs,
                            prior_host_rx_by_region,
                        )
                    )
                else:
                    host_by_plat: dict[str, set[str]] = {}
                    for ref, plat in host_targets:
                        host_by_plat.setdefault(plat, set()).add(ref)
                    for plat, refs_for_plat in sorted(host_by_plat.items()):
                        plat_prior_rx: dict[str, int] = {}
                        if apply_prior_rx:
                            for ref in refs_for_plat:
                                prev_rx = failed_prepull_rx_by_target.get(
                                    (ref, plat), 0
                                )
                                if (
                                    prev_rx > 0
                                    and (reg := registry_region_for(ref)) is not None
                                ):
                                    plat_prior_rx[reg] = (
                                        plat_prior_rx.get(reg, 0) + prev_rx
                                    )
                        measure_batches.append(
                            (
                                refs_for_plat,
                                group_cached,
                                {ref: plat for ref in refs_for_plat},
                                None,
                                None,
                                host_seen_blobs,
                                host_seen_blobs,
                                plat_prior_rx,
                            )
                        )
        if measure_batches:
            for (
                refs_batch,
                batch_cached,
                batch_platforms,
                batch_targets,
                batch_blobs,
                batch_exclude,
                batch_seen_out,
                prior_rx,
            ) in measure_batches:
                try:
                    kwargs: dict[str, Any] = {}
                    if accepts_targets and batch_targets is not None:
                        kwargs["targets"] = batch_targets
                    elif (
                        accepts_platforms
                        and batch_platforms
                        and any(p != "linux/amd64" for p in batch_platforms.values())
                    ):
                        kwargs["platforms"] = batch_platforms
                    if accepts_transferred_blobs and batch_blobs:
                        kwargs["transferred_blobs"] = batch_blobs
                    if accepts_exclude_blobs and batch_exclude:
                        kwargs["exclude_blobs"] = frozenset(batch_exclude)
                    if accepts_seen_blobs_out and batch_seen_out is not None:
                        kwargs["seen_blobs_out"] = batch_seen_out
                    extra = await measure_registry_pull(
                        refs_batch, batch_cached, **kwargs
                    )
                except Exception:  # noqa: BLE001 -- metering must never fail a phase
                    logger.warning(
                        "registry pull byte measurement failed", exc_info=True
                    )
                    extra = None
                if extra is not None:
                    if prior_rx:
                        # Avoid double-counting layers already recorded during a
                        # failed pre-pull that Harbor later completed.
                        extra = {
                            reg: max(n_bytes - prior_rx.get(reg, 0), 0)
                            for reg, n_bytes in extra.items()
                        }
                    _add_capped_region_bytes(extra)
        elif not all_ar_targets or approvals:
            pull_measured = True
    # Reconcile partial pull bytes per builder after completed manifest lookup so
    # any blob counted by a completed manifest in the same builder is excluded.
    partial_source_by_region: dict[str, int] = {}
    for idx, (_targets, _blobs, part_by_target, pblobs_by_target) in enumerate(
        source_builders
    ):
        completed_manifest_blobs = builder_seen_blobs[idx]
        for key, n_bytes in part_by_target.items():
            ref = key[0]
            region = registry_region_for(ref)
            if region is None:
                continue
            if pblobs := pblobs_by_target.get(key):
                remaining = sum(
                    bbytes
                    for bdigest, bbytes in pblobs.items()
                    if bdigest not in completed_manifest_blobs
                )
            else:
                remaining = n_bytes
            if remaining > 0:
                partial_source_by_region[region] = (
                    partial_source_by_region.get(region, 0) + remaining
                )
    if partial_source_by_region:
        _add_capped_region_bytes(partial_source_by_region)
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
        if cas_tracked:
            measured.cas_read_bytes = cas_read_bytes
        if pull_measured:
            measured.registry_pull_bytes_by_region = dict(pull_by_region)
            measured.registry_pull_bytes = sum(pull_by_region.values())
        if net_rx_delta is not None and net_tx_delta is not None:
            measured.net_rx_bytes, measured.net_tx_bytes = net_rx_delta, net_tx_delta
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
        harbor_commit=running_harbor_commit(),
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
        # Pydantic echoes input values; a secret must never reach the VM log.
        fields = sorted({str(e["loc"][0]) for e in exc.errors() if e.get("loc")})
        raise PhaseSetupError(
            f"secret payload does not match this runner image (fields: {fields}); "
            "rebuild and repin GE_GCPBATCH__RUNNER_IMAGE"
        ) from None


def _vm_metadata_access_token() -> str:
    """Fetch the VM service account's OAuth access token from the metadata server."""
    import urllib.request

    req = urllib.request.Request(
        "http://metadata/computeMetadata/v1/instance/service-accounts/default/token",
        headers={"Metadata-Flavor": "Google"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 -- metadata server
        return str(json.load(resp)["access_token"])


def _local_docker_layer_diff_ids(docker: str = "docker") -> frozenset[str]:
    """Uncompressed layer diff-IDs already present in the VM's local Docker store."""
    try:
        listed = subprocess.run(
            [docker, "image", "ls", "-aq"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        ids = [line.strip() for line in listed.stdout.splitlines() if line.strip()]
        if listed.returncode != 0 or not ids:
            return frozenset()
        inspected = subprocess.run(
            [docker, "image", "inspect", "--format", "{{json .RootFS.Layers}}", *ids],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return frozenset()
    if inspected.returncode != 0:
        return frozenset()
    found: set[str] = set()
    for line in inspected.stdout.splitlines():
        with suppress(json.JSONDecodeError):
            layers = json.loads(line)
            if isinstance(layers, list):
                found.update(d for d in layers if isinstance(d, str))
    return frozenset(found)


def _prepull_ar_image(
    remote: str,
    net_dev: Path = Path("/proc/net/dev"),
    *,
    docker: str = "docker",
    platform: str | None = None,
) -> tuple[bool, int | None]:
    """Best-effort pull of one direct AR `(ref, platform)`, returning `(ok, rx)`."""
    before = read_net_dev(net_dev)
    cmd = [docker, "pull", "--quiet"]
    if platform:
        cmd.extend(["--platform", platform])
    cmd.append(remote)
    try:
        out = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            timeout=1800,
        )
    except (OSError, subprocess.TimeoutExpired):
        after = read_net_dev(net_dev) if before is not None else None
        rx = (
            None if before is None or after is None else net_dev_delta(before, after)[0]
        )
        return False, rx
    after = read_net_dev(net_dev) if before is not None else None
    rx = None if before is None or after is None else net_dev_delta(before, after)[0]
    return out.returncode == 0, rx


def _local_docker_repo_digests(
    docker: str = "docker",
) -> frozenset[tuple[str, str]]:
    """Return `(repo@sha256:..., platform)` pairs present in the local Docker store."""
    try:
        listed = subprocess.run(
            [docker, "image", "ls", "-aq", "--no-trunc"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        ids = list(
            dict.fromkeys(
                line.strip() for line in listed.stdout.splitlines() if line.strip()
            )
        )
        if listed.returncode != 0 or not ids:
            return frozenset()
        inspected = subprocess.run(
            [
                docker,
                "image",
                "inspect",
                "--format",
                "{{.Os}}/{{.Architecture}}{{if .Variant}}/{{.Variant}}{{end}}"
                '\t{{join .RepoDigests " "}}',
                *ids,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return frozenset()
    if inspected.returncode != 0:
        return frozenset()
    found: set[tuple[str, str]] = set()
    for line in inspected.stdout.splitlines():
        plat_raw, sep, digests_raw = line.partition("\t")
        if not sep:
            continue
        plat = _norm_platform(plat_raw if "/" in plat_raw and plat_raw != "/" else None)
        for token in digests_raw.split():
            if "@sha256:" in token and "<none>" not in token:
                found.add((token, plat))
    return frozenset(found)


async def _measure_registry_pull_bytes_by_region(
    references: Iterable[str],
    cached_diff_ids: Collection[str] = (),
    *,
    platforms: Mapping[str, str] | None = None,
    targets: Sequence[tuple[str, str]] | None = None,
    transferred_blobs: Mapping[str, Collection[str]]
    | Mapping[tuple[str, str], Collection[str]]
    | None = None,
    exclude_blobs: Collection[str] = (),
    seen_blobs_out: set[str] | None = None,
) -> dict[str, int] | None:
    """Measure deduplicated uncached compressed AR bytes by region for *references*."""
    if targets is not None:
        ar_targets = [
            (ref, plat)
            for ref, plat in targets
            if ref and registry_region_for(ref) is not None
        ]
        if not ar_targets:
            return {}
        ar_refs: list[str] = []
    else:
        ar_targets = None
        ar_refs = [
            ref for ref in references if ref and registry_region_for(ref) is not None
        ]
        if not ar_refs:
            return {}
    resolver = RegistryImageResolver(
        token=lambda: asyncio.to_thread(_vm_metadata_access_token)
    )
    try:
        return await resolver.compressed_layer_bytes_by_region(
            ar_refs,
            cached_diff_ids=cached_diff_ids,
            platforms=platforms,
            targets=ar_targets,
            transferred_blobs=transferred_blobs,
            exclude_blobs=exclude_blobs,
            seen_blobs_out=seen_blobs_out,
        )
    except (ImageResolveError, ValueError):
        logger.warning("registry compressed layer lookup failed", exc_info=True)
        return None


def _docker_login_artifact_registry(host: str) -> None:
    """Authenticate the Docker CLI to Artifact Registry with the VM's token."""
    token = _vm_metadata_access_token()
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
            usage=UsageSampler(disk=args.work),
            limits=container_limits(os.environ),
            measure_registry_pull=_measure_registry_pull_bytes_by_region,
            prepull_ar_image=_prepull_ar_image,
            local_layer_diff_ids=_local_docker_layer_diff_ids,
            local_repo_digests=_local_docker_repo_digests,
        )

    done = asyncio.run(_run())
    logger.info(
        "phase %s finished: %s (%s)", done.phase, done.status, done.output_digest
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
