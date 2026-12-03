"""Artifacts-manifest rows from Harbor's own writer, for the collection tests."""

from __future__ import annotations

from typing import Any

from harbor.models.trial.artifact_manifest import (
    PROVENANCE_VERSION,
    ArtifactManifest,
    ArtifactManifestEntry,
)


def copy_row(status: str, service: str | None = None) -> dict[str, Any]:
    """One `/app` row as Harbor's `ArtifactManifest.to_json_data` writes it."""
    entry = ArtifactManifestEntry.model_validate(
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
    return ArtifactManifest(entries=[entry]).to_json_data()[0]
