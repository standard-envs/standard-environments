"""U9: a GCP Batch job's phase trees live in the shared CAS bucket; a job begun
before that keeps its trees in the batch bucket until the legacy copy is recorded."""

from __future__ import annotations

from pathlib import Path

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
    assert handle.external_ref is not None
    return GcpBatchHandle.model_validate_json(handle.external_ref)


def test_the_recorded_location_wins_then_the_legacy_bucket_until_migrated() -> None:
    legacy = CasLocation(bucket="proj-batch", project=PROJECT)
    assert tree_location("proj-batch", PROJECT, CAS, cas=CAS, migrated=False) == CAS
    assert tree_location("proj-batch", PROJECT, None, cas=CAS, migrated=False) == legacy
    assert tree_location("proj-batch", PROJECT, None, cas=CAS, migrated=True) == CAS


async def test_a_new_job_records_its_trees_in_the_cas_and_tells_both_vms(
    tmp_path: Path,
) -> None:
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
    spec_id = _typed(handle).job_id
    h.batch.set_state(h.job_name(spec_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    h.batch.set_state(h.job_name(spec_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec_id, BatchPhase.GRADER)
    return await h.runner.status(handle)


async def test_a_new_job_materialises_its_trees_from_the_cas(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    handle = await _run_to_terminal(h, await h.launch(h.spec()))

    typed = _typed(handle)
    assert handle.status is RunStatus.SUCCEEDED and typed.materialised
    assert await h.tree_cas.exists(typed.agent.output_digest or "")
    assert not await h.cas.exists(typed.agent.output_digest or "")


async def _as_legacy(h: Harness, handle: RunHandle) -> RunHandle:
    """What a job submitted before U9 looks like: no recorded trees, no tree_cas."""
    typed = _typed(handle).model_copy(update={"trees": None})
    h.runner._write_handle(typed)  # noqa: SLF001
    for phase in BatchPhase:
        name = manifest_object(typed.job_id, phase)
        manifest = PhaseManifest.model_validate_json(await h.named.read(name))
        await h.named.write(
            name,
            manifest.model_copy(update={"tree_cas": None}).model_dump_json().encode(),
        )
    return handle.model_copy(update={"external_ref": typed.model_dump_json()})


async def test_a_legacy_job_keeps_its_trees_in_the_batch_bucket(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    handle = await _as_legacy(h, await h.launch(h.spec()))

    handle = await _run_to_terminal(h, handle)

    typed = _typed(handle)
    assert handle.status is RunStatus.SUCCEEDED and typed.materialised
    assert await h.cas.exists(typed.agent.output_digest or "")


async def test_once_migrated_a_legacy_job_reads_its_trees_from_the_cas(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path, settings=batch_settings(legacy_trees_migrated=True))
    handle = await _as_legacy(h, await h.launch(h.spec()))
    # The VM wrote to the batch bucket; the operator's copy put them in the CAS.
    h.cas = h.tree_cas

    handle = await _run_to_terminal(h, handle)

    assert handle.status is RunStatus.SUCCEEDED and _typed(handle).materialised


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
