"""A run group's fit sums each sibling's own launch: a candidate takes the siblings
that fit smallest first, and the row that stops that count is the binding metric."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace

import pytest
from test_gcp_batch_placement import SUBNET, FakeCapacity, _Denied, _quotas, _settings

from ge_core.gcp_batch.machine_types import launched_on
from ge_core.gcp_batch.placement import (
    BOOT_DISK_METRIC,
    GLOBAL_CPUS_METRIC,
    UNKNOWN_METRIC,
    BindingMetric,
    PlacementCandidate,
    PlacementConfigError,
    QuotaPacing,
    binding_metric,
    eligible_candidates,
    group_eligible_candidates,
)
from ge_core.gcp_batch.shape import LaunchNeed

#: An 8-vCPU, 16 GiB task: alone and declared, it launches e2-standard-8.
EIGHT = LaunchNeed(cpus=8, memory_mib=16384, declared=True)


def _one_region():
    """us-east1 alone, trying e2-standard-4 in one zone."""
    return _settings(
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                subnetwork=SUBNET,
                machine_types=["e2-standard-4"],
            )
        ]
    )


def _capacity(*, cpus: float = 200.0, disk_gb: float = 100000.0) -> FakeCapacity:
    """us-east1 with *cpus* and *disk_gb* of headroom, offering 4- and 8-vCPU E2s."""
    return FakeCapacity(
        _quotas("us-east1", cpus=cpus, disk_gb=disk_gb),
        {"us-east1-b": {"e2-standard-4", "e2-standard-8"}},
    )


async def _fit(capacity: FakeCapacity, needs: list[LaunchNeed]):
    """The one candidate's fit for *needs* on e2-standard-4, or None."""
    found = await eligible_candidates(
        _one_region(),
        capacity,
        machine_type="e2-standard-4",
        vm_count=len(needs),
        needs=Counter(needs),
    )
    return found[0] if found else None


@pytest.mark.parametrize(("cpus", "wave_size"), [(6.0, 1), (200.0, 2)])
@pytest.mark.parametrize("offers_larger_type", [False, True])
async def test_group_zone_must_offer_every_siblings_launch_type(
    offers_larger_type: bool,
    cpus: float,
    wave_size: int,
) -> None:
    """The zone must offer both types even if quota fits only the 4-vCPU VM."""
    settings = _one_region()
    capacity = _capacity(cpus=cpus)
    if not offers_larger_type:
        capacity.offered["us-east1-b"].remove("e2-standard-8")
    needs = Counter([LaunchNeed(), EIGHT])
    found = await group_eligible_candidates(
        settings, capacity, requested_machine_type=None, vm_count=2, needs=needs
    )
    verdict = await binding_metric(
        settings, capacity, requested_machine_type=None, needs=needs
    )
    picked = [(candidate.zones, candidate.available_vm_count) for candidate in found]
    assert (picked, verdict.metric, verdict.eligible_now) == (
        [(["us-east1-b"], wave_size)] if offers_larger_type else [],
        None,
        offers_larger_type,
    )


@pytest.mark.parametrize("denied", [False, True])
async def test_group_handles_a_failed_probe_for_one_sibling_type(
    monkeypatch: pytest.MonkeyPatch, denied: bool
) -> None:
    """An offered 4-vCPU type cannot mask an 8-vCPU probe failure or denial."""
    capacity = _capacity()
    offered = capacity.machine_type_offered

    async def probe(zone: str, machine_type: str) -> bool:
        """Fail only the larger sibling's offer check."""
        if machine_type == "e2-standard-8":
            if denied:
                raise _Denied("403 Required 'compute.machineTypes.get' permission")
            raise RuntimeError("503 backend unavailable")
        return await offered(zone, machine_type)

    monkeypatch.setattr(capacity, "machine_type_offered", probe)
    settings = _one_region()
    needs = Counter([LaunchNeed(), EIGHT])
    if denied:
        with pytest.raises(PlacementConfigError, match="compute.machineTypes.get"):
            await group_eligible_candidates(
                settings, capacity, requested_machine_type=None, vm_count=2, needs=needs
            )
        with pytest.raises(PlacementConfigError, match="compute.machineTypes.get"):
            await binding_metric(
                settings, capacity, requested_machine_type=None, needs=needs
            )
    else:
        assert (
            await group_eligible_candidates(
                settings, capacity, requested_machine_type=None, vm_count=2, needs=needs
            )
            == []
        )
        assert await binding_metric(
            settings, capacity, requested_machine_type=None, needs=needs
        ) == BindingMetric(UNKNOWN_METRIC)


async def test_group_checks_distinct_launch_types_in_each_zone() -> None:
    """Only the zone offering both types fits, and disk sizes share an offer probe."""
    settings = _settings(zones=["us-east1-b", "us-east1-c", "us-east1-d"])
    capacity = _capacity()
    capacity.offered["us-east1-c"] = {"e2-standard-4"}
    capacity.offered["us-east1-d"] = {"e2-standard-8"}
    needs = Counter([LaunchNeed(), EIGHT, replace(EIGHT, boot_disk_gb=100)])
    [picked] = await group_eligible_candidates(
        settings, capacity, requested_machine_type=None, vm_count=3, needs=needs
    )
    assert (picked.zones, picked.available_vm_count) == (["us-east1-b"], 3)
    assert capacity.calls.count(("offered", "us-east1-b", "e2-standard-8")) == 1


async def test_group_can_place_when_all_siblings_resize_to_an_offered_type() -> None:
    """All siblings launch the offered 8-vCPU type from a 4-vCPU candidate."""
    capacity = _capacity()
    capacity.offered["us-east1-b"].remove("e2-standard-4")
    fitted = await _fit(capacity, [EIGHT, EIGHT])
    assert fitted is not None
    assert (fitted.zones, fitted.available_vm_count) == (["us-east1-b"], 2)


async def test_a_wave_takes_the_smallest_siblings_and_names_the_disk_row():
    """Disks of 300, 50 and 100 GB against 200 GB: 50 and 100 fit, 300 does not."""
    needs = [LaunchNeed(boot_disk_gb=gb) for gb in (300, 50, 100)]
    fitted = await _fit(_capacity(disk_gb=200.0), needs)
    assert fitted is not None
    assert fitted.available_vm_count == 2
    assert fitted.pacing == QuotaPacing(
        metric=BOOT_DISK_METRIC, headroom=200.0, limit=200.0
    )


async def test_the_row_that_stops_the_count_is_the_binding_metric():
    """4 + 4 vCPUs fit in 12 and the 8-vCPU sibling's e2-standard-8 does not, so the
    wave is two and CPUS is the row that stopped it."""
    needs = [EIGHT, LaunchNeed(boot_disk_gb=200), LaunchNeed()]
    fitted = await _fit(_capacity(cpus=12.0), needs)
    assert fitted is not None
    assert fitted.available_vm_count == 2
    assert fitted.pacing == QuotaPacing(metric="CPUS", headroom=12.0, limit=12.0)


async def test_siblings_that_all_fit_are_a_full_fit():
    """4 + 4 + 8 vCPUs fit in 16: every sibling, with no pacing."""
    fitted = await _fit(_capacity(cpus=16.0), [EIGHT, LaunchNeed(), LaunchNeed()])
    assert fitted is not None
    assert (fitted.available_vm_count, fitted.pacing) == (3, None)


async def test_the_project_wide_cpu_cap_counts_each_siblings_own_size():
    """The region holds all three, but the project has 12 vCPUs left: 4 + 4 fit and
    the 8-vCPU sibling does not, so CPUS_ALL_REGIONS paces the wave at two."""
    capacity = _capacity(cpus=100.0)
    capacity.project[GLOBAL_CPUS_METRIC] = (64.0, 52.0)
    fitted = await _fit(capacity, [EIGHT, LaunchNeed(), LaunchNeed()])
    assert fitted is not None
    assert fitted.available_vm_count == 2
    assert fitted.pacing == QuotaPacing(
        metric=GLOBAL_CPUS_METRIC, headroom=12.0, limit=64.0
    )


async def test_a_sibling_left_out_does_not_hold_back_one_that_fits():
    """A 4-vCPU sibling with a 500 GB disk misses 100 GB of SSD, yet the 8-vCPU one
    with 50 GB fits in 10 vCPUs: one VM starts, and SSD names the shortfall."""
    needs = [LaunchNeed(boot_disk_gb=500), EIGHT]
    fitted = await _fit(_capacity(cpus=10.0, disk_gb=100.0), needs)
    assert fitted is not None
    assert fitted.available_vm_count == 1
    assert fitted.pacing == QuotaPacing(
        metric=BOOT_DISK_METRIC, headroom=100.0, limit=100.0
    )


async def test_a_candidate_whose_smallest_sibling_does_not_fit_is_not_eligible():
    """Two 8-vCPU siblings against 6 vCPUs: none can start, so no candidate."""
    assert await _fit(_capacity(cpus=6.0), [EIGHT, EIGHT]) is None


async def test_the_binding_metric_prices_the_smallest_sibling():
    """With 6 vCPUs no e2-standard-8 fits but an e2-standard-4 does, so a group
    holding a 4-vCPU sibling is not held at zero by CPUS."""
    capacity = _capacity(cpus=6.0)
    held = await binding_metric(
        _one_region(),
        capacity,
        requested_machine_type=None,
        needs=Counter([EIGHT, EIGHT]),
    )
    assert held.metric == "CPUS"
    open_ = await binding_metric(
        _one_region(),
        capacity,
        requested_machine_type=None,
        needs=Counter([EIGHT, LaunchNeed()]),
    )
    assert open_.metric is None and open_.eligible_now


def _n2_then_e2():
    """us-east1 on n2-standard-4, then us-east4 on e2-standard-4."""
    return _settings(
        placements=[
            PlacementCandidate(
                region=region,
                zones=[zone],
                subnetwork=SUBNET,
                machine_types=[machine_type],
            )
            for region, zone, machine_type in (
                ("us-east1", "us-east1-b", "n2-standard-4"),
                ("us-east4", "us-east4-a", "e2-standard-4"),
            )
        ]
    )


def _n2_and_e2_capacity(cpus: float) -> FakeCapacity:
    """*cpus* of N2 quota in us-east1 and E2 quota in us-east4, with launch types."""
    quotas = _quotas("us-east1", "us-east4", cpus=cpus)
    quotas[("us-east1", "N2_CPUS")] = (cpus, 0.0)
    return FakeCapacity(
        quotas,
        {
            "us-east1-b": {"n2-standard-4", "n2-standard-64"},
            "us-east4-a": {"e2-standard-4"},
        },
    )


async def test_a_family_too_small_for_every_sibling_is_not_eligible():
    """Two 64-vCPU siblings, 64 vCPUs per region: n2 holds one and no e2 type holds
    either, so us-east1 is the only candidate though e2-standard-4 is smaller."""
    sixty_four = LaunchNeed(cpus=64, memory_mib=65536, declared=True)
    found = await group_eligible_candidates(
        _n2_then_e2(),
        _n2_and_e2_capacity(64.0),
        requested_machine_type=None,
        vm_count=2,
        needs=Counter([sixty_four, sixty_four]),
    )
    assert [(e.index, e.available_vm_count) for e in found] == [(0, 1)]


async def test_a_group_no_family_can_launch_is_still_placed_for_its_refusals():
    """Two 512-vCPU siblings no n2 or e2 type holds are counted at each candidate's
    type, so the group is placed and each `submit` refuses its task with the reason."""
    huge = LaunchNeed(cpus=512, memory_mib=524288, declared=True)
    found = await group_eligible_candidates(
        _n2_then_e2(),
        _n2_and_e2_capacity(64.0),
        requested_machine_type=None,
        vm_count=2,
        needs=Counter([huge, huge]),
    )
    assert [e.available_vm_count for e in found] == [2, 2]


async def test_a_sibling_naming_its_type_counts_that_type_fitted_to_the_candidate():
    """A 2-vCPU task naming n2-highmem-16 launches e2-highmem-16 when its group
    follows e2-standard-4, so 20 vCPUs hold one such sibling, not two."""
    named = LaunchNeed(cpus=2, memory_mib=4096, declared=True, floor="n2-highmem-16")
    capacity = _capacity(cpus=20.0)
    capacity.offered["us-east1-b"].add("e2-highmem-16")
    fitted = await _fit(capacity, [named, named])
    assert fitted is not None
    assert fitted.available_vm_count == 1


#: 16 vCPUs and 128 GiB, declared: alone it launches e2-highmem-16, as e2-highmem
#: tops out there, but n2-highmem-32 on N2, which also holds the host reserve.
BIG = LaunchNeed(cpus=16, memory_mib=131072, declared=True)


def test_a_launched_sibling_counts_the_type_its_follow_fits():
    """Launched on e2-standard-4, BIG's follow onto n2-standard-4 fits e2-highmem-16
    to n2-highmem-16; not yet launched it sizes to n2-highmem-32 there."""
    launched = replace(BIG, submitted_on="e2-standard-4")
    assert launched_on(BIG, "e2-standard-4") == "e2-highmem-16"
    assert launched_on(BIG, "n2-standard-4") == "n2-highmem-32"
    assert launched_on(launched, "n2-standard-4") == "n2-highmem-16"


def test_a_launched_sibling_that_kept_the_groups_type_takes_each_type():
    """A 4-vCPU, 8 GiB task launched on e2-standard-4 as it was follows onto
    n2-standard-8 unchanged; not yet launched it sizes down to n2-standard-4."""
    four = LaunchNeed(cpus=4, memory_mib=8192, declared=True)
    assert launched_on(four, "e2-standard-4") == "e2-standard-4"
    assert launched_on(four, "n2-standard-8") == "n2-standard-4"
    kept = replace(four, submitted_on="e2-standard-4")
    assert launched_on(kept, "n2-standard-8") == "n2-standard-8"


async def test_a_re_pick_fits_a_launched_sibling_at_its_follow():
    """A sibling launched on E2 (no E2 room left) re-picks to N2 with 16 vCPUs: its
    follow, n2-highmem-16, fits; n2-highmem-32 would leave no candidate."""
    settings = _settings(
        placements=[
            PlacementCandidate(
                region=region,
                zones=[f"{region}-b"],
                subnetwork=SUBNET,
                machine_types=[machine_type],
            )
            for region, machine_type in (
                ("us-east1", "e2-standard-4"),
                ("us-east4", "n2-standard-4"),
            )
        ]
    )
    quotas = _quotas("us-east1", cpus=0.0) | _quotas("us-east4", cpus=16.0)
    quotas[("us-east4", "N2_CPUS")] = (16.0, 0.0)
    capacity = FakeCapacity(
        quotas, {"us-east1-b": {"e2-highmem-16"}, "us-east4-b": {"n2-highmem-16"}}
    )
    found = await group_eligible_candidates(
        settings,
        capacity,
        requested_machine_type=None,
        vm_count=1,
        needs=Counter([replace(BIG, submitted_on="e2-standard-4")]),
    )
    assert [(f.region, f.available_vm_count) for f in found] == [("us-east4", 1)]


#: A 2-vCPU, 4 GiB task, which launches e2-standard-2 or n2-standard-2 alone.
TWO = LaunchNeed(cpus=2, memory_mib=4096, declared=True)
#: A 64-vCPU task: N2 holds it, and no E2 type is that large.
WIDE = LaunchNeed(cpus=64, memory_mib=65536, declared=True)
#: A 512-vCPU task, which no configured family holds.
NONE_HOLD = LaunchNeed(cpus=512, memory_mib=4096, declared=True)


def _two_families(n2_cpus: float):
    """us-east1 on e2-standard-4 with 100 vCPUs free, declared first, and us-east4 on
    n2-standard-2 with *n2_cpus* free, both offering their launch types."""
    settings = _settings(
        machine_type="n2-standard-2",
        placements=[
            PlacementCandidate(
                region=region,
                zones=[f"{region}-b"],
                subnetwork=SUBNET,
                machine_types=[machine_type],
            )
            for region, machine_type in (
                ("us-east1", "e2-standard-4"),
                ("us-east4", "n2-standard-2"),
            )
        ],
    )
    quotas = _quotas("us-east1", cpus=100.0) | _quotas("us-east4", cpus=0.0)
    quotas[("us-east4", "N2_CPUS")] = (n2_cpus, 0.0)
    offered = {
        "us-east1-b": {"e2-standard-2"},
        "us-east4-b": {"n2-standard-2", "n2-standard-64"},
    }
    return settings, FakeCapacity(quotas, offered)


@pytest.mark.parametrize("unheld", [0, 1])
async def test_a_family_that_cannot_launch_every_sibling_is_not_picked(unheld: int):
    """40 two-vCPU siblings and one 64-vCPU one: E2 would count 40 of 41 in 100 vCPUs,
    but can never launch the 64, so N2 places 32 in 64; a sibling none holds is moot."""
    assert launched_on(TWO, "e2-standard-4") == "e2-standard-2"
    assert launched_on(WIDE, "e2-standard-4") is None
    needs = Counter({TWO: 40, WIDE: 1, NONE_HOLD: unheld})
    settings, capacity = _two_families(n2_cpus=64.0)
    found = await group_eligible_candidates(
        settings,
        capacity,
        requested_machine_type=None,
        vm_count=41 + unheld,
        needs=+needs,
    )
    picked = [(f.region, f.machine_type, f.available_vm_count) for f in found]
    assert picked == [("us-east4", "n2-standard-2", 32)]
    assert all(launched_on(n, "n2-standard-2") for n in (TWO, WIDE))


async def test_a_group_waits_for_the_family_that_launches_every_sibling():
    """With no N2 room, the E2 region's free vCPUs do not place the group: it waits,
    and the verdict names the N2 row, not a stock-out."""
    needs = Counter({TWO: 40, WIDE: 1})
    settings, capacity = _two_families(n2_cpus=0.0)
    found = await group_eligible_candidates(
        settings, capacity, requested_machine_type=None, vm_count=41, needs=needs
    )
    verdict = await binding_metric(
        settings, capacity, requested_machine_type=None, needs=needs
    )
    assert (found, verdict.metric) == ([], "N2_CPUS")


async def test_a_group_no_one_family_launches_whole_is_still_placed():
    """N2 holds a 2-vCPU, 900 GiB task and N2D a 150-vCPU one, but neither holds both:
    each family stays eligible for its own, and one sibling's submit refuses it."""
    big_memory = LaunchNeed(cpus=2, memory_mib=900 * 1024, declared=True)
    many_cpus = LaunchNeed(cpus=150, memory_mib=4096, declared=True)
    assert launched_on(big_memory, "n2d-standard-4") is None
    assert launched_on(many_cpus, "n2-standard-4") is None
    settings = _settings(
        placements=[
            PlacementCandidate(
                region=region,
                zones=[f"{region}-b"],
                subnetwork=SUBNET,
                machine_types=[machine_type],
            )
            for region, machine_type in (
                ("us-east1", "n2-standard-4"),
                ("us-east4", "n2d-standard-4"),
            )
        ],
    )
    quotas = _quotas("us-east1", "us-east4")
    quotas[("us-east1", "N2_CPUS")] = (1000.0, 0.0)
    quotas[("us-east4", "N2D_CPUS")] = (1000.0, 0.0)
    capacity = FakeCapacity(
        quotas, {"us-east1-b": {"n2-highmem-128"}, "us-east4-b": {"n2d-standard-224"}}
    )
    found = await group_eligible_candidates(
        settings,
        capacity,
        requested_machine_type=None,
        vm_count=2,
        needs=Counter([big_memory, many_cpus]),
    )
    assert [(f.region, f.available_vm_count) for f in found] == [
        ("us-east1", 1),
        ("us-east4", 1),
    ]
