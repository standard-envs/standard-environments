"""Durable capacity intent and provider configuration contracts."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from ge_core.models.sandbox_images import CENTRAL_REPOSITORY, require_registry_digest

MANUAL_RETRY_REASONS = frozenset(
    {"capacity_unavailable", "grader_capacity_unavailable", "startup_timeout"}
)


class Resources(BaseModel):
    model_config = ConfigDict(frozen=True)
    vcpus: int = Field(ge=1)
    memory_mib: int = Field(ge=512)
    disk_gib: int = Field(default=100, ge=100)
    architecture: Literal["x86_64"] = "x86_64"


class CapacityPool(BaseModel):
    agent_queue: str
    grader_queue: str
    agent_template: str
    grader_template: str
    agent_cluster: str = ""
    grader_cluster: str = ""


class RegistrySettings(BaseModel):
    authorized_regions: list[str] = Field(default_factory=lambda: ["us-east-2"])
    repository: str = CENTRAL_REPOSITORY
    audience: str = Field(min_length=1)
    puller_service_account: str = Field(min_length=1)


class RegionConfig(CapacityPool):
    region: str
    bucket: str
    disk_gib: int = Field(default=100, ge=100)
    agent_definition: str
    grader_definition: str
    subnets: dict[str, str]
    instance_types: list[str] = Field(min_length=1)
    runner_image: str
    registry_secret_arn: str = ""
    egress_sidecar_image: str = ""
    pools: dict[int, CapacityPool] = Field(default_factory=dict)
    enabled: bool = True

    @model_validator(mode="before")
    @classmethod
    def refuse_legacy_images(cls, value):
        if isinstance(value, dict) and "images" in value:
            raise ValueError(
                "legacy image map: regenerate the AWS estate configuration"
            )
        return value

    def pool(self, vcpus: int) -> CapacityPool | None:
        return self.pools.get(vcpus) or (self if vcpus == 4 else None)


class AwsBatchSettings(BaseModel):
    #: Exported by the estate CLI from the deploying caller's STS identity;
    #: never a hand-typed copy (checked live by AwsClients.check_account).
    registry: RegistrySettings | None = None
    account_id: str = ""
    home_region: str = "us-east-2"
    regions: list[RegionConfig] = Field(default_factory=list)
    acquisition_seconds: float = Field(default=30, gt=0, le=30)
    startup_seconds: int = Field(default=300, gt=0, le=300)
    max_run_seconds: int = Field(default=14400, gt=0, le=14400)
    api_concurrency: int = Field(default=32, gt=0, le=128)
    #: Physical executions one run group may create (Codex security review, PR 248).
    max_group_slots: int = Field(default=128, ge=1)
    #: RUNNING awsbatch jobs across every group, deployment-wide (PR 248 round
    #: eight follow-on, ticket 229d). Enforced by the worker's AWS claim path.
    max_running_jobs: int = Field(default=256, ge=1)
    profile: str | None = None
    enabled: bool = False

    _configuration_invalid: bool = PrivateAttr(default=False)

    @classmethod
    def unavailable_configuration(cls) -> AwsBatchSettings:
        settings = cls()
        settings._configuration_invalid = True
        return settings

    def missing(self) -> list[str]:
        if self._configuration_invalid:
            return [
                "AWS Batch configuration is invalid; validate the estate settings "
                "and re-export GE_AWSBATCH with scripts/aws_batch_estate.py outputs"
            ]
        reasons = []
        if self.registry is None:
            reasons.append("AWS central registry credential configuration is missing")
        if not self.enabled:
            reasons.append("GE_AWSBATCH__ENABLED is false")
        if not re.fullmatch(r"[0-9]{12}", self.account_id):
            reasons.append("GE_AWSBATCH__ACCOUNT_ID is not a 12-digit AWS account")
        if not any(r.enabled for r in self.regions):
            reasons.append("GE_AWSBATCH__REGIONS has no enabled regional estate")
        enabled = [r for r in self.regions if r.enabled]
        if self.home_region not in {r.region for r in enabled}:
            reasons.append("AWS home region is not enabled")
        if len({r.region for r in self.regions}) != len(self.regions):
            reasons.append("AWS regional estates contain duplicates")
        for region in enabled:
            if (
                self.registry is not None
                and region.region not in self.registry.authorized_regions
            ):
                reasons.append(f"AWS estate {region.region} has no registry federation")
            if self.registry is not None and not region.registry_secret_arn:
                reasons.append(
                    f"AWS estate {region.region} has no registry credential secret"
                )
            required = (
                region.bucket,
                region.agent_queue,
                region.grader_queue,
                region.agent_template,
                region.grader_template,
                region.agent_definition,
                region.grader_definition,
                region.agent_cluster,
                region.grader_cluster,
            )
            if not all(required) or not region.subnets:
                reasons.append(f"AWS estate {region.region} is incomplete")
            for label, image in {
                "runtime": region.runner_image,
                "egress sidecar": region.egress_sidecar_image,
            }.items():
                try:
                    require_registry_digest(
                        image,
                        self.registry.repository
                        if self.registry
                        else CENTRAL_REPOSITORY,
                    )
                except ValueError:
                    reasons.append(
                        f"AWS estate {region.region} has no pinned {label} image "
                        "in the central registry"
                    )
        return reasons


class RegionalCapacity(BaseModel):
    region: str
    instance_types: list[str]
    subnets: dict[str, str]
    available_instances: int = Field(ge=0)
    offerings: dict[str, list[str]] = Field(default_factory=dict)
    recent_success_rate: float = Field(default=0, ge=0, le=1)
    startup_seconds: float = Field(default=300, ge=0)
    #: AWS error code when the inspection itself failed (quota or EC2
    #: discovery), so callers can tell "unknown" from a confirmed empty region.
    error: str | None = None


class AllocationIntent(BaseModel):
    id: UUID = Field(default_factory=uuid4)
    group_id: UUID
    phase: Literal["agent", "grader"]
    region: str
    slot_ids: list[UUID]
    resources: Resources
    instance_types: list[str]
    subnets: dict[str, str]
    offerings: dict[str, list[str]] = Field(default_factory=dict)
    deadline: datetime
    settled_at: datetime | None = None
    state: Literal["intended", "acquired", "partial", "unknown", "released"] = (
        "intended"
    )
    instance_ids: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)

    def permits_fallback(self, job_id: UUID, deadline: datetime) -> bool:
        return (
            self.state == "partial"
            and self.settled_at is not None
            and self.settled_at < self.deadline
            and deadline == self.deadline
            and self.slot_ids.index(job_id) >= len(self.instance_ids)
        )


class FleetResult(BaseModel):
    instance_ids: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class AdmissionResult(BaseModel):
    assignments: dict[UUID, tuple[str, str]] = Field(default_factory=dict)
    allocation_ids: dict[UUID, UUID] = Field(default_factory=dict)
    refused: list[UUID] = Field(default_factory=list)
    unknown: list[UUID] = Field(default_factory=list)
    #: AWS error code per unknown slot when the request itself was rejected.
    unknown_reasons: dict[UUID, str] = Field(default_factory=dict)
