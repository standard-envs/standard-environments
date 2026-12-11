"""Closed, immutable declarations for GE's built-in human review capability."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

MachineResultRole = Literal["task_score", "execution_integrity"]
ReviewOrigin = Literal["task", "repository"]
ResultRoleOrigin = Literal["task", "repository", "default"]
ARTIFACT_FIELDS = ("original", "revised", "changes", "provenance", "completion")
_PATH_COMPONENT = re.compile(r"[A-Za-z0-9_.-]+\Z")


def _integer_literal(value: object) -> object:
    """Reject booleans and floats equal to supported integer literals."""
    if type(value) is not int:
        raise ValueError("must be an integer")
    return value


_VersionOne = Annotated[Literal[1], BeforeValidator(_integer_literal)]
_MinimumCandidates = Annotated[Literal[2], BeforeValidator(_integer_literal)]


def _artifact_path(value: str, *, absolute: bool = False) -> str:
    """Require an unambiguous bounded POSIX path without interpreting host paths."""
    parts = (
        value[1:].split("/") if absolute and value.startswith("/") else value.split("/")
    )
    if (
        not 1 <= len(value) <= 1024
        or absolute != value.startswith("/")
        or any(
            part in {"", ".", ".."} or not _PATH_COMPONENT.fullmatch(part)
            for part in parts
        )
    ):
        raise ValueError(
            "must be a canonical safe absolute directory"
            if absolute
            else "must be a canonical safe relative artifact path"
        )
    return value


class _ReviewModel(BaseModel):
    """Freeze supported declarations and make their normalized identity explicit."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    def normalized_json(self) -> dict[str, Any]:
        """Return a detached JSON-serializable snapshot including explicit defaults."""
        return self.model_dump(mode="json")

    def canonical_json(self) -> str:
        """Serialize the snapshot independently of input key order and formatting."""
        return _canonical(self.normalized_json())

    def digest(self) -> str:
        """Address the normalized snapshot using the shared SHA-256 digest spelling."""
        return _address(self.normalized_json())


def _canonical(snapshot: dict[str, Any]) -> str:
    """Serialize a JSON snapshot independently of key order and formatting."""
    return json.dumps(snapshot, sort_keys=True, separators=(",", ":"))


def _address(snapshot: dict[str, Any]) -> str:
    """Hash a JSON snapshot's canonical form, spelled `sha256:<hex>`."""
    return "sha256:" + hashlib.sha256(_canonical(snapshot).encode()).hexdigest()


class ReviewDescriptor(_ReviewModel):
    """The complete portable v1 descriptor, replacing defaults as a whole."""

    version: _VersionOne
    method: Literal["n_way_preference"]
    # A round compares every version of one task; `task_version` is the earlier
    # spelling, kept so contracts captured under it still validate and compare.
    group_by: Literal["task", "task_version"] = "task"
    candidates: Literal["selected_trials"]
    min_candidates: _MinimumCandidates
    reveal: Literal["after_selection"]
    artifact_root: str
    original: str
    revised: str
    changes: str
    provenance: str
    completion: str
    completion_field: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_-]{0,127}$")
    completion_values: tuple[str, ...] = Field(min_length=1, max_length=16)

    @field_validator("artifact_root")
    @classmethod
    def _root(cls, value: str) -> str:
        """Keep a canonical container artifact directory as data."""
        return _artifact_path(value, absolute=True)

    @field_validator(*ARTIFACT_FIELDS)
    @classmethod
    def _relative_path(cls, value: str) -> str:
        """Keep each artifact filename within its declared directory."""
        return _artifact_path(value)

    @field_validator("completion_values", mode="before")
    @classmethod
    def _markers(cls, value: object) -> tuple[str, ...]:
        """Accept JSON lists as immutable distinct bounded completion markers."""
        if not isinstance(value, (list, tuple)) or not 1 <= len(value) <= 16:
            raise ValueError("must contain 1 to 16 distinct nonempty strings")
        if any(
            not isinstance(marker, str)
            or not marker.strip()
            or len(marker) > 128
            or any(ord(character) < 32 or ord(character) == 127 for character in marker)
            for marker in value
        ) or len(set(value)) != len(value):
            raise ValueError(
                "must contain distinct bounded strings without control characters"
            )
        return tuple(value)

    @model_validator(mode="after")
    def _distinct_files(self) -> Self:
        """Reject file aliases and file-directory collisions before retained reads."""
        paths = sorted(getattr(self, name) for name in ARTIFACT_FIELDS)
        if any(
            right == left or right.startswith(left + "/")
            for index, left in enumerate(paths)
            for right in paths[index + 1 :]
        ):
            raise ValueError(
                "artifact paths must be distinct without file-directory collisions"
            )
        return self


class ReviewSettings(_ReviewModel):
    """The closed repository wrapper for one supported built-in renderer."""

    version: _VersionOne
    renderer: Literal["html_revision"]
    machine_result_role: MachineResultRole = "task_score"
    defaults: ReviewDescriptor


class EffectiveHumanReview(_ReviewModel):
    """An immutable JSON contract with descriptor and result-role origins."""

    renderer: Literal["html_revision"]
    descriptor: ReviewDescriptor
    machine_result_role: MachineResultRole
    origin: ReviewOrigin
    machine_result_role_origin: ResultRoleOrigin

    def comparison_digest(self) -> str:
        """Address the settings candidates render under, leaving out `group_by` and
        where each setting was declared, so neither separates two launches."""
        snapshot = self.normalized_json()
        del snapshot["descriptor"]["group_by"]
        del snapshot["origin"], snapshot["machine_result_role_origin"]
        return _address(snapshot)


class _TaskReviewSettings(BaseModel):
    """Validate recognized GE keys while preserving all unrelated task metadata."""

    model_config = ConfigDict(extra="ignore", frozen=True, strict=True)
    human_review_enabled: bool = True
    machine_result_role: MachineResultRole = "task_score"


def _task_metadata(
    task_config: Mapping[str, object],
    review: ReviewSettings | None,
    *,
    allow_unresolved_review_defaults: bool = False,
) -> tuple[ReviewDescriptor | None, _TaskReviewSettings]:
    """Validate task declarations even when no repository review defaults exist."""
    metadata = task_config.get("metadata", {})
    if not isinstance(metadata, Mapping):
        raise ValueError("metadata must be a table")
    ge = metadata.get("ge", {})
    if not isinstance(ge, Mapping):
        raise ValueError("metadata.ge must be a table")
    try:
        settings = _TaskReviewSettings.model_validate(ge)
    except ValueError as exc:
        raise ValueError(f"metadata.ge: {exc}") from exc
    descriptor = None
    if "human_review" in metadata:
        try:
            descriptor = ReviewDescriptor.model_validate(metadata["human_review"])
        except ValueError as exc:
            raise ValueError(f"metadata.human_review: {exc}") from exc
    if descriptor is not None and not settings.human_review_enabled:
        raise ValueError(
            "metadata.ge.human_review_enabled=false conflicts with "
            "metadata.human_review"
        )
    if (
        descriptor is None
        and review is None
        and not allow_unresolved_review_defaults
        and settings.human_review_enabled
        and "human_review_enabled" in settings.model_fields_set
    ):
        raise ValueError(
            "metadata.ge.human_review_enabled=true requires a human review descriptor"
        )
    return descriptor, settings


def validate_human_review_metadata(
    task_config: Mapping[str, object],
    review: ReviewSettings | None = None,
    *,
    allow_unresolved_review_defaults: bool = False,
) -> None:
    """Validate declarations, optionally deferring missing defaults during authoring."""
    _task_metadata(
        task_config,
        review,
        allow_unresolved_review_defaults=allow_unresolved_review_defaults,
    )


def _role(
    settings: _TaskReviewSettings, review: ReviewSettings | None
) -> tuple[MachineResultRole, ResultRoleOrigin]:
    """Resolve result meaning independently from whether human review is enabled."""
    if "machine_result_role" in settings.model_fields_set:
        return settings.machine_result_role, "task"
    if review is not None:
        return review.machine_result_role, "repository"
    return "task_score", "default"


def resolve_human_review(
    task_config: Mapping[str, object],
    review: ReviewSettings | None = None,
    *,
    allow_unresolved_review_defaults: bool = False,
) -> EffectiveHumanReview | None:
    """Resolve a whole task override or repository defaults without mutating either."""
    descriptor, settings = _task_metadata(
        task_config,
        review,
        allow_unresolved_review_defaults=allow_unresolved_review_defaults,
    )
    if not settings.human_review_enabled:
        return None
    if descriptor is None and review is None:
        return None
    if descriptor is None:
        assert review is not None
        descriptor = review.defaults
        origin: ReviewOrigin = "repository"
    else:
        origin = "task"
    role, role_origin = _role(settings, review)
    return EffectiveHumanReview(
        renderer="html_revision" if review is None else review.renderer,
        descriptor=descriptor,
        machine_result_role=role,
        origin=origin,
        machine_result_role_origin=role_origin,
    )


def resolve_machine_result_role(
    task_config: Mapping[str, object],
    review: ReviewSettings | None = None,
    *,
    allow_unresolved_review_defaults: bool = False,
) -> MachineResultRole:
    """Resolve an explicit machine role without enabling or inferring human review."""
    _, settings = _task_metadata(
        task_config,
        review,
        allow_unresolved_review_defaults=allow_unresolved_review_defaults,
    )
    return _role(settings, review)[0]
