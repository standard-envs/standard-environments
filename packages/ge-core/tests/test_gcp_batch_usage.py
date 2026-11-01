"""A phase's usage is read from Docker the way the VM sees it (probe: beast, Docker
29.9.2, cgroup v2, `.notes/plans/probes/2026-11-01-right-size/docker-usage.txt`)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from ge_core.gcp_batch.usage import UsageSampler, cores, size_mib, vm_memory_mib

MEMINFO = """MemTotal:       129302156 kB
MemFree:        41140132 kB
MemAvailable:   107290800 kB
Buffers:        10815876 kB
"""
#: A real `oom` event for a container Harbor-style labelled with its project.
OOM_EVENT = (
    '{"Type":"container","Action":"oom","Actor":{"ID":"8a22e8c439619b0b6855cf170ac5ab'
    'ca71ab810d353412069e103960ea4b2bee","Attributes":{"com.docker.compose.project":'
    '"ge-usage-probe","image":"mlops-bench-grader:0.1.0","name":"clever_kowalevski"}},'
    '"scope":"local","time":1793572870,"timeNano":1793572870770905124}\n'
)


def test_docker_figures_parse_as_docker_prints_them():
    """`200.14%` is two cores; `711.5MiB / 123.3GiB` uses 712 MiB; `--` is unknown."""
    assert cores("200.14%") == pytest.approx(2.0014)
    assert cores("--") is None
    assert size_mib("711.5MiB") == 712
    assert size_mib("820KiB ") == 1
    assert size_mib("0B") == 0
    assert size_mib("--") is None
    assert vm_memory_mib(MEMINFO) == (21495, 126271)


class _Docker:
    """`docker ps` and `docker stats` answering one canned reading per sample."""

    def __init__(self, readings: list[tuple[str, str] | None]) -> None:
        """Each reading is (ps, stats) output, or None for a container that left."""
        self.readings = readings

    async def output(self, args: list[str]) -> str:
        """The next reading's ps or stats text."""
        reading = self.readings[0]
        if reading is None:
            self.readings.pop(0)
            raise OSError("docker exited 1")
        if args[1] == "ps":
            return reading[0]
        self.readings.pop(0)
        return reading[1]


async def test_a_trials_containers_are_summed_and_its_peak_kept(tmp_path: Path):
    """Two containers of one trial add up; a later, smaller reading keeps the peak;
    a container leaving between `ps` and `stats` skips that sample."""
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(MEMINFO)
    ps = (
        "8a22e8c43961\ttrial-a__verifier__trial\n"
        "f8f3ad0f8240\ttrial-a__verifier__trial\n"
        "67c1749272c8\ttrial-b__verifier__trial\n"
    )
    docker = _Docker(
        [
            (
                ps,
                "8a22e8c43961\t0.00%\t820KiB / 64MiB\n"
                "f8f3ad0f8240\t200.14%\t711.5MiB / 123.3GiB\n"
                "67c1749272c8\t50.00%\t1GiB / 123.3GiB\n",
            ),
            None,
            (ps, "8a22e8c43961\t10.00%\t100MiB / 64MiB\n"),
        ]
    )
    sampler = UsageSampler(meminfo=meminfo, output=docker.output)
    for _ in range(3):
        await sampler.sample()
    usage = await sampler.stop()
    assert usage.trial_memory_peak_mib == 1024
    assert usage.trial_cpu_peak_cores == 2.0
    assert usage.samples == 2
    assert (usage.vm_memory_peak_mib, usage.vm_memory_total_mib) == (21495, 126271)


@pytest.mark.parametrize(
    ("ends", "watched"), [("stop", True), ("early", False), ("error", False)]
)
async def test_out_of_memory_kills_are_counted_from_dockers_events(
    tmp_path: Path, ends: str, watched: bool
):
    """Each `oom` event is one kill and a line that is not JSON is skipped; the watch
    holds only when the stream ran until `stop`, not when it ended or failed first."""

    async def lines(_args: list[str]) -> AsyncIterator[str]:
        """Two real kills and noise, then open until cancelled, ended, or failed."""
        for line in (OOM_EVENT, "not json\n", OOM_EVENT):
            yield line
        if ends == "error":
            raise OSError("docker exited 1")
        if ends == "stop":
            await asyncio.Event().wait()

    async def nothing(_args: list[str]) -> str:
        """No trial containers."""
        return ""

    sampler = UsageSampler(
        meminfo=tmp_path / "missing", interval=60, output=nothing, lines=lines
    )
    sampler.start()
    for _ in range(5):
        await asyncio.sleep(0)
    usage = await sampler.stop()
    assert (usage.oom_kills, usage.oom_watched) == (2, watched)
    assert usage.vm_memory_peak_mib is None
