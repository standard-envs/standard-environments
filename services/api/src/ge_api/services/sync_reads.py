"""Bounded replica authorization using the application's existing read policies."""

from collections import defaultdict
from typing import Literal
from uuid import UUID

import jwt
import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.comparison_contracts import ComparisonSelection
from ge_api.db.tables import Analysis, JobSubmission, RunGroup, Task, Trial
from ge_api.db.tables.sync_reads import SyncAuthorizationEpoch, SyncReadGrant
from ge_api.services import signed_tokens
from ge_api.services.analyses import (
    analysis_facts,
    index_analysis_files,
    may_read_analysis_metrics,
)
from ge_api.services.analyze_stats import zero_readable_boards
from ge_api.services.run_groups import _evidence_readable_group_ids
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.task_access import visible_to
from ge_api.services.task_tree import TaskTreeError
from ge_api.services.visibility import trial_readable_to
from ge_api.settings import ApiSettings
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage

TOKEN_AUDIENCE = "ge-zero"
TOKEN_ISSUER = signed_tokens.ISSUER
TOKEN_SECONDS = 300
ResourceKind = Literal[
    "task",
    "trial",
    "job",
    "run_group",
    "analysis",
    "analysis_evidence",
    "analyze_board",
]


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
    secret = settings.zero_signing_secret if settings.zero_enabled else None
    return signed_tokens.signing_key(
        secret,
        unset="replicated reads are not enabled",
        short="replicated read signing key is not configured",
    )


def issue_token(principal: Principal, settings: ApiSettings) -> dict[str, str | int]:
    """Mint a short-lived read-only token with no provider credentials or roles."""
    return signed_tokens.mint(
        principal.user_id, TOKEN_AUDIENCE, TOKEN_SECONDS, signing_key(settings)
    )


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
    storage: ObjectStorage,
) -> list[SyncResource]:
    """Authorize by kind in bounded queries and publish only live allowed grants."""
    requested: dict[ResourceKind, set[UUID]] = defaultdict(set)
    for resource in resources:
        # An evidence grant is decided with its analysis's read grant, never alone.
        asked = "analysis" if resource.kind == "analysis_evidence" else resource.kind
        requested[asked].add(resource.id)
    decided: dict[ResourceKind, set[UUID]] = {}
    if "analysis" in requested:
        decided["analysis"], decided["analysis_evidence"] = await _analysis_grants(
            session, storage, principal, requested["analysis"]
        )
        requested["analysis_evidence"] = requested["analysis"]
    if "analyze_board" in requested:
        decided["analyze_board"] = await zero_readable_boards(
            session, principal, requested["analyze_board"]
        )
    allowed: list[SyncResource] = []
    policies = {
        "task": (Task.task_id, visible_to(principal)),
        "trial": (Trial.trial_id, trial_readable_to(principal)),
        "job": (JobSubmission.job_id, job_visible_to(principal)),
    }
    for kind, ids in sorted(requested.items()):
        if kind in decided:
            readable = decided[kind]
        elif kind == "run_group":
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


async def _analysis_grants(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    ids: set[UUID],
) -> tuple[set[UUID], set[UUID]]:
    """The ready analyses *principal* may read and those whose evidence it may read;
    a readable analysis filed before file rows existed is indexed here."""
    # Ready only: staging can make a queued analysis owner-only without moving the
    # epoch; a ready one's policy columns no longer change (review, 2026-10-21).
    rows = list(
        await session.scalars(
            sa.select(Analysis).where(
                Analysis.analysis_id.in_(ids), Analysis.status == AnalysisStatus.READY
            )
        )
    )
    facts = await analysis_facts(session, rows, principal)
    readable = []
    for row in rows:
        if row.analysis_id not in facts.readable:
            continue
        try:
            await index_analysis_files(session, storage, row)
        except TaskTreeError:
            continue  # REST answers an analysis whose manifest cannot be read
        readable.append(row)
    return (
        {row.analysis_id for row in readable},
        {
            row.analysis_id
            for row in readable
            if may_read_analysis_metrics(row, principal)
        },
    )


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
