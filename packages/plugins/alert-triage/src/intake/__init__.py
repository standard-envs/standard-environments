"""Alert triage's intake: a Gmail push notice becomes the verified alerts that start runs."""

from .ingest import ingest

__all__ = ["ingest"]
