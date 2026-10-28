"""Comment storage uses the retained-evidence visibility rule."""

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Trial, TrialArtifactComment, User
from ge_api.services.trial_artifacts import trial_traces_visible_to
from ge_core.ports.identity import Principal
from ge_core.scrubber import scrub


class ArtifactCommentTarget(BaseModel):
    """The exact retained artifact to which a comment belongs."""

    artifact_name: str = Field(min_length=1, max_length=2048)
    archive_name: str | None = Field(default=None, min_length=1, max_length=2048)
    artifact_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class ArtifactCommentCreate(ArtifactCommentTarget):
    """One authenticated comment, optionally tied to a stable change ID."""

    change_id: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"
    )
    body: str = Field(min_length=1, max_length=4000)

    @field_validator("body")
    @classmethod
    def nonempty_body(cls, value: str) -> str:
        """Reject whitespace-only comments and trim surrounding whitespace."""
        if not value.strip():
            raise ValueError("Comment must contain text")
        return value.strip()


class ArtifactCommentRead(ArtifactCommentTarget):
    """A persisted comment with its author and creation time."""

    id: UUID
    trial_id: UUID
    change_id: str | None
    user_id: str
    author: str
    body: str
    created_at: datetime


async def require_comment_access(
    session: AsyncSession, principal: Principal, trial_id: UUID
) -> None:
    """Keep comments behind the same ACL as the trial's retained evidence."""
    visible = await session.scalar(
        sa.select(Trial.trial_id).where(
            Trial.trial_id == trial_id, trial_traces_visible_to(principal)
        )
    )
    if visible is None:
        raise HTTPException(404, "No visible trial")


async def list_comments(
    session: AsyncSession, trial_id: UUID, target: ArtifactCommentTarget
) -> list[ArtifactCommentRead]:
    """List only comments belonging to these exact artifact bytes and location."""
    rows = (
        await session.execute(
            sa.select(TrialArtifactComment, User.display_name)
            .join(User, User.user_id == TrialArtifactComment.user_id)
            .where(
                TrialArtifactComment.trial_id == trial_id,
                TrialArtifactComment.artifact_name == target.artifact_name,
                TrialArtifactComment.archive_name == target.archive_name,
                TrialArtifactComment.artifact_sha256 == target.artifact_sha256,
            )
            .order_by(TrialArtifactComment.created_at, TrialArtifactComment.id)
        )
    ).all()
    return [
        ArtifactCommentRead(
            **target.model_dump(),
            id=row.id,
            trial_id=row.trial_id,
            change_id=row.change_id,
            user_id=row.user_id,
            author=name or row.user_id,
            body=scrub(row.body),
            created_at=row.created_at,
        )
        for row, name in rows
    ]


async def add_comment(
    session: AsyncSession,
    principal: Principal,
    trial_id: UUID,
    request: ArtifactCommentCreate,
) -> ArtifactCommentRead:
    """Persist scrubbed text without changing its immutable artifact binding."""
    row = TrialArtifactComment(
        trial_id=trial_id,
        user_id=principal.user_id,
        **request.model_dump(exclude={"body"}),
        body=scrub(request.body),
    )
    session.add(row)
    await session.flush()
    name = await session.scalar(
        sa.select(User.display_name).where(User.user_id == principal.user_id)
    )
    return ArtifactCommentRead(
        **request.model_dump(exclude={"body"}),
        id=row.id,
        trial_id=trial_id,
        user_id=row.user_id,
        author=name or row.user_id,
        body=row.body,
        created_at=row.created_at,
    )
