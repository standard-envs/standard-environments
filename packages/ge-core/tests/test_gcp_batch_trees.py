"""U9: a GCP Batch job's phase trees live in the shared CAS bucket; a job begun
before that keeps its trees in the batch bucket until the legacy copy is recorded."""

from __future__ import annotations

from pathlib import Path

import pytest

from ge_core.gcp_batch.handle import GcpBatchHandle, tree_location
from ge_core.gcp_batch.manifest import (
    BatchPhase,
    CasLocation,
    PhaseManifest,
    manifest_object,
)
from ge_core.gcp_batch.testing import PROJECT, Harness, batch_settings
from ge_core.ports.runner import RunHandle, RunStatus

CAS = CasLocation(bucket="proj-cas", project=PROJECT)
SUCCEEDED = "SUCCEEDED"


def _typed(handle: RunHandle) -> GcpBatchHandle:
    """The runner's typed handle inside a port `RunHandle`."""
    assert handle.external_ref is not None
    return GcpBatchHandle.model_validate_json(handle.external_ref)


def test_the_recorded_location_wins_then_the_legacy_bucket_until_migrated() -> None:
    """`tree_location` is the one rule the runner and the job-log reader share."""
    legacy = CasLocation(bucket="proj-batch", project=PROJECT)
    assert tree_location("proj-batch", PROJECT, CAS, cas=CAS, migrated=False) == CAS
    assert tree_location("proj-batch", PROJECT, None, cas=CAS, migrated=False) == legacy
    assert tree_location("proj-batch", PROJECT, None, cas=CAS, migrated=True) == CAS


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


async def test_a_legacy_job_keeps_its_trees_in_the_batch_bucket(tmp_path: Path) -> None:
    """An in-flight pre-U9 job stays wholly in the batch bucket across the deploy."""
    h = Harness(tmp_path)
    handle = await _as_legacy(h, await h.launch(h.spec()))

    handle = await _run_to_terminal(h, handle)

    typed = _typed(handle)
    assert handle.status is RunStatus.SUCCEEDED
    assert (await h.runner.phase_tree(handle) / "result.json").is_file()
    assert await h.cas.exists(typed.agent.output_digest or "")


async def test_once_migrated_a_legacy_job_reads_its_trees_from_the_cas(
    tmp_path: Path,
) -> None:
    """After the copy and the flag, a pre-U9 job's trees are read from the CAS."""
    h = Harness(tmp_path, settings=batch_settings(legacy_trees_migrated=True))
    handle = await _as_legacy(h, await h.launch(h.spec()))
    # The VM wrote to the batch bucket; the operator's copy put them in the CAS.
    h.cas = h.tree_cas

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
        await h.runner._tree_store(clients, typed, "sha256:" + "0" * 64)  # noqa: SLF001


async def test_a_regrade_of_a_legacy_source_reads_it_from_the_batch_bucket(
    tmp_path: Path,
) -> None:
    """A new regrade job records the CAS, but its source agent tree may be pre-U9 and
    exist only in the batch bucket; the worker reads it from there."""
    from uuid import uuid4

    from ge_core.gcp_batch.manifest import TASK_PATH_SCHEME

    h = Harness(tmp_path)
    source_job_id = uuid4()
    legacy = await h.ship_done(source_job_id, BatchPhase.AGENT)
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
                        "path": (
                            f"{TASK_PATH_SCHEME}{legacy.output_digest}:{source_job_id}"
                        ),
                    }
                ],
            }
        }
    )
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)

    handle = await h.runner.status(handle)

    typed = _typed(handle)
    assert typed.trees == CAS
    assert not await h.tree_cas.exists(legacy.output_digest)
    output = await h.runner.phase_tree(handle)
    agent = output.tree.root / str(spec.job_id) / BatchPhase.AGENT.value / "jobs"
    assert (agent / str(source_job_id) / "result.json").is_file()


@pytest.mark.parametrize("version", [2, 3, 4, 5])
def test_historical_handles_upgrade_without_rewriting_phase_or_tree_data(
    version,
) -> None:
    """Older schemas retain phase records, trees and existing preparation holds."""
    from uuid import uuid4

    from ge_core.gcp_batch.handle import HANDLE_SCHEMA_VERSION, PhaseRecord

    assert HANDLE_SCHEMA_VERSION == 6
    historical = GcpBatchHandle(
        job_id=uuid4(),
        project=PROJECT,
        region="us-east1",
        bucket="proj-batch",
        agent=PhaseRecord(job_name="ge-x-agent-r9", attempt=2, region="us-west4"),
        trees=CAS if version >= 3 else None,
    ).model_dump(mode="json")
    historical["schema_version"] = version
    historical.pop("graded_in_place")
    if version < 5:
        historical["agent"].pop("runner_preparation_slot_acquired_at")
    if version < 4:
        historical["agent"].pop("runner_preparation_held_at")
    else:
        historical["agent"]["runner_preparation_held_at"] = "2026-10-03T00:00:00Z"

    upgraded = GcpBatchHandle.model_validate(historical)

    expected = dict(historical, schema_version=6, graded_in_place=False)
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

    assert restored.schema_version == 6
    assert restored.model_dump() == typed.model_dump()
    assert restored.live().runner_preparation_held_at == held_at
    assert restored.trees == CAS


def test_v1_handle_upgrades_phase_attempts_and_preserves_placement_start():
    """Schema 5 preserves the v1 derivation of phase regions and suffix attempts."""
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

    assert upgraded.schema_version == 6
    assert (upgraded.agent.attempt, upgraded.agent.region) == (2, "us-east1")
    assert upgraded.grader is not None
    assert (upgraded.grader.attempt, upgraded.grader.region) == (3, "us-east1")
    assert upgraded.placement_started_at == created_at
    assert upgraded.trees is None
    assert upgraded.agent.runner_preparation_held_at is None
    assert upgraded.grader.runner_preparation_held_at is None


async def test_a_legacy_source_mid_copy_is_read_from_the_batch_bucket(
    tmp_path: Path,
) -> None:
    """Codex PR 620: mid-copy the CAS can hold a legacy tree's root before its leaves,
    so the complete batch-bucket copy wins whenever it holds the digest."""
    from uuid import uuid4

    from ge_core.gcp_batch.manifest import TASK_PATH_SCHEME

    h = Harness(tmp_path)
    source_job_id = uuid4()
    legacy = await h.ship_done(source_job_id, BatchPhase.AGENT)
    assert legacy.output_digest is not None
    await h.tree_cas.put_bytes(await h.cas.get_bytes(legacy.output_digest))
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
                        "path": (
                            f"{TASK_PATH_SCHEME}{legacy.output_digest}:{source_job_id}"
                        ),
                    }
                ],
            }
        }
    )
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)

    handle = await h.runner.status(handle)

    typed = _typed(handle)
    assert typed.trees == CAS
    output = await h.runner.phase_tree(handle)
    agent = output.tree.root / str(spec.job_id) / BatchPhase.AGENT.value / "jobs"
    assert (agent / str(source_job_id) / "result.json").is_file()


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
        await h.runner._tree_store(await h._clients(), typed, "sha256:" + "a" * 64)


async def test_a_migrated_estate_reads_legacy_trees_only_from_the_cas(
    tmp_path: Path,
) -> None:
    """Once the copy is recorded complete the CAS is the one source, even though the
    batch bucket keeps every original after the `cp -n` copy."""
    h = Harness(tmp_path, settings=batch_settings(legacy_trees_migrated=True))
    typed = _typed(await _as_legacy(h, await h.launch(h.spec())))
    digest = (await h.cas.put_bytes(b"legacy tree")).digest
    await h.tree_cas.put_bytes(b"legacy tree")
    clients = await h._clients()  # noqa: SLF001

    store = await h.runner._tree_store(clients, typed, digest)  # noqa: SLF001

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
