from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

type AuthoringErrorCode = Literal[
    "authoring_not_found",
    "authoring_conflict",
    "revision_conflict",
    "authoring_validation",
    "request_validation",
    "layered_authoring_unavailable",
]


class AuthenticationErrorRead(BaseModel):
    detail: str


class AuthoringRevisionRead(BaseModel):
    revision_id: UUID
    sequence: int
    manifest_digest: str
    harbor_digest: str


class AuthoringDraftRead(BaseModel):
    draft_id: UUID
    base_task_id: UUID | None
    org: str
    name: str
    current: AuthoringRevisionRead


class AuthoringTreeEntryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    path: str
    directory: bool
    digest: str | None
    size_bytes: int | None


class AuthoringTreeRead(BaseModel):
    entries: list[AuthoringTreeEntryRead]
    total: int
    limit: int
    offset: int


class AuthoringFileRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    revision_id: UUID
    path: str
    content: str


class AuthoringFileWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision_id: UUID
    content: str


class NewAuthoringDraftCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    description: str = Field(default="", max_length=10_000)


class AuthoringErrorRead(BaseModel):
    code: AuthoringErrorCode
    detail: str
    current_revision_id: UUID | None = None
