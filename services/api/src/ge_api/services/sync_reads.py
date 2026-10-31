"""Zero's permission endpoint: which resources and stored pages a viewer may read now,
decided by the application's own read policies and written nowhere."""

from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

import jwt
import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import (
    Analysis,
    AnalysisFile,
    Campaign,
    CustomBenchmark,
    JobSubmission,
    RunGroup,
    RunGroupTask,
    Task,
    Trial,
)
from ge_api.db.tables.human_reviews import HumanReviewCollection, HumanReviewSample
from ge_api.services import signed_tokens
from ge_api.services.analyses import (
    analysis_facts,
    may_read_analysis_metrics,
)
from ge_api.services.analyze_stats import (
    start_marked,
    start_marked_pages,
    zero_readable_boards,
)
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound, load_owned
from ge_api.services.human_review_access import _current_collections
from ge_api.services.run_groups import _evidence_readable_group_ids
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.stored_leaderboard import PageRequest, allowed_page_ids
from ge_api.services.task_access import benchmark_grant, visible_to
from ge_api.services.visibility import (
    campaign_readable,
    trial_readable_to,
    trial_visible_to,
)
from ge_api.settings import ApiSettings
from ge_core.ports.identity import Principal

TOKEN_AUDIENCE = "ge-zero"
TOKEN_ISSUER = signed_tokens.ISSUER
TOKEN_SECONDS = 300
ResourceKind = Literal[
    "task",
    "trial",
    "job",
    "run_group",
    "run_group_review",
    "analysis",
    "analysis_evidence",
    "analyze_board",
    "campaign",
]


class SyncResource(BaseModel):
    """One opaque resource selected by a visible page or viewport."""

    kind: ResourceKind
    id: UUID


class PageSelection(BaseModel):
    """A stored leaderboard page a viewer asks to read: the benchmark, and a group and
    partition (the first group and its default partition when none)."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid"
    )
    benchmark_id: UUID
    group_id: UUID | None = None
    partition_id: str | None = Field(default=None, max_length=256)

    def key(self) -> dict[str, str | None]:
        """The selection as the endpoint answers it, so Zero can match it back."""
        return {
            "benchmarkId": str(self.benchmark_id),
            "groupId": str(self.group_id) if self.group_id else None,
            "partitionId": self.partition_id,
        }


class SyncAuthorizationRequest(BaseModel):
    """A bounded set; empty requests still revalidate the caller's identity."""

    resources: list[SyncResource] = Field(default_factory=list, max_length=100)
    pages: list[PageSelection] = Field(default_factory=list, max_length=8)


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


@dataclass(frozen=True)
class ReadKind:
    """One kind Zero serves: the kinds decided for its ids, and the loader that
    returns the ids the viewer may read per kind. The next kind is one row."""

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
    readable = await _evidence_readable_group_ids(session, groups, principal)
    return {
        "run_group": readable,
        "run_group_review": await _review_group_ids(session, principal, readable),
    }


async def _review_group_ids(
    session: AsyncSession, principal: Principal, group_ids: set[UUID]
) -> set[UUID]:
    """Batch the review API's benchmark, frozen-task and current sample grants."""
    if not group_ids:
        return set()
    current = _current_collections()
    tasks = (
        sa.select(Task.task_id)
        .join(RunGroupTask, RunGroupTask.task_id == Task.task_id)
        .where(RunGroupTask.group_id == RunGroup.group_id)
    )
    benchmark = sa.exists().where(
        CustomBenchmark.benchmark_id == RunGroup.custom_benchmark_id,
        sa.or_(
            CustomBenchmark.owner_id == principal.user_id,
            benchmark_grant(principal, CustomBenchmark.benchmark_id),
        ),
    )
    invisible_samples = (
        sa.select(HumanReviewSample.sample_id)
        .join(
            HumanReviewCollection,
            HumanReviewCollection.collection_id == HumanReviewSample.collection_id,
        )
        .where(
            HumanReviewCollection.group_id == RunGroup.group_id,
            HumanReviewCollection.collection_id.in_(sa.select(current.c.collection_id)),
            ~sa.select(Trial.trial_id)
            .where(
                Trial.trial_id == HumanReviewSample.trial_id,
                trial_visible_to(principal),
            )
            .correlate(HumanReviewSample)
            .exists(),
        )
        .exists()
    )
    return set(
        await session.scalars(
            sa.select(RunGroup.group_id).where(
                RunGroup.group_id.in_(group_ids),
                sa.or_(RunGroup.custom_benchmark_id.is_(None), benchmark),
                tasks.exists(),
                ~tasks.where(~visible_to(principal)).exists(),
                ~invisible_samples,
            )
        )
    )


async def _analysis_loader(
    session: AsyncSession,
    principal: Principal,
    ids: set[UUID],
) -> dict[ResourceKind, set[UUID]]:
    """The analyses the viewer may read, and those whose evidence they may read."""
    readable, evidence = await _analysis_grants(session, principal, ids)
    return {"analysis": readable, "analysis_evidence": evidence}


async def _board_loader(
    session: AsyncSession,
    principal: Principal,
    ids: set[UUID],
) -> dict[ResourceKind, set[UUID]]:
    """The stored Analyze boards Zero may serve the viewer, by the board read's rule."""
    return {"analyze_board": await zero_readable_boards(session, principal, ids)}


READ_KINDS: tuple[ReadKind, ...] = (
    ReadKind("task", ("task",), _policy_loader("task", Task.task_id, visible_to)),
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
    ReadKind("run_group", ("run_group", "run_group_review"), _run_group_loader),
    ReadKind("analysis", ("analysis", "analysis_evidence"), _analysis_loader),
    ReadKind("analyze_board", ("analyze_board",), _board_loader),
    ReadKind(
        "campaign",
        ("campaign",),
        _policy_loader(
            "campaign", Campaign.campaign_id, lambda _viewer: campaign_readable()
        ),
    ),
)


async def readable_resources(
    session: AsyncSession,
    principal: Principal,
    resources: list[SyncResource],
    kinds: tuple[ReadKind, ...] = READ_KINDS,
) -> list[SyncResource]:
    """The resources the viewer may read now, by each kind's own rule. Nothing is
    written to Postgres; a marked board on a screen asks for a rebuild."""
    requested: dict[ResourceKind, set[UUID]] = defaultdict(set)
    for resource in resources:
        # Derived evidence kinds are decided with their parent resource.
        asked = next(row.asked for row in kinds if resource.kind in row.kinds)
        requested[asked].add(resource.id)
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
    # A board on a screen with a mark asks for its owner's rebuild: the next pass
    # asks again if this start was lost, and a running rebuild joins the ask.
    await start_marked(session, [r.id for r in allowed if r.kind == "analyze_board"])
    return allowed


async def readable_pages(
    session: AsyncSession, principal: Principal, pages: list[PageSelection]
) -> list[dict[str, str | None]]:
    """The stored leaderboard pages the viewer may read: the id of each requested page
    when the viewer sees everything it covers, else nothing."""
    allowed: list[dict[str, str | None]] = []
    for selection in pages:
        try:
            benchmark = await load_owned(
                session, principal, selection.benchmark_id, edit=False
            )
        except CustomBenchmarkNotFound:
            continue
        if benchmark.deletion_started_at is not None:
            continue
        ids = await allowed_page_ids(
            session,
            principal,
            benchmark,
            PageRequest(selection.group_id, selection.partition_id),
        )
        allowed.extend({**selection.key(), "page_id": str(i)} for i in ids)
    await start_marked_pages(
        session, [UUID(page["page_id"]) for page in allowed if page["page_id"]]
    )
    return allowed


async def _analysis_grants(
    session: AsyncSession,
    principal: Principal,
    ids: set[UUID],
) -> tuple[set[UUID], set[UUID]]:
    """The ready, already-indexed analyses *principal* may read and those whose evidence
    it may read; an unindexed one is read over REST, which indexes it."""
    # Ready only: staging can make a queued analysis owner-only without moving the
    # epoch; a ready one's policy columns no longer change (review, 2026-10-21).
    rows = list(
        await session.scalars(
            sa.select(Analysis).where(
                Analysis.analysis_id.in_(ids),
                Analysis.status == AnalysisStatus.READY,
                sa.exists().where(AnalysisFile.analysis_id == Analysis.analysis_id),
            )
        )
    )
    facts = await analysis_facts(session, rows, principal)
    readable = [row for row in rows if row.analysis_id in facts.readable]
    return (
        {row.analysis_id for row in readable},
        {
            row.analysis_id
            for row in readable
            if may_read_analysis_metrics(row, principal)
        },
    )
