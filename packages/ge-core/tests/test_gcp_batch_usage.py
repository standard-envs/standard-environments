"""A phase's usage is read from Docker the way the VM sees it (probe: beast, Docker
29.9.2, cgroup v2, `.notes/plans/probes/2026-11-01-right-size/docker-usage.txt`)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from manifest_rows import convention_row, copy_row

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


async def test_the_boot_disks_peak_is_kept_between_point_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """3a9217b9: a host copy filled the disk between the phase's point reads, so each
    sample reads the disk; a failed read skips only that reading."""
    readings: Iterator[int | OSError] = iter([30, 49, OSError("gone"), 12, 12])

    def disk_usage(path: Path) -> SimpleNamespace:
        """One reading of the disk holding *path*, in GiB."""
        assert path == tmp_path
        found = next(readings)
        if isinstance(found, OSError):
            raise found
        return SimpleNamespace(used=found * 1024**3)

    async def nothing(_args: list[str]) -> str:
        """No trial is running."""
        return ""

    monkeypatch.setattr("ge_core.gcp_batch.usage.shutil.disk_usage", disk_usage)
    sampler = UsageSampler(meminfo=tmp_path / "missing", disk=tmp_path, output=nothing)
    for _ in range(4):
        await sampler.sample()
    assert (await sampler.stop()).disk_peak_gib == 49


async def test_the_disk_peak_rounds_a_part_gib_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The peak sizes the next disk at peak + 20 GB, so 49.9 GiB used keeps 50, not
    49, and the next disk never falls short of what the run used."""

    def disk_usage(_path: Path) -> SimpleNamespace:
        """49.9 GiB used."""
        return SimpleNamespace(used=int(49.9 * 1024**3))

    async def nothing(_args: list[str]) -> str:
        """No trial is running."""
        return ""

    monkeypatch.setattr("ge_core.gcp_batch.usage.shutil.disk_usage", disk_usage)
    sampler = UsageSampler(meminfo=tmp_path / "missing", disk=tmp_path, output=nothing)
    await sampler.sample()
    assert (await sampler.stop()).disk_peak_gib == 50


async def test_the_disk_is_read_again_when_sampling_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """3a9217b9's copy came at the trial's end, up to one interval after the last
    sample, so `stop` reads the disk once more."""
    readings = iter([30, 61])

    def disk_usage(_path: Path) -> SimpleNamespace:
        """The next reading of the disk, in GiB."""
        return SimpleNamespace(used=next(readings) * 1024**3)

    async def nothing(_args: list[str]) -> str:
        """No trial is running."""
        return ""

    monkeypatch.setattr("ge_core.gcp_batch.usage.shutil.disk_usage", disk_usage)
    sampler = UsageSampler(meminfo=tmp_path / "missing", disk=tmp_path, output=nothing)
    await sampler.sample()
    assert (await sampler.stop()).disk_peak_gib == 61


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


async def test_the_oom_watch_replays_kills_from_before_its_stream_opened(
    tmp_path: Path,
):
    """`docker events` asks for everything since `start`, so a kill between `start`
    and the stream opening (Harbor already launched) is still counted."""
    import time

    asked: list[list[str]] = []

    async def lines(args: list[str]) -> AsyncIterator[str]:
        """Record the command, then stay open until cancelled."""
        asked.append(args)
        await asyncio.Event().wait()
        yield ""

    async def nothing(_args: list[str]) -> str:
        """No trial containers."""
        return ""

    sampler = UsageSampler(
        meminfo=tmp_path / "missing", interval=60, output=nothing, lines=lines
    )
    before = int(time.time())
    sampler.start()
    after = int(time.time())
    for _ in range(5):
        await asyncio.sleep(0)
    await sampler.stop()
    (args,) = asked
    assert "--since" in args
    assert before <= int(args[args.index("--since") + 1]) <= after


def test_verifier_timeouts_are_counted_from_harbors_trial_results(tmp_path: Path):
    """A trial whose result.json records Harbor's `VerifierTimeoutError` counts; one
    with another exception, none, or unreadable JSON does not."""
    import json

    from ge_core.gcp_batch.usage import verifier_timeouts

    def trial(name: str, exception_type: str | None) -> None:
        """One Harbor trial dir whose result.json carries *exception_type*."""
        info = (
            None
            if exception_type is None
            else {
                "exception_type": exception_type,
                "exception_message": "timed out",
                "exception_traceback": "Traceback (most recent call last): ...",
                "occurred_at": "2026-11-01T23:41:22Z",
            }
        )
        (tmp_path / name).mkdir()
        (tmp_path / name / "result.json").write_text(
            json.dumps({"id": name, "exception_info": info})
        )

    trial("a", "VerifierTimeoutError")
    trial("b", "AgentTimeoutError")
    trial("c", None)
    trial("d", "VerifierTimeoutError")
    (tmp_path / "e").mkdir()
    (tmp_path / "e" / "result.json").write_text("{not json")
    assert verifier_timeouts(tmp_path) == 2
    assert verifier_timeouts(tmp_path / "missing") == 0


def test_agent_output_counts_handles_single_and_multistep_trials(tmp_path: Path):
    """Multi-step trials with step `agent_result` count as having agent output even
    when the top-level `agent_result` is null; unreadable files count only as trials."""
    import json

    from ge_core.gcp_batch.usage import agent_output_counts

    def write_trial(name: str, payload: dict | str) -> None:
        """Write one Harbor trial `result.json` payload or raw text under *tmp_path*."""
        trial_dir = tmp_path / name
        trial_dir.mkdir()
        text = payload if isinstance(payload, str) else json.dumps(payload)
        (trial_dir / "result.json").write_text(text)

    write_trial("single-with-output", {"id": "1", "agent_result": {"tokens": 5}})
    write_trial("single-without-output", {"id": "2", "agent_result": None})
    write_trial(
        "multi-with-step-output",
        {
            "id": "3",
            "agent_result": None,
            "step_results": [
                {"step_name": "solve", "agent_result": {"tokens": 4}},
                {"step_name": "grade", "agent_result": None, "agent_skipped": True},
            ],
        },
    )
    write_trial(
        "multi-without-step-output",
        {
            "id": "4",
            "agent_result": None,
            "step_results": [{"step_name": "solve", "agent_result": None}],
        },
    )
    write_trial("unreadable", "{not json")

    assert agent_output_counts(tmp_path) == (5, 2)
    assert agent_output_counts(tmp_path / "missing") == (0, 0)


async def test_a_cancelled_docker_read_kills_its_process(tmp_path: Path):
    """Stopping mid-read leaves no docker child behind: it is killed and reaped."""
    import os
    import sys

    from ge_core.gcp_batch.usage import _output

    pid_file = tmp_path / "pid"
    script = (
        f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid()));"
        " time.sleep(30)"
    )
    task = asyncio.create_task(_output([sys.executable, "-c", script]))
    for _ in range(200):
        if pid_file.exists() and pid_file.read_text():
            break
        await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def test_only_a_trial_whose_agent_finished_counts_a_lost_collection(tmp_path: Path):
    """Harbor also collects from a dead container after a trial's own exception, at
    the top or in a step; that trial, and one with no agent output, keep their cause."""
    import json

    from ge_core.gcp_batch.usage import failed_collection_count

    crash = {"exception_type": "RuntimeError", "exception_message": "container exited"}

    def trial(name: str, payload: dict) -> None:
        """One Harbor trial dir: *payload* as result.json and a failed `/app` row."""
        row = copy_row("failed")
        (tmp_path / name / "artifacts").mkdir(parents=True)
        (tmp_path / name / "result.json").write_text(json.dumps(payload))
        (tmp_path / name / "artifacts" / "manifest.json").write_text(
            json.dumps([convention_row(), row])
        )

    trial("finished", {"agent_result": {"tokens": 5}, "exception_info": None})
    trial("crashed", {"agent_result": {"tokens": 5}, "exception_info": crash})
    trial("no-output", {"agent_result": None, "exception_info": None})
    trial(
        "step-crashed",
        {
            "agent_result": None,
            "exception_info": None,
            "step_results": [
                {"step_name": "solve", "agent_result": {"tokens": 4}},
                {
                    "step_name": "grade",
                    "agent_result": {"tokens": 1},
                    "exception_info": crash,
                },
            ],
        },
    )

    assert failed_collection_count(tmp_path) == 1


def test_a_finished_multi_step_trial_counts_a_failed_copy_in_one_step(tmp_path: Path):
    """Harbor writes a manifest per step; a `failed` row in one step's manifest counts
    the trial, and a trial whose step copies all succeeded is not counted."""
    import json

    from ge_core.gcp_batch.usage import failed_collection_count

    steps = [
        {"step_name": "solve", "agent_result": {"tokens": 4}, "exception_info": None},
        {"step_name": "grade", "agent_result": {"tokens": 1}, "exception_info": None},
    ]
    payload = {"agent_result": None, "exception_info": None, "step_results": steps}
    for trial, grade_status in (("lost", "failed"), ("kept", "ok")):
        (tmp_path / trial).mkdir()
        (tmp_path / trial / "result.json").write_text(json.dumps(payload))
        for name, status in (("solve", "ok"), ("grade", grade_status)):
            row = copy_row(status)
            unit = tmp_path / trial / "steps" / name / "artifacts"
            unit.mkdir(parents=True)
            (unit / "manifest.json").write_text(json.dumps([convention_row(), row]))

    assert failed_collection_count(tmp_path) == 1


def test_phase_usage_transfer_bytes_preserve_legacy_none_and_measured_zero() -> None:
    """Older usage.json payloads default transfer fields to None, while explicit
    zeros and populated wire values serialize literally."""
    import json

    from ge_core.gcp_batch.usage import PhaseUsage

    legacy = PhaseUsage.model_validate_json('{"samples": 3, "disk_peak_gib": 12}')
    assert (
        legacy.cas_read_bytes,
        legacy.registry_pull_bytes,
        legacy.registry_pull_bytes_by_region,
        legacy.net_rx_bytes,
        legacy.net_tx_bytes,
    ) == (None, None, None, None, None)

    zeroed = PhaseUsage.model_validate_json(
        '{"cas_read_bytes": 0, "registry_pull_bytes": 0, '
        '"registry_pull_bytes_by_region": {}, "net_rx_bytes": 0, "net_tx_bytes": 0}'
    )
    assert zeroed.cas_read_bytes == 0
    assert zeroed.registry_pull_bytes == 0
    assert zeroed.registry_pull_bytes_by_region == {}
    assert zeroed.net_rx_bytes == 0
    assert zeroed.net_tx_bytes == 0

    populated = PhaseUsage(
        cas_read_bytes=1234,
        registry_pull_bytes=5678,
        registry_pull_bytes_by_region={"us-central1": 5000, "europe-west1": 678},
        net_rx_bytes=9000,
        net_tx_bytes=450,
    )
    wire = json.loads(populated.model_dump_json())
    assert wire["cas_read_bytes"] == 1234
    assert wire["registry_pull_bytes"] == 5678
    assert wire["registry_pull_bytes_by_region"] == {
        "us-central1": 5000,
        "europe-west1": 678,
    }
    assert wire["net_rx_bytes"] == 9000
    assert wire["net_tx_bytes"] == 450

    reloaded = PhaseUsage.model_validate_json(
        '{"cas_read_bytes": 1234, "registry_pull_bytes": 5678, '
        '"registry_pull_bytes_by_region": {"us-central1": 5000, "europe-west1": 678}, '
        '"net_rx_bytes": 9000, "net_tx_bytes": 450}'
    )
    assert reloaded.cas_read_bytes == 1234
    assert reloaded.registry_pull_bytes == 5678
    assert reloaded.registry_pull_bytes_by_region == {
        "us-central1": 5000,
        "europe-west1": 678,
    }
    assert reloaded.net_rx_bytes == 9000
    assert reloaded.net_tx_bytes == 450


def test_phase_usage_normalizes_malformed_negative_and_conflicting_bytes() -> None:
    """Malformed, negative, or conflicting transfer fields become None while keeping
    unrelated phase fields, valid zeros, and consistent single-field payloads."""
    from ge_core.gcp_batch.usage import PhaseUsage

    malformed_scalar = PhaseUsage.model_validate_json(
        '{"oom_kills": 1, "samples": 4, "disk_peak_gib": 12, '
        '"cas_read_bytes": -1, "registry_pull_bytes": 0, '
        '"net_rx_bytes": 1.5, "net_tx_bytes": true}'
    )
    assert malformed_scalar.oom_kills == 1
    assert malformed_scalar.samples == 4
    assert malformed_scalar.disk_peak_gib == 12
    assert malformed_scalar.cas_read_bytes is None
    assert malformed_scalar.registry_pull_bytes == 0
    assert malformed_scalar.net_rx_bytes is None
    assert malformed_scalar.net_tx_bytes is None

    null_region = PhaseUsage.model_validate_json(
        '{"oom_kills": 1, "cas_read_bytes": 100, "registry_pull_bytes": 500, '
        '"registry_pull_bytes_by_region": {"us-central1": null}}'
    )
    assert null_region.oom_kills == 1
    assert null_region.cas_read_bytes == 100
    assert null_region.registry_pull_bytes is None
    assert null_region.registry_pull_bytes_by_region is None

    for bad_payload in (
        '{"cas_read_bytes": 100, "registry_pull_bytes": 500, '
        '"registry_pull_bytes_by_region": {"us-central1": 500, "europe-west1": -1}}',
        '{"cas_read_bytes": 100, "registry_pull_bytes": 500, '
        '"registry_pull_bytes_by_region": {"us-central1": 1.5}}',
        '{"cas_read_bytes": 100, "registry_pull_bytes": 500, '
        '"registry_pull_bytes_by_region": "not-a-map"}',
        '{"cas_read_bytes": 100, "registry_pull_bytes": 1, '
        '"registry_pull_bytes_by_region": {"us-central1": 11000}}',
        '{"cas_read_bytes": 100, "registry_pull_bytes": 1, '
        '"registry_pull_bytes_by_region": {}}',
        '{"cas_read_bytes": 100, "registry_pull_bytes": 0, '
        '"registry_pull_bytes_by_region": {"us-central1": 500}}',
    ):
        parsed = PhaseUsage.model_validate_json(bad_payload)
        assert parsed.cas_read_bytes == 100
        assert parsed.registry_pull_bytes is None
        assert parsed.registry_pull_bytes_by_region is None

    bad_total = PhaseUsage(
        cas_read_bytes=0,
        registry_pull_bytes=-7,
        registry_pull_bytes_by_region={"us-central1": 500},
    )
    assert bad_total.cas_read_bytes == 0
    assert bad_total.registry_pull_bytes is None
    assert bad_total.registry_pull_bytes_by_region is None

    total_only = PhaseUsage.model_validate_json('{"registry_pull_bytes": 500}')
    assert total_only.registry_pull_bytes == 500
    assert total_only.registry_pull_bytes_by_region is None

    map_only = PhaseUsage.model_validate_json(
        '{"registry_pull_bytes_by_region": {"us-central1": 500}}'
    )
    assert map_only.registry_pull_bytes is None
    assert map_only.registry_pull_bytes_by_region == {"us-central1": 500}

    empty_map_only = PhaseUsage.model_validate_json(
        '{"registry_pull_bytes_by_region": {}}'
    )
    assert empty_map_only.registry_pull_bytes is None
    assert empty_map_only.registry_pull_bytes_by_region == {}

    max_bigint = (1 << 63) - 1
    at_bound = PhaseUsage(
        cas_read_bytes=max_bigint,
        registry_pull_bytes=max_bigint,
        registry_pull_bytes_by_region={"us-central1": max_bigint},
        net_rx_bytes=max_bigint,
        net_tx_bytes=0,
    )
    assert at_bound.cas_read_bytes == max_bigint
    assert at_bound.registry_pull_bytes == max_bigint
    assert at_bound.registry_pull_bytes_by_region == {"us-central1": max_bigint}
    assert at_bound.net_rx_bytes == max_bigint
    assert at_bound.net_tx_bytes == 0

    overflow_scalars = PhaseUsage(
        samples=3,
        cas_read_bytes=max_bigint + 1,
        registry_pull_bytes=max_bigint + 1,
        registry_pull_bytes_by_region={"us-central1": 500},
        net_rx_bytes=max_bigint + 1,
        net_tx_bytes=max_bigint + 1,
    )
    assert overflow_scalars.samples == 3
    assert overflow_scalars.cas_read_bytes is None
    assert overflow_scalars.registry_pull_bytes is None
    assert overflow_scalars.registry_pull_bytes_by_region is None
    assert overflow_scalars.net_rx_bytes is None
    assert overflow_scalars.net_tx_bytes is None

    overflow_region = PhaseUsage(
        cas_read_bytes=100,
        registry_pull_bytes=500,
        registry_pull_bytes_by_region={"us-central1": max_bigint + 1},
    )
    assert overflow_region.cas_read_bytes == 100
    assert overflow_region.registry_pull_bytes is None
    assert overflow_region.registry_pull_bytes_by_region is None


def test_vm_net_bytes_filters_loopback_docker_and_malformed_lines(
    tmp_path: Path,
) -> None:
    """`/proc/net/dev` keeps normal NICs, skips lo/Docker vifs/malformed rows, and
    returns None when the file cannot be read."""
    from ge_core.gcp_batch.usage import read_net_dev, vm_net_bytes

    raw_text = (
        "Inter-|   Receive |  Transmit\n"
        " face |bytes packets errs drop fifo frame compressed multicast"
        "|bytes packets errs drop fifo colls carrier compressed\n"
        "    lo: 1000 10 0 0 0 0 0 0 1000 10 0 0 0 0 0 0\n"
        "docker0: 2000 10 0 0 0 0 0 0 2000 10 0 0 0 0 0 0\n"
        "br-abcd1234: 3000 10 0 0 0 0 0 0 3000 10 0 0 0 0 0 0\n"
        "veth99aa: 4000 10 0 0 0 0 0 0 4000 10 0 0 0 0 0 0\n"
        "      : 5000 10 0 0 0 0 0 0 5000 10 0 0 0 0 0 0\n"
        "no_colon 100 200\n"
        "short0: 100 200 300\n"
        "bad_rx: abc 10 0 0 0 0 0 0 200 10 0 0 0 0 0 0\n"
        "bad_uni: ² 10 0 0 0 0 0 0 200 10 0 0 0 0 0 0\n"
        "bad_tx: 100 10 0 0 0 0 0 0 -5 10 0 0 0 0 0 0\n"
        "  ens4: 10000 10 0 0 0 0 0 0 5000 10 0 0 0 0 0 0\n"
        "  eth1: 500 1 0 0 0 0 0 0 300 1 0 0 0 0 0 0\n"
    )
    parsed = vm_net_bytes(raw_text)
    assert parsed == {"ens4": (10000, 5000), "eth1": (500, 300)}

    dev = tmp_path / "net_dev"
    dev.write_bytes(b"hdr \xff\n" + raw_text.encode("utf-8"))
    assert read_net_dev(dev) == parsed
    only_lo = tmp_path / "only_lo"
    only_lo.write_text("    lo: 1000 10 0 0 0 0 0 0 1000 10 0 0 0 0 0 0\n")
    assert read_net_dev(only_lo) == {}
    assert read_net_dev(tmp_path / "missing") is None


def test_net_dev_delta_handles_normal_new_missing_and_per_counter_resets() -> None:
    """`net_dev_delta` skips newly appearing and missing NICs and clamps resets
    independently per rx and tx counter."""
    from ge_core.gcp_batch.usage import net_dev_delta, vm_net_bytes

    start_text = (
        "  ens4: 10000 10 0 0 0 0 0 0 5000 10 0 0 0 0 0 0\n"
        "  eth_rx_reset: 500 1 0 0 0 0 0 0 300 1 0 0 0 0 0 0\n"
        "  eth_tx_reset: 400 1 0 0 0 0 0 0 800 1 0 0 0 0 0 0\n"
        "  eth_missing: 12000 5 0 0 0 0 0 0 8000 5 0 0 0 0 0 0\n"
    )
    end_text = (
        "  ens4: 25000 20 0 0 0 0 0 0 12000 20 0 0 0 0 0 0\n"
        "  eth_rx_reset: 100 1 0 0 0 0 0 0 900 1 0 0 0 0 0 0\n"
        "  eth_tx_reset: 1000 1 0 0 0 0 0 0 200 1 0 0 0 0 0 0\n"
        "  eth_new: 50000 30 0 0 0 0 0 0 25000 30 0 0 0 0 0 0\n"
    )
    start = vm_net_bytes(start_text)
    end = vm_net_bytes(end_text)
    # ens4 (+15000, +7000) + eth_rx_reset (0, +600) + eth_tx_reset (+600, 0).
    assert net_dev_delta(start, end) == (15600, 7600)
    assert net_dev_delta({}, end) == (0, 0)
    assert net_dev_delta(start, {}) == (0, 0)
