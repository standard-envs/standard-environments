"""Immutable operator contracts for one hosted team lineup."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from types import MappingProxyType
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    field_serializer,
    field_validator,
    model_serializer,
    model_validator,
)

from ge_cli_core.team import (
    TEAM_HARNESS,
    Experiment,
    LineupPlan,
    canonical_team_bytes,
    normalize_member_labels,
    team_digest,
)
from ge_core.models.common import Digest
from ge_core.ports.runner import (
    TeamExecutionDescriptor,
    TeamExecutionIdentity,
    TeamResources,
)

#: The class that runs a whole team in one ordinary task, the variable naming its
#: seats file, and that file's name in the job's secrets folder.
PLAIN_TEAM_CLASS = "team_harness.harbor:PlainTeam"
TEAM_SEATS_ENV = "TEAM_SEATS_FILE"
TEAM_SEATS_FILE = "team-seats.json"


class _Frozen(BaseModel):
    """Reject undeclared fields and keep input values out of validation messages."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class TaskImageBuild(_Frozen):
    """One local task recipe shared by the hub and members."""

    platform: Literal["linux/amd64"] = "linux/amd64"
    context: Literal["environment"] = "environment"
    dockerfile: Literal["environment/Dockerfile"] = "environment/Dockerfile"


class FrozenSeat(_Frozen):
    """Effective sandbox runtime and authored rules for one named seat."""

    cli: str = Field(min_length=1)
    model: str | None = None
    reasoning: str | None = None
    command: str | None = Field(default=None, repr=False)
    start: Literal["now", "on_message"] = "now"
    role: str | None = None
    labels: Mapping[str, str] = Field(default_factory=lambda: MappingProxyType({}))
    seat: str | None = None
    prompt: str | None = Field(default=None, repr=False)
    plugins: tuple[str, ...] = ()

    @field_validator("labels", mode="before")
    @classmethod
    def _validate_labels(cls, value: object) -> dict[str, str]:
        """Validate flat non-empty string labels before Pydantic typing."""
        return normalize_member_labels(value, strict=True)

    @field_validator("labels", mode="after")
    @classmethod
    def _freeze_labels(cls, value: Mapping[str, str]) -> Mapping[str, str]:
        """Freeze label mapping contents as well as model attributes."""
        return MappingProxyType(dict(value))

    @field_serializer("labels")
    def _serialize_labels(self, value: Mapping[str, str]) -> dict[str, str]:
        """Return a detached dictionary for JSON encoding."""
        return dict(value)

    @model_serializer(mode="wrap")
    def _omit_empty_labels(self, handler: Any) -> dict[str, Any]:
        """Omit empty labels when serializing to preserve legacy contract digests."""
        data: dict[str, Any] = handler(self)
        if not data.get("labels"):
            data.pop("labels", None)
        return data


class _Member(FrozenSeat):
    """The workflow lists members before the planner keys them by name."""

    name: str = Field(min_length=1)


class _Plugin(_Frozen):
    """Plugin contents remain bound to the stored package."""

    name: str
    source: str


class _Workflow(_Frozen):
    """Check the authored fields before a catalog selection replaces runtime keys."""

    members: tuple[_Member, ...]
    can_message: dict[str, tuple[str, ...]] | None = None
    ends_when: tuple[str, ...] = ()
    name: str | None = None
    description: str | None = None
    task: str | None = None
    timeout_sec: int | None = None
    plugins: tuple[_Plugin, ...] = ()


class TeamExecutionContract(TeamExecutionIdentity):
    """One resolved lineup with its fixed task build and separate verifier."""

    seats: Mapping[Annotated[str, Field(min_length=1)], FrozenSeat] = Field(
        min_length=1
    )
    can_message: Mapping[str, tuple[str, ...]] | None
    ends_when: tuple[str, ...]
    build: TaskImageBuild
    isolated_verifier: StrictBool

    @model_validator(mode="after")
    def _validate_workflow(self) -> Self:
        """Resolve sparse contact and termination rules against the full roster."""
        if not self.isolated_verifier:
            raise ValueError("team verification requires isolation")
        contacts = self.can_message or {}
        required = set(self.ends_when) | contacts.keys()
        for recipients in contacts.values():
            required.update(recipients)
        if required - self.seats.keys():
            raise ValueError("workflow refers to a missing team member")
        return self

    @field_validator("seats", "can_message")
    @classmethod
    def _freeze_mapping(
        cls, value: Mapping[str, Any] | None
    ) -> Mapping[str, Any] | None:
        """Freeze mapping contents as well as model attributes."""
        return None if value is None else MappingProxyType(dict(value))

    @field_serializer("seats", "can_message")
    def _serialize_mapping(
        self, value: Mapping[str, Any] | None
    ) -> dict[str, Any] | None:
        """Give the JSON encoder a detached dictionary for each read-only mapping."""
        return None if value is None else dict(value)

    @classmethod
    def verify(cls, raw: bytes, descriptor: TeamExecutionDescriptor) -> Self:
        """Restore a contract against an independently supplied operator reference."""
        contract = cls.model_validate_json(raw)
        if contract.descriptor() != descriptor:
            raise ValueError("team execution contract does not match descriptor")
        return contract

    def canonical_bytes(self) -> bytes:
        """Serialize the whole attempt independently of mapping insertion order."""
        return canonical_team_bytes(self.model_dump(mode="json"))

    @property
    def seat_count(self) -> int:
        """Count every provisioned member independently of activation."""
        return len(self.seats)

    def descriptor(self) -> TeamExecutionDescriptor:
        """Bind the public references to the full effective roster and policy."""
        return TeamExecutionDescriptor(
            **self.model_dump(include=set(TeamExecutionIdentity.model_fields)),
            seat_count=self.seat_count,
            contract_digest=team_digest(self.model_dump(mode="json")),
        )


def authored_workflow(team: dict[str, Any]) -> dict[str, Any]:
    """The task's team once its fields pass the hosted check, so a submission and its
    execution contract hash one roster."""
    # Runtime key presence matters to the CLI digest, including explicit nulls.
    return _Workflow.model_validate(team).model_dump(mode="json", exclude_unset=True)


def is_team_harness_contract(value: object) -> bool:
    """Recognize typed operator data separately from Harbor job configuration."""
    return isinstance(value, TeamExecutionContract | TeamExecutionDescriptor)


def team_execution_contracts(
    team: dict[str, Any],
    experiment: Experiment,
    *,
    contract_id: UUID,
    task_digest: Digest,
    package_fingerprint: str,
    resources: TeamResources | None = None,
) -> Iterator[TeamExecutionContract]:
    """Freeze the planner's distinct targets without expanding rounds or the grid."""
    workflow = _Workflow.model_validate(team)
    plan = LineupPlan(authored_workflow(team), experiment.model_copy(deep=True))
    required = {member.name for member in workflow.members}
    for digest, effective in plan.targets():
        contract = effective_contract(
            effective,
            digest,
            contract_id=contract_id,
            task_digest=task_digest,
            package_fingerprint=package_fingerprint,
            resources=resources,
        )
        if contract.seats.keys() != required:
            raise ValueError("incomplete team lineup")
        yield contract


def effective_contract(
    effective: dict[str, Any],
    digest: Digest,
    *,
    contract_id: UUID,
    task_digest: Digest,
    package_fingerprint: str,
    resources: TeamResources | None = None,
) -> TeamExecutionContract:
    """Freeze a resolved roster without recomputing its selection-dependent identity."""
    # Review finding shown invalid (a retry whose stored roster has the withdrawn
    # `terminal` fails here): only a job with `team_execution` comes here, and none was
    # written after 2026-12-23, a day before the field. Others use `_plain_team`.
    workflow = _Workflow.model_validate(effective)
    seats = {
        member.name: FrozenSeat.model_validate(member.model_dump(exclude={"name"}))
        for member in workflow.members
    }
    if len(seats) != len(workflow.members):
        raise ValueError("duplicate team member")
    return TeamExecutionContract(
        schema_version=1,
        harness=TEAM_HARNESS,
        contract_id=contract_id,
        task_digest=task_digest,
        package_fingerprint=package_fingerprint,
        lineup_digest=digest,
        resources=resources,
        seats=seats,
        can_message=workflow.can_message,
        ends_when=workflow.ends_when,
        build=TaskImageBuild(),
        isolated_verifier=True,
    )
