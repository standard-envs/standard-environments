"""Eligibility excludes unusable subnet/type combinations before instant Fleet."""

from types import SimpleNamespace
from unittest.mock import Mock

from ge_core.aws_batch.client import regional_capacity
from ge_core.aws_batch.models import Resources


async def test_quota_zero_refuses_without_ec2_inventory():
    ec2 = Mock()
    quotas = Mock()
    quotas.get_service_quota.return_value = {"Quota": {"Value": 0}}
    config = SimpleNamespace(region="region", disk_gib=100, pool=lambda _: object())
    clients = SimpleNamespace(
        settings=SimpleNamespace(regions=[config]),
        get=lambda service, region: ec2 if service == "ec2" else quotas,
    )
    result = await regional_capacity(
        clients, "region", Resources(vcpus=4, memory_mib=8192)
    )
    assert result.available_instances == 0
    ec2.describe_instance_types.assert_not_called()


async def test_offerings_free_addresses_and_full_instance_vcpus_limit_demand():
    ec2, quotas = Mock(), Mock()
    quotas.get_service_quota.return_value = {"Quota": {"Value": 40}}
    ec2.describe_instance_types.return_value = {
        "InstanceTypes": [
            {
                "InstanceType": "m6i.xlarge",
                "VCpuInfo": {"DefaultVCpus": 4},
                "MemoryInfo": {"SizeInMiB": 16384},
                "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]},
            }
        ]
    }
    ec2.describe_availability_zones.return_value = {
        "AvailabilityZones": [
            {"ZoneName": z, "State": "available"} for z in ("a", "b", "c")
        ]
    }
    ec2.describe_subnets.return_value = {
        "Subnets": [
            {
                "SubnetId": "s-a",
                "AvailabilityZone": "a",
                "State": "available",
                "AvailableIpAddressCount": 2,
            },
            {
                "SubnetId": "s-b",
                "AvailabilityZone": "b",
                "State": "available",
                "AvailableIpAddressCount": 0,
            },
            {
                "SubnetId": "s-c",
                "AvailabilityZone": "c",
                "State": "available",
                "AvailableIpAddressCount": 100,
            },
        ]
    }
    pages = {
        "describe_instance_type_offerings": [
            {
                "InstanceTypeOfferings": [
                    {"InstanceType": "m6i.xlarge", "Location": z} for z in ("a", "b")
                ]
            }
        ],
        "describe_instances": [
            {
                "Reservations": [
                    {
                        "Instances": [
                            {"InstanceType": "m6i.xlarge"},
                            {"InstanceType": "m6i.xlarge", "InstanceLifecycle": "spot"},
                        ]
                    }
                ]
            }
        ],
    }
    ec2.get_paginator.side_effect = lambda method: SimpleNamespace(
        paginate=lambda **kw: pages[method]
    )
    config = SimpleNamespace(
        region="region",
        disk_gib=100,
        pool=lambda _: object(),
        instance_types=["m6i.xlarge"],
        subnets={z: "s-" + z for z in ("a", "b", "c")},
    )
    clients = SimpleNamespace(
        settings=SimpleNamespace(regions=[config]),
        get=lambda service, region: ec2 if service == "ec2" else quotas,
    )
    result = await regional_capacity(
        clients, "region", Resources(vcpus=4, memory_mib=8192)
    )
    assert result.available_instances == 2
    assert result.offerings == {"m6i.xlarge": ["s-a"]}
    assert result.subnets == {"a": "s-a"}
    quotas.get_service_quota.return_value = {"Quota": {"Value": 7}}
    result = await regional_capacity(
        clients, "region", Resources(vcpus=4, memory_mib=8192)
    )
    assert result.available_instances == 0
