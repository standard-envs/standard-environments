"""Each placement decision calculates a sibling's type only once per candidate."""

from collections import Counter

import pytest
from test_gcp_batch_placement import FakeCapacity, _quotas, _settings

import ge_core.gcp_batch.machine_types as machine_types
from ge_core.gcp_batch.placement import (
    PlacementCandidate,
    binding_metric,
    group_eligible_candidates,
)
from ge_core.gcp_batch.shape import LaunchNeed


def test_unplaceable_need_is_remembered_only_for_one_decision(monkeypatch):
    """A missing fit is reused, but a later decision sizes the pair again."""
    need = LaunchNeed(cpus=1000, memory_mib=4096, declared=True)
    original = machine_types.launched_on
    calls = []

    def counted(need, shape):
        """Count real sizing calls, including refusals."""
        calls.append((need, shape))
        return original(need, shape)

    monkeypatch.setattr(machine_types, "launched_on", counted)
    resolve = machine_types.launch_resolver()
    assert resolve(need, "e2-standard-4") is None
    assert resolve(need, "e2-standard-4") is None
    assert calls == [(need, "e2-standard-4")]
    assert machine_types.launch_resolver()(need, "e2-standard-4") is None
    assert len(calls) == 2


@pytest.mark.parametrize("decision", ["eligible", "binding"])
async def test_each_decision_reuses_its_exact_sibling_types(monkeypatch, decision):
    """No repeated sizing within a decision, and a later decision reads new quota."""
    settings = _settings(
        placements=[
            PlacementCandidate(
                region=region,
                zones=[],
                subnetwork=f"subnet-{region}",
                machine_types=["e2-standard-4"],
            )
            for region in ("us-east1", "us-east4")
        ]
    )
    cap = FakeCapacity(_quotas("us-east1", "us-east4", cpus=100), {})
    needs = {
        LaunchNeed(cpus=2, memory_mib=2048, declared=True, boot_disk_gb=50): 2,
        LaunchNeed(cpus=4, memory_mib=8192, declared=True, boot_disk_gb=50): 1,
    }
    original = machine_types.launched_on
    calls = Counter()

    def counted(need, shape):
        """Count real sizing calls rather than replacing their results."""
        calls[(need, shape)] += 1
        return original(need, shape)

    monkeypatch.setattr(machine_types, "launched_on", counted)
    if decision == "eligible":
        result = await group_eligible_candidates(
            settings, cap, requested_machine_type=None, vm_count=3, needs=needs
        )
        assert [(r.region, r.available_vm_count) for r in result] == [
            ("us-east1", 3),
            ("us-east4", 3),
        ]
    else:
        for region in ("us-east1", "us-east4"):
            cap.quotas[(region, "CPUS")] = (0, 0)
        result = await binding_metric(
            settings, cap, requested_machine_type=None, needs=needs
        )
        assert (result.metric, result.headroom, result.limit) == ("CPUS", 0, 0)
    assert len(calls) == len(needs)
    assert set(calls.values()) == {1}

    calls.clear()
    for region in ("us-east1", "us-east4"):
        cap.quotas[(region, "CPUS")] = (0 if decision == "eligible" else 100, 0)
    if decision == "eligible":
        assert not await group_eligible_candidates(
            settings, cap, requested_machine_type=None, vm_count=3, needs=needs
        )
    else:
        result = await binding_metric(
            settings, cap, requested_machine_type=None, needs=needs
        )
        assert result.metric is None and result.eligible_now
    assert len(calls) == len(needs)
    assert set(calls.values()) == {1}
