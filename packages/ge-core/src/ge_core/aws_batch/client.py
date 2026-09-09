"""AWS SDK boundary for synchronous fleet allocation and regional eligibility."""

from __future__ import annotations

import asyncio
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from ge_core.aws_batch.models import (
    AllocationIntent,
    AwsBatchSettings,
    FleetResult,
    RegionalCapacity,
    Resources,
)

STANDARD_QUOTA = "L-1216C47A"
SDK_CONFIG = Config(
    connect_timeout=3, read_timeout=20, retries={"total_max_attempts": 1}
)


class AwsClients:
    def __init__(self, settings: AwsBatchSettings, *, session: Any = None) -> None:
        self.settings = settings
        self._session = session
        self._clients: dict[tuple[str, str], Any] = {}
        self._semaphore = asyncio.Semaphore(settings.api_concurrency)

    @property
    def session(self) -> Any:
        # Lazy: the API builds this runner too and holds no worker profile.
        if self._session is None:
            self._session = boto3.Session(profile_name=self.settings.profile)
        return self._session

    def get(self, service: str, region: str) -> Any:
        key = (service, region)
        if key not in self._clients:
            self._clients[key] = self.session.client(
                service, region_name=region, config=SDK_CONFIG
            )
        return self._clients[key]

    async def call(self, service: str, region: str, method: str, **kwargs: Any) -> Any:
        async with self._semaphore:
            return await asyncio.to_thread(
                getattr(self.get(service, region), method), **kwargs
            )

    async def close(self) -> None:
        for client in self._clients.values():
            await asyncio.to_thread(client.close)

    async def check_account(self) -> None:
        identity = await self.call(
            "sts", self.settings.home_region, "get_caller_identity"
        )
        if identity["Account"] != self.settings.account_id:
            raise ValueError("AWS credentials belong to a different account")


class AwsFleetClient:
    def __init__(self, clients: AwsClients) -> None:
        self.clients = clients
        self.regions = {r.region: r for r in clients.settings.regions}

    async def acquire(self, intent: AllocationIntent) -> FleetResult:
        region = self.regions[intent.region]
        pool = region.pool(intent.resources.vcpus)
        if pool is None:
            return FleetResult(errors=["host_class_not_provisioned"])
        template = (
            pool.agent_template if intent.phase == "agent" else pool.grader_template
        )
        tags = [
            {"Key": "ge:managed", "Value": "awsbatch"},
            {"Key": "ge:allocation", "Value": str(intent.id)},
            {"Key": "ge:group", "Value": str(intent.group_id)},
            {"Key": "ge:phase", "Value": intent.phase},
        ]
        response = await self.clients.call(
            "ec2",
            intent.region,
            "create_fleet",
            Type="instant",
            ClientToken=str(intent.id),
            LaunchTemplateConfigs=[
                {
                    "LaunchTemplateSpecification": {
                        "LaunchTemplateId": template,
                        "Version": "$Default",
                    },
                    "Overrides": [
                        {
                            "InstanceType": kind,
                            "SubnetId": subnet,
                            "WeightedCapacity": 1,
                        }
                        for kind in intent.instance_types
                        for subnet in intent.offerings.get(
                            kind, list(intent.subnets.values())
                        )
                    ],
                }
            ],
            TargetCapacitySpecification={
                "TotalTargetCapacity": len(intent.slot_ids),
                "DefaultTargetCapacityType": "on-demand",
            },
            OnDemandOptions={"AllocationStrategy": "lowest-price"},
            TagSpecifications=[
                {"ResourceType": "instance", "Tags": tags},
                {"ResourceType": "fleet", "Tags": tags},
            ],
        )
        return FleetResult(
            instance_ids=[
                i
                for group in response.get("Instances", [])
                for i in group["InstanceIds"]
            ],
            errors=[e.get("ErrorCode", "unknown") for e in response.get("Errors", [])],
        )

    async def terminate(self, region: str, instance_ids: list[str]) -> None:
        live = await self._live(region, instance_ids)
        for start in range(0, len(live), 100):
            try:
                await self.clients.call(
                    "ec2",
                    region,
                    "terminate_instances",
                    InstanceIds=live[start : start + 100],
                )
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "InvalidInstanceID.NotFound":
                    raise

    async def _live(self, region: str, instance_ids: list[str]) -> list[str]:
        """EC2 forgets terminated hosts after ~1h and IAM then cannot see their tags."""
        try:
            described = [await self._describe(region, instance_ids)]
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "InvalidInstanceID.NotFound":
                raise
            described = []
            for instance_id in instance_ids if len(instance_ids) > 1 else []:
                try:
                    described.append(await self._describe(region, [instance_id]))
                except ClientError as inner:
                    if inner.response["Error"]["Code"] != "InvalidInstanceID.NotFound":
                        raise
        return [
            instance["InstanceId"]
            for response in described
            for reservation in response["Reservations"]
            for instance in reservation["Instances"]
            if instance["State"]["Name"] != "terminated"
        ]

    async def _describe(self, region: str, instance_ids: list[str]) -> dict:
        if not instance_ids:
            return {"Reservations": []}
        return await self.clients.call(
            "ec2", region, "describe_instances", InstanceIds=instance_ids
        )

    async def recover(self, intent: AllocationIntent) -> FleetResult:
        paginator = self.clients.get("ec2", intent.region).get_paginator(
            "describe_instances"
        )

        def find() -> list[str]:
            return [
                instance["InstanceId"]
                for page in paginator.paginate(
                    Filters=[
                        {"Name": "tag:ge:allocation", "Values": [str(intent.id)]},
                        {
                            "Name": "instance-state-name",
                            "Values": ["pending", "running"],
                        },
                    ]
                )
                for reservation in page["Reservations"]
                for instance in reservation["Instances"]
            ]

        return FleetResult(instance_ids=await asyncio.to_thread(find))


async def regional_capacity(
    clients: AwsClients, region: str, resources: Resources
) -> RegionalCapacity:
    config = next(r for r in clients.settings.regions if r.region == region)
    if config.pool(resources.vcpus) is None or config.disk_gib < resources.disk_gib:
        return RegionalCapacity(
            region=region, instance_types=[], subnets={}, available_instances=0
        )
    ec2 = clients.get("ec2", region)
    quotas = clients.get("service-quotas", region)  # boto3 Sessions are not thread-safe

    def inspect() -> RegionalCapacity:
        empty = RegionalCapacity(
            region=region, instance_types=[], subnets={}, available_instances=0
        )
        quota = quotas.get_service_quota(ServiceCode="ec2", QuotaCode=STANDARD_QUOTA)[
            "Quota"
        ]["Value"]
        if quota < resources.vcpus:
            return empty
        definitions = ec2.describe_instance_types(
            Filters=[{"Name": "instance-type", "Values": config.instance_types}]
        )["InstanceTypes"]
        compatible = [
            d["InstanceType"]
            for d in definitions
            if d["VCpuInfo"]["DefaultVCpus"] == resources.vcpus
            and d["MemoryInfo"]["SizeInMiB"] >= resources.memory_mib
            and resources.architecture in d["ProcessorInfo"]["SupportedArchitectures"]
        ]
        if not compatible:
            return empty
        available_zones = {
            z["ZoneName"]
            for z in ec2.describe_availability_zones()["AvailabilityZones"]
            if z["State"] == "available" and z.get("OptInStatus") != "not-opted-in"
        }
        subnet_rows = ec2.describe_subnets(SubnetIds=list(config.subnets.values()))[
            "Subnets"
        ]
        subnet_rows = [
            s
            for s in subnet_rows
            if s["State"] == "available"
            and s["AvailableIpAddressCount"] > 0
            and s["AvailabilityZone"] in available_zones
        ]
        subnets = {s["AvailabilityZone"]: s["SubnetId"] for s in subnet_rows}
        offerings: dict[str, list[str]] = {}
        for page in ec2.get_paginator("describe_instance_type_offerings").paginate(
            LocationType="availability-zone",
            Filters=[{"Name": "instance-type", "Values": compatible}],
        ):
            for offered in page["InstanceTypeOfferings"]:
                if offered["Location"] in subnets:
                    offerings.setdefault(offered["InstanceType"], []).append(
                        subnets[offered["Location"]]
                    )
        if not offerings:
            return empty
        used = 0
        cpus = {d["InstanceType"]: d["VCpuInfo"]["DefaultVCpus"] for d in definitions}
        for page in ec2.get_paginator("describe_instances").paginate(
            Filters=[
                {
                    "Name": "instance-state-name",
                    "Values": ["pending", "running"],
                }
            ]
        ):
            for reservation in page["Reservations"]:
                for instance in reservation["Instances"]:
                    kind = instance["InstanceType"]
                    if (
                        instance.get("InstanceLifecycle") == "spot"
                        or kind[0] not in "acdhimrtz"
                    ):
                        continue
                    if kind not in cpus:
                        definition = ec2.describe_instance_types(InstanceTypes=[kind])[
                            "InstanceTypes"
                        ][0]
                        cpus[kind] = definition["VCpuInfo"]["DefaultVCpus"]
                    used += cpus[kind]
        usable_subnets = {s for values in offerings.values() for s in values}
        ip_capacity = sum(
            s["AvailableIpAddressCount"]
            for s in subnet_rows
            if s["SubnetId"] in usable_subnets
        )
        return RegionalCapacity(
            region=region,
            instance_types=sorted(offerings),
            subnets={z: s for z, s in subnets.items() if s in usable_subnets},
            offerings=offerings,
            available_instances=min(
                ip_capacity, max(0, int(quota - used) // resources.vcpus)
            ),
        )

    return await asyncio.to_thread(inspect)
