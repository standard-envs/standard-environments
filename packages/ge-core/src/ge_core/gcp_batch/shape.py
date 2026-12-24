"""A Batch phase's VM size, boot disk and run limit, derived from the task's own config.

Constants are Google's ceilings and overheads measured on real jobs.
"""

from __future__ import annotations

import logging
import math
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from ge_cli_core.task_layout import IMAGE_POLICY_ON_DEMAND
from ge_core.harbor.image_sources import EXECUTED_COMPOSE_FILE

if TYPE_CHECKING:
    from ge_core.ports.runner import (
        TeamExecutionDescriptor,
        TeamResourceRequest,
        TeamResources,
    )

logger = logging.getLogger(__name__)

#: The Compose file Harbor starts beside `main`; a `.yml` beside it is never run.
ENVIRONMENT_COMPOSE = f"environment/{EXECUTED_COMPOSE_FILE}"
#: Longest a Batch task RUNs (cloud.google.com/batch/quotas, read 2026-10-29): 14 days,
#: 7 for FLEX_START and for A3 with NO_RESERVATION.
BATCH_MAX_RUN_SECONDS = 14 * 24 * 3600
BATCH_SHORT_MAX_RUN_SECONDS = 7 * 24 * 3600
#: Time around Harbor's clocks: agent setup up to 1200 s (openclaw's default, the
#: largest), 400 s before Harbor starts and 34 s after (58 phases, 2026-10-29), margin.
PHASE_OVERHEAD_SECONDS = 1200 + 400 + 34 + 166
GIB = 1024**3
#: Decompressed layers and build cache against compressed registry bytes; the OS adds
#: `BOOT_DISK_OS_GIB` on top.
BOOT_DISK_IMAGE_FACTOR = 2
#: A grader that builds its verifier on the VM unpacks and builds on top: six such jobs
#: filled 50-56 GB at 2x (diffusiondpo, shell_010, mlflow; 2026-10-29/30).
BOOT_DISK_BUILT_VERIFIER_FACTOR = 4
#: Declared storage sits on the disk twice at the collection peak: the sandbox's layer
#: and Harbor's host copy; trial 3a9217b9 filled its 50 GB disk on 2026-12-01.
BOOT_DISK_STORAGE_FACTOR = 2
BOOT_DISK_OS_GIB = 20
#: A grader stores the agent tree, then Harbor's regrade copies its /app again; a full
#: 50 GB disk lost trial 3a9217b9's /app on 2026-12-01.
BOOT_DISK_GRADER_TREE_FACTOR = 2

#: MiB per vCPU of a predefined (family, class); sizing and metering both read it.
MEMORY_MIB_PER_VCPU: dict[tuple[str, str], int] = {
    ("e2", "standard"): 4096,
    ("e2", "highmem"): 8192,
    ("e2", "highcpu"): 1024,
    # The GPU hosts `gcp_batch.gpus` places (probe `2026-10-18-gpu-family-skus.txt`).
    ("n1", "standard"): 3840,
    ("g2", "standard"): 4096,
    ("n2", "standard"): 4096,
    ("n2", "highmem"): 8192,
    ("n2", "highcpu"): 1024,
    ("n2d", "standard"): 4096,
    ("n2d", "highmem"): 8192,
    ("n2d", "highcpu"): 1024,
    ("c2d", "standard"): 4096,
    ("c2d", "highmem"): 8192,
    ("c2d", "highcpu"): 2048,
    ("c2", "standard"): 4096,
    ("c3", "standard"): 4096,
    ("c3", "highmem"): 8192,
    ("c3", "highcpu"): 2048,
}

#: Family -> (vCPU steps, largest highmem vCPUs); a new family is a row.
_FAMILIES: Mapping[str, tuple[tuple[int, ...], int]] = {
    "n2": ((2, 4, 8, 16, 32, 48, 64, 80, 96, 128), 128),
    "n2d": ((2, 4, 8, 16, 32, 48, 64, 80, 96, 128, 224), 96),
    "c2d": ((2, 4, 8, 16, 32, 56, 112), 112),
    "e2": ((2, 4, 8, 16, 32), 16),
    "c3": ((4, 8, 22, 44, 88, 176), 176),
}
# No configured type carries a suffix such as `-lssd` (`.env`, checked 2026-10-29).
_TYPE = re.compile(
    r"^(?P<family>[a-z0-9]+)-(?P<kind>standard|highmem|highcpu)-(?P<vcpus>\d+)$"
)


class InvalidHostKernelMin(ValueError):
    """Raised when `[metadata.ge] host_kernel_min` is malformed or unparseable."""


def parse_kernel_version(raw: object) -> tuple[int, int]:
    """Parse strict `'MAJOR.MINOR'` into an int tuple."""
    if not isinstance(raw, str):
        raise InvalidHostKernelMin(
            f"invalid [metadata.ge] host_kernel_min {raw!r}: expected 'MAJOR.MINOR'"
        )
    parts = raw.split(".")
    if len(parts) != 2 or not all(p.isascii() and p.isdigit() for p in parts):
        raise InvalidHostKernelMin(
            f"invalid [metadata.ge] host_kernel_min {raw!r}: expected 'MAJOR.MINOR'"
        )
    try:
        version = (int(parts[0]), int(parts[1]))
    except ValueError as exc:
        raise InvalidHostKernelMin(
            f"invalid [metadata.ge] host_kernel_min {raw!r}: expected 'MAJOR.MINOR'"
        ) from exc
    if version <= (0, 0):
        raise InvalidHostKernelMin(
            f"invalid [metadata.ge] host_kernel_min {raw!r}: must be > 0.0"
        )
    return version


def parse_host_kernel_min(raw: object) -> str | None:
    """Validate optional `[metadata.ge] host_kernel_min`."""
    if raw is None:
        return None
    major, minor = parse_kernel_version(raw)
    return f"{major}.{minor}"


def raw_host_kernel_min(source: Mapping[str, Any] | str) -> object:
    """Return raw `[metadata.ge] host_kernel_min` from *source*, if present."""
    data = tomllib.loads(source) if isinstance(source, str) else source
    meta = data.get("metadata") if isinstance(data, Mapping) else None
    ge = meta.get("ge") if isinstance(meta, Mapping) else None
    return ge.get("host_kernel_min") if isinstance(ge, Mapping) else None


@dataclass(frozen=True)
class DeclaredTask:
    """What one task.toml declares for a phase's machine and clocks."""

    cpus: int = 0
    memory_mib: int = 0
    storage_mib: int = 0
    build_sec: float = 600.0
    agent_sec: float = 0.0
    verifier_sec: float = 600.0
    #: Separate verifier environments' builds: every step's in turn, else the root's.
    verifier_build_sec: float = 0.0
    #: Whether a separate verifier environment is built on the grader VM.
    builds_verifier: bool = False
    #: The task environment alone: what an agent phase runs when not graded in place.
    task_cpus: int = 0
    task_memory_mib: int = 0
    #: The largest verify pass the grader runs; zero when a separate verifier's own
    #: table declares no size, so Harbor sets it no limit.
    grader_cpus: int = 0
    grader_memory_mib: int = 0
    #: What the task environment's Compose services add up to; never below task_*.
    compose_cpus: int = 0
    compose_memory_mib: int = 0
    #: Whether a Compose service beside `main` lacks a CPU or memory limit.
    compose_unbounded: bool = False
    host_kernel_min: str | None = None
    task_storage_mib: int = 0
    verifier_storage_mib: int = 0
    verifier_cpus: int = 0
    verifier_memory_mib: int = 0
    requires_gpu: bool = False


def declared_task(task_toml: bytes | str | Mapping[str, Any]) -> DeclaredTask:
    """The sizes and clocks a task.toml declares; absent ones keep Harbor's defaults."""
    raw = (
        tomllib.loads(task_toml if isinstance(task_toml, str) else task_toml.decode())
        if isinstance(task_toml, bytes | str)
        else task_toml
    )

    def table(*path: str, root: Any = raw) -> Mapping[str, Any]:
        """The table at *path* under *root*, or empty when any key is missing."""
        node: Any = root
        for key in path:
            node = node.get(key) if isinstance(node, Mapping) else None
        return node if isinstance(node, Mapping) else {}

    # An infinite clock falls to the default: no task declares one (0 of the 258
    # run-group tasks, 0 checked-in task.tomls; checked 2026-10-29).
    def number(value: Any, default: float = 0.0) -> float:
        """*value* as a positive finite float, else *default*."""
        ok = isinstance(value, int | float) and not isinstance(value, bool)
        return float(value) if ok and math.isfinite(value) and value > 0 else default

    # Compose services are counted by `with_compose`, which reads their file; this
    # reads task.toml alone.
    env = table("environment")
    agent_sec = number(table("agent").get("timeout_sec"))
    verifier_sec = number(table("verifier").get("timeout_sec"), 600.0)
    listed = raw.get("steps")
    steps = (
        [st for st in listed if isinstance(st, Mapping)]
        if isinstance(listed, list)
        else []
    )
    # Harbor runs [[steps]] in turn: a step's agent falls back to [agent], its
    # verifier to 600 s (`harbor/trial/multi_step.py`), and each may build its own.
    step_envs = [e for st in steps if (e := table("verifier", "environment", root=st))]
    verifier_envs = [table("verifier", "environment"), *step_envs]
    if steps:
        agent_sec = sum(
            number(table("agent", root=st).get("timeout_sec"), agent_sec)
            for st in steps
        )
        verifier_sec = sum(
            number(table("verifier", root=st).get("timeout_sec"), 600.0) for st in steps
        )

    def size(e: Mapping[str, Any], key: str) -> int:
        """The *key* (`cpus`, `memory_mb`) environment *e* declares, else 0."""
        return int(number(e.get(key) or legacy_mb(e, key)))

    def largest(key: str) -> int:
        """The largest *key* the task environment or any verifier one declares."""
        return max(size(e, key) for e in (env, *verifier_envs))

    def mode(verifier: Mapping[str, Any]) -> str | None:
        """Harbor's `_resolve_mode`: the explicit mode, else separate when it has an
        environment, else None (inherit)."""
        if (explicit := verifier.get("environment_mode")) is not None:
            return str(explicit)
        return "separate" if isinstance(verifier.get("environment"), Mapping) else None

    root_verifier = table("verifier")

    def separate(step: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
        """A separate verify pass's environment: the step's verifier table, else the
        task verifier's, else the task's (Harbor copies it); None when shared."""
        own = table("verifier", root=step) if step is not None else {}
        if (mode(own) or mode(root_verifier) or "shared") != "separate":
            return None
        found = (own.get("environment"), root_verifier.get("environment"), env)
        return next(e for e in found if isinstance(e, Mapping))

    def builds(step: Mapping[str, Any] | None) -> bool:
        """Whether one verify pass runs separate in an environment it must build."""
        # Review notes (#1295, not seen in the data): an empty verifier table counts
        # as built, the safe side; an absent one follows the task image. Harbor builds
        # either from tests/Dockerfile, which task.toml cannot show. Of b0407d05's 258
        # tasks, no separate verifier lacks its table and 2 have it empty (2026-10-30).
        return (found := separate(step)) is not None and not found.get("docker_image")

    def graded_in(step: Mapping[str, Any] | None) -> Mapping[str, Any]:
        """The environment one verify pass runs in: its separate one, else the task."""
        return env if (found := separate(step)) is None else found

    ge = table("metadata", "ge")
    on_demand = ge.get("image_policy") == IMAGE_POLICY_ON_DEMAND
    host_kernel_min = parse_host_kernel_min(ge.get("host_kernel_min"))
    # on demand every separate pass builds (docker_image aliases tests/Dockerfile)
    each: list[Mapping[str, Any] | None] = [*steps] if steps else [None]
    built = [
        found
        for st in each
        if (found := separate(st)) is not None and (builds(st) or on_demand)
    ]
    builds_verifier = bool(built)
    # passes build in turn under their own clocks (the task's without a table), each
    # on demand after the task image
    # Review note (#1767): each on-demand pass adds the task clock, though only a
    # verifier FROM the task image rebuilds it; both callers read only task.toml, which
    # cannot show that. An extra clock lengthens a ceiling; a missing one killed builds.
    rebuild = number(env.get("build_timeout_sec"), 600.0) if on_demand else 0.0
    verifier_build = sum(
        number(e.get("build_timeout_sec"), 600.0) + rebuild for e in built
    )
    passes = [graded_in(st) for st in steps] if steps else [graded_in(None)]
    # Harbor leaves an undeclared size unlimited, so a pass missing CPUs or memory
    # leaves the grader undeclared and its VM at the configured type.
    unsized = any(not (size(e, "cpus") and size(e, "memory_mb")) for e in passes)

    verifier_cpus = max(size(e, "cpus") for e in passes)
    verifier_memory = max(size(e, "memory_mb") for e in passes)
    return DeclaredTask(
        task_storage_mib=size(env, "storage_mb"),
        verifier_storage_mib=max(size(e, "storage_mb") for e in passes),
        verifier_cpus=verifier_cpus,
        verifier_memory_mib=verifier_memory,
        requires_gpu=any(number(e.get("gpus")) for e in (env, *passes)),
        task_cpus=size(env, "cpus"),
        task_memory_mib=size(env, "memory_mb"),
        grader_cpus=0 if unsized else verifier_cpus,
        grader_memory_mib=0 if unsized else verifier_memory,
        builds_verifier=builds_verifier,
        cpus=largest("cpus"),
        memory_mib=largest("memory_mb"),
        storage_mib=largest("storage_mb"),
        build_sec=number(env.get("build_timeout_sec"), 600.0),
        agent_sec=agent_sec,
        verifier_sec=verifier_sec,
        verifier_build_sec=verifier_build,
        host_kernel_min=host_kernel_min,
    )


def phase_seconds(
    phase: str,
    task: DeclaredTask,
    *,
    multipliers: Mapping[str, Any] | None = None,
    graded_in_place: bool = False,
) -> int:
    """*phase*'s declared build and body clocks, scaled by Harbor's multipliers, plus
    overhead; graded in place, the agent's body adds the verifier's clock."""
    base = float((multipliers or {}).get("timeout_multiplier") or 1.0)

    def scaled(name: str, seconds: float) -> float:
        """*seconds* times the named multiplier, else Harbor's base one."""
        return seconds * float((multipliers or {}).get(name) or base)

    # Graded in place, one phase builds the task and each verifier environment in turn;
    # apart, the agent builds the task image and the grader its own environments.
    if graded_in_place:
        builds = task.build_sec + task.verifier_build_sec
    elif phase == "agent":
        builds = task.build_sec
    else:
        builds = max(task.build_sec, task.verifier_build_sec)
    build = scaled("environment_build_timeout_multiplier", builds)
    if phase == "agent":
        body = scaled("agent_timeout_multiplier", task.agent_sec)
        if graded_in_place:
            body += scaled("verifier_timeout_multiplier", task.verifier_sec)
    else:
        body = scaled("verifier_timeout_multiplier", task.verifier_sec)
    return math.ceil(build + body + PHASE_OVERHEAD_SECONDS)


#: Memory a one-trial VM keeps beside the task for Docker, the runner, the egress
#: sidecar and image builds: an assumption until measured host use replaces it.
HOST_RESERVE_MIB = 2048
#: Default per-container size when a team task omits `[environment]` cpus/memory_mb.
DEFAULT_TEAM_CONTAINER_CPUS = 1
DEFAULT_TEAM_CONTAINER_MEMORY_MIB = 2048


def team_vm_resources(
    task: DeclaredTask,
    *,
    n_agents: int,
    hub_cpus: int | None = None,
    hub_memory_mib: int | None = None,
) -> tuple[int, int]:
    """Sum `(vcpus, memory_mib)` for `n_agents` agent containers plus one hub.

    Caller adds `HOST_RESERVE_MIB` via `sized_for(..., at_once=1, reserve=True)`.
    """
    if n_agents < 1:
        raise ValueError(f"n_agents must be >= 1, got {n_agents}")
    agent_cpus = task.task_cpus or task.cpus or DEFAULT_TEAM_CONTAINER_CPUS
    agent_mem = (
        task.task_memory_mib or task.memory_mib or DEFAULT_TEAM_CONTAINER_MEMORY_MIB
    )
    eff_hub_cpus = hub_cpus if hub_cpus and hub_cpus > 0 else agent_cpus
    eff_hub_mem = hub_memory_mib if hub_memory_mib and hub_memory_mib > 0 else agent_mem
    return (
        max(n_agents * agent_cpus + eff_hub_cpus, task.cpus, task.grader_cpus),
        max(
            n_agents * agent_mem + eff_hub_mem,
            task.memory_mib,
            task.grader_memory_mib,
        ),
    )


#: Trials Harbor runs at once when a job sets no `n_concurrent_trials` (`JobConfig`).
HARBOR_CONCURRENT_TRIALS = 4


def _trials(job_config: Mapping[str, Any], concurrency: int | None) -> tuple[int, int]:
    """(tasks x agents x attempts, trials Harbor runs at once): the job's stamp as
    Harbor reads it, else *concurrency*, else Harbor's default."""

    def count(key: str) -> int:
        """How many entries the config's *key* list holds, at least one."""
        value = job_config.get(key)
        return len(value) if isinstance(value, list) and value else 1

    attempts, stated = (
        job_config.get("n_attempts"),
        job_config.get("n_concurrent_trials"),
    )
    trials = (
        count("tasks")
        * count("agents")
        * (attempts if isinstance(attempts, int) and attempts > 0 else 1)
    )
    return trials, _run_at_once(stated, concurrency)


def _run_at_once(stated: Any, concurrency: int | None) -> int:
    """The trials Harbor runs at once: a job's *stated* stamp as Harbor reads it, else
    *concurrency*, else Harbor's default."""
    # `LocalHarborRunner._config` sets the runner's value with `setdefault`, so the
    # stamp admission wrote wins (92 Batch jobs ran 5 attempts on 4, 2026-10-29).
    return (
        (stated if isinstance(stated, int) and stated > 0 else None)
        or concurrency
        or HARBOR_CONCURRENT_TRIALS
    )


def trial_waves(job_config: Mapping[str, Any], concurrency: int | None = None) -> int:
    """How many rounds of trials one phase runs in turn: all its trials over the
    trials run at once."""
    trials, at_once = _trials(job_config, concurrency)
    return max(1, math.ceil(trials / at_once))


def trial_count(job_config: Mapping[str, Any]) -> int:
    """All the trials one phase runs: tasks x agents x attempts, which no stamp
    changes."""
    return _trials(job_config, None)[0]


def trials_at_once(
    job_config: Mapping[str, Any], concurrency: int | None = None
) -> int:
    """How many trials share one phase's VM at a time."""
    return at_once_of(
        trial_count(job_config), job_config.get("n_concurrent_trials"), concurrency
    )


def at_once_of(trials: int, stated: Any, concurrency: int | None = None) -> int:
    """`trials_at_once` for a job of *trials* trials whose row stamps *stated*."""
    return max(1, min(trials, _run_at_once(stated, concurrency)))


def run_seconds(
    phase: str,
    task: DeclaredTask,
    *,
    floor: int,
    multipliers: Mapping[str, Any] | None = None,
    short_ceiling: bool = False,
    graded_in_place: bool = False,
    waves: int = 1,
    extra_seconds: int = 0,
) -> int:
    """The `maxRunDuration` for *phase*: `phase_seconds` for each wave, >= *floor*.

    A phase needing more than Google's ceiling raises ValueError."""
    wanted = extra_seconds + waves * phase_seconds(
        phase, task, multipliers=multipliers, graded_in_place=graded_in_place
    )
    # No estate or per-user cap below Batch's own: long declared runs are the
    # principal's call (2026-10-29), and no measured need names a lower one.
    ceiling = BATCH_SHORT_MAX_RUN_SECONDS if short_ceiling else BATCH_MAX_RUN_SECONDS
    if wanted > ceiling:
        raise ValueError(
            f"the {phase} phase needs {wanted} s (declared clocks plus overhead) but "
            f"Batch ends a task after {ceiling} s"
        )
    return max(floor, wanted)


def boot_disk_gb(
    task: DeclaredTask,
    image_bytes: int,
    *,
    default: int,
    cap: int,
    peak_storage_mib: int | None = None,
) -> int:
    """Images, OS and storage up to the estate cap, raised to the disk floor.
    A simultaneous peak includes copies already and must fit in full."""
    factor = (
        BOOT_DISK_BUILT_VERIFIER_FACTOR
        if task.builds_verifier
        else BOOT_DISK_IMAGE_FACTOR
    )
    images = factor * image_bytes / GIB
    storage = (
        task.storage_mib if peak_storage_mib is None else peak_storage_mib
    ) / 1024
    # Review finding shown invalid: a disk short of the doubled need still launches. The
    # refusal counts storage once so a task sized to fit its storage runs, and a copy
    # that then fills the disk fails the run as `artifact_collection_failed`.
    needed = math.ceil(images + storage + BOOT_DISK_OS_GIB)
    if needed > cap:
        raise ValueError(
            f"the phase needs at least a {needed} GB boot disk "
            f"({image_bytes / GIB:.1f} GiB of images) but the estate cap is {cap} GB"
        )
    # Review finding shown invalid: a default above *cap* wins here as it does on main.
    # A named disk past the cap is refused in `_boot_disk_reasons`, and a configured
    # default past it reaches every task (placement uses it when nothing is derived),
    # so the fix is a settings check, not this clamp.
    if peak_storage_mib is not None:
        return max(default, needed)
    wanted = math.ceil(images + BOOT_DISK_STORAGE_FACTOR * storage + BOOT_DISK_OS_GIB)
    return max(default, min(wanted, cap))


def grader_boot_disk_gb(agent_disk: int, tree_bytes: int, *, cap: int) -> int | None:
    """The agent's disk plus twice its tree rounded up to a GB, at most *cap*; None when
    that is no larger than the agent's disk, which the grader then keeps."""
    extra = math.ceil(BOOT_DISK_GRADER_TREE_FACTOR * tree_bytes / GIB)
    # Review finding shown invalid: refusing here would discard a finished agent phase,
    # where task sizing refuses before anything runs. The agent disk already held the
    # tree, so this sum counts it three times to the grader's two, and one at the cap
    # can still fit.
    wanted = min(agent_disk + extra, cap)
    return wanted if wanted > agent_disk else None


def measured_boot_disk_gb(peak_gib: object, *, cap: int) -> int | None:
    """The disk an agent phase gets after its task's agent phases used *peak_gib*: that
    plus `BOOT_DISK_OS_GIB` of headroom, at most *cap*; None without a measured peak."""
    # Review finding shown invalid: the peak is the whole disk's use, OS included, so
    # the 20 GB is headroom above the most any run used, not a second OS reserve.
    if not isinstance(peak_gib, int) or isinstance(peak_gib, bool):
        return None
    return min(peak_gib + BOOT_DISK_OS_GIB, cap)


def legacy_mb(env: Mapping[str, Any], key: str) -> int:
    """Harbor's deprecated `memory`/`storage` string ("16G") for *key* in MB, else 0;
    12 of 560 Batch tasks still declare one (checked 2026-10-30)."""
    raw = env.get(key.removesuffix("_mb")) if key.endswith("_mb") else None
    text = raw.strip().upper() if isinstance(raw, str) else ""
    scale = {"G": 1024.0, "M": 1.0, "K": 1 / 1024}.get(text[-1:])
    try:
        return int(float(text[:-1]) * scale) if scale else 0
    except ValueError:
        return 0


def sized_like(
    machine_type: str, cpus: int, memory_mib: int, *, floor: bool = False
) -> str | None:
    """The smallest type in *machine_type*'s family holding *cpus* and *memory_mib*,
    else None; as a *floor*, *machine_type* is a candidate and nothing below it is."""
    match = _TYPE.match(machine_type)
    row = _FAMILIES.get(match["family"]) if match else None
    if match is None or row is None:
        return None
    family, (steps, highmem_max) = match["family"], row
    candidates = [
        (vcpus, kind)
        for kind in ("standard", "highmem")
        # A highmem type keeps its kind; a floor's own memory is the minimum instead.
        if floor or not (kind == "standard" and match["kind"] == "highmem")
        for vcpus in steps
        if kind == "standard" or vcpus <= highmem_max
    ]
    if floor:
        candidates.append((int(match["vcpus"]), match["kind"]))
        cpus = max(cpus, int(match["vcpus"]))
        memory_mib = max(memory_mib, type_memory_mib(machine_type))
    fits = [
        (vcpus, vcpus * MEMORY_MIB_PER_VCPU[(family, kind)], kind)
        for vcpus, kind in candidates
        if vcpus >= cpus and vcpus * MEMORY_MIB_PER_VCPU[(family, kind)] >= memory_mib
    ]
    if fits:
        vcpus, _, kind = min(fits)
        return f"{family}-{kind}-{vcpus}"
    return None


def sized_for(
    machine_type: str,
    cpus: int,
    memory_mib: int,
    *,
    at_once: int,
    declared: bool | None = None,
    reserve: bool = False,
    floor: bool = False,
) -> str | None:
    """A phase's type in *machine_type*'s family: alone and *declared* (both sizes, by
    default), the cheapest step with the reserve; else, or as a *floor*, not below."""
    alone = at_once <= 1 and (cpus and memory_mib if declared is None else declared)
    if not alone:
        # Trials at once keep the floor until summed peaks exist: 195 ran on 4 vCPUs
        # with no memory failure (to 2026-11-01). So does a size Harbor left unlimited.
        match = _TYPE.match(machine_type)
        cpus = max(cpus, int(match["vcpus"]) if match else 0)
    # A declaration the family holds only without the reserve runs as it did before; a
    # floor keeps no reserve unless *reserve* says the memory is a sum of set limits.
    if alone or reserve:
        return sized_like(
            machine_type, cpus, memory_mib + HOST_RESERVE_MIB, floor=floor
        ) or sized_like(machine_type, cpus, memory_mib, floor=floor)
    return sized_like(machine_type, cpus, memory_mib, floor=floor)


@dataclass(frozen=True)
class LaunchNeed:
    """One job's VM need: what its agent phase sizes a type to, and its boot disk. A
    need with no CPUs or memory keeps the placed type, as a GPU agent's does."""

    cpus: int = 0
    memory_mib: int = 0
    at_once: int = 1
    #: All the trials the job runs; a group's fit sets `at_once` from them and the
    #: row's stamp at each pick, since a claim can lower that stamp.
    trials: int = 1
    declared: bool = False
    reserve: bool = False
    #: A named type or a hosted team's sized VM. A group fits this floor to each
    #: candidate, or sizes a need without a floor on the candidate itself.
    floor: str | None = None
    #: None until derived: a fit then counts the placement's own disk.
    boot_disk_gb: int | None = None
    #: The group's type this job launched on, once it has; its follow then fits the
    #: type it derived there to each new one.
    submitted_on: str | None = None
    #: Where its agent starts: a GPU phase's first shape, else the CPU base. A group of
    #: the other kind counts it here, a GPU host resized to the group's vCPUs.
    own_type: str | None = None
    #: The GPU types its request allows, comma-joined in order ("" for any), so a host
    #: resized to a group picks the first type with one; None for a CPU job or old row.
    own_gpu_types: str | None = None

    def sized(self, machine_type: str) -> str | None:
        """The type in *machine_type*'s family holding this need; None when nothing is
        needed or no type of the family holds it."""
        if not (self.cpus or self.memory_mib):
            return None
        return sized_for(
            machine_type,
            self.cpus,
            self.memory_mib,
            at_once=self.at_once,
            declared=self.declared,
            reserve=self.reserve,
            floor=self.floor is not None,
        )


def phase_need(
    cpus: int,
    memory_mib: int,
    compose: tuple[int, int] = (0, 0),
    *,
    at_once: int = 1,
    trials: int = 1,
    floor: str | None = None,
) -> LaunchNeed:
    """What one CPU phase of an ordinary run needs: its own sizes or, when larger, the
    sum of its *compose* services."""
    # Compose only raises the need: task.toml alone says whether both sizes are
    # declared, so a sidecar cannot turn an unsized `main` into a smaller VM.
    return LaunchNeed(
        cpus=max(cpus, compose[0]),
        memory_mib=max(memory_mib, compose[1]),
        at_once=at_once,
        trials=trials,
        declared=bool(cpus and memory_mib),
        reserve=compose[1] > memory_mib,
        floor=floor,
    )


def agent_phase_need(task: DeclaredTask, *, in_place: bool, **run: Any) -> LaunchNeed:
    """What an ordinary run's agent VM holds, for the launch and a team's preview alike:
    graded in place, one VM holds the task and its verifier in turn."""
    cpus, memory_mib = (
        (task.cpus, task.memory_mib)
        if in_place
        else (task.task_cpus, task.task_memory_mib)
    )
    compose = (task.compose_cpus, task.compose_memory_mib)
    return phase_need(cpus, memory_mib, compose, **run)


def floored_for_unbounded(
    need: LaunchNeed, task: DeclaredTask, configured: str
) -> LaunchNeed:
    """*need* floored at the *configured* type when a sidecar lacks a limit and the need
    would size below that type; a named type already is the floor."""
    if not task.compose_unbounded or need.floor is not None:
        return need
    if (picked := need.sized(configured)) is None:
        return need

    def size(name: str) -> tuple[int, int]:
        """The vCPUs and MiB of a predefined type."""
        match = _TYPE.match(name)
        return int(match["vcpus"]) if match else 0, type_memory_mib(name)

    # A need the configured type covers is kept: a floor would let a highmem base
    # size it on a standard type with less memory, and a group places it apart.
    below = any(a < b for a, b in zip(size(picked), size(configured), strict=True))
    return replace(need, floor=configured) if below else need


def _skipped_limit(service: str, field: str) -> None:
    """Warn that a Compose service's *field* limit cannot be read and is not counted."""
    logger.warning(
        "Compose limit %s of service %s unreadable; not counted", field, service
    )


def with_compose(
    task: DeclaredTask, files: Mapping[str, bytes], *, strict: bool = False
) -> DeclaredTask:
    """Sum declared Compose limits, requiring a complete count in strict mode."""
    from ge_core.harbor.compose_networks import resolved_bounded_compose
    from ge_core.task_resources import compose_demand

    if (data := files.get(ENVIRONMENT_COMPOSE)) is None:
        return task
    unbounded: list[str] = []
    try:
        document = resolved_bounded_compose(data.decode(), name=ENVIRONMENT_COMPOSE)
        cpus, memory = compose_demand(
            document,
            task.task_cpus,
            task.task_memory_mib,
            unlimited=(0.0, 0),
            unreadable=None if strict else _skipped_limit,
            unbounded=unbounded.append,
        )
    except (ValueError, OverflowError) as exc:
        if strict:
            raise ValueError("environment Compose sizes unreadable") from exc
        logger.warning("environment Compose sizes unreadable; task.toml sizes kept")
        return task
    return replace(
        task,
        compose_cpus=cpus,
        compose_memory_mib=memory,
        compose_unbounded=bool(unbounded),
    )


@dataclass(frozen=True)
class HostedTeamShape:
    """One VM, one quota need and one in-place deadline for a frozen attempt."""

    machine_type: str
    need: LaunchNeed
    seconds: int


def hosted_team_resources(
    task: DeclaredTask,
    *,
    seat_count: int,
    machine_type: str,
    resources: TeamResources | None = None,
    named: bool = False,
    gpu: bool = False,
) -> tuple[LaunchNeed, int] | None:
    """Return the hosted CPU need and peak storage in MiB, or None for GPU demand."""
    if gpu or task.requires_gpu:
        return None
    containers = seat_count + 1
    cpus = task.task_cpus or DEFAULT_TEAM_CONTAINER_CPUS
    memory = task.task_memory_mib or DEFAULT_TEAM_CONTAINER_MEMORY_MIB
    writable = containers * task.task_storage_mib
    collected = BOOT_DISK_STORAGE_FACTOR * writable
    overlap = bool(resources and resources.verifier_overlap)
    verifier_cpu = task.verifier_cpus
    verifier_memory = task.verifier_memory_mib
    verifier_disk = task.verifier_storage_mib

    def phase(
        cpu: int, mib: int, storage: int, requests: tuple[TeamResourceRequest, ...]
    ) -> tuple[int, int, int]:
        """Add operators, replicas and retained files live during this phase."""
        for request in requests:
            cpu += request.cpus * request.replicas
            mib += request.memory_mib * request.replicas
            storage += request.storage_mib * request.replicas
        return cpu, mib, storage

    # One shared Compose stack includes the hub's declared main limits.
    play_cpu = containers * cpus + max(0, task.compose_cpus - task.task_cpus)
    play_memory = containers * memory + max(
        0, task.compose_memory_mib - task.task_memory_mib
    )
    peaks = (
        phase(cpus, memory, writable, resources.setup if resources else ()),
        phase(
            play_cpu + (verifier_cpu if overlap else 0),
            play_memory + (verifier_memory if overlap else 0),
            writable + (verifier_disk if overlap else 0),
            resources.play if resources else (),
        ),
        phase(cpus, memory, collected, resources.seal if resources else ()),
        phase(
            verifier_cpu,
            verifier_memory,
            collected + verifier_disk,
            resources.verification if resources else (),
        ),
        phase(0, 0, collected, resources.cleanup if resources else ()),
    )
    peak_cpu, peak_memory, peak_disk = map(max, zip(*peaks, strict=True))
    # A missing limit in any verifier pass leaves that resource unbounded.
    declared = bool(task.grader_cpus and task.grader_memory_mib)
    need = LaunchNeed(
        cpus=peak_cpu,
        memory_mib=peak_memory,
        declared=declared,
        reserve=True,
        floor=machine_type if named or not declared or task.compose_unbounded else None,
        own_type=machine_type,
    )
    return need, peak_disk


def hosted_team_shape(
    task: DeclaredTask,
    team: TeamExecutionDescriptor,
    *,
    machine_type: str,
    image_bytes: int,
    disk_floor: int,
    disk_cap: int,
    seconds_floor: int,
    named: bool = False,
    gpu: bool = False,
    short_ceiling: bool = False,
    multipliers: Mapping[str, Any] | None = None,
) -> HostedTeamShape:
    """Size the simultaneous peaks of one trial, trying host reserve once.
    A family that fits the limits alone can still run without that reserve."""
    resources = team.resources
    demand = hosted_team_resources(
        task,
        seat_count=team.seat_count,
        machine_type=machine_type,
        resources=resources,
        named=named,
        gpu=gpu,
    )
    if demand is None:
        raise ValueError("hosted team demand cannot be fitted to a GPU shape")
    need, peak_disk = demand
    disk = boot_disk_gb(
        task, image_bytes, default=disk_floor, cap=disk_cap, peak_storage_mib=peak_disk
    )
    seconds = run_seconds(
        "agent",
        task,
        floor=seconds_floor,
        multipliers=multipliers,
        graded_in_place=True,
        short_ceiling=short_ceiling,
        extra_seconds=resources.setup_sec + resources.seal_sec if resources else 0,
    )
    sized = need.sized(machine_type)
    if sized is None:
        raise ValueError(
            f"no supported type for {machine_type} holds the hosted team's "
            f"{need.cpus} vCPUs and {need.memory_mib} MiB"
        )
    # Quota and fallbacks fit this host even when it equals the estate default.
    return HostedTeamShape(
        sized, replace(need, floor=sized, boot_disk_gb=disk), seconds
    )


def sized_from_peak(
    machine_type: str,
    cpus: int,
    memory_mib: int,
    peak: Mapping[str, Any],
    *,
    at_once: int,
) -> tuple[str, int | None, int | None] | None:
    """The cheapest type for *at_once* trials at *peak* in whole cores and GiB, capped
    at the declaration, with any lower per-trial CPU and memory limits it needs."""
    cores, mib = (_positive(peak.get(key)) for key in ("cores", "memory_mib"))
    if not (cpus and memory_mib and cores and mib):
        return None
    need_cpus = min(cpus, math.ceil(cores))
    need_mib = min(memory_mib, math.ceil(mib / 1024) * 1024)
    sized = sized_like(
        machine_type, need_cpus * at_once, need_mib * at_once + HOST_RESERVE_MIB
    )
    match = _TYPE.match(sized or "")
    if sized is None or match is None:
        return None
    vcpus = int(match["vcpus"])
    # Review note (PR 1374): memory is split per trial as it cannot be shared; CPU is
    # not, as before this PR, when trials at once each held their declared --cpus on
    # one shared VM. Equal weights share a busy VM's cores evenly; a hard split would
    # only throttle a trial while the others sit idle.
    room = room_mib(sized, at_once)
    return (
        sized,
        vcpus if vcpus < cpus else None,
        room if room < memory_mib else None,
    )


def room_mib(machine_type: str, at_once: int = 1) -> int:
    """The memory each of *at_once* trials may hold on *machine_type*, once the host's
    reserve is set aside."""
    # Review note (STA-353 pre-push): a type under the reserve gives a negative room,
    # but no caller passes one: `sized_from_peak` asks `sized_like` for the reserve
    # too, and the alert-triage generator reads the Batch default, e2-standard-4.
    return (type_memory_mib(machine_type) - HOST_RESERVE_MIB) // at_once


def _positive(value: object) -> float | None:
    """*value* as a positive number, else None (a bool is not one)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if value > 0 else None


def sizes(machine_type: str) -> bool:
    """Whether *machine_type* is a predefined type (standard, highmem or highcpu) of a
    family listed here."""
    match = _TYPE.match(machine_type)
    return match is not None and match["family"] in _FAMILIES


def type_memory_mib(machine_type: str) -> int:
    """The memory of a standard, highmem or highcpu type in a known family, else 0."""
    match = _TYPE.match(machine_type)
    row = _FAMILIES.get(match["family"]) if match else None
    if match is None or row is None:
        return 0
    return int(match["vcpus"]) * MEMORY_MIB_PER_VCPU[(match["family"], match["kind"])]
