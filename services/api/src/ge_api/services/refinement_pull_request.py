"""Whether a round's pull request is open, merged or closed: asked of GitHub each time a
page asks, and stored nowhere (ADR-0086)."""

from __future__ import annotations

import logging
import re
from typing import Any, Literal, cast
from uuid import UUID

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import RefinementRound, RepoSource
from ge_api.services.repo_sources import SourceUnavailable, authorize_source_access
from ge_core.github_app import (
    GithubApp,
    GithubInstallationGone,
    GithubRepositoryUnavailable,
)

logger = logging.getLogger(__name__)

PullState = Literal["open", "merged", "closed", "unknown"]

#: A pull request's address as GitHub writes it; nothing else is asked about.
_PULL = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)"
)


def _opened(document: dict[str, Any], round_id: str) -> tuple[str, int] | None:
    """The repository and number of the pull request the round's record says it
    opened."""
    for record in document.get("pull_requests", []):
        if record["round"] == round_id and record["state"] == "opened":
            link = _PULL.fullmatch(record["url"] or "")
            return (link[1], int(link[2])) if link else None
    return None


async def pull_request_state(
    session: AsyncSession,
    github: GithubApp | None,
    workflow_id: UUID,
    document: dict[str, Any],
    round_id: str,
) -> PullState:
    """How GitHub says that pull request stands now, or `unknown`. Its repository is one
    a round of *workflow_id* worked on, whatever the workflow links to today."""
    opened = _opened(document, round_id)
    if github is None or opened is None:
        return "unknown"
    full_name, number = opened
    source = await session.scalar(
        sa.select(RepoSource)
        .join(RefinementRound, RefinementRound.source_id == RepoSource.source_id)
        .where(
            RefinementRound.workflow_id == workflow_id,
            sa.func.lower(RefinementRound.full_name) == full_name.lower(),
        )
        .order_by(RefinementRound.created_at.desc())
        .limit(1)
    )
    # No connection is held while GitHub answers.
    await session.commit()
    if source is None:
        return "unknown"
    try:
        _, repository = await authorize_source_access(source, github)
        token = await github.pull_only_token(
            source.installation_id, source.github_repo_id
        )
        pull = await github.pull(token, repository.full_name, number)
    except (
        SourceUnavailable,
        GithubInstallationGone,
        GithubRepositoryUnavailable,
        httpx.HTTPError,
    ) as exc:
        # The kind alone: GitHub's own words can name a repository or an address.
        logger.warning(
            "pull request state unknown workflow=%s: %s",
            workflow_id,
            type(exc).__name__,
        )
        return "unknown"
    return "merged" if pull.merged else cast(PullState, pull.state)
