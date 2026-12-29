"""Live changes: table triggers name what changed, and each open page's stream hears
only the subjects it subscribed to and may read."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, TypeGuard, get_args
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import text_array, uuid_array
from ge_api.db.tables import (
    Analysis,
    CompletedRound,
    CustomBenchmark,
    StoredDatasetRoundRow,
    StoredDatasetRounds,
    TraceFolder,
    TraceFolderShare,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.analyses import analysis_facts
from ge_api.services.dataset_leaderboard import unbuilt_boards_showing
from ge_api.services.sync_reads import ResourceKind, SyncResource, readable_resources

# This re-export lets workers import the channel without loading API read services;
# worker_wakes uses only stdlib and creates no task or connection at import time.
from ge_api.services.worker_wakes import LIVE_CHANNEL as LIVE_CHANNEL
from ge_api.services.worker_wakes import WorkerWakes
from ge_core.ports.identity import Principal

# A quiet stream is woken this often to send a heartbeat the tunnel will not close;
# the browser also retries a failed re-read on it.
HEARTBEAT_SECONDS = 15
# After a frame a stream (this one or Task QA's) holds this long before the next: a
# Task QA check measured 59 queries and events peaked at 12 a second.
BATCH_SECONDS = 1

logger = logging.getLogger(__name__)
SEARCH_V2_SUBJECT = "search_v2"
LANE_READINESS_SUBJECT = "lane_readiness"
RETIRE_PREFIX = "__live_retire__:"
REFINEMENT_MODELS_SUBJECT = "refinement_models"
REFINEMENT_MODEL_NOTICE_PREFIX = f"__live_{REFINEMENT_MODELS_SUBJECT}__:"
REFINEMENT_CARDS_SUBJECT = "refinement_cards"
REFINEMENT_CARD_NOTICE_PREFIX = f"__live_{REFINEMENT_CARDS_SUBJECT}__:"


async def notify_stream_retirement(
    session: AsyncSession, user_id: str, stream_id: UUID
) -> None:
    """Queue an account-bound retirement marker for delivery at commit."""
    payload = RETIRE_PREFIX + json.dumps([user_id, str(stream_id)])
    await session.execute(sa.select(sa.func.pg_notify(LIVE_CHANNEL, payload)))


#: `sync`, `rest` and `guarded` (`rest`, asked again at delivery) follow read rules;
#: `comparison` admits an owner UUID, public or addressed to this account.
LIVE_KINDS: dict[
    str,
    Literal[
        "sync",
        "rest",
        "guarded",
        "self",
        "open",
        "open_id",
        "operator",
        "owner",
        "comparison",
    ],
] = {
    "job": "sync",
    "job_stage": "sync",
    "job_log": "sync",
    "trial": "sync",
    "run_group": "sync",
    "run_group_retry": "sync",
    "run_group_verdicts": "sync",
    "analysis": "rest",
    "benchmark_analyses": "rest",
    "benchmark_groups": "guarded",
    "harbor_checks": "rest",
    # Review note: as for every `rest` and `sync` kind, access is checked at subscribe
    # (`okf/architectures/live-events.md`): an unshared reader's open stream still hears
    # this subject's name, never its data, until it reconnects; REST refuses the read.
    "trace_folder": "rest",
    "trace_run": "rest",
    "refinement": "guarded",
    "refinement_evals": "self",
    REFINEMENT_MODELS_SUBJECT: "self",
    REFINEMENT_CARDS_SUBJECT: "self",
    "user": "self",
    "user_runs": "self",
    "gateway_call_deletion": "self",
    "credentials": "self",
    "gateway_calls": "self",
    "endpoints": "self",
    "listings": "self",
    "repo_imports": "self",
    "skill2env": "self",
    "trace_folders": "self",
    "sandboxes": "self",
    "scores": "open",
    LANE_READINESS_SUBJECT: "open",
    SEARCH_V2_SUBJECT: "open",
    # Review (PR 1597), declined: any viewer may hear a Building page's wake. It names
    # an id the page holds and says only that a page of that owner was rebuilt or that
    # a held score mark was written on its rounds header, like `scores`; gating it means
    # a per-viewer read check on each subscription (`20261107_live_leaderboard_pages`).
    "leaderboard": "open_id",
    "comparison_definition": "comparison",
    "docs": "open",
    "docs_drafts": "operator",
    "pipelines": "open",
    "community": "open",
    # A platform gateway listing changed: every roster and judge picker re-reads.
    "platform_models": "open",
    "activity": "owner",
    # Collecting was turned on or off. It names no row, since the first time makes one.
    "refinement_sessions": "owner",
}


async def notify_platform_model_pages(session: AsyncSession) -> None:
    """Queue `platform_models` on *session*; it goes out when the caller commits."""
    await session.execute(sa.select(sa.func.pg_notify(LIVE_CHANNEL, "platform_models")))


async def notify_refinement_sessions(session: AsyncSession) -> None:
    """Queue `refinement_sessions` on *session*; it goes out when the caller commits."""
    await session.execute(
        sa.select(sa.func.pg_notify(LIVE_CHANNEL, "refinement_sessions"))
    )


async def notify_leaderboard_pages(
    session: AsyncSession,
    *,
    datasets: Collection[UUID] = (),
    users: Collection[str] = (),
    rounds: Collection[UUID] = (),
    configs: Collection[str] = (),
    boards: Collection[UUID] = (),
) -> None:
    """Queue `leaderboard:<id>` once per dataset named or whose header is in *boards*,
    or showing users' names, round ids or analyses, or config efforts, on commit."""
    stored = StoredDatasetRoundRow
    found: list[sa.Select[Any]] = []
    if datasets:
        named = sa.func.unnest(uuid_array(datasets)).label("dataset_id")
        found.append(sa.select(named))
    if boards:
        headed = StoredDatasetRounds.board_id == sa.any_(uuid_array(boards))
        found.append(sa.select(StoredDatasetRounds.dataset_id).where(headed))
    if rounds:
        wanted = CompletedRound.round_id == sa.any_(uuid_array(rounds))
        found.append(sa.select(CompletedRound.dataset_id).where(wanted))
    # No index leads with either column these two stored-row lookups filter on;
    # the configs lookup's cost was measured (okf/architectures/live-events.md).
    if users:
        entries = [{"contributors": [{"user_id": user}]} for user in users]
        credited = sa.or_(*(stored.payload.contains(entry) for entry in entries))
        found.append(sa.select(stored.dataset_id).where(credited))
    if configs:
        ran = stored.config_digest == sa.any_(text_array(configs))
        found.append(sa.select(stored.dataset_id).where(ran))
    if users or configs:
        # A dataset with no built header has no stored row, so this reads its trials.
        found.append(unbuilt_boards_showing(users, configs))
    if not found:
        return
    shown = sa.union_all(*found).subquery()
    once = sa.select(shown.c.dataset_id).distinct().subquery()
    subject = sa.literal("leaderboard:") + sa.cast(once.c.dataset_id, sa.Text)
    await session.execute(sa.select(sa.func.pg_notify(LIVE_CHANNEL, subject)))


async def notify_comparison_definition(
    session: AsyncSession,
    owner_id: UUID | None = None,
    *,
    public: bool = False,
    recipients: Iterable[str] = (),
    benchmark: CustomBenchmark | None = None,
    benchmarks: Iterable[CustomBenchmark] = (),
) -> None:
    """Queue wakes for a public dataset, or for each benchmark's readers and its owner
    and shares; Postgres folds identical notices within the caller's transaction."""
    if public:
        subjects = [f"comparison_definition:{owner_id}"] if owner_id is not None else []
    else:
        rows = [*([benchmark] if benchmark is not None else []), *benchmarks]
        audiences = {row.benchmark_id: {row.owner_id} for row in rows}
        if audiences:
            shares = await session.execute(
                sa.select(
                    CustomBenchmarkShare.benchmark_id, CustomBenchmarkShare.user_id
                ).where(CustomBenchmarkShare.benchmark_id.in_(audiences))
            )
            for benchmark_id, user_id in shares:
                audiences[benchmark_id].add(user_id)
        if owner_id is not None:
            audiences.setdefault(owner_id, set()).update(recipients)
        subjects = [
            f"comparison_definition:{benchmark_id}:{user_id}"
            for benchmark_id, users in sorted(audiences.items())
            for user_id in sorted(users)
        ]
        # Every other reader: no one lists them, `readable_subjects` admits them.
        subjects += [f"benchmark_groups:{row.benchmark_id}" for row in rows]
    if subjects:
        changes = (
            sa.func.unnest(sa.cast(subjects, sa.ARRAY(sa.Text)))
            .table_valued("subject")
            .render_derived()
        )
        await session.execute(
            sa.select(sa.func.pg_notify(LIVE_CHANNEL, changes.c.subject))
        )


async def benchmark_analysis_owners(
    session: AsyncSession, analysis_ids: Collection[UUID]
) -> set[UUID]:
    """The dataset and benchmark ids whose report history includes *analysis_ids*, and
    the owners of each stored board counting a run those reports assessed."""
    if not analysis_ids:
        return set()
    from ge_api.db.tables import (
        AnalysisAttempt,
        AnalysisJob,
        AnalysisTarget,
        AnalyzeBoardTrial,
        RunGroup,
        TrialOutcome,
    )
    from ge_api.services.analyze_stats import BOARD_OWNERS
    from ge_api.services.run_group_membership import credited_membership

    ids = uuid_array(analysis_ids)
    run_group_owners = (
        sa.select(
            sa.func.coalesce(RunGroup.dataset_id, RunGroup.custom_benchmark_id).label(
                "owner_id"
            )
        )
        .select_from(Analysis)
        .join(RunGroup, RunGroup.group_id == Analysis.group_id)
        .where(
            Analysis.analysis_id == sa.any_(ids),
            Analysis.target_kind == AnalysisTarget.RUN_GROUP,
        )
    )
    # Review (PR 2954, 2026-11-28): a jobs report uploaded over a regrade job before
    # TrialOutcome records root_agent_job_id misses this wake, and an upload-time wake
    # would not help because _benchmark_analyses_filter reads credited_membership too.
    # Prod count: 0 hit the window (1 regrade-job analysis, created 52h after finish).
    credited = credited_membership(
        sa.select(AnalysisJob.job_id)
        .join(Analysis, Analysis.analysis_id == AnalysisJob.analysis_id)
        .where(
            Analysis.analysis_id == sa.any_(ids),
            Analysis.target_kind == AnalysisTarget.JOBS,
        )
        .distinct()
    )
    jobs_owners = (
        sa.select(
            sa.func.coalesce(RunGroup.dataset_id, RunGroup.custom_benchmark_id).label(
                "owner_id"
            )
        )
        .select_from(credited)
        .join(RunGroup, RunGroup.group_id == credited.c.group_id)
    )
    round_owners = (
        sa.select(CompletedRound.dataset_id.label("owner_id"))
        .select_from(Analysis)
        .join(CompletedRound, CompletedRound.round_id == Analysis.round_id)
        .where(
            Analysis.analysis_id == sa.any_(ids),
            Analysis.target_kind == AnalysisTarget.ROUND,
        )
    )
    # A board counts runs by task, not by who launched them, and its report figures
    # follow the run's regrade root, so they reach boards past the report's history.
    attempt_run = aliased(TrialOutcome)
    board_run = aliased(TrialOutcome)
    counting = (
        sa.select(AnalyzeBoardTrial.board_id)
        .join(board_run, board_run.trial_id == AnalyzeBoardTrial.trial_id)
        .join(attempt_run, attempt_run.root_trial_id == board_run.root_trial_id)
        .join(AnalysisAttempt, AnalysisAttempt.trial_id == attempt_run.trial_id)
        .where(AnalysisAttempt.analysis_id == sa.any_(ids))
        .cte("counting_boards")
    )
    board_owners = [
        sa.select(getattr(table, kind.owner_column).label("owner_id")).where(
            table.board_id.in_(sa.select(counting.c.board_id))
        )
        for kind in BOARD_OWNERS
        for table in kind.tables
    ]
    owners = sa.union(
        run_group_owners, jobs_owners, round_owners, *board_owners
    ).subquery()
    return {
        owner_id
        for owner_id in await session.scalars(
            sa.select(owners.c.owner_id).where(owners.c.owner_id.is_not(None))
        )
        if owner_id is not None
    }


async def notify_benchmark_analyses(
    session: AsyncSession,
    *,
    analysis_ids: Collection[UUID] = (),
    owner_ids: Collection[UUID] = (),
) -> None:
    """Queue `benchmark_analyses:<id>` for each benchmark whose report history
    includes *analysis_ids* or *owner_ids*; identical notices fold on commit."""
    owners = set(owner_ids)
    if analysis_ids:
        owners |= await benchmark_analysis_owners(session, analysis_ids)
    if not owners:
        return
    subjects = [f"benchmark_analyses:{owner_id}" for owner_id in sorted(owners)]
    changes = (
        sa.func.unnest(sa.cast(subjects, sa.ARRAY(sa.Text)))
        .table_valued("subject")
        .render_derived()
    )
    await session.execute(sa.select(sa.func.pg_notify(LIVE_CHANNEL, changes.c.subject)))


def _trace_folder_audience(folder_id: UUID) -> sa.CompoundSelect:
    """Select the folder's owner and stored share recipients."""
    return sa.union(
        sa.select(TraceFolder.owner_id.label("user_id")).where(
            TraceFolder.folder_id == folder_id, TraceFolder.owner_id.is_not(None)
        ),
        sa.select(TraceFolderShare.user_id).where(
            TraceFolderShare.folder_id == folder_id
        ),
    )


async def notify_trace_folder(session: AsyncSession, folder_id: UUID) -> None:
    """Queue `trace_folder:<id>` and `trace_folders:<user>` for each reader that
    the rows name when this statement runs; the notices go out on commit."""
    # Every write that adds a group or moves its status must call this as well
    # (`okf/architectures/trace-data.md`).
    readers = _trace_folder_audience(folder_id).subquery()
    subjects = sa.union_all(
        sa.select(sa.literal(f"trace_folder:{folder_id}").label("subject")),
        sa.select((sa.literal("trace_folders:") + readers.c.user_id).label("subject")),
    ).subquery()
    await session.execute(
        sa.select(sa.func.pg_notify(LIVE_CHANNEL, subjects.c.subject))
    )


async def notify_trace_run(
    session: AsyncSession,
    run_id: UUID,
    *,
    session_ids: Iterable[UUID] = (),
    workflow_id: UUID | None = None,
) -> None:
    """Queue `trace_run:<id>` for pages and `trace_session:<id>` for open streams; pass
    *workflow_id* when the run starts or ends, so the workflow's runs list re-reads."""
    # Review (PR 4293), shown invalid: "add `trace_session` to `LIVE_KINDS`". Those are
    # the subjects a browser asks `/live` for, and none asks for this one: the session
    # stream (PR 4299) listens on the server and checks access to the workflow itself.
    subjects = [f"trace_run:{run_id}", *(f"trace_session:{i}" for i in session_ids)]
    changed = sa.func.unnest(text_array(subjects)).column_valued("subject")
    await session.execute(sa.select(sa.func.pg_notify(LIVE_CHANNEL, changed)))
    if workflow_id is not None:
        await notify_trace_folder(session, workflow_id)


async def notify_refinement(
    session: AsyncSession,
    workflow_id: UUID | None = None,
    *,
    rounds: Iterable[str] = (),
    evals_of: str | None = None,
    models_of: str | None = None,
) -> None:
    """Queue workflow, round, card, eval or model notices for delivery on commit.
    A model notice travels with the workflow's notice so the settings re-read once."""
    subjects = [f"refinement_evals:{evals_of}"] if evals_of is not None else []
    if workflow_id is not None:
        about = f"refinement:{workflow_id}"
        subjects += [about, *(f"{about}:{name}" for name in rounds)]
    if models_of is not None:
        subjects.append(f"{REFINEMENT_MODELS_SUBJECT}:{models_of}")
        subjects = [REFINEMENT_MODEL_NOTICE_PREFIX + json.dumps(subjects)]
    if workflow_id is not None:
        audience = await session.scalars(_trace_folder_audience(workflow_id))
        subjects.extend(
            REFINEMENT_CARD_NOTICE_PREFIX + json.dumps([viewer_id, str(workflow_id)])
            for viewer_id in sorted(audience)
        )
    changed = sa.func.unnest(text_array(subjects)).column_valued("subject")
    await session.execute(sa.select(sa.func.pg_notify(LIVE_CHANNEL, changed)))


async def _rest_readable_analyses(
    session: AsyncSession, principal: Principal, ids: set[UUID]
) -> set[UUID]:
    """The analyses the viewer may read over REST, in any status."""
    rows = list(
        await session.scalars(sa.select(Analysis).where(Analysis.analysis_id.in_(ids)))
    )
    return set((await analysis_facts(session, rows, principal)).readable)


async def _rest_readable_benchmarks(
    session: AsyncSession, principal: Principal, ids: set[UUID]
) -> set[UUID]:
    """The published datasets and readable custom benchmarks the viewer may watch."""
    from ge_api.db.tables import CanonicalDatasetPublication
    from ge_api.services.custom_benchmarks import benchmark_access

    datasets = set(
        await session.scalars(
            sa.select(CanonicalDatasetPublication.dataset_id).where(
                CanonicalDatasetPublication.dataset_id.in_(ids)
            )
        )
    )
    benchmarks = set(
        await session.scalars(
            sa.select(CustomBenchmark.benchmark_id).where(
                CustomBenchmark.benchmark_id.in_(ids - datasets),
                benchmark_access(principal, edit=False),
            )
        )
    )
    return datasets | benchmarks


async def _rest_readable_harbor_checks(
    session: AsyncSession, principal: Principal, ids: set[UUID]
) -> set[UUID]:
    """The task versions and drafts whose Harbor checks card the viewer may read."""
    from ge_api.db.tables import Task
    from ge_api.services import authoring
    from ge_api.services.task_access import visible_to

    tasks = set(
        await session.scalars(
            sa.select(Task.task_id).where(Task.task_id.in_(ids), visible_to(principal))
        )
    )
    # Unknown ids and the viewer's own drafts resolve in one query (`readable_drafts`).
    return tasks | await authoring.readable_drafts(session, principal, ids - tasks)


async def _rest_readable_trace_folders(
    session: AsyncSession, principal: Principal, ids: set[UUID]
) -> set[UUID]:
    """The trace folders the viewer owns or that were shared with them, by the trace
    routes' rule."""
    from ge_api.services.traces import readable_trace_folders

    return await readable_trace_folders(session, principal, ids)


async def _rest_readable_trace_runs(
    session: AsyncSession, principal: Principal, ids: set[UUID]
) -> set[UUID]:
    """The live runs whose workflow the viewer may read."""
    from ge_api.services.traces import readable_trace_runs

    return await readable_trace_runs(session, principal, ids)


#: Kinds a page reads over REST (an analysis in any status, an issues list), so their
#: subjects follow the REST read. The next such kind is one row here.
REST_READS: dict[
    str, Callable[[AsyncSession, Principal, set[UUID]], Awaitable[set[UUID]]]
] = {
    "analysis": _rest_readable_analyses,
    "benchmark_analyses": _rest_readable_benchmarks,
    "benchmark_groups": _rest_readable_benchmarks,
    "harbor_checks": _rest_readable_harbor_checks,
    "trace_folder": _rest_readable_trace_folders,
    "trace_run": _rest_readable_trace_runs,
    "refinement": _rest_readable_trace_folders,
}

#: Kinds whose key may name a part after the id (`refinement:<workflow>:<round>`), which
#: is as readable as the whole.
PARTED = frozenset({"refinement"})


#: Kinds decided by another kind's read rule: `job_stage:` and `job_log:` are readable
#: when their job is, retry and verdict notices when their group is.
SAME_RULE: dict[str, str] = {
    "job_stage": "job",
    "job_log": "job",
    "run_group_retry": "run_group",
    "run_group_verdicts": "run_group",
}


def _names_id(key: str) -> bool:
    """Whether *key* is a row id, as an `open_id` subject must name."""
    try:
        UUID(key)
    except ValueError:
        return False
    return True


def _is_resource_kind(kind: str) -> TypeGuard[ResourceKind]:
    """Whether *kind* names a `sync_reads` rule; a `sync` row is checked, not cast."""
    return kind in get_args(ResourceKind)


async def readable_subjects(
    session: AsyncSession, principal: Principal, subjects: Iterable[str]
) -> frozenset[str]:
    """The subjects this viewer may hear; malformed, unknown or unreadable ones drop."""
    allowed: set[str] = set()
    asked: list[SyncResource] = []
    rest: dict[str, set[UUID]] = defaultdict(set)
    # The subjects each asked resource grants; `job_stage:` is granted with its job, a
    # round with its workflow.
    named: dict[str, set[str]] = defaultdict(set)
    for subject in subjects:
        kind, _, key = subject.partition(":")
        rule = LIVE_KINDS.get(kind)
        if rule == "comparison":
            owner, separator, recipient = key.partition(":")
            if separator:
                rule, key = (
                    "self" if recipient and _names_id(owner) else None,
                    recipient,
                )
            else:
                rule = "open_id"
        if (
            (rule == "open" and not key)
            or (rule == "open_id" and _names_id(key))
            or (rule == "self" and key == principal.user_id)
            or (rule == "operator" and not key and principal.is_admin)
            or (rule == "owner" and not key and principal.is_owner)
        ):
            allowed.add(subject)
        elif rule in ("sync", "rest", "guarded"):
            whole = key.partition(":")[0] if kind in PARTED else key
            try:
                resource_id = UUID(whole)
            except ValueError:
                continue
            if rule != "sync":
                rest[kind].add(resource_id)
                granted = f"{kind}:{resource_id}"
                named[granted].add(granted + key.removeprefix(whole))
            elif _is_resource_kind(decided := SAME_RULE.get(kind, kind)):
                asked.append(SyncResource(kind=decided, id=resource_id))
                named[f"{decided}:{resource_id}"].add(subject)
    for kind, ids in rest.items():
        for i in await REST_READS[kind](session, principal, ids):
            allowed.update(named[f"{kind}:{i}"])
    if asked:
        for resource in await readable_resources(session, principal, asked):
            allowed.update(named.get(f"{resource.kind}:{resource.id}", ()))
    return frozenset(allowed)


def privileged_subjects(subjects: Iterable[str]) -> frozenset[str]:
    """Select owner and operator subjects from the shared registry."""
    return frozenset(
        subject
        for subject in subjects
        if LIVE_KINDS.get(subject.partition(":")[0]) in {"operator", "owner"}
    )


def guarded_subjects(subjects: Iterable[str]) -> frozenset[str]:
    """Select subjects whose access is asked again before each delivery: that a private
    benchmark's groups changed is itself private, so an ended grant must not hear it."""
    return frozenset(
        s for s in subjects if LIVE_KINDS.get(s.partition(":")[0]) == "guarded"
    )


def held_with_guarded(changed: Iterable[str]) -> frozenset[str]:
    """Hold guarded changes and companion notices for one access check and frame."""
    guarded = guarded_subjects(changed)
    ids = {subject.split(":")[1] for subject in guarded}
    has_refinement = any(subject.startswith("refinement:") for subject in guarded)
    return frozenset(
        subject
        for subject in changed
        if (
            LIVE_KINDS.get(subject.partition(":")[0]) in {"guarded", "comparison"}
            and subject.split(":")[1] in ids
        )
        or (has_refinement and subject.startswith(f"{REFINEMENT_MODELS_SUBJECT}:"))
    )


async def refresh_privileged_subjects(
    session: AsyncSession,
    principal: Principal,
    subjects: frozenset[str],
    resolve: Callable[[str], Awaitable[Principal | None]],
    delivering: frozenset[str] = frozenset(),
) -> frozenset[str] | None:
    """Revalidate privileged subjects, and guarded ones in *delivering*, on events;
    None revokes all subscriptions."""
    privileged = privileged_subjects(subjects) | guarded_subjects(subjects & delivering)
    if not privileged:
        return subjects
    current = await resolve(principal.user_id)
    if current is None:
        return None
    return (subjects - privileged) | await readable_subjects(
        session, current, privileged
    )


@dataclass(eq=False)
class LiveStream:
    """One open stream: its subjects, what changed since its last frame, its wake."""

    subjects: frozenset[str]
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    changed: set[str] = field(default_factory=set)
    card_workflows: set[UUID] = field(default_factory=set)
    resync: bool = False
    heartbeat: bool = False
    retiring: bool = False
    safe_to_end: bool = True

    def take(self) -> tuple[list[str], bool, bool]:
        """Return and clear changed subjects, resync and timer heartbeat intent."""
        changed, resync, heartbeat = sorted(self.changed), self.resync, self.heartbeat
        self.changed.clear()
        self.resync = False
        self.heartbeat = False
        return changed, resync, heartbeat


class LiveWakes:
    """One process's open streams by subject, and the one heartbeat timer they share."""

    def __init__(self) -> None:
        """Start with no open streams and no timer."""
        self._by_subject: dict[str, set[LiveStream]] = {}
        self._streams: set[LiveStream] = set()
        self._timer: asyncio.Task[None] | None = None
        self._by_stream: dict[tuple[str, str], LiveStream] = {}
        self._connected = True

    @contextmanager
    def subscribe(
        self, subjects: frozenset[str], *, user_id: str = "", stream_id: str = ""
    ) -> Iterator[LiveStream]:
        """Register one open stream; the timer runs only while a stream is open."""
        stream = LiveStream(subjects, safe_to_end=self._connected)
        if stream_id:
            self._by_stream[user_id, stream_id] = stream
        self._streams.add(stream)
        for subject in subjects:
            self._by_subject.setdefault(subject, set()).add(stream)
        self._timer = self._timer or asyncio.create_task(self._wake_on_timer())
        try:
            yield stream
        finally:
            self._streams.discard(stream)
            if stream_id:
                self._by_stream.pop((user_id, stream_id), None)
            for subject in stream.subjects:
                listening = self._by_subject[subject]
                listening.discard(stream)
                if not listening:
                    del self._by_subject[subject]
            if not self._streams and self._timer is not None:
                self._timer.cancel()
                self._timer = None

    def restrict(self, stream: LiveStream, subjects: frozenset[str]) -> None:
        """Remove revoked subjects and pending changes without waking the stream."""
        for subject in stream.subjects - subjects:
            listening = self._by_subject[subject]
            listening.discard(stream)
            if not listening:
                del self._by_subject[subject]
        stream.subjects &= subjects
        stream.changed.intersection_update(stream.subjects)
        if stream.card_workflows and not any(
            subject.startswith(f"{REFINEMENT_CARDS_SUBJECT}:")
            for subject in stream.subjects
        ):
            stream.card_workflows.clear()

    def _listening(self, subject: str) -> Iterator[LiveStream]:
        """Yield the streams still accepting notices on this subject."""
        for stream in self._by_subject.get(subject, ()):
            if not (stream.retiring and stream.safe_to_end):
                yield stream

    def notify(self, subject: str) -> None:
        """Mark the subject changed on every stream that subscribed to it."""
        if subject.startswith(f"{REFINEMENT_CARDS_SUBJECT}:"):
            return  # Card wakes come only from candidates checked at delivery.
        for stream in self._listening(subject):
            stream.changed.add(subject)
            stream.wake.set()

    def _receive_card_candidate(self, payload: str) -> None:
        """Keep a targeted workflow ID for the stream's delivery-time access check."""
        try:
            candidate = json.loads(payload[len(REFINEMENT_CARD_NOTICE_PREFIX) :])
            if not isinstance(candidate, list):
                return
            viewer_id, workflow = candidate
            if not isinstance(viewer_id, str) or not isinstance(workflow, str):
                return
            workflow_id = UUID(workflow)
        except (TypeError, ValueError):
            return
        for stream in self._listening(f"{REFINEMENT_CARDS_SUBJECT}:{viewer_id}"):
            stream.card_workflows.add(workflow_id)
            stream.wake.set()

    def resync(self) -> None:
        """Tell every open stream to re-read everything: notices may have been lost."""
        self._connected = True
        for stream in self._streams:
            stream.resync = True
            stream.wake.set()

    def disconnect(self) -> None:
        """Disqualify streams spanning a listener gap from proving a complete drain."""
        self._connected = False
        for stream in self._streams:
            stream.safe_to_end = False
            stream.wake.set()

    def wake_all(self) -> None:
        """Wake every open stream so a quiet one sends its heartbeat."""
        for stream in self._streams:
            stream.heartbeat = True
            stream.wake.set()

    async def _wake_on_timer(self) -> None:
        """Run the one batched timer every open stream shares."""
        # polling-allowed: lease-expiry LiveWakes._wake_on_timer keepalive, no read
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            self.wake_all()

    def receive(
        self, _connection: Any, _process_id: int, _channel: str, payload: str
    ) -> None:
        """Apply ordered retirement markers and wake subjects named by other notices."""
        # PostgreSQL sends committed notices to one listener in commit order;
        # streams spanning a listener disconnect cannot claim a complete drain.
        if payload.startswith(RETIRE_PREFIX):
            try:
                user_id, stream_id = json.loads(payload[len(RETIRE_PREFIX) :])
                stream = self._by_stream.get((user_id, stream_id))
            except (ValueError, TypeError):
                return
            if stream is not None:
                stream.retiring = True
                stream.wake.set()
            return
        if payload.startswith(REFINEMENT_MODEL_NOTICE_PREFIX):
            try:
                subjects = json.loads(payload[len(REFINEMENT_MODEL_NOTICE_PREFIX) :])
            except ValueError:
                return
            if isinstance(subjects, list) and all(isinstance(s, str) for s in subjects):
                for subject in subjects:
                    self.notify(subject)
            return
        if payload.startswith(REFINEMENT_CARD_NOTICE_PREFIX):
            self._receive_card_candidate(payload)
            return
        self.notify(payload)


live_wakes = LiveWakes()


def receive_live_change(
    connection: Any,
    pid: int,
    channel: str,
    payload: str,
    *,
    deployment: str,
    wakes: LiveWakes,
    workers: WorkerWakes,
) -> None:
    """Scope readiness notices to *deployment* and forward other subjects."""
    kind, _, target_deployment = payload.partition(":")
    if kind == LANE_READINESS_SUBJECT:
        if target_deployment == deployment:
            wakes.notify(LANE_READINESS_SUBJECT)
        return
    wakes.receive(connection, pid, channel, payload)
    workers.receive(connection, pid, channel, payload)
