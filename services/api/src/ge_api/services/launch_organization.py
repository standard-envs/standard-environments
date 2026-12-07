"""Organization attribution for launches derived from an existing run."""

from typing import Protocol
from uuid import UUID


class LaunchSource(Protocol):
    """The stored ownership and billing organization of a source launch."""

    @property
    def submitted_by(self) -> str | None:
        """The submitter recorded on the source."""
        ...

    @property
    def organization_id(self) -> UUID | None:
        """The organization recorded on the source."""
        ...


def retry_organization(source: LaunchSource, submitted_by: str | None) -> UUID | None:
    """Keep the source organization only when the new row has its submitter."""
    return source.organization_id if source.submitted_by == submitted_by else None
