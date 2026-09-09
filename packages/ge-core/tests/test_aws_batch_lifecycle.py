from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from ge_core.adapters.aws_batch_runner import AwsBatchRunner
from ge_core.aws_batch.handle import AwsBatchHandle, AwsPhaseRecord
from ge_core.aws_batch.models import Resources
from ge_core.ports.runner import RunStatus, RuntimeState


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
    from ge_core.gcp_batch.manifest import BatchPhase

    runner, typed = runner_and_handle(tmp_path)
    runner.regions["us-east-2"].bucket = "bucket"
    runner._allocation = AsyncMock(return_value={"status": "unknown"})
    runner._fail = AsyncMock()
    await runner._advance(typed)
    assert typed.phase == BatchPhase.GRADER
    assert typed.grader is not None and typed.grader.allocation_status == "unknown"
    runner._fail.assert_awaited_once_with(typed, "grader_capacity_unavailable")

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
