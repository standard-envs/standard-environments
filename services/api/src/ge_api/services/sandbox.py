"""Resolve a submission's sandbox selection into `(environment, kwargs)`.

All `gcpbatch` refusals happen here, at submit, while the caller is still on
the line: estate names unset on this deployment, a task the grader phase
cannot regrade, or a task store a Batch VM cannot read. Nothing about the
platform GCP credential is consulted -- that stays inside the worker's runner.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.catalog import EnvironmentImage
from ge_api.db.tables.tasks import Task
from ge_api.schemas import SandboxSelection
from ge_api.services.jobs import JobSubmissionRefused
from ge_core.adapters.gcp_batch_runner import preflight_reasons
from ge_core.bundle import materialise_bundle
from ge_core.config import RunnerEnvironment, Settings, StorageBackend
from ge_core.gcp_batch.manifest import CasLocation
from ge_core.models.catalog import ImageDigestSource
from ge_core.ports.storage import ObjectStorage

GCPBATCH = RunnerEnvironment.GCPBATCH.value


_FROM = re.compile(
    r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?",
    re.IGNORECASE | re.MULTILINE,
)


def local_image_references(root: Path) -> list[str]:
    """Every image the bundle names that a VM cannot pull as written.

    `[environment].docker_image` plus each `FROM` in the Dockerfiles Harbor
    builds (`tests/`, `environment/`). Registry references pinned by digest are
    left alone; everything else needs a mapping from `environment_images`.
    """
    refs: list[str] = []
    try:
        config = tomllib.loads((root / "task.toml").read_text())
    except (OSError, tomllib.TOMLDecodeError):
        config = {}
    image = (config.get("environment") or {}).get("docker_image")
    if isinstance(image, str) and image:
        refs.append(image)
    for dockerfile in (
        root / "tests" / "Dockerfile",
        root / "environment" / "Dockerfile",
    ):
        if dockerfile.is_file():
            matches = list(_FROM.finditer(dockerfile.read_text()))
            # `FROM <stage>` names an earlier build stage, not an image.
            stages = {m.group(2).lower() for m in matches if m.group(2)}
            for match in matches:
                ref = match.group(1)
                if (
                    ref.lower() not in stages
                    and ref.lower() != "scratch"
                    and not ref.startswith("$")
                ):
                    refs.append(ref)
    return [r for r in dict.fromkeys(refs) if not _registry_digest_reference(r)]


async def registry_image_map(
    session: AsyncSession, references: list[str]
) -> tuple[dict[str, str], list[str]]:
    """`(local ref -> registry@digest, unmapped refs)` from `environment_images`."""
    if not references:
        return {}, []
    rows = await session.scalars(
        sa.select(EnvironmentImage).where(
            EnvironmentImage.reference.in_(references),
            EnvironmentImage.registry_host.is_not(None),
            EnvironmentImage.resolved_digest.is_not(None),
            EnvironmentImage.digest_source == ImageDigestSource.REGISTRY_DIGEST,
        )
    )
    mapping: dict[str, str] = {}
    for row in rows:
        mapping.setdefault(row.reference, f"{row.repository}@{row.resolved_digest}")
    return mapping, [r for r in references if r not in mapping]


def _registry_digest_reference(reference: str) -> bool:
    """`host/path@sha256:<hex>` -- what a VM with no build context can pull."""
    head = reference.split("/", 1)[0]
    has_registry = "/" in reference and ("." in head or ":" in head)
    return has_registry and "@sha256:" in reference


def task_regrade_reasons(task_toml: str) -> list[str]:
    """Why this task cannot run as a Batch agent job + grader regrade."""
    try:
        config = tomllib.loads(task_toml)
    except tomllib.TOMLDecodeError as exc:
        return [f"task.toml is not valid TOML: {exc}"]
    reasons: list[str] = []
    if config.get("steps"):
        reasons.append(
            "task has [[steps]]; Harbor regrade does not support multi-step tasks"
        )
    verifier = config.get("verifier") or {}
    mode = verifier.get("environment_mode")
    if mode is None and verifier.get("environment") is not None:
        mode = "separate"
    if mode != "separate":
        reasons.append(
            "task verifier resolves to shared mode; the grader phase needs "
            '[verifier] environment_mode = "separate" so it can grade from '
            "recorded artifacts"
        )
    return reasons


async def resolve_sandbox(
    selection: SandboxSelection | None,
    *,
    settings: Settings,
    storage: ObjectStorage,
    task: Task,
    bundle_root: Path,
    session: AsyncSession | None = None,
) -> tuple[str, dict[str, Any]]:
    """The `(environment, environment_kwargs)` pair a job row records."""
    if selection is None or selection.provider == "docker":
        return settings.runner.environment.value, {}

    kwargs: dict[str, Any] = dict(selection.kwargs())
    # The UI names only the provider; the estate comes from configuration.
    for key, value in (
        ("project_id", settings.gcpbatch.project),
        ("region", settings.gcpbatch.region),
    ):
        if not kwargs.get(key) and value:
            kwargs[key] = value
    task_cas = (
        CasLocation(bucket=settings.storage.bucket, project=settings.storage.project)
        if settings.storage.backend is StorageBackend.GCS
        and settings.storage.bucket
        and settings.storage.project
        else None
    )
    reasons = preflight_reasons(
        settings.gcpbatch, task_cas=task_cas, environment_kwargs=kwargs
    )
    if task.archive_digest is None:
        reasons.append("task has no stored bundle to run")
    else:
        root = await materialise_bundle(storage, task.archive_digest, bundle_root)
        toml_path = root / "task.toml"
        if not toml_path.is_file():
            reasons.append("task bundle has no task.toml")
        else:
            reasons.extend(task_regrade_reasons(toml_path.read_text()))
        local_refs = local_image_references(root)
        if local_refs and session is None:
            reasons.append("image mapping needs a database session")
        elif local_refs:
            assert session is not None
            mapping, unmapped = await registry_image_map(session, local_refs)
            for ref in unmapped:
                reasons.append(
                    f"image {ref!r} is local-only with no pushed registry digest; "
                    "a Batch VM cannot pull it -- run "
                    f"`scripts/push_task_image.py record {ref} <registry-ref>`"
                )
            if mapping:
                kwargs["images"] = mapping
    if reasons:
        raise JobSubmissionRefused("gcpbatch refused at submit: " + "; ".join(reasons))
    return GCPBATCH, kwargs
