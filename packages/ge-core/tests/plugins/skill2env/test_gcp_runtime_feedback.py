"""Mocked GCP launch, credential, and admission barriers for hosted conversion."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from test_runtime import harness as harness

from ge_core.gcp_batch.registry import ImageResolveError
from ge_core.plugins.skill2env.gcp_runner import (
    ConversionHandle,
    Skill2EnvGcpRunner,
    object_name,
)
from ge_core.ports.runner import RunStatus


@pytest.fixture
def admitted(harness):
    """Bind a mock admission hook while preserving the real journal and Batch fakes."""
    runner, *channels = harness
    bound = Skill2EnvGcpRunner(
        runner.settings, runner._clients, code=runner._code, admit_phase=AsyncMock()
    )
    return bound, *channels


async def _generation_done(context):
    """Finish the generation VM and persist its phase-bound completion receipt."""
    runner, batch, _, named, request, spec = context
    handle = await runner.submit(spec)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    batch.set_state(state.batch_name, "SUCCEEDED")
    await named.write(
        object_name(request.job_id, "generation", "done.json"),
        json.dumps({"job_id": str(request.job_id), "phase": "generation"}).encode(),
    )
    return handle, state


@pytest.mark.parametrize(
    "topic", [None, "projects/general-envs-poc-20260824/topics/ge-batch-events"]
)
async def test_a_phase_job_names_the_events_topic_gcpbatch_jobs_use(admitted, topic):
    """Skill2Env jobs report state changes like the lane's own (the consumer maps
    `ge-s2e-<hex>-<phase>`); with no topic set, a job asks for no notification."""
    runner, batch, _, _, _, spec = admitted
    runner.settings.gcpbatch.events_topic = topic
    await runner.submit(spec)
    assert batch.requests[0].notification_topic == topic


@pytest.mark.parametrize("external_ip", [False, True])
async def test_a_phase_job_takes_a_public_address_when_the_estate_says_so(
    admitted, external_ip
):
    """Skill2Env VMs follow the same `GE_GCPBATCH__EXTERNAL_IP` switch as the lane's."""
    runner, batch, _, _, _, spec = admitted
    runner.settings.gcpbatch.external_ip = external_ip
    await runner.submit(spec)
    assert batch.requests[0].external_ip is external_ip


@pytest.mark.parametrize("qualified", [False, True])
async def test_phase_network_names_are_normalized_without_rewriting_paths(
    admitted, qualified
):
    """Bare Terraform names become Batch paths while existing paths remain intact."""
    runner, batch, _, _, _, spec = admitted
    region = runner.settings.gcpbatch.region
    network = "projects/shared/global/networks/private"
    subnet = f"projects/shared/regions/{region}/subnetworks/private"
    if qualified:
        runner.settings.gcpbatch.network = network
        runner.settings.gcpbatch.subnetwork = subnet
    await runner.submit(spec)
    assert batch.requests[0].network == (
        network if qualified else "global/networks/ge-batch-vpc"
    )
    assert batch.requests[0].subnetwork == (
        subnet if qualified else f"regions/{region}/subnetworks/ge-batch-subnet"
    )


async def test_sidecar_tag_is_resolved_to_the_inspected_pin(admitted):
    """The phase receives an inspected immutable sidecar rather than its mutable tag."""
    runner, batch, _, _, _, spec = admitted
    tag = "registry.example.com/ge/egress:stable"
    runner.settings.gcpbatch.egress_sidecar_image = tag
    images = (await runner._clients()).images
    resolved = "registry.example.com/ge/egress@sha256:" + "d" * 64
    images.digest_for = AsyncMock(return_value=resolved)
    await runner.submit(spec)
    assert images.digest_for.await_args_list
    assert all(call.args == (tag,) for call in images.digest_for.await_args_list)
    policy = json.loads(batch.requests[0].plain_env["GE_SKILL2ENV_POLICY"])
    assert policy["egress_sidecar_image"] == resolved
    assert policy["registry_host"] == runner.settings.gcpbatch.registry_host


@pytest.mark.parametrize(
    "resolved", ["registry.example.com/ge/egress:stable", "bad@sha256:abc"]
)
async def test_unresolved_sidecar_refuses_before_any_durable_write(admitted, resolved):
    """Mutable and malformed inspector results cannot permit a launch."""
    runner, batch, secrets, named, _, spec = admitted
    runner.settings.gcpbatch.egress_sidecar_image = (
        "registry.example.com/ge/egress:stable"
    )
    images = (await runner._clients()).images
    images.digest_for = AsyncMock(return_value=resolved)
    with pytest.raises(ValueError, match="sidecar.*digest"):
        await runner.submit(spec)
    assert not batch.requests
    assert not secrets.payloads
    assert [name async for name in named.names("", limit=10)] == []


async def test_a_sidecar_tag_lookup_outage_refuses_before_any_durable_write(admitted):
    """A registry outage on the sidecar's tag refuses readiness with that error; no
    digest an earlier lookup returned stands in for it, so nothing is written."""
    runner, batch, secrets, named, _, spec = admitted
    runner.settings.gcpbatch.egress_sidecar_image = (
        "registry.example.com/ge/egress:stable"
    )
    images = (await runner._clients()).images
    images.digest_for = AsyncMock(side_effect=ImageResolveError("registry down"))
    with pytest.raises(ImageResolveError, match="registry down"):
        await runner.submit(spec)
    assert not batch.requests
    assert not secrets.payloads
    assert [name async for name in named.names("", limit=10)] == []


@pytest.mark.parametrize(
    "reconciled,secret_present", [(False, True), (True, True), (False, False)]
)
async def test_generation_receipt_waits_for_both_durable_auth_barriers(
    admitted, reconciled, secret_present
):
    """Neither reconciliation alone nor deletion alone permits the validation phase."""
    runner, batch, secrets, _, _, _ = admitted
    handle, state = await _generation_done(admitted)
    state.auth_reconciled = reconciled
    if not secret_present:
        state.secret_version = None
    await runner._save(state)
    restarted = Skill2EnvGcpRunner(
        runner.settings,
        runner._clients,
        code=runner._code,
        admit_phase=runner._admit_phase,
    )
    delete = secrets.delete_secret
    if reconciled:
        secrets.delete_secret = AsyncMock(
            side_effect=RuntimeError("secret delete failed")
        )
        with pytest.raises(RuntimeError, match="secret delete failed"):
            await restarted.status(handle)
        current = await restarted.read_handle(handle.job_id)
    else:
        current = await restarted.status(handle)
    durable = await restarted.read_handle(handle.job_id)
    assert (
        ConversionHandle.model_validate_json(current.external_ref).phase == "generation"
    )
    assert (
        ConversionHandle.model_validate_json(durable.external_ref).phase == "generation"
    )
    assert current.status is RunStatus.RUNNING
    assert len(batch.requests) == 1
    assert state.secret_id in secrets.payloads
    if reconciled:
        secrets.delete_secret = delete
        current = await restarted.status(handle)
        assert (
            ConversionHandle.model_validate_json(current.external_ref).phase
            == "validation"
        )
        assert len(batch.requests) == 2 and not secrets.payloads


async def test_missing_creator_with_receipt_and_lost_version_keeps_owner_barrier(
    admitted,
):
    """A retained receipt proves a creator ran even when its version journal is lost."""
    runner, batch, secrets, _, request, _ = admitted
    handle, state = await _generation_done(admitted)
    state.secret_version = None
    await runner._save(state)
    batch.jobs.pop(state.batch_name)
    assert await runner.read_auth_rotation(request.job_id) is None
    await runner.release_auth_rotation(request.job_id)
    current = await runner.status(handle)
    saved = ConversionHandle.model_validate_json(current.external_ref)
    assert saved.phase == "generation" and not saved.auth_reconciled
    assert current.status is RunStatus.RUNNING and len(batch.requests) == 1
    assert state.secret_id in secrets.payloads and not secrets.deleted


async def test_secret_delete_retry_survives_restart_before_validation(admitted):
    """A failed login deletion retains the barrier until status retries cleanup."""
    runner, batch, secrets, _, request, _ = admitted
    handle, state = await _generation_done(admitted)
    delete = secrets.delete_secret
    secrets.delete_secret = AsyncMock(side_effect=RuntimeError("secret delete failed"))
    with pytest.raises(RuntimeError, match="secret delete failed"):
        await runner.release_auth_rotation(request.job_id)
    restarted = Skill2EnvGcpRunner(
        runner.settings,
        runner._clients,
        code=runner._code,
        admit_phase=runner._admit_phase,
    )
    with pytest.raises(RuntimeError, match="secret delete failed"):
        await restarted.status(handle)
    waiting = await restarted.read_handle(handle.job_id)
    saved = ConversionHandle.model_validate_json(waiting.external_ref)
    assert saved.phase == "generation"
    assert saved.auth_reconciled and saved.secret_version == state.secret_version
    assert len(batch.requests) == 1
    secrets.delete_secret = delete
    current = await restarted.status(handle)
    assert (
        ConversionHandle.model_validate_json(current.external_ref).phase == "validation"
    )
    assert len(batch.requests) == 2
    assert not secrets.payloads
    assert batch.requests[1].secret_env == {}
    await restarted.status(handle)
    assert len(batch.requests) == 2


@pytest.mark.parametrize("view_state", ["RUNNING", "QUEUED", "SCHEDULED"])
async def test_recent_known_inactive_vm_is_cancelled_before_retention(
    admitted, view_state
):
    """Recent live orphan VMs stop immediately while their secrets await shutdown."""
    runner, batch, secrets, _, request, spec = admitted
    handle = await runner.submit(spec)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    batch.set_state(state.batch_name, view_state)
    batch.jobs[state.batch_name] = replace(
        batch.jobs[state.batch_name], create_time=datetime.now(UTC)
    )
    batch.async_cancel = True
    report = await runner.reconcile([], [request.job_id])
    assert batch.cancelled == [state.batch_name]
    assert not report.deleted_jobs
    assert state.secret_id in secrets.payloads
    assert not report.deleted_secrets


async def test_recent_terminal_evidence_still_obeys_retention(admitted):
    """Only stopped Batch evidence can be retained for the configured interval."""
    runner, batch, _, _, request, spec = admitted
    handle = await runner.submit(spec)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    batch.set_state(state.batch_name, "SUCCEEDED", at=datetime.now(UTC))
    state.auth_reconciled = True
    await runner._save(state)
    batch.jobs[state.batch_name] = replace(
        batch.jobs[state.batch_name], create_time=datetime.now(UTC)
    )
    await runner.reconcile([], [request.job_id])
    assert not batch.deleted
    assert not batch.cancelled
    expired = datetime.now(UTC) - timedelta(days=30)
    batch.jobs[state.batch_name] = replace(
        batch.jobs[state.batch_name],
        create_time=expired,
        events=(replace(batch.jobs[state.batch_name].events[-1], time=expired),),
    )
    await runner.reconcile([], [request.job_id])
    assert batch.deleted == [state.batch_name]


@pytest.mark.parametrize("entry", ["submit", "ensure_ready", "recovery"])
async def test_unbound_shared_admission_blocks_before_any_external_write(
    admitted, entry
):
    """Configured rollout flags cannot bypass the missing shared admission authority."""
    runner, batch, secrets, named, _, spec = admitted
    unbound = Skill2EnvGcpRunner(runner.settings, runner._clients, code=runner._code)
    if entry == "recovery":
        handle = await runner.submit(spec)
        state = ConversionHandle.model_validate_json(handle.external_ref)
        batch.jobs.pop(state.batch_name)
        operation = unbound.status(handle)
    elif entry == "submit":
        operation = unbound.submit(spec)
    else:
        operation = unbound.ensure_ready()
    channels = await runner._clients()
    create = AsyncMock(wraps=batch.create_job)
    write = AsyncMock(wraps=named.write)
    ensure = AsyncMock(wraps=secrets.ensure_secret)
    code = AsyncMock(wraps=runner._code.env)
    batch.create_job, named.write, secrets.ensure_secret, runner._code.env = (
        create,
        write,
        ensure,
        code,
    )
    with pytest.raises(ValueError, match="shared.*admission"):
        await operation
    create.assert_not_awaited()
    write.assert_not_awaited()
    ensure.assert_not_awaited()
    code.assert_not_awaited()
    assert channels.batch is batch


async def test_each_phase_awaits_admission_before_batch_creation(admitted):
    """Generation and validation both await the bound hook with their exact request."""
    runner, batch, _, _, request, _ = admitted
    phases = []

    async def admit(phase_request):
        """Observe each admission before its matching Batch request exists."""
        assert len(batch.requests) == len(phases)
        phases.append(phase_request)

    runner._admit_phase = admit
    handle, _ = await _generation_done(admitted)
    await runner.release_auth_rotation(request.job_id)
    await runner.status(handle)
    assert phases == batch.requests
    assert [phase.labels["ge-phase"] for phase in phases] == [
        "generation",
        "validation",
    ]


async def test_each_phase_vm_is_launched_for_the_owner(admitted):
    """#1796: generation and validation VMs both carry the frozen request's owner."""
    runner, batch, _, _, request, _ = admitted
    handle, _ = await _generation_done(admitted)
    await runner.release_auth_rotation(request.job_id)
    await runner.status(handle)
    assert [phase.user_id for phase in batch.requests] == ["alice", "alice"]


async def test_denied_admission_never_creates_a_phase_vm(admitted):
    """A failed shared admission decision leaves a recoverable journal without a VM."""
    runner, batch, _, _, request, spec = admitted
    runner._admit_phase = AsyncMock(side_effect=RuntimeError("capacity unavailable"))
    with pytest.raises(RuntimeError, match="capacity unavailable"):
        await runner.submit(spec)
    assert not batch.requests
    assert await runner.read_handle(request.job_id) is not None
