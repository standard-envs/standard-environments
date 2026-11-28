"""Zero's permission endpoint: which resources and stored pages a viewer may read now,
decided by the application's own read policies and written nowhere."""

from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

import jwt
import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.alias_generators import to_camel
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import (
    Analysis,
    AnalysisFile,
    AnalyzeDatasetModelStats,
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    AnalyzeModelStats,
    Campaign,
    CustomBenchmark,
    JobSubmission,
    RunGroup,
    Task,
    Trial,
)
from ge_api.schemas import require_one_task_source
from ge_api.services import signed_tokens
from ge_api.services.analyses import (
    analysis_facts,
    may_read_analysis_metrics,
)
from ge_api.services.analyze_stats import zero_readable_boards
from ge_api.services.benchmark_access import benchmark_access
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound, load_owned
from ge_api.services.dataset_groups import readable_group
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.improvement_issues import readable_issue_ids
from ge_api.services.leaderboard_model_groups import allowed_setup_page_ids
from ge_api.services.run_group_visibility import (
    group_list_visibility,
    group_trial_data_readable_to,
)
from ge_api.services.run_groups import evidence_readable_group_ids
from ge_api.services.run_visibility import (
    job_visible_to,
    run_floors,
    viewer_run_grants,
    viewer_run_keys,
    withheld_runs,
)
from ge_api.services.stored_leaderboard import (
    PageRequest,
    allowed_dataset_page_ids,
    allowed_page_ids,
)
from ge_api.services.task_access import visible_to
from ge_api.services.visibility import campaign_readable, trial_readable_to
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
    "run_group_list",
    "own_run_group_list",
    "run_group_withheld",
    "analysis",
    "analysis_evidence",
    "analyze_board",
    "campaign",
    "improvement_issue",
    "run_extra",
    "run_preference_source",
    "run_benchmark_filter",
    "run_withheld",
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
    include_board: bool = False

    def key(self) -> dict[str, str | None]:
        """The selection as the endpoint answers it, so Zero can match it back."""
        return {
            "benchmarkId": str(self.benchmark_id),
            "groupId": str(self.group_id) if self.group_id else None,
            "partitionId": self.partition_id,
        }


class DatasetPageSelection(BaseModel):
    """A dataset group's stored page a viewer asks to read; a dataset page always names
    its group, as its REST read does."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid"
    )
    dataset_id: UUID
    group_id: UUID
    partition_id: str | None = Field(default=None, max_length=256)
    include_board: bool = False

    def key(self) -> dict[str, str | None]:
        """The selection as the endpoint answers it, so Zero can match it back."""
        return {
            "datasetId": str(self.dataset_id),
            "groupId": str(self.group_id),
            "partitionId": self.partition_id,
        }


class ModelPageSelection(BaseModel):
    """A model setup's stored page a viewer asks to read, with the owner kind whose
    table stores it."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid"
    )
    settings_id: UUID
    owner: Literal["benchmark", "dataset"]
    include_board: bool = False

    def key(self) -> dict[str, str | None]:
        """The selection as the endpoint answers it, so Zero can match it back."""
        return {"settingsId": str(self.settings_id), "owner": self.owner}


class GroupListSelection(BaseModel):
    """A source whose run group list a viewer asks to read: exactly one of a dataset
    and a custom benchmark, and `own` to read only the viewer's own groups of it."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid"
    )
    dataset_id: UUID | None = None
    custom_benchmark_id: UUID | None = None
    own: bool = False

    @model_validator(mode="after")
    def _one_source(self) -> "GroupListSelection":
        """Refuse a selection naming both sources or neither, as the REST list does."""
        require_one_task_source(self.dataset_id, self.custom_benchmark_id)
        return self


class RunListSelection(BaseModel):
    """A runs query a viewer asks to read, with the custom benchmark it filters to when
    it names one."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid"
    )
    custom_benchmark_id: UUID | None = None


class SyncAuthorizationRequest(BaseModel):
    """A bounded set; empty requests still revalidate the caller's identity."""

    resources: list[SyncResource] = Field(default_factory=list, max_length=100)
    pages: list[PageSelection | DatasetPageSelection | ModelPageSelection] = Field(
        default_factory=list, max_length=8
    )
    # At most 100: a Zero request names no more queries (`wireRequest`, handler.ts),
    # so a longer list came straight here (review finding, PR 1567; principal's yes).
    group_lists: list[GroupListSelection] = Field(default_factory=list, max_length=100)
    # Review finding (no maximum, unlike `group_lists`) does not hold: Code rule 12
    # allows no cap without a dated incident, and a Zero request names at most 100
    # queries (`wireRequest`, handler.ts), so the list is bounded before it arrives.
    run_lists: list[RunListSelection] = Field(default_factory=list)


def zero_millis(at: datetime) -> float:
    """The lower of zero-cache's two `computedAt` decodings of *at*: text replication's
    `timestampToFpMillis` and initial copy's binary `decodeTimestamp`, an ulp apart."""
    micros = (at - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1)
    text = float(micros // 1000) + float(micros % 1000 * 1000) * 1e-6
    since_2000 = micros - 946_684_800_000_000
    return min(text, float(since_2000) / 1e3 + 946_684_800_000.0)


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
    return {"run_group": await evidence_readable_group_ids(session, groups, principal)}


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


async def _issue_loader(
    session: AsyncSession,
    principal: Principal,
    ids: set[UUID],
) -> dict[ResourceKind, set[UUID]]:
    """The issues whose raising report the viewer may read."""
    return {"improvement_issue": await readable_issue_ids(session, principal, ids)}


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
    ReadKind("run_group", ("run_group",), _run_group_loader),
    ReadKind("analysis", ("analysis", "analysis_evidence"), _analysis_loader),
    ReadKind("analyze_board", ("analyze_board",), _board_loader),
    ReadKind("improvement_issue", ("improvement_issue",), _issue_loader),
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
    written to Postgres and no rebuild asked for: the write that marked a board did."""
    requested: dict[ResourceKind, set[UUID]] = defaultdict(set)
    for resource in resources:
        # An evidence id is decided with its analysis, never alone.
        asked = "analysis" if resource.kind == "analysis_evidence" else resource.kind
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
    return allowed


async def readable_group_lists(
    session: AsyncSession,
    principal: Principal,
    lists: list[GroupListSelection],
    *,
    withheld_sources: dict[UUID, UUID] | None = None,
) -> list[SyncResource]:
    """Grant readable groups in one query and record withheld full-list sources
    when the wire response needs them."""
    asked = {(s.dataset_id or s.custom_benchmark_id, s.own) for s in lists}
    sources = {source for source, _own in asked}
    if not sources:
        return []
    rows = await session.execute(
        sa.select(
            RunGroup.group_id,
            sa.func.coalesce(RunGroup.dataset_id, RunGroup.custom_benchmark_id),
            RunGroup.submitted_by == principal.user_id,
            group_trial_data_readable_to(principal),
        ).where(
            sa.or_(
                RunGroup.dataset_id.in_(sources),
                RunGroup.custom_benchmark_id.in_(sources),
            ),
            *group_list_visibility(principal),
        )
    )
    allowed: list[SyncResource] = []
    for group_id, source, mine, trial_data_readable in rows:
        full_list = (source, False) in asked
        if not trial_data_readable:
            allowed.append(SyncResource(kind="run_group_withheld", id=group_id))
            if full_list and withheld_sources is not None:
                withheld_sources[group_id] = source
        if full_list:
            allowed.append(SyncResource(kind="run_group_list", id=group_id))
        if mine and (source, True) in asked:
            allowed.append(SyncResource(kind="own_run_group_list", id=group_id))
    return allowed


async def readable_run_lists(
    session: AsyncSession,
    principal: Principal,
    lists: list[RunListSelection],
) -> tuple[list[str], list[SyncResource]]:
    """The viewer's run keys, the live-shared runs beyond them, the runs withheld on
    either path until their pass (`withheld_runs`) and each benchmark REST finds."""
    if not lists:
        return [], []
    keys = await viewer_run_keys(session, principal)
    extras, preference_keys = await viewer_run_grants(session, principal)
    # Review finding (CWE-200, withheld ids reach a stranger) does not hold:
    # `withheld_runs` names only a run holding one of this caller's keys or its live
    # share, one it read at the last pass; held by the `_answer_ids` tests.
    withheld = sorted(
        await session.scalars(withheld_runs(principal, keys, extras, preference_keys))
    )
    named = {s.custom_benchmark_id for s in lists if s.custom_benchmark_id is not None}
    filters: list[UUID] = []
    if named:
        filters = list(
            await session.scalars(
                sa.select(CustomBenchmark.benchmark_id)
                .where(
                    CustomBenchmark.benchmark_id.in_(named),
                    benchmark_access(principal, edit=False),
                )
                .order_by(CustomBenchmark.benchmark_id)
            )
        )
    return keys, [
        *(SyncResource(kind="run_extra", id=i) for i in extras),
        *(
            SyncResource(kind="run_preference_source", id=UUID(key[5:]))
            for key in preference_keys
        ),
        *(SyncResource(kind="run_benchmark_filter", id=b) for b in filters),
        *(SyncResource(kind="run_withheld", id=i) for i in withheld),
    ]


async def _page_grants(
    session: AsyncSession,
    selection: PageSelection | DatasetPageSelection | ModelPageSelection,
    ids: list[UUID],
) -> list[dict[str, str | None]]:
    """Attach board ids only to the exact authorized selection and page version."""
    if not selection.include_board:
        return [{**selection.key(), "page_id": str(i)} for i in ids]
    if not ids:
        return []
    table: Any
    if isinstance(selection, ModelPageSelection):
        table = (
            AnalyzeModelStats
            if selection.owner == "benchmark"
            else AnalyzeDatasetModelStats
        )
        filters = [table.settings_id == selection.settings_id]
    elif isinstance(selection, DatasetPageSelection):
        table = AnalyzeDatasetStats
        filters = [
            table.dataset_id == selection.dataset_id,
            table.group_id == selection.group_id,
        ]
        if selection.partition_id:
            filters.append(table.partition_id == selection.partition_id)
    else:
        table = AnalyzeGroupStats
        filters = [table.benchmark_id == selection.benchmark_id]
        filters.append(
            table.group_id == selection.group_id
            if selection.group_id
            else table.group_position == 0
        )
        filters.append(
            table.partition_id == selection.partition_id
            if selection.partition_id
            else table.is_default.is_(True)
        )
    rows = await session.execute(
        sa.select(table.page_id, table.board_id).where(table.page_id.in_(ids), *filters)
    )
    return [
        {**selection.key(), "page_id": str(page), "board_id": str(board)}
        for page, board in rows
    ]


async def readable_pages(
    session: AsyncSession,
    principal: Principal,
    pages: list[PageSelection | DatasetPageSelection | ModelPageSelection],
) -> list[dict[str, str | None]]:
    """The stored leaderboard pages the viewer may read: the id of each requested page
    when the viewer sees everything it covers, else nothing."""
    allowed: list[dict[str, str | None]] = []
    # Review finding (PR 1382, serial reads per page) has no measurement behind it:
    # Standard's pages take this same loop, and a request names at most eight pages.
    for selection in pages:
        if isinstance(selection, ModelPageSelection):
            ids = await allowed_setup_page_ids(
                session, principal, selection.settings_id, selection.owner
            )
            allowed.extend(await _page_grants(session, selection, ids))
            continue
        if isinstance(selection, DatasetPageSelection):
            # Another user's custom group is not found, as `dataset_group_page` answers.
            if await readable_group(
                session, selection.dataset_id, principal, selection.group_id
            ):
                ids = await allowed_dataset_page_ids(
                    session,
                    principal,
                    selection.dataset_id,
                    selection.group_id,
                    selection.partition_id,
                )
                allowed.extend(await _page_grants(session, selection, ids))
            continue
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
        allowed.extend(await _page_grants(session, selection, ids))
    return allowed


async def authorize(
    session: AsyncSession, subject: str, body: SyncAuthorizationRequest
) -> dict[str, Any] | None:
    """What *subject* may read now of what *body* asks, or None for an identity no
    longer active. The principal is read without locks: this writes nothing, and the
    next re-check sees a tombstone that lands meanwhile."""
    principal = await DatabasePrincipalRepository.read_principal(session, subject)
    if principal is None:
        return None
    allowed = await readable_resources(session, principal, body.resources)
    withheld_sources: dict[UUID, UUID] = {}
    allowed += await readable_group_lists(
        session, principal, body.group_lists, withheld_sources=withheld_sources
    )
    run_keys, run_resources = await readable_run_lists(
        session, principal, body.run_lists
    )
    allowed += run_resources
    grants = []
    for resource in allowed:
        grant = resource.model_dump(mode="json")
        if resource.kind == "run_group_withheld" and resource.id in withheld_sources:
            grant["source_id"] = str(withheld_sources[resource.id])
        grants.append(grant)
    answer: dict[str, Any] = {
        "user_id": principal.user_id,
        "allowed": grants,
        "pages": await readable_pages(session, principal, body.pages),
    }
    # Keys ride only with a runs ask, so every other caller's answer keeps its shape.
    if body.run_lists:
        answer["run_keys"] = run_keys
        live = [r.id for r in run_resources if r.kind == "run_extra"]
        # At most Zero's `computedAt` for the same instant, and above any earlier one.
        answer["run_floors"] = [
            {"id": str(job_id), "at": zero_millis(at)}
            for job_id, at in await session.execute(run_floors(run_keys, live))
        ]
    return answer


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
