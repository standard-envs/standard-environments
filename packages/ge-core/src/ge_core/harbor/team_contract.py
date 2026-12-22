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
    model_validator,
)

from ge_cli_core.team import (
    TEAM_HARNESS,
    Experiment,
    LineupPlan,
    canonical_team_bytes,
    team_digest,
)
from ge_core.models.common import Digest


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
    seat: str | None = None
    prompt: str | None = Field(default=None, repr=False)
    plugins: tuple[str, ...] = ()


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


class _Identity(_Frozen):
    """Public references to one approved operator revision and frozen target."""

    schema_version: Literal[1]
    harness: str
    contract_id: UUID
    task_digest: Digest
    package_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    lineup_digest: Digest

    @field_validator("schema_version", mode="before")
    @classmethod
    def _integer_version(cls, value: object) -> int:
        """Keep booleans and floats from matching an integer literal."""
        if type(value) is not int:
            raise ValueError("expected an integer schema version")
        return value

    @field_validator("harness")
    @classmethod
    def _team_harness(cls, value: str) -> str:
        """Reserve this contract for the registered team harness."""
        if value != TEAM_HARNESS:
            raise ValueError("expected the team harness")
        return value


class TeamExecutionDescriptor(_Identity):
    """A runner can identify the target without carrying commands or credentials."""

    contract_digest: Digest

    def verify(self, raw: bytes) -> TeamExecutionContract:
        """Restore a contract against this independently supplied operator reference."""
        contract = TeamExecutionContract.model_validate_json(raw)
        if contract.descriptor() != self:
            raise ValueError("team execution contract does not match descriptor")
        return contract


class TeamExecutionContract(_Identity):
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

    def canonical_bytes(self) -> bytes:
        """Serialize the whole attempt independently of mapping insertion order."""
        return canonical_team_bytes(self.model_dump(mode="json"))

    def descriptor(self) -> TeamExecutionDescriptor:
        """Bind the public references to the full effective roster and policy."""
        return TeamExecutionDescriptor(
            **self.model_dump(include=set(_Identity.model_fields)),
            contract_digest=team_digest(self.model_dump(mode="json")),
        )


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
) -> Iterator[TeamExecutionContract]:
    """Freeze the planner's distinct targets without expanding rounds or the grid."""
    workflow = _Workflow.model_validate(team)
    # Runtime key presence matters to the CLI digest, including explicit nulls.
    authored = workflow.model_dump(mode="json", exclude_unset=True)
    plan = LineupPlan(authored, experiment.model_copy(deep=True))
    required = {member.name for member in workflow.members}
    for digest, effective in plan.targets():
        seats = {
            member["name"]: FrozenSeat.model_validate(
                {k: v for k, v in member.items() if k != "name"}
            )
            for member in effective["members"]
        }
        if seats.keys() != required:
            raise ValueError("incomplete team lineup")
        yield TeamExecutionContract(
            schema_version=1,
            harness=TEAM_HARNESS,
            contract_id=contract_id,
            task_digest=task_digest,
            package_fingerprint=package_fingerprint,
            lineup_digest=digest,
            seats=seats,
            can_message=workflow.can_message,
            ends_when=workflow.ends_when,
            build=TaskImageBuild(),
            isolated_verifier=True,
        )
