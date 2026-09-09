"""Model-level contract for classifying a failed regional inspection."""

from ge_core.aws_batch.models import RegionalCapacity


def test_regional_capacity_defaults_to_no_inspection_error():
    capacity = RegionalCapacity(
        region="us-east-2", instance_types=[], subnets={}, available_instances=0
    )
    assert capacity.error is None


def test_regional_capacity_carries_the_aws_code_for_a_failed_inspection():
    """PR 248 review round six: a failed regional inspection (quota or EC2
    discovery error) must be distinguishable from a confirmed empty region,
    carrying the AWS error code rather than collapsing to zero capacity."""
    capacity = RegionalCapacity(
        region="us-east-2",
        instance_types=[],
        subnets={},
        available_instances=0,
        error="ThrottlingException",
    )
    assert capacity.error == "ThrottlingException"
