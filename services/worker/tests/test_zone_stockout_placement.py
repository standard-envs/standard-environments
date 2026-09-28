"""The real runner against the real group observer: a stocked-out decision
re-ranks onto a region with stock (2026-09-28 us-central1 replay)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import sqlalchemy as sa
from test_placement_decision import _decision, _seed_group, _service

from ge_core.config import GcpBatchSettings
from ge_core.gcp_batch.placement import BOOT_DISK_METRIC, PlacementCandidate
from ge_core.gcp_batch.testing import (
    FakeReservations,
    Harness,
    batch_settings,
)
from ge_core.ports.runner import RunHandle, RunStatus
from ge_worker import store

SHAPES = ["n2-standard-4", "c2d-standard-4"]
#: The first three candidates of production's GE_GCPBATCH__PLACEMENTS (.env).
PLACEMENTS = [
    PlacementCandidate(
        region="us-east1",
        zones=["us-east1-b", "us-east1-c", "us-east1-d"],
        subnetwork="ge-batch-subnet",
        machine_types=SHAPES,
    ),
    PlacementCandidate(
        region="us-east4",
        zones=["us-east4-a", "us-east4-b", "us-east4-c"],
        subnetwork="ge-batch-subnet-us-east4",
        machine_types=SHAPES,
    ),
    PlacementCandidate(
        region="us-central1",
        zones=["us-central1-a", "us-central1-b", "us-central1-c", "us-central1-f"],
        subnetwork="ge-batch-subnet-us-central1",
        machine_types=SHAPES,
    ),
]
CENTRAL_ZONES = PLACEMENTS[2].zones
#: The live decision row for group a6cbffcd at 17:27:36Z, read 2026-09-28.
LIVE_QUOTA_PACED = {
    "metric": "SSD_TOTAL_GB",
    "headroom": 500.0,
    "limit": 500.0,
    "wave_size": 10,
    "group_size": 17,
}
#: The audited cadence: one reservation insert every ~17 s.
INSERT_SECONDS = 17


def _settings() -> GcpBatchSettings:
    return batch_settings(
        reserve_first=True,
        machine_type="n2-standard-4",
        fallback_machine_type="c2d-standard-4",
        placements=PLACEMENTS,
    )


def _harness(tmp_path: Path, gcp: GcpBatchSettings) -> Harness:
    h = Harness(tmp_path, settings=gcp)
    # us-east1 has n2 stock; every us-central1 insert is a stock-out (None).
    h.reservations = FakeReservations(  # type: ignore[attr-defined]
        {(zone, "n2-standard-4") for zone in PLACEMENTS[0].zones}
    )
    h.batch.reservations = h.reservations  # type: ignore[attr-defined]

    def tick() -> None:
        h.now += timedelta(seconds=INSERT_SECONDS)

    h.reservations.tick = tick  # type: ignore[attr-defined]
    return h


async def _replay(session, tmp_path: Path, gcp: GcpBatchSettings, h: Harness):
    """Group A decided on us-central1/n2 (the live row), one sibling placing."""
    group_id, jobs = await _seed_group(session, count=17, machine_type="n2-standard-4")
    await store.seed_placement_decision(
        session,
        group_id=group_id,
        candidate_index=2,
        region="us-central1",
        zone="us-central1-a",
        machine_type="n2-standard-4",
        quota_paced=LIVE_QUOTA_PACED,
    )
    job_id = jobs[0].job_id
    await session.commit()
    await session.refresh(jobs[0])
    service = _service(session, h.runner, gcp=gcp)
    observer = service._placement_observer(jobs[0], h.runner)
    assert observer is not None
    # What `_with_placement_candidate` passes a sibling of this group.
    spec = h.spec(
        job_id=job_id,
        placement_candidate_index=2,
        machine_type="n2-standard-4",
    )
    handle: RunHandle = await h.runner.submit(spec)
    handle = await h.runner.status(handle, observer=observer)
    return group_id, jobs, service, handle


async def _marks(session) -> list[tuple[str, str]]:
    rows = await session.execute(
        sa.text("SELECT zone, machine_type FROM gcp_zone_stockouts ORDER BY 1, 2")
    )
    return [(zone, machine_type) for zone, machine_type in rows]


async def test_a_stocked_out_decision_returns_to_an_earlier_candidate_with_room(
    session, users, tmp_path: Path
) -> None:
    gcp = _settings()
    h = _harness(tmp_path, gcp)
    assert h.capacity is not None
    # 500 GB of SSD at 50 GB a VM: the live wave of 10 of 17 in us-central1.
    h.capacity.quota[("us-central1", BOOT_DISK_METRIC)] = (500.0, 0.0)

    group_id, _, _, handle = await _replay(session, tmp_path, gcp, h)

    attempts = [(zone, shape) for _, zone, shape in h.reservations.attempts]  # type: ignore[attr-defined]
    # One pass over us-central1: each zone once per shape, never the a-b-c-f cycle.
    assert (len(attempts), handle.status) == (9, RunStatus.RUNNING)
    assert attempts[:8] == [
        *((zone, "n2-standard-4") for zone in CENTRAL_ZONES),
        *((zone, "c2d-standard-4") for zone in CENTRAL_ZONES),
    ]
    assert attempts[8:] == [("us-east1-b", "n2-standard-4")]
    [request] = h.batch.requests
    assert request.region == "us-east1" and request.zone == "us-east1-b"
    decision = await _decision(session, group_id)
    assert decision is not None
    assert (decision.candidate_index, decision.region) == (0, "us-east1")
    assert await _marks(session) == sorted(
        (zone, shape) for zone in CENTRAL_ZONES for shape in SHAPES
    )


async def test_a_second_group_seeds_past_another_groups_stockout(
    session, users, tmp_path: Path
) -> None:
    gcp = _settings()
    h = _harness(tmp_path, gcp)
    assert h.capacity is not None
    # us-central1 has the most room: 17 of 17, where the east regions fit 10.
    for region in ("us-east1", "us-east4"):
        h.capacity.quota[(region, BOOT_DISK_METRIC)] = (500.0, 0.0)
    await _replay(session, tmp_path, gcp, h)

    group_b, jobs_b = await _seed_group(session, count=17, machine_type="n2-standard-4")
    job_b = jobs_b[0].job_id
    await session.commit()
    await session.refresh(jobs_b[0])
    service = _service(session, h.runner, gcp=gcp)
    spec = await service._with_placement_candidate(
        session, jobs_b[0], h.runner, h.spec(job_id=job_b)
    )
    decision = await _decision(session, group_b)
    assert decision is not None and decision.region != "us-central1"
    assert decision.candidate_index == 0
    assert spec.environment_kwargs["placement_candidate_index"] == 0
