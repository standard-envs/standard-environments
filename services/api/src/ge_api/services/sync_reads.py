"""The replica token Zero checks, and the read rule a live subject names by id: Zero
itself filters by each viewer's stored permission list and asks this module nothing."""

from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, RunGroup, Trial, User
from ge_api.services import signed_tokens
from ge_api.services.run_groups import evidence_readable_group_ids
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.visibility import trial_readable_to
from ge_api.settings import ApiSettings
from ge_core.ports.identity import Principal

TOKEN_AUDIENCE = "ge-zero"
TOKEN_ISSUER = signed_tokens.ISSUER
TOKEN_SECONDS = 300
ResourceKind = Literal["trial", "job", "run_group"]


class SyncResource(BaseModel):
    """One resource a live subject names by its id."""

    kind: ResourceKind
    id: UUID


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


async def permissions_generation(session: AsyncSession, user_id: str) -> int:
    """The generation of the account's stored permission list, 0 for an id with no
    account row; a transform under a token minted now reads a list at least this new."""
    stored = sa.select(User.permissions_generation).where(User.user_id == user_id)
    return (await session.execute(stored)).scalar_one_or_none() or 0


@dataclass(frozen=True)
class ReadKind:
    """One kind a live subject names: the kinds decided for its ids, and the loader
    that returns the ids the viewer may read per kind. The next kind is one row."""

    asked: ResourceKind
    kinds: tuple[ResourceKind, ...]
    load: Callable[
        [AsyncSession, Principal, set[UUID]],
        Awaitable[dict[ResourceKind, set[UUID]]],
    ]


def _policy_loader(
    kind: ResourceKind, column: Any, predicate: Callable[[Principal], Any]
) -> Callable[..., Awaitable[dict[ResourceKind, set[UUID]]]]:
    """A loader for a kind whose rule is one row predicate over its id column."""

    async def load(
        session: AsyncSession,
        principal: Principal,
        ids: set[UUID],
    ) -> dict[ResourceKind, set[UUID]]:
        """The ids whose row passes the predicate for this viewer."""
        found = await session.scalars(
            sa.select(column).where(column.in_(ids), predicate(principal))
        )
        return {kind: set(found)}

    return load


async def _run_group_loader(
    session: AsyncSession,
    principal: Principal,
    ids: set[UUID],
) -> dict[ResourceKind, set[UUID]]:
    """The run groups the viewer may read, by the run rule."""
    groups = list(
        await session.scalars(sa.select(RunGroup).where(RunGroup.group_id.in_(ids)))
    )
    return {"run_group": await evidence_readable_group_ids(session, groups, principal)}


READ_KINDS: tuple[ReadKind, ...] = (
    ReadKind(
        "trial",
        ("trial",),
        _policy_loader("trial", Trial.trial_id, trial_readable_to),
    ),
    ReadKind(
        "job",
        ("job",),
        _policy_loader("job", JobSubmission.job_id, job_visible_to),
    ),
    ReadKind("run_group", ("run_group",), _run_group_loader),
)


async def readable_resources(
    session: AsyncSession,
    principal: Principal,
    resources: list[SyncResource],
    kinds: tuple[ReadKind, ...] = READ_KINDS,
) -> list[SyncResource]:
    """The resources the viewer may read now, by each kind's own rule."""
    requested: dict[ResourceKind, set[UUID]] = defaultdict(set)
    for resource in resources:
        requested[resource.kind].add(resource.id)
    allowed: list[SyncResource] = []
    for row in kinds:
        ids = requested.get(row.asked)
        if not ids:
            continue
        decided = await row.load(session, principal, ids)
        for kind in row.kinds:
            allowed.extend(
                SyncResource(kind=kind, id=i) for i in sorted(decided.get(kind, ()))
            )
    return allowed
