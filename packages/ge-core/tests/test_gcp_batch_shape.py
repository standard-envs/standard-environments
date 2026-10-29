"""A phase VM, disk and run limit follow what the task declares, not a default."""

from __future__ import annotations

import pytest

from ge_core.adapters.gcp_batch_runner import GcpBatchRunner
from ge_core.gcp_batch.placement import PlacementCandidate
from ge_core.gcp_batch.shape import (
    BATCH_MAX_RUN_SECONDS,
    GIB,
    boot_disk_gb,
    declared_task,
    run_seconds,
    sized_like,
)

#: 9e238c86 (payments-pipeline-fix-fork): killed at 4 h by the fixed maxRunDuration.
PAYMENTS = b"""
[agent]
timeout_sec = 28800.0
[verifier]
timeout_sec = 600.0
[environment]
cpus = 4
memory_mb = 8192
storage_mb = 10240
build_timeout_sec = 600.0
"""
#: dd51be4e (remotion-video-gen): 20 h agent, 8 vCPUs.
REMOTION = b"""
[agent]
timeout_sec = 72000.0
[verifier]
timeout_sec = 7200.0
[environment]
cpus = 8
memory_mb = 16384
storage_mb = 20480
build_timeout_sec = 3600.0
"""
FOUR_HOURS = 4 * 3600


def test_an_8h_agent_phase_outlives_the_old_4h_limit():
    """9e238c86 declared 28800 s; its agent phase needs more than that, not 14400."""
    limit = run_seconds("agent", declared_task(PAYMENTS), floor=FOUR_HOURS)
    assert limit > 28800 + 600
    assert limit < 28800 + 600 + 3600


def test_a_20h_agent_phase_gets_its_declared_time():
    assert run_seconds("agent", declared_task(REMOTION), floor=FOUR_HOURS) > 72000


def test_a_short_task_keeps_the_four_hour_floor():
    short = declared_task(b"[agent]\ntimeout_sec = 300.0\n")
    assert run_seconds("agent", short, floor=FOUR_HOURS) == FOUR_HOURS
    assert run_seconds("grader", short, floor=FOUR_HOURS) == FOUR_HOURS


def test_harbor_timeout_multipliers_scale_the_agent_clock():
    task = declared_task(PAYMENTS)
    plain = run_seconds("agent", task, floor=FOUR_HOURS)
    doubled = run_seconds(
        "agent", task, floor=FOUR_HOURS, multipliers={"agent_timeout_multiplier": 2.0}
    )
    assert doubled - plain == 28800


def test_a_task_over_batchs_ceiling_is_refused():
    huge = declared_task(b"[agent]\ntimeout_sec = 2000000.0\n")
    assert BATCH_MAX_RUN_SECONDS < 2_000_000
    with pytest.raises(ValueError, match="Batch ends a task after"):
        run_seconds("agent", huge, floor=FOUR_HOURS)


def test_flex_start_and_a3_use_the_shorter_ceiling():
    week_plus = declared_task(b"[agent]\ntimeout_sec = 700000.0\n")
    run_seconds("agent", week_plus, floor=FOUR_HOURS)
    with pytest.raises(ValueError):
        run_seconds("agent", week_plus, floor=FOUR_HOURS, short_ceiling=True)


def test_an_8_cpu_task_is_given_an_8_cpu_machine():
    """bf729067/dd51be4e died with "range of CPUs is from 0.01 to 4.00" on 4 vCPUs."""
    task = declared_task(REMOTION)
    assert sized_like("n2-standard-4", task.cpus, task.memory_mib) == "n2-standard-8"
    assert sized_like("c2d-standard-4", task.cpus, task.memory_mib) == "c2d-standard-8"


def test_a_task_that_fits_the_default_keeps_it():
    task = declared_task(PAYMENTS)
    assert sized_like("n2-standard-4", task.cpus, task.memory_mib) == "n2-standard-4"


def test_memory_beyond_the_standard_ratio_moves_to_highmem():
    assert sized_like("n2-standard-4", 4, 64 * 1024) == "n2-highmem-8"


def test_a_family_without_a_big_enough_row_has_no_answer():
    assert sized_like("e2-standard-4", 64, 0) is None
    assert sized_like("zz-standard-4", 4, 0) is None


def test_fallbacks_are_resized_not_left_too_small():
    """n2-standard-8 first; the c2d-standard-4 fallback would fail the CPU ask."""
    candidate = PlacementCandidate(
        region="us-east1", machine_types=["n2-standard-4", "c2d-standard-4"]
    )
    derived = GcpBatchRunner._try_list(
        None,
        candidate,
        "n2-standard-8",
        derived=True,  # type: ignore[arg-type]
    )
    assert derived == ["n2-standard-8", "c2d-standard-8"]
    named = GcpBatchRunner._try_list(None, candidate, "n2-standard-8")  # type: ignore[arg-type]
    assert named == ["n2-standard-8", "c2d-standard-4"]  # a named type keeps its list


def test_boot_disk_follows_the_image_bytes():
    """f7b5d84f's gitlab image is 72.4 GiB compressed against a 50 GB disk."""
    task = declared_task(PAYMENTS)
    disk = boot_disk_gb(task, int(73.3 * GIB), default=50, cap=500)
    assert disk >= 2 * 73 + 10 + 20
    assert boot_disk_gb(task, GIB, default=50, cap=500) == 50


def test_a_disk_over_the_estate_cap_is_refused():
    with pytest.raises(ValueError, match="estate cap"):
        boot_disk_gb(declared_task(PAYMENTS), 300 * GIB, default=50, cap=500)


async def _launched(tmp_path, monkeypatch, toml: bytes, **kwargs):
    """Submit through the adapter with *toml* as the task's task.toml."""
    from ge_core.gcp_batch.testing import Harness

    async def fake_read(_storage, _digest, _patterns):
        """*toml* as the task.toml of every digest."""
        return {"task.toml": toml}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", fake_read
    )
    h = Harness(tmp_path)
    handle = await h.launch(h.spec(**kwargs))
    return h, handle


async def test_submit_gives_an_8h_task_a_matching_batch_limit(tmp_path, monkeypatch):
    """An 8 h task (9e238c86): the Batch request carries the derived limit."""
    h, _ = await _launched(tmp_path, monkeypatch, PAYMENTS)
    [request] = h.batch.requests
    assert request.max_run_seconds > 28800 + 600


async def test_submit_sizes_the_vm_for_an_8_cpu_task(tmp_path, monkeypatch):
    """bf729067/dd51be4e: 8 declared vCPUs must not land on the 4 vCPU default."""
    h, _ = await _launched(tmp_path, monkeypatch, REMOTION)
    [request] = h.batch.requests
    assert request.machine_type.endswith("-8") or request.machine_type.endswith("-16")
    assert request.max_run_seconds > 72000


async def test_a_named_machine_type_wins_over_the_derived_size(tmp_path, monkeypatch):
    h, _ = await _launched(
        tmp_path, monkeypatch, REMOTION, machine_type="e2-standard-4"
    )
    [request] = h.batch.requests
    assert request.machine_type == "e2-standard-4"


def test_highmem_stops_where_the_family_sells_it():
    """e2-highmem stops at 16 vCPUs and n2d-highmem at 96: a bigger ask gets none."""
    assert sized_like("e2-standard-4", 32, 200 * 1024) is None
    assert sized_like("n2d-standard-4", 128, 900 * 1024) is None
    assert sized_like("e2-standard-4", 16, 100 * 1024) == "e2-highmem-16"


async def test_a_default_family_with_no_sizing_row_keeps_the_default(
    tmp_path, monkeypatch
):
    """n1 has no sizing row: an 8 vCPU task runs on the default, never refused."""
    from ge_core.gcp_batch.testing import Harness, batch_settings

    async def fake_read(_storage, _digest, _patterns):
        """The REMOTION task.toml for every digest."""
        return {"task.toml": REMOTION}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", fake_read
    )
    h = Harness(tmp_path, batch_settings(machine_type="n1-standard-4"))
    await h.launch(h.spec())
    [request] = h.batch.requests
    assert request.machine_type == "n1-standard-4"


LONG_GRADER = b"""
[agent]
timeout_sec = 72000
[verifier]
timeout_sec = 7200
"""


async def test_an_agent_vm_graded_in_place_also_outlives_the_verifier(
    tmp_path, monkeypatch
):
    """Graded in place, the verifier runs on the agent VM: its 2 h join the limit."""
    h, _ = await _launched(tmp_path, monkeypatch, LONG_GRADER, graded_in_place=True)
    [request] = h.batch.requests
    assert request.max_run_seconds > 72000 + 7200


async def test_a_regrade_only_submit_sizes_its_grader_like_a_fresh_run(
    tmp_path, monkeypatch
):
    """Parity with a fresh run: a regrade's grader VM takes the task's derived shape."""
    from uuid import uuid4

    from ge_core.gcp_batch.handle import GcpBatchHandle
    from ge_core.gcp_batch.manifest import TASK_PATH_SCHEME
    from ge_core.gcp_batch.testing import Harness

    async def fake_read(_storage, _digest, _patterns):
        """The REMOTION task.toml for every digest."""
        return {"task.toml": REMOTION}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", fake_read
    )
    h = Harness(tmp_path)
    spec = h.spec()
    spec = spec.model_copy(
        update={
            "harbor_job_config": {
                "tasks": spec.harbor_job_config["tasks"],
                "verifier": {"env": {"REWARDKIT_JUDGE": "codex"}},
                "source_jobs": [
                    {
                        "action": "regrade",
                        "type": "cas",
                        "path": f"{TASK_PATH_SCHEME}{'b' * 64}:{uuid4()}",
                    }
                ],
            }
        }
    )
    handle = await h.runner.submit(spec)
    assert handle.external_ref is not None
    typed = GcpBatchHandle.model_validate_json(handle.external_ref)
    assert typed.machine_type.endswith(("-8", "-16")) and typed.machine_type_derived
    assert typed.run_seconds.get("grader", 0) >= 7200
