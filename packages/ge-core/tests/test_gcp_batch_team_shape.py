"""Offline sizing and placement of one hosted team attempt."""

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from ge_cli_core.team import Experiment
from ge_core.adapters.gcp_batch_runner import GcpBatchRefused
from ge_core.gcp_batch.machine_types import launched_on
from ge_core.gcp_batch.placement import BOOT_DISK_METRIC, group_eligible_candidates
from ge_core.gcp_batch.shape import (
    GIB,
    HOST_RESERVE_MIB,
    HostedTeamShape,
    declared_task,
    hosted_team_shape,
    with_compose,
)
from ge_core.gcp_batch.testing import DIGEST, REGION, Harness
from ge_core.harbor.team_contract import TeamExecutionContract, team_execution_contracts
from ge_core.ports.runner import JobSpec, TeamResourceRequest, TeamResources

TASK = b"""
[environment]
cpus = 2
memory_mb = 4096
storage_mb = 4096
build_timeout_sec = 120
[agent]
timeout_sec = 16000
[verifier]
timeout_sec = 2400
[verifier.environment]
cpus = 1
memory_mb = 2048
storage_mb = 1024
build_timeout_sec = 90
"""


def _contract(resources: TeamResources | None = None) -> TeamExecutionContract:
    """Freeze a lead, nine deferred agents and one script."""
    members = [
        {"name": "lead", "cli": "a"},
        *[{"name": str(i), "cli": "a", "start": "on_message"} for i in range(9)],
        {"name": "watch", "cli": "script", "command": "observe"},
    ]
    (contract,) = team_execution_contracts(
        {"members": members},
        Experiment(),
        resources=resources,
        contract_id=UUID(int=4),
        task_digest=DIGEST,
        package_fingerprint="b" * 64,
    )
    return contract


def _attempt(h: Harness, contract: TeamExecutionContract) -> JobSpec:
    """One team trial with an explicit operator descriptor."""
    spec = h.spec()
    spec.harbor_job_config.update(agents=[{"name": "team-harness"}], n_attempts=1)
    spec.team_execution = contract.descriptor()
    return spec


async def test_quota_counts_every_frozen_seat_and_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deferred seat or script occupies its container before model activation."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files",
        AsyncMock(return_value={"task.toml": TASK}),
    )
    h = Harness(tmp_path)
    need = await h.runner.launch_need(_attempt(h, _contract()))
    assert need is not None
    assert (need.cpus, need.memory_mib) == (24, 49152)
    assert need.reserve


def _shape(
    resources: TeamResources | None = None, *, toml: bytes = TASK, **options: Any
) -> HostedTeamShape:
    """Use a small CPU family and expose the exact derived disk and deadline."""
    defaults: dict[str, Any] = dict(
        machine_type="e2-standard-4",
        image_bytes=0,
        disk_floor=50,
        disk_cap=500,
        seconds_floor=0,
    )
    return hosted_team_shape(
        declared_task(toml), _contract(resources).descriptor(), **(defaults | options)
    )


def test_operator_requests_bind_the_descriptor() -> None:
    """A forged count or changed operator requests fail independent verification."""
    contract = _contract(TeamResources(play=(TeamResourceRequest(replicas=2, cpus=1),)))
    descriptor = contract.descriptor()
    assert descriptor.seat_count == contract.seat_count == 11
    assert "resources" not in _contract().descriptor().model_dump()
    assert descriptor.lineup_digest == _contract().lineup_digest
    assert descriptor.contract_digest != _contract().descriptor().contract_digest
    assert (
        TeamExecutionContract.verify(contract.canonical_bytes(), descriptor) == contract
    )
    for change in ({"seat_count": 10}, {"resources": None}):
        with pytest.raises(ValueError, match="does not match"):
            TeamExecutionContract.verify(
                contract.canonical_bytes(), descriptor.model_copy(update=change)
            )
    assert descriptor.resources is not None
    with pytest.raises(ValueError):
        descriptor.resources.play[0].cpus = 0


@pytest.mark.parametrize(
    "payload",
    [
        {"setup_sec": -1},
        {"verifier_overlap": 1},
        {"play": [{"replicas": 0}]},
        {"seal": [{"storage_mib": -1}]},
        {"cleanup": [{"command": "observe"}]},
        {"verification": [{"cpus": True}]},
    ],
)
def test_requests_are_strict_numeric_inputs(payload: dict[str, Any]) -> None:
    """Reject negative sizes, coercions and operator commands."""
    with pytest.raises(ValueError):
        TeamResources.model_validate(payload)


@pytest.mark.parametrize("overlap,cpu,mib", [(False, 24, 51200), (True, 25, 53248)])
def test_verifier_overlap_and_clocks(overlap: bool, cpu: int, mib: int) -> None:
    """Separate verifier builds and clocks remain in the single agent deadline."""
    shape = _shape(
        TeamResources(verifier_overlap=overlap, setup_sec=30, seal_sec=20),
        multipliers={
            "environment_build_timeout_multiplier": 2,
            "verifier_timeout_multiplier": 3,
        },
    )
    assert shape.need.cpus == cpu
    assert shape.need.memory_mib + HOST_RESERVE_MIB == mib
    assert shape.machine_type == "e2-standard-32"
    assert shape.need.boot_disk_gb == 117
    assert shape.seconds == 25470


def test_independent_phase_peaks_and_image_storage() -> None:
    """The CPU, RAM and disk maxima can each come from a different phase."""
    resources = TeamResources(
        setup=(TeamResourceRequest(memory_mib=35000, replicas=2),),
        play=(TeamResourceRequest(cpus=2, replicas=3), TeamResourceRequest(cpus=1)),
        seal=(TeamResourceRequest(storage_mib=5 * 1024, replicas=2),),
        verification=(TeamResourceRequest(memory_mib=1024),),
        cleanup=(TeamResourceRequest(cpus=28),),
    )
    shape = _shape(resources, image_bytes=2 * GIB)
    assert (shape.need.cpus, shape.need.memory_mib) == (31, 74096)
    assert shape.need.boot_disk_gb == 134
    with pytest.raises(ValueError, match="134 GB"):
        _shape(resources, image_bytes=2 * GIB, disk_cap=133)


def test_reserve_is_best_effort_and_named_floors_are_kept() -> None:
    """An e2 family can fit this declaration exactly without the host reserve."""
    resources = TeamResources(cleanup=(TeamResourceRequest(memory_mib=131072),))
    shape = _shape(resources)
    assert shape.machine_type == "e2-standard-32"
    assert shape.need.memory_mib == 131072
    assert shape.need.reserve
    assert launched_on(shape.need, "e2-standard-4") == "e2-standard-32"
    named = _shape(machine_type="n2-standard-64", named=True, disk_floor=150)
    assert named.machine_type == "n2-standard-64"
    assert named.need.boot_disk_gb == 150


@pytest.mark.parametrize(
    "options",
    [
        {"machine_type": "c2-standard-4"},
        {"machine_type": "unknown"},
        {"gpu": True},
        {"toml": TASK + b"gpus = 1\n"},
        {"resources": TeamResources(setup_sec=600000), "short_ceiling": True},
        {"resources": TeamResources(cleanup=(TeamResourceRequest(cpus=33),))},
    ],
)
def test_impossible_demand_has_no_shape(options: dict[str, Any]) -> None:
    """A deadline, GPU or family mismatch must not produce a CPU fit."""
    with pytest.raises(ValueError):
        _shape(**options)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"machine_type": "g2-standard-4"},
        {"machine_type": "c2-standard-4"},
        {"gpus": {"agent": {"count": 1, "types": ["T4"]}}},
        {"gpus": {"grader": {"count": 1, "types": ["T4"]}}},
    ],
)
async def test_refused_shape_leaves_no_quota_need(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, Any]
) -> None:
    """GPU and unsupported named types never persist default demand."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files",
        AsyncMock(return_value={"task.toml": TASK}),
    )
    h = Harness(tmp_path)
    spec = _attempt(h, _contract())
    spec.environment_kwargs.update(kwargs)
    with pytest.raises(GcpBatchRefused):
        await h.runner._submit_shape(spec, [DIGEST], {}, spec.environment_kwargs)
    assert await h.runner.launch_need(spec) is None


async def test_missing_or_unmatched_task_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wrong digest, missing declaration or extra trial cannot count as one team."""
    read = AsyncMock(return_value={})
    monkeypatch.setattr("ge_core.adapters.gcp_batch_runner.read_bundle_files", read)
    h = Harness(tmp_path)
    spec = _attempt(h, _contract())
    assert await h.runner.launch_need(spec) is None
    read.return_value = {"task.toml": TASK}
    with pytest.raises(GcpBatchRefused, match="matching trial"):
        await h.runner._submit_shape(spec, ["sha256:" + "f" * 64], {}, {})
    spec.harbor_job_config["n_attempts"] = 2
    assert await h.runner.launch_need(spec) is None


async def test_quota_fits_the_sized_host_and_disk_on_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chosen group's alternate family fits the same host priced at preflight."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files",
        AsyncMock(return_value={"task.toml": TASK}),
    )
    h = Harness(tmp_path)
    spec = _attempt(h, _contract())
    need = await h.runner.launch_need(spec)
    assert need is not None and h.capacity is not None
    h.capacity.quota[REGION, "CPUS"] = (31, 0)
    h.capacity.quota[REGION, "N2_CPUS"] = (64, 0)
    h.capacity.quota[REGION, BOOT_DISK_METRIC] = (233, 0)
    candidates = await group_eligible_candidates(
        h.settings, h.capacity, requested_machine_type=None, vm_count=2, needs={need: 2}
    )
    first = candidates[0]
    assert first.machine_type == "n2-standard-4"
    assert first.available_vm_count == 1
    assert first.pacing and first.pacing.metric == BOOT_DISK_METRIC
    kwargs = dict(spec.environment_kwargs)
    kwargs.update(
        machine_type=first.machine_type, placement_machine_type=first.machine_type
    )
    shape = await h.runner._submit_shape(spec, [DIGEST], {}, kwargs)
    assert (
        shape.machine_type == launched_on(need, first.machine_type) == "n2-standard-32"
    )
    assert shape.need == need
    assert shape.boot_disk_gb == need.boot_disk_gb == 117
    assert shape.run_seconds == {"agent": 20410}
    assert shape.grader_machine_type is None


async def test_fresh_submit_cannot_write_team_manifests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sizing API cannot start a remote team through ordinary Harbor."""
    h = Harness(tmp_path)
    writes = AsyncMock()
    monkeypatch.setattr(h.named, "write", writes)
    spec = _attempt(h, _contract())
    with pytest.raises(GcpBatchRefused, match="not enabled"):
        await h.runner.submit(spec)
    writes.assert_not_awaited()
    assert h.secrets.ensure_calls == 0
    assert await h.runner.read_typed_handle(spec.job_id) is None


@pytest.mark.parametrize(
    "agent,steps,cpu,mib,seconds",
    [
        ("oracle", b"", 2, 4096, 18400),
        ("team-harness", b"", 2, 4096, 18400),
        ("oracle", b"[[steps]]\n[[steps]]\n", 2, 4096, 34400),
        ("team-agent", b"", 6, 12288, 20890),
    ],
)
async def test_legacy_shapes_without_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
    steps: bytes,
    cpu: int,
    mib: int,
    seconds: int,
) -> None:
    """Names alone retain the ordinary, sequential and Bespoke rules."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files",
        AsyncMock(return_value={"task.toml": TASK + steps}),
    )
    h = Harness(tmp_path)
    spec = h.spec()
    spec.harbor_job_config.update(
        agents=[{"name": agent}], n_attempts=1, environment={"kwargs": {"n_agents": 2}}
    )
    shape = await h.runner._submit_shape(spec, [DIGEST], {}, spec.environment_kwargs)
    assert (shape.need.cpus, shape.need.memory_mib) == (cpu, mib)
    assert shape.run_seconds["agent"] == seconds
    assert shape.boot_disk_gb == 50
    assert await h.runner.launch_need(spec) == shape.need


def test_preview_quota_retains_cpu_demand_in_gpu_group() -> None:
    """A group's GPU candidate must not replace a CPU team's sized host."""
    shape = _shape()
    assert launched_on(shape.need, "g2-standard-4") == "e2-standard-32"


async def test_unavailable_image_size_does_not_count_as_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preflight without an image size reader cannot record a complete disk."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files",
        AsyncMock(return_value={"task.toml": TASK}),
    )
    h = Harness(tmp_path)
    spec = _attempt(h, _contract())
    spec.environment_kwargs["images"] = {"fixture": f"example.org/data@{DIGEST}"}
    assert await h.runner.launch_need(spec) is None


async def test_shared_compose_and_operator_requests_add_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two Compose replicas and an operator sidecar share the play interval."""
    files = {
        "task.toml": TASK,
        "environment/docker-compose.yaml": (
            b"services:\n  main: {}\n"
            b"  app: {cpus: 1, mem_limit: 1g, deploy: {replicas: 2}}\n"
        ),
    }
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files",
        AsyncMock(return_value=files),
    )
    h = Harness(tmp_path)
    resources = TeamResources(play=(TeamResourceRequest(cpus=1, memory_mib=512),))
    need = await h.runner.launch_need(_attempt(h, _contract(resources)))
    assert need is not None
    assert (need.cpus, need.memory_mib) == (27, 51712)


@pytest.mark.parametrize(
    "step,needs_gpu",
    [
        (b'[steps.verifier]\nenvironment_mode = "shared"\n', False),
        (b"[steps.verifier.environment]\ncpus = 1\nmemory_mb = 2048\n", False),
        (b"", True),
        (
            b'[steps.verifier]\nenvironment_mode = "shared"\n[[steps]]\nname = "two"\n',
            True,
        ),
    ],
)
def test_gpu_demand_tracks_effective_verifier_passes(
    step: bytes, needs_gpu: bool
) -> None:
    """Step overrides can leave a root GPU verifier unused by every pass."""
    task = TASK + b'gpus = 1\n[[steps]]\nname = "one"\n' + step
    if needs_gpu:
        with pytest.raises(ValueError, match="GPU"):
            _shape(toml=task)
    else:
        assert _shape(toml=task).machine_type == "e2-standard-32"


@pytest.mark.parametrize(
    "compose",
    [
        FileNotFoundError("missing layer"),
        ValueError("corrupt layer"),
        b"services: [",
        b"services: {main: {}, db: {cpus: bad}}",
        b"services: {main: {}, db: {mem_limit: bad}}",
        b"services: {main: {}, db: {scale: 0}}",
        b"services: {main: {}, db: {cpus: 1.0e+308, scale: 3}}",
    ],
    ids=["missing-blob", "corruption", "yaml", "cpu", "memory", "replicas", "overflow"],
)
async def test_hosted_compose_failure_leaves_no_partial_need(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compose: Exception | bytes
) -> None:
    """Unreadable Compose input cannot leave a task-only need in quota preflight."""
    path = "environment/docker-compose.yaml"

    async def read(_store: Any, _digest: str, patterns: list[str]) -> dict[str, bytes]:
        """A task that can be read on its own even if its Compose layer fails."""
        files = {"task.toml": TASK}
        if path in patterns:
            if isinstance(compose, Exception):
                raise compose
            files[path] = compose
        return files

    monkeypatch.setattr("ge_core.adapters.gcp_batch_runner.read_bundle_files", read)
    h = Harness(tmp_path)
    spec = _attempt(h, _contract())
    assert await h.runner.launch_need(spec) is None
    with pytest.raises(GcpBatchRefused):
        await h.runner._submit_shape(spec, [DIGEST], {}, spec.environment_kwargs)


@pytest.mark.parametrize(
    "limits",
    [
        b"cpus = 1\n",
        b"memory_mb = 2048\n",
        b"",
        b"cpus = 1\n[[steps]]\nname='two'\n"
        b"[steps.verifier.environment]\nmemory_mb=2048\n",
    ],
    ids=["cpu-only", "memory-only", "unlimited", "complementary-passes"],
)
def test_unsized_verifier_keeps_configured_host_in_quota(limits: bytes) -> None:
    """Even complementary declarations leave one unbounded resource per pass."""
    task = TASK + b"[[steps]]\nname='one'\n[steps.verifier.environment]\n" + limits
    shape = _shape(toml=task, machine_type="n2-standard-64")
    assert shape.machine_type == "n2-standard-64"
    assert launched_on(shape.need, "e2-standard-4") is None
    assert launched_on(shape.need, "n2d-standard-4") == "n2d-standard-64"


def test_an_unlimited_sidecar_keeps_a_hosted_team_on_the_configured_type() -> None:
    """A sidecar with no limit floors the team's VM as an unsized verifier does."""
    compose = {
        "environment/docker-compose.yaml": (
            b"services:\n  main: {}\n  db: {image: x}\n"
        )
    }
    task = with_compose(declared_task(TASK), compose, strict=True)
    shape = hosted_team_shape(
        task,
        _contract().descriptor(),
        machine_type="n2-standard-64",
        image_bytes=0,
        disk_floor=50,
        disk_cap=500,
        seconds_floor=0,
    )
    assert shape.machine_type == "n2-standard-64"


def test_verifier_limits_still_size_above_and_below_the_base() -> None:
    """A partial pass can raise demand and a fully sized one allows a smaller VM."""
    partial = TASK.replace(b"cpus = 1\nmemory_mb = 2048", b"cpus = 80")
    assert (
        _shape(toml=partial, machine_type="n2-standard-64").machine_type
        == "n2-standard-80"
    )
    assert _shape(machine_type="n2-standard-64").machine_type == "n2-standard-32"
