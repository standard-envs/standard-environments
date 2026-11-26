"""Placement candidates are typed and filtered (164 U2, KD4), then ranked by
live capacity (183, reversing 164's KD1): a full fit always beats a partial
one, with declared order only as the tie-break.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import UTC, datetime, timedelta
from functools import partial
from unittest.mock import Mock, call

import pytest

from ge_core.config import GcpBatchSettings
from ge_core.gcp_batch.placement import (
    ADDRESS_METRIC,
    BOOT_DISK_METRIC,
    DEFAULT_US_PLACEMENTS,
    DEFAULT_US_REGIONS,
    GLOBAL_CPUS_METRIC,
    INSTANCES_METRIC,
    PREEMPTIBLE_METRIC,
    QUOTA_METRIC_BY_FAMILY,
    UNKNOWN_METRIC,
    CapacityClient,
    EligibleCandidate,
    GoogleCapacityClient,
    PlacementCandidate,
    PlacementConfigError,
    QuotaPacing,
    binding_metric,
    eligible_candidates,
    global_pacing_holds,
    group_eligible_candidates,
    machine_vcpus,
    offered_anywhere,
    quota_metric_for,
)
from ge_core.gcp_batch.shape import LaunchNeed

SUBNET = "ge-batch-subnet"


class FakeCapacity(CapacityClient):
    """Quota rows keyed by (region, metric); offered types keyed by zone."""

    def __init__(
        self,
        quotas: dict[tuple[str, str], tuple[float, float]],
        offered: dict[str, set[str]],
    ) -> None:
        self.quotas = quotas
        self.offered = offered
        self.calls: list[tuple[str, ...]] = []
        #: Regions and zones whose live read raises instead of answering.
        self.raises: dict[str, Exception] = {}
        self.offer_raises: dict[str, Exception] = {}
        #: Project-wide rows (`CPUS_ALL_REGIONS`); empty skips the global check.
        self.project: dict[str, tuple[float, float]] = {}
        self.project_raises: Exception | None = None

    async def project_quotas(self) -> dict[str, tuple[float, float]]:
        self.calls.append(("project",))
        if self.project_raises is not None:
            raise self.project_raises
        return dict(self.project)

    async def region_quotas(self, region: str) -> dict[str, tuple[float, float]]:
        self.calls.append(("quotas", region))
        if region in self.raises:
            raise self.raises[region]
        rows = {m: v for (r, m), v in self.quotas.items() if r == region}
        # Disk is ample unless a test says otherwise; CPU rows stay explicit.
        rows.setdefault(BOOT_DISK_METRIC, (100000.0, 0.0))
        return rows

    async def region_quota(
        self, region: str, metric: str
    ) -> tuple[float, float] | None:
        return (await self.region_quotas(region)).get(metric)

    async def machine_type_offered(self, zone: str, machine_type: str) -> bool:
        self.calls.append(("offered", zone, machine_type))
        if zone in self.offer_raises:
            raise self.offer_raises[zone]
        return machine_type in self.offered.get(zone, set())


def _quotas(
    *regions: str,
    cpus: float = 200.0,
    instances: float = 100.0,
    disk_gb: float = 100000.0,
) -> dict[tuple[str, str], tuple[float, float]]:
    out: dict[tuple[str, str], tuple[float, float]] = {}
    for r in regions:
        out[(r, "CPUS")] = (cpus, 0.0)
        out[(r, INSTANCES_METRIC)] = (instances, 0.0)
        out[(r, BOOT_DISK_METRIC)] = (disk_gb, 0.0)
    return out


def _settings(**overrides: object) -> GcpBatchSettings:
    base: dict[str, object] = dict(
        project="proj",
        region="us-east1",
        subnetwork=SUBNET,
        machine_type="e2-standard-4",
    )
    base.update(overrides)
    return GcpBatchSettings(**base)  # type: ignore[arg-type]


# --- candidate model and settings derivation -------------------------------


def test_legacy_region_and_zones_derive_one_candidate_with_settings_subnetwork():
    s = _settings(
        zones=["us-east1-b", "us-east1-c"], fallback_machine_type="n2-standard-4"
    )
    assert s.placements == [
        PlacementCandidate(
            region="us-east1",
            zones=["us-east1-b", "us-east1-c"],
            subnetwork=SUBNET,
            machine_types=["e2-standard-4", "n2-standard-4"],
        )
    ]
    # Legacy accessors keep working for existing callers.
    assert s.region == "us-east1"
    assert s.zones == ["us-east1-b", "us-east1-c"]
    assert s.machine_type_candidates("e2-standard-4") == [
        "e2-standard-4",
        "n2-standard-4",
    ]


def test_legacy_region_without_zones_takes_the_default_zones_for_that_region():
    s = _settings(region="us-east4")
    assert [c.region for c in s.placements] == ["us-east4"]
    assert s.placements[0].zones == ["us-east4-a", "us-east4-b", "us-east4-c"]


def test_zone_in_another_region_fails_validation_naming_both():
    with pytest.raises(ValueError) as err:
        PlacementCandidate(
            region="us-east1",
            zones=["us-east1-b", "us-central1-a"],
            subnetwork=SUBNET,
            machine_types=["e2-standard-4"],
        )
    text = str(err.value)
    assert "us-central1-a" in text and "us-east1" in text


def test_subnetwork_path_naming_another_region_fails_validation_naming_both():
    with pytest.raises(ValueError) as err:
        PlacementCandidate(
            region="us-east1",
            zones=["us-east1-b"],
            subnetwork="projects/p/regions/us-west1/subnetworks/ge-batch-subnet",
            machine_types=["e2-standard-4"],
        )
    text = str(err.value)
    assert "us-west1" in text and "us-east1" in text


def test_relative_subnetwork_form_we_emit_is_checked_too():
    with pytest.raises(ValueError) as err:
        PlacementCandidate(
            region="us-east1",
            zones=["us-east1-b"],
            subnetwork="regions/us-east4/subnetworks/ge-batch-subnet",
            machine_types=["e2-standard-4"],
        )
    text = str(err.value)
    assert "us-east4" in text and "us-east1" in text


def test_legacy_zones_in_another_region_are_refused_on_settings():
    with pytest.raises(ValueError) as err:
        _settings(zones=["us-west1-a"])
    assert "us-west1-a" in str(err.value) and "us-east1" in str(err.value)


def test_candidate_requires_at_least_one_machine_type():
    with pytest.raises(ValueError):
        PlacementCandidate(region="us-east1", zones=["us-east1-b"], machine_types=[])


def test_declared_placements_win_over_legacy_fields():
    declared = [
        PlacementCandidate(
            region="us-west2",
            zones=["us-west2-a"],
            machine_types=["e2-standard-4"],
            subnetwork="ge-batch-subnet-us-west2",
        )
    ]
    s = _settings(zones=["us-east1-b"], placements=declared)
    assert s.placements == declared


def test_default_candidate_list_is_the_nine_us_regions_in_order():
    assert DEFAULT_US_REGIONS == (
        "us-east1",
        "us-east4",
        "us-central1",
        "us-south1",
        "us-east5",
        "us-west1",
        "us-west2",
        "us-west3",
        "us-west4",
    )
    assert tuple(c.region for c in DEFAULT_US_PLACEMENTS) == DEFAULT_US_REGIONS
    for c in DEFAULT_US_PLACEMENTS:
        assert c.zones and all(z.startswith(f"{c.region}-") for z in c.zones)


def test_nine_region_default_is_opt_in_never_derived_from_unset_region():
    # 164 R4/R5: an estate without the per-region Terraform applied must not
    # have its bare subnetwork name fanned out into regions where it doesn't
    # exist, so an unset region derives no placements at all.
    s = GcpBatchSettings(subnetwork=SUBNET, fallback_machine_type="n2-standard-4")
    assert s.placements == []
    # The nine-region shape is reachable only by declaring it explicitly.
    s = GcpBatchSettings(placements=list(DEFAULT_US_PLACEMENTS))
    assert [c.region for c in s.placements] == list(DEFAULT_US_REGIONS)


# --- family -> quota metric ------------------------------------------------


def test_e2_standard_4_resolves_to_cpus_and_four_vcpus():
    assert quota_metric_for("e2-standard-4") == "CPUS"
    assert machine_vcpus("e2-standard-4") == 4
    assert QUOTA_METRIC_BY_FAMILY["n1"] == "CPUS"
    assert QUOTA_METRIC_BY_FAMILY["n2"] == "N2_CPUS"
    assert QUOTA_METRIC_BY_FAMILY["c2d"] == "C2D_CPUS"


def test_unknown_family_raises_instead_of_yielding_empty_set():
    with pytest.raises(PlacementConfigError) as err:
        quota_metric_for("zz-standard-4")
    assert "zz" in str(err.value)


def test_unparseable_vcpu_suffix_raises():
    with pytest.raises(PlacementConfigError):
        machine_vcpus("e2-standard")  # a shared-core name is a row, not a suffix


def test_a_custom_shape_counts_the_segment_after_custom_not_its_memory():
    assert machine_vcpus("e2-custom-4-8192") == 4
    assert machine_vcpus("n2-custom-8-16384") == 8
    with pytest.raises(PlacementConfigError):
        machine_vcpus("e2-custom-large-8192")


# --- eligibility -------------------------------------------------------------


async def test_headroom_below_n_times_vcpus_partially_fits_the_group():
    """180: a region short of the full ask is eligible for the wave it can take,
    not dropped — the availability search reports the CPU metric that binds it."""
    s = _settings(zones=["us-east1-b"])
    cap = FakeCapacity(
        quotas={
            ("us-east1", "CPUS"): (24.0, 8.0),
            ("us-east1", INSTANCES_METRIC): (100.0, 0.0),
        },
        offered={"us-east1-b": {"e2-standard-4"}},
    )
    # headroom 16 vCPUs: one 4-vCPU VM fits fully; five VMs get a wave of four.
    one = await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=1)
    five = await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=5)
    assert [c.region for c in one] == ["us-east1"]
    assert one[0].available_vm_count == 1 and one[0].pacing is None
    assert [c.region for c in five] == ["us-east1"]
    assert five[0].available_vm_count == 4
    assert five[0].pacing == QuotaPacing(metric="CPUS", headroom=16.0, limit=24.0)


async def test_a_region_whose_quota_read_lacks_a_cpu_row_is_skipped_not_fatal():
    """Job b2e40fbe died on "region 'us-central1' reports no 'N2_CPUS' quota row".
    One partial read skips that region this pass; the other regions still place."""
    placements = [
        PlacementCandidate(
            region="us-central1",
            zones=["us-central1-a"],
            machine_types=["n2-standard-4"],
            subnetwork="ge-batch-subnet-us-central1",
        ),
        PlacementCandidate(
            region="us-east1", zones=["us-east1-b"], machine_types=["n2-standard-4"]
        ),
    ]
    s = _settings(placements=placements)
    quotas = _quotas("us-east1")
    quotas[("us-east1", "N2_CPUS")] = (200.0, 0.0)
    quotas[("us-central1", INSTANCES_METRIC)] = (100.0, 0.0)  # no N2_CPUS row
    cap = FakeCapacity(
        quotas=quotas,
        offered={"us-east1-b": {"n2-standard-4"}, "us-central1-a": {"n2-standard-4"}},
    )
    out = await eligible_candidates(s, cap, machine_type="n2-standard-4", vm_count=1)
    assert [c.region for c in out] == ["us-east1"]


async def test_boot_disk_quota_bounds_the_vm_count_a_region_can_take():
    """Live 2026-09-03: SSD_TOTAL_GB 500 with 100 GB boot disks fits five VMs,
    not six, while every CPU row still had headroom. 180: the sixth VM's ask
    is a wave of five, not a dropped candidate."""
    s = _settings(zones=["us-east1-b"], boot_disk_gb=100)
    assert s.boot_disk_gb == 100
    cap = FakeCapacity(
        quotas=_quotas("us-east1", disk_gb=500.0),
        offered={"us-east1-b": {"e2-standard-4"}},
    )
    five = await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=5)
    six = await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=6)
    assert [c.region for c in five] == ["us-east1"]
    assert five[0].available_vm_count == 5 and five[0].pacing is None
    assert [c.region for c in six] == ["us-east1"]
    assert six[0].available_vm_count == 5
    assert six[0].pacing == QuotaPacing(
        metric=BOOT_DISK_METRIC, headroom=500.0, limit=500.0
    )


async def test_instances_headroom_below_vm_count_partially_fits():
    """180: two VMs fit fully; a third VM's ask gets a wave of two, sized on
    INSTANCES headroom, instead of the candidate being dropped."""
    s = _settings(zones=["us-east1-b"])
    cap = FakeCapacity(
        quotas={
            ("us-east1", "CPUS"): (200.0, 0.0),
            ("us-east1", INSTANCES_METRIC): (10.0, 8.0),
        },
        offered={"us-east1-b": {"e2-standard-4"}},
    )
    two = await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=2)
    assert two[0].available_vm_count == 2 and two[0].pacing is None
    three = await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=3)
    assert three[0].available_vm_count == 2
    assert three[0].pacing == QuotaPacing(
        metric=INSTANCES_METRIC, headroom=2.0, limit=10.0
    )


async def test_a_public_address_per_vm_paces_a_region_on_its_address_row():
    """A VM that takes a public address draws one from `IN_USE_ADDRESSES` (575 a
    region, read 2026-11-10); a VM behind NAT draws none, so the row is not read."""
    quotas = {
        ("us-east1", "CPUS"): (200.0, 0.0),
        ("us-east1", INSTANCES_METRIC): (100.0, 0.0),
        ("us-east1", ADDRESS_METRIC): (575.0, 573.0),
    }
    offered = {"us-east1-b": {"e2-standard-4"}}
    public = _settings(zones=["us-east1-b"], external_ip=True)
    [fit] = await eligible_candidates(
        public,
        FakeCapacity(quotas=quotas, offered=offered),
        machine_type="e2-standard-4",
        vm_count=3,
    )
    assert fit.available_vm_count == 2
    assert fit.pacing == QuotaPacing(metric=ADDRESS_METRIC, headroom=2.0, limit=575.0)
    del quotas[("us-east1", ADDRESS_METRIC)]
    [private] = await eligible_candidates(
        _settings(zones=["us-east1-b"]),
        FakeCapacity(quotas=quotas, offered=offered),
        machine_type="e2-standard-4",
        vm_count=3,
    )
    assert private.available_vm_count == 3 and private.pacing is None
    quotas[("us-east1", ADDRESS_METRIC)] = (575.0, 575.0)
    verdict = await binding_metric(
        public,
        FakeCapacity(quotas=quotas, offered=offered),
        requested_machine_type="e2-standard-4",
    )
    assert verdict.metric == ADDRESS_METRIC


async def test_zone_where_type_not_offered_is_dropped_while_others_remain():
    s = _settings(zones=["us-east1-b", "us-east1-c", "us-east1-d"])
    cap = FakeCapacity(
        quotas=_quotas("us-east1"),
        offered={"us-east1-b": {"e2-standard-4"}, "us-east1-d": {"e2-standard-4"}},
    )
    out = await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=1)
    assert out == [
        EligibleCandidate(
            index=0,
            region="us-east1",
            zones=["us-east1-b", "us-east1-d"],
            subnetwork=SUBNET,
            machine_type="e2-standard-4",
        )
    ]


async def test_candidate_with_no_offered_zone_is_dropped_entirely():
    s = _settings(zones=["us-east1-b"])
    cap = FakeCapacity(quotas=_quotas("us-east1"), offered={})
    assert (
        await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=1)
        == []
    )


async def test_declared_order_is_preserved_after_filtering():
    placements = [
        PlacementCandidate(
            region="us-west4",
            zones=["us-west4-a"],
            machine_types=["e2-standard-4"],
            subnetwork="ge-batch-subnet-us-west4",
        ),
        PlacementCandidate(
            region="us-east1", zones=["us-east1-b"], machine_types=["e2-standard-4"]
        ),
        PlacementCandidate(
            region="us-west1",
            zones=["us-west1-a"],
            machine_types=["e2-standard-4"],
            subnetwork="ge-batch-subnet-us-west1",
        ),
        PlacementCandidate(
            region="us-east4",
            zones=["us-east4-a"],
            machine_types=["e2-standard-4"],
            subnetwork="ge-batch-subnet-us-east4",
        ),
    ]
    s = _settings(placements=placements)
    quotas = _quotas("us-west4", "us-east1", "us-west1", "us-east4")
    quotas[("us-west1", "CPUS")] = (4.0, 4.0)  # exhausted headroom
    cap = FakeCapacity(
        quotas=quotas,
        offered={
            "us-west4-a": {"e2-standard-4"},
            "us-east1-b": {"e2-standard-4"},
            "us-west1-a": {"e2-standard-4"},
            "us-east4-a": {"e2-standard-4"},
        },
    )
    out = await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=1)
    assert [(c.index, c.region) for c in out] == [
        (0, "us-west4"),
        (1, "us-east1"),
        (3, "us-east4"),
    ]


async def test_missing_quota_row_skips_the_region_this_pass(caplog):
    """A partial quota read (b2e40fbe, 2026-10-29) is a transient fault, so the region
    is skipped with a warning naming the row; it is no longer a configuration error."""
    s = _settings(zones=["us-east1-b"])
    cap = FakeCapacity(
        quotas={("us-east1", INSTANCES_METRIC): (100.0, 0.0)},
        offered={"us-east1-b": {"e2-standard-4"}},
    )
    out = await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=1)
    assert out == []
    assert "CPUS" in caplog.text and "us-east1" in caplog.text


async def test_unmapped_family_raises_before_any_capacity_read():
    s = _settings(zones=["us-east1-b"])
    cap = FakeCapacity(
        quotas=_quotas("us-east1"), offered={"us-east1-b": {"zz-standard-4"}}
    )
    with pytest.raises(PlacementConfigError):
        await eligible_candidates(s, cap, machine_type="zz-standard-4", vm_count=1)
    assert cap.calls == []


async def test_n2_family_reads_n2_cpus_metric():
    s = _settings(zones=["us-east1-b"], machine_type="n2-standard-8")
    cap = FakeCapacity(
        quotas={
            ("us-east1", "N2_CPUS"): (200.0, 0.0),
            ("us-east1", "CPUS"): (8.0, 8.0),  # reading this metric would exclude
            ("us-east1", INSTANCES_METRIC): (100.0, 0.0),
        },
        offered={"us-east1-b": {"n2-standard-8"}},
    )
    out = await eligible_candidates(s, cap, machine_type="n2-standard-8", vm_count=1)
    assert [c.machine_type for c in out] == ["n2-standard-8"]
    # Both metrics come from one regional read, not one call each (review #6).
    assert cap.calls.count(("quotas", "us-east1")) == 1


async def test_a_transient_region_failure_skips_that_region_not_the_whole_pass():
    placements = [
        PlacementCandidate(
            region="us-east1", zones=["us-east1-b"], machine_types=["e2-standard-4"]
        ),
        PlacementCandidate(
            region="us-west1",
            zones=["us-west1-a"],
            machine_types=["e2-standard-4"],
            subnetwork="ge-batch-subnet-us-west1",
        ),
        PlacementCandidate(
            region="us-east4",
            zones=["us-east4-a"],
            machine_types=["e2-standard-4"],
            subnetwork="ge-batch-subnet-us-east4",
        ),
    ]
    s = _settings(placements=placements)
    cap = FakeCapacity(
        quotas=_quotas("us-east1", "us-west1", "us-east4"),
        offered={
            "us-east1-b": {"e2-standard-4"},
            "us-west1-a": {"e2-standard-4"},
            "us-east4-a": {"e2-standard-4"},
        },
    )
    cap.raises["us-west1"] = RuntimeError("compute regions.get: 503")
    out = await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=1)
    assert [(c.index, c.region) for c in out] == [(0, "us-east1"), (2, "us-east4")]


async def test_an_unmapped_family_fault_in_one_region_still_propagates():
    """A machine family with no quota metric is our configuration, so it stays fatal."""
    placements = [
        PlacementCandidate(
            region="us-east1", zones=["us-east1-b"], machine_types=["zz-standard-4"]
        ),
    ]
    s = _settings(placements=placements)
    cap = FakeCapacity(
        quotas=_quotas("us-east1"), offered={"us-east1-b": {"zz-standard-4"}}
    )
    with pytest.raises(PlacementConfigError):
        await eligible_candidates(s, cap, machine_type="zz-standard-4", vm_count=1)


async def test_a_zone_whose_offer_check_raises_is_dropped_not_the_candidate():
    s = _settings(zones=["us-east1-b", "us-east1-c"])
    cap = FakeCapacity(
        quotas=_quotas("us-east1"),
        offered={"us-east1-b": {"e2-standard-4"}, "us-east1-c": {"e2-standard-4"}},
    )
    cap.offer_raises["us-east1-b"] = RuntimeError("compute machineTypes.get: 503")
    out = await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=1)
    assert [c.zones for c in out] == [["us-east1-c"]]


# --- Google implementation over stubbed compute clients ---------------------


async def test_google_capacity_client_reads_quotas_and_not_found(
    monkeypatch: pytest.MonkeyPatch,
):
    from google.api_core.exceptions import NotFound
    from google.cloud import compute_v1

    class Regions:
        def __init__(self, **_: object) -> None: ...

        def get(self, *, project: str, region: str) -> compute_v1.Region:
            assert (project, region) == ("proj", "us-east1")
            return compute_v1.Region(
                quotas=[compute_v1.Quota(metric="CPUS", limit=24.0, usage=3.0)]
            )

    class MachineTypes:
        def __init__(self, **_: object) -> None: ...

        def get(self, *, project: str, zone: str, machine_type: str) -> object:
            if zone == "us-east1-d":
                raise NotFound("no such machine type")
            return object()

    monkeypatch.setattr(compute_v1, "RegionsClient", Regions)
    monkeypatch.setattr(compute_v1, "MachineTypesClient", MachineTypes)
    monkeypatch.setattr(
        "google.oauth2.service_account.Credentials.from_service_account_info",
        classmethod(lambda cls, info, scopes: object()),
    )
    client = GoogleCapacityClient(project="proj", credentials=object())
    assert await client.region_quotas("us-east1") == {"CPUS": (24.0, 3.0)}
    assert await client.region_quota("us-east1", "CPUS") == (24.0, 3.0)
    assert await client.region_quota("us-east1", "N2_CPUS") is None
    assert await client.machine_type_offered("us-east1-b", "e2-standard-4") is True
    assert await client.machine_type_offered("us-east1-d", "e2-standard-4") is False


async def test_google_checks_attached_gpu_offers_with_exact_probes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An attached T4 needs both exact probes even in a two-type request."""
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import compute_v1

    machine_types = Mock(spec=compute_v1.MachineTypesClient)
    machine_types.list.return_value = [
        compute_v1.MachineType(name="n1-standard-4"),
        compute_v1.MachineType(name="n1-standard-8"),
    ]
    accelerators = Mock(spec=compute_v1.AcceleratorTypesClient)
    monkeypatch.setattr(
        compute_v1, "MachineTypesClient", Mock(return_value=machine_types)
    )
    monkeypatch.setattr(
        compute_v1, "AcceleratorTypesClient", Mock(return_value=accelerators)
    )
    client = GoogleCapacityClient(project="proj", credentials=AnonymousCredentials())
    zone = "us-east1-b"

    assert await client.machine_types_offered(
        zone, ["n1-standard-4+nvidia-tesla-t4:1", "n1-standard-8"]
    ) == [True, True]
    assert machine_types.get.call_args_list == [
        call(project="proj", zone=zone, machine_type="n1-standard-4"),
        call(project="proj", zone=zone, machine_type="n1-standard-8"),
    ]
    accelerators.get.assert_called_once_with(
        project="proj", zone=zone, accelerator_type="nvidia-tesla-t4"
    )
    machine_types.list.assert_not_called()


@pytest.mark.parametrize("list_status", [200, 403, 404, 503])
async def test_google_batches_distinct_sibling_offers_per_zone(
    monkeypatch: pytest.MonkeyPatch,
    list_status: int,
) -> None:
    """List once per zone and distinguish absence, denial, and service failure."""
    from google.api_core.exceptions import Forbidden, NotFound, ServiceUnavailable
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import compute_v1

    reads: list[tuple[str, str]] = []
    offerings = {
        "us-east1-b": ("e2-standard-4", "e2-standard-8"),
        "us-east1-c": ("e2-standard-4",),
    }
    list_error = {
        403: Forbidden("Required compute.machineTypes.list permission"),
        404: NotFound("us-east1-b"),
        503: ServiceUnavailable("Compute service unavailable"),
    }.get(list_status)

    class Machines:
        """Serve the same offers through both Compute methods and count reads."""

        def __init__(self, **_: object) -> None:
            """Accept the real client's initialization arguments."""

        def get(self, *, project: str, zone: str, machine_type: str) -> object:
            """Return one type or its conclusive absence."""
            reads.append(("get", zone))
            if machine_type not in offerings[zone]:
                raise NotFound(machine_type)
            return object()

        def list(
            self, *, request: compute_v1.ListMachineTypesRequest
        ) -> list[compute_v1.MachineType]:
            """Return only the requested, available types."""
            reads.append(("list", request.zone))
            assert request.project == "proj"
            assert (
                request.filter == '(name = "e2-standard-4") OR (name = "e2-standard-8")'
            )
            if list_error is not None and request.zone == "us-east1-b":
                raise list_error
            return [
                compute_v1.MachineType(name=shape) for shape in offerings[request.zone]
            ]

    monkeypatch.setattr(compute_v1, "MachineTypesClient", Machines)
    client = GoogleCapacityClient(project="proj", credentials=AnonymousCredentials())
    capacity = FakeCapacity(_quotas("us-east1"), {})
    monkeypatch.setattr(client, "project_quotas", capacity.project_quotas)
    monkeypatch.setattr(client, "region_quotas", capacity.region_quotas)
    settings = _settings(zones=list(offerings))
    needs = Counter(
        [LaunchNeed(), LaunchNeed(cpus=8, memory_mib=16_384, declared=True)]
    )
    pick = partial(
        group_eligible_candidates,
        settings,
        client,
        requested_machine_type=None,
        vm_count=2,
        needs=needs,
    )
    check = partial(
        binding_metric, settings, client, requested_machine_type=None, needs=needs
    )
    if list_status == 403:
        with pytest.raises(PlacementConfigError, match=r"compute\.machineTypes\.list"):
            await pick()
        with pytest.raises(PlacementConfigError, match=r"compute\.machineTypes\.list"):
            await check()
    else:
        found = await pick()
        picked = [
            (candidate.zones, candidate.available_vm_count) for candidate in found
        ]
        verdict = await check()
        assert picked == ([(["us-east1-b"], 2)] if list_status == 200 else [])
        assert verdict.metric == (UNKNOWN_METRIC if list_status == 503 else None)
        assert verdict.eligible_now == (list_status == 200)
    assert Counter(reads) == {("list", "us-east1-b"): 2, ("list", "us-east1-c"): 2}


async def test_spot_jobs_are_sized_against_preemptible_quota():
    """Devin r4: Spot capacity is one regional pool, not the family's CPU quota."""
    from ge_core.gcp_batch.placement import PREEMPTIBLE_METRIC, PlacementCandidate

    settings = _settings(
        placements=[
            PlacementCandidate(
                region="us-east1", zones=["us-east1-b"], machine_types=["e2-standard-4"]
            ),
            PlacementCandidate(
                region="us-east4",
                zones=["us-east4-a"],
                machine_types=["e2-standard-4"],
                subnetwork="ge-batch-subnet-us-east4",
            ),
        ]
    )
    cap = FakeCapacity(
        {
            ("us-east1", "CPUS"): (100.0, 0.0),
            ("us-east1", INSTANCES_METRIC): (100.0, 0.0),
            ("us-east1", PREEMPTIBLE_METRIC): (8.0, 8.0),  # spot pool exhausted
            ("us-east4", "CPUS"): (100.0, 0.0),
            ("us-east4", INSTANCES_METRIC): (100.0, 0.0),
            ("us-east4", PREEMPTIBLE_METRIC): (100.0, 0.0),
        },
        {"us-east1-b": {"e2-standard-4"}, "us-east4-a": {"e2-standard-4"}},
    )
    standard = await eligible_candidates(
        settings, cap, machine_type="e2-standard-4", vm_count=1
    )
    spot = await eligible_candidates(
        settings,
        cap,
        machine_type="e2-standard-4",
        vm_count=1,
        provisioning_model="SPOT",
    )
    assert [c.region for c in standard] == ["us-east1", "us-east4"]
    assert [c.region for c in spot] == ["us-east4"]


def test_shared_core_machine_types_have_a_vcpu_row():
    """Devin r4: e2-micro/small/medium carry no numeric suffix but are valid shapes."""
    from ge_core.gcp_batch.placement import machine_vcpus, quota_metric_for

    assert [machine_vcpus(m) for m in ("e2-micro", "e2-small", "e2-medium")] == [
        2,
        2,
        2,
    ]
    assert quota_metric_for("e2-medium") == "CPUS"
    with pytest.raises(PlacementConfigError):
        machine_vcpus("e2-standard")


def test_quota_metric_reads_the_provisioning_model_case_insensitively():
    """Devin r10: a configured `spot` must size against PREEMPTIBLE_CPUS."""
    from ge_core.gcp_batch.placement import quota_metric_for

    assert quota_metric_for("e2-standard-4", "spot") == PREEMPTIBLE_METRIC
    assert quota_metric_for("e2-standard-4", "SPOT") == PREEMPTIBLE_METRIC
    assert quota_metric_for("e2-standard-4", "standard") == "CPUS"


def test_try_list_leads_with_the_request_and_keeps_the_candidate_fallbacks():
    from ge_core.gcp_batch.placement import PlacementCandidate, try_list

    candidate = PlacementCandidate(
        region="us-east1", machine_types=["n2-standard-4", "e2-standard-4"]
    )
    assert try_list(candidate, None) == ["n2-standard-4", "e2-standard-4"]
    assert try_list(candidate, "c2-standard-4") == ["c2-standard-4", "e2-standard-4"]
    assert try_list(candidate, "e2-standard-4") == ["e2-standard-4"]


async def test_group_eligibility_sizes_each_candidate_on_its_own_machine_type():
    """Devin r10: without a job override the runner tries each candidate's own
    machine types, so the group's headroom check must size those, not the global one."""
    from ge_core.gcp_batch.placement import (
        PlacementCandidate,
        group_eligible_candidates,
    )

    settings = GcpBatchSettings(
        machine_type="e2-standard-4",
        placements=[
            PlacementCandidate(
                region="us-east1",
                zones=["us-east1-b"],
                machine_types=["c2d-standard-4"],
            ),
            PlacementCandidate(
                region="us-east4",
                zones=["us-east4-a"],
                machine_types=["n2-standard-4"],
                subnetwork="ge-batch-subnet-us-east4",
            ),
        ],
    )
    cap = FakeCapacity(
        {
            ("us-east1", "C2D_CPUS"): (8.0, 0.0),  # two c2d-standard-4, not six
            ("us-east1", "N2_CPUS"): (100.0, 0.0),
            ("us-east1", "CPUS"): (1000.0, 0.0),
            ("us-east1", INSTANCES_METRIC): (100.0, 0.0),
            ("us-east4", "C2D_CPUS"): (100.0, 0.0),
            ("us-east4", "N2_CPUS"): (100.0, 0.0),
            ("us-east4", "CPUS"): (0.0, 0.0),
            ("us-east4", INSTANCES_METRIC): (100.0, 0.0),
        },
        {
            "us-east1-b": {"c2d-standard-4", "e2-standard-4"},
            "us-east4-a": {"n2-standard-4"},
        },
    )
    group = await group_eligible_candidates(
        settings, cap, requested_machine_type=None, vm_count=6
    )
    # 180: us-east1 is eligible on its own wave of two; 183: us-east4's full fit
    # of six ranks first although declared second.
    assert [(e.region, e.machine_type, e.available_vm_count) for e in group] == [
        ("us-east4", "n2-standard-4", 6),
        ("us-east1", "c2d-standard-4", 2),
    ]
    assert group[0].pacing is None
    assert group[1].pacing == QuotaPacing(metric="C2D_CPUS", headroom=8.0, limit=8.0)
    override = await group_eligible_candidates(
        settings, cap, requested_machine_type="e2-standard-4", vm_count=6
    )
    assert [(e.region, e.machine_type) for e in override] == [
        ("us-east1", "e2-standard-4")
    ]


class _Denied(Exception):
    """Shaped like google.api_core.exceptions.PermissionDenied."""

    code = 403


async def test_a_denied_capacity_read_is_a_config_fault_not_a_skipped_region():
    """A 403 is the worker's own IAM and every region repeats it: refuse, never
    queue unbound (seen live 2026-09-03 before the reserver role had the reads)."""
    placements = [
        PlacementCandidate(
            region="us-east1", zones=["us-east1-b"], machine_types=["e2-standard-4"]
        ),
        PlacementCandidate(
            region="us-east4",
            zones=["us-east4-a"],
            machine_types=["e2-standard-4"],
            subnetwork="ge-batch-subnet-us-east4",
        ),
    ]
    s = _settings(placements=placements)
    cap = FakeCapacity(
        quotas=_quotas("us-east1", "us-east4"),
        offered={"us-east1-b": {"e2-standard-4"}, "us-east4-a": {"e2-standard-4"}},
    )
    cap.raises["us-east1"] = _Denied(
        "403 GET .../regions/us-east1: Required 'compute.regions.get' permission"
    )
    with pytest.raises(PlacementConfigError, match="compute.regions.get"):
        await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=1)
    cap.raises.clear()
    cap.offer_raises["us-east4-a"] = _Denied("Required 'compute.machineTypes.get'")
    with pytest.raises(PlacementConfigError, match="compute.machineTypes.get"):
        await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=1)


def test_suffixed_machine_shapes_count_their_numeric_vcpu_part():
    """Macroscope r1: `-lssd` / `-metal` shapes and Unicode digits."""
    from ge_core.gcp_batch.placement import machine_vcpus

    assert machine_vcpus("c3-standard-8-lssd") == 8
    assert machine_vcpus("c3-standard-192-metal") == 192
    assert machine_vcpus("n2-custom-6-12288") == 6
    with pytest.raises(PlacementConfigError):
        machine_vcpus("e2-standard-\u00b2")


def test_shared_core_families_draw_on_the_cpus_pool():
    from ge_core.gcp_batch.placement import machine_vcpus, quota_metric_for

    assert quota_metric_for("f1-micro") == "CPUS"
    assert quota_metric_for("g1-small") == "CPUS"
    assert machine_vcpus("f1-micro") == 1


async def test_spot_without_a_preemptible_row_is_sized_on_the_family_pool():
    """Macroscope r2: a project with no PREEMPTIBLE_CPUS row still places Spot."""
    s = _settings()
    cap = FakeCapacity(
        quotas=_quotas("us-east1"), offered={"us-east1-b": {"e2-standard-4"}}
    )
    spot = await eligible_candidates(
        s, cap, machine_type="e2-standard-4", vm_count=1, provisioning_model="SPOT"
    )
    assert [c.region for c in spot] == ["us-east1"]
    cap.quotas[("us-east1", PREEMPTIBLE_METRIC)] = (0.0, 0.0)
    assert (
        await eligible_candidates(
            s, cap, machine_type="e2-standard-4", vm_count=1, provisioning_model="SPOT"
        )
        == []
    )


async def test_the_project_wide_cpu_cap_makes_every_region_ineligible():
    """Macroscope r1: CPUS_ALL_REGIONS is short even when each region has room."""
    s = _settings()
    cap = FakeCapacity(
        quotas=_quotas("us-east1"), offered={"us-east1-b": {"e2-standard-4"}}
    )
    cap.project[GLOBAL_CPUS_METRIC] = (64.0, 62.0)  # two vCPUs left, four needed
    assert (
        await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=1)
        == []
    )
    cap.project[GLOBAL_CPUS_METRIC] = (64.0, 60.0)
    assert (
        len(await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=1))
        == 1
    )
    # frlM_: an unknown project cap defers eligibility instead of launching unbound.
    cap.project_raises = RuntimeError("503 backend")
    assert (
        await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=1)
        == []
    )
    cap.project_raises = _Denied("403 Required 'compute.projects.get' permission")
    with pytest.raises(PlacementConfigError, match="compute.projects.get"):
        await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=1)


async def test_binding_metric_names_the_global_cap_when_it_is_short():
    """183: the global cap binds every candidate alike, so the caller waits."""
    s = _settings(placements=DEFAULT_US_PLACEMENTS, subnetwork=None)
    cap = FakeCapacity(quotas=_quotas(*DEFAULT_US_REGIONS), offered={})
    cap.project[GLOBAL_CPUS_METRIC] = (64.0, 62.0)  # two vCPUs left, four needed
    assert (
        await binding_metric(s, cap, requested_machine_type="e2-standard-4")
    ).metric == GLOBAL_CPUS_METRIC


async def test_binding_metric_names_the_regional_cpu_row_when_global_has_room():
    """183: a genuine regional exhaustion names its own metric, not the global
    one, so a prompt refusal can tell the caller what to raise."""
    s = _settings(region="us-east1")
    cap = FakeCapacity(
        quotas={
            ("us-east1", "CPUS"): (4.0, 4.0),  # zero headroom
            ("us-east1", INSTANCES_METRIC): (100.0, 0.0),
        },
        offered={},
    )
    assert (
        await binding_metric(s, cap, requested_machine_type="e2-standard-4")
    ).metric == "CPUS"


async def test_binding_metric_reports_the_binding_rows_real_headroom_and_limit():
    """fpFES: two free vCPUs under a limit of 64 is real evidence — never the
    fabricated zeros a zero-wave marker used to persist for a known metric."""
    s = _settings(region="us-east1")
    cap = FakeCapacity(
        quotas={
            ("us-east1", "CPUS"): (64.0, 62.0),  # 2 vCPUs free, 4 needed
            ("us-east1", INSTANCES_METRIC): (100.0, 0.0),
        },
        offered={},
    )
    result = await binding_metric(s, cap, requested_machine_type="e2-standard-4")
    assert result.metric == "CPUS"
    assert result.headroom == 2.0 and result.limit == 64.0


async def test_binding_metric_is_none_on_a_physical_zone_stockout():
    """183: ample quota everywhere means the exhaustion is a reservation
    stockout, not a metric to name."""
    s = _settings(region="us-east1")
    cap = FakeCapacity(quotas=_quotas("us-east1"), offered={})
    assert (
        await binding_metric(s, cap, requested_machine_type="e2-standard-4")
    ).metric is None


async def test_binding_metric_ignores_a_region_with_real_headroom() -> None:
    """fobS1: one candidate confirmed exhausted on CPUS while another is
    confirmed to have headroom means the pass-wide zero is a stockout
    somewhere, not a CPUS shortage every candidate needs raised."""
    placements = [
        PlacementCandidate(
            region="us-east1", zones=["us-east1-b"], machine_types=["e2-standard-4"]
        ),
        PlacementCandidate(
            region="us-east4",
            zones=["us-east4-a"],
            machine_types=["e2-standard-4"],
            subnetwork="ge-batch-subnet-us-east4",
        ),
    ]
    s = _settings(placements=placements)
    cap = FakeCapacity(
        quotas={
            ("us-east1", "CPUS"): (4.0, 4.0),  # zero headroom
            ("us-east1", INSTANCES_METRIC): (100.0, 0.0),
            ("us-east4", "CPUS"): (200.0, 0.0),  # ample headroom
            ("us-east4", INSTANCES_METRIC): (100.0, 0.0),
        },
        offered={},
    )
    assert (
        await binding_metric(s, cap, requested_machine_type="e2-standard-4")
    ).metric is None


async def test_binding_metric_returns_none_when_metrics_differ_across_regions():
    """fobS1: two candidates confirmed exhausted, but on different metrics,
    means no single quota raise fixes both — report nothing to raise."""
    placements = [
        PlacementCandidate(
            region="us-east1", zones=["us-east1-b"], machine_types=["e2-standard-4"]
        ),
        PlacementCandidate(
            region="us-east4",
            zones=["us-east4-a"],
            machine_types=["e2-standard-4"],
            subnetwork="ge-batch-subnet-us-east4",
        ),
    ]
    s = _settings(placements=placements)
    cap = FakeCapacity(
        quotas={
            ("us-east1", "CPUS"): (4.0, 4.0),  # CPUS exhausted
            ("us-east1", INSTANCES_METRIC): (100.0, 0.0),
            ("us-east4", "CPUS"): (200.0, 0.0),
            ("us-east4", INSTANCES_METRIC): (2.0, 2.0),  # INSTANCES exhausted
        },
        offered={},
    )
    assert (
        await binding_metric(s, cap, requested_machine_type="e2-standard-4")
    ).metric is None


async def test_binding_metric_stays_unknown_despite_a_later_regions_headroom():
    """fo2VG/fo2ls: an early inconclusive read must not be overridden by a
    later candidate's confirmed headroom — the sweep as a whole is still
    unconfirmed, so the caller should wait, not treat it as a stockout."""

    placements = [
        PlacementCandidate(
            region="us-east1", zones=["us-east1-b"], machine_types=["e2-standard-4"]
        ),
        PlacementCandidate(
            region="us-east4",
            zones=["us-east4-a"],
            machine_types=["e2-standard-4"],
            subnetwork="ge-batch-subnet-us-east4",
        ),
    ]
    s = _settings(placements=placements)
    cap = FakeCapacity(
        quotas={
            ("us-east4", "CPUS"): (200.0, 0.0),  # ample headroom, confirmed
            ("us-east4", INSTANCES_METRIC): (100.0, 0.0),
        },
        offered={},
    )
    cap.raises["us-east1"] = RuntimeError("compute regions.get: 503")
    assert (
        await binding_metric(s, cap, requested_machine_type="e2-standard-4")
    ).metric == UNKNOWN_METRIC


async def test_binding_metric_stays_unknown_when_headroom_is_confirmed_first():
    """fo7i-: the same bug, ordered so the confirmed-headroom candidate is
    checked before the inconclusive one — an early return here would skip
    the later region's failed read entirely, not just discard its flag."""

    placements = [
        PlacementCandidate(
            region="us-east1", zones=["us-east1-b"], machine_types=["e2-standard-4"]
        ),
        PlacementCandidate(
            region="us-east4",
            zones=["us-east4-a"],
            machine_types=["e2-standard-4"],
            subnetwork="ge-batch-subnet-us-east4",
        ),
    ]
    s = _settings(placements=placements)
    cap = FakeCapacity(
        quotas={
            ("us-east1", "CPUS"): (200.0, 0.0),  # ample headroom, confirmed first
            ("us-east1", INSTANCES_METRIC): (100.0, 0.0),
        },
        offered={},
    )
    cap.raises["us-east4"] = RuntimeError("compute regions.get: 503")
    assert (
        await binding_metric(s, cap, requested_machine_type="e2-standard-4")
    ).metric == UNKNOWN_METRIC


async def test_binding_metric_sizes_each_candidate_on_its_own_declared_type():
    """fo2lt: with no job override, each candidate is checked on its own
    try-list type — not a caller-supplied type foreign to every candidate,
    which would read the wrong quota family and miss the real blocker."""
    placements = [
        PlacementCandidate(
            region="us-east1", zones=["us-east1-b"], machine_types=["n2-standard-4"]
        ),
        PlacementCandidate(
            region="us-east4",
            zones=["us-east4-a"],
            machine_types=["n2-standard-4"],
            subnetwork="ge-batch-subnet-us-east4",
        ),
    ]
    s = _settings(placements=placements)
    cap = FakeCapacity(
        quotas={
            ("us-east1", "N2_CPUS"): (8.0, 8.0),  # exhausted: the real blocker
            ("us-east1", "CPUS"): (200.0, 0.0),  # ample, but not this shape's pool
            ("us-east1", INSTANCES_METRIC): (100.0, 0.0),
            ("us-east4", "N2_CPUS"): (8.0, 8.0),
            ("us-east4", "CPUS"): (200.0, 0.0),
            ("us-east4", INSTANCES_METRIC): (100.0, 0.0),
        },
        offered={},
    )
    assert (
        await binding_metric(s, cap, requested_machine_type=None)
    ).metric == "N2_CPUS"


async def test_binding_metric_is_unknown_on_a_transient_regional_read_failure():
    """fobcR/fodP9: a transient regional read must not read as confirmed
    no-capacity — the caller should wait and re-check, not refuse."""

    placements = [
        PlacementCandidate(
            region="us-east1", zones=["us-east1-b"], machine_types=["e2-standard-4"]
        ),
        PlacementCandidate(
            region="us-east4",
            zones=["us-east4-a"],
            machine_types=["e2-standard-4"],
            subnetwork="ge-batch-subnet-us-east4",
        ),
    ]
    s = _settings(placements=placements)
    cap = FakeCapacity(
        quotas={
            ("us-east4", "CPUS"): (4.0, 4.0),
            ("us-east4", INSTANCES_METRIC): (100.0, 0.0),
        },
        offered={},
    )
    cap.raises["us-east1"] = RuntimeError("compute regions.get: 503")
    assert (
        await binding_metric(s, cap, requested_machine_type="e2-standard-4")
    ).metric == UNKNOWN_METRIC


async def test_binding_metric_is_unknown_on_a_transient_global_read_failure():
    """fobcR/fodP9: same for the project-wide read the global check needs."""

    s = _settings(region="us-east1")
    cap = FakeCapacity(quotas=_quotas("us-east1"), offered={})
    cap.project_raises = RuntimeError("503 backend")
    assert (
        await binding_metric(s, cap, requested_machine_type="e2-standard-4")
    ).metric == UNKNOWN_METRIC


async def test_binding_metric_is_unknown_when_every_offering_probe_fails():
    """fpFEN: quota reads succeed everywhere but the offering probe itself
    fails transiently — an unconfirmed read, not a confirmed stockout."""

    s = _settings(region="us-east1", zones=["us-east1-b"])
    cap = FakeCapacity(quotas=_quotas("us-east1"), offered={})
    cap.offer_raises["us-east1-b"] = RuntimeError("compute machineTypes.get: 503")
    assert (
        await binding_metric(s, cap, requested_machine_type="e2-standard-4")
    ).metric == UNKNOWN_METRIC


async def test_binding_metric_checks_the_fallback_type_stock_not_just_the_primary():
    """fpFEO: the primary type is globally exhausted but a fallback fits the
    global cap; only the fallback's own physical stockout should be
    reported, never the global metric a viable fallback never needed."""
    placements = [
        PlacementCandidate(
            region="us-east1",
            zones=["us-east1-b"],
            machine_types=["e2-standard-8", "e2-standard-2"],
        )
    ]
    s = _settings(placements=placements)
    cap = FakeCapacity(quotas=_quotas("us-east1"), offered={})
    # Four global vCPUs free: too few for the 8-vCPU primary, enough for the
    # 2-vCPU fallback — but the fallback is not physically offered anywhere.
    cap.project[GLOBAL_CPUS_METRIC] = (64.0, 60.0)
    assert (await binding_metric(s, cap, requested_machine_type=None)).metric is None


async def test_eligibility_prefers_the_global_metric_on_a_fit_count_tie():
    """fobSy: when the global cap and a regional row tie on VM count, the
    global metric is the one worth raising — it binds every other region."""
    s = _settings(zones=["us-east1-b"])
    cap = FakeCapacity(
        quotas={
            ("us-east1", "CPUS"): (24.0, 8.0),  # 16 vCPUs -> four 4-vCPU VMs
            ("us-east1", INSTANCES_METRIC): (100.0, 0.0),
        },
        offered={"us-east1-b": {"e2-standard-4"}},
    )
    cap.project[GLOBAL_CPUS_METRIC] = (100.0, 84.0)  # also 16 vCPUs -> tie
    five = await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=5)
    assert five[0].pacing == QuotaPacing(
        metric=GLOBAL_CPUS_METRIC, headroom=16.0, limit=100.0
    )


class CountingCapacity(FakeCapacity):
    """Tracks how many live reads overlap, the way the SDK's HTTP pool sees them."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.in_flight = 0
        self.peak = 0

    async def _enter(self) -> None:
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        await asyncio.sleep(0)

    async def region_quotas(self, region: str) -> dict[str, tuple[float, float]]:
        await self._enter()
        try:
            return await super().region_quotas(region)
        finally:
            self.in_flight -= 1

    async def machine_type_offered(self, zone: str, machine_type: str) -> bool:
        await self._enter()
        try:
            return await super().machine_type_offered(zone, machine_type)
        finally:
            self.in_flight -= 1


async def test_eligibility_reads_never_exceed_the_sdk_http_pool() -> None:
    """Nine regions and 28 zones in one pass overflowed the SDK's ten-connection
    pool (2026-09-03, 'Connection pool is full'); reads are bounded per pass."""
    from ge_core.gcp_batch.placement import (
        CAPACITY_READ_CONCURRENCY,
        DEFAULT_US_REGIONS,
        DEFAULT_US_ZONES,
    )

    quotas = {
        (r, m): (200.0, 0.0)
        for r in DEFAULT_US_REGIONS
        for m in ("N2_CPUS", "INSTANCES")
    }
    offered = {
        z: {"n2-standard-4"} for r in DEFAULT_US_REGIONS for z in DEFAULT_US_ZONES[r]
    }
    capacity = CountingCapacity(quotas, offered)
    settings = _settings(
        placements=[
            {
                "region": r,
                "zones": list(DEFAULT_US_ZONES[r]),
                "subnetwork": f"ge-batch-subnet-{r}",
                "machine_types": ["n2-standard-4"],
            }
            for r in DEFAULT_US_REGIONS
        ]
    )
    found = await eligible_candidates(
        settings, capacity, machine_type="n2-standard-4", vm_count=1
    )
    assert [c.region for c in found] == list(DEFAULT_US_REGIONS)
    assert sum(len(c.zones) for c in found) == 28
    assert capacity.peak <= CAPACITY_READ_CONCURRENCY
    assert CAPACITY_READ_CONCURRENCY < 10


async def test_binding_metric_is_unknown_when_a_candidate_became_eligible() -> None:
    """frL_R: quota headroom plus an offered zone means the eligibility sweep's
    empty answer is stale, so the verdict is inconclusive, not stockout."""
    placements = [
        PlacementCandidate(
            region="us-east4",
            zones=["us-east4-a"],
            machine_types=["e2-standard-4"],
            subnetwork="ge-batch-subnet-us-east4",
        ),
    ]
    s = _settings(placements=placements)
    cap = FakeCapacity(
        quotas={
            ("us-east4", "CPUS"): (200.0, 0.0),
            ("us-east4", INSTANCES_METRIC): (100.0, 0.0),
        },
        offered={"us-east4-a": {"e2-standard-4"}},
    )
    verdict = await binding_metric(s, cap, requested_machine_type="e2-standard-4")
    assert verdict.metric is None and verdict.eligible_now is True


async def test_offered_anywhere_refuses_only_on_conclusive_answers() -> None:
    """frGTt: every zone saying no refuses the shape; a failed probe does not."""
    placements = [
        PlacementCandidate(
            region="us-east4",
            zones=["us-east4-a", "us-east4-b"],
            machine_types=["e2-standard-4"],
            subnetwork="ge-batch-subnet-us-east4",
        ),
    ]
    s = _settings(placements=placements)
    nowhere = FakeCapacity(quotas={}, offered={})
    assert await offered_anywhere(s, nowhere, "e2-standard-999999") is False
    somewhere = FakeCapacity(quotas={}, offered={"us-east4-b": {"e2-standard-4"}})
    assert await offered_anywhere(s, somewhere, "e2-standard-4") is True


async def test_global_pacing_releases_when_any_fallback_shape_fits_the_group() -> None:
    """frd5b: 120 free vCPUs admit 30 four-vCPU VMs but 60 two-vCPU ones, so a
    group of fifty is no longer paced once the fallback shape is considered."""
    placements = [
        PlacementCandidate(
            region="us-east4",
            zones=["us-east4-a"],
            machine_types=["e2-standard-4", "e2-standard-2"],
            subnetwork="ge-batch-subnet-us-east4",
        ),
    ]
    s = _settings(placements=placements)
    cap = FakeCapacity(
        quotas={}, offered={"us-east4-a": {"e2-standard-4", "e2-standard-2"}}
    )
    cap.project = {GLOBAL_CPUS_METRIC: (152.0, 32.0)}
    assert await global_pacing_holds(s, cap, None, 50) is False
    # A job that pinned the four-vCPU shape still waits: only its own fallbacks count.
    pinned_only = _settings(
        placements=[
            PlacementCandidate(
                region="us-east4",
                zones=["us-east4-a"],
                machine_types=["e2-standard-4"],
                subnetwork="ge-batch-subnet-us-east4",
            )
        ]
    )
    assert await global_pacing_holds(pinned_only, cap, "e2-standard-4", 50) is True
    cap.project = {GLOBAL_CPUS_METRIC: (400.0, 0.0)}
    assert await global_pacing_holds(pinned_only, cap, "e2-standard-4", 50) is False


async def test_an_a2_shape_does_not_draw_the_global_cpu_cap() -> None:
    """Four free CPUs and a group of two are not paced by a 12-vCPU A2 shape.
    A2 has no CPUS_ALL_REGIONS row."""
    placements = [
        PlacementCandidate(
            region="us-central1",
            zones=["us-central1-a"],
            machine_types=["a2-ultragpu-1g"],
            subnetwork="ge-batch-subnet-us-central1",
        ),
    ]
    s = _settings(placements=placements)
    cap = FakeCapacity(quotas={}, offered={"us-central1-a": {"a2-ultragpu-1g"}})
    cap.project = {GLOBAL_CPUS_METRIC: (64.0, 60.0)}
    assert await global_pacing_holds(s, cap, "a2-ultragpu-1g", 2) is False


async def test_an_offered_fallback_keeps_an_unoffered_request_placeable() -> None:
    """frlNG: the request itself is unoffered but the candidate's fallback is
    offered, so the job is not refused as a config fault."""
    placements = [
        PlacementCandidate(
            region="us-east4",
            zones=["us-east4-a"],
            machine_types=["e2-standard-4", "e2-standard-2"],
            subnetwork="ge-batch-subnet-us-east4",
        ),
    ]
    s = _settings(placements=placements)
    cap = FakeCapacity(quotas={}, offered={"us-east4-a": {"e2-standard-2"}})
    assert await offered_anywhere(s, cap, "e2-standard-999999") is True


async def test_an_unoffered_fallback_cannot_release_the_global_hold() -> None:
    """frips: the two-vCPU fallback would fit the group, but no zone offers it."""
    placements = [
        PlacementCandidate(
            region="us-east4",
            zones=["us-east4-a"],
            machine_types=["e2-standard-4", "e2-standard-2"],
            subnetwork="ge-batch-subnet-us-east4",
        ),
    ]
    s = _settings(placements=placements)
    cap = FakeCapacity(quotas={}, offered={"us-east4-a": {"e2-standard-4"}})
    cap.project = {GLOBAL_CPUS_METRIC: (152.0, 32.0)}
    assert await global_pacing_holds(s, cap, None, 50) is True


async def test_zoneless_candidates_count_as_offered_and_eligible() -> None:
    """frrj2/frvNt: a region-level candidate places without an offering probe,
    so its shapes can release the hold and its headroom marks eligibility."""
    placements = [
        PlacementCandidate(
            region="us-east4",
            zones=[],
            machine_types=["e2-standard-2"],
            subnetwork="ge-batch-subnet-us-east4",
        ),
    ]
    s = _settings(placements=placements)
    cap = FakeCapacity(
        quotas={
            ("us-east4", "CPUS"): (200.0, 0.0),
            ("us-east4", INSTANCES_METRIC): (100.0, 0.0),
        },
        offered={},
    )
    cap.project = {GLOBAL_CPUS_METRIC: (152.0, 32.0)}
    assert await offered_anywhere(s, cap, "e2-standard-999999") is True
    assert await global_pacing_holds(s, cap, None, 50) is False
    verdict = await binding_metric(s, cap, requested_machine_type="e2-standard-2")
    assert verdict.metric is None and verdict.eligible_now is True


async def test_a_denied_offering_probe_is_a_configuration_fault() -> None:
    """frvNv: a 403 on the machine-type read is the worker's IAM, not an outage."""
    placements = [
        PlacementCandidate(
            region="us-east4",
            zones=["us-east4-a"],
            machine_types=["e2-standard-4"],
            subnetwork="ge-batch-subnet-us-east4",
        ),
    ]
    s = _settings(placements=placements)
    cap = FakeCapacity(
        quotas={
            ("us-east4", "CPUS"): (200.0, 0.0),
            ("us-east4", INSTANCES_METRIC): (100.0, 0.0),
        },
        offered={},
    )
    cap.offer_raises["us-east4-a"] = _Denied("403 compute.machineTypes.get denied")
    with pytest.raises(PlacementConfigError, match="machineTypes"):
        await offered_anywhere(s, cap, "e2-standard-4")
    with pytest.raises(PlacementConfigError, match="machineTypes"):
        await binding_metric(s, cap, requested_machine_type="e2-standard-4")


async def test_a_launch_sized_boot_disk_bounds_the_fit_instead_of_the_default():
    """Ticket 415: the default boot disk is 50 GB, so SSD_TOTAL_GB 500 fits ten
    VMs; a launch that names 100 GB fits five. The job's size drives the fit."""
    s = _settings(zones=["us-east1-b"])
    assert s.boot_disk_gb == 50
    cap = FakeCapacity(
        quotas=_quotas("us-east1", disk_gb=500.0),
        offered={"us-east1-b": {"e2-standard-4"}},
    )
    ten = await eligible_candidates(s, cap, machine_type="e2-standard-4", vm_count=12)
    assert ten[0].available_vm_count == 10
    five = await eligible_candidates(
        s, cap, machine_type="e2-standard-4", vm_count=12, boot_disk_gb=100
    )
    assert five[0].available_vm_count == 5


# --- stock-out marks (2026-09-28): evidence the ranker reads beside quota ----

#: When us-central1's first `ZONE_RESOURCE_POOL_EXHAUSTED` insert landed.
STOCKOUT_AT = datetime(2026, 9, 28, 18, 38, 50, tzinfo=UTC)
N2, C2D = "n2-standard-4", "c2d-standard-4"
STOCK_REGIONS = {"us-east1": "bc", "us-east4": "ab", "us-central1": "ab"}


def _stock_settings(*shapes: str) -> GcpBatchSettings:
    """Three regions of production's placement shape, two zones each."""
    return _settings(
        placements=[
            PlacementCandidate(
                region=region,
                zones=[f"{region}-{z}" for z in zones],
                subnetwork=f"{SUBNET}-{region}",
                machine_types=list(shapes),
            )
            for region, zones in STOCK_REGIONS.items()
        ]
    )


def _stock_capacity(
    fewer: dict[tuple[str, str], float] | None = None,
) -> FakeCapacity:
    """100 vCPUs of N2 and C2D in every region, except the rows in `fewer`."""
    quotas = _quotas(*STOCK_REGIONS)
    for region in STOCK_REGIONS:
        for metric in ("N2_CPUS", "C2D_CPUS"):
            quotas[(region, metric)] = (100.0, 0.0)
    for key, limit in (fewer or {}).items():
        quotas[key] = (limit, 0.0)
    offered = {
        f"{region}-{z}": {N2, C2D}
        for region, zones in STOCK_REGIONS.items()
        for z in zones
    }
    return FakeCapacity(quotas, offered)


def _marked(
    zones: list[str], shape: str, at: datetime = STOCKOUT_AT
) -> dict[tuple[str, str], datetime]:
    """The `(zone, machine_type) -> observed_at` shape `recent_zone_stockouts` reads."""
    return {(zone, shape): at for zone in zones}


async def test_a_stocked_out_candidate_ranks_after_an_unmarked_one_with_less_room():
    s = _stock_settings(N2)
    cap = _stock_capacity({("us-east1", "N2_CPUS"): 8.0, ("us-east4", "N2_CPUS"): 8.0})
    marks = _marked(["us-central1-a", "us-central1-b"], N2)
    ranked = await group_eligible_candidates(
        s, cap, requested_machine_type=None, vm_count=6, stockouts=marks
    )
    assert [(e.region, e.available_vm_count) for e in ranked] == [
        ("us-east1", 2),
        ("us-east4", 2),
        ("us-central1", 6),
    ]
    assert [e.stocked_out_at for e in ranked] == [None, None, STOCKOUT_AT]


async def test_stocked_out_candidates_stay_eligible_oldest_mark_first():
    s = _stock_settings(N2)
    cap = _stock_capacity({("us-east1", "N2_CPUS"): 8.0})
    minute = timedelta(minutes=1)
    marks = {
        **_marked(["us-east1-b", "us-east1-c"], N2, STOCKOUT_AT + 2 * minute),
        **_marked(["us-east4-a", "us-east4-b"], N2, STOCKOUT_AT + minute),
        ("us-central1-a", N2): STOCKOUT_AT + 3 * minute,
        ("us-central1-b", N2): STOCKOUT_AT,  # the candidate's oldest mark
    }
    ranked = await group_eligible_candidates(
        s, cap, requested_machine_type=None, vm_count=6, stockouts=marks
    )
    assert [(e.region, e.stocked_out_at) for e in ranked] == [
        ("us-central1", STOCKOUT_AT),
        ("us-east4", STOCKOUT_AT + minute),
        ("us-east1", STOCKOUT_AT + 2 * minute),
    ]


async def test_a_candidate_prefers_its_unmarked_shape_over_a_marked_one():
    s = _stock_settings(N2, C2D)
    cap = _stock_capacity({("us-central1", "C2D_CPUS"): 8.0})
    marks = _marked(["us-central1-a", "us-central1-b"], N2)
    ranked = await group_eligible_candidates(
        s, cap, requested_machine_type=N2, vm_count=6, stockouts=marks
    )
    central = next(e for e in ranked if e.region == "us-central1")
    # n2 fits all six and c2d only two, yet only c2d has not stocked out there.
    assert (central.machine_type, central.available_vm_count) == (C2D, 2)
    assert central.stocked_out_at is None


async def test_marked_zones_move_behind_unmarked_zones_within_a_candidate():
    zones = ["us-central1-a", "us-central1-b", "us-central1-c"]
    s = _settings(
        placements=[
            PlacementCandidate(
                region="us-central1",
                zones=zones,
                subnetwork=f"{SUBNET}-us-central1",
                machine_types=[N2],
            )
        ]
    )
    cap = FakeCapacity(
        {**_quotas("us-central1"), ("us-central1", "N2_CPUS"): (100.0, 0.0)},
        {z: {N2} for z in zones},
    )
    marks = {
        ("us-central1-a", N2): STOCKOUT_AT + timedelta(minutes=1),
        ("us-central1-b", N2): STOCKOUT_AT,
    }
    [central] = await group_eligible_candidates(
        s, cap, requested_machine_type=None, vm_count=1, stockouts=marks
    )
    assert central.zones == ["us-central1-c", "us-central1-b", "us-central1-a"]
    assert central.stocked_out_at is None


async def test_one_unmarked_zone_keeps_a_candidate_unmarked():
    s = _stock_settings(N2)
    cap = _stock_capacity({("us-east1", "N2_CPUS"): 8.0, ("us-east4", "N2_CPUS"): 8.0})
    marks = _marked(["us-central1-a"], N2)  # us-central1-b has not stocked out
    ranked = await group_eligible_candidates(
        s, cap, requested_machine_type=None, vm_count=6, stockouts=marks
    )
    assert [e.region for e in ranked] == ["us-central1", "us-east1", "us-east4"]
    assert ranked[0].stocked_out_at is None
    assert ranked[0].zones == ["us-central1-b", "us-central1-a"]


async def test_no_marks_keeps_the_183_order():
    s = _stock_settings(N2, C2D)
    cap = _stock_capacity({("us-east1", "N2_CPUS"): 8.0, ("us-east1", "C2D_CPUS"): 4.0})
    ranked = await group_eligible_candidates(
        s, cap, requested_machine_type=None, vm_count=6
    )
    assert [(e.index, e.machine_type, e.available_vm_count) for e in ranked] == [
        (1, N2, 6),
        (2, N2, 6),
        (0, N2, 2),
    ]
