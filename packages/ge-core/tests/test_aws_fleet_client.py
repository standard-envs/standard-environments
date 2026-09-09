"""EC2 forgets terminated hosts after about an hour; terminate must not name them."""

from types import SimpleNamespace

from botocore.exceptions import ClientError

from ge_core.aws_batch.client import AwsFleetClient


def not_found(operation, instance_id):
    return ClientError(
        {
            "Error": {
                "Code": "InvalidInstanceID.NotFound",
                "Message": f"The instance ID '{instance_id}' does not exist",
            }
        },
        operation,
    )


def fleet_with(states, *, terminate_missing=()):
    """Responses shaped as boto3 EC2 returns them: Reservations[].Instances[].State."""
    calls = []

    async def call(service, region, method, **kwargs):
        calls.append((method, kwargs))
        ids = kwargs["InstanceIds"]
        if method == "describe_instances":
            missing = [i for i in ids if i not in states]
            if missing:
                raise not_found("DescribeInstances", missing[0])
            return {
                "Reservations": [
                    {
                        "Instances": [
                            {"InstanceId": i, "State": {"Name": states[i]}} for i in ids
                        ]
                    }
                ]
            }
        if method == "terminate_instances":
            gone = [i for i in ids if i in terminate_missing]
            if gone:
                raise not_found("TerminateInstances", gone[0])
            return {"TerminatingInstances": [{"InstanceId": i} for i in ids]}
        raise AssertionError(method)

    clients = SimpleNamespace(call=call, settings=SimpleNamespace(regions=[]))
    return AwsFleetClient(clients), calls


async def test_terminate_skips_hosts_ec2_has_forgotten_or_already_terminated():
    """Live rerun (PR 248): terminating an aged-out id was UnauthorizedOperation under
    the tag-conditioned allow, and it aborted every reconcile sweep."""
    fleet, calls = fleet_with({"i-live": "running", "i-done": "terminated"})
    await fleet.terminate("us-east-2", ["i-live", "i-gone", "i-done"])
    terminated = [k["InstanceIds"] for m, k in calls if m == "terminate_instances"]
    assert terminated == [["i-live"]]


async def test_terminate_tolerates_a_host_vanishing_after_the_describe():
    fleet, calls = fleet_with({"i-racing": "running"}, terminate_missing=("i-racing",))
    await fleet.terminate("us-east-2", ["i-racing"])
    assert [m for m, _ in calls] == ["describe_instances", "terminate_instances"]


async def test_terminate_has_nothing_to_do_without_live_hosts():
    fleet, calls = fleet_with({})
    await fleet.terminate("us-east-2", ["i-gone"])
    assert [m for m, _ in calls] == ["describe_instances"]
