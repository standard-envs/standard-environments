"""Local Harbor runner -- launches ``harbor run`` through a durable supervisor.

The whole adapter exists to make a subprocess survivable. `harbor run` is a
process; if our server restarts, the job must not be lost with the connection
that started it (SPEC 8.7 item 1). So three things are on disk before the child
is even running:

    <work_dir>/<job_id>/job.yaml    the JobConfig we handed Harbor
    <work_dir>/<job_id>/handle.json our RunHandle + the pid
    <work_dir>/<job_id>/jobs/...    Harbor's own output, result.json included

`status()` and `collect()` read those files and never consult in-process state,
which is what makes them work after a restart. The child is started in its own
session (`start_new_session=True`) so it is not killed when we exit, and it is
wrapped so its exit code lands in a file -- a pid alone cannot distinguish
"finished" from "died", and pids are reused.

We pin `job_name` and `jobs_dir` in the config we pass Harbor. Harbor defaults
`job_name` to a timestamp, which two jobs starting in the same second would
share; using our `job_id` makes the output path deterministic and collision-free.

The GKE adapter differs only in `--env` and credential plumbing (D12). Nothing
here reimplements scheduling, retries, or pass@k -- those are Harbor's, and
finding them in this file means the seam has slipped (D11).
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import json
import logging
import os
import pwd
import select
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import islice
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse
from uuid import UUID, uuid4

import yaml
from harbor.environments.docker.utils import default_docker_platform
from harbor.models.trial.config import EnvironmentConfig as HarborEnvironmentConfig

from ge_core.benchmark_agents.port_keys import PROMPT_CACHE_MODELS_ENV
from ge_core.credential_channel import SERVICE_CHANNEL_PATH_ENV, RoleCredentialChannel
from ge_core.filesystem_events import _NativeTreeChanges
from ge_core.gcp_batch.egress import sidecar_local_name
from ge_core.harbor.compaction import CompactionSetting
from ge_core.harbor.continuation import (
    admit_continuation_kwargs,
    split_continuation_kwargs,
)
from ge_core.harbor.evidence import (
    LOCAL_EVIDENCE_SUBDIR,
    LOCAL_HANDOFF_FILE,
    LOCAL_HANDOFF_FORMAT,
    LOCAL_JOBS_SUBDIR,
    EvidenceCleanupResult,
    gc_plugin_state_pass,
)
from ge_core.harbor.guarded_environment import CONTAINER_CPUS_ENV, CONTAINER_MEMORY_ENV
from ge_core.harbor.harness_hosts import run_hosts
from ge_core.harbor.harness_releases import (
    admits_release_digests,
    harness_release,
    pinned_version,
)
from ge_core.harbor.image_build import cleanup_image_builds
from ge_core.harbor.launch_options import LaunchOptionRefused, admit_launch_options
from ge_core.harbor.local_image_staging import frozen_images, stage_local_images
from ge_core.harbor.provider_liveness import docker_client_environment
from ge_core.harbor.provider_support import gateway_channel_for
from ge_core.harbor.sampling_kwargs import split_sampling_kwargs
from ge_core.harbor.task_env import (
    SERVICE_CHANNEL_NAMES,
    job_required_host_vars,
    verifier_fills,
)
from ge_core.harbor_checks import CHECKS_CONFIG_KEY
from ge_core.harbor_runtime import (
    LAUNCH_INTENT_TIMEOUT_SECONDS,
    abandon_launch_intent,
    abandon_owned_launch_intent,
    launch_intent_remaining,
    non_zombie_group_members,
    process_start_identity,
    read_runtime_record,
    signal_runtime,
    write_launch_intent,
)
from ge_core.harbor_runtime import runtime_state as probe_runtime_state
from ge_core.models.credential import AGENT_CREDENTIAL_FILES
from ge_core.models.job_env import JOB_ENV_SELECTOR_NAMES, api_judge_model_fill
from ge_core.models.model_providers import litellm_byok_provider_for_model
from ge_core.models.model_shapes import (
    is_cheaperinference_judge_route,
    is_self_hosted_judge_route,
    names_self_hosted_model,
)
from ge_core.models.platform_gateway_providers import is_platform_gateway_model
from ge_core.models.provider_upstreams import provider_upstream
from ge_core.pinned_clis import UPDATE_OFF, judge_minimum_env
from ge_core.ports.gateway_route import (
    GatewayChannel,
    GatewayProtocol,
    gateway_protocol_definition,
)
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus, RuntimeState
from ge_core.scrubber import SHAPES

logger = logging.getLogger(__name__)

_HANDLE_FILE = "handle.json"
_CONFIG_FILE = "job.yaml"
_EXIT_CODE_FILE = "exit_code"
_CANCEL_REQUESTED_FILE = "cancel_requested"
_LOG_FILE = "harbor.log"
_FAILURE_LOG_START_FILE = ".failure-log-start"
_JOBS_SUBDIR = LOCAL_JOBS_SUBDIR
_SECRETS_SUBDIR = "secrets"
#: The Docker lane's Harbor environment when a job froze image aliases.
_PINNED_ENVIRONMENT = "ge_core.harbor.pinned_environment:PinnedDockerEnvironment"


def holds_credential_material(job_dir: Path) -> bool:
    """457: what `discard_secrets` removes and an interrupted cleanup leaves: the
    credential folder, its mid-removal rename, or `evidence/` with its HMAC key."""
    orphans = job_dir.glob(f".{_SECRETS_SUBDIR}.orphan-*")
    private = (job_dir / _SECRETS_SUBDIR, job_dir / LOCAL_EVIDENCE_SUBDIR)
    return any(path.exists() or path.is_symlink() for path in private) or any(orphans)


_EVIDENCE_SUBDIR = LOCAL_EVIDENCE_SUBDIR
_EVIDENCE_HANDOFF_FILE = LOCAL_HANDOFF_FILE
_AGENT_CHANNEL_FILE = "agent-channel.json"
_VERIFIER_CHANNEL_FILE = "verifier-channel.json"
_SERVICE_CHANNEL_FILE = "service-channel.json"

_RUNTIME_CONFIG_FILE = ".runtime-job.yaml"
_RUNTIME_STATE_FILE = "runtime.json"


def _runner_state_event(job_dir: Path, path: Path) -> bool:
    """Accept handoff and receipt changes, excluding Harbor output and logs."""
    if path == job_dir or path in job_dir.parents:
        return True
    if path.parent != job_dir:
        return False
    names = (_EXIT_CODE_FILE, _RUNTIME_STATE_FILE, _HANDLE_FILE, _CANCEL_REQUESTED_FILE)
    return path.name in names or any(
        path.name.startswith(f".{name}.") and path.name.endswith(".tmp")
        for name in names
    )


_PLUGIN_MODULE = "ge_harbor_plugin"
_PLUGIN_IMPORT_PATH = f"{_PLUGIN_MODULE}:PlatformEvidencePlugin"
_PLUGIN_SOURCE_SHA256 = (
    "d669dc6d61b985e8d779f8d7663fcf7926bd33bdb03564eb8e5d4ab4c046bf09"
)
_PLUGIN_STATE_FILE = "hmac.key"
_MAX_HANDLE_BYTES = 64 * 1024
_MAX_FAILURE_LOG_TAIL = 128 * 1024
_DOCKER_DAEMON_DIAGNOSTIC = (
    "Docker daemon is not running. Please start Docker and try again."
)
_DOCKER_DAEMON_MARKERS = (
    _DOCKER_DAEMON_DIAGNOSTIC.encode(),
    b"Cannot connect to the Docker daemon",
)


def _credential_bearing(value: str) -> bool:
    """A selector value shaped like a known token, or carrying control
    characters, is not a selector; everything else is the API's to review."""
    if any(ch.isspace() and ch != " " for ch in value) or any(
        ord(ch) < 32 for ch in value
    ):
        return True
    return any(pattern.search(value) for _, pattern in SHAPES)


class UnsafeJobEnvironment(ValueError):
    """An explicit per-job entry outside the reviewed selector surface."""


class UnsafeModelRoute(RuntimeError):
    """Persisted Harbor config disagrees with its immutable model route."""


class UnsafeRuntimeState(RuntimeError):
    """The previous Harbor runtime is active or cannot be disproved."""


def _read_private_nonnegative_integer(path: Path) -> int | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        metadata = os.fstat(fd)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_nlink != 1
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_size > 32
        ):
            return None
        payload = os.read(fd, 33)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        value = int(payload.decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        return None
    return value if value >= 0 else None


def _failed_run_error(job_dir: Path, exit_code: int) -> str:
    generic = f"harbor exited {exit_code}; see {_LOG_FILE}"
    attempt_start = _read_private_nonnegative_integer(job_dir / _FAILURE_LOG_START_FILE)
    if attempt_start is None:
        return generic
    path = job_dir / _LOG_FILE
    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            return generic
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        flags |= getattr(os, "O_CLOEXEC", 0)
        fd = os.open(path, flags)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                return generic
            if opened.st_size < attempt_start:
                return generic
            tail_start = max(attempt_start, opened.st_size - _MAX_FAILURE_LOG_TAIL)
            os.lseek(fd, tail_start, os.SEEK_SET)
            tail = os.read(fd, _MAX_FAILURE_LOG_TAIL)
        finally:
            os.close(fd)
    except OSError:
        return generic
    if any(marker in tail for marker in _DOCKER_DAEMON_MARKERS):
        return f"harbor exited {exit_code}: {_DOCKER_DAEMON_DIAGNOSTIC}"
    return generic


class EvidenceCleanupIncomplete(RuntimeError):
    """A prior bounded evidence cleanup must resume before another launch."""

    def __init__(self, cleanup: EvidenceCleanupResult) -> None:
        super().__init__("prior evidence cleanup incomplete")
        self.cleanup = cleanup


async def _run_daemon_call[T](call: Callable[[], T], *, name: str) -> T:
    """Await synchronous work without enrolling it in loop executor shutdown."""
    loop = asyncio.get_running_loop()
    completion: asyncio.Future[T] = loop.create_future()

    def finish(result: T | None, error: BaseException | None) -> None:
        if completion.done():
            return
        if error is not None:
            completion.set_exception(error)
        else:
            completion.set_result(cast(T, result))

    def run() -> None:
        result: T | None = None
        error: BaseException | None = None
        try:
            result = call()
        except BaseException as exc:
            error = exc
        # The operator loop may already have closed after rollback.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(finish, result, error)

    threading.Thread(target=run, name=name, daemon=True).start()
    return await completion


class _HandleReplaced(ValueError):
    """The durable handle was atomically replaced between stat and read."""


def _route_identity(entries: Any) -> Any:
    """Agent entries minus Harbor ``kwargs`` and ``skills``: an effort or a skill
    overlay rides beside the admitted route and does not change its model."""
    if not isinstance(entries, list):
        return entries
    return [
        {key: value for key, value in entry.items() if key not in ("kwargs", "skills")}
        if isinstance(entry, dict)
        else entry
        for entry in entries
    ]


def _admit_harness_version(harness: str, kwargs: dict[str, Any]) -> dict[str, str]:
    """Take the pinned CLI release out of ``kwargs`` once it passes the harness's
    release shape; installers splice it into shell unquoted."""
    release = harness_release(harness)
    if release is None:
        if "version" in kwargs:
            raise UnsafeModelRoute(f"{harness} cannot pin a version")
        return {}
    if release.version_kwarg not in kwargs:
        if release.digests_kwarg is not None and release.digests_kwarg in kwargs:
            raise UnsafeModelRoute(f"{harness} release digests need a version")
        return {}
    version = pinned_version(harness, kwargs)
    rejected = kwargs.pop(release.version_kwarg)
    if version is None:
        raise UnsafeModelRoute(f"{harness} version {rejected!r} is not a release")
    pins = {release.version_kwarg: version}
    if release.digests_kwarg is not None:
        # The installer verifies its download against these; it refuses a pin without.
        digests = kwargs.pop(release.digests_kwarg, None)
        if not admits_release_digests(release, digests):
            raise UnsafeModelRoute(
                f"{harness} {version} has no admissible release digests"
            )
        pins[release.digests_kwarg] = str(digests)
    return pins


def _judge_on_agent_gateway(spec: JobSpec) -> bool:
    """Whether this job's judge calls the gateway on the agent's key."""
    route = spec.extra_env.get("REWARDKIT_JUDGE", "")
    return spec.gateway_runtime is not None and (
        is_self_hosted_judge_route(route) or is_cheaperinference_judge_route(route)
    )


def _judge_gateway_host(spec: JobSpec) -> str | None:
    """The gateway host this job's judge calls; None when it calls no gateway."""
    runtime = spec.judge_gateway_runtime or (
        spec.gateway_runtime if _judge_on_agent_gateway(spec) else None
    )
    return urlparse(runtime.base_url).hostname if runtime is not None else None


def _continuation_applied(config: dict[str, Any]) -> frozenset[str]:
    """Harnesses the job's GE-owned ``continuation`` record says were given kwargs."""
    record = config.get("continuation")
    applied = record.get("applied") if isinstance(record, dict) else None
    if not isinstance(applied, list):
        return frozenset()
    return frozenset(name for name in applied if isinstance(name, str))


def _flat_scalar_mapping(value: Any) -> bool:
    """Absent, or a str-keyed mapping of scalars: nothing nested reaches Harbor."""
    if value is None:
        return True
    return isinstance(value, dict) and all(
        isinstance(key, str) and isinstance(item, (str, int, float, bool))
        for key, item in value.items()
    )


def _has_home() -> bool:
    """Whether Harbor can expand `~` without HOME, which it never inherits: only this
    uid's passwd entry counts (the hosted worker has HOME=/ and no entry)."""
    try:
        pwd.getpwuid(os.getuid())
    except KeyError:
        return False
    return True


class LocalHarborRunner:
    """`JobRunner` backed by a local `harbor` CLI."""

    def __init__(
        self,
        work_dir: Path,
        *,
        harbor_bin: str = "harbor",
        environment: str = "docker",
        n_concurrent_trials: int | None = None,
        launch_intent_timeout_seconds: float = LAUNCH_INTENT_TIMEOUT_SECONDS,
        assume_egress_kernel_support: bool = False,
        source_image_builds: bool = False,
        source_build_images: dict[str, str] | None = None,
        source_build_registry_hosts: list[str] | None = None,
        source_build_gcp_registry_host: str | None = None,
        source_build_registry_token_path: str | None = None,
        container_cpus: int | None = None,
        container_memory_mib: int | None = None,
    ) -> None:
        # The launch supervisor changes cwd to the job directory. Pin the
        # configured root once so handoff/output paths cannot be reinterpreted
        # relative to the child cwd or a later worker restart cwd.
        self._work_dir = Path(work_dir).resolve()
        #: Called with the job's id, on a waiter thread, when its supervisor exits.
        self.on_supervisor_exit: Callable[[UUID], None] | None = None
        #: Called when a surviving runtime group holds only unwatchable zombie members.
        self.on_unwatchable_runtime: Callable[[UUID], None] | None = None
        # No mkdir here: the first job makes it. Hosted processes build this runner,
        # never run a local job, and keep no folder of their own.

        # Harbor is optional in the API/control-plane process. Resolve it on
        # the first submission, then freeze both its real path and the
        # platform-owned bootstrap PATH for every later job. The lock makes
        # "once" true even when a worker submits concurrently on two threads.
        self._configured_harbor_bin = harbor_bin
        self._harbor_bin: str | None = None
        #: Platform-owned hosts skip Harbor's Docker Hub nftables probe (shim).
        self._assume_egress_kernel_support = assume_egress_kernel_support
        #: Trial container limits a Batch VM sets below its task's declaration when
        #: it holds less; Harbor's environment reads them from its own env.
        self._container_limits = {
            CONTAINER_CPUS_ENV: container_cpus,
            CONTAINER_MEMORY_ENV: container_memory_mib,
        }
        self._source_image_builds = source_image_builds
        self._source_build_images = source_build_images
        self._source_build_registry_hosts = list(source_build_registry_hosts or [])
        self._source_build_gcp_registry_host = source_build_gcp_registry_host
        self._source_build_registry_token_path = source_build_registry_token_path
        self._bootstrap_env: dict[str, str] | None = None
        self._runtime_lock = threading.Lock()
        # ``asyncio.to_thread`` cannot stop ``_submit_sync`` when its awaiting
        # task is cancelled.  Serialize the final launch boundary with
        # ``rollback_submission`` so callers can prove that a timed-out submit
        # either published a handle or can no longer start a process.
        self._submission_gate = threading.Lock()
        self._rolled_back_submissions: set[UUID] = set()
        self._waiter_lock = threading.Lock()
        self._watched_supervisors: dict[UUID, int] = {}
        self._waited_runtime_pids: dict[UUID, set[int]] = {}
        self._environment = environment
        self._n_concurrent_trials = n_concurrent_trials
        self._launch_intent_timeout_seconds = launch_intent_timeout_seconds

    def _runtime(self) -> tuple[str, dict[str, str]]:
        """Resolve Harbor against the process's first Docker client snapshot."""
        if self._harbor_bin is None or self._bootstrap_env is None:
            with self._runtime_lock:
                if self._harbor_bin is None or self._bootstrap_env is None:
                    bootstrap_environment = docker_client_environment()
                    bootstrap_path = bootstrap_environment["PATH"]
                    resolved = shutil.which(
                        self._configured_harbor_bin, path=bootstrap_path
                    )
                    if resolved is None:
                        raise FileNotFoundError(
                            "configured Harbor executable not found: "
                            f"{self._configured_harbor_bin}"
                        )
                    # Assign only after both values are complete. A failed
                    # resolution leaves no half-initialized runner to reuse;
                    # the process-wide Docker snapshot intentionally remains.
                    self._harbor_bin = str(Path(resolved).resolve(strict=True))
                    self._bootstrap_env = bootstrap_environment
        return self._harbor_bin, dict(self._bootstrap_env)

    async def ensure_ready(self) -> None:
        """Resolve the runtime without launching or consuming a queued job.

        API-only processes never call this method, so constructing the shared
        services container remains lazy. The worker calls it before claiming a
        lease; a missing optional executable therefore applies backpressure to
        the queue instead of spending each durable job's attempt budget.
        """
        await asyncio.to_thread(self._runtime)

    # -- paths -----------------------------------------------------------

    def job_dir(self, job_id: UUID) -> Path:
        return self._work_dir / str(job_id)

    def _harbor_output_dir(self, job_id: UUID) -> Path:
        """Where Harbor writes `result.json`: `<jobs_dir>/<job_name>`."""
        return self.job_dir(job_id) / _JOBS_SUBDIR / str(job_id)

    def _runtime_state_sync(
        self, job_id: UUID, *, supervisor_exited: bool = False
    ) -> RuntimeState:
        """Check runtime liveness with optional proof that the supervisor was reaped."""
        job_dir = self.job_dir(job_id)
        # The trusted supervisor publishes this only after its Harbor group is
        # fully reaped. It also covers failures before the runtime wrapper was
        # spawned, when no runtime record can exist and the supervisor may be
        # an unreaped zombie that still answers `kill(pid, 0)`.
        if (job_dir / _EXIT_CODE_FILE).exists():
            return RuntimeState.INACTIVE
        runtime_path = job_dir / _RUNTIME_STATE_FILE
        record_exists = runtime_path.exists() or runtime_path.is_symlink()
        if record_exists:
            # The runtime group is the spend/credential boundary. Once its
            # valid record proves that group gone, a still-unreaped supervisor
            # must not hold the job RUNNING; `_status_sync` separately waits
            # for its durable exit marker or live pid below.
            state = probe_runtime_state(
                runtime_path,
                launch_intent_timeout_seconds=self._launch_intent_timeout_seconds,
            )
            if state is RuntimeState.UNKNOWN and supervisor_exited:
                staged_runtime = any(job_dir.glob(f".{_RUNTIME_STATE_FILE}.*.tmp"))
                if not staged_runtime and abandon_owned_launch_intent(runtime_path):
                    return RuntimeState.INACTIVE
            elif state is RuntimeState.UNKNOWN:
                # A test-double or supervisor that died before claiming the
                # nonce can leave launcher-owned intent beside a durable dead
                # supervisor handle. Only the exact owner process may retire
                # that state immediately; every restart uses bounded expiry.
                try:
                    handle = self.read_handle(job_id)
                except Exception:  # noqa: BLE001 -- corrupt state fails closed
                    return RuntimeState.UNKNOWN
                if (
                    handle is not None
                    and handle.status is RunStatus.RUNNING
                    and handle.external_ref is not None
                ):
                    try:
                        supervisor_alive = _pid_alive(int(handle.external_ref))
                    except ValueError:
                        supervisor_alive = True
                    staged_runtime = any(job_dir.glob(f".{_RUNTIME_STATE_FILE}.*.tmp"))
                    if (
                        not supervisor_alive
                        and not staged_runtime
                        and abandon_owned_launch_intent(runtime_path)
                    ):
                        return RuntimeState.INACTIVE
            return state
        elif any(job_dir.glob(f".{_RUNTIME_STATE_FILE}.*.tmp")):
            # A killed write-before-exec wrapper may leave only its staged
            # record. It never reached Harbor if publication did not complete,
            # but that fact is not recoverable from an untrusted partial file.
            return RuntimeState.UNKNOWN

        handle_path = self._handle_path(job_id)
        if handle_path.exists():
            try:
                handle = self.read_handle(job_id)
            except Exception:  # noqa: BLE001 -- malformed state fails closed
                return RuntimeState.UNKNOWN
            if (
                handle is not None
                and handle.status is RunStatus.RUNNING
                and handle.external_ref is not None
            ):
                try:
                    supervisor_pid = int(handle.external_ref)
                except ValueError:
                    return RuntimeState.UNKNOWN
                if not supervisor_exited and _pid_alive(supervisor_pid):
                    return RuntimeState.ACTIVE
                # With no published or staged runtime record, this supervisor
                # died before the write-before-exec boundary. `_status_sync`
                # can now consume a durable exit code or record the existing
                # explicit disappeared-process failure.

        return RuntimeState.INACTIVE

    def _retire_completed_runtime_record(self, job_id: UUID) -> None:
        """Remove a valid stale record after the durable exit boundary."""
        with self._waiter_lock:
            self._waited_runtime_pids.pop(job_id, None)
        runtime_path = self.job_dir(job_id) / _RUNTIME_STATE_FILE
        if not runtime_path.exists() and not runtime_path.is_symlink():
            return
        try:
            read_runtime_record(runtime_path)
        except (OSError, UnicodeError, ValueError):
            return
        runtime_path.unlink(missing_ok=True)

    async def runtime_state(self, job_id: UUID) -> RuntimeState:
        """Return durable runtime liveness without trusting the supervisor pid."""
        return await asyncio.to_thread(self._runtime_state_sync, job_id)

    def _prepare_runtime_for_submit(self, job_id: UUID) -> Path:
        state = self._runtime_state_sync(job_id)
        if state is RuntimeState.ACTIVE:
            runtime_path = self.job_dir(job_id) / _RUNTIME_STATE_FILE
            if not runtime_path.exists() and not runtime_path.is_symlink():
                raise UnsafeRuntimeState(
                    f"job {job_id} already has a live Harbor supervisor"
                )
            raise UnsafeRuntimeState(f"job {job_id} runtime is active")
        if state is RuntimeState.UNKNOWN:
            raise UnsafeRuntimeState(f"job {job_id} runtime identity is unknown")
        path = self.job_dir(job_id) / _RUNTIME_STATE_FILE
        path.unlink(missing_ok=True)
        return path.resolve()

    # -- submit ----------------------------------------------------------

    def _render_config(self, spec: JobSpec) -> dict[str, Any]:
        from ge_core.harbor.custom_agent_loader import (
            custom_agent_binding,
            load_custom_agent_class,
        )

        config = deepcopy(spec.harbor_job_config)
        if spec.model_route is not None:
            expected_agents = [
                {"name": target.harness, "model_name": target.harbor_model_name}
                for target in spec.model_route.targets
            ]
            if _route_identity(config.get("agents")) != expected_agents:
                raise UnsafeModelRoute(
                    "Harbor config does not match the immutable admitted model route"
                )
        agents = config.get("agents", [])
        if not isinstance(agents, list):
            raise UnsafeModelRoute("Harbor agents must be a list")
        for agent in agents:
            if not isinstance(agent, dict) or not isinstance(agent.get("name"), str):
                raise UnsafeModelRoute("Harbor agent entry must name a harness")
            if not _flat_scalar_mapping(agent.get("kwargs")):
                raise UnsafeModelRoute("Harbor agent kwargs must be flat scalars")
            if agent.get("kwargs"):
                version = _admit_harness_version(agent["name"], agent["kwargs"])
                other, continuation = split_continuation_kwargs(
                    agent["name"], agent["kwargs"]
                )
                # Declared, policy-admitted options reach Harbor (2026-09-14), plus
                # the continuation row's exact shape when the job recorded it, and
                # the run's sampling for an agent whose row takes it.
                try:
                    other, sampling = split_sampling_kwargs(agent["name"], other)
                    agent["kwargs"] = {
                        **admit_launch_options(agent["name"], other),
                        **sampling,
                    }
                    if continuation:
                        if agent["name"] not in _continuation_applied(config):
                            raise LaunchOptionRefused(
                                f"{agent['name']} continuation is not recorded"
                            )
                        agent["kwargs"].update(
                            admit_continuation_kwargs(agent["name"], continuation)
                        )
                except LaunchOptionRefused as exc:
                    raise UnsafeModelRoute(str(exc)) from exc
                agent["kwargs"].update(version)
            if ":" in agent["name"] or agent.get("import_path") is not None:
                raise UnsafeModelRoute("User-supplied agent imports are not permitted")
            binding = custom_agent_binding(agent["name"])
            if binding is not None:
                load_custom_agent_class(binding)
                agent["import_path"] = binding.import_path
        config["job_name"] = str(spec.job_id)
        config["jobs_dir"] = _JOBS_SUBDIR
        environment = dict(config.get("environment") or {})
        environment["type"] = spec.environment or self._environment
        source_images = spec.environment_kwargs.get(
            "source_build_images", self._source_build_images
        )
        source_image_builds = (
            self._source_image_builds
            or "source_build_images" in spec.environment_kwargs
        )
        environment["import_path"] = (
            "ge_core.harbor.source_environment:SourceDockerEnvironment"
            if source_image_builds
            else (
                "ge_core.harbor.guarded_environment:GuardedDockerEnvironment"
                if environment["type"] == "docker"
                else None
            )
        )
        setup_hosts = list(environment.get("extra_allowed_hosts") or [])
        model_hosts: set[str] = set()
        # Harbor applies these hosts only to allowlist and no-network tasks, whether
        # the image is prebuilt or built from source.
        endpoints = (
            *([spec.gateway_runtime.base_url] if spec.gateway_runtime else []),
            *([spec.model_route.runtime.base_url] if spec.model_route else []),
        )
        for agent in agents:
            if agent["name"] in {"oracle", "nop"}:
                continue
            hosts = run_hosts(agent["name"], agent.get("model_name"), endpoints)
            if hosts is None:
                if not source_image_builds:
                    continue  # a prebuilt task runs it as before, with nothing added
                raise UnsafeModelRoute(
                    f"Source builds have no host coverage for {agent['name']}"
                )
            setup_hosts.extend(hosts.setup)
            model_hosts.update(hosts.inference)
            agent["extra_allowed_hosts"] = list(
                dict.fromkeys(
                    [*(agent.get("extra_allowed_hosts") or []), *hosts.inference]
                )
            )
        # One environment serves every agent: no agent's model host is a setup host.
        setup_hosts = [host for host in setup_hosts if host not in model_hosts]
        environment["extra_allowed_hosts"] = list(dict.fromkeys(setup_hosts))
        if (judge_host := _judge_gateway_host(spec)) is not None:
            # A task cannot name this deployment's gateway. Harbor merges the host into
            # an allowlist only, so public and offline verifiers keep their policy. Set,
            # not merged: nothing else writes this list (task hosts live in task.toml),
            # and an ingested run's config must not carry its old gateway host over.
            config["verifier"] = {
                **(config.get("verifier") or {}),
                "extra_allowed_hosts": [judge_host],
            }
        if source_image_builds:
            build_state = self._work_dir / ".image-builds" / str(spec.job_id)
            build_state.mkdir(parents=True, exist_ok=True, mode=0o700)
            environment["kwargs"] = {
                **(environment.get("kwargs") or {}),
                "source_build_state": str(build_state),
                "source_build_images": source_images,
                "source_build_registry_hosts": self._source_build_registry_hosts,
                "source_build_gcp_registry_host": self._source_build_gcp_registry_host,
                "source_build_registry_token_path": (
                    self._source_build_registry_token_path
                ),
            }
        elif environment["type"] == "docker" and (
            aliases := {
                alias: ref
                for alias, ref in frozen_images(spec.environment_kwargs).items()
                if alias != ref
            }
        ):
            # The daemon is shared: builds and services read the digest, never the tag.
            # Review (Codex, PR 666) asked that admission also find aliases in files
            # with `!reset`/`!override`. Not here: that parser freezes images for
            # every lane and predates this; an alias it never froze has no digest
            # to pin, and no published compose file carries a tag.
            environment["import_path"] = _PINNED_ENVIRONMENT
            environment["kwargs"] = {"frozen_images": aliases}
        if environment["import_path"] is not None:
            requested_stream = HarborEnvironmentConfig.model_validate(
                environment
            ).stream
            # Pinned Harbor rejects streaming imports before constructing Docker;
            # our adapter restores the canonical request after that factory check.
            environment["kwargs"] = {
                **(environment.get("kwargs") or {}),
                "stream": False,
                "requested_docker_stream": requested_stream,
                # Harbor 0.25 mounts a trial's logs on the host only when asked; the
                # live transcript and an interrupted trial's logs are read from it.
                "auto_mounting": True,
            }
        config["environment"] = environment
        if self._n_concurrent_trials is not None:
            config.setdefault("n_concurrent_trials", self._n_concurrent_trials)
        return config

    def _prepare_harbor_plugin(
        self, job_dir: Path, job_id: UUID | None = None, run_id: str | None = None
    ) -> tuple[Path, Path]:
        """Copy the pinned shim and create its only private state channel."""
        job_id = job_id or UUID(job_dir.name)
        run_id = run_id or str(uuid4())
        source_path = Path(__file__).resolve().parents[1] / "harbor_plugin_shim.py"
        source = source_path.read_bytes()
        source_digest = hashlib.sha256(source).hexdigest()
        if source_digest != _PLUGIN_SOURCE_SHA256:
            raise RuntimeError(
                "packaged Harbor plugin shim does not match its pinned digest: "
                f"{source_digest}"
            )

        nonce = uuid4().hex
        private_root = job_dir / _SECRETS_SUBDIR
        private_root.mkdir(mode=0o700, exist_ok=True)
        os.chmod(private_root, 0o700)
        evidence_root = job_dir / _EVIDENCE_SUBDIR
        evidence_root.mkdir(mode=0o700, exist_ok=True)
        os.chmod(evidence_root, 0o700)
        plugin_root = private_root / f".harbor-plugin-{nonce}"
        state_root = evidence_root / f".harbor-state-{nonce}"
        plugin_root.mkdir(mode=0o700)
        state_root.mkdir(mode=0o700)
        os.chmod(plugin_root, 0o700)
        os.chmod(state_root, 0o700)
        # Expose only our package, preserving the configured Harbor interpreter
        # and its dependencies without adding the runner's site-packages path.
        # Review (PR 1256): Harbor's LiteLLM dependency supplies pydantic-settings;
        # all three adapters load in the pinned Harbor-only dependency closure.
        (plugin_root / "ge_core").symlink_to(
            source_path.parent, target_is_directory=True
        )

        plugin_path = plugin_root / f"{_PLUGIN_MODULE}.py"
        self._write_private_file(plugin_path, source)
        if (
            hashlib.sha256(plugin_path.read_bytes()).hexdigest()
            != _PLUGIN_SOURCE_SHA256
        ):
            raise RuntimeError("copied Harbor plugin shim failed digest verification")
        self._write_private_file(state_root / _PLUGIN_STATE_FILE, os.urandom(32))
        state_identity = state_root.stat()
        handoff = job_dir / _EVIDENCE_HANDOFF_FILE
        handoff.unlink(missing_ok=True)
        self._write_private_file(
            handoff,
            (
                json.dumps(
                    {
                        "format": LOCAL_HANDOFF_FORMAT,
                        "platform_job_id": str(job_id),
                        "launch_nonce": run_id,
                        "state_name": state_root.name,
                        "state_device": state_identity.st_dev,
                        "state_inode": state_identity.st_ino,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
                + "\n"
            ).encode(),
        )
        return plugin_root.resolve(), state_root.resolve()

    @staticmethod
    def _write_private_file(path: Path, payload: bytes) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                descriptor = -1
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            if descriptor >= 0:
                os.close(descriptor)

    def _record_failure_log_start(self, job_dir: Path) -> None:
        log = job_dir / _LOG_FILE
        flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
        flags |= getattr(os, "O_CLOEXEC", 0)
        try:
            descriptor = os.open(log, flags)
        except FileNotFoundError:
            offset = 0
        except OSError:
            offset = -1
        else:
            try:
                metadata = os.fstat(descriptor)
                if (
                    not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_uid != os.geteuid()
                    or metadata.st_nlink != 1
                ):
                    offset = -1
                else:
                    offset = metadata.st_size
            finally:
                os.close(descriptor)

        path = job_dir / _FAILURE_LOG_START_FILE
        staged = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        self._write_private_file(staged, str(offset).encode("ascii"))
        os.replace(staged, path)

    def _child_env(
        self,
        spec: JobSpec,
        job_dir: Path | None = None,
        *,
        plugin_root: Path | None = None,
    ) -> dict[str, str]:
        """The non-secret environment inherited by the Harbor process.

        1. the frozen PATH plus Docker client daemon/context settings
        2. spec.extra_env       -- the two reviewed selector values
        3. HOME                 -- only for a worker user with no home (the hosted
                                   container): a per-job directory the runner owns

        **Layer 1 is fixed, not inherited-host-minus-a-denylist.** Harbor
        resolves `${VAR}` in contributor-controlled agent/MCP, verifier, and
        solution environment stanzas directly from this process environment.
        A denylist protects only names somebody remembered; an allowlist makes
        AWS, GitHub, database, SSH-agent, platform, and provider secrets absent
        by default. Harbor then reports a missing interpolation by variable
        name and exits before task execution, without ever receiving its value.
        The sole host-control exception is Docker's daemon/context and TLS path
        surface: Harbor itself must inherit those values to launch against the
        same provider the liveness probe observes. A task can interpolate these
        endpoint/path strings, so the allowlist excludes every Docker variable
        that is not required to select or authenticate that client context.

        `extra_env` is the intentional selector channel persisted as `job_env`.
        It is not merged arbitrarily: only the exact name/value pairs in the
        shared RewardKit selector registry have reviewed consumers. The API
        checks that surface and this last boundary repeats it so direct
        `JobSpec` construction or a raw queue insert cannot turn PATH, loader,
        shell, Docker, proxy, TLS, home, credential-file variables, or opaque
        credential text into host process control. Provider variables enter
        only through the role-scoped channels below.

        Provider credentials are deliberately absent here. Harbor resolves
        contributor-controlled ``[environment.env]`` and ``[verifier.env]``
        from this process environment, so putting either role here lets a task
        copy an agent token into its verifier or a judge token into its agent.
        `_credential_channels` delivers them through Harbor's distinct
        agent/verifier configuration instead.
        """
        _, env = self._runtime()
        # Selector VALUES are reviewed once, at submit (ge_api.services.job_env);
        # the runner injects them as given so a runner image never lags the
        # API's table (principal ruling, 2026-09-03). Names stay fixed.
        refused = sorted(
            name
            for name, value in spec.extra_env.items()
            if name not in JOB_ENV_SELECTOR_NAMES or _credential_bearing(value)
        )
        if refused:
            names = ", ".join(refused)
            raise UnsafeJobEnvironment(
                f"job environment contains unsupported or credential-bearing "
                f"entries: {names}; only per-job selectors are injected at "
                "runtime; register credentials in the vault"
            )
        env.update(spec.extra_env)
        # Harbor resolves `[environment.env]` from this env before any override. No
        # per-task grant, by design: a declaring section gets the submitter's own token,
        # the trust their judge credential already has, as the Settings add form says.
        env.update(
            {
                item.var: spec.task_secrets[item.var]
                for item in job_required_host_vars(spec.harbor_job_config)
                if item.section == "environment" and item.var in spec.task_secrets
            }
        )
        if self._assume_egress_kernel_support:
            env["GE_HARBOR_EGRESS_KERNEL_SUPPORT"] = "assumed"
        env.update({k: str(v) for k, v in self._container_limits.items() if v})
        if plugin_root is not None:
            env["PYTHONPATH"] = str(plugin_root)
        if job_dir is not None and not _has_home():
            # Harbor expands `~/.cache/harbor` on import; a HOME-less user crashes it.
            home = job_dir / ".home"
            home.mkdir(mode=0o700, parents=True, exist_ok=True)
            env["HOME"] = str(home)
        return env

    def _credential_channels(
        self, spec: JobSpec, job_dir: Path
    ) -> tuple[RoleCredentialChannel, RoleCredentialChannel]:
        """Return Harbor agent/verifier overrides without an ambient secret.

        A platform virtual key is scoped to the run and may serve both phases.
        A BYO role then applies only to its own phase, including its `unset`
        requirements, so an agent subscription never reaches the verifier and
        a judge credential never reaches the contributed agent container.
        Unsets travel beside values in the private channel. The supervisor
        removes those contributed task-level keys before applying this role's
        values, so absence is real and no empty credential-shaped value enters
        Harbor's persisted config, scrubber, or downstream consumer.
        """
        agent_kwargs: dict[str, Any] = {}
        per_agent: dict[str, dict[str, Any]] = {}
        if spec.gateway_runtime is not None:
            if spec.credential is not None:
                raise UnsafeModelRoute(
                    "a platform gateway run cannot also carry an agent credential"
                )
            channel, gateway_model = self._gateway_delivery(spec)
            platform_env = spec.gateway_runtime.as_env()
            # An agent-less config (the batch regrade) gets no agent channel.
            agent_platform_env = (
                spec.gateway_runtime.as_env(channel) if channel is not None else {}
            )
            if channel is not None and gateway_model is not None:
                agent_kwargs = channel.agent_kwargs_for(
                    base_url=spec.gateway_runtime.base_url,
                    gateway_model=gateway_model,
                )
                per_agent = self._compaction_values(spec, channel, gateway_model)
        elif spec.litellm_key:
            platform_env = {
                "OPENAI_API_KEY": spec.litellm_key,
                "LITELLM_KEY": spec.litellm_key,
            }
        else:
            platform_env = {}
        if spec.gateway_runtime is None:
            agent_platform_env = platform_env
        agent_env = dict(agent_platform_env)
        verifier_env = dict(platform_env)
        _judge_on_gateway = _judge_on_agent_gateway(spec)
        if _judge_on_gateway and spec.judge_credential is not None:
            # Applying it would replace the gateway environment and spend
            # outside the gateway's accounting (CodeRabbit, PR 431).
            raise UnsafeModelRoute(
                "a gateway-routed judge must not carry a separate credential"
            )
        if _judge_on_gateway and spec.gateway_runtime is not None:
            # RewardKit's judge is LiteLLM-based and reaches the gateway alias
            # through OPENAI_BASE_URL, even when the agent speaks Anthropic.
            verifier_env = gateway_protocol_definition(
                GatewayProtocol.OPENAI_COMPATIBLE
            ).runtime_env(
                key=spec.gateway_runtime.key, base_url=spec.gateway_runtime.base_url
            )
        if spec.judge_gateway_runtime is not None:
            # Uncapped like every route key (review, PR 1703): a cap needs a measured
            # reason and the owner's yes. This key is per job and model, revoked when
            # the job ends; before it, an OpenRouter-key judge put the raw key here.
            if spec.judge_credential is not None:
                raise UnsafeModelRoute(
                    "a judge spending a saved key on the gateway must not carry it"
                )
            verifier_env = gateway_protocol_definition(
                GatewayProtocol.OPENAI_COMPATIBLE
            ).runtime_env(
                key=spec.judge_gateway_runtime.key,
                base_url=spec.judge_gateway_runtime.base_url,
            )
        agent_unset: frozenset[str] = frozenset()
        verifier_unset: frozenset[str] = frozenset()
        if spec.credential is not None:
            agent_env = spec.credential.apply({} if spec.gateway_runtime else agent_env)
            agent_unset = spec.credential.unset
            agent_env = self._materialise_agent_credential_files(agent_env, job_dir)
        if spec.model_route is not None:
            runtime = spec.model_route.runtime
            if runtime.api_key_env not in agent_env:
                raise UnsafeModelRoute(
                    "model route credential materialization does not contain "
                    "its API key"
                )
            agent_env[runtime.base_url_env] = runtime.base_url
            upstream = provider_upstream(spec.model_route.provider)
            if upstream is not None:
                # LiteLLM 1.100.4 applies this flag for anthropic/* and drops it
                # for openrouter/qwen and openrouter/google. The wire fix is that hook.
                needing = {
                    target.harbor_model_name: points
                    for target in spec.model_route.targets
                    if (
                        points := upstream.cache_control_points(
                            target.provider_model_id,
                            cache_write_price=target.price.input_cache_write_usd_per_token,
                        )
                    )
                    is not None
                }
                if needing:
                    agent_env[PROMPT_CACHE_MODELS_ENV] = json.dumps(needing)
        if spec.judge_credential is not None:
            verifier_env = spec.judge_credential.apply(
                {} if spec.gateway_runtime else verifier_env
            )
            verifier_unset = spec.judge_credential.unset
        # The selected judge always reaches the verifier; a name the task requires
        # that nothing supplies gets a saved task secret, else empty for a judge name.
        verifier_env.update(
            {k: v for k, v in spec.extra_env.items() if k in JOB_ENV_SELECTOR_NAMES}
        )
        # An API judge names its model in REWARDKIT_JUDGE; a grader that needs
        # REWARDKIT_MODEL too gets the same value, which Reward Kit accepts or ignores.
        fill = api_judge_model_fill(
            verifier_env.get("REWARDKIT_JUDGE"), verifier_env.get("REWARDKIT_MODEL")
        )
        if fill is not None:
            verifier_env["REWARDKIT_MODEL"] = fill
        # A bare drop-params keeps API judges that reject `reasoning_effort` working,
        # and the minimum makes the grader hold its CLI judge to the pinned release.
        verifier_env["LITELLM_DROP_PARAMS"] = "true"
        verifier_env.update(judge_minimum_env(verifier_env.get("REWARDKIT_JUDGE", "")))
        fills, blank = verifier_fills(
            job_required_host_vars(spec.harbor_job_config),
            verifier_env,
            spec.task_secrets,
        )
        verifier_env.update(fills)
        # A CLI that replaces its own binary would run a release other than the one
        # recorded, so each agent and every CLI judge carries its update switch.
        for agent in spec.harbor_job_config.get("agents") or ():
            name = agent.get("name") if isinstance(agent, dict) else None
            if isinstance(name, str) and (switch := UPDATE_OFF.get(name)):
                own = per_agent.setdefault(name, {})
                own["env"] = {**own.get("env", {}), **switch}
        for switch in UPDATE_OFF.values():
            verifier_env.update(switch)
        return (
            RoleCredentialChannel(
                env=agent_env,
                unset=agent_unset,
                kwargs=agent_kwargs,
                per_agent=per_agent,
            ),
            RoleCredentialChannel(env=verifier_env, unset=verifier_unset, blank=blank),
        )

    @staticmethod
    def _service_channel(verifier: RoleCredentialChannel) -> RoleCredentialChannel:
        """The judge slice of *verifier*, for the task's own Compose services."""
        # Review (PR 1303): filtered by name, so a task writing `OPENAI_API_KEY =
        # "${HF_TOKEN}"` sends that token to its own service. Its author chose that and
        # its verifier holds the same value, so no boundary is crossed.
        return RoleCredentialChannel(
            env={k: v for k, v in verifier.env.items() if k in SERVICE_CHANNEL_NAMES}
        )

    @staticmethod
    def _compaction_values(
        spec: JobSpec, channel: GatewayChannel, gateway_model: str
    ) -> dict[str, dict[str, Any]]:
        """Each agent entry's own compaction env and kwargs, filled from the frozen
        ``gateway_compaction`` settings; none when the runtime carries no window."""
        runtime = spec.gateway_runtime
        frozen = spec.harbor_job_config.get("gateway_compaction")
        if runtime is None or runtime.context_length is None or frozen is None:
            return {}
        if not isinstance(frozen, dict):
            raise UnsafeModelRoute("frozen gateway compaction is not a mapping")
        values: dict[str, dict[str, Any]] = {}
        for name, setting in frozen.items():
            if not isinstance(setting, dict):
                raise UnsafeModelRoute(
                    f"frozen gateway compaction for {name} is invalid"
                )
            try:
                env, kwargs = CompactionSetting.from_mapping(setting).filled(
                    runtime.context_length,
                    base_url=channel.endpoint(runtime.base_url),
                    gateway_model=gateway_model,
                )
            except (TypeError, ValueError) as exc:
                raise UnsafeModelRoute(
                    f"frozen gateway compaction for {name} is invalid: {exc}"
                ) from exc
            values[name] = {"env": env, "kwargs": kwargs}
        return values

    @staticmethod
    def _gateway_delivery(spec: JobSpec) -> tuple[GatewayChannel | None, str | None]:
        """Resolve the one channel every gateway agent entry shares: the frozen
        ``gateway_channel`` (233b) wins; a legacy manifest re-derives and logs."""
        entries = spec.harbor_job_config.get("agents") or []
        checks = spec.harbor_job_config.get(CHECKS_CONFIG_KEY)
        if isinstance(checks, dict):
            # A Harbor checks job's nop and oracle call no model; its checker does.
            entries = [{"name": checks.get("agent"), "model_name": checks.get("model")}]
        if not isinstance(entries, list):
            raise UnsafeModelRoute("gateway job agents is not a list")
        frozen = spec.harbor_job_config.get("gateway_channel")
        frozen_channel: GatewayChannel | None = None
        if frozen is not None:
            if not isinstance(frozen, dict):
                raise UnsafeModelRoute("frozen gateway channel is not a mapping")
            try:
                frozen_channel = GatewayChannel.from_mapping(frozen)
            except (KeyError, TypeError, ValueError) as exc:
                raise UnsafeModelRoute(
                    f"frozen gateway channel is invalid: {exc}"
                ) from exc
        channels: set[GatewayChannel] = set()
        models: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                raise UnsafeModelRoute("gateway job agent entry has no name")
            if frozen_channel is not None:
                channel = frozen_channel
            else:
                logger.warning(
                    "gateway channel for %s not frozen in manifest; re-deriving "
                    "from this runner's own registry (legacy job)",
                    entry["name"],
                )
                try:
                    channel = gateway_channel_for(entry["name"])
                except ValueError as exc:
                    raise UnsafeModelRoute(str(exc)) from exc
            model = entry.get("model_name")
            if not isinstance(model, str) or not model:
                raise UnsafeModelRoute(f"{entry['name']} gateway entry has no model")
            prefix = channel.harbor_model_prefix
            gateway_model = (
                model.removeprefix(f"{prefix}/") if prefix is not None else model
            )
            # An own-key model is held to its provider row's shape, as submit holds it.
            own_key = litellm_byok_provider_for_model(gateway_model)
            reviewed = (
                is_platform_gateway_model(gateway_model)
                or names_self_hosted_model(gateway_model)
                or (
                    own_key is not None
                    and own_key.admits_model(
                        gateway_model.removeprefix(f"{own_key.harbor_model_prefix}/")
                    )
                )
            )
            if not reviewed or channel.harbor_model(gateway_model) != model:
                raise UnsafeModelRoute(
                    f"{entry['name']} model {model} does not fit its gateway channel"
                )
            channels.add(channel)
            models.add(gateway_model)
        if not entries:
            return None, None
        if len(channels) != 1 or len(models) != 1:
            raise UnsafeModelRoute(
                "one platform gateway job must use one delivery channel and model"
            )
        return next(iter(channels)), next(iter(models))

    def _materialise_agent_credential_files(
        self, env: dict[str, str], job_dir: Path
    ) -> dict[str, str]:
        """Write files required by an agent-side credential.

        Two Harbor agents take their OAuth credential as a *file* rather than a
        variable, and for both of them leaving it to Harbor's own fallback
        would mean the runner reading the operator's home directory -- the
        backdoor this vault exists to close, and worse than a backdoor because
        it silently ignores which user submitted the job.

          * `codex` resolves `CODEX_AUTH_JSON_PATH`, or `CODEX_FORCE_AUTH_JSON`
            falling back to `~/.codex/auth.json` (codex.py:1301-1322).
          * `antigravity-cli` resolves `AGY_AUTH_JSON_PATH`, or
            `AGY_FORCE_AUTH_JSON` falling back to
            `~/.gemini/antigravity-cli/antigravity-oauth-token`
            (antigravity_cli.py:183-214). Its `install()` then uploads the file
            into the trial container, chmods it 0600 there, and scrubs it again
            after the run -- so this file is the only copy the platform holds.

        So the blob travels as an env value and lands here as a 0600 file
        inside the job directory, which already holds `job.yaml` and Harbor's
        output. This is the one place the platform writes credential material
        to disk, and it is a deliberate exception to "never persisted in
        plaintext": Harbor's interface requires a path, and the alternative is
        an unusable agent. It is scoped to one job, owner-readable only, and
        **`discard_secrets` destroys it when the job reaches a terminal state**
        -- the worker calls that from `poll`, which is what makes the lifetime
        real rather than asserted. Without it every finished run would leave a
        live OAuth bundle on disk forever.

        There is deliberately no "already set, leave it alone" branch. An
        inherited `*_AUTH_JSON_PATH` is not a caller's choice, it is the
        operator's shell leaking into somebody else's run -- `env_for` unsets
        both for exactly that reason, and honouring one here would reinstate
        the hole one layer down.
        """
        composed = dict(env)
        for credential_file in AGENT_CREDENTIAL_FILES:
            blob = env.get(credential_file.blob_env)
            if not blob:
                continue
            secrets_dir = job_dir / _SECRETS_SUBDIR
            secrets_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(secrets_dir, 0o700)  # mkdir's mode is masked by the umask
            path = secrets_dir / credential_file.filename
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(blob)
            # The agent consumes the owner-only file. Do not also expose the
            # raw or base64 bundle as agent variables when the narrower path is
            # sufficient. The verifier receives its own role's inline material.
            for name in credential_file.superseded_env:
                composed.pop(name, None)
            composed[credential_file.path_env] = str(path)
        return composed

    @staticmethod
    def _write_channel(path: Path, channel: RoleCredentialChannel) -> Path | None:
        """Stage one owner-only role contract for the launch supervisor.

        The supervisor reads and unlinks a role channel before Harbor starts, and
        the service channel when Harbor exits. Values and deletion names do not
        enter argv, ambient environment, ``job.yaml``, or the log.
        """
        if not channel:
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(channel.to_payload(), handle)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return path

    def discard_secrets(self, job_id: UUID) -> EvidenceCleanupResult:
        """Destroy credentials and advance bounded evidence GC for *job_id*.

        The typed result lets the worker distinguish useful bounded progress
        from zero-progress or provider-blocked retries without widening
        ``JobRunner``.

        Called by the worker when a job reaches a terminal state. Idempotent,
        but deliberately refuses while Harbor is active or its identity is
        unknown: deleting a credential is not cleanup if an orphan still needs
        it, and a terminal transition would permit a duplicate retry.

        The failure this exists to prevent is quiet accumulation. Nothing else
        removes `LocalHarborRunner`'s job directories -- `grep -rn rmtree` finds
        cleanup only for gate bundles and the apex adapter -- so without this
        the data directory grows one live OAuth bundle per file-credential run
        (`_AGENT_CREDENTIAL_FILES`: codex, antigravity-cli) forever,
        and the docstring above would be asserting a lifetime nobody
        implemented.
        """
        state = self._runtime_state_sync(job_id)
        if state is RuntimeState.ACTIVE:
            raise UnsafeRuntimeState(f"job {job_id} runtime is active")
        if state is RuntimeState.UNKNOWN:
            raise UnsafeRuntimeState(f"job {job_id} runtime identity is unknown")
        secrets_dir = self.job_dir(job_id) / _SECRETS_SUBDIR
        if secrets_dir.exists() or secrets_dir.is_symlink():
            if secrets_dir.is_symlink() or not secrets_dir.is_dir():
                secrets_dir.unlink()
            else:
                shutil.rmtree(secrets_dir)
            if secrets_dir.exists() or secrets_dir.is_symlink():
                raise OSError(f"credential directory still exists for job {job_id}")
        cleanup = self._discard_inert_evidence(job_id)
        if cleanup.complete:
            (self.job_dir(job_id) / _EVIDENCE_HANDOFF_FILE).unlink(missing_ok=True)
        return cleanup

    def _discard_inert_evidence(self, job_id: UUID) -> EvidenceCleanupResult:
        """Advance one bounded GC pass after every deterministic session is absent."""
        evidence_dir = self.job_dir(job_id) / _EVIDENCE_SUBDIR
        output_dir = self._harbor_output_dir(job_id)
        if not evidence_dir.exists() and not evidence_dir.is_symlink():
            return EvidenceCleanupResult(complete=True, progressed=False)
        if evidence_dir.is_symlink() or not evidence_dir.is_dir():
            return EvidenceCleanupResult(complete=False, progressed=False)
        if output_dir.is_symlink():
            return EvidenceCleanupResult(
                complete=False, progressed=False, provider_blocked=True
            )
        trials = (
            list(islice(output_dir.iterdir(), 8_193)) if output_dir.is_dir() else []
        )
        if len(trials) > 8_192 or any(path.is_symlink() for path in trials):
            return EvidenceCleanupResult(
                complete=False, progressed=False, provider_blocked=True
            )
        trial_names = tuple(path.name for path in trials if path.is_dir())
        state_roots = list(islice(evidence_dir.iterdir(), 65))
        complete = len(state_roots) <= 64
        progressed = False
        provider_blocked = False
        for state_root in state_roots[:64]:
            if (
                not state_root.name.startswith(".harbor-state-")
                or state_root.is_symlink()
                or not state_root.is_dir()
            ):
                complete = False
                continue
            state_result = gc_plugin_state_pass(state_root, trial_names)
            complete &= state_result.complete
            progressed |= state_result.progressed
            provider_blocked |= state_result.provider_blocked
        if evidence_dir.exists():
            try:
                evidence_dir.rmdir()
            except OSError:
                complete = False
            else:
                progressed = True
        return EvidenceCleanupResult(
            complete=complete,
            progressed=progressed,
            provider_blocked=provider_blocked,
        )

    def _discard_orphaned_secrets_before_submit(self, job_id: UUID) -> None:
        """Detach stale launch material without racing a live supervisor.

        The durable queue serializes claims for one job, so a second submit is
        a retry after the previous lease was reclaimed, never a concurrent
        launch. A hard kill can nevertheless leave the fixed-name role channel
        files behind before the supervisor consumes them. Their ``O_EXCL``
        creation would then turn the first real retry into another failed
        attempt.

        Refuse if the persisted supervisor is still alive. Otherwise atomically
        rename the exact job-local secrets directory before deleting it, so new
        channels never overlap cleanup. Stale bytes are neither opened nor
        included in an error.
        """
        secrets_dir = self.job_dir(job_id) / _SECRETS_SUBDIR
        if not secrets_dir.exists() and not secrets_dir.is_symlink():
            return

        handle = self.read_handle(job_id)
        if (
            handle is not None
            and handle.status is RunStatus.RUNNING
            and handle.external_ref is not None
        ):
            try:
                supervisor_pid = int(handle.external_ref)
            except ValueError as exc:
                raise RuntimeError(
                    f"job {job_id} has an unreadable live supervisor reference"
                ) from exc
            if _pid_alive(supervisor_pid):
                raise RuntimeError(f"job {job_id} already has a live Harbor supervisor")

        orphan = secrets_dir.with_name(f".{_SECRETS_SUBDIR}.orphan-{uuid4().hex}")
        os.replace(secrets_dir, orphan)
        try:
            if orphan.is_symlink() or not orphan.is_dir():
                orphan.unlink()
            else:
                shutil.rmtree(orphan)
        except BaseException:
            # Preserve the original name when cleanup itself fails. The next
            # retry can make the same safe decision instead of accumulating an
            # untracked credential directory under a quarantine name.
            with contextlib.suppress(OSError):
                os.replace(orphan, secrets_dir)
            raise

    def _stage_frozen_images(self, spec: JobSpec) -> None:
        """Docker lane: the daemon must hold every image the job froze at
        submit, staged by its pinned digest, never by a bare tag."""
        images = frozen_images(spec.environment_kwargs)
        if not images:
            return
        if "source_build_images" in spec.environment_kwargs and (
            helper := images.get(sidecar_local_name())
        ):
            images[sidecar_local_name(asyncio.run(default_docker_platform()))] = helper
        staged = stage_local_images(
            images,
            registry_host=self._source_build_gcp_registry_host,
            registry_token_path=self._source_build_registry_token_path,
        )
        if staged:
            logger.info(
                "job %s staged %d image(s) from the registry", spec.job_id, len(staged)
            )

    def _submit_sync(self, spec: JobSpec) -> RunHandle:
        """Start this job's launch supervisor and return its run handle."""
        # Freeze the executable and bootstrap environment before reading any
        # contributor-controlled job fields. Neither resolution input comes
        # from `spec`, and later ambient PATH changes cannot alter this runner.
        harbor_bin, _ = self._runtime()
        self._stage_frozen_images(spec)
        job_dir = self.job_dir(spec.job_id)
        runtime_state_path = self._prepare_runtime_for_submit(spec.job_id)
        build_state = self._work_dir / ".image-builds" / str(spec.job_id)
        if build_state.exists():
            asyncio.run(cleanup_image_builds(build_state))
        self._discard_orphaned_secrets_before_submit(spec.job_id)
        prior_cleanup = self._discard_inert_evidence(spec.job_id)
        if not prior_cleanup.complete:
            raise EvidenceCleanupIncomplete(prior_cleanup)
        job_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        # An existing retry directory may have been created under a permissive
        # umask by an older worker. Tighten it before job.yaml, runtime links,
        # or role-channel material can appear beneath it.
        os.chmod(job_dir, 0o700)
        self._record_failure_log_start(job_dir)
        run_id = str(uuid4())
        plugin_root, plugin_state = self._prepare_harbor_plugin(
            job_dir, spec.job_id, run_id
        )
        (job_dir / _CONFIG_FILE).write_text(
            yaml.safe_dump(self._render_config(spec), sort_keys=True)
        )
        (job_dir / _EXIT_CODE_FILE).unlink(missing_ok=True)
        (job_dir / _CANCEL_REQUESTED_FILE).unlink(missing_ok=True)
        try:
            agent_env, verifier_env = self._credential_channels(spec, job_dir)
            secrets_dir = job_dir / _SECRETS_SUBDIR
            agent_channel = self._write_channel(
                secrets_dir / _AGENT_CHANNEL_FILE, agent_env
            )
            verifier_channel = self._write_channel(
                secrets_dir / _VERIFIER_CHANNEL_FILE, verifier_env
            )
            service_channel = self._write_channel(
                secrets_dir / _SERVICE_CHANNEL_FILE, self._service_channel(verifier_env)
            )
        except BaseException:
            try:
                self.discard_secrets(spec.job_id)
            except Exception:  # noqa: BLE001 -- preserve the launch root cause
                logger.exception(
                    "credential cleanup also failed for job %s", spec.job_id
                )
            raise

        # `--yes` because there is nobody at this terminal. A task whose
        # `[environment.env]`, `[verifier.env]` or -- under the oracle agent --
        # `[solution.env]` *interpolates a host variable* (`${VAR}` or
        # `${VAR:-default}`) makes `harbor run` print the variable list and ask
        # "Proceed? (Y/n)". We start the child with stdin on /dev/null, so the
        # read returns EOF, harbor aborts, and the job fails as `harbor exited
        # 1` with a log nobody would connect to a prompt (found running ticket
        # 015's first gate rung).
        #
        # **The trigger is the interpolation, not the table.** A task with an
        # empty `[verifier.env]` never prompts -- harbor builds its list from
        # `get_required_host_vars` and returns early when it is empty
        # (`cli/jobs.py`). Every apex task prompts because its `[verifier.env]`
        # threads eight `${VAR:-}` host reads; `ge/gate-probe` declares the
        # table and does not, so it runs clean without this flag. Worth stating
        # precisely: "any task with a `[verifier.env]` block" sends the next
        # person hunting a bug in a run that was fine (t014 caught the
        # imprecision and verified both halves).
        #
        # Auto-confirming is not skipping the check. The prompt asks whether
        # this run may read the host environment, and that consent was given at
        # submit time by the operator who queued the job into a worker they
        # configured with those credentials. Harbor still errors outright on a
        # variable a task requires with no default that the environment does
        # not have (`missing`, above the confirm branch in its own CLI), and
        # `--yes` does not touch that. Note the narrowness of that guarantee:
        # `${VAR:-}` carries a default, so it is never "missing" -- which is
        # why the prompt, not the error, was the only gate here, and why
        # finding 10 in ticket 015 asks for an allowlist rather than a prompt.
        process: subprocess.Popen[bytes] | None = None
        try:
            # Publish before Popen. A SIGKILL between spawn and handle.json can
            # otherwise leave a delayed supervisor with no durable trace and
            # let lease recovery launch a second paid run. Each later stage
            # must claim this exact nonce before it can spawn its child.
            write_launch_intent(runtime_state_path, run_id)
            command = [
                sys.executable,
                "-m",
                "ge_core.harbor_process",
                "--harbor-bin",
                harbor_bin,
                "--config",
                _CONFIG_FILE,
                "--runtime-config",
                _RUNTIME_CONFIG_FILE,
                "--runtime-state",
                str(runtime_state_path),
                "--runtime-id",
                run_id,
                "--job-id",
                str(spec.job_id),
                "--recovery-handle",
                str(self._handle_path(spec.job_id)),
                "--output-dir",
                str(self._harbor_output_dir(spec.job_id)),
                "--log",
                _LOG_FILE,
                "--exit-code",
                _EXIT_CODE_FILE,
                "--plugin",
                _PLUGIN_IMPORT_PATH,
                "--plugin-state",
                str(plugin_state),
            ]
            if agent_channel is not None:
                command.extend(("--agent-channel", str(agent_channel)))
            if verifier_channel is not None:
                command.extend(("--verifier-channel", str(verifier_channel)))
            if service_channel is not None:
                command.extend(("--service-channel", str(service_channel)))
            child_env = self._child_env(spec, job_dir, plugin_root=plugin_root)
            if service_channel is not None:
                # Harbor inherits this; it holds the path, never a value.
                child_env[SERVICE_CHANNEL_PATH_ENV] = str(service_channel)
            with self._submission_gate:
                if spec.job_id in self._rolled_back_submissions:
                    raise RuntimeError("submission was rolled back before launch")
                process = subprocess.Popen(
                    command,
                    cwd=job_dir,
                    env=child_env,
                    # Own session: the job outlives the API process that started it.
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )

                handle = RunHandle(
                    job_id=spec.job_id,
                    status=RunStatus.RUNNING,
                    external_ref=str(process.pid),
                    output_dir=self._harbor_output_dir(spec.job_id),
                    started_at=datetime.now(UTC),
                )
                self._write_handle(handle)
                with self._waiter_lock:
                    self._watched_supervisors[spec.job_id] = process.pid
                try:
                    threading.Thread(
                        target=self._await_supervisor,
                        args=(process, spec.job_id),
                        name=f"supervisor-{spec.job_id}",
                        daemon=True,
                    ).start()
                except BaseException:
                    with self._waiter_lock:
                        if self._watched_supervisors.get(spec.job_id) == process.pid:
                            del self._watched_supervisors[spec.job_id]
                    raise
            return handle
        except BaseException:
            # No durable handle means the worker will retry. Do not leave a
            # supervisor (or its Harbor child) spending in the background, and
            # do not leave fixed-name channel files that make every retry fail.
            if process is not None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(os.getpgid(process.pid), signal.SIGTERM)
                # The trusted supervisor owns Harbor's separate process group.
                # Its TERM path is the acknowledgement protocol: it gives the
                # whole Harbor tree a bounded grace period, SIGKILLs survivors,
                # reaps the leader, removes transient credential material, and
                # durably publishes the signal exit code before exiting.  Do
                # not put the same timeout around this wait and kill the
                # supervisor at its deadline; that can orphan Harbor's group
                # immediately before the supervisor performs its final KILL.
                process.wait()
            # Only the launcher-owned pre-spawn state is safe to abandon here.
            # If the supervisor claimed it, a separately-sessioned runtime may
            # already exist and stale resolution must fence it instead.
            abandon_launch_intent(runtime_state_path, run_id)
            try:
                self.discard_secrets(spec.job_id)
            except Exception:  # noqa: BLE001 -- preserve the launch root cause
                logger.exception(
                    "credential cleanup also failed for job %s", spec.job_id
                )
            raise

    def _await_supervisor(self, process: subprocess.Popen[bytes], job_id: UUID) -> None:
        """Reap the supervisor when it exits, then tell the worker its job ended."""
        try:
            process.wait()
        finally:
            with self._waiter_lock:
                if self._watched_supervisors.get(job_id) == process.pid:
                    del self._watched_supervisors[job_id]
        callback = self.on_supervisor_exit
        if callback is not None:
            callback(job_id)

    def _await_adopted_supervisor(
        self,
        wait_exit: Callable[[], None],
        close_wait: Callable[[], None],
        pid: int,
        job_id: UUID,
    ) -> None:
        """Block on an adopted process's kernel exit event, then wake its job."""
        try:
            wait_exit()
            if pid > 0:
                with contextlib.suppress(ChildProcessError, PermissionError):
                    os.waitpid(pid, os.WNOHANG)
        finally:
            close_wait()
            with self._waiter_lock:
                if self._watched_supervisors.get(job_id) == pid:
                    del self._watched_supervisors[job_id]
        callback = self.on_supervisor_exit
        if callback is not None:
            callback(job_id)

    def exited(self, job_id: UUID) -> bool:
        """The job's supervisor published its exit code, or died without one: a kill
        leaves no file, and a restarted worker no longer waits on the child."""
        if (self.job_dir(job_id) / _EXIT_CODE_FILE).exists():
            return True
        # Review note: a reused pid reads as alive, as every `_pid_alive` here has.
        # It takes a kill with no exit file, a worker restart and a pid reused while the
        # job waits, on the development lane.
        handle = self.read_handle(job_id)
        return bool(
            handle and handle.external_ref and not _pid_alive(int(handle.external_ref))
        )

    def _runtime_group_holding(self, job_id: UUID) -> bool:
        """True when a valid `RuntimeRecord` group still exists in the kernel (`0` on
        Linux, `EPERM` on macOS zombies) and its leader PID was not reused."""
        try:
            record = read_runtime_record(self.job_dir(job_id) / _RUNTIME_STATE_FILE)
        except (OSError, UnicodeError, ValueError):
            return False
        try:
            os.killpg(record.pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        except OSError:
            return False
        identity = process_start_identity(record.pid)
        return identity is None or identity == record.start_identity

    def _arm_runtime_member_waiter(self, job_id: UUID) -> bool:
        """Arm a kernel exit waiter on one non-zombie PID in *job_id*'s runtime group,
        checking start identity after arming without re-arming a PID already waited."""
        try:
            record = read_runtime_record(self.job_dir(job_id) / _RUNTIME_STATE_FILE)
        except (OSError, UnicodeError, ValueError):
            return False
        with self._waiter_lock:
            live_members = non_zombie_group_members(record.pgid)
            watched = self._watched_supervisors.get(job_id)
            if watched is not None and watched in live_members:
                return True
            waited = self._waited_runtime_pids.setdefault(job_id, set())
            candidates = [
                pid
                for pid in (
                    ([record.pid] if record.pid in live_members else [])
                    + [pid for pid in live_members if pid != record.pid]
                )
                if pid not in waited
            ]
            for candidate in candidates:
                expected = (
                    record.start_identity
                    if candidate == record.pid
                    else process_start_identity(candidate)
                )
                if expected is None:
                    waited.add(candidate)
                    continue
                try:
                    armed = _arm_pid_exit_wait(candidate)
                except OSError:
                    logger.warning(
                        "arming runtime exit waiter for job %s pid %d failed",
                        job_id,
                        candidate,
                        exc_info=True,
                    )
                    continue
                if armed is None:
                    waited.add(candidate)
                    continue
                wait_exit, close_wait = armed
                if process_start_identity(
                    candidate
                ) != expected or candidate not in non_zombie_group_members(record.pgid):
                    close_wait()
                    waited.add(candidate)
                    continue
                waited.add(candidate)
                self._watched_supervisors[job_id] = candidate
                try:
                    threading.Thread(
                        target=self._await_adopted_supervisor,
                        args=(wait_exit, close_wait, candidate, job_id),
                        name=f"runtime-adopted-{job_id}",
                        daemon=True,
                    ).start()
                except BaseException:
                    if self._watched_supervisors.get(job_id) == candidate:
                        del self._watched_supervisors[job_id]
                    close_wait()
                    raise
                return True
            if not waited:
                self._waited_runtime_pids.pop(job_id, None)
            return False

    def recheck_unwatchable_runtime(self, job_id: UUID) -> bool | None:
        """Probe an unwatchable runtime group: None if armed now, False while still
        held by zombies, or True once the group is gone."""
        if not self._runtime_group_holding(job_id):
            return True
        if self.on_supervisor_exit is not None and self._arm_runtime_member_waiter(
            job_id
        ):
            return None
        return not self._runtime_group_holding(job_id)

    def _watch_surviving_runtime(
        self, job_id: UUID, *, supervisor_exited: bool = False
    ) -> tuple[RuntimeState, datetime | None]:
        """Arm a runtime exit waiter or launch-intent deadline once the supervisor is
        gone; idempotent and safe to call twice for the same job."""
        state = self._runtime_state_sync(job_id, supervisor_exited=supervisor_exited)
        if state is RuntimeState.INACTIVE:
            return state, None
        supervisor_alive = False
        if not supervisor_exited:
            handle = self.read_handle(job_id)
            if handle is not None and handle.external_ref:
                with contextlib.suppress(ValueError):
                    supervisor_alive = _pid_alive(int(handle.external_ref))
        if supervisor_alive:
            return state, None
        job_dir = self.job_dir(job_id)
        if state is RuntimeState.UNKNOWN and not self._runtime_group_holding(job_id):
            if not any(job_dir.glob(f".{_RUNTIME_STATE_FILE}.*.tmp")):
                remaining = launch_intent_remaining(
                    job_dir / _RUNTIME_STATE_FILE,
                    timeout_seconds=self._launch_intent_timeout_seconds,
                )
                if remaining is not None:
                    if remaining <= 0:
                        return (
                            self._runtime_state_sync(
                                job_id, supervisor_exited=supervisor_exited
                            ),
                            None,
                        )
                    return state, datetime.now(UTC) + timedelta(seconds=remaining)
            return state, None
        if self.on_supervisor_exit is None:
            return state, None
        if self._arm_runtime_member_waiter(job_id):
            return state, None
        rechecked = self._runtime_state_sync(
            job_id, supervisor_exited=supervisor_exited
        )
        if rechecked is not RuntimeState.ACTIVE and not self._runtime_group_holding(
            job_id
        ):
            return rechecked, None
        logger.warning(
            "runtime group for job %s is active with no watchable non-zombie member; "
            "handing to retry_beside",
            job_id,
        )
        if (unwatchable := self.on_unwatchable_runtime) is not None:
            unwatchable(job_id)
        return rechecked, None

    def adopt_or_exited(self, job_id: UUID) -> bool:
        """True if *job_id*'s supervisor and runtime ended; else arm a kernel exit
        waiter (`pidfd_open` or `kqueue`) before the dead-pid check."""
        if (self.job_dir(job_id) / _EXIT_CODE_FILE).exists():
            return True
        if self.on_supervisor_exit is None:
            return (
                self.exited(job_id)
                and self._runtime_state_sync(job_id, supervisor_exited=True)
                is not RuntimeState.ACTIVE
                and not self._runtime_group_holding(job_id)
            )
        handle = self.read_handle(job_id)
        if handle is None or not handle.external_ref:
            runtime_path = self.job_dir(job_id) / _RUNTIME_STATE_FILE
            if not runtime_path.exists() and not runtime_path.is_symlink():
                return False
            state, _ = self._watch_surviving_runtime(job_id, supervisor_exited=True)
            return state is not RuntimeState.ACTIVE and not self._runtime_group_holding(
                job_id
            )
        try:
            pid = int(handle.external_ref)
        except ValueError:
            return False
        with self._waiter_lock:
            watched = self._watched_supervisors.get(job_id)
            if watched == pid and not self.exited(job_id):
                return False
            if watched is None:
                armed = _arm_pid_exit_wait(pid)
                if armed is not None:
                    wait_exit, close_wait = armed
                    if not self.exited(job_id):
                        self._watched_supervisors[job_id] = pid
                        try:
                            threading.Thread(
                                target=self._await_adopted_supervisor,
                                args=(wait_exit, close_wait, pid, job_id),
                                name=f"supervisor-adopted-{job_id}",
                                daemon=True,
                            ).start()
                        except BaseException:
                            if self._watched_supervisors.get(job_id) == pid:
                                del self._watched_supervisors[job_id]
                            close_wait()
                            raise
                        return False
                    close_wait()
        state, _ = self._watch_surviving_runtime(job_id, supervisor_exited=True)
        return state is not RuntimeState.ACTIVE and not self._runtime_group_holding(
            job_id
        )

    async def submit(self, spec: JobSpec) -> RunHandle:
        return await asyncio.to_thread(self._submit_sync, spec)

    async def submit_abandonable(self, spec: JobSpec) -> RunHandle:
        """Submit on a daemon thread that does not delay event-loop shutdown.

        Callers must invoke ``rollback_submission`` before abandoning this
        awaitable. The rollback gate ensures the worker can no longer launch a
        process; making the worker a daemon then lets a short-lived operator CLI
        exit even if earlier synchronous preparation remains blocked.
        """
        return await _run_daemon_call(
            lambda: self._submit_sync(spec),
            name=f"harbor-submit-{spec.job_id}",
        )

    def _rollback_submission_sync(self, job_id: UUID) -> RunHandle | None:
        """Fence a pending launch, returning the handle if launch won the race."""
        with self._submission_gate:
            self._rolled_back_submissions.add(job_id)
            return self.read_handle(job_id)

    async def rollback_submission(self, job_id: UUID) -> RunHandle | None:
        """Ensure a cancelled submission cannot later launch without a handle."""
        return await _run_daemon_call(
            lambda: self._rollback_submission_sync(job_id),
            name=f"harbor-rollback-{job_id}",
        )

    # -- status ----------------------------------------------------------

    def _handle_path(self, job_id: UUID) -> Path:
        return self.job_dir(job_id) / _HANDLE_FILE

    def _write_handle(self, handle: RunHandle) -> None:
        """Atomically publish a private handle independent of process umask."""
        path = self._handle_path(handle.job_id)
        staged = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        payload = json.dumps(
            handle.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        ).encode()
        if len(payload) > _MAX_HANDLE_BYTES:
            raise ValueError("durable handle exceeds the maximum size")

        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_NOFOLLOW", 0)
        descriptor = -1
        try:
            descriptor = os.open(staged, flags, 0o600)
            os.fchmod(descriptor, 0o600)
            before = os.fstat(descriptor)
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_uid != os.geteuid()
                or before.st_nlink != 1
                or stat.S_IMODE(before.st_mode) != 0o600
                or before.st_size != 0
            ):
                raise PermissionError("durable handle temp is not private")

            written = 0
            while written < len(payload):
                amount = os.write(descriptor, payload[written:])
                if amount <= 0:
                    raise OSError("durable handle write made no progress")
                written += amount
            os.fsync(descriptor)
            after = os.fstat(descriptor)
            if (
                (after.st_dev, after.st_ino, after.st_uid, after.st_nlink)
                != (before.st_dev, before.st_ino, before.st_uid, before.st_nlink)
                or not stat.S_ISREG(after.st_mode)
                or stat.S_IMODE(after.st_mode) != 0o600
                or after.st_size != len(payload)
            ):
                raise OSError("durable handle temp changed while it was written")
            os.close(descriptor)
            descriptor = -1

            staged_identity = staged.lstat()
            if (
                (staged_identity.st_dev, staged_identity.st_ino)
                != (after.st_dev, after.st_ino)
                or staged_identity.st_uid != os.geteuid()
                or staged_identity.st_nlink != 1
                or not stat.S_ISREG(staged_identity.st_mode)
                or stat.S_IMODE(staged_identity.st_mode) != 0o600
                or staged_identity.st_size != len(payload)
            ):
                raise OSError("durable handle temp identity changed before publication")

            os.replace(staged, path)
            directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            directory_flags |= getattr(os, "O_NOFOLLOW", 0)
            directory = os.open(path.parent, directory_flags)
            try:
                directory_identity = os.fstat(directory)
                if (
                    not stat.S_ISDIR(directory_identity.st_mode)
                    or directory_identity.st_uid != os.geteuid()
                ):
                    raise PermissionError("durable handle directory is not private")
                os.fsync(directory)
            finally:
                os.close(directory)
        except BaseException:
            staged.unlink(missing_ok=True)
            raise
        finally:
            if descriptor >= 0:
                os.close(descriptor)

    def read_handle(self, job_id: UUID) -> RunHandle | None:
        """Rehydrate a handle from disk. This is the resume path."""
        # 185: a writer may atomically replace the file between our stat and
        # read; that is a race to retry, not a corrupt handle to refuse.
        for attempt in range(3):
            try:
                return self._read_handle_once(job_id)
            except _HandleReplaced:
                if attempt == 2:
                    raise
        return None  # unreachable; keeps mypy's return analysis simple

    def _read_handle_once(self, job_id: UUID) -> RunHandle | None:
        path = self._handle_path(job_id)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(
                    "durable handle is not an owner-only regular file"
                ) from exc
            raise
        try:
            metadata = os.fstat(fd)
            mode = stat.S_IMODE(metadata.st_mode)
            # 185: name the failing predicate and the observed state -- a bare
            # "not owner-only" message gave no way to diagnose the xdist flake.
            if not stat.S_ISREG(metadata.st_mode):
                raise ValueError(
                    f"durable handle is not a regular file: mode={oct(mode)}"
                )
            if metadata.st_uid != os.geteuid():
                raise ValueError(
                    f"durable handle uid={metadata.st_uid} is not the "
                    f"owner uid={os.geteuid()}"
                )
            if metadata.st_nlink == 0:
                # Replaced between open and fstat: the old inode is unlinked.
                raise _HandleReplaced("durable handle replaced before it was read")
            if metadata.st_nlink != 1:
                raise ValueError(
                    f"durable handle has nlink={metadata.st_nlink}, want 1"
                )
            if mode not in (0o600, 0o644):
                raise ValueError(
                    f"durable handle has mode={oct(mode)}, want 0o600 or 0o644"
                )
            if metadata.st_size > _MAX_HANDLE_BYTES:
                raise ValueError(
                    f"durable handle size={metadata.st_size} exceeds "
                    f"{_MAX_HANDLE_BYTES}"
                )
            if mode == 0o644:
                # `_write_handle` before the durable handoff protocol used the
                # process umask and commonly produced 0644. Tighten only that
                # exact legacy mode, on the already-open owner-owned inode;
                # broader modes remain untrusted and nonlaunchable.
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "rb") as stream:
                fd = -1
                payload = stream.read(_MAX_HANDLE_BYTES + 1)
                after_read = os.fstat(stream.fileno())
            if (
                len(payload) > _MAX_HANDLE_BYTES
                or len(payload) != metadata.st_size
                or after_read.st_dev != metadata.st_dev
                or after_read.st_ino != metadata.st_ino
                or after_read.st_nlink != 1
                or after_read.st_size != metadata.st_size
            ):
                raise _HandleReplaced("durable handle changed while it was read")
            return RunHandle.model_validate_json(payload)
        finally:
            if fd >= 0:
                os.close(fd)

    def _status_sync(
        self, handle: RunHandle, *, supervisor_exited: bool = False
    ) -> RunHandle:
        """Read the receipt and runtime fences before classifying the supervisor."""
        persisted = self.read_handle(handle.job_id) or handle
        exit_code_path = self.job_dir(handle.job_id) / _EXIT_CODE_FILE
        if exit_code_path.exists():
            # The trusted supervisor writes this only after its Harbor group
            # has been reaped. It is stronger evidence than a supervisor PID,
            # which may still be a zombie until its parent reaps it.
            if persisted.status in (
                RunStatus.SUCCEEDED,
                RunStatus.FAILED,
                RunStatus.CANCELLED,
            ):
                self._retire_completed_runtime_record(handle.job_id)
                return persisted
            code = _read_exit_code(exit_code_path)
            cancellation_requested = (
                self.job_dir(handle.job_id) / _CANCEL_REQUESTED_FILE
            ).exists()
            if cancellation_requested and code == 128 + signal.SIGTERM:
                persisted.status = RunStatus.CANCELLED
            elif code == 0:
                persisted.status = RunStatus.SUCCEEDED
            else:
                persisted.status = RunStatus.FAILED
            persisted.finished_at = datetime.now(UTC)
            if persisted.status is RunStatus.FAILED:
                persisted.error = _failed_run_error(self.job_dir(handle.job_id), code)
            else:
                persisted.error = None
            self._write_handle(persisted)
            (self.job_dir(handle.job_id) / _FAILURE_LOG_START_FILE).unlink(
                missing_ok=True
            )
            self._retire_completed_runtime_record(handle.job_id)
            return persisted

        runtime_state, next_look_at = self._watch_surviving_runtime(
            handle.job_id, supervisor_exited=supervisor_exited
        )
        if runtime_state in (RuntimeState.ACTIVE, RuntimeState.UNKNOWN):
            return persisted.model_copy(
                update={
                    "status": RunStatus.RUNNING,
                    "finished_at": None,
                    "error": None,
                    "next_look_at": next_look_at,
                }
            )
        if persisted.status in (
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        ):
            self._retire_completed_runtime_record(handle.job_id)
            return persisted

        if (
            persisted.external_ref
            and not supervisor_exited
            and _pid_alive(int(persisted.external_ref))
        ):
            persisted.status = RunStatus.RUNNING
            return persisted

        # No exit code and no process: the child was killed before its wrapper
        # could record anything. Report it rather than leaving the job RUNNING
        # forever -- a stuck job nobody can see is worse than a failed one. A
        # cancel marker means our own SIGTERM won that race: CANCELLED, not FAILED.
        cancelled = (self.job_dir(handle.job_id) / _CANCEL_REQUESTED_FILE).exists()
        persisted.status = RunStatus.CANCELLED if cancelled else RunStatus.FAILED
        persisted.finished_at = datetime.now(UTC)
        persisted.error = (
            None if cancelled else "harbor process disappeared without an exit code"
        )
        self._write_handle(persisted)
        self._retire_completed_runtime_record(handle.job_id)
        return persisted

    async def status(self, handle: RunHandle) -> RunHandle:
        return await asyncio.to_thread(self._status_sync, handle)

    async def _status_after_supervisor_exit(self, handle: RunHandle) -> RunHandle:
        """Use the owned Popen's reaper event instead of its reusable numeric PID."""
        return await asyncio.to_thread(
            self._status_sync, handle, supervisor_exited=True
        )

    # -- cancel ----------------------------------------------------------

    def _cancel_sync(self, handle: RunHandle) -> RunHandle:
        """Arm native receipt observation before requesting cancellation."""
        job_dir = self.job_dir(handle.job_id)
        changes: _NativeTreeChanges | None = None
        try:
            changes = _NativeTreeChanges(
                [job_dir], predicate=partial(_runner_state_event, job_dir)
            )
        except (OSError, RuntimeError):
            logger.warning("native cancellation watcher unavailable", exc_info=True)
        try:
            return self._cancel_observed(handle, changes)
        finally:
            if changes is not None:
                changes.close()

    def _cancel_observed(
        self, handle: RunHandle, changes: _NativeTreeChanges | None
    ) -> RunHandle:
        """Request cancellation, then wait for a receipt or the existing deadline."""
        persisted = self._status_sync(handle)
        if persisted.status in (
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        ):
            return persisted
        # Record intent before signalling either process group. If this worker
        # dies after TERM but before the child publishes its delayed exit code,
        # the next worker must still distinguish a requested SIGTERM from an
        # ordinary Harbor failure.
        cancel_marker = self.job_dir(handle.job_id) / _CANCEL_REQUESTED_FILE
        cancel_marker.write_text("requested\n")
        os.chmod(cancel_marker, 0o600)
        if persisted.external_ref:
            # Kill the process group: `harbor run` spawns containers and child
            # processes, and signalling only the shell orphans them. An already
            # dead process is not an error -- cancelling a finished job should
            # be idempotent.
            with contextlib.suppress(ProcessLookupError, PermissionError, ValueError):
                os.killpg(os.getpgid(int(persisted.external_ref)), signal.SIGTERM)
        # The supervisor may already be gone while its separately-sessioned
        # Harbor runtime remains. The durable record is safe to signal only
        # after its kernel start identity matches; a stale/reused pgid is left
        # untouched and status remains nonterminal/fail-closed.
        signal_runtime(
            self.job_dir(handle.job_id) / _RUNTIME_STATE_FILE, signal.SIGTERM
        )
        # Do not stamp CANCELLED over a result that won the signal race. The
        # trusted supervisor takes at most five seconds to reap the complete
        # Harbor group and publish its exit code; leave the handle RUNNING if
        # that proof does not arrive so the worker retries fail-closed.
        deadline = time.monotonic() + 6.0
        exit_code_path = self.job_dir(handle.job_id) / _EXIT_CODE_FILE
        observed = False
        check_receipt = True
        retry = 0.05
        replacements: list[_NativeTreeChanges] = []
        try:
            while True:
                if check_receipt and exit_code_path.exists():
                    observed = True
                    break
                check_receipt = False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    observed = exit_code_path.exists()
                    break
                if changes is None:
                    try:
                        job_dir = self.job_dir(handle.job_id)
                        changes = _NativeTreeChanges(
                            [job_dir],
                            predicate=partial(_runner_state_event, job_dir),
                        )
                        replacements.append(changes)
                        check_receipt = True
                    except (OSError, RuntimeError):
                        time.sleep(min(retry, remaining))
                        retry = min(retry * 2, 1.0)
                    continue
                try:
                    check_receipt = bool(changes.wait(remaining))
                    retry = 0.05
                except (OSError, RuntimeError):
                    changes = None
                    time.sleep(min(retry, max(0, deadline - time.monotonic())))
                    retry = min(retry * 2, 1.0)
        finally:
            for observer in replacements:
                observer.close()
        if observed:
            code = _read_exit_code(exit_code_path)
            if code != 128 + signal.SIGTERM:
                return self._status_sync(persisted)
        else:
            return persisted.model_copy(
                update={"status": RunStatus.RUNNING, "finished_at": None, "error": None}
            )
        persisted.status = RunStatus.CANCELLED
        persisted.finished_at = datetime.now(UTC)
        self._write_handle(persisted)
        return persisted

    async def cancel(self, handle: RunHandle) -> RunHandle:
        return await asyncio.to_thread(self._cancel_sync, handle)

    # -- collect ---------------------------------------------------------

    def _collect_sync(self, handle: RunHandle) -> dict[str, Any]:
        output_dir = handle.output_dir or self._harbor_output_dir(handle.job_id)
        result_path = Path(output_dir) / "result.json"
        if not result_path.exists():
            raise FileNotFoundError(
                f"no Harbor result at {result_path}; job may still be running"
            )
        return json.loads(result_path.read_text())

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        """Harbor's `JobResult`, as a dict, verbatim (SPEC 7.1 category A)."""
        return await asyncio.to_thread(self._collect_sync, handle)


def _arm_pid_exit_wait(
    pid: int,
) -> tuple[Callable[[], None], Callable[[], None]] | None:
    """Open a kernel exit subscription for *pid* (`pidfd_open` or `kqueue`); None if
    *pid* is already gone."""
    if pid <= 0:
        return None
    if sys.platform == "linux":
        try:
            fd = os.pidfd_open(pid, 0)
        except ProcessLookupError:
            return None
        selector = selectors.DefaultSelector()
        try:
            selector.register(fd, selectors.EVENT_READ)
        except BaseException:
            selector.close()
            os.close(fd)
            raise

        def wait_linux() -> None:
            """Block until the kernel marks *pid*'s pidfd readable on exit."""
            selector.select(None)

        def close_linux() -> None:
            """Release the selector and pidfd."""
            selector.close()
            os.close(fd)

        return wait_linux, close_linux
    if sys.platform == "darwin":
        kq = select.kqueue()
        event = select.kevent(
            pid,
            filter=select.KQ_FILTER_PROC,
            flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_ONESHOT,
            fflags=select.KQ_NOTE_EXIT,
        )
        try:
            kq.control([event], 0, 0)
        except ProcessLookupError:
            kq.close()
            return None
        except BaseException:
            kq.close()
            raise

        def wait_darwin() -> None:
            """Block until `kqueue` delivers `KQ_NOTE_EXIT` for *pid*."""
            kq.control(None, 1, None)

        return wait_darwin, kq.close
    raise RuntimeError(f"process exit events unsupported on {sys.platform}")


def _pid_alive(pid: int) -> bool:
    # A launcher-owned zombie still answers kill(pid, 0). Reap only this exact
    # child so dead pre-claim supervisors cannot keep launch intent alive.
    if pid > 0:
        with contextlib.suppress(ChildProcessError, PermissionError):
            if os.waitpid(pid, os.WNOHANG)[0] == pid:
                return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    return True


def _read_exit_code(path: Path) -> int:
    text = path.read_text().strip()
    try:
        return int(text)
    except ValueError:
        return 1
