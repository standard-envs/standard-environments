# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
# GE modification: carry the declared native agent user into Harbor.

"""Serializable contracts for task creation and run bookkeeping."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, TypedDict

from .axes import validate_axis_values


class GenerationSummary(TypedDict, total=False):
    """Typed fields shared by pipeline, batch and resumed summary JSON."""

    schema_version: str
    bundle_digest: str | None
    requested_skills: int
    terminal_records: int
    status_counts: dict[str, int]
    retained_tasks: int
    generator_invocations: int
    attempts: list[dict[str, object]]
    acceptance_gate: dict[str, bool]
    interrupted: bool


_USER_COMPONENT = r"(?:[a-z_][a-z0-9_-]{0,31}|[0-9]{1,10})"
AGENT_USER_PATTERN = rf"{_USER_COMPONENT}(?::{_USER_COMPONENT})?"
CREATOR_STATUSES = {"created", "skipped"}
NETWORK_MODES = {"no-network"}
SKIP_REASON_CODES = {
    "external_account",
    "live_network",
    "physical_hardware",
    "gui_only",
    "proprietary_infra",
    "privileged_host",
    "human_approval",
    "non_terminal",
    "unsafe",
    "insufficient_instruction",
    "pure_knowledge",
    "unknown",
}


class ContractError(ValueError):
    """Raised when generated data violates a skill2env contract."""


@dataclass(frozen=True)
class FileRecord:
    """Admitted relative file path with its size, content hash and text
    classification."""

    path: str
    size: int
    sha256: str
    kind: str
    line_count: int = 0
    mode: int = 0o644
    link_target: str | None = None


@dataclass
class SkillBundle:
    """Complete admitted source inventory and private skill provenance."""

    id: str
    provider: str
    source_path: str
    root: Path
    entry_document: str
    name: str
    description: str
    license: str
    files: list[FileRecord]
    digest: str
    directories: tuple[str, ...] = ()

    def provenance(self) -> dict[str, Any]:
        """Serialize source identity, license and exact inventoried file digests."""
        return {
            "id": self.id,
            "provider": self.provider,
            "path": self.source_path,
            "entry_document": self.entry_document,
            "license": self.license,
            "bundle_digest": self.digest,
            "files": [asdict(item) for item in self.files],
            "directories": list(self.directories),
        }


@dataclass(frozen=True)
class AssetSource:
    """One public or Skill-bundled source suggested by the planner."""

    description: str
    url: str | None = None
    path: str | None = None
    revision: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize a described planner asset source without absent optional fields."""
        value: dict[str, Any] = {"description": self.description}
        if self.url is not None:
            value["url"] = self.url
        if self.path is not None:
            value["path"] = self.path
        if self.revision is not None:
            value["revision"] = self.revision
        return value


@dataclass(frozen=True)
class AssetRecommendation:
    """Planner guidance for constructing a workflow's realistic initial world."""

    purpose: str
    kind: str
    sources: tuple[AssetSource, ...]
    composition: str
    fallback: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize the asset purpose, source options and construction guidance."""
        return {
            "purpose": self.purpose,
            "kind": self.kind,
            "sources": [source.to_dict() for source in self.sources],
            "composition": self.composition,
            "fallback": self.fallback,
        }


@dataclass(frozen=True)
class Workflow:
    """Planner workflow with a free-form plan, assets and ranked axis combinations.
    The host passes the plan to the creator without enforcing its fields."""

    name: str
    summary: str
    plan: dict[str, Any] = field(default_factory=dict)
    asset_recommendations: tuple[AssetRecommendation, ...] = ()
    axis_pool: tuple = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize a named workflow with advisory plans, asset guidance and ranked
        axes."""
        return {
            "name": self.name,
            "summary": self.summary,
            "plan": dict(self.plan),
            "asset_recommendations": [
                recommendation.to_dict()
                for recommendation in self.asset_recommendations
            ],
            "axis_pool": [dict(combo) for combo in self.axis_pool],
        }


@dataclass(frozen=True)
class CreatorResult:
    """Private result written by the single creator invocation."""

    status: str
    skip_reason_code: str | None
    skip_reason: str | None
    description: str
    required_tools: list[str]
    expected_artifacts: list[str]
    network_mode: str
    allowed_hosts: list[str]
    realized_axes: dict[str, str] = field(default_factory=dict)
    agent_user: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CreatorResult:
        """Validate the complete creator result schema, network policy and realized
        axes."""
        if not isinstance(data, dict):
            raise ContractError("creator result must be an object")
        expected_fields = {
            "status",
            "skip_reason_code",
            "skip_reason",
            "description",
            "required_tools",
            "expected_artifacts",
            "network_mode",
            "allowed_hosts",
            "realized_axes",
        }
        unknown = set(data) - (expected_fields | {"agent_user"})
        missing = expected_fields - set(data)
        if unknown:
            raise ContractError(
                f"creator result has unknown fields: {sorted(unknown)!r}"
            )
        if missing:
            raise ContractError(
                f"creator result is missing fields: {sorted(missing)!r}"
            )

        agent_user = _optional_string(data.get("agent_user"))
        if agent_user is not None and not re.fullmatch(AGENT_USER_PATTERN, agent_user):
            raise ContractError(
                "agent_user must be a container username or UID with an optional group"
            )
        status = _required_string(data, "status")
        if status not in CREATOR_STATUSES:
            raise ContractError(f"invalid creator status: {status!r}")
        reason_code = _optional_string(data.get("skip_reason_code"))
        reason = _optional_string(data.get("skip_reason"))
        description = _string(data.get("description"), "description")
        required_tools = _string_list(data, "required_tools")
        expected_artifacts = _string_list(data, "expected_artifacts")
        network_mode = _required_string(data, "network_mode")
        allowed_hosts = _string_list(data, "allowed_hosts")
        realized_axes = _string_dict(data, "realized_axes")
        axis_errors = validate_axis_values(realized_axes)
        if axis_errors:
            raise ContractError("; ".join(axis_errors))

        if network_mode not in NETWORK_MODES:
            raise ContractError("generated tasks must use network_mode 'no-network'")
        if allowed_hosts:
            raise ContractError("generated tasks cannot include allowed hosts")

        if status == "created":
            if reason_code is not None or reason is not None:
                raise ContractError("created result cannot have a skip reason")
            if not description:
                raise ContractError("created result requires a description")
            if not expected_artifacts:
                raise ContractError("created result requires expected artifacts")
            for key in ("archetype", "primary_verifier_pattern"):
                if key not in realized_axes:
                    raise ContractError(f"created result requires realized_axes.{key}")
            if any(
                not PurePosixPath(artifact).is_absolute()
                or ".." in PurePosixPath(artifact).parts
                for artifact in expected_artifacts
            ):
                raise ContractError(
                    "expected artifacts must be absolute environment paths"
                )
        else:
            if reason_code not in SKIP_REASON_CODES:
                raise ContractError(f"invalid skip_reason_code: {reason_code!r}")
            if reason is None:
                raise ContractError("skipped result requires skip_reason")
            if description or required_tools or expected_artifacts:
                raise ContractError("skipped result cannot describe a task")
            if network_mode != "no-network" or allowed_hosts:
                raise ContractError("skipped result must use no-network")
            if realized_axes:
                raise ContractError("skipped result cannot include realized axes")

        return cls(
            status=status,
            skip_reason_code=reason_code,
            skip_reason=reason,
            description=description,
            required_tools=required_tools,
            expected_artifacts=expected_artifacts,
            network_mode=network_mode,
            allowed_hosts=allowed_hosts,
            realized_axes=realized_axes,
            agent_user=agent_user,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the private creator result contract for retained run evidence."""
        return asdict(self)


@dataclass
class GenerationRecord:
    """Terminal skill outcome with admitted digest, attempts and creator invocation
    counts."""

    skill_id: str
    provider: str
    source_path: str
    status: str
    stage: str
    reason_code: str | None = None
    reason: str | None = None
    bundle_digest: str | None = None
    task_dirs: list[str] = field(default_factory=list)
    attempts: list[dict[str, Any]] = field(default_factory=list)
    generator_invocations: int = 0
    elapsed_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Serialize the skill outcome and accepted or failed variant receipts."""
        return asdict(self)


def _required_string(data: dict[str, Any], key: str) -> str:
    """Read a named nonempty creator field and reject malformed values."""
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{key} must be a non-empty string")
    return value.strip()


def _string(value: Any, key: str) -> str:
    """Normalize a creator string field while allowing empty text."""
    if not isinstance(value, str):
        raise ContractError(f"{key} must be a string")
    return value.strip()


def _optional_string(value: Any) -> str | None:
    """Accept null or normalize a nonempty optional creator string."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ContractError("optional strings must be null or non-empty")
    return value.strip()


def _string_list(data: dict[str, Any], key: str) -> list[str]:
    """Validate unique nonempty creator strings and preserve their order."""
    value = data.get(key)
    if not isinstance(value, list):
        raise ContractError(f"{key} must be a list")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise ContractError(f"{key} must contain only non-empty strings")
    result = [item.strip() for item in value]
    if len(result) != len(set(result)):
        raise ContractError(f"{key} must not contain duplicates")
    return result


def _string_dict(data: dict[str, Any], key: str) -> dict[str, str]:
    """Validate and normalize nonempty creator string keys and values."""
    value = data.get(key)
    if not isinstance(value, dict):
        raise ContractError(f"{key} must be an object")
    result: dict[str, str] = {}
    for raw_key, raw_value in value.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise ContractError(f"{key} keys must be non-empty strings")
        if not isinstance(raw_value, str) or not raw_value.strip():
            raise ContractError(f"{key}.{raw_key} must be a non-empty string")
        result[raw_key.strip()] = raw_value.strip()
    return result
