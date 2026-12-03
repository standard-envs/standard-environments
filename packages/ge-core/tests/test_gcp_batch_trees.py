"""U9: a GCP Batch job's phase trees live in the shared CAS bucket; a job begun before
that had its trees copied in (#710 then deleted the batch bucket's copy)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ge_core.gcp_batch.handle import (
    HANDLE_SCHEMA_VERSION,
    GcpBatchHandle,
    tree_location,
)
from ge_core.gcp_batch.manifest import (
    BatchPhase,
    CasLocation,
    PhaseManifest,
    manifest_object,
)
from ge_core.gcp_batch.testing import PROJECT, Harness
from ge_core.ports.runner import RunHandle, RunStatus

CAS = CasLocation(bucket="proj-cas", project=PROJECT)
SUCCEEDED = "SUCCEEDED"


def _typed(handle: RunHandle) -> GcpBatchHandle:
    """The runner's typed handle inside a port `RunHandle`."""
    assert handle.external_ref is not None
    return GcpBatchHandle.model_validate_json(handle.external_ref)


def test_the_recorded_location_wins_else_the_shared_cas() -> None:
    """`tree_location` is the one rule the runner and the job-log reader share; it
    never names the batch bucket."""
    other = CasLocation(bucket="old-cas", project=PROJECT)
    assert tree_location(other, cas=CAS) == other
    assert tree_location(None, cas=CAS) == CAS
    with pytest.raises(ValueError, match="no shared CAS"):
        tree_location(None, cas=None)


async def test_a_new_job_records_its_trees_in_the_cas_and_tells_both_vms(
    tmp_path: Path,
) -> None:
    """Submit records the CAS in the handle and both manifests; wheels go there too."""
    h = Harness(tmp_path)
    spec = h.spec()

    handle = await h.launch(spec)

    assert _typed(handle).trees == CAS
    for phase in BatchPhase:
        manifest = PhaseManifest.model_validate_json(
            await h.named.read(manifest_object(spec.job_id, phase))
        )
        assert manifest.tree_cas == CAS
    assert h.batch.requests[0].plain_env["GE_CODE_STORE"] == "gs://proj-cas"
    assert await h.tree_cas.exists(h.wheel.digest)
    assert not await h.cas.exists(h.wheel.digest)


async def _run_to_terminal(h: Harness, handle: RunHandle) -> RunHandle:
    """Both phases succeed and ship their trees, then one terminal poll."""
    spec_id = _typed(handle).job_id
    h.batch.set_state(h.job_name(spec_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    h.batch.set_state(h.job_name(spec_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec_id, BatchPhase.GRADER)
    return await h.runner.status(handle)


async def test_a_new_jobs_trees_are_read_from_the_cas(tmp_path: Path) -> None:
    """A post-U9 job's trees are written to and read from the CAS only."""
    h = Harness(tmp_path)
    handle = await _run_to_terminal(h, await h.launch(h.spec()))

    typed = _typed(handle)
    assert handle.status is RunStatus.SUCCEEDED
    assert (await h.runner.phase_tree(handle) / "result.json").is_file()
    assert await h.tree_cas.exists(typed.agent.output_digest or "")
    assert not await h.cas.exists(typed.agent.output_digest or "")


async def _as_legacy(h: Harness, handle: RunHandle) -> RunHandle:
    """What a job submitted before U9 looks like: no recorded trees, no tree_cas."""
    typed = _typed(handle).model_copy(update={"trees": None})
    await h.runner._write_handle(typed)  # noqa: SLF001
    for phase in BatchPhase:
        name = manifest_object(typed.job_id, phase)
        manifest = PhaseManifest.model_validate_json(await h.named.read(name))
        await h.named.write(
            name,
            manifest.model_copy(update={"tree_cas": None}).model_dump_json().encode(),
        )
    return handle.model_copy(update={"external_ref": typed.model_dump_json()})


async def test_a_legacy_job_reads_its_trees_from_the_cas(
    tmp_path: Path,
) -> None:
    """A pre-U9 job, recording no trees, reads them from the CAS they were copied to."""
    h = Harness(tmp_path)
    handle = await _as_legacy(h, await h.launch(h.spec()))

    handle = await _run_to_terminal(h, handle)

    assert handle.status is RunStatus.SUCCEEDED
    assert (await h.runner.phase_tree(handle) / "result.json").is_file()


async def test_trees_in_the_cas_with_no_cas_client_are_refused_not_misread(
    tmp_path: Path,
) -> None:
    """A handle naming the CAS must never be read from the batch bucket by default."""
    import pytest

    h = Harness(tmp_path)
    typed = _typed(await h.launch(h.spec()))
    from dataclasses import replace

    clients = replace(await h._clients(), tree_cas=None)  # noqa: SLF001

    with pytest.raises(RuntimeError, match="shared CAS"):
        h.runner._tree_store(clients, typed.trees, typed.job_id)  # noqa: SLF001


@pytest.mark.parametrize("version", [2, 3, 4, 5, 6, 7, 8])
def test_historical_handles_upgrade_without_rewriting_phase_or_tree_data(
    version,
) -> None:
    """Older schemas retain phase records, trees and existing preparation holds."""
    from uuid import uuid4

    from ge_core.gcp_batch.handle import PhaseRecord

    assert HANDLE_SCHEMA_VERSION == 9
    historical = GcpBatchHandle(
        job_id=uuid4(),
        project=PROJECT,
        region="us-east1",
        bucket="proj-batch",
        agent=PhaseRecord(job_name="ge-x-agent-r9", attempt=2, region="us-west4"),
        graded_in_place=version >= 6,
        trees=CAS if version >= 3 else None,
    ).model_dump(
        mode="json",
        exclude={
            "grader_cancel_job_name",
            "grader_cancel_requested_at",
            "grader_cancel_sent",
            "settled_at_agent",
        },
    )
    historical["schema_version"] = version
    if version < 8:
        historical.pop("pause_cancel_requested_at")
        historical.pop("user_paused_at")
        historical.pop("observed_group_pause_at")
    else:
        historical["observed_group_pause_at"] = "2026-11-20T00:00:00Z"
    if version < 6:
        historical.pop("graded_in_place")
    if version < 5:
        historical["agent"].pop("runner_preparation_slot_acquired_at")
    if version < 4:
        historical["agent"].pop("runner_preparation_held_at")
    else:
        historical["agent"]["runner_preparation_held_at"] = "2026-10-03T00:00:00Z"

    upgraded = GcpBatchHandle.model_validate(historical)

    expected = dict(
        historical,
        schema_version=HANDLE_SCHEMA_VERSION,
        graded_in_place=version >= 6,
        pause_cancel_requested_at=None,
        user_paused_at=None,
        observed_group_pause_at=historical.get("observed_group_pause_at"),
        grader_cancel_job_name=None,
        grader_cancel_requested_at=None,
        grader_cancel_sent=False,
        settled_at_agent=False,
    )
    expected["agent"] = dict(
        historical["agent"], runner_preparation_slot_acquired_at=None
    )
    if version < 4:
        expected["agent"]["runner_preparation_held_at"] = None
    assert upgraded.model_dump(mode="json") == expected
    assert upgraded.trees == (CAS if version >= 3 else None)
    assert (upgraded.agent.attempt, upgraded.agent.region) == (2, "us-west4")


@pytest.mark.parametrize("phase", list(BatchPhase))
def test_serialized_preparation_hold_is_refused_by_schema_3_reader(monkeypatch, phase):
    """An older reader refuses the hold before it can drop placement state."""
    from datetime import UTC, datetime
    from uuid import uuid4

    from ge_core.adapters import gcp_batch_runner
    from ge_core.gcp_batch.handle import PhaseRecord

    held_at = datetime(2026, 10, 3, tzinfo=UTC)
    held = PhaseRecord(runner_preparation_held_at=held_at)
    typed = GcpBatchHandle(
        job_id=uuid4(),
        project=PROJECT,
        region="us-east1",
        bucket="proj-batch",
        phase=phase,
        agent=held if phase is BatchPhase.AGENT else PhaseRecord(state=SUCCEEDED),
        grader=held if phase is BatchPhase.GRADER else None,
        trees=CAS,
        placement_started_at=held_at,
    )
    raw = typed.model_dump_json()
    monkeypatch.setattr(gcp_batch_runner, "HANDLE_SCHEMA_VERSION", 3)

    with pytest.raises(gcp_batch_runner.GcpBatchRefused, match="newer than.*3"):
        gcp_batch_runner._parse_handle(raw, "runner_handles row")


@pytest.mark.parametrize("phase", list(BatchPhase))
def test_current_reader_roundtrips_preparation_hold_and_placement_state(phase):
    """Current readers retain either phase's hold, placement clocks and CAS location."""
    from datetime import UTC, datetime
    from uuid import uuid4

    from ge_core.adapters.gcp_batch_runner import _parse_handle
    from ge_core.gcp_batch.handle import PhaseRecord

    held_at = datetime(2026, 10, 3, tzinfo=UTC)
    held = PhaseRecord(
        runner_preparation_held_at=held_at,
        capacity_wait_started_at=held_at,
        quota_held_at=held_at,
        candidate_index=2,
        attempt=3,
    )
    typed = GcpBatchHandle(
        job_id=uuid4(),
        project=PROJECT,
        region="us-east1",
        bucket="proj-batch",
        phase=phase,
        agent=held if phase is BatchPhase.AGENT else PhaseRecord(state=SUCCEEDED),
        grader=held if phase is BatchPhase.GRADER else None,
        trees=CAS,
        placement_started_at=held_at,
    )

    restored = _parse_handle(typed.model_dump_json(), "external_ref")

    assert restored.schema_version == HANDLE_SCHEMA_VERSION
    assert restored.model_dump() == typed.model_dump()
    assert restored.live().runner_preparation_held_at == held_at
    assert restored.trees == CAS


def test_v1_handle_upgrades_phase_attempts_and_preserves_placement_start():
    """The current schema preserves v1 rules for phase regions and suffix attempts."""
    import json
    from datetime import UTC, datetime
    from uuid import uuid4

    from ge_core.adapters.gcp_batch_runner import _parse_handle

    created_at = datetime(2026, 10, 1, tzinfo=UTC)
    raw = {
        "schema_version": 1,
        "job_id": str(uuid4()),
        "project": PROJECT,
        "region": "us-east1",
        "bucket": "proj-batch",
        "phase": "agent",
        "agent": {"job_name": "ge-x-agent-r2", "created_at": created_at.isoformat()},
        "grader": {"job_name": "ge-x-grader-r3"},
    }
    upgraded = _parse_handle(json.dumps(raw), "legacy handle.json")

    assert upgraded.schema_version == HANDLE_SCHEMA_VERSION
    assert (upgraded.agent.attempt, upgraded.agent.region) == (2, "us-east1")
    assert upgraded.grader is not None
    assert (upgraded.grader.attempt, upgraded.grader.region) == (3, "us-east1")
    assert upgraded.placement_started_at == created_at
    assert upgraded.trees is None
    assert upgraded.agent.runner_preparation_held_at is None
    assert upgraded.grader.runner_preparation_held_at is None


async def test_a_handle_naming_another_cas_is_refused_not_read_from_this_one(
    tmp_path: Path,
) -> None:
    """Codex PR 620: the handle records where its trees are; when this worker's CAS is
    a different bucket, reading the current one would look in the wrong place."""
    h = Harness(tmp_path)
    handle = await h.launch(h.spec())
    typed = _typed(handle).model_copy(
        update={"trees": CasLocation(bucket="old-cas", project=PROJECT)}
    )

    with pytest.raises(RuntimeError, match="old-cas"):
        h.runner._tree_store(  # noqa: SLF001
            await h._clients(),  # noqa: SLF001
            typed.trees,
            typed.job_id,
        )


async def test_a_legacy_handle_reads_its_trees_only_from_the_cas(
    tmp_path: Path,
) -> None:
    """#710: with no migration flag, a pre-U9 handle (no recorded trees) still reads
    from the shared CAS; nothing ever reads trees from the batch bucket."""
    h = Harness(tmp_path)
    typed = _typed(await _as_legacy(h, await h.launch(h.spec())))
    clients = await h._clients()  # noqa: SLF001

    store = h.runner._tree_store(clients, typed.trees, typed.job_id)  # noqa: SLF001

    assert store is clients.tree_cas


@pytest.mark.parametrize("phase", list(BatchPhase))
def test_capacity_marker_is_refused_by_schema_4_reader(monkeypatch, phase):
    """Workers lacking durable capacity-slot ownership must refuse marked handles."""
    from datetime import UTC, datetime
    from uuid import uuid4

    from ge_core.adapters import gcp_batch_runner
    from ge_core.gcp_batch.handle import PhaseRecord

    held_at = datetime(2026, 10, 3, tzinfo=UTC)
    acquired_at = held_at.replace(hour=1)
    held = PhaseRecord(
        runner_preparation_held_at=held_at,
        runner_preparation_slot_acquired_at=acquired_at,
        capacity_wait_started_at=held_at,
    )
    typed = GcpBatchHandle(
        job_id=uuid4(),
        project=PROJECT,
        region="us-east1",
        bucket="proj-batch",
        phase=phase,
        agent=held if phase is BatchPhase.AGENT else PhaseRecord(state=SUCCEEDED),
        grader=held if phase is BatchPhase.GRADER else None,
        trees=CAS,
        placement_started_at=held_at,
    )
    raw = typed.model_dump_json()
    assert typed.live().runner_preparation_slot_acquired_at == acquired_at
    monkeypatch.setattr(gcp_batch_runner, "HANDLE_SCHEMA_VERSION", 4)
    with pytest.raises(gcp_batch_runner.GcpBatchRefused, match="newer than.*4"):
        gcp_batch_runner._parse_handle(raw, "runner_handles row")
