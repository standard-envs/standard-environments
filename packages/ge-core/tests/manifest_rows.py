"""Artifacts-manifest rows from Harbor's own writer, for the collection tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from harbor.models.task.artifacts import with_convention_entry
from harbor.models.task.config import TaskOS
from harbor.models.trial.artifact_manifest import (
    PROVENANCE_VERSION,
    ArtifactManifest,
    ArtifactManifestEntry,
)
from harbor.models.trial.paths import EnvironmentPaths
from harbor.trial.artifact_handler import artifact_host_path


def _written(row: dict[str, Any]) -> dict[str, Any]:
    """*row* through Harbor's own manifest model and writer (`to_json_data`)."""
    entry = ArtifactManifestEntry.model_validate(row)
    return ArtifactManifest(entries=[entry]).to_json_data()[0]


def convention_row(
    status: str = "ok", task_os: TaskOS = TaskOS.LINUX
) -> dict[str, Any]:
    """*task_os*'s convention artifacts dir row, which Harbor's collection writes first
    in every manifest (`with_convention_entry`), at the destination Harbor derives."""
    source = EnvironmentPaths.for_os(task_os).artifacts_dir.as_posix()
    declared = with_convention_entry([], convention_source=source)[0]
    destination = artifact_host_path(Path("artifacts"), declared).as_posix()
    return _written(
        {
            "source": declared.source,
            "destination": destination,
            "type": "directory",
            "status": status,
            "service": None,
            "exclude": declared.exclude,
            "provenance": PROVENANCE_VERSION,
        }
    )


def copy_row(status: str, service: str | None = None) -> dict[str, Any]:
    """One `/app` row as Harbor's `ArtifactManifest.to_json_data` writes it."""
    return _written(
        {
            "source": "/app",
            "destination": "artifacts/app",
            "type": "directory",
            "status": status,
            "service": service,
            "exclude": ["node_modules", "__pycache__"],
            "provenance": PROVENANCE_VERSION,
        }
    )
