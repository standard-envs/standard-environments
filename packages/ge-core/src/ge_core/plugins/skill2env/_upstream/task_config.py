# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
# GE modification: retain agent users, collect projects and refuse linked host writes.

"""Authoritative Harbor task configuration generation and validation."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath

from harbor.models.task.config import (
    AgentConfig,
    Author,
    EnvironmentConfig,
    PackageInfo,
    SolutionConfig,
    TaskConfig,
    VerifierCollectConfig,
    VerifierConfig,
)
from pydantic import ValidationError

from ge_core.harbor.scaffold import HARBOR_SCHEMA_VERSION

from ..contracts import validate_regular_tree
from .axes import TaskAxes
from .models import ContractError, CreatorResult, SkillBundle

TASK_SCHEMA_VERSION = HARBOR_SCHEMA_VERSION
TASK_PACKAGE_ORG = "skill2env"
TASK_AUTHOR_NAME = "skill2env"

AGENT_TIMEOUT_SEC = 1800.0
VERIFIER_TIMEOUT_SEC = 600.0
ENVIRONMENT_BUILD_TIMEOUT_SEC = 1200.0
ENVIRONMENT_CPUS = 2
ENVIRONMENT_MEMORY_MB = 4096
ENVIRONMENT_STORAGE_MB = 4096
TASK_NETWORK_MODE = "no-network"


class HarborTaskConfigError(ContractError):
    """Raised when Harbor rejects a task configuration."""


def authoritative_task_name(task_name: str) -> str:
    """Return the deterministic Harbor package name for an output directory."""
    return f"{TASK_PACKAGE_ORG}/{task_name}"


def build_authoritative_task_config(
    *,
    task_name: str,
    bundle: SkillBundle,
    creator_result: CreatorResult,
    axes: TaskAxes | None = None,
    base_image_pins: Mapping[str, str] | None = None,
    project_input: bool = False,
) -> TaskConfig:
    """Build task.toml from the bundle and validated private creator result."""
    if creator_result.status != "created":
        raise HarborTaskConfigError("task config requires a created result")

    _validate_artifact_paths(creator_result.expected_artifacts)

    metadata = {
        "source_skill": f"{bundle.provider}/{bundle.id}",
        "source_bundle_digest": bundle.digest,
        "ge": {
            "image_policy": "on_demand",
            "build_network": {"mode": "none", "allowed_hosts": []},
        },
    }
    if axes is not None:
        metadata.update(axes.to_dict())
    if base_image_pins is not None:
        metadata["base_image_pins"] = dict(base_image_pins)

    config = TaskConfig(
        schema_version=TASK_SCHEMA_VERSION,
        task=PackageInfo(
            name=authoritative_task_name(task_name),
            description=creator_result.description,
            keywords=_task_keywords(bundle, creator_result, axes),
            authors=[Author(name=TASK_AUTHOR_NAME)],
        ),
        metadata=metadata,
        agent=AgentConfig(
            timeout_sec=AGENT_TIMEOUT_SEC,
            user=creator_result.agent_user,
            network_mode=TASK_NETWORK_MODE,
            allowed_hosts=[],
        ),
        verifier=VerifierConfig(
            environment_mode="separate",
            environment=EnvironmentConfig(
                build_timeout_sec=ENVIRONMENT_BUILD_TIMEOUT_SEC,
                cpus=ENVIRONMENT_CPUS,
                memory_mb=ENVIRONMENT_MEMORY_MB,
                storage_mb=ENVIRONMENT_STORAGE_MB,
                network_mode=TASK_NETWORK_MODE,
                allowed_hosts=[],
            ),
            timeout_sec=VERIFIER_TIMEOUT_SEC,
            network_mode=TASK_NETWORK_MODE,
            allowed_hosts=[],
        ),
        environment=EnvironmentConfig(
            build_timeout_sec=ENVIRONMENT_BUILD_TIMEOUT_SEC,
            cpus=ENVIRONMENT_CPUS,
            memory_mb=ENVIRONMENT_MEMORY_MB,
            storage_mb=ENVIRONMENT_STORAGE_MB,
            network_mode=TASK_NETWORK_MODE,
            allowed_hosts=[],
        ),
        solution=SolutionConfig(),
        artifacts=list(creator_result.expected_artifacts),
    )
    if project_input:
        config.artifacts = [
            path
            for path in creator_result.expected_artifacts
            if not PurePosixPath(path).is_relative_to("/workspace/project")
            and not PurePosixPath("/workspace/project").is_relative_to(path)
        ]
        if "/workspace/output" not in config.artifacts:
            config.artifacts.append("/workspace/output")
        config.verifier.collect = [
            VerifierCollectConfig(
                command=(
                    "mkdir -p /workspace/output && "
                    "tar -C /workspace -cf /workspace/output/project.tar project"
                )
            )
        ]
    # Validate the serialized form written to disk.
    validate_harbor_task_toml(config.model_dump_toml())
    return config


def write_authoritative_task_toml(
    task_dir: Path,
    *,
    task_name: str,
    bundle: SkillBundle,
    creator_result: CreatorResult,
    axes: TaskAxes | None = None,
    base_image_pins: Mapping[str, str] | None = None,
    project_input: bool = False,
) -> Path:
    """Replace any agent-authored task.toml with the authoritative host version."""
    validate_regular_tree(task_dir)
    config = build_authoritative_task_config(
        task_name=task_name,
        bundle=bundle,
        creator_result=creator_result,
        axes=axes,
        base_image_pins=base_image_pins,
        project_input=project_input,
    )
    text = config.model_dump_toml().rstrip() + "\n"
    validate_harbor_task_toml(text)
    path = task_dir / "task.toml"
    directory = os.open(task_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        descriptor = os.open(
            "task.toml",
            os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o644,
            dir_fd=directory,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise HarborTaskConfigError(
                    "task.toml must be a single-link regular file"
                )
            handle.truncate(0)
            handle.write(text)
    finally:
        os.close(directory)
    return path


def validate_harbor_task_toml(text: str) -> TaskConfig:
    """Parse task TOML with Harbor's real TaskConfig model."""
    try:
        config = TaskConfig.model_validate_toml(text)
        _validate_artifact_paths(
            item if isinstance(item, str) else item.source for item in config.artifacts
        )
        return config
    except (ValidationError, ValueError, TypeError) as exc:
        detail = " | ".join(
            part.strip() for part in str(exc).splitlines() if part.strip()
        )
        raise HarborTaskConfigError(
            f"Harbor TaskConfig rejected task.toml: {detail}"
        ) from exc


def _validate_artifact_paths(values: Iterable[str]) -> None:
    """Keep transferred solver state away from grader code and image executables."""
    for value in values:
        path = PurePosixPath(value)
        if ".." in path.parts or not path.is_relative_to("/workspace"):
            raise HarborTaskConfigError(
                "expected artifacts must stay inside /workspace"
            )


def _task_keywords(
    bundle: SkillBundle, creator_result: CreatorResult, axes: TaskAxes | None
) -> list[str]:
    """Derive public task keywords from skill identity, realized axes and required
    tools."""
    axis_keywords = [axes.archetype, axes.complexity] if axes is not None else []
    return _unique_nonempty(
        [bundle.id, *axis_keywords, *creator_result.required_tools]
    ) or ["skill2env"]


def _unique_nonempty(values: Iterable[str]) -> list[str]:
    """Normalize and deduplicate case-insensitive keywords in their original order."""
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = value.strip()
        key = normalized.casefold()
        if normalized and key not in seen:
            result.append(normalized)
            seen.add(key)
    return result
