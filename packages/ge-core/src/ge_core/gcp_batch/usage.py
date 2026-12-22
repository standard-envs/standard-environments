"""What one Batch phase used: `docker stats` and `oom` events over the daemon socket
(the runner has no host cgroup mount), and the VM's memory from `/proc/meminfo`."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import shutil
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, model_validator

from ge_cli_core.harbor.safe_read import read_confined_text, resolve_chosen_root
from ge_core.harbor.regrade_policy import agent_outputs_recorded, collection_lost

logger = logging.getLogger(__name__)

#: Harbor starts every trial environment as a compose project named for the trial.
PROJECT_LABEL = "com.docker.compose.project"
#: Seconds between samples; `docker stats --no-stream` itself takes about one.
SAMPLE_SECONDS = 5.0
_UNITS = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4}
_SIZE = re.compile(r"^\s*([\d.]+)\s*([KMGT]?i?B)\s*$")


class PhaseUsage(BaseModel):
    """Peaks one phase reached, written beside `done.json` as `usage.json`."""

    model_config = ConfigDict(extra="ignore")

    #: The VM's memory in use (MemTotal - MemAvailable) at its highest sample.
    vm_memory_peak_mib: int | None = None
    vm_memory_total_mib: int | None = None
    #: The largest trial: its containers' memory and cores summed per sample.
    trial_memory_peak_mib: int | None = None
    trial_cpu_peak_cores: float | None = None
    #: Docker `oom` events from trial containers: a kill inside the limit.
    oom_kills: int = 0
    #: False when the `docker events` stream failed or ended before the phase did.
    oom_watched: bool = True
    #: Trials whose result.json records Harbor's `VerifierTimeoutError`.
    verifier_timeouts: int = 0
    #: Trials with a result.json, None from a VM that predates the count, and those
    #: recording no agent output, by the rule Regrade applies.
    trials: int | None = None
    trials_without_agent_output: int = 0
    #: Agent-phase trials whose record Harbor's regrade refuses (`collection_failed`):
    #: a missing or unreadable manifest, or a failed copy; 0 in a grader phase.
    trials_with_failed_collection: int = 0
    disk_used_gib: int | None = None
    disk_total_gib: int | None = None
    #: The boot disk's highest use in GiB, rounded up since it sizes the next disk, read
    #: at each sample and at `stop`, so it sees a copy at any of those reads.
    disk_peak_gib: int | None = None
    #: The container limits trials ran under; None is the task's declaration.
    limit_cpus: int | None = None
    limit_memory_mib: int | None = None
    #: Exact CAS bytes read and AR bytes pulled (total and per registry region).
    cas_read_bytes: int | None = None
    registry_pull_bytes: int | None = None
    registry_pull_bytes_by_region: dict[str, int] | None = None
    #: Raw host NIC deltas skipping lo/Docker; other overlays may remain and these
    #: sums cannot alone establish a billable pull or Cloud NAT bytes.
    net_rx_bytes: int | None = None
    net_tx_bytes: int | None = None
    samples: int = 0
    interval_seconds: float = SAMPLE_SECONDS

    @model_validator(mode="before")
    @classmethod
    def _normalize_transfer_bytes(cls, data: Any) -> Any:
        """Normalize malformed, out-of-range, or conflicting byte counts to None."""
        if not isinstance(data, Mapping):
            return data
        out = dict(data)
        for field in ("cas_read_bytes", "net_rx_bytes", "net_tx_bytes"):
            if field in out:
                out[field] = _non_negative_byte_count(out[field])
        raw_total = out.get("registry_pull_bytes")
        raw_map = out.get("registry_pull_bytes_by_region")
        has_total = raw_total is not None
        has_map = raw_map is not None
        norm_total = _non_negative_byte_count(raw_total) if has_total else None
        norm_map = _normalized_region_bytes(raw_map) if has_map else None
        bad_total = has_total and norm_total is None
        bad_map = has_map and norm_map is None
        conflict = (
            norm_total is not None
            and norm_map is not None
            and norm_total != sum(norm_map.values())
        )
        if bad_total or bad_map or conflict:
            norm_total = None
            norm_map = None
        if "registry_pull_bytes" in out or bad_total or bad_map or conflict:
            out["registry_pull_bytes"] = norm_total
        if "registry_pull_bytes_by_region" in out or bad_total or bad_map or conflict:
            out["registry_pull_bytes_by_region"] = norm_map
        return out


#: Signed 64-bit PostgreSQL BIGINT storage bound (matches `plugin_exec.py:265`
#: `MAX_TOKEN_COUNT`), not an arbitrary cap; larger counts become unknown.
_MAX_BYTE_COUNT = 2**63 - 1


def _non_negative_byte_count(value: Any) -> int | None:
    """Return *value* if it is a non-negative BIGINT `int` (not `bool`), else None."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 0
        or value > _MAX_BYTE_COUNT
    ):
        return None
    return value


def _normalized_region_bytes(value: Any) -> dict[str, int] | None:
    """Return a non-negative `str -> int` map from *value*, or None if malformed."""
    if not isinstance(value, Mapping):
        return None
    normalized: dict[str, int] = {}
    for region, count in value.items():
        parsed = _non_negative_byte_count(count)
        if not isinstance(region, str) or not region or parsed is None:
            return None
        normalized[region] = parsed
    return normalized


def size_mib(text: str) -> int | None:
    """`711.5MiB` (Docker's binary units) in MiB, rounded up; None when unreadable."""
    found = _SIZE.match(text)
    if found is None or found[2] not in _UNITS:
        return None
    return -(-int(float(found[1]) * _UNITS[found[2]]) // 1024**2)


def cores(text: str) -> float | None:
    """`200.14%` as 2.0014 cores; None for Docker's `--` of a stopping container."""
    try:
        return float(text.strip().removesuffix("%")) / 100
    except ValueError:
        return None


def vm_memory_mib(meminfo: str) -> tuple[int, int] | None:
    """(in use, total) MiB from `/proc/meminfo` text; None when a field is missing."""
    fields = {
        name: int(value.split()[0])
        for line in meminfo.splitlines()
        if ":" in line
        for name, value in [line.split(":", 1)]
        if value.split() and value.split()[0].isdigit()
    }
    if "MemTotal" not in fields or "MemAvailable" not in fields:
        return None
    total = fields["MemTotal"] // 1024
    return total - fields["MemAvailable"] // 1024, total


#: Docker virtual interface prefixes excluded from raw `/proc/net/dev` snapshots.
_IGNORED_NET_PREFIXES = ("docker", "br-", "veth")


def vm_net_bytes(text: str) -> dict[str, tuple[int, int]]:
    """Parse raw `(rx_bytes, tx_bytes)` skipping lo/Docker; other overlays remain."""
    result: dict[str, tuple[int, int]] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        name = iface.strip()
        if not name or name == "lo" or name.startswith(_IGNORED_NET_PREFIXES):
            continue
        cols = rest.split()
        if (
            len(cols) < 9
            or not (cols[0].isascii() and cols[0].isdigit())
            or not (cols[8].isascii() and cols[8].isdigit())
        ):
            continue
        result[name] = (int(cols[0]), int(cols[8]))
    return result


def read_net_dev(
    path: Path = Path("/proc/net/dev"),
) -> dict[str, tuple[int, int]] | None:
    """Read host NIC byte counters from *path*, returning None when unreadable."""
    try:
        return vm_net_bytes(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None


def net_dev_delta(
    start: Mapping[str, tuple[int, int]], end: Mapping[str, tuple[int, int]]
) -> tuple[int, int]:
    """Sum non-negative `(rx_bytes, tx_bytes)` deltas for NICs in both snapshots."""
    rx = tx = 0
    for iface, (end_rx, end_tx) in end.items():
        start_pair = start.get(iface)
        if start_pair is None:
            continue
        start_rx, start_tx = start_pair
        rx += max(end_rx - start_rx, 0)
        tx += max(end_tx - start_tx, 0)
    return rx, tx


def verifier_timeouts(job_output: Path) -> int:
    """Trials under Harbor's *job_output* whose result.json records a verifier timeout;
    an unreadable result counts as none."""
    try:
        root = resolve_chosen_root(job_output)
    except OSError:
        return 0
    found = 0
    # Review note (PR 1374): Harbor writes result.json only as `TrialResult` JSON
    # (trial.py, `model_dump_json`), an object whose `exception_info` is an object or
    # null, so a scalar or list here is no shape Harbor produces.
    for result in root.glob("*/result.json"):
        with contextlib.suppress(OSError, ValueError):
            info = (
                json.loads(read_confined_text(result, root=root)).get("exception_info")
                or {}
            )
            found += info.get("exception_type") == "VerifierTimeoutError"
    return found


def agent_output_counts(job_output: Path) -> tuple[int, int]:
    """Trials under Harbor's *job_output* with a result.json, and those recording no
    agent output (`agent_outputs_recorded`); an unreadable one is only a trial."""
    try:
        root = resolve_chosen_root(job_output)
    except OSError:
        return 0, 0
    trials = without = 0
    for result in root.glob("*/result.json"):
        trials += 1
        with contextlib.suppress(OSError, ValueError):
            recorded = json.loads(read_confined_text(result, root=root))
            without += isinstance(recorded, Mapping) and not agent_outputs_recorded(
                recorded
            )
    return trials, without


def failed_collection_count(job_output: Path) -> int:
    """Trials under Harbor's *job_output* whose agent finished without an exception but
    whose artifacts Harbor's regrade refuses (`collection_failed`; 3a9217b9)."""
    try:
        root = resolve_chosen_root(job_output)
    except OSError:
        return 0
    found = 0
    for result in root.glob("*/result.json"):
        with contextlib.suppress(OSError, ValueError):
            recorded = json.loads(read_confined_text(result, root=root))
            # Review finding shown invalid: only the split agent phase reads this count
            # (`_collection_lost_every_gradable_trial`), and that phase runs with its
            # verifier disabled (`_agent_config`), so no verifier exception reaches it.
            found += isinstance(recorded, Mapping) and collection_lost(
                result.parent, recorded
            )
    return found


async def _output(args: list[str]) -> str:
    """*args*' stdout; a failed command raises OSError, a cancelled one is killed."""
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        out, _ = await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise OSError(f"{args[0]} exited {proc.returncode}")
    return out.decode(errors="replace")


async def _lines(args: list[str]) -> AsyncIterator[str]:
    """Each stdout line of the long-running *args*, until it is cancelled."""
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    assert proc.stdout is not None
    try:
        async for raw in proc.stdout:
            yield raw.decode(errors="replace")
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


class UsageSampler:
    """Samples a phase's trials and VM until stopped; a failed read skips a sample."""

    def __init__(
        self,
        *,
        docker: str = "docker",
        meminfo: Path = Path("/proc/meminfo"),
        disk: Path = Path("/"),
        interval: float = SAMPLE_SECONDS,
        output: Callable[[list[str]], Awaitable[str]] = _output,
        lines: Callable[[list[str]], AsyncIterator[str]] = _lines,
    ) -> None:
        """Read through *docker*, *meminfo* and the disk holding *disk* every *interval*
        seconds."""
        self._docker, self._meminfo, self._interval = docker, meminfo, interval
        self._disk = disk
        self._output, self._lines = output, lines
        self._usage = PhaseUsage(interval_seconds=interval)
        self._tasks: list[asyncio.Task[None]] = []
        self._stop = asyncio.Event()

    def start(self) -> None:
        """Begin sampling and counting `oom` events in the background."""
        since = str(int(time.time()))
        self._tasks = [
            asyncio.create_task(self._sample_until_stopped()),
            asyncio.create_task(self._count_oom(since)),
        ]

    async def stop(self) -> PhaseUsage:
        """Stop, read the disk once more, and return the peaks seen."""
        self._stop.set()
        for task in self._tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        # Harbor collects a trial's files at its end, up to one interval after a sample.
        self._read_disk()
        return self._usage

    def _read_disk(self) -> None:
        """Raise the disk peak to the disk's use now, in GiB rounded up; a failed read
        changes nothing."""
        # Review finding shown invalid: statvfs reads the kernel's cached counts for the
        # local boot disk with no I/O, like sample's /proc/meminfo read, so it stays on
        # the event loop instead of a thread hop every 5 s.
        with contextlib.suppress(OSError):
            used = -(-shutil.disk_usage(self._disk).used // 1024**3)
            # Review finding shown invalid: ext4 keeps no high-water mark, and what can
            # come and go between two 5 s reads is a few GB at pd-balanced write rates,
            # under the 20 GB headroom; a run that still fills its disk raises the next.
            self._usage.disk_peak_gib = max(self._usage.disk_peak_gib or 0, used)

    async def sample(self) -> None:
        """One reading: each trial's containers summed, the VM's memory and its disk."""
        usage = self._usage
        with contextlib.suppress(OSError, ValueError):
            if found := vm_memory_mib(self._meminfo.read_text()):
                used, usage.vm_memory_total_mib = found
                usage.vm_memory_peak_mib = max(usage.vm_memory_peak_mib or 0, used)
        self._read_disk()
        try:
            listed = await self._output(
                [
                    self._docker, "ps", "--filter", f"label={PROJECT_LABEL}",
                    "--format", f'{{{{.ID}}}}\t{{{{.Label "{PROJECT_LABEL}"}}}}',
                ]
            )  # fmt: skip
            project = dict(
                line.split("\t", 1) for line in listed.splitlines() if "\t" in line
            )
            stats = (
                await self._output(
                    [
                        self._docker,
                        "stats",
                        "--no-stream",
                        "--format",
                        "{{.ID}}\t{{.CPUPerc}}\t{{.MemUsage}}",
                        *project,
                    ]
                )  # fmt: skip
                if project
                else ""
            )
        except OSError:
            return  # a container that left between `ps` and `stats`: next sample
        memory: dict[str, int] = {}
        cpu: dict[str, float] = {}
        for line in stats.splitlines():
            parts = line.split("\t")
            if len(parts) != 3 or parts[0] not in project:
                continue
            name = project[parts[0]]
            mib = size_mib(parts[2].split("/", 1)[0])
            memory[name] = memory.get(name, 0) + (mib or 0)
            cpu[name] = cpu.get(name, 0.0) + (cores(parts[1]) or 0.0)
        if memory:
            usage.trial_memory_peak_mib = max(
                usage.trial_memory_peak_mib or 0, *memory.values()
            )
            usage.trial_cpu_peak_cores = round(
                max(usage.trial_cpu_peak_cores or 0.0, *cpu.values()), 2
            )
        usage.samples += 1

    async def _sample_until_stopped(self) -> None:
        """Sample every interval until `stop`."""
        # Review note (PR 1374): Code rule 10 governs control-plane waits on job, run or
        # row state. This is the measurement itself, on the lane's own VM: Docker emits
        # no event for memory in use, and the loop costs the control plane nothing.
        while not self._stop.is_set():
            await self.sample()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), self._interval)

    async def _count_oom(self, since: str) -> None:
        """Count Docker's `oom` events from trial containers since *since*, so one
        before the stream opens is replayed (probed on beast, Docker 29.9.2)."""
        args = [
            self._docker, "events", "--since", since, "--filter", "event=oom",
            "--filter", f"label={PROJECT_LABEL}", "--format", "{{json .}}",
        ]  # fmt: skip
        try:
            async for line in self._lines(args):
                with contextlib.suppress(ValueError):
                    if json.loads(line).get("Action") == "oom":
                        self._usage.oom_kills += 1
        except OSError:
            logger.warning("docker events unavailable; out-of-memory kills uncounted")
        # `stop` cancels this task before here, so reaching it means the stream ended.
        self._usage.oom_watched = False
