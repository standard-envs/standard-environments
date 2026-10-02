import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_core.adapters.aws_batch_runner import AwsBatchRunner
from ge_core.aws_batch.handle import AwsBatchHandle, AwsPhaseRecord
from ge_core.aws_batch.models import Resources
from ge_core.ports.runner import RunStatus, RuntimeState


def region_config(name):
    from ge_core.aws_batch.models import RegionConfig

    return RegionConfig(
        region=name,
        bucket="bucket",
        agent_queue="aq",
        grader_queue="gq",
        agent_template="at",
        grader_template="gt",
        agent_definition="ad",
        grader_definition="gd",
        subnets={"az": "subnet"},
        instance_types=["m6i.xlarge"],
        runner_image="unused",
    )


def admit_ready_runner(tmp_path, settings, clients):
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.gcp_batch.objects import NamedObjectMissing

    async def missing(name):
        raise NamedObjectMissing(name)

    runner = AwsBatchRunner(
        tmp_path / "runs",
        settings=settings,
        storage=LocalFileStorage(tmp_path / "cas"),
        clients=clients,
    )
    runner.ensure_ready = AsyncMock()
    store = SimpleNamespace(
        read=missing, write=AsyncMock(), create=AsyncMock(return_value=True)
    )
    runner._control = lambda: store
    runner._named = lambda region, prefix="control": store
    runner.allocation_journal = SimpleNamespace(
        lookup=AsyncMock(return_value=None),
        create=AsyncMock(),
        settle=AsyncMock(),
    )
    return runner


def runner_and_handle(tmp_path):
    runner = object.__new__(AwsBatchRunner)
    runner.work_dir = tmp_path
    runner._handles = {}
    runner.settings = SimpleNamespace(startup_seconds=300)
    runner.regions = {
        "us-east-2": SimpleNamespace(
            pool=lambda cpus: SimpleNamespace(
                agent_cluster="agents", grader_cluster="graders"
            )
        )
    }
    typed = AwsBatchHandle(
        job_id=uuid4(),
        resources=Resources(vcpus=4, memory_mib=8192),
        agent=AwsPhaseRecord(
            region="us-east-2",
            bucket="bucket",
            instance_id="i-1",
            allocation_id=uuid4(),
            job_name="batch-1",
        ),
    )
    runner._load = AsyncMock(return_value=typed)
    runner._save = AsyncMock()
    runner.fleet = SimpleNamespace(terminate=AsyncMock())
    runner._named = lambda region: SimpleNamespace(delete=AsyncMock())
    runner._retire_instance = AsyncMock(return_value=True)
    return runner, typed


async def test_cancel_waits_for_provider_stop_then_finishes(tmp_path):
    runner, typed = runner_and_handle(tmp_path)
    state = ["running", "RUNNING"]

    async def call(service, region, method, **kwargs):
        if method == "describe_instances":
            return {"Reservations": [{"Instances": [{"State": {"Name": state[0]}}]}]}
        if method == "describe_jobs":
            return {"jobs": [{"status": state[1]}]}
        return {}

    runner.clients = SimpleNamespace(call=AsyncMock(side_effect=call))
    first = await runner.cancel(runner._handle(typed))
    assert first.status == RunStatus.RUNNING
    assert typed.cancel_requested
    state[:] = ["terminated", "FAILED"]
    final = await runner.cancel(first)
    assert final.status == RunStatus.CANCELLED
    assert await runner.runtime_state(typed.job_id) == RuntimeState.INACTIVE


async def test_unseen_allocation_is_unknown_even_without_a_batch_job(tmp_path):
    runner, typed = runner_and_handle(tmp_path)
    typed.agent.instance_id = ""
    typed.agent.job_name = None
    assert await runner.runtime_state(typed.job_id) == RuntimeState.UNKNOWN


async def test_grant_write_can_resume_after_drain_was_persisted(tmp_path):
    runner, typed = runner_and_handle(tmp_path)
    typed.agent.drained = True
    typed.agent.running_at = datetime.now(UTC) - timedelta(seconds=10)
    original_start = typed.agent.running_at
    store = SimpleNamespace(write=AsyncMock(), create=AsyncMock(return_value=True))
    runner._control = lambda: store
    runner._named = lambda region: store

    async def call(service, region, method, **kwargs):
        if method == "describe_container_instances":
            return {
                "containerInstances": [
                    {
                        "ec2InstanceId": "i-1",
                        "registeredResources": [
                            {"name": "CPU", "integerValue": 4096},
                            {"name": "MEMORY", "integerValue": 15360},
                        ],
                    }
                ]
            }
        if method == "describe_secret":
            return {"ARN": "secret-arn"}
        raise AssertionError(method)

    runner.clients = SimpleNamespace(call=AsyncMock(side_effect=call))
    await runner._grant(
        typed,
        {"container": {"containerInstanceArn": "ecs-1"}},
        datetime.now(UTC) + timedelta(seconds=60),
    )
    store.write.assert_awaited_once()
    assert typed.agent.running_at == original_start
    assert typed.agent.secret_id == "secret-arn"


async def test_batch_can_select_a_different_fresh_host_in_the_same_pool(tmp_path):
    import json

    from ge_core.gcp_batch.objects import NamedObjectMissing

    runner, typed = runner_and_handle(tmp_path)
    values = {
        "hosts/i-2/reservation.json": json.dumps(
            {"region": "us-east-2", "phase": "agent", "vcpus": 4}
        ).encode()
    }

    async def read(name):
        if name not in values:
            raise NamedObjectMissing(name)
        return values[name]

    async def create(name, value):
        if name in values:
            return False
        values[name] = value
        return True

    store = SimpleNamespace(read=read, create=create, write=AsyncMock())
    runner._control = lambda: store
    runner._named = lambda region: store

    async def call(service, region, method, **kwargs):
        if method == "describe_container_instances":
            return {
                "containerInstances": [
                    {
                        "ec2InstanceId": "i-2",
                        "registeredResources": [
                            {"name": "CPU", "integerValue": 4096},
                            {"name": "MEMORY", "integerValue": 15360},
                        ],
                    }
                ]
            }
        if method == "describe_secret":
            return {"ARN": "secret-arn"}
        if method == "update_container_instances_state":
            return {}
        raise AssertionError(method)

    runner.clients = SimpleNamespace(call=AsyncMock(side_effect=call))
    await runner._grant(
        typed,
        {"container": {"containerInstanceArn": "ecs-2"}},
        datetime.now(UTC) + timedelta(seconds=60),
    )
    assert typed.agent.instance_id == "i-2"
    assert typed.agent.reserved_instance_id == "i-1"
    assert json.loads(values["hosts/i-2/lease.json"])["job_id"] == str(typed.job_id)
    store.write.assert_awaited_once()

    other = typed.model_copy(deep=True)
    other.job_id = uuid4()
    other.agent.drained = False
    runner._fail = AsyncMock()
    store.write.reset_mock()
    await runner._grant(
        other,
        {"container": {"containerInstanceArn": "ecs-2"}},
        datetime.now(UTC) + timedelta(seconds=60),
    )
    runner._fail.assert_awaited_once_with(other, "host_already_used")
    store.write.assert_not_awaited()


async def test_refusal_with_no_allocation_is_proven_inactive(tmp_path):
    runner, typed = runner_and_handle(tmp_path)
    typed.agent.instance_id = ""
    typed.agent.job_name = None
    typed.agent.allocation_status = "refused"
    assert await runner.runtime_state(typed.job_id) == RuntimeState.INACTIVE


async def test_unknown_submission_does_not_become_inactive_with_terminated_host(
    tmp_path,
):
    runner, typed = runner_and_handle(tmp_path)
    typed.agent.job_name = None
    typed.agent.submission_intended = True
    assert await runner.runtime_state(typed.job_id) == RuntimeState.UNKNOWN


async def test_aged_intent_with_no_discoverable_job_becomes_inactive(tmp_path):
    """PR 248 round 7, thread PRRT_kwDOT8sw5c6gtEOG: a worker dying between
    recording intent and `submit_job` reaching AWS must not leave
    runtime_state UNKNOWN forever once discovery finds nothing past the
    startup budget."""
    runner, typed = runner_and_handle(tmp_path)
    typed.agent.job_name = None
    typed.agent.submission_intended = True
    typed.agent.submission_name = "ge-job-agent"
    typed.agent.created_at = datetime.now(UTC) - timedelta(seconds=3600)
    runner.regions["us-east-2"].pool = lambda cpus: SimpleNamespace(
        agent_queue="agents"
    )

    async def call(service, region, method, **kwargs):
        if method == "list_jobs":
            return {"jobSummaryList": []}
        raise AssertionError(method)

    runner.clients = SimpleNamespace(call=AsyncMock(side_effect=call))
    assert await runner.runtime_state(typed.job_id) == RuntimeState.INACTIVE


async def test_staging_retry_refreshes_a_rotated_secret_instead_of_reading_it(
    tmp_path,
):
    """PR 248 round 7, thread PRRT_kwDOT8sw5c6gtEN8: a retry after a partial
    staging failure must push fresh credential material, not describe
    whatever the earlier attempt already wrote."""
    from botocore.exceptions import ClientError

    from ge_core.gcp_batch.manifest import BatchPhase, SecretPayload

    runner = object.__new__(AwsBatchRunner)
    calls = []

    async def call(service, region, method, **kwargs):
        calls.append((method, kwargs))
        if method == "create_secret":
            raise ClientError(
                {"Error": {"Code": "ResourceExistsException", "Message": "exists"}},
                "CreateSecret",
            )
        if method == "put_secret_value":
            return {"ARN": "secret-arn"}
        raise AssertionError(method)

    runner.clients = SimpleNamespace(call=AsyncMock(side_effect=call))
    payload = SecretPayload(litellm_key="fresh-rotated-key")
    arn = await runner._secret(uuid4(), BatchPhase.AGENT, "us-east-2", payload)
    assert arn == "secret-arn"
    assert [method for method, _ in calls] == ["create_secret", "put_secret_value"]
    assert calls[1][1]["SecretString"] == payload.model_dump_json()


async def test_cancel_discovers_all_pages_of_interrupted_submissions(tmp_path):
    runner, typed = runner_and_handle(tmp_path)
    typed.agent.job_name = None
    typed.agent.submission_intended = True
    typed.agent.submission_name = "ge-job-agent"
    runner.regions["us-east-2"].pool = lambda cpus: SimpleNamespace(
        agent_queue="agents"
    )
    stopped = []

    async def call(service, region, method, **kwargs):
        if method == "list_jobs":
            if kwargs.get("nextToken"):
                return {
                    "jobSummaryList": [
                        {"jobId": "batch-2", "createdAt": 2, "jobName": "ge-job-agent"}
                    ]
                }
            return {
                "nextToken": "page2",
                "jobSummaryList": [
                    {"jobId": "batch-1", "createdAt": 1, "jobName": "ge-job-agent"}
                ],
            }
        if method == "terminate_job":
            stopped.append(kwargs["jobId"])
            return {}
        if method == "describe_instances":
            return {
                "Reservations": [{"Instances": [{"State": {"Name": "terminated"}}]}]
            }
        if method == "describe_jobs":
            return {"jobs": [{"status": "FAILED"}]}
        return {}

    runner.clients = SimpleNamespace(call=AsyncMock(side_effect=call))
    final = await runner.cancel(runner._handle(typed))
    assert set(stopped) == {"batch-1", "batch-2"}
    assert final.status == RunStatus.CANCELLED


async def test_uncertain_grader_acquisition_stays_in_runtime_proof(tmp_path):
    """229a #2: an unknown grader allocation at the deadline must stay
    nonterminal -- the fleet request may still land -- not fail the job
    and risk a replacement double-spending the same capacity."""
    from ge_core.gcp_batch.manifest import BatchPhase

    runner, typed = runner_and_handle(tmp_path)
    runner.regions["us-east-2"].bucket = "bucket"
    runner._allocation = AsyncMock(return_value={"status": "unknown"})
    runner._fail = AsyncMock()
    await runner._advance(typed)
    assert typed.phase == BatchPhase.GRADER
    assert typed.grader is not None and typed.grader.allocation_status == "unknown"
    runner._fail.assert_not_awaited()
    assert typed.terminal_status is None
    assert (
        typed.error
        == "AWS grader acquisition outcome is unknown; reconciliation required"
    )

    async def call(service, region, method, **kwargs):
        if method == "describe_instances":
            return {
                "Reservations": [{"Instances": [{"State": {"Name": "terminated"}}]}]
            }
        if method == "describe_jobs":
            return {"jobs": [{"status": "SUCCEEDED"}]}
        raise AssertionError(method)

    runner.clients = SimpleNamespace(call=AsyncMock(side_effect=call))
    runner.allocation_journal = SimpleNamespace(
        lookup=AsyncMock(return_value=SimpleNamespace(state="unknown"))
    )
    assert await runner.runtime_state(typed.job_id) == RuntimeState.UNKNOWN


async def test_failed_agent_collection_preserves_its_harbor_result(tmp_path):
    import json

    runner, typed = runner_and_handle(tmp_path)
    typed.terminal_status = RunStatus.FAILED
    typed.agent.harbor_status = RunStatus.FAILED.value
    typed.agent.output_digest = "sha256:" + "a" * 64

    async def materialise(handle):
        output = runner._handle(handle).output_dir
        output.mkdir(parents=True)
        (output / "result.json").write_text(json.dumps({"failure": "agent failed"}))

    runner._materialise = AsyncMock(side_effect=materialise)
    assert await runner.collect(runner._handle(typed)) == {"failure": "agent failed"}
    assert "/agent/" in str(runner._handle(typed).output_dir)


async def test_missing_failed_result_uses_worker_missing_artifact_contract(tmp_path):
    import pytest

    runner, typed = runner_and_handle(tmp_path)
    typed.terminal_status = RunStatus.FAILED
    with pytest.raises(FileNotFoundError):
        await runner.collect(runner._handle(typed))


def _aged_out(service, region, method, **kwargs):
    """What AWS returns once a terminated host or finished Batch job has aged out."""
    if method == "describe_instances":
        from botocore.exceptions import ClientError

        raise ClientError(
            {"Error": {"Code": "InvalidInstanceID.NotFound", "Message": "gone"}},
            "DescribeInstances",
        )
    if method == "describe_jobs":
        return {"jobs": []}
    raise AssertionError(method)


async def test_durable_termination_is_inactive_after_aws_records_expire(tmp_path):
    """Codex PR 248: a terminated, terminal phase must not stay UNKNOWN forever."""
    runner, typed = runner_and_handle(tmp_path)
    typed.agent.terminated = True
    typed.agent.state = "SUCCEEDED"
    typed.terminal_status = RunStatus.SUCCEEDED
    runner.clients = SimpleNamespace(call=AsyncMock(side_effect=_aged_out))
    assert await runner.runtime_state(typed.job_id) == RuntimeState.INACTIVE


async def test_expired_records_without_durable_termination_stay_unknown(tmp_path):
    runner, typed = runner_and_handle(tmp_path)
    typed.agent.state = "RUNNING"
    runner.clients = SimpleNamespace(call=AsyncMock(side_effect=_aged_out))
    assert await runner.runtime_state(typed.job_id) == RuntimeState.UNKNOWN


async def test_released_allocations_without_a_handle_prove_inactivity(tmp_path):
    """Codex PR 248: a worker that died between admit and submit left an intent
    the reconciler releases; that job must then be INACTIVE, not UNKNOWN forever."""
    from ge_core.aws_batch.models import AllocationIntent

    runner, typed = runner_and_handle(tmp_path)
    runner._load = AsyncMock(return_value=None)
    intent = AllocationIntent(
        group_id=typed.job_id,
        phase="agent",
        region="us-east-2",
        slot_ids=[typed.job_id],
        resources=typed.resources,
        instance_types=[],
        subnets={},
        deadline=datetime.now(UTC) - timedelta(hours=1),
        settled_at=datetime.now(UTC) - timedelta(hours=1),
        state="acquired",
        instance_ids=["i-0793d514"],
    )

    async def lookup(job_id, phase):
        return intent if phase == "agent" else None

    runner._allocation_journal = SimpleNamespace(lookup=lookup)
    assert await runner.runtime_state(typed.job_id) == RuntimeState.UNKNOWN
    intent.state = "released"
    assert await runner.runtime_state(typed.job_id) == RuntimeState.INACTIVE


async def test_stop_persists_retirement_so_aged_out_records_prove_inactive(tmp_path):
    """229a #1: `_stop` discarded `_retire_instance`'s result, so a worker
    that stops after AWS ages the records out never recorded a durable
    terminal state and `runtime_state` returned UNKNOWN forever."""
    from botocore.exceptions import ClientError

    from ge_core.adapters.aws_batch_runner import _TERMINAL

    runner, typed = runner_and_handle(tmp_path)
    typed.agent.job_name = None
    saved = {}

    async def save(handle):
        saved["typed"] = handle.model_copy(deep=True)

    runner._save = save
    await runner._stop(typed, "user cancellation")
    assert typed.agent.terminated is True
    assert typed.agent.state in _TERMINAL
    assert saved["typed"].agent.terminated is True

    async def aged_out(service, region, method, **kwargs):
        if method == "describe_instances":
            raise ClientError(
                {"Error": {"Code": "InvalidInstanceID.NotFound", "Message": "gone"}},
                "DescribeInstances",
            )
        raise AssertionError(method)

    runner._load = AsyncMock(return_value=saved["typed"])
    runner.clients = SimpleNamespace(call=AsyncMock(side_effect=aged_out))
    assert await runner.runtime_state(typed.job_id) == RuntimeState.INACTIVE


async def test_fleet_grant_is_recorded_before_the_batch_job_reaches_running(tmp_path):
    """229a #4: `granted_at` was only set once ECS reported RUNNING, so
    sandbox_stage() showed acquiring_capacity through the whole
    PENDING/RUNNABLE/STARTING window even though the fleet already granted
    a host."""
    from ge_core.adapters.aws_batch_runner import AwsBatchRunner
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.aws_batch.models import AwsBatchSettings, RegionConfig
    from ge_core.ports.runner import JobSpec

    region = RegionConfig(
        region="us-east-2",
        bucket="bucket",
        agent_queue="aq",
        grader_queue="gq",
        agent_template="at",
        grader_template="gt",
        agent_definition="ad",
        grader_definition="gd",
        subnets={"az": "subnet"},
        instance_types=["m6i.xlarge"],
        runner_image="unused",
    )
    settings = AwsBatchSettings(regions=[region])
    runner = AwsBatchRunner(
        tmp_path / "runs",
        settings=settings,
        storage=LocalFileStorage(tmp_path / "cas"),
        clients=SimpleNamespace(call=AsyncMock(), settings=settings),
    )
    runner.ensure_ready = AsyncMock()
    runner._load = AsyncMock(return_value=None)
    runner._allocation = AsyncMock(
        return_value={
            "status": "acquired",
            "region": "us-east-2",
            "instance_id": "i-fresh",
            "allocation_id": str(uuid4()),
        }
    )
    control = SimpleNamespace(create=AsyncMock(), write=AsyncMock())
    runner._control = lambda: control
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"tasks": [], "agents": [{"name": "nop"}]},
        environment_kwargs={
            "resources": {"vcpus": 4, "memory_mib": 8192},
            "images": {},
        },
    )
    with __import__("pytest").raises(ValueError, match="no task bundles"):
        await runner.submit(spec)
    handle = runner._handles[spec.job_id]
    assert handle.agent.job_name is None
    assert handle.agent.granted_at is not None
    assert handle.agent.granted_at == handle.agent.created_at


async def test_startup_deadline_starts_after_staging_not_at_acquisition(tmp_path):
    """229a #5: a large first-run bundle can spend most of the 5-minute
    startup budget inside `copy_bundle`; the deadline must start when
    staging finishes, not when the fleet handed out the instance."""
    runner, typed = runner_and_handle(tmp_path)
    typed.agent.created_at = datetime.now(UTC) - timedelta(seconds=301)
    typed.agent.staged_at = datetime.now(UTC)
    typed.staged = True
    typed.agent.job_name = None
    runner._submit_phase = AsyncMock()
    runner._fail = AsyncMock(side_effect=AssertionError("must not fail"))
    await runner.status(runner._handle(typed))
    runner._submit_phase.assert_awaited_once()


async def test_capacity_ties_prefer_the_configured_home_region(tmp_path, monkeypatch):
    """229a #6: `CapacityAcquirer`'s tie-break defaulted to a hard-coded
    'us-east-2' regardless of the estate's real home region."""
    from ge_core.aws_batch.models import AwsBatchSettings, RegionalCapacity

    settings = AwsBatchSettings(
        home_region="us-west-2",
        regions=[region_config("us-east-2"), region_config("us-west-2")],
    )

    async def call(service, region, method, **kwargs):
        if method == "create_fleet":
            return {"Instances": [{"InstanceIds": [f"i-{region}"]}], "Errors": []}
        raise AssertionError(method)

    clients = SimpleNamespace(call=AsyncMock(side_effect=call), settings=settings)
    runner = admit_ready_runner(tmp_path, settings, clients)

    async def regional_capacity_stub(_clients, region, _resources):
        return RegionalCapacity(
            region=region,
            instance_types=["m6i.xlarge"],
            subnets={"az": "subnet"},
            available_instances=5,
        )

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.regional_capacity", regional_capacity_stub
    )
    job_id = uuid4()
    allocated = await runner.admit(
        uuid4(), {job_id: Resources(vcpus=4, memory_mib=8192)}
    )
    assert allocated[job_id]["region"] == "us-west-2"


async def test_regional_capacity_inspections_are_bounded_by_api_concurrency(
    tmp_path, monkeypatch
):
    """229a #8: each resource-shape group fanned out one `regional_capacity`
    call per region with no bound; many concurrent groups could fire an
    unbounded number of AWS calls at once."""
    from ge_core.aws_batch.models import AwsBatchSettings

    settings = AwsBatchSettings(
        home_region="us-east-1",
        regions=[region_config(f"us-east-{i}") for i in (1, 2, 3)],
        api_concurrency=2,
    )
    clients = SimpleNamespace(call=AsyncMock(), settings=settings)
    runner = admit_ready_runner(tmp_path, settings, clients)

    inflight = 0
    peak = 0
    lock = asyncio.Lock()

    async def fake_regional_capacity(_clients, _region, _resources):
        nonlocal inflight, peak
        async with lock:
            inflight += 1
            peak = max(peak, inflight)
        await asyncio.sleep(0.01)
        async with lock:
            inflight -= 1
        return None

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.regional_capacity", fake_regional_capacity
    )
    # Distinct vcpus per job force distinct resource groups, each with its
    # own concurrent acquire() call fanning out over every region.
    jobs = {uuid4(): Resources(vcpus=v, memory_mib=8192) for v in (4, 8, 16, 32, 64)}
    await runner.admit(uuid4(), jobs)
    assert peak <= settings.api_concurrency


async def test_delete_secrets_does_not_recount_an_already_gone_secret(tmp_path):
    """229c: an already-deleted secret from a prior sweep was reported as a
    fresh deletion every tick, since `deleted.append` ran unconditionally
    even when `delete_secret` raised ResourceNotFoundException."""
    from botocore.exceptions import ClientError

    runner, typed = runner_and_handle(tmp_path)

    async def call(service, region, method, **kwargs):
        assert method == "delete_secret"
        if kwargs["SecretId"].endswith("/agent"):
            raise ClientError(
                {"Error": {"Code": "ResourceNotFoundException", "Message": "gone"}},
                "DeleteSecret",
            )
        return {}

    runner.clients = SimpleNamespace(call=AsyncMock(side_effect=call))
    deleted = await runner._delete_secrets(typed)
    assert deleted == [f"ge/awsbatch/{typed.job_id}/grader"]


async def test_direct_submission_cannot_overwrite_the_task_image_with_the_sidecar():
    import pytest

    from ge_core.gcp_batch.egress import sidecar_local_name
    from ge_core.ports.runner import JobSpec

    runner = object.__new__(AwsBatchRunner)
    runner.ensure_ready = AsyncMock(
        side_effect=AssertionError("must refuse before cloud access")
    )
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={},
        environment_kwargs={
            "images": {
                sidecar_local_name(): (
                    "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/"
                    "task@sha256:" + "a" * 64
                )
            },
        },
    )
    with pytest.raises(ValueError, match="reserved platform image"):
        await runner.submit(spec)
    runner.ensure_ready.assert_not_awaited()


@pytest.mark.parametrize("protocol", [1, 2, 3])
async def test_legacy_shared_manifest_advances_without_protocol_rewrite(
    tmp_path, protocol
):
    import json

    from ge_core.gcp_batch.manifest import BatchPhase, CasLocation, PhaseManifest

    runner, typed = runner_and_handle(tmp_path)
    runner.regions[typed.agent.region].bucket = "bucket"
    typed.agent.output_digest = "sha256:" + "a" * 64
    runner._allocation = AsyncMock(return_value={"status": "acquired"})
    manifest = PhaseManifest(
        job_id=typed.job_id,
        phase=BatchPhase.GRADER,
        harbor_job_config={},
        task_cas=CasLocation(bucket="bucket", project="p"),
    )
    assert manifest.source_build_protocol == 3
    legacy = manifest.model_dump(mode="json")
    legacy["source_build_protocol"] = protocol
    store = SimpleNamespace(
        read=AsyncMock(return_value=json.dumps(legacy).encode()), write=AsyncMock()
    )
    runner._named = lambda _: store
    await runner._advance(typed)
    emitted = json.loads(store.write.call_args.args[1])
    assert emitted["source_build_protocol"] == protocol
    assert emitted["source_output_digest"] == typed.agent.output_digest
    assert typed.staged


async def test_aws_materialise_replaces_whatever_the_phase_tree_held(tmp_path):
    """445: same rule as the GCP lane. The bucket is the record, so a tree left by
    an older worker build (it mirrored previews here) is replaced, never kept.
    Replaces the two stash tests and the `live_relay` pull test."""
    import json

    runner, typed = runner_and_handle(tmp_path)
    typed.terminal_status = RunStatus.FAILED
    typed.agent.output_digest = "sha256:" + "a" * 64
    target = runner.job_dir(typed.job_id) / "agent"
    out = target / "jobs" / str(typed.job_id)
    leftover = out / "task__trial" / ".ge-live" / "relay-cursor.json"
    leftover.parent.mkdir(parents=True)
    leftover.write_text('{"sequence": 2}')

    from ge_core.adapters.local_storage import LocalFileStorage

    shipped_tree = tmp_path / "vm" / "agent"
    (shipped_tree / "jobs" / str(typed.job_id)).mkdir(parents=True)
    (shipped_tree / "jobs" / str(typed.job_id) / "result.json").write_text(
        json.dumps({"failure": "agent failed"})
    )
    bucket = LocalFileStorage(tmp_path / "bucket")
    typed.agent.output_digest = (await bucket.put_dir_layered(shipped_tree)).digest
    runner._cas = lambda region, prefix: bucket
    await runner._materialise(typed)

    assert typed.materialised
    assert (out / "result.json").is_file()
    assert not leftover.exists()


async def test_a_phase_submission_ships_the_workers_code_under_inputs(tmp_path):
    """The VM installs the launching worker's wheels from `inputs/`, which
    the phase role already reads, so a code change needs no new image."""
    import hashlib

    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.aws_batch.models import AwsBatchSettings, RegistrySettings
    from ge_core.runner_bootstrap import CODE_STORE_ENV, CODE_WHEELS_ENV
    from ge_core.runner_code import CodeWheel, RunnerCode

    wheel = tmp_path / "ge_core-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"PK\x03\x04 a built ge-core wheel")
    digest = "sha256:" + hashlib.sha256(wheel.read_bytes()).hexdigest()
    settings = AwsBatchSettings(
        regions=[region_config("us-east-2")],
        registry=RegistrySettings(audience="aud", puller_service_account="puller"),
    )
    submitted = []

    async def call(service, region, operation, **kwargs):
        submitted.append((operation, kwargs))
        return {"jobId": "batch-1"}

    runner = AwsBatchRunner(
        tmp_path / "runs",
        settings=settings,
        storage=LocalFileStorage(tmp_path / "cas"),
        clients=SimpleNamespace(call=call, settings=settings),
        code=RunnerCode(lambda: (CodeWheel(wheel.name, digest, wheel),)),
    )
    runner.registry_credentials = None
    inputs = LocalFileStorage(tmp_path / "inputs")
    stores = []

    def cas(region, prefix):
        stores.append((region, prefix))
        return inputs

    runner._cas = cas
    runner._save = AsyncMock()
    typed = AwsBatchHandle(
        job_id=uuid4(),
        resources=Resources(vcpus=4, memory_mib=8192),
        agent=AwsPhaseRecord(
            region="us-east-2",
            bucket="bucket",
            instance_id="i-1",
            allocation_id=uuid4(),
        ),
    )

    await runner._submit_phase(typed, datetime.now(UTC))

    [(operation, kwargs)] = submitted
    assert operation == "submit_job"
    environment = kwargs["containerOverrides"]["environment"]
    assert {e["name"]: e["value"] for e in environment} == {
        CODE_STORE_ENV: "s3://bucket/inputs",
        CODE_WHEELS_ENV: f"{wheel.name}={digest}",
    }
    assert stores == [("us-east-2", "inputs")]
    assert await inputs.get_bytes(digest) == wheel.read_bytes()


async def test_a_worker_that_cannot_build_its_code_fails_the_aws_phase(tmp_path):
    from ge_core.runner_code import CodeBundleUnavailable

    runner, typed = runner_and_handle(tmp_path)
    typed.agent.staged_at = datetime.now(UTC)
    typed.staged = True
    typed.agent.job_name = None
    runner._submit_phase = AsyncMock(
        side_effect=CodeBundleUnavailable("this worker is not running from a checkout")
    )
    runner._fail = AsyncMock(return_value="failed")

    assert await runner.status(runner._handle(typed)) == "failed"
    runner._fail.assert_awaited_once_with(
        typed,
        "runner_code_unavailable",
        error="this worker is not running from a checkout",
    )


@pytest.mark.parametrize("phase", ["agent", "grader"])
async def test_prepared_runner_updates_the_definition_and_reuses_it_after_restart(
    phase,
) -> None:
    """AWS launches the selected digest while preserving roles and isolation."""
    from ge_core.gcp_batch.manifest import BatchPhase

    runner = AwsBatchRunner.__new__(AwsBatchRunner)
    config = region_config("us-east-2").model_copy(
        update={"runner_image": "registry.test/ge/runner@sha256:" + "a" * 64}
    )
    runner._original_images = {
        config.region: "registry.test/ge/runner@sha256:" + "b" * 64
    }
    original = config.agent_definition if phase == "agent" else config.grader_definition
    definition = {
        "jobDefinitionName": "ge-awsbatch-us-east-2-" + phase,
        "type": "container",
        "containerProperties": {
            "image": runner._original_images[config.region],
            "jobRoleArn": "phase-role",
            "executionRoleArn": "registry-execution-role",
            "privileged": True,
            "volumes": [
                {"name": "docker", "host": {"sourcePath": "/var/run/docker.sock"}}
            ],
        },
        "timeout": {"attemptDurationSeconds": 3600},
        "platformCapabilities": ["EC2"],
    }
    registered: list[dict] = []

    async def call(service, region, method, **kwargs):
        """Keep registered revisions as Batch does, across worker restarts."""
        assert service == "batch" and region == config.region
        if method == "describe_job_definitions":
            return {
                "jobDefinitions": [definition]
                if kwargs.get("jobDefinitions") == [original]
                else registered
            }
        assert method == "register_job_definition"
        value = {**kwargs, "jobDefinitionArn": "prepared-arn"}
        registered.append(value)
        return value

    runner.clients = SimpleNamespace(call=call)
    assert await runner._phase_definition(config, BatchPhase(phase)) == "prepared-arn"
    assert registered[0]["containerProperties"] == {
        **definition["containerProperties"],
        "image": config.runner_image,
    }
    assert registered[0]["timeout"] == definition["timeout"]
    restarted = AwsBatchRunner.__new__(AwsBatchRunner)
    restarted._original_images = runner._original_images
    restarted.clients = runner.clients
    assert (
        await restarted._phase_definition(config, BatchPhase(phase)) == "prepared-arn"
    )
    assert len(registered) == 1
    registered.clear()
    assert await runner._phase_definition(config, BatchPhase(phase)) == "prepared-arn"
    assert len(registered) == 1


async def test_definition_lookup_failure_does_not_record_submission_intent(tmp_path):
    """A failed registration retries before any durable SubmitJob ambiguity exists."""
    runner, typed = runner_and_handle(tmp_path)
    typed.agent.job_name = None
    runner.regions = {"us-east-2": region_config("us-east-2")}
    runner.settings = SimpleNamespace(
        registry=SimpleNamespace(
            repository="registry.test/ge",
            audience="aud",
            puller_service_account="puller",
        ),
        max_run_seconds=3600,
    )
    runner.registry_credentials = None
    runner._code = SimpleNamespace(env=AsyncMock(return_value={}))
    runner._cas = lambda *_: None
    runner._phase_definition = AsyncMock(
        side_effect=[RuntimeError("throttled"), "definition-arn"]
    )
    runner.clients = SimpleNamespace(call=AsyncMock(return_value={"jobId": "new-job"}))
    with pytest.raises(RuntimeError, match="throttled"):
        await runner._submit_phase(typed, datetime.now(UTC))
    assert not typed.agent.submission_intended
    runner.clients.call.assert_not_awaited()
    await runner._submit_phase(typed, datetime.now(UTC))
    assert typed.agent.job_name == "new-job"
    assert runner.clients.call.await_args.kwargs["jobDefinition"] == "definition-arn"


async def test_aws_phase_boundary_waits_before_grader_allocation(tmp_path):
    """Preparing another phase cannot allocate its host while the image is pending."""
    from ge_core.runner_images import (
        RunnerPreparationPending,
        runner_launch_preparation,
    )

    runner, typed = runner_and_handle(tmp_path)
    runner._allocation = AsyncMock()

    async def pending():
        """The shared preparation workflow has not returned a publication yet."""
        raise RunnerPreparationPending()

    with runner_launch_preparation(pending), pytest.raises(RunnerPreparationPending):
        await runner._advance(typed)
    runner._allocation.assert_not_awaited()


@pytest.mark.parametrize("phase", ["agent", "grader"])
async def test_submit_phase_uses_the_image_adopted_during_preparation(tmp_path, phase):
    """A staged phase uses the freshly adopted digest in its definition and command."""
    from ge_core.gcp_batch.manifest import BatchPhase
    from ge_core.runner_images import runner_launch_preparation

    runner, typed = runner_and_handle(tmp_path)
    original_image = "registry.test/ge/runner@sha256:" + "a" * 64
    adopted_image = "registry.test/ge/runner@sha256:" + "b" * 64
    config = region_config("us-east-2").model_copy(
        update={"runner_image": original_image}
    )
    runner.regions = {config.region: config}
    runner._original_images = {config.region: original_image}
    runner.settings = SimpleNamespace(
        home_region=config.region,
        registry=SimpleNamespace(
            repository="registry.test/ge",
            audience="aud",
            puller_service_account="puller",
        ),
        max_run_seconds=3600,
    )
    runner.registry_credentials = None
    runner._code = SimpleNamespace(env=AsyncMock(return_value={}))
    runner._cas = lambda *_: None
    typed.agent.job_name = None
    typed.agent.staged_at = datetime.now(UTC)
    typed.staged = True
    typed.phase = BatchPhase(phase)
    if phase == "grader":
        typed.grader = typed.agent.model_copy(deep=True)
    original_definition = (
        config.agent_definition if phase == "agent" else config.grader_definition
    )
    registered = []
    submitted = []

    async def call(service, region, operation, **kwargs):
        """Record definition registration and the exact submitted phase arguments."""
        assert service == "batch" and region == config.region
        if operation == "describe_job_definitions":
            return {
                "jobDefinitions": [
                    {
                        "jobDefinitionName": "phase",
                        "type": "container",
                        "containerProperties": {"image": original_image},
                    }
                ]
                if kwargs.get("jobDefinitions") == [original_definition]
                else []
            }
        if operation == "register_job_definition":
            registered.append(kwargs)
            return {"jobDefinitionArn": "prepared-definition"}
        assert operation == "submit_job"
        submitted.append(kwargs)
        return {"jobId": "prepared-job"}

    runner.clients = SimpleNamespace(call=call)

    async def prepare():
        """The preparation callback adopts its verified immutable publication."""
        runner.adopt_runner_image(adopted_image)

    with runner_launch_preparation(prepare):
        await runner._submit_phase(typed, datetime.now(UTC))
    command = submitted[0]["containerOverrides"]["command"]
    assert command[command.index("--runner-image") + 1] == adopted_image
    assert submitted[0]["jobDefinition"] == "prepared-definition"
    assert registered[0]["containerProperties"]["image"] == adopted_image


async def test_agent_completion_is_durable_before_grader_preparation(tmp_path):
    """Completed agent proof survives image waits and provider record expiry."""
    from ge_core.gcp_batch.manifest import BatchPhase, PhaseDone
    from ge_core.runner_images import (
        RunnerPreparationPending,
        runner_launch_preparation,
    )

    runner, typed = runner_and_handle(tmp_path)
    typed.staged = True
    typed.agent.running_at = datetime.now(UTC)
    done = PhaseDone(
        job_id=typed.job_id,
        phase=BatchPhase.AGENT,
        output_digest="sha256:" + "a" * 64,
        status=RunStatus.SUCCEEDED,
        harbor_exit_code=0,
        started_at=datetime.now(UTC),
        finished_at=datetime.now(UTC),
    )
    runner._named = lambda *_: SimpleNamespace(
        read=AsyncMock(return_value=done.model_dump_json().encode())
    )
    runner.clients = SimpleNamespace(
        call=AsyncMock(return_value={"jobs": [{"status": "SUCCEEDED"}]})
    )
    saved = []

    async def save(value):
        """Capture the provider handle as an independent durable snapshot."""
        saved.append(AwsBatchHandle.model_validate_json(value.model_dump_json()))

    async def pending():
        """The grader cannot launch until its publication is ready."""
        raise RunnerPreparationPending()

    runner._save = save
    runner._allocation = AsyncMock()
    with runner_launch_preparation(pending):
        waiting = await runner.status(runner._handle(typed))
    assert waiting.status is RunStatus.RUNNING
    assert (
        AwsBatchHandle.model_validate_json(waiting.external_ref).phase
        is BatchPhase.GRADER
    )
    assert saved[-1].grader is not None and not saved[-1].grader.instance_id
    runner._allocation.assert_not_awaited()
    assert saved[-1].agent.harbor_status == "succeeded"
    assert saved[-1].agent.output_digest == done.output_digest
    assert saved[-1].agent.terminated
    runner._load = AsyncMock(return_value=saved[-1])
    runner.clients.call = AsyncMock(
        side_effect=AssertionError("expired AWS record queried")
    )
    with runner_launch_preparation(pending):
        waiting = await runner.status(runner._handle(saved[-1]))
    assert waiting.status is RunStatus.RUNNING
    runner.clients.call.assert_not_awaited()


async def test_unallocated_grader_intent_does_not_block_shutdown_proof(tmp_path):
    """A preparation-only grader record has no outstanding fleet acquisition."""
    from ge_core.runner_images import (
        RunnerPreparationPending,
        runner_launch_preparation,
    )

    runner, typed = runner_and_handle(tmp_path)
    typed.agent.terminated = True
    typed.agent.state = "SUCCEEDED"
    typed.agent.harbor_status = RunStatus.SUCCEEDED.value

    async def pending():
        """No grader capacity request has been made."""
        raise RunnerPreparationPending()

    with runner_launch_preparation(pending):
        await runner.status(runner._handle(typed))
    runner.allocation_journal = SimpleNamespace(
        lookup=AsyncMock(side_effect=AssertionError("no grader acquisition exists"))
    )
    runner.clients = SimpleNamespace(call=AsyncMock(side_effect=_aged_out))
    assert await runner.runtime_state(typed.job_id) is RuntimeState.INACTIVE


@pytest.mark.parametrize("phase", ["agent", "grader"])
async def test_preparation_pauses_staged_phase_startup_clock(
    tmp_path, monkeypatch, phase
):
    """Persisted preparation waits preserve each phase's remaining startup budget."""
    from ge_core.adapters import aws_batch_runner
    from ge_core.gcp_batch.manifest import BatchPhase
    from ge_core.runner_images import (
        RunnerPreparationPending,
        runner_launch_preparation,
    )

    now = datetime.now(UTC)
    clock = [now]

    class Clock(datetime):
        """Expose the same controllable wall clock across persisted handle reloads."""

        @classmethod
        def now(cls, tz=None):
            """Return the test's current timestamp."""
            return clock[0]

    monkeypatch.setattr(aws_batch_runner, "datetime", Clock)
    runner, typed = runner_and_handle(tmp_path)
    config = region_config("us-east-2")
    runner.regions = {config.region: config}
    runner.settings = SimpleNamespace(
        startup_seconds=300,
        max_run_seconds=3600,
        registry=SimpleNamespace(
            repository="registry.test/ge",
            audience="aud",
            puller_service_account="puller",
        ),
    )
    runner.registry_credentials = None
    runner._code = SimpleNamespace(env=AsyncMock(return_value={}))
    runner._cas = lambda *_: None
    runner._phase_definition = AsyncMock(return_value="definition")
    runner._fail = AsyncMock(
        side_effect=AssertionError("preparation exhausted startup")
    )
    runner.clients = SimpleNamespace(
        call=AsyncMock(return_value={"jobId": "batch-ready"})
    )
    typed.staged = True
    typed.agent.job_name = None
    typed.agent.staged_at = now - timedelta(seconds=10)
    typed.phase = BatchPhase(phase)
    if phase == "grader":
        typed.grader = typed.agent.model_copy(deep=True)
    loaded = [typed]
    saved = []

    async def save(value):
        """Reload subsequent polls from the serialized provider state."""
        loaded[0] = AwsBatchHandle.model_validate_json(value.model_dump_json())
        saved.append(loaded[0])

    runner._load = AsyncMock(side_effect=lambda _: loaded[0])
    runner._save = save
    ready = [False]
    preparations = []

    async def prepare():
        """Remain pending until the build becomes available."""
        preparations.append(clock[0])
        if not ready[0]:
            raise RunnerPreparationPending()

    with runner_launch_preparation(prepare):
        waiting = await runner.status(runner._handle(typed))
        assert waiting.status is RunStatus.RUNNING
        held = AwsBatchHandle.model_validate_json(waiting.external_ref).live()
        assert held.runner_preparation_held_at == now
        assert held.startup_pause_seconds == 0
        assert saved[-1].live().runner_preparation_held_at == now
        clock[0] += timedelta(seconds=360)
        waiting = await runner.status(waiting)
        assert waiting.status is RunStatus.RUNNING
        assert loaded[0].live().runner_preparation_held_at == now
        assert loaded[0].live().startup_pause_seconds == 0
        runner.clients.call.assert_not_awaited()
        clock[0] += timedelta(seconds=120)
        ready[0] = True
        launched = await runner.status(waiting)

    record = AwsBatchHandle.model_validate_json(launched.external_ref).live()
    assert record.staged_at == now - timedelta(seconds=10)
    assert record.runner_preparation_held_at is None
    assert record.startup_pause_seconds == 480
    command = runner.clients.call.await_args.kwargs["containerOverrides"]["command"]
    deadline = datetime.fromisoformat(command[command.index("--start-deadline") + 1])
    assert deadline == clock[0] + timedelta(seconds=290)
    assert len(preparations) == 3
    runner._named = lambda *_: SimpleNamespace(
        read=AsyncMock(
            return_value=(
                '{"aws_job_id":"batch-ready","started_at":"'
                + clock[0].isoformat()
                + '"}'
            ).encode()
        )
    )
    runner.clients.call = AsyncMock(return_value={"jobs": [{"status": "RUNNING"}]})
    with runner_launch_preparation(prepare):
        running = await runner.status(launched)
    assert len(preparations) == 3
    assert (
        AwsBatchHandle.model_validate_json(running.external_ref)
        .live()
        .startup_pause_seconds
        == 480
    )


async def test_preparation_does_not_revive_an_expired_startup_budget(tmp_path):
    """The first preparation wait cannot begin after startup has already expired."""
    from ge_core.runner_images import runner_launch_preparation

    runner, typed = runner_and_handle(tmp_path)
    typed.staged = True
    typed.agent.job_name = None
    typed.agent.staged_at = datetime.now(UTC) - timedelta(seconds=301)
    prepare = AsyncMock()
    runner._fail = AsyncMock(return_value="expired")
    with runner_launch_preparation(prepare):
        assert await runner.status(runner._handle(typed)) == "expired"
    runner._fail.assert_awaited_once_with(typed, "startup_timeout")
    prepare.assert_not_awaited()


async def test_submission_recovery_uses_preparation_adjusted_startup_deadline(tmp_path):
    """An undiscovered submission retains the startup budget credited at preparation."""
    runner, typed = runner_and_handle(tmp_path)
    typed.agent.job_name = None
    typed.agent.submission_intended = True
    typed.agent.submission_name = "ge-job-agent"
    typed.agent.staged_at = datetime.now(UTC) - timedelta(seconds=480)
    typed.agent.startup_pause_seconds = 480
    runner._discover_submissions = AsyncMock()
    runner.clients = SimpleNamespace(call=AsyncMock(return_value={"Reservations": []}))
    assert await runner.runtime_state(typed.job_id) is RuntimeState.UNKNOWN
    runner.clients.call.assert_not_awaited()
    typed.agent.staged_at -= timedelta(seconds=301)
    assert await runner.runtime_state(typed.job_id) is RuntimeState.INACTIVE
    runner.clients.call.assert_not_awaited()


async def test_publication_trust_configuration_refuses_aws_readiness(
    tmp_path, monkeypatch
):
    """Missing trust configuration refuses readiness with an explicit operator error."""
    from ge_core.adapters import aws_batch_runner
    from ge_core.runner_publications import RunnerPublicationConfigurationError

    runner, _ = runner_and_handle(tmp_path)
    runner.settings.registry = SimpleNamespace()
    runner._token_source = AsyncMock()
    runner._adopt_publications = AsyncMock(
        side_effect=RunnerPublicationConfigurationError("public key is missing")
    )
    monkeypatch.setattr(aws_batch_runner, "worker_runner_contract_digest", lambda: None)
    assert await runner._probe_contract_reasons() == [
        "runner_publication_configuration: public key is missing"
    ]


async def test_unknown_grader_allocation_waits_for_reconciled_release(tmp_path):
    """An uncertain fleet request fails only after its journal proves release."""
    from ge_core.gcp_batch.manifest import BatchPhase

    runner, typed = runner_and_handle(tmp_path)
    runner.regions["us-east-2"].bucket = "bucket"
    expired = datetime.now(UTC) - timedelta(seconds=601)
    typed.phase = BatchPhase.GRADER
    typed.grader = AwsPhaseRecord(
        region="us-east-2",
        bucket="bucket",
        instance_id="",
        allocation_id=uuid4(),
        allocation_status="unknown",
        allocation_requested=True,
        created_at=expired,
    )
    typed.staged = False
    runner._allocation = AsyncMock(
        side_effect=[
            {"status": "unknown", "created_at": expired.isoformat()},
            {"status": "refused", "created_at": expired.isoformat()},
        ]
    )
    runner._fail = AsyncMock()
    await runner.status(runner._handle(typed))
    assert typed.terminal_status is None
    assert typed.grader.allocation_status == "unknown"
    runner._fail.assert_not_awaited()
    await runner.status(runner._handle(typed))
    runner._fail.assert_awaited_once_with(typed, "grader_capacity_unavailable")
