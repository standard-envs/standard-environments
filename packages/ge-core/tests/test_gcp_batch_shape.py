"""A phase VM, disk and run limit follow what the task declares, not a default."""

from __future__ import annotations

from uuid import UUID

import pytest

from ge_core.adapters.gcp_batch_runner import GcpBatchRunner
from ge_core.gcp_batch.placement import PlacementCandidate, machine_vcpus
from ge_core.gcp_batch.shape import (
    BATCH_MAX_RUN_SECONDS,
    GIB,
    boot_disk_gb,
    declared_task,
    run_seconds,
    sized_like,
    type_memory_mib,
)
from ge_core.ports.runner import SettledPlacement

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
    """dd51be4e declares a 20 h agent; its agent phase gets more than that."""
    assert run_seconds("agent", declared_task(REMOTION), floor=FOUR_HOURS) > 72000


def test_a_short_task_keeps_the_four_hour_floor():
    """A 300 s task keeps the old 4 h limit on both phases."""
    short = declared_task(b"[agent]\ntimeout_sec = 300.0\n")
    assert run_seconds("agent", short, floor=FOUR_HOURS) == FOUR_HOURS
    assert run_seconds("grader", short, floor=FOUR_HOURS) == FOUR_HOURS


def test_harbor_timeout_multipliers_scale_the_agent_clock():
    """Harbor's agent multiplier of 2 adds the declared agent time once more."""
    task = declared_task(PAYMENTS)
    plain = run_seconds("agent", task, floor=FOUR_HOURS)
    doubled = run_seconds(
        "agent", task, floor=FOUR_HOURS, multipliers={"agent_timeout_multiplier": 2.0}
    )
    assert doubled - plain == 28800


def test_a_task_over_batchs_ceiling_is_refused():
    """An agent declaring more than 14 days is refused, naming Batch's ceiling."""
    huge = declared_task(b"[agent]\ntimeout_sec = 2000000.0\n")
    assert BATCH_MAX_RUN_SECONDS < 2_000_000
    with pytest.raises(ValueError, match="Batch ends a task after"):
        run_seconds("agent", huge, floor=FOUR_HOURS)


def test_flex_start_and_a3_use_the_shorter_ceiling():
    """An 8-day agent fits the 14-day ceiling but not FLEX_START's or A3's 7."""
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
    """A 4-CPU, 8 GiB task stays on the n2-standard-4 default."""
    task = declared_task(PAYMENTS)
    assert sized_like("n2-standard-4", task.cpus, task.memory_mib) == "n2-standard-4"


def test_memory_beyond_the_standard_ratio_moves_to_highmem():
    """64 GiB on 4 CPUs is past the standard ratio, so the type moves to highmem."""
    assert sized_like("n2-standard-4", 4, 64 * 1024) == "n2-highmem-8"


def test_a_family_without_a_big_enough_row_has_no_answer():
    """No type holds an ask too big for its family, or one from an unknown family."""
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
    """300 GiB of images needs a disk past the 500 GB estate cap and is refused."""
    with pytest.raises(ValueError, match="estate cap"):
        boot_disk_gb(declared_task(PAYMENTS), 300 * GIB, default=50, cap=500)


def _serving(monkeypatch, toml: bytes, files=None) -> None:
    """Make the bundle store answer every digest with *toml* and any *files*."""

    async def fake_read(_storage, _digest, patterns):
        """The asked-for files of every digest, as the bundle store answers."""
        stored = {"task.toml": toml, **(files or {})}
        return {path: data for path, data in stored.items() if path in patterns}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", fake_read
    )


async def _launched(
    tmp_path, monkeypatch, toml: bytes, *, files=None, attempts=None, **kwargs
):
    """Submit through the adapter with *toml* as the task.toml, plus any *files*, and
    *attempts* trials of it (the harness runs two, so a trial never runs alone)."""
    from ge_core.gcp_batch.testing import Harness

    _serving(monkeypatch, toml, files)
    h = Harness(tmp_path)
    spec = h.spec(**kwargs)
    if attempts:
        config = {**spec.harbor_job_config, "n_attempts": attempts}
        spec = spec.model_copy(update={"harbor_job_config": config})
    handle = await h.launch(spec)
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


async def test_a_run_groups_shared_machine_type_still_resizes_a_bigger_task(
    tmp_path, monkeypatch
):
    """f903077d: the worker stamps a group sibling with the group's n2-standard-4, and
    the 8-CPU task kept it ("only 4 CPUs"); the group's type is where sizing starts."""
    h, _ = await _launched(
        tmp_path,
        monkeypatch,
        REMOTION,
        machine_type="n2-standard-4",
        placement_machine_type="n2-standard-4",
        placement_candidate_index=0,
    )
    [request] = h.batch.requests
    assert request.machine_type == "n2-standard-8"


async def test_a_group_decided_on_a_gpu_shape_still_sizes_its_cpu_siblings(
    tmp_path, monkeypatch
):
    """07ab3de9: js-wt09 seeded the group on a T4 shape, and every 8-CPU sibling then
    sized from that string, matched no family and kept the default."""
    gpu = "n1-standard-4+nvidia-tesla-t4:1"
    h, _ = await _launched(
        tmp_path,
        monkeypatch,
        REMOTION,
        machine_type=gpu,
        placement_machine_type=gpu,
        placement_candidate_index=0,
    )
    [request] = h.batch.requests
    assert (
        request.machine_type == "e2-standard-8"
    )  # the harness family; the GPU string has none


class _GroupAt:
    """`PlacementDecisionObserver`'s contract for a group seeded on *machine_type*:
    a start on any other shape is answered with the group's decision."""

    def __init__(self, machine_type: str) -> None:
        """A decision at candidate 0 in *machine_type*."""
        self.decision = SettledPlacement(0, machine_type, None)

    async def cancel_requested(self) -> bool:
        """No cancel."""
        return False

    async def attempt_started(
        self, index, region, zone, machine_type, attempt, *, phase
    ):
        """The decision when this start's shape differs, as `attempt_started` does."""
        if phase != "agent" or self.decision.machine_type == machine_type:
            return None
        return self.decision

    async def attempt_ended(self, *args, **kwargs):
        """No re-rank."""
        return None

    async def current_placement(self):
        """The group's decision."""
        return self.decision


async def test_a_resized_sibling_keeps_its_size_when_its_group_answers(
    tmp_path, monkeypatch
):
    """Review of 34a6b8f: the group's observer answered n2-standard-4 to the sibling's
    n2-standard-8 start and the runner followed it back down; it fits the answer."""
    from ge_core.gcp_batch.testing import Harness

    async def fake_read(_storage, _digest, _patterns):
        """REMOTION as every digest's task.toml."""
        return {"task.toml": REMOTION}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", fake_read
    )
    h = Harness(tmp_path)
    spec = h.spec(
        machine_type="n2-standard-4",
        placement_machine_type="n2-standard-4",
        placement_candidate_index=0,
    )
    await h.launch(spec, _GroupAt("n2-standard-4"))
    assert [r.machine_type for r in h.batch.requests] == ["n2-standard-8"]


async def test_a_cpu_sibling_of_a_gpu_decided_group_keeps_its_cpu_type(
    tmp_path, monkeypatch
):
    """Codex on #1295: with 07ab3de9's observer attached, the T4 decision was fitted to
    the 8-CPU sibling as itself (4 vCPUs hold 4), so it chased a shape it cannot run."""
    from ge_core.gcp_batch.testing import Harness

    async def fake_read(_storage, _digest, _patterns):
        """REMOTION as every digest's task.toml."""
        return {"task.toml": REMOTION}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", fake_read
    )
    gpu = "n1-standard-4+nvidia-tesla-t4:1"
    h = Harness(tmp_path)
    spec = h.spec(
        machine_type=gpu, placement_machine_type=gpu, placement_candidate_index=0
    )
    await h.launch(spec, _GroupAt(gpu))
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-8"]


async def test_a_gpu_sibling_follows_a_cpu_group_only_to_its_place() -> None:
    """The mirror: a CPU decision is never a GPU sibling's shape, so only the group's
    candidate reaches it and the sibling keeps its own GPU type."""
    from ge_core.adapters.gcp_batch_runner import _SizedSiblingObserver

    sibling = _SizedSiblingObserver(
        _GroupAt("n2-standard-8"), "n1-standard-8+nvidia-tesla-t4:1"
    )
    assert await sibling.current_placement() == SettledPlacement(0, None, None)


async def test_a_run_groups_shared_machine_type_is_never_shrunk(tmp_path, monkeypatch):
    """A 2-CPU sibling running two trials at once keeps the group's n2-standard-4."""
    small = REMOTION.replace(b"cpus = 8", b"cpus = 2")
    h, _ = await _launched(
        tmp_path,
        monkeypatch,
        small,
        machine_type="n2-standard-4",
        placement_machine_type="n2-standard-4",
    )
    [request] = h.batch.requests
    assert request.machine_type == "n2-standard-4"


async def test_a_named_machine_type_wins_over_the_derived_size(tmp_path, monkeypatch):
    """A launch naming e2-standard-4 keeps it although the task declares 8 CPUs."""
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


#: ra-be80aadf (run-analysis evals): three helper steps and a master, each 6 h.
RUN_ANALYSIS = b"""
[agent]
timeout_sec = 21600.0
[verifier]
timeout_sec = 600.0
[environment]
build_timeout_sec = 1200.0
cpus = 4
memory_mb = 8192
storage_mb = 20480
[[steps]]
name = "helper-1"
[steps.agent]
timeout_sec = 21600.0
[[steps]]
name = "helper-2"
[steps.agent]
timeout_sec = 21600.0
[[steps]]
name = "helper-3"
[steps.agent]
timeout_sec = 21600.0
[[steps]]
name = "master"
[steps.agent]
timeout_sec = 21600.0
[steps.verifier]
timeout_sec = 3600.0
[steps.verifier.environment]
build_timeout_sec = 1200.0
cpus = 2
memory_mb = 4096
storage_mb = 8192
"""


def test_a_multi_step_task_counts_every_step_in_turn():
    """Harbor runs ra-be80aadf's four 6 h steps in turn, all in the agent phase."""
    task = declared_task(RUN_ANALYSIS)
    assert task.agent_sec == 4 * 21600
    assert task.verifier_sec == 3 * 600 + 3600
    assert run_seconds("agent", task, floor=FOUR_HOURS) > 4 * 21600
    assert (task.cpus, task.memory_mib, task.build_sec) == (4, 8192, 1200)
    assert task.verifier_build_sec == 1200


def test_graded_in_place_a_phase_counts_both_environment_builds():
    """ra-be80aadf builds its 1,200 s task and 1,200 s step-verifier images in turn."""
    from ge_core.gcp_batch.shape import PHASE_OVERHEAD_SECONDS, phase_seconds

    task = declared_task(RUN_ANALYSIS)
    body = task.agent_sec + task.verifier_sec
    assert phase_seconds("agent", task, graded_in_place=True) == (
        2400 + body + PHASE_OVERHEAD_SECONDS
    )
    assert (
        phase_seconds("agent", task) == 1200 + task.agent_sec + PHASE_OVERHEAD_SECONDS
    )


async def test_two_aliases_of_one_image_count_its_bytes_once(tmp_path, monkeypatch):
    """A tag and its digest alias name one remote (job 10807b35); it is stored once."""
    from ge_core.gcp_batch.testing import FakeImages, Harness

    async def fake_read(_storage, _digest, _patterns):
        """The PAYMENTS task.toml for every digest."""
        return {"task.toml": PAYMENTS}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", fake_read
    )
    h = Harness(tmp_path)
    h.images = FakeImages("sha256:" + "a" * 64)
    asked: list[str] = []

    async def compressed_bytes_for(reference: str) -> int:
        """100 GiB for every reference, recording each one asked."""
        asked.append(reference)
        return 100 * GIB

    h.images.compressed_bytes_for = compressed_bytes_for  # type: ignore[attr-defined]
    digest = "a" * 64
    remote = f"us-docker.pkg.dev/proj/ge/mcp-atlas-env@sha256:{digest}"
    images = {
        "mcp-atlas-env:0.2.0": remote,
        f"mcp-atlas-env:0.2.0@sha256:{digest}": remote,
    }
    s = h.runner._settings
    shape = await h.runner._derived_shape(
        h.spec(), ["sha256:" + "b" * 64], images, {}, "STANDARD"
    )
    assert asked == [remote]
    assert shape.boot_disk_gb == boot_disk_gb(
        declared_task(PAYMENTS),
        100 * GIB,
        default=s.boot_disk_gb,
        cap=s.boot_disk_gb_max,
    )


async def test_a_task_batch_cannot_hold_is_refused_before_anything_is_written(
    tmp_path, monkeypatch
):
    """A refusal leaves no secret or manifest for terminal cleanup to miss."""
    from uuid import uuid4

    from ge_core.adapters.gcp_batch_runner import GcpBatchRefused
    from ge_core.gcp_batch.testing import Harness

    async def fake_read(_storage, _digest, _patterns):
        """A task.toml whose agent alone outlasts Batch's 14-day ceiling."""
        return {"task.toml": b"[agent]\ntimeout_sec = 2000000.0\n"}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", fake_read
    )
    h = Harness(tmp_path)
    job_id = uuid4()
    with pytest.raises(GcpBatchRefused, match="Batch ends a task after"):
        await h.launch(h.spec(job_id))
    assert h.secrets.payloads == {}
    assert not [p for p in (tmp_path / "named").rglob("*") if str(job_id) in str(p)]


def test_five_attempts_on_four_at_once_run_in_two_waves():
    """92 Batch jobs ran 5 attempts of one task on Harbor's default of 4 at once."""
    from ge_core.gcp_batch.shape import trial_waves

    job = {"tasks": [{"path": "t"}], "agents": [{"name": "codex"}], "n_attempts": 5}
    assert trial_waves(job) == 2
    assert trial_waves({**job, "n_attempts": 4}) == 1
    task = declared_task(PAYMENTS)
    one = run_seconds("agent", task, floor=FOUR_HOURS)
    assert run_seconds("agent", task, floor=FOUR_HOURS, waves=2) == 2 * one


async def test_submit_gives_every_wave_of_trials_its_declared_time(
    tmp_path, monkeypatch
):
    """An 8 h task at 5 attempts on the runner's 2 at once runs 3 waves in one phase."""
    from ge_core.gcp_batch.handle import GcpBatchHandle
    from ge_core.gcp_batch.testing import Harness

    async def fake_read(_storage, _digest, _patterns):
        """The PAYMENTS task.toml for every digest."""
        return {"task.toml": PAYMENTS}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", fake_read
    )
    h = Harness(tmp_path)
    spec = h.spec()
    spec = spec.model_copy(
        update={"harbor_job_config": {**spec.harbor_job_config, "n_attempts": 5}}
    )
    handle = await h.runner.submit(spec)
    assert handle.external_ref is not None
    typed = GcpBatchHandle.model_validate_json(handle.external_ref)
    assert typed.run_seconds["agent"] >= 3 * 28800


def test_a_scalar_steps_value_is_ignored_not_raised():
    """`steps = 1` is valid TOML but no step list; the top-level clocks stand."""
    assert declared_task(b"steps = 1\n[agent]\ntimeout_sec = 600.0\n").agent_sec == 600


def test_a_stamped_concurrency_beats_the_runner_setting():
    """Harbor keeps the admitted stamp (`setdefault`): 5 attempts at 1 run 5 waves."""
    from ge_core.gcp_batch.shape import trial_waves

    job = {"tasks": [{"path": "t"}], "agents": [{"name": "codex"}], "n_attempts": 5}
    assert trial_waves({**job, "n_concurrent_trials": 1}, 4) == 5
    assert trial_waves(job, 4) == 2


async def test_an_unparseable_task_toml_keeps_the_default_shape(tmp_path, monkeypatch):
    """A task.toml that is not TOML is unreadable, as a missing one is: no refusal."""
    from ge_core.gcp_batch.testing import Harness

    async def fake_read(_storage, _digest, _patterns):
        """A task.toml cut off mid-table."""
        return {"task.toml": b"[agent\ntimeout_sec = "}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", fake_read
    )
    h = Harness(tmp_path)
    handle = await h.runner.submit(h.spec())
    assert handle.external_ref is not None


def test_harbors_deprecated_size_strings_are_read_like_harbor_reads_them():
    """algotune-lyapunov and go-oidc (CAS task.tomls) still write `memory = "16G"` and
    `storage = "20G"`, which Harbor converts to MB; sizing had read them as 0."""
    algotune = declared_task(
        b"[agent]\ntimeout_sec = 3600.0\n[environment]\nbuild_timeout_sec = 1800.0\n"
        b'cpus = 8\nmemory = "16G"\n'
    )
    go_oidc = declared_task(
        b'[environment]\nbuild_timeout_sec = 600.0\ncpus = 2\nmemory = "8G"\n'
        b'storage = "20G"\n'
    )
    assert (algotune.cpus, algotune.memory_mib) == (8, 16384)
    assert (go_oidc.memory_mib, go_oidc.storage_mib) == (8192, 20480)


#: 7c298b0f (diffusiondpo-fork): its grader builds tests/Dockerfile.
DIFFUSIONDPO = b"""
[agent]
timeout_sec = 3600.0
[verifier]
environment_mode = "separate"
timeout_sec = 120.0
[verifier.environment]
build_timeout_sec = 600.0
network_mode = "no-network"
[environment]
docker_image = "research-code-bench-env:0.1.0"
cpus = 2
memory_mb = 8192
storage_mb = 10240
"""


def test_a_built_verifier_phase_gets_four_times_its_image_bytes():
    """7c298b0f ran out of disk on 56 GB with 6.67 + 6.24 GiB of images."""
    task = declared_task(DIFFUSIONDPO)
    assert task.builds_verifier
    images = int((6.67 + 6.24) * GIB)
    assert boot_disk_gb(task, images, default=50, cap=500) == 82


def test_a_verifier_environment_without_a_mode_is_built_like_harbor_infers():
    """Harbor treats a declared [verifier.environment] with no mode as separate."""
    task = declared_task(DIFFUSIONDPO.replace(b'environment_mode = "separate"\n', b""))
    assert task.builds_verifier


def test_a_step_with_its_own_separate_verifier_is_built():
    """A [[steps]] verifier that sets its own environment builds on the grader VM."""
    task = declared_task(
        b"""
[environment]
docker_image = "env:1"
[[steps]]
name = "one"
[steps.verifier]
environment_mode = "separate"
[steps.verifier.environment]
build_timeout_sec = 300.0
"""
    )
    assert task.builds_verifier


def test_a_prebuilt_verifier_keeps_twice_its_image_bytes():
    """A verifier that is only pulled adds no build output to the disk."""
    task = declared_task(
        DIFFUSIONDPO.replace(b"network_mode", b'docker_image = "g:1"\nnetwork_mode', 1)
    )
    assert not task.builds_verifier
    assert boot_disk_gb(task, 13 * GIB, default=50, cap=500) == 56


#: A 2-CPU, 4 GiB task: most Batch trials declare 2 CPUs (1,792 of 4,120, 2026-11-01).
SMALL = b"""
[agent]
timeout_sec = 1800.0
[environment]
cpus = 2
memory_mb = 4096
"""


def test_one_trial_sizes_down_to_its_declaration_plus_the_host_reserve():
    """The configured type names the family: one trial gets the cheapest step that
    holds its declaration and the VM's own processes, highmem included."""
    from ge_core.gcp_batch.shape import sized_for

    assert sized_for("n2-standard-4", 2, 4096, at_once=1) == "n2-standard-2"
    assert sized_for("n2-standard-4", 2, 8192, at_once=1) == "n2-highmem-2"
    assert sized_for("n2-standard-4", 1, 2048, at_once=1) == "n2-standard-2"
    assert sized_for("n2-standard-4", 4, 8192, at_once=1) == "n2-standard-4"
    assert sized_for("n2-standard-4", 8, 16384, at_once=1) == "n2-standard-8"
    assert sized_for("e2-standard-4", 2, 4096, at_once=1) == "e2-standard-2"


def test_several_trials_at_once_never_go_below_the_configured_type():
    """Four 2-CPU, 8 GiB trials at once share the VM: they keep n2-standard-4."""
    from ge_core.gcp_batch.shape import sized_for

    assert sized_for("n2-standard-4", 2, 8192, at_once=4) == "n2-standard-4"
    assert sized_for("n2-standard-4", 8, 16384, at_once=4) == "n2-standard-8"


def test_a_declaration_missing_a_dimension_keeps_the_configured_type():
    """Harbor leaves an undeclared CPU or memory size unlimited, so one trial that
    declares only memory (4 tasks in 60 days) never shrinks below the configured."""
    from ge_core.gcp_batch.shape import sized_for

    assert sized_for("n2-standard-4", 0, 2048, at_once=1) == "n2-standard-4"
    assert sized_for("n2-standard-4", 1, 0, at_once=1) == "n2-standard-4"
    assert sized_for("n2-standard-4", 0, 30000, at_once=1) == "n2-highmem-4"


def test_a_need_only_the_reserve_overflows_keeps_the_declaration():
    """128 GiB fills e2's largest highmem type: it runs there, as today, not refused."""
    from ge_core.gcp_batch.shape import sized_for

    assert sized_for("e2-standard-4", 16, 128 * 1024, at_once=1) == "e2-highmem-16"


def test_trials_at_once_reads_what_trial_waves_reads():
    """Tasks x agents x attempts, capped by the job's stamp, else the runner's."""
    from ge_core.gcp_batch.shape import trials_at_once

    one = {"tasks": [{"path": "t"}], "agents": [{"name": "a"}], "n_attempts": 1}
    assert trials_at_once(one, 4) == 1
    assert trials_at_once({**one, "n_attempts": 5}, 4) == 4
    assert trials_at_once({**one, "n_attempts": 5, "n_concurrent_trials": 1}, 4) == 1
    assert trials_at_once({**one, "n_attempts": 0}, 4) == 1


def test_a_smaller_derived_type_resizes_its_fallbacks_down_too():
    """A derived e2-standard-2 falling back to N2 asks n2-standard-2, not -4."""
    candidate = PlacementCandidate(
        region="us-east1", machine_types=["e2-standard-4", "n2-standard-4"]
    )
    tried = GcpBatchRunner._try_list(
        None,
        candidate,
        "e2-standard-2",
        derived=True,  # type: ignore[arg-type]
    )
    assert tried == ["e2-standard-2", "n2-standard-2"]


async def _one_trial(tmp_path, monkeypatch, toml: bytes, observer=None, **kwargs):
    """Submit a one-trial job (one task, agent and attempt) with *toml* as task.toml."""
    from ge_core.gcp_batch.testing import Harness

    async def fake_read(_storage, _digest, _patterns):
        """*toml* as the task.toml of every digest."""
        return {"task.toml": toml}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", fake_read
    )
    h = Harness(tmp_path)
    spec = h.spec(**kwargs)
    spec = spec.model_copy(
        update={"harbor_job_config": {**spec.harbor_job_config, "n_attempts": 1}}
    )
    await h.launch(spec, observer)
    return h


async def test_a_one_trial_job_runs_on_the_smallest_type_holding_its_task(
    tmp_path, monkeypatch
):
    """A 2-CPU, 4 GiB task alone on its VM gets e2-standard-2, not the e2-standard-4."""
    h = await _one_trial(tmp_path, monkeypatch, SMALL)
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-2"]


async def test_a_one_trial_job_declaring_nothing_keeps_the_configured_type(
    tmp_path, monkeypatch
):
    """No declared size, nothing to size from: the configured type stands."""
    h = await _one_trial(tmp_path, monkeypatch, b"[agent]\ntimeout_sec = 60.0\n")
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-4"]


async def test_a_one_trial_sibling_sizes_down_inside_its_groups_family(
    tmp_path, monkeypatch
):
    """A 2-CPU, 4 GiB sibling of a group on n2-standard-4 asks n2-standard-2 there,
    and the group's answer is fitted to that size instead of pulling it back up."""
    h = await _one_trial(
        tmp_path,
        monkeypatch,
        SMALL,
        _GroupAt("n2-standard-4"),
        machine_type="n2-standard-4",
        placement_machine_type="n2-standard-4",
        placement_candidate_index=0,
    )
    assert [r.machine_type for r in h.batch.requests] == ["n2-standard-2"]


async def test_a_group_move_to_another_family_gives_its_smallest_holding_type():
    """The group moves to c2d-standard-8; an n2-standard-2 sibling follows as c2d-2."""
    from ge_core.adapters.gcp_batch_runner import _SizedSiblingObserver

    sibling = _SizedSiblingObserver(_GroupAt("c2d-standard-8"), "n2-standard-2")
    assert await sibling.current_placement() == SettledPlacement(
        0, "c2d-standard-2", None
    )


#: A 4-CPU task graded by a 1-CPU separate verifier: the grader re-runs only that.
SMALL_VERIFIER = b"""
[agent]
timeout_sec = 1800.0
[environment]
cpus = 4
memory_mb = 8192
[verifier]
environment_mode = "separate"
[verifier.environment]
cpus = 1
memory_mb = 2048
"""
#: A separate verifier whose table declares no size: Harbor gives it no limit.
UNSIZED_VERIFIER = SMALL.replace(
    b"[environment]",
    b'[verifier]\nenvironment_mode = "separate"\n'
    b"[verifier.environment]\nbuild_timeout_sec = 300.0\n[environment]",
)


def test_each_phase_declares_what_it_runs():
    """The agent runs the task environment; the grader runs a separate verifier when
    there is one (Harbor's `resolve_effective_verifier_env_config`), else the task's."""
    small = declared_task(SMALL_VERIFIER)
    assert (small.task_cpus, small.task_memory_mib) == (4, 8192)
    assert (small.grader_cpus, small.grader_memory_mib) == (1, 2048)
    unsized = declared_task(UNSIZED_VERIFIER)
    assert (unsized.grader_cpus, unsized.grader_memory_mib) == (0, 0)
    tableless = declared_task(SMALL + b'[verifier]\nenvironment_mode = "separate"\n')
    assert (tableless.grader_cpus, tableless.grader_memory_mib) == (2, 4096)
    shared = declared_task(SMALL)
    assert (shared.grader_cpus, shared.grader_memory_mib) == (2, 4096)
    # ra-be80aadf: three shared helper steps re-run the 4-CPU task, the master's own
    # verifier declares 2: the grader holds the largest pass.
    steps = declared_task(RUN_ANALYSIS)
    assert (steps.grader_cpus, steps.grader_memory_mib) == (4, 8192)


#: Two steps whose verifiers each declare one size: CPUs on one, memory on the other.
SPLIT_PASSES = b"""
[agent]
timeout_sec = 1800.0
[environment]
cpus = 4
memory_mb = 8192
[[steps]]
name = "cpus-only"
[steps.verifier.environment]
cpus = 1
[[steps]]
name = "memory-only"
[steps.verifier.environment]
memory_mb = 2048
"""


def test_a_verify_pass_missing_a_dimension_leaves_the_grader_undeclared():
    """Harbor leaves each pass's undeclared size unlimited, so a CPU-only pass and a
    memory-only pass never add up to a declaration the grader could shrink to."""
    split = declared_task(SPLIT_PASSES)
    assert (split.grader_cpus, split.grader_memory_mib) == (0, 0)


async def _graded(tmp_path, monkeypatch, toml: bytes):
    """One trial of *toml* through its agent phase to its grader's first request."""
    from ge_core.gcp_batch.handle import GcpBatchHandle
    from ge_core.gcp_batch.manifest import BatchPhase
    from ge_core.gcp_batch.testing import Harness
    from ge_core.ports.runner import RunStatus

    async def fake_read(_storage, _digest, _patterns):
        """*toml* as the task.toml of every digest."""
        return {"task.toml": toml}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", fake_read
    )
    h = Harness(tmp_path)
    spec = h.spec()
    spec = spec.model_copy(
        update={"harbor_job_config": {**spec.harbor_job_config, "n_attempts": 1}}
    )
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), "SUCCEEDED")
    await h.ship_done(spec.job_id, BatchPhase.AGENT, status=RunStatus.SUCCEEDED)
    handle = await h.runner.status(handle)
    assert handle.external_ref is not None
    return h, GcpBatchHandle.model_validate_json(handle.external_ref)


async def test_a_small_separate_verifier_gets_its_own_smaller_grader(
    tmp_path, monkeypatch
):
    """The 4-CPU task's agent keeps 4 vCPUs; its 1-CPU verifier grades on 2."""
    h, typed = await _graded(tmp_path, monkeypatch, SMALL_VERIFIER)
    assert [r.machine_type for r in h.batch.requests] == [
        "e2-standard-4",
        "e2-standard-2",
    ]
    assert typed.grader is not None and typed.grader.machine_type == "e2-standard-2"


async def test_an_unsized_separate_verifier_grades_on_the_configured_type(
    tmp_path, monkeypatch
):
    """A verifier with no declared size has no container limit: it gets the
    configured type, not the smaller one its agent was sized to."""
    h, _ = await _graded(tmp_path, monkeypatch, UNSIZED_VERIFIER)
    assert [r.machine_type for r in h.batch.requests] == [
        "e2-standard-2",
        "e2-standard-4",
    ]


async def test_a_shared_verifier_grades_on_its_tasks_size(tmp_path, monkeypatch):
    """Shared mode replays into the task environment: both phases take one shape."""
    h, typed = await _graded(tmp_path, monkeypatch, SMALL)
    assert [r.machine_type for r in h.batch.requests] == [
        "e2-standard-2",
        "e2-standard-2",
    ]
    assert typed.grader_machine_type is None


async def test_graded_in_place_one_shape_holds_task_and_verifier(tmp_path, monkeypatch):
    """Graded in place there is no grader VM: the agent's holds both environments."""
    h, handle = await _launched(
        tmp_path, monkeypatch, SMALL_VERIFIER, graded_in_place=True
    )
    from ge_core.gcp_batch.handle import GcpBatchHandle

    assert handle.external_ref is not None
    typed = GcpBatchHandle.model_validate_json(handle.external_ref)
    assert typed.grader_machine_type is None
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-4"]


def test_a_handle_without_a_grader_type_grades_on_the_agents(tmp_path):
    """Handles written before the grader had its own type keep grading where the
    agent ran; one that names it grades there."""
    from uuid import uuid4

    from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
    from ge_core.gcp_batch.manifest import BatchPhase
    from ge_core.gcp_batch.testing import Harness

    h = Harness(tmp_path)
    old = GcpBatchHandle(
        job_id=uuid4(),
        project="p",
        region="us-east1",
        bucket="b",
        machine_type="n2-standard-4",
        phase=BatchPhase.GRADER,
        agent=PhaseRecord(),
    )
    assert h.runner._machine_type_of(old, BatchPhase.GRADER) == "n2-standard-4"
    raw = old.model_dump() | {"grader_machine_type": "n2-standard-2"}
    new = GcpBatchHandle.model_validate(raw)
    assert h.runner._machine_type_of(new, BatchPhase.GRADER) == "n2-standard-2"
    assert h.runner._machine_type_of(new, BatchPhase.AGENT) == "n2-standard-4"


#: A 4-CPU, 8 GiB task graded in its own environment (shared mode).
FOUR = b"""
[agent]
timeout_sec = 1800.0
[environment]
cpus = 4
memory_mb = 8192
"""


async def _graded_with(tmp_path, monkeypatch, toml: bytes, attempts=1, **kwargs):
    """`_graded` for a launch of *attempts* trials carrying *kwargs*; also the
    phases' manifests."""
    from ge_core.gcp_batch.handle import GcpBatchHandle
    from ge_core.gcp_batch.manifest import BatchPhase, manifest_object
    from ge_core.gcp_batch.testing import Harness
    from ge_core.ports.runner import RunStatus

    async def fake_read(_storage, _digest, _patterns):
        """*toml* as the task.toml of every digest."""
        return {"task.toml": toml}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", fake_read
    )
    h = Harness(tmp_path)
    spec = h.spec(job_id=UUID(int=7), **kwargs)
    spec = spec.model_copy(
        update={"harbor_job_config": {**spec.harbor_job_config, "n_attempts": attempts}}
    )
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), "SUCCEEDED")
    await h.ship_done(spec.job_id, BatchPhase.AGENT, status=RunStatus.SUCCEEDED)
    handle = await h.runner.status(handle)
    assert handle.external_ref is not None
    manifests = {
        phase: await h.named.read(manifest_object(spec.job_id, phase))
        for phase in BatchPhase
    }
    return h, GcpBatchHandle.model_validate_json(handle.external_ref), manifests


async def test_a_grader_that_peaked_low_gets_a_smaller_vm_and_matching_limits(
    tmp_path, monkeypatch
):
    """A 4-CPU grader that peaked at 0.9 cores and 1,800 MiB grades on 2 vCPUs under a
    2-CPU, 6 GiB limit; the agent and the grader's Harbor config do not change."""
    import json

    from ge_core.gcp_batch.manifest import (
        GRADER_PEAK,
        BatchPhase,
        ContainerLimits,
        PhaseManifest,
    )
    from ge_core.harbor.guarded_environment import (
        CONTAINER_CPUS_ENV,
        CONTAINER_MEMORY_ENV,
    )

    peak = {GRADER_PEAK: {"cores": 0.9, "memory_mib": 1800}}
    h, typed, lowered = await _graded_with(tmp_path / "a", monkeypatch, FOUR, **peak)
    assert [r.machine_type for r in h.batch.requests] == [
        "e2-standard-4",
        "e2-standard-2",
    ]
    grader = PhaseManifest.model_validate_json(lowered[BatchPhase.GRADER])
    assert typed.grader_limits == ContainerLimits(cpus=2, memory_mib=6144)
    # The grader's Batch job carries them; a worker without this change never sets
    # them, and no manifest grows a field an older runner would refuse.
    assert _limit_env(h.batch.requests[1]) == {
        CONTAINER_CPUS_ENV: "2",
        CONTAINER_MEMORY_ENV: "6144",
    }
    assert _limit_env(h.batch.requests[0]) == {}
    assert all("container_limits" not in json.loads(m) for m in lowered.values())
    h2, _, declared = await _graded_with(tmp_path / "b", monkeypatch, FOUR)
    assert _limit_env(h2.batch.requests[1]) == {}
    unlowered = PhaseManifest.model_validate_json(declared[BatchPhase.GRADER])
    assert grader.harbor_job_config == unlowered.harbor_job_config


def _limit_env(request) -> dict[str, str]:
    """The container-limit variables a Batch job request carries."""
    from ge_core.harbor.guarded_environment import (
        CONTAINER_CPUS_ENV,
        CONTAINER_MEMORY_ENV,
    )

    names = (CONTAINER_CPUS_ENV, CONTAINER_MEMORY_ENV)
    return {k: v for k, v in request.plain_env.items() if k in names}


#: Codex's PR 1374 example: two 2-CPU, 2 GiB trials at once, whose low peak finds a
#: smaller VM that still takes their declared limits.
TWO_SMALL = b"""
[agent]
timeout_sec = 1800.0
[environment]
cpus = 2
memory_mb = 2048
"""


async def test_a_grader_shrinks_only_under_limits_that_mark_and_watch_it(
    tmp_path, monkeypatch
):
    """A smaller measured VM is taken only with a lowered limit: that is what fails a
    killed or timed-out grade closed and keeps the run out of later peaks."""
    from ge_core.gcp_batch.manifest import GRADER_PEAK

    peak = {GRADER_PEAK: {"cores": 0.9, "memory_mib": 1800}}
    _, plain, _ = await _graded_with(tmp_path / "plain", monkeypatch, TWO_SMALL, 2)
    _, typed, _ = await _graded_with(
        tmp_path / "peak", monkeypatch, TWO_SMALL, 2, **peak
    )
    assert typed.grader_limits is None
    assert typed.grader_machine_type == plain.grader_machine_type


async def test_a_gpu_agents_cpu_grader_is_sized_like_a_cpu_jobs(tmp_path, monkeypatch):
    """All 21 GPU jobs to 2026-11-01 put the GPU on the agent alone: their CPU grader
    gets the type and lowered limits a CPU job's would, and the agent keeps its GPU."""
    from ge_core.gcp_batch.manifest import GRADER_PEAK

    peak = {GRADER_PEAK: {"cores": 0.9, "memory_mib": 1800}}
    agent_gpu = {"agent": {"count": 1, "types": ["T4", "L4"]}}
    _, cpu, _ = await _graded_with(tmp_path / "cpu", monkeypatch, FOUR, 2, **peak)
    _, gpu, _ = await _graded_with(
        tmp_path / "gpu", monkeypatch, FOUR, 2, gpus=agent_gpu, **peak
    )
    assert cpu.grader_machine_type and cpu.grader_limits is not None
    assert gpu.gpu_shapes.get("agent") and "grader" not in gpu.gpu_shapes
    assert (gpu.grader_machine_type, gpu.grader_limits) == (
        cpu.grader_machine_type,
        cpu.grader_limits,
    )
    # The reverse, which admission allows though no job has used it: a CPU agent.
    grader_gpu = {"grader": {"count": 1, "types": ["T4", "L4"]}}
    _, other, _ = await _graded_with(
        tmp_path / "grader-gpu", monkeypatch, SMALL, 1, gpus=grader_gpu
    )
    _, plain, _ = await _graded_with(tmp_path / "plain", monkeypatch, SMALL, 1)
    assert plain.machine_type_derived and other.gpu_shapes.get("grader")
    assert (other.machine_type, other.machine_type_derived) == (
        plain.machine_type,
        True,
    )
    assert other.grader_limits is None


class _Endings:
    """A launch meter that keeps the phase endings a runner reports."""

    def __init__(self) -> None:
        """Start with none."""
        self.endings: list = []

    async def launched(self, _record) -> None:
        """Launches are not what these tests read."""

    async def ended(self, ending) -> None:
        """Keep *ending*."""
        self.endings.append(ending)


async def _grade_to_end(h, typed, usage):
    """Finish *typed*'s grader with *usage* (None: no usage.json) and its status."""
    from ge_core.gcp_batch.manifest import BatchPhase, usage_object
    from ge_core.ports.runner import RunHandle, RunStatus

    handle = RunHandle(job_id=typed.job_id, external_ref=typed.model_dump_json())
    grader = h.job_name(typed.job_id, BatchPhase.GRADER)
    h.batch.set_state(grader, "RUNNING")
    handle = await h.runner.status(handle)
    h.batch.set_state(grader, "SUCCEEDED")
    if usage is not None:
        await h.named.write(
            usage_object(typed.job_id, BatchPhase.GRADER),
            usage.model_dump_json().encode(),
        )
    await h.ship_done(typed.job_id, BatchPhase.GRADER, status=RunStatus.SUCCEEDED)
    return await h.runner.status(handle)


@pytest.mark.parametrize(
    ("lowered", "usage", "kept"),
    [
        (True, {"oom_kills": 1}, False),
        (True, None, False),
        (True, {"oom_watched": False}, False),
        (True, {"verifier_timeouts": 1}, False),
        (True, {}, True),
        (False, {"oom_kills": 1}, True),
        (False, None, True),
    ],
)
async def test_a_grade_under_lowered_limits_stands_only_when_seen_unkilled(
    tmp_path, monkeypatch, lowered, usage, kept
):
    """Under limits lowered to a peak, a kill, verifier timeout, missing usage.json or
    unwatched OOM stream regrades at the platform's cost; else the grade stands."""
    from ge_core.gcp_batch.manifest import GRADER_PEAK
    from ge_core.gcp_batch.usage import PhaseUsage
    from ge_core.ports.runner import RunStatus
    from ge_core.retry_policy import retry_policy_row

    peak = {GRADER_PEAK: {"cores": 0.9, "memory_mib": 1800}} if lowered else {}
    h, typed, _ = await _graded_with(tmp_path, monkeypatch, FOUR, attempts=2, **peak)
    assert (typed.grader_limits is not None) is lowered
    used = None if usage is None else PhaseUsage(**usage)
    meter = _Endings()
    h.runner.use_launch_meter(meter)
    handle = await _grade_to_end(h, typed, used)
    # A rejected grade is no completed (user-paid) attempt: the terminal sweep closes
    # it with the job's platform-paid reason, from the state the phase report gives.
    report = await h.runner.provider_metadata(typed.job_id)
    assert report is not None
    assert [e.completed for e in meter.endings] == ([True] if kept else [])
    assert report["phases"]["grader"]["state"] == ("SUCCEEDED" if kept else "FAILED")
    if kept:
        assert handle.status is RunStatus.SUCCEEDED
    else:
        assert handle.status is RunStatus.FAILED
        assert (
            handle.failure_stage,
            handle.failure_reason,
            handle.failure_retryable,
        ) == ("grader", "grader_lowered_limit_failure", True)
        row = retry_policy_row("grader_lowered_limit_failure", "grader")
        assert row is not None and row.automatic


@pytest.mark.parametrize(
    "peak", [{"cores": 1.5, "memory_mib": 3000}, {"cores": 3.5, "memory_mib": 7900}]
)
async def test_a_measured_peak_never_keeps_or_grows_the_graders_type(
    tmp_path, monkeypatch, peak
):
    """Summed over the harness's two trials at once, a peak that only refills the
    unmeasured type sets no limits, and one near the declaration never grows it."""

    from ge_core.gcp_batch.manifest import GRADER_PEAK

    h, typed, manifests = await _graded_with(
        tmp_path, monkeypatch, FOUR, attempts=2, **{GRADER_PEAK: peak}
    )
    assert [r.machine_type for r in h.batch.requests] == [
        "e2-standard-4",
        "e2-standard-4",
    ]
    assert typed.grader_machine_type is None
    assert typed.grader_limits is None
    assert _limit_env(h.batch.requests[1]) == {}


async def test_a_peak_at_or_above_the_declaration_keeps_it(tmp_path, monkeypatch):
    """Measured above what the task declares: the declaration's size, no limit."""

    from ge_core.gcp_batch.manifest import GRADER_PEAK

    peak = {GRADER_PEAK: {"cores": 6.2, "memory_mib": 12000}}
    h, typed, manifests = await _graded_with(tmp_path, monkeypatch, FOUR, **peak)
    assert [r.machine_type for r in h.batch.requests] == [
        "e2-standard-4",
        "e2-standard-4",
    ]
    assert typed.grader_machine_type is None
    assert typed.grader_limits is None
    assert _limit_env(h.batch.requests[1]) == {}


#: `main` asks 2 CPUs and 6 GiB in task.toml, its Docker-in-Docker sidecar 8 CPUs and
#: 16 GiB: a Compose whose services need more than the task's own sizes.
TAU = (
    b'schema_version = "1.4"\n[task]\nname = "test/sizing"\nversion = "1.0.0"\n'
    b'description = "sizing fixture"\nauthors = []\nkeywords = []\n[metadata]\n'
    b"[environment]\ncpus = 2\nmemory_mb = 6144\n"
)
COMPOSE = "environment/docker-compose.yaml"
TAU_COMPOSE = b"""services:
  main:
    volumes: [work:/work]
  docker:
    image: docker:dind
    cpus: 8
    mem_limit: 16g
volumes:
  work: {}
"""
#: Just under e2-standard-4's 16 GiB, so any CPU or memory a sidecar adds shows.
FULL = TAU.replace(b"cpus = 2\nmemory_mb = 6144", b"cpus = 4\nmemory_mb = 15360")


@pytest.mark.parametrize("in_place", [False, True])
async def test_a_sidecars_limits_size_the_agent_vm(tmp_path, monkeypatch, in_place):
    """tau's 8-CPU sidecar needs a VM holding main and the sidecar, in place or not."""
    h, _ = await _launched(
        tmp_path,
        monkeypatch,
        TAU,
        files={COMPOSE: TAU_COMPOSE},
        graded_in_place=in_place,
    )
    [request] = h.batch.requests
    assert machine_vcpus(request.machine_type) >= 2 + 8
    assert type_memory_mib(request.machine_type) >= 6144 + 16 * 1024


@pytest.mark.parametrize(
    "limits",
    [
        "    cpus: 6\n",
        "    deploy: {resources: {limits: {cpus: '12', memory: 1g}}}\n",
    ],
)
async def test_the_vm_has_at_least_a_services_cpu_limit(tmp_path, monkeypatch, limits):
    """Docker refuses a container CPU limit above the VM's vCPUs, so one service's
    `cpus` over task.toml's 2 sets the floor."""
    compose = f"services:\n  main: {{}}\n  db:\n    image: x\n{limits}".encode()
    h, _ = await _launched(tmp_path, monkeypatch, TAU, files={COMPOSE: compose})
    [request] = h.batch.requests
    wanted = 12 if "12" in limits else 6
    assert machine_vcpus(request.machine_type) >= wanted


def test_the_runner_counts_the_services_task_resources_counts(tmp_path):
    """Admission's frozen size is the runner's need plus the host's 1 CPU and 2 GiB."""
    from ge_core.adapters.gcp_batch_runner import _with_compose
    from ge_core.task_resources import task_resources

    (tmp_path / "task.toml").write_bytes(TAU)
    (tmp_path / "environment").mkdir()
    (tmp_path / COMPOSE).write_bytes(TAU_COMPOSE)
    need = _with_compose(declared_task(TAU), {COMPOSE: TAU_COMPOSE})
    frozen = task_resources(tmp_path)
    assert (need.compose_cpus, need.compose_memory_mib) == (10, 6144 + 16384)
    assert frozen.vcpus >= need.compose_cpus + 1
    assert frozen.memory_mib == need.compose_memory_mib + 2048


async def test_a_task_without_a_compose_keeps_its_machine(tmp_path, monkeypatch):
    """No Compose file: the machine task.toml alone sizes."""
    h, _ = await _launched(tmp_path, monkeypatch, FULL)
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-4"]


#: 12 GiB of the type's 16 GiB: room for a 1 GiB sidecar and the 2 GiB host reserve.
ROOMY = TAU.replace(b"cpus = 2\nmemory_mb = 6144", b"cpus = 4\nmemory_mb = 12288")


@pytest.mark.parametrize(
    ("toml", "compose"),
    [
        (FULL, b"services:\n  main: {}\n  db:\n    image: x\n"),
        (ROOMY, b"services:\n  main: {}\n  db:\n    image: x\n    mem_limit: 1g\n"),
    ],
    ids=["no limits", "memory only"],
)
async def test_a_compose_adding_no_cpu_or_memory_keeps_the_machine(
    tmp_path, monkeypatch, toml, compose
):
    """An unlimited sidecar runs unbounded, so it adds nothing (task_resources charges
    it 2 CPUs and 4 GiB), and a memory limit alone adds no CPUs."""
    h, _ = await _launched(tmp_path, monkeypatch, toml, files={COMPOSE: compose})
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-4"]


async def test_a_limit_filled_by_a_variable_keeps_the_task_tomls_machine(
    tmp_path, monkeypatch
):
    """sop-bench writes `cpus: ${CPUS}`, which Harbor fills and sizing cannot read: the
    8 CPUs task.toml declares still size the VM, not the default."""
    compose = b"services:\n  main:\n    cpus: '${CPUS}'\n  db:\n    image: x\n"
    big = TAU.replace(b"cpus = 2\nmemory_mb = 6144", b"cpus = 8\nmemory_mb = 16384")
    h, _ = await _launched(tmp_path, monkeypatch, big, files={COMPOSE: compose})
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-8"]


#: task.toml with no `[environment]` size, and with CPUs but no memory.
BARE = TAU.replace(b"[environment]\ncpus = 2\nmemory_mb = 6144\n", b"")
CPUS_ONLY = TAU.replace(b"memory_mb = 6144\n", b"")


@pytest.mark.parametrize("attempts", [1, 2])
@pytest.mark.parametrize(
    ("toml", "limits"),
    [(BARE, "cpus: 1\n    mem_limit: 1g"), (CPUS_ONLY, "mem_limit: 1g")],
    ids=["no size", "no memory"],
)
async def test_a_small_sidecar_never_shrinks_the_vm_below_task_tomls(
    tmp_path, monkeypatch, toml, limits, attempts
):
    """Harbor leaves a size task.toml omits unlimited, so the base type stays the floor
    and a sidecar's limits cannot turn the task into a fully declared, smaller one."""
    compose = f"services:\n  main: {{}}\n  db:\n    image: x\n    {limits}\n".encode()
    h, _ = await _launched(
        tmp_path, monkeypatch, toml, files={COMPOSE: compose}, attempts=attempts
    )
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-4"]


@pytest.mark.parametrize("attempts", [1, 2])
async def test_a_big_sidecar_still_raises_an_unsized_mains_vm(
    tmp_path, monkeypatch, attempts
):
    """With no size for `main`, an 8-CPU sidecar still needs a VM holding its limit."""
    compose = b"services:\n  main: {}\n  db:\n    image: x\n    cpus: 8\n"
    h, _ = await _launched(
        tmp_path, monkeypatch, BARE, files={COMPOSE: compose}, attempts=attempts
    )
    [request] = h.batch.requests
    assert machine_vcpus(request.machine_type) >= 8


@pytest.mark.parametrize("attempts", [1, 2])
async def test_one_unreadable_limit_leaves_every_other_service_counted(
    tmp_path, monkeypatch, caplog, attempts
):
    """`main` takes its CPUs from a variable Harbor fills; the sidecar's literal 8 CPUs
    and 16 GiB still count, and the warning names the service and the field."""
    compose = (
        b"services:\n  main:\n    cpus: '${CPUS}'\n  docker:\n    image: x\n"
        b"    cpus: 8\n    mem_limit: 16g\n"
    )
    with caplog.at_level("WARNING", logger="ge_core.adapters.gcp_batch_runner"):
        h, _ = await _launched(
            tmp_path, monkeypatch, TAU, files={COMPOSE: compose}, attempts=attempts
        )
    [request] = h.batch.requests
    assert machine_vcpus(request.machine_type) >= 2 + 8
    [warning] = [r.getMessage() for r in caplog.records if "Compose" in r.getMessage()]
    assert "main" in warning and "cpus" in warning


BIG = TAU.replace(b"cpus = 2\nmemory_mb = 6144", b"cpus = 8\nmemory_mb = 16384")
EIGHT_CPU_SIDECAR = b"  docker:\n    image: x\n    cpus: 8\n    mem_limit: 16g\n"


@pytest.mark.parametrize("attempts", [1, 2])
async def test_a_sidecars_memory_is_sized_with_the_host_reserve(
    tmp_path, monkeypatch, attempts
):
    """A 16 GiB limit on a sidecar needs the VM to hold it and the 2 GiB the host
    keeps, even where `main` states no memory and the base type is the floor."""
    compose = b"services:\n  main: {}\n  db:\n    image: x\n    mem_limit: 16g\n"
    h, _ = await _launched(
        tmp_path, monkeypatch, CPUS_ONLY, files={COMPOSE: compose}, attempts=attempts
    )
    [request] = h.batch.requests
    assert type_memory_mib(request.machine_type) > 16 * 1024
    assert machine_vcpus(request.machine_type) >= 4


async def test_a_gpu_phase_is_not_refused_for_what_its_cpu_family_cannot_hold(
    tmp_path, monkeypatch
):
    """Eight L4s run on g2-standard-96, which holds a 200 GiB sidecar the e2 default
    family has no type for; the GPU shape sizes that phase, so nothing is refused."""
    from ge_core.gcp_batch.handle import GcpBatchHandle
    from ge_core.gcp_batch.testing import Harness

    compose = b"services:\n  main: {}\n  db:\n    image: x\n    mem_limit: 200g\n"
    _serving(monkeypatch, TAU, {COMPOSE: compose})
    h = Harness(tmp_path)
    handle = await h.runner.submit(
        h.spec(gpus={"agent": {"count": 8, "types": ["L4"]}})
    )
    assert handle.external_ref is not None
    typed = GcpBatchHandle.model_validate_json(handle.external_ref)
    assert typed.gpu_shapes == {"agent": ["g2-standard-96"]}


async def test_only_the_compose_file_harbor_runs_is_counted(tmp_path, monkeypatch):
    """Harbor passes `docker-compose.yaml` alone to `docker compose`, so a `.yml` beside
    it, which would need 38 vCPUs, sizes nothing."""
    ran = (
        b"services:\n  main: {}\n  db:\n    image: x\n    cpus: 6\n    mem_limit: 1g\n"
    )
    unused = b"services:\n  main: {}\n  db:\n    image: x\n    cpus: 30\n"
    files = {COMPOSE: ran, "environment/docker-compose.yml": unused}
    h, _ = await _launched(tmp_path, monkeypatch, TAU, files=files)
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-8"]


async def test_a_compose_that_cannot_be_read_keeps_the_task_tomls_machine(
    tmp_path, monkeypatch, caplog
):
    """A Compose over the read cap costs only its own limits: task.toml's 8 CPUs still
    size the VM, not the configured default."""
    from ge_core.gcp_batch.testing import Harness
    from ge_core.storage_stream import TooLarge

    async def fake_read(_storage, _digest, patterns):
        """task.toml alone, and the cap's refusal for the Compose beside it."""
        if COMPOSE in patterns:
            raise TooLarge(f"{COMPOSE} is 3145728 bytes, over the 2097152-byte cap")
        return {"task.toml": BIG}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", fake_read
    )
    h = Harness(tmp_path)
    with caplog.at_level("WARNING", logger="ge_core.adapters.gcp_batch_runner"):
        await h.launch(h.spec())
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-8"]
    assert any("Compose unreadable" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "compose",
    [
        b"services: [",
        b"- not a service map\n",
        b"include: [other.yaml]\nservices:\n  main: {}\n",
        b"services:\n  main:\n    extends: {service: base}\n",
    ],
    ids=["invalid YAML", "not a map", "include", "extends"],
)
async def test_a_compose_that_does_not_parse_keeps_the_task_tomls_machine(
    tmp_path, monkeypatch, caplog, compose
):
    """An invalid or unresolvable Compose is counted as absent, with a warning."""
    with caplog.at_level("WARNING", logger="ge_core.adapters.gcp_batch_runner"):
        h, _ = await _launched(tmp_path, monkeypatch, BIG, files={COMPOSE: compose})
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-8"]
    assert any("Compose sizes unreadable" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("main", "field"),
    [
        ("    cpus: " + "9" * 400 + "\n", "cpus"),
        ("    mem_limit: " + "9" * 400 + "\n", "memory"),
        ("    cpus: 0\n", "cpus"),
        ("    mem_limit: 0\n", "memory"),
    ],
    ids=["absurd cpus", "absurd memory", "zero cpus", "zero memory"],
)
async def test_a_main_limit_that_is_not_a_size_is_skipped_with_a_warning(
    tmp_path, monkeypatch, caplog, main, field
):
    """An integer too large to convert, or a zero the task's own floor would hide, is
    one unreadable limit: it is named, and the sidecar's 8 CPUs still count."""
    compose = b"services:\n  main:\n" + main.encode() + EIGHT_CPU_SIDECAR
    with caplog.at_level("WARNING", logger="ge_core.adapters.gcp_batch_runner"):
        h, _ = await _launched(tmp_path, monkeypatch, TAU, files={COMPOSE: compose})
    [request] = h.batch.requests
    assert machine_vcpus(request.machine_type) >= 2 + 8
    [warning] = [r.getMessage() for r in caplog.records if "Compose" in r.getMessage()]
    assert "main" in warning and field in warning
