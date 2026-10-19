"""Bounded replica authorization using the application's existing read policies."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

import jwt
import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, RunGroup, Task, Trial
from ge_api.db.tables.sync_reads import SyncAuthorizationEpoch, SyncReadGrant
from ge_api.services.comparison_reads import ComparisonSelection
from ge_api.services.run_groups import _evidence_readable_group_ids
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.task_access import visible_to
from ge_api.services.visibility import trial_readable_to
from ge_api.settings import ApiSettings
from ge_core.ports.identity import Principal

TOKEN_AUDIENCE = "ge-zero"
TOKEN_ISSUER = "ge-api"
TOKEN_SECONDS = 300
ResourceKind = Literal["task", "trial", "job", "run_group"]


class SyncResource(BaseModel):
    """One opaque resource selected by a visible page or viewport."""

    kind: ResourceKind
    id: UUID


class SyncAuthorizationRequest(BaseModel):
    """A bounded set; empty requests still revalidate the caller's identity."""

    resources: list[SyncResource] = Field(default_factory=list, max_length=100)
    comparisons: list[ComparisonSelection] = Field(default_factory=list, max_length=8)


def signing_key(settings: ApiSettings) -> str:
    """Refuse the optional pilot unless a dedicated signing key is configured."""
    secret = settings.zero_signing_secret
    if not settings.zero_enabled or secret is None:
        raise HTTPException(503, "replicated reads are not enabled")
    key = secret.get_secret_value()
    if len(key.encode()) < 32:
        raise HTTPException(503, "replicated read signing key is not configured")
    return key


def issue_token(principal: Principal, settings: ApiSettings) -> dict[str, str | int]:
    """Mint a short-lived read-only token with no provider credentials or roles."""
    now = datetime.now(UTC)
    expires = now + timedelta(seconds=TOKEN_SECONDS)
    token = jwt.encode(
        {
            "sub": principal.user_id,
            "aud": TOKEN_AUDIENCE,
            "iss": TOKEN_ISSUER,
            "iat": now,
            "exp": expires,
            "jti": str(uuid4()),
        },
        signing_key(settings),
        algorithm="HS256",
    )
    return {"token": token, "expires_at": int(expires.timestamp())}


def token_subject(authorization: str, settings: ApiSettings) -> str:
    """Accept only dedicated, signed, unexpired replica tokens."""
    key = signing_key(settings)
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "a replicated read token is required")
    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=["HS256"],
            audience=TOKEN_AUDIENCE,
            issuer=TOKEN_ISSUER,
            options={"require": ["sub", "exp", "iat", "jti"]},
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(401, "invalid replicated read token") from exc
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject:
        raise HTTPException(401, "invalid replicated read identity")
    return subject


async def grant_resources(
    session: AsyncSession,
    principal: Principal,
    resources: list[SyncResource],
    epoch: int,
) -> list[SyncResource]:
    """Authorize by kind in bounded queries and publish only live allowed grants."""
    requested: dict[ResourceKind, set[UUID]] = defaultdict(set)
    for resource in resources:
        requested[resource.kind].add(resource.id)
    allowed: list[SyncResource] = []
    policies = {
        "task": (Task.task_id, visible_to(principal)),
        "trial": (Trial.trial_id, trial_readable_to(principal)),
        "job": (JobSubmission.job_id, job_visible_to(principal)),
    }
    for kind, ids in sorted(requested.items()):
        if kind == "run_group":
            groups = list(
                await session.scalars(
                    sa.select(RunGroup).where(RunGroup.group_id.in_(ids))
                )
            )
            readable = await _evidence_readable_group_ids(session, groups, principal)
        else:
            column, predicate = policies[kind]
            readable = set(
                await session.scalars(
                    sa.select(column).where(column.in_(ids), predicate)
                )
            )
        for resource_id in sorted(readable):
            allowed.append(SyncResource(kind=kind, id=resource_id))
        await session.execute(
            sa.delete(SyncReadGrant).where(
                SyncReadGrant.user_id == principal.user_id,
                SyncReadGrant.resource_kind == kind,
                SyncReadGrant.resource_id.in_(ids - readable),
            )
        )
    if allowed:
        statement = insert(SyncReadGrant).values(
            [
                {
                    "user_id": principal.user_id,
                    "resource_kind": resource.kind,
                    "resource_id": resource.id,
                    "epoch": epoch,
                }
                for resource in allowed
            ]
        )
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["user_id", "resource_kind", "resource_id"],
                set_={"epoch": epoch},
            )
        )
    return allowed


async def authorization_epoch(session: AsyncSession, *, lock: bool = False) -> int:
    """Optionally hold off permission invalidation through grant commit."""
    query = sa.select(SyncAuthorizationEpoch.version).where(
        SyncAuthorizationEpoch.id == 1, SyncAuthorizationEpoch.enabled.is_(True)
    )
    if lock:
        query = query.with_for_update(read=True)
    epoch = await session.scalar(query)
    if epoch is None:
        raise HTTPException(503, "replicated read authorization is not activated")
    return epoch
