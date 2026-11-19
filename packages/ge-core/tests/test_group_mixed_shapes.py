"""A run group's fit prices a GPU sibling on its GPU rows and a CPU sibling on its CPU
rows, whichever kind of shape the group's candidate is."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace

import pytest
from test_gcp_batch_placement import SUBNET, FakeCapacity, _quotas, _settings

from ge_core.gcp_batch.gpus import GLOBAL_GPUS_METRIC
from ge_core.gcp_batch.machine_types import hosting, launched_on
from ge_core.gcp_batch.placement import (
    GLOBAL_CPUS_METRIC,
    PlacementCandidate,
    QuotaPacing,
    binding_metric,
    eligible_candidates,
    group_eligible_candidates,
    phase_placement,
)
from ge_core.gcp_batch.shape import LaunchNeed

L4_METRIC = "NVIDIA_L4_GPUS"

#: A 4-vCPU task as the runner keeps it: its need, and the CPU base its agent starts on.
CPU = LaunchNeed(
    cpus=4, memory_mib=8192, declared=True, boot_disk_gb=50, own_type="e2-standard-4"
)
#: A GPU agent as the runner keeps it: no CPUs or memory, and its first GPU shape.
GPU = LaunchNeed(boot_disk_gb=50, own_type="g2-standard-8")
#: A 32-vCPU task, and a two-L4 agent whose allowed types have no host that size.
BIG_CPU = replace(CPU, cpus=32, memory_mib=131072, own_type="e2-standard-32")
TWO_L4 = LaunchNeed(boot_disk_gb=50, own_type="g2-standard-24", own_gpu_types="L4")
#: A zone offering the 32-vCPU CPU type and the two-L4 shape.
BOTH_OFFERED = {"e2-standard-32", "g2-standard-24"}


def _region(machine_type: str):
    """us-east1 alone, trying *machine_type* in one zone."""
    return _settings(
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                subnetwork=SUBNET,
                machine_types=[machine_type],
            )
        ]
    )


def _capacity(
    machine_type: str,
    *,
    l4: float | None,
    cpus: float = 200.0,
    offered: set[str] | None = None,
):
    """us-east1 with *cpus* of CPU quota and *l4* free L4 GPUs (no row when None); its
    zone offers *offered*, by default the candidate and both siblings' own types."""
    quotas = _quotas("us-east1", cpus=cpus)
    if l4 is not None:
        quotas[("us-east1", L4_METRIC)] = (2.0, 2.0 - l4)
    types = (
        offered
        if offered is not None
        else {machine_type, "e2-standard-4", "g2-standard-4", "g2-standard-8"}
    )
    return FakeCapacity(quotas, {"us-east1-b": types})


async def _fit(machine_type: str, capacity: FakeCapacity, needs: Counter[LaunchNeed]):
    """The one candidate's fit for the group's *needs* on *machine_type*."""
    found = await eligible_candidates(
        _region(machine_type),
        capacity,
        machine_type=machine_type,
        vm_count=sum(needs.values()),
        needs=needs,
    )
    assert len(found) == 1
    return found[0]


async def test_a_gpu_candidate_counts_cpu_siblings_on_cpu_rows():
    """Three CPU siblings on a g2 candidate with one free L4 all fit: they draw CPUS."""
    capacity = _capacity("g2-standard-8", l4=1.0)
    fitted = await _fit("g2-standard-8", capacity, Counter({CPU: 3}))
    assert (fitted.available_vm_count, fitted.pacing) == (3, None)


async def test_a_gpu_candidate_paces_cpu_siblings_by_the_cpu_quota():
    """6 free vCPUs hold one 4-vCPU sibling, however many L4s are free."""
    capacity = _capacity("g2-standard-8", l4=8.0, cpus=6.0)
    fitted = await _fit("g2-standard-8", capacity, Counter({CPU: 3}))
    assert fitted.available_vm_count == 1
    assert fitted.pacing == QuotaPacing(metric="CPUS", headroom=6.0, limit=6.0)


async def test_a_gpu_candidate_paces_cpu_siblings_by_the_project_cpu_cap():
    """8 project vCPUs left: two 4-vCPU siblings fit and CPUS_ALL_REGIONS binds."""
    capacity = _capacity("g2-standard-8", l4=8.0)
    capacity.project[GLOBAL_CPUS_METRIC] = (64.0, 56.0)
    fitted = await _fit("g2-standard-8", capacity, Counter({CPU: 3}))
    assert fitted.available_vm_count == 2
    assert fitted.pacing == QuotaPacing(
        metric=GLOBAL_CPUS_METRIC, headroom=8.0, limit=64.0
    )


@pytest.mark.parametrize(
    ("l4", "wave", "metric"),
    [(2.0, 4, None), (1.0, 3, L4_METRIC), (0.0, 2, L4_METRIC), (None, 2, L4_METRIC)],
)
async def test_a_cpu_candidate_counts_gpu_siblings_on_the_l4_row(
    l4: float | None, wave: int, metric: str | None
):
    """Two CPU and two GPU siblings: a free L4 holds a GPU sibling, never a CPU one."""
    capacity = _capacity("e2-standard-4", l4=l4)
    fitted = await _fit("e2-standard-4", capacity, Counter({CPU: 2, GPU: 2}))
    assert fitted.available_vm_count == wave
    assert (fitted.pacing.metric if fitted.pacing else None) == metric


async def test_a_cpu_candidate_paces_gpu_siblings_by_the_project_gpu_cap():
    """One project GPU left: one GPU sibling fits and GPUS_ALL_REGIONS binds."""
    capacity = _capacity("e2-standard-4", l4=8.0)
    capacity.project[GLOBAL_GPUS_METRIC] = (4.0, 3.0)
    fitted = await _fit("e2-standard-4", capacity, Counter({GPU: 2}))
    assert fitted.available_vm_count == 1
    assert fitted.pacing == QuotaPacing(
        metric=GLOBAL_GPUS_METRIC, headroom=1.0, limit=4.0
    )


async def test_a_cpu_candidate_charges_an_attached_t4_sibling_to_the_cpu_row():
    """A T4 sibling runs on an N1 host, so 6 free vCPUs hold one of two 4-vCPU ones."""
    shape = "n1-standard-4+nvidia-tesla-t4:1"
    quotas = _quotas("us-east1", cpus=6.0)
    quotas[("us-east1", "NVIDIA_T4_GPUS")] = (4.0, 0.0)
    capacity = FakeCapacity(quotas, {"us-east1-b": {"e2-standard-4", shape}})
    t4 = LaunchNeed(boot_disk_gb=50, own_type=shape)
    fitted = await _fit("e2-standard-4", capacity, Counter({t4: 2}))
    assert fitted.available_vm_count == 1
    assert fitted.pacing == QuotaPacing(metric="CPUS", headroom=6.0, limit=6.0)


async def test_a_cpu_candidates_zone_must_offer_the_gpu_siblings_own_type():
    """A zone offering only the CPU candidate refuses a group with a g2 sibling."""
    capacity = _capacity("e2-standard-4", l4=2.0, offered={"e2-standard-4"})
    found = await eligible_candidates(
        _region("e2-standard-4"),
        capacity,
        machine_type="e2-standard-4",
        vm_count=2,
        needs=Counter({CPU: 1, GPU: 1}),
    )
    assert found == []


async def test_a_gpu_candidates_zone_must_offer_the_cpu_siblings_own_type():
    """A zone offering only the g2 candidate refuses a group with an e2 sibling."""
    capacity = _capacity("g2-standard-8", l4=2.0, offered={"g2-standard-8"})
    found = await eligible_candidates(
        _region("g2-standard-8"),
        capacity,
        machine_type="g2-standard-8",
        vm_count=2,
        needs=Counter({CPU: 1, GPU: 1}),
    )
    assert found == []


async def test_a_spent_project_cpu_cap_leaves_a_gpu_sibling_placeable():
    """No project vCPUs left: the CPU sibling waits, the g2 one still fits its L4."""
    capacity = _capacity("g2-standard-8", l4=8.0)
    capacity.project[GLOBAL_CPUS_METRIC] = (64.0, 64.0)
    fitted = await _fit("g2-standard-8", capacity, Counter({CPU: 1, GPU: 1}))
    assert fitted.available_vm_count == 1


async def test_a_spent_project_gpu_cap_leaves_a_cpu_sibling_placeable():
    """No project GPUs left: the g2 sibling sorts first and waits, the e2 one fits."""
    eight = replace(CPU, cpus=8, memory_mib=16384)
    capacity = _capacity(
        "e2-standard-4",
        l4=8.0,
        offered={"e2-standard-4", "e2-standard-8", "g2-standard-4"},
    )
    capacity.project[GLOBAL_GPUS_METRIC] = (4.0, 4.0)
    fitted = await _fit("e2-standard-4", capacity, Counter({eight: 1, GPU: 1}))
    assert fitted.available_vm_count == 1


async def test_the_binding_metric_prices_cpu_siblings_on_a_gpu_candidate():
    """No free vCPUs and plenty of L4s: CPU siblings wait on CPUS, not on a GPU row."""
    capacity = _capacity("g2-standard-8", l4=8.0, cpus=0.0)
    held = await binding_metric(
        _region("g2-standard-8"),
        capacity,
        requested_machine_type=None,
        needs=Counter({CPU: 2}),
    )
    assert held.metric == "CPUS"


async def test_the_binding_metric_prices_a_gpu_sibling_on_a_cpu_candidate():
    """No L4 row and plenty of vCPUs: a GPU sibling waits on the L4 row, not on CPUS."""
    capacity = _capacity("e2-standard-4", l4=None)
    held = await binding_metric(
        _region("e2-standard-4"),
        capacity,
        requested_machine_type=None,
        needs=Counter({GPU: 1}),
    )
    assert held.metric == L4_METRIC


def test_a_sibling_of_the_other_kind_launches_on_its_own_type():
    """A GPU sibling takes a g2 host sized to the CPU group, a CPU one its own base."""
    eight = replace(CPU, cpus=8, memory_mib=16384)
    assert launched_on(GPU, "e2-standard-8") == "g2-standard-8"
    assert launched_on(eight, "g2-standard-8") == "e2-standard-8"
    assert launched_on(eight, "n2-standard-4") == "n2-standard-8"


def test_an_unnamed_t4_sibling_sizes_its_host_to_the_cpu_groups_vcpus():
    """`phase_shapes` takes the group's vCPUs for a job that names no type."""
    t4 = LaunchNeed(boot_disk_gb=50, own_type="n1-standard-4+nvidia-tesla-t4:1")
    assert launched_on(t4, "e2-standard-4") == "n1-standard-4+nvidia-tesla-t4:1"
    assert launched_on(t4, "e2-standard-32") == "n1-standard-32+nvidia-tesla-t4:1"
    launched = replace(t4, submitted_on="e2-standard-16")
    assert launched_on(launched, "n2-standard-4") == "n1-standard-16+nvidia-tesla-t4:1"


def test_a_named_gpu_shape_keeps_its_host_on_any_cpu_group():
    """A job that names its shape is not resized to the group's vCPUs."""
    named = "n1-standard-8+nvidia-tesla-t4:1"
    need = LaunchNeed(boot_disk_gb=50, own_type=named, floor=named)
    assert launched_on(need, "e2-standard-32") == named


def test_a_gpu_sibling_allowing_several_types_takes_the_first_with_a_sized_host():
    """No g2 host has 32 vCPUs, so an `L4`, `T4` pair on a 32-vCPU group runs the T4."""
    pair = LaunchNeed(boot_disk_gb=50, own_type="g2-standard-24", own_gpu_types="L4,T4")
    assert launched_on(pair, "e2-standard-4") == "g2-standard-24"
    assert launched_on(pair, "e2-standard-32") == "n1-standard-32+nvidia-tesla-t4:2"


def test_a_gpu_sibling_no_allowed_type_sizes_to_counts_at_its_stored_shape():
    """Two L4s have no 32-vCPU host, so the sibling counts at the shape it was kept
    with, and `submit` decides the group, with or without `own_gpu_types`."""
    assert launched_on(TWO_L4, "e2-standard-32") == "g2-standard-24"
    assert launched_on(replace(TWO_L4, own_gpu_types=None), "e2-standard-32") == (
        "g2-standard-24"
    )


def test_hosting_keeps_the_cpu_type_no_gpu_sibling_has_a_host_on():
    """The sibling counts at its stored shape on both types, so neither is dropped."""
    types = ["e2-standard-4", "e2-standard-32"]
    assert hosting({TWO_L4: 1}, types) == types


async def test_a_cpu_group_still_charges_the_l4_row_for_a_gpu_sibling_with_no_host():
    """One free L4 cannot hold two, so the g2 sibling waits on the L4 row."""
    capacity = _capacity("e2-standard-32", l4=1.0, offered=BOTH_OFFERED)
    fitted = await _fit("e2-standard-32", capacity, Counter({BIG_CPU: 1, TWO_L4: 1}))
    assert fitted.available_vm_count == 1
    assert fitted.pacing is not None and fitted.pacing.metric == L4_METRIC


async def test_a_cpu_groups_zone_must_offer_a_gpu_siblings_stored_shape():
    """A zone without the g2 shape refuses the group; one that offers it keeps it."""
    needs = Counter({BIG_CPU: 1, TWO_L4: 1})
    offering = _capacity("e2-standard-32", l4=2.0, offered=BOTH_OFFERED)
    assert (await _fit("e2-standard-32", offering, needs)).available_vm_count == 2
    lacking = _capacity("e2-standard-32", l4=2.0, offered={"e2-standard-32"})
    found = await eligible_candidates(
        _region("e2-standard-32"),
        lacking,
        machine_type="e2-standard-32",
        vm_count=2,
        needs=needs,
    )
    assert found == []


async def test_a_group_keeps_each_cpu_candidate_a_gpu_sibling_has_no_host_on():
    """A 4- and a 32-vCPU candidate both stay, each paced by the one free L4."""
    regions = {"us-east1": "e2-standard-4", "us-east4": "e2-standard-32"}
    settings = _settings(
        placements=[
            PlacementCandidate(
                region=region,
                zones=[f"{region}-b"],
                subnetwork=SUBNET,
                machine_types=[machine_type],
            )
            for region, machine_type in regions.items()
        ]
    )
    quotas = _quotas(*regions)
    quotas |= {(region, L4_METRIC): (2.0, 1.0) for region in regions}
    capacity = FakeCapacity(quotas, {f"{region}-b": BOTH_OFFERED for region in regions})
    found = await group_eligible_candidates(
        settings,
        capacity,
        requested_machine_type=None,
        vm_count=2,
        needs=Counter({BIG_CPU: 1, TWO_L4: 1}),
    )
    assert [(f.machine_type, f.available_vm_count) for f in found] == [
        ("e2-standard-4", 1),
        ("e2-standard-32", 1),
    ]
    assert all(f.pacing and f.pacing.metric == L4_METRIC for f in found)


def test_a_launched_cpu_sibling_keeps_the_family_it_launched_on():
    """Its handle's type, not the configured base, is what a g2 group counts it on."""
    cpu = replace(CPU, submitted_on="n2-standard-4")
    assert launched_on(cpu, "g2-standard-8") == "n2-standard-4"
    eight = replace(cpu, cpus=8, memory_mib=16384)
    assert launched_on(eight, "g2-standard-8") == "n2-standard-8"


def test_a_cpu_sibling_whose_launch_note_was_lost_keeps_its_handles_family():
    """A resized handle's type is recorded as the floor, and a g2 group counts on it."""
    resized = replace(CPU, cpus=8, memory_mib=16384, floor="n2-standard-8")
    assert launched_on(resized, "g2-standard-8") == "n2-standard-8"


def test_a_sibling_of_the_same_kind_follows_the_candidate_as_before():
    """A GPU sibling on another g2 shape counts at it; own_type changes nothing."""
    assert launched_on(GPU, "g2-standard-12") == "g2-standard-12"
    assert launched_on(replace(CPU, own_type=None), "n2-standard-4") == "n2-standard-4"


def test_a_sibling_without_an_own_type_counts_at_the_candidate():
    """A need kept before own_type existed keeps its old count on either kind."""
    assert launched_on(LaunchNeed(), "g2-standard-8") == "g2-standard-8"
    assert launched_on(LaunchNeed(), "e2-standard-4") == "e2-standard-4"


def test_the_type_a_launch_was_noted_on_is_the_groups_not_the_siblings():
    """A launched sibling of the other kind counts on its own type, not the noted."""
    cpu = replace(CPU, cpus=8, memory_mib=16384, submitted_on="g2-standard-8")
    gpu = replace(GPU, submitted_on="e2-standard-8")
    assert launched_on(cpu, "g2-standard-8") == "e2-standard-8"
    assert launched_on(gpu, "e2-standard-8") == "g2-standard-8"


#: An unnamed CPU sibling declaring no size: the runner tries the candidate's own list.
UNSIZED = LaunchNeed(boot_disk_gb=50, own_type="e2-standard-4")
#: The host `phase_placement` takes for one L4 at the default type's 4 vCPUs.
GPU_HOST = "g2-standard-4"
#: What `phase_placement` takes for a GPU phase: the group is fitted on GPU shapes.
GPU_PHASE = {"gpus": {"agent": {"count": 1, "types": ["L4"]}}}


def _led(*leads: str):
    """The real settings (default e2-standard-4, one candidate per CPU *lead*) and the
    GPU-led copy `phase_placement` hands the group fit."""
    real = _settings(
        placements=[
            PlacementCandidate(
                region=region,
                zones=[f"{region}-b"],
                subnetwork=SUBNET,
                machine_types=[lead],
            )
            for region, lead in zip(("us-east1", "us-east4"), leads, strict=False)
        ]
    )
    return real, phase_placement(real, GPU_PHASE)[0]


def _led_capacity(
    regions: dict[str, set[str]], *, cpus: float = 200.0, n2: float = 200.0
) -> FakeCapacity:
    """Each region with *cpus* CPUS and *n2* N2_CPUS free; its zone offers its types."""
    quotas = _quotas(*regions, cpus=cpus)
    quotas |= {(region, "N2_CPUS"): (n2, 0.0) for region in regions}
    return FakeCapacity(quotas, {f"{region}-b": t for region, t in regions.items()})


async def _led_fit(real, gpu, capacity, needs: Counter[LaunchNeed]):
    """The one candidate's fit of *needs* on the GPU shape, with the real settings."""
    found = await eligible_candidates(
        gpu,
        capacity,
        machine_type=gpu.placements[0].machine_types[0],
        vm_count=sum(needs.values()),
        needs=needs,
        cpu_settings=real,
    )
    assert len(found) <= 1
    return found[0] if found else None


@pytest.mark.parametrize(
    "need", [UNSIZED, CPU], ids=["unsized", "declared_within_the_default"]
)
async def test_a_gpu_led_group_prices_an_unnamed_cpu_sibling_on_the_candidates_type(
    need: LaunchNeed,
):
    """Candidate list [n2-standard-8], 16 N2 vCPUs, a zone with no n2-standard-4: two
    siblings fit, as the runner launches each on the list's own n2-standard-8."""
    real, gpu = _led("n2-standard-8")
    capacity = _led_capacity(
        {"us-east1": {GPU_HOST, "n2-standard-8"}}, cpus=0.0, n2=16.0
    )
    fitted = await _led_fit(real, gpu, capacity, Counter({need: 3}))
    assert fitted is not None and fitted.available_vm_count == 2
    assert fitted.pacing == QuotaPacing(metric="N2_CPUS", headroom=16.0, limit=16.0)


async def test_a_cpu_group_still_sizes_a_sibling_on_its_own_type():
    """A CPU group on e2-standard-8 sizes the 4-vCPU sibling to e2-standard-4, so all
    three fit 12 CPUS; only a GPU-led group counts at the candidate's first type."""
    real, _ = _led("e2-standard-8")
    capacity = _led_capacity(
        {"us-east1": {"e2-standard-4", "e2-standard-8"}}, cpus=12.0, n2=0.0
    )
    found = await eligible_candidates(
        real,
        capacity,
        machine_type="e2-standard-8",
        vm_count=3,
        needs=Counter({CPU: 3}),
        cpu_settings=real,
    )
    assert [(f.index, f.available_vm_count) for f in found] == [(0, 3)]


async def test_the_binding_metric_sizes_a_cpu_groups_sibling_on_its_own_type():
    """A CPU group on e2-standard-8 sizes the 4-vCPU sibling to e2-standard-4, which 6
    free CPUS hold, so no row binds."""
    real = _region("e2-standard-8")
    capacity = _capacity(
        "e2-standard-8", l4=None, cpus=6.0, offered={"e2-standard-4", "e2-standard-8"}
    )
    held = await binding_metric(
        real,
        capacity,
        requested_machine_type=None,
        needs=Counter({CPU: 1}),
        cpu_settings=real,
    )
    assert held.metric is None and held.eligible_now


async def test_a_gpu_led_group_waits_on_the_candidates_cpu_row_not_the_defaults():
    """Plenty of CPUS but no N2_CPUS: the sibling's n2 launch has no room."""
    real, gpu = _led("n2-standard-8")
    offers = {GPU_HOST, "n2-standard-8", "e2-standard-4"}
    capacity = _led_capacity({"us-east1": offers}, cpus=200.0, n2=0.0)
    assert await _led_fit(real, gpu, capacity, Counter({UNSIZED: 1})) is None
    held = await binding_metric(
        gpu,
        capacity,
        requested_machine_type=None,
        needs=Counter({UNSIZED: 1}),
        cpu_settings=real,
    )
    assert held.metric == "N2_CPUS"


async def test_a_gpu_led_groups_zone_must_offer_the_candidates_cpu_type():
    """A zone offering the unused default but not the candidate's n2 refuses it."""
    real, gpu = _led("n2-standard-8")
    capacity = _led_capacity({"us-east1": {GPU_HOST, "e2-standard-4"}})
    assert await _led_fit(real, gpu, capacity, Counter({UNSIZED: 1})) is None


async def test_a_gpu_led_group_prices_each_candidate_on_its_own_first_type():
    """One candidate leads with n2 and holds 1 of 2 siblings; the other leads with the
    default e2, holds both, and so ranks first."""
    real, gpu = _led("n2-standard-8", "e2-standard-4")
    capacity = _led_capacity(
        {
            "us-east1": {GPU_HOST, "n2-standard-8"},
            "us-east4": {GPU_HOST, "e2-standard-4"},
        },
        n2=8.0,
        cpus=8.0,
    )
    found = await group_eligible_candidates(
        gpu,
        capacity,
        requested_machine_type=None,
        vm_count=2,
        needs=Counter({UNSIZED: 2}),
        cpu_settings=real,
    )
    assert [(f.index, f.machine_type, f.available_vm_count) for f in found] == [
        (1, GPU_HOST, 2),
        (0, GPU_HOST, 1),
    ]


def _listing(*types: str):
    """The real settings with one candidate trying *types* in order, and its GPU-led
    copy."""
    real = _settings(
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                subnetwork=SUBNET,
                machine_types=list(types),
            )
        ]
    )
    return real, phase_placement(real, GPU_PHASE)[0]


async def test_a_gpu_led_group_counts_a_sibling_at_the_first_listed_type_alone():
    """The candidate tries n2-standard-8 then e2-standard-4: with no N2_CPUS the group
    waits on it although the later type has CPUS, as the sibling counts at the first."""
    real, gpu = _listing("n2-standard-8", "e2-standard-4")
    offers = {GPU_HOST, "n2-standard-8", "e2-standard-4"}
    capacity = _led_capacity({"us-east1": offers}, cpus=200.0, n2=0.0)
    assert await _led_fit(real, gpu, capacity, Counter({UNSIZED: 1})) is None
    held = await binding_metric(
        gpu,
        capacity,
        requested_machine_type=None,
        needs=Counter({UNSIZED: 1}),
        cpu_settings=real,
    )
    assert held.metric == "N2_CPUS"


async def test_a_gpu_led_groups_zone_must_offer_the_first_listed_type():
    """A zone offering the later listed type but not the first refuses the group."""
    real, gpu = _listing("n2-standard-8", "e2-standard-4")
    capacity = _led_capacity({"us-east1": {GPU_HOST, "e2-standard-4"}})
    assert await _led_fit(real, gpu, capacity, Counter({UNSIZED: 1})) is None


async def test_a_gpu_led_group_takes_the_candidate_whose_first_type_fits_the_project():
    """Project CPUS_ALL_REGIONS holds 6 vCPUs: the e2-standard-4 lead fits and the
    n2-standard-8 one does not, so only the first is picked; with 2 left none is."""
    real, gpu = _led("e2-standard-4", "n2-standard-8")
    capacity = _led_capacity(
        {
            "us-east1": {GPU_HOST, "e2-standard-4"},
            "us-east4": {GPU_HOST, "n2-standard-8"},
        }
    )
    capacity.project[GLOBAL_CPUS_METRIC] = (64.0, 58.0)
    found = await eligible_candidates(
        gpu,
        capacity,
        machine_type=GPU_HOST,
        vm_count=1,
        needs=Counter({UNSIZED: 1}),
        cpu_settings=real,
    )
    assert [f.index for f in found] == [0]
    capacity.project[GLOBAL_CPUS_METRIC] = (64.0, 62.0)
    assert not await eligible_candidates(
        gpu,
        capacity,
        machine_type=GPU_HOST,
        vm_count=1,
        needs=Counter({UNSIZED: 1}),
        cpu_settings=real,
    )
    held = await binding_metric(
        gpu,
        capacity,
        requested_machine_type=None,
        needs=Counter({UNSIZED: 1}),
        cpu_settings=real,
    )
    assert held.metric == GLOBAL_CPUS_METRIC


@pytest.mark.parametrize(
    ("need", "wave"),
    [
        (replace(CPU, cpus=8, memory_mib=16384), 1),
        (replace(UNSIZED, submitted_on="e2-standard-4"), 2),
        (replace(UNSIZED, floor="e2-standard-4"), 2),
    ],
    ids=["sized_past_the_default", "already_launched", "named"],
)
async def test_a_gpu_led_group_keeps_counting_a_sibling_the_runner_does_not_list_place(
    need: LaunchNeed, wave: int
):
    """A sibling sized past the default, launched, or named keeps its type, so it draws
    CPUS (8 free) whatever the candidate leads with."""
    real, gpu = _led("n2-standard-8")
    offers = {GPU_HOST, "e2-standard-4", "e2-standard-8"}
    capacity = _led_capacity({"us-east1": offers}, cpus=8.0, n2=0.0)
    fitted = await _led_fit(real, gpu, capacity, Counter({need: 2}))
    assert fitted is not None and fitted.available_vm_count == wave


async def test_a_gpu_led_group_prices_a_launched_cpu_sibling_on_the_candidates_type():
    """A CPU sibling launched in a GPU-led group notes its GPU shape; a re-pick counts
    it on the candidate's n2-standard-8, not on CPUS (0), as the first fit did."""
    real, gpu = _led("n2-standard-8")
    launched = replace(UNSIZED, submitted_on=GPU_HOST)
    capacity = _led_capacity(
        {"us-east1": {GPU_HOST, "n2-standard-8"}}, cpus=0.0, n2=16.0
    )
    fitted = await _led_fit(real, gpu, capacity, Counter({launched: 3}))
    assert fitted is not None and fitted.available_vm_count == 2
    assert fitted.pacing == QuotaPacing(metric="N2_CPUS", headroom=16.0, limit=16.0)
