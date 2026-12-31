"""The public site's stored documents: every figure is read as a stranger through the
app's own reads, and a document is rewritten only when its content changed."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Container, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import Any, NamedTuple, cast
from uuid import UUID

import sqlalchemy as sa
from pydantic import JsonValue
from sqlalchemy.dialects.postgresql import aggregate_order_by, array, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_session, async_sessionmaker
from sqlalchemy.orm import InstrumentedAttribute, Session
from sqlalchemy.util import await_only

from ge_api.db.base import in_arrays, text_array
from ge_api.db.tables import (
    AnalyzeBoardPart,
    AnalyzeModelStats,
    CustomBenchmark,
    JobSubmission,
    LeaderboardModelSettings,
    PublicBenchmark,
    PublicBenchmarkPart,
    RunGroup,
    RunGroupTask,
    Task,
    Trial,
    TrialOutcome,
    User,
)
from ge_api.public_benchmark_schemas import (
    PublicAnalysis,
    PublicAnalysisMean,
    PublicAnalysisModel,
    PublicAnalysisPair,
    PublicAnalysisSector,
    PublicAnalysisTerm,
    PublicAnalysisTerms,
    PublicByTask,
    PublicCard,
    PublicLeaderboard,
    PublicLeaderboardRow,
    PublicMeasure,
    PublicMeasureRow,
    PublicMeasures,
    PublicRound,
    PublicRun,
    PublicRunChunk,
    PublicTask,
    PublicTaskChunk,
    PublicTaskMeans,
)
from ge_api.schemas import (
    BenchmarkLeaderboardRow,
    EvaluationConfigurationRead,
    RunConfigurationTotalRead,
    RunRead,
    RunTrialSummaryRead,
    TaskRead,
)
from ge_api.services.analyze_parts import EVIDENCE, Part
from ge_api.services.analyze_rebuild import (
    LISTING,
    request_rebuilds,
    root_rebuild_frame,
)
from ge_api.services.analyze_stats import (
    page_selection,
    public_measures,
    public_sectors,
)
from ge_api.services.custom_benchmarks import MemberRow, list_members, load_owned
from ge_api.services.leaderboard_model_groups import (
    ModelGroupOwner,
    model_group_context,
    model_group_page,
)
from ge_api.services.leaderboard_sort import COLUMNS, model_label
from ge_api.services.pass_timing import pass_count
from ge_api.services.public_run_labels import (
    LABELS_VERSION,
    Usage,
    cost_label,
    harness_label,
    reasoning_label,
    tokens_label,
)
from ge_api.services.public_run_labels import model_label as run_model_label
from ge_api.services.run_group_reruns import run_going_on
from ge_api.services.run_totals import TaskRunTotals, task_run_totals
from ge_api.services.run_visibility import counted_trials
from ge_api.services.runs import (
    RUN_JOB_COLUMNS,
    RunRow,
    list_graded_runs_by_tasks,
    read_trial_summaries,
    run_read,
)
from ge_api.services.stored_leaderboard import page_orders
from ge_api.services.task_access import public_benchmark
from ge_api.services.task_reads import task_reads
from ge_core.ports.identity import Principal, Role
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis

#: A signed-in account with no runs of its own, so the page counts what any other
#: account sees; owner-only and draft runs fall out with no filter of their own.
STRANGER = Principal(user_id="public-benchmarks", role=Role.CONTRIBUTOR)
#: Members per stored chunk, the app's smallest page size: Zero sends a changed row
#: whole, so a finished run rewrites one chunk.
CHUNK = 50
#: Rows asked of each app read at a time; a chunk's runs take the reads they need.
_READ_PAGE = 500
CARD = "card"
LEADERBOARD = "leaderboard"
STATUS = "status"
TASKS = "tasks"
RUNS = "runs"
ANALYSIS = "analysis"
MEASURES = "measures"
#: Each `MEASURED` key's task means, as `bytask:<key>:<n>`, held with `measures`.
BYTASK = "bytask"
#: Starts a source digest with no stored part: nothing to build on that source.
_ABSENT = "none:"
#: The fixed-name parts a pass builds from a remembered source; every pass that commits
#: keeps each one's digest, or for `analysis` and `measures` a `none:` marker.
SOURCED = (LEADERBOARD, ANALYSIS, MEASURES)
#: The board measures the `measures` part carries: the Ranked card's, mean reward and
#: cost, and wall time per trial.
MEASURED = (
    "reward",
    "cost_usd",
    "wall_seconds",
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "reasoning_tokens",
)
#: The status part's digest, the literal the migration's trigger writes too; nothing
#: compares it.
_STATUS_DIGEST = "flag"
#: The orders the page can pick: its sortable columns and the one pass@k it shows.
_SHOWN_ORDERS = frozenset({*COLUMNS, "pass@1"})
_PARTS = cast(sa.Table, PublicBenchmarkPart.__table__)


@dataclass(frozen=True, slots=True)
class _Document:
    """One part to store."""

    part: str
    content: dict[str, Any]

    @property
    def digest(self) -> str:
        """The content's hash, which decides whether Zero sees a new row."""
        return _digest(self.content)


@dataclass(frozen=True, slots=True)
class _RunGroup:
    """The runs of one table row, and the server's total when they share one."""

    members: list[RunRead]
    total: RunConfigurationTotalRead | None


def _digest(value: Any) -> str:
    """The hash `analyze_parts` gives a stored document."""
    return Part("", value).digest


def _bare(schema: JsonValue) -> JsonValue:
    """A JSON schema without the titles and descriptions pydantic copies from names
    and docstrings, so only a field or type change moves the shape."""
    if not isinstance(schema, dict):
        return schema
    bare: dict[str, JsonValue] = {}
    for key, value in schema.items():
        if key in ("title", "description"):
            continue
        if key in ("properties", "$defs") and isinstance(value, dict):
            value = {name: _bare(item) for name, item in value.items()}
        elif key in ("anyOf", "allOf", "oneOf", "prefixItems") and isinstance(
            value, list
        ):
            value = [_bare(item) for item in value]
        elif key in ("items", "additionalProperties"):
            value = _bare(value)
        bare[key] = value
    return bare


#: The `source_digests` key holding the shape of the `SOURCED` parts a pass built.
SHAPE = "shape"
#: A nonzero figure under this keeps `_DIGITS` significant digits, not four decimals;
#: digits past `_NOISE` decimals are float noise, so a zero never publishes as 1e-17.
# Review finding (PR 2012, a cap with no incident date) does not hold: these set how a
# figure rounds, not a size, count, length or rate limit, and unrounded float noise
# would move each part's digest on every pass.
_FINE = 0.0001
_DIGITS = 6
_NOISE = 12
#: The parts' shape, precision, measured keys and run cell wording; an older listing is
#: asked at each control worker start until a pass stores this one, which no run delays.
_SHAPE_DIGEST = _digest(
    [
        _bare(model.model_json_schema(mode="serialization"))
        for model in (PublicLeaderboard, PublicAnalysis, PublicMeasures, PublicByTask)
    ]
    + [[_FINE, _DIGITS, _NOISE], [BYTASK, CHUNK], list(MEASURED), "full_rounds"]
    + [["labels", LABELS_VERSION]]
)


def _part(kind: str, chunk: int | str) -> str:
    """The name of a chunk's stored part, or of a measure's by its key."""
    return f"{kind}:{chunk}"


async def _stored(session: AsyncSession, listing_id: UUID) -> dict[str, str]:
    """Each stored part's content digest."""
    rows = await session.execute(
        sa.select(PublicBenchmarkPart.part, PublicBenchmarkPart.digest).where(
            PublicBenchmarkPart.listing_id == listing_id
        )
    )
    return {part: digest for part, digest in rows}


async def _members(session: AsyncSession, benchmark_id: UUID) -> list[MemberRow]:
    """Every member in saved order, as the stranger reads them."""
    members: list[MemberRow] = []
    while True:
        page, total = await list_members(
            session, STRANGER, benchmark_id, limit=_READ_PAGE, offset=len(members)
        )
        members.extend(page)
        if not page or len(members) >= total:
            return members


def _chunks(members: Sequence[MemberRow]) -> dict[int, list[MemberRow]]:
    """Members by chunk, split on ordinal so removing one shifts no other chunk."""
    chunks: dict[int, list[MemberRow]] = {}
    for member in members:
        chunks.setdefault(member.membership.ordinal // CHUNK, []).append(member)
    return chunks


def _public_task(member: MemberRow, read: TaskRead) -> PublicTask:
    """One member as the task list shows it."""
    source = read.source_benchmark
    return PublicTask(
        ordinal=member.membership.ordinal,
        org=read.org,
        name=read.name,
        version=read.version,
        title=read.title,
        benchmark=source.split("/")[-1] if source else None,
        domain=read.domain,
        capability=read.category,
        graded_trials=member.graded_trial_count,
    )


async def _task_documents(
    session: AsyncSession, chunks: Mapping[int, Sequence[MemberRow]]
) -> tuple[list[_Document], list[TaskRead]]:
    """Each chunk's task list, and the member reads it was drawn from."""
    members = [member for chunk in chunks.values() for member in chunk]
    # The page shows no fork origin, so no reader's versions are looked up for it.
    reads = await task_reads(
        session, [member.task for member in members], principal=None
    )
    by_id = {read.task_id: read for read in reads}
    return [
        _Document(
            _part(TASKS, number),
            PublicTaskChunk(
                tasks=[
                    _public_task(member, by_id[member.task.task_id]) for member in chunk
                ]
            ).model_dump(mode="json"),
        )
        for number, chunk in chunks.items()
    ], reads


class _Label(NamedTuple):
    """A `LABELS` row: one term a task carries on one axis."""

    task: str
    axis: str
    term_key: str
    is_primary: bool
    confidence: float


def _member_labels(reads: Sequence[TaskRead]) -> list[_Label]:
    """The terms of each family's newest member version: the labels the task list
    shows, never those of a version the stranger cannot read."""
    # Both the public chart and the app's Analyze board label by the newest visible
    # version listed by the benchmark, matching the task list.
    ordered = sorted(reads, key=lambda read: read.version)
    newest = {read.qualified_name: read for read in ordered}
    return [
        _Label(task, axis.value, term.key, term.primary, term.confidence)
        for task, read in sorted(newest.items())
        for axis, terms in (
            (TaxonomyAxis.DOMAIN, read.domains),
            (TaxonomyAxis.CAPABILITY, read.capabilities),
            (TaxonomyAxis.ENVIRONMENT, read.environments),
        )
        for term in terms
    ]


async def _fingerprints(
    session: AsyncSession, chunks: Mapping[int, Sequence[MemberRow]]
) -> dict[int, str]:
    """A cheap hash per chunk of what its runs rest on (places, runs, statuses, purges,
    rewards, projections), so only a chunk where one moved goes through the read."""
    families: dict[tuple[str, str], list[int]] = {}
    for number, chunk in chunks.items():
        for member in chunk:
            family = (member.task.org, member.task.name)
            families.setdefault(family, []).append(number)
    seen: dict[int, list[list[str]]] = {
        number: [
            [f"{member.membership.ordinal}:{member.task.task_id}" for member in chunk],
            ["labels", str(LABELS_VERSION)],
        ]
        for number, chunk in chunks.items()
    }
    # Review finding (trial evidence does not reach the listing) shown invalid:
    # trial evidence backfills queue a score drain, which advances each affected
    # job's outcome timestamp and asks for this pass, even when its score rows are
    # unchanged.
    job_columns = tuple(
        column for column in RUN_JOB_COLUMNS if column.key != "harbor_job_config"
    )
    rows = await session.execute(
        sa.select(
            TrialOutcome.task_org,
            TrialOutcome.task_name,
            TrialOutcome.job_id,
            JobSubmission.status,
            JobSubmission.purged_at.is_not(None),
            sa.func.count(),
            sa.func.sum(TrialOutcome.display_reward),
            sa.func.max(TrialOutcome.projected_at),
            *job_columns,
            sa.func.jsonb_agg(
                aggregate_order_by(
                    sa.func.jsonb_build_array(
                        Trial.trial_id, Trial.cost_measurement_source
                    ),
                    Trial.trial_id,
                )
            ),
        )
        .join(JobSubmission, JobSubmission.job_id == TrialOutcome.job_id)
        .join(Trial, Trial.trial_id == TrialOutcome.trial_id)
        .where(
            in_arrays(
                (TrialOutcome.task_org, TrialOutcome.task_name),
                text_array(org for org, _ in families),
                text_array(name for _, name in families),
            )
        )
        # Review finding (fingerprint group key) shown invalid: each added job value
        # belongs to the job keyed here, so it adds no groups; key width is unmeasured.
        .group_by(
            TrialOutcome.task_org,
            TrialOutcome.task_name,
            TrialOutcome.job_id,
            JobSubmission.status,
            JobSubmission.purged_at.is_not(None),
            *job_columns,
        )
    )
    for org, name, *facts in rows:
        for number in families[(org, name)]:
            seen[number].append([str(fact) for fact in facts])
    # A published benchmark lends its groups' runs to every account (`shared_group`), so
    # a chunk also rests on which benchmarks running its tasks are published right now.
    lenders = await session.execute(
        sa.select(Task.org, Task.name, CustomBenchmark.benchmark_id, public_benchmark())
        .select_from(RunGroupTask)
        .join(Task, Task.task_id == RunGroupTask.task_id)
        .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
        .join(
            CustomBenchmark,
            CustomBenchmark.benchmark_id == RunGroup.custom_benchmark_id,
        )
        .where(
            in_arrays(
                (Task.org, Task.name),
                text_array(org for org, _ in families),
                text_array(name for _, name in families),
            )
        )
        .distinct()
    )
    for org, name, benchmark_id, published in lenders:
        for number in families[(org, name)]:
            seen[number].append(["lender", str(benchmark_id), str(published)])
    return {number: _digest(sorted(lines)) for number, lines in seen.items()}


async def _graded_runs(
    session: AsyncSession, task_ids: Sequence[UUID]
) -> dict[UUID, list[RunRow]]:
    """Every graded run of each task, newest first, across as many reads as it takes."""
    runs: dict[UUID, list[RunRow]] = {task_id: [] for task_id in task_ids}
    waiting, offset = list(runs), 0
    # Review (PR 1529, bound public run history), kept: each row is a run a signed-in
    # account paid for, an owner's passes keep a 30 s gap until a run ends, and
    # RandomBench's 1,468 rows opened in 845 ms; a cap needs a measured reason, which
    # the 50-visitor production load test is there to find.
    while waiting:
        pages = await list_graded_runs_by_tasks(
            session, STRANGER, task_ids=waiting, limit=_READ_PAGE, offset=offset
        )
        for task_id, (rows, _) in pages.items():
            runs[task_id].extend(rows)
        waiting = [task_id for task_id, (_, more) in pages.items() if more]
        offset += _READ_PAGE
    return runs


def _one_configuration(run: RunRead) -> bool:
    """Whether a run proves a single configuration the server can total."""
    return (
        run.task_id is not None
        and len(run.evaluation_configurations) == 1
        and not run.evaluation_configuration_unresolved_count
    )


def _group_key(run: RunRead) -> Any:
    """Only proven matching configurations of one task version share a row."""
    if run.task_version is None or not _one_configuration(run):
        return run.job_id
    return run.task_id, run.task_version, run.evaluation_configurations[0].digest


def _run_subset(read: RunRead, trials: list[UUID], totals: TaskRunTotals) -> RunRead:
    """Group and label a split row by the configurations of its own trials."""
    configs: dict[str, EvaluationConfigurationRead] = {}
    unresolved = 0
    for trial in trials:
        config = totals.split_configurations[trial]
        if config is None:
            unresolved += 1
        else:
            configs.setdefault(config.digest, config)
    return read.model_copy(
        update={
            "trial_ids": trials,
            "best_reward": None,
            "models": [],
            "agents": [],
            "reasoning_efforts": [],
            "model_quantization": None,
            "model_reasoning": None,
            "model_sampling": None,
            "model_load_settings": {},
            "model_parallel_slots": None,
            "evaluation_configurations": list(configs.values()),
            "evaluation_configuration_unresolved_count": unresolved,
        }
    )


def _groups(reads: Sequence[RunRead], totals: TaskRunTotals) -> list[_RunGroup]:
    """Keep unproven trials separate from groups and their fallback grades."""
    by_digest = {
        (total.task_id, total.configuration_digest): total
        for total in totals.configurations
    }
    groups: dict[Any, _RunGroup] = {}
    for read in reads:
        individual = totals.individual_trials.intersection(read.trial_ids)
        if individual:
            # The visitor can read this grade. Only grouped totals require proof.
            if len(read.trial_ids) == 1:
                trial = read.trial_ids[0]
                single = read.model_copy(
                    update={"best_reward": read.trial_rewards.get(trial)}
                )
                groups[("trial", trial)] = _RunGroup([single], None)
                continue
            remaining = []
            for trial in read.trial_ids:
                if trial not in totals.split_configurations:
                    continue
                if trial in individual:
                    single = _run_subset(read, [trial], totals)
                    groups[("trial", trial)] = _RunGroup([single], None)
                else:
                    remaining.append(trial)
            if not remaining:
                continue
            read = _run_subset(read, remaining, totals)
        key = _group_key(read)
        if key not in groups:
            total = None
            if read.task_id is not None and _one_configuration(read):
                digest = read.evaluation_configurations[0].digest
                total = by_digest.get((read.task_id, digest))
            groups[key] = _RunGroup([], total)
        groups[key].members.append(read)
    return list(groups.values())


def _best(group: _RunGroup) -> tuple[UUID | None, float | None]:
    """The server's best trial, or the best-graded loaded one with no total."""
    if group.total is not None:
        return group.total.best_trial_id, group.total.best_reward
    best: tuple[UUID, float] | None = None
    for member in group.members:
        for trial_id in member.trial_ids:
            reward = member.trial_rewards.get(trial_id)
            if reward is None or not math.isfinite(reward):
                continue
            if (
                best is None
                or reward > best[1]
                or (reward == best[1] and str(trial_id) < str(best[0]))
            ):
                best = (trial_id, reward)
    return best if best is not None else (None, None)


def _elapsed(run: RunRead) -> float | None:
    """Run start to completion; missing or reversed times are no duration."""
    if run.started_at is None or run.finished_at is None:
        return None
    seconds = (run.finished_at - run.started_at).total_seconds()
    return seconds if seconds >= 0 else None


def _public_run(
    group: _RunGroup, ordinal: int, evidence: Mapping[UUID, RunTrialSummaryRead]
) -> PublicRun:
    """One row: newest run's date and labels, best trial's tokens and cost."""
    first = group.members[0]
    trial_ids = {trial for member in group.members for trial in member.trial_ids}
    best_id, best_reward = _best(group)
    count = group.total.trial_count if group.total else len(trial_ids)
    grouped = len(group.members) > 1 or count > len(trial_ids)
    usage: Usage | None = None if trial_ids else first
    if best_id is not None:
        usage = evidence.get(best_id)
    return PublicRun(
        ordinal=ordinal,
        ran_at=first.started_at or first.submitted_at,
        version=first.task_version,
        elapsed_seconds=_elapsed(first),
        grouped=grouped,
        model=run_model_label(first),
        harness=harness_label(first),
        reasoning=reasoning_label(first),
        best_grade=best_reward
        if grouped or best_reward is not None
        else first.best_reward,
        pass_at_k=group.total.pass_at_k if group.total else {},
        trials=count,
        # Review (PR 1529, drop other accounts' usage) does not hold: the principal
        # chose to publish every grade and cost any signed-in account sees here, with
        # no name (the plan's rules box), as the threat model's Public Benchmarks
        # bullet records.
        tokens=tokens_label(usage),
        cost=cost_label(usage),
    )


async def _run_chunk(
    session: AsyncSession, members: Sequence[MemberRow]
) -> PublicRunChunk:
    """One chunk's run rows, in member order."""
    pages = await _graded_runs(
        session, list(dict.fromkeys(member.task.task_id for member in members))
    )
    reads = {
        task_id: [run_read(row, STRANGER) for row in page]
        for task_id, page in pages.items()
    }
    totals = await task_run_totals(session, STRANGER, reads, public_listing=True)
    rows = [
        (
            member,
            _groups(reads[member.task.task_id], totals[member.task.task_id]),
        )
        for member in members
    ]
    best_ids = [
        best
        for _, groups in rows
        for group in groups
        if (best := _best(group)[0]) is not None
    ]
    evidence = await read_trial_summaries(session, best_ids, STRANGER)
    return PublicRunChunk(
        runs=[
            _public_run(group, member.membership.ordinal, evidence)
            for member, groups in rows
            for group in groups
        ]
    )


def _public_row(row: BenchmarkLeaderboardRow) -> PublicLeaderboardRow:
    """One leaderboard row as the page shows it."""
    configuration, usage = row.configuration, row.usage
    per_round = usage.per_round
    return PublicLeaderboardRow(
        rank=row.rank,
        model=model_label(row),
        harness=f"{configuration.harness} / {configuration.harness_version}",
        reasoning=configuration.effective_reasoning_effort,
        mean_score=row.mean_score,
        rounds=row.completed_rounds,
        covered_tasks=row.covered_tasks,
        task_count=row.task_count,
        tokens_per_round=per_round.total_tokens if per_round else None,
        input_tokens_per_round=per_round.input_tokens if per_round else None,
        cached_tokens_per_round=per_round.cached_input_tokens if per_round else None,
        output_tokens_per_round=per_round.output_tokens if per_round else None,
        completion_seconds_per_round=per_round.completion_seconds
        if per_round
        else None,
        cost_per_round=per_round.cost_usd if per_round else None,
        cost_estimated=usage.cost_is_estimated,
        pass_at_1=row.pass_at_k.get("1"),
        unfinished=row.unfinished,
    )


async def _stranger_items(
    session: AsyncSession, listing: PublicBenchmark
) -> Sequence[BenchmarkLeaderboardRow]:
    """The saved setup's leaderboard rows as the stranger reads them."""
    benchmark = await load_owned(session, STRANGER, listing.benchmark_id, edit=False)
    settings = await session.get(LeaderboardModelSettings, listing.settings_id)
    assert settings is not None
    owner = ModelGroupOwner(listing.benchmark_id, STRANGER, benchmark, settings.kind)
    context = await model_group_context(session, owner)
    if not context.groups:
        return []
    page = await model_group_page(
        session, context, limit=len(context.groups), use_prepared=False
    )
    return page.items


def _leaderboard(
    items: Sequence[BenchmarkLeaderboardRow], name: str, task_count: int
) -> PublicLeaderboard:
    """The stranger's rows with the sort orders the page shows."""
    return PublicLeaderboard(
        name=name,
        task_count=task_count,
        rows=[_public_row(row) for row in items],
        orders={
            key: order
            for key, order in page_orders(items).items()
            if key.rpartition(":")[0] in _SHOWN_ORDERS
        },
    )


def _analysis(
    sectors: Mapping[str, Any],
    keys: Sequence[str | None],
    items: Sequence[BenchmarkLeaderboardRow],
) -> PublicAnalysis | None:
    """The part built from a sector section; *keys* name the rows of *items* in order.
    None when the section has no domain axis, as after a failed gate."""

    def means(pair: Mapping[str, Any]) -> list[PublicAnalysisMean | None]:
        """Each model's mean over the pair or term with how many of its tasks it has a
        reward for, the mean rounded so float noise moves no digest."""
        found = {
            cell["config"]: PublicAnalysisMean(
                mean=_figure(cell["mean"]), scored=cell["n_tasks"]
            )
            for cell in pair["cells"]
        }
        return [None if key is None else found.get(key) for key in keys]

    axes = {axis["axis"]: axis for axis in sectors["axes"]}
    domain = axes.get(TaxonomyAxis.DOMAIN)
    if domain is None:
        return None

    def listed(axis: Mapping[str, Any] | None) -> list[PublicAnalysisSector]:
        """Each term of *axis* with each model's mean reward over its tasks; a `thin`
        term (under five tasks) keeps its means, as the app shows it, unranked."""
        cells: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        for cell in axis["cells"] if axis else ():
            if cell["key"] == "reward":
                cells[cell["term"]].append(cell)
        return [
            PublicAnalysisSector(
                key=term["key"],
                tasks=term["tasks"],
                task_keys=term["task_keys"],
                thin=term["thin"],
                means=means({"cells": cells[term["key"]]}),
            )
            for term in (axis["terms"] if axis else ())
        ]

    capability = axes.get(TaxonomyAxis.CAPABILITY)

    def worded(
        axis: TaxonomyAxis, terms: Iterable[str]
    ) -> dict[str, PublicAnalysisTerm]:
        """Each term key as the registry words it; one it lacks is its own label, as in
        `term_label`, so a stray label row never stops the leaderboard's pass."""
        found = {key: TAXONOMY_REGISTRY.term(axis, key) for key in terms}
        return {
            key: PublicAnalysisTerm(
                label=term.label if term else key,
                definition=term.definition if term else "",
            )
            for key, term in found.items()
        }

    pairs = sectors["cross"]
    rows = [_public_row(row) for row in items]
    return PublicAnalysis(
        terms=PublicAnalysisTerms(
            domain=worded(
                TaxonomyAxis.DOMAIN, (term["key"] for term in domain["terms"])
            ),
            capability=worded(
                TaxonomyAxis.CAPABILITY,
                # Sorted, so a set's hash order moves no digest between processes.
                sorted(
                    {pair["capability"] for pair in pairs}
                    | {term["key"] for term in (capability or {}).get("terms", ())}
                ),
            ),
        ),
        domains=listed(domain),
        capabilities=listed(capability),
        unlabelled=domain["unlabelled"],
        pairs=[
            PublicAnalysisPair(
                domain=pair["domain"],
                capability=pair["capability"],
                tasks=pair["tasks"],
                means=means(pair),
            )
            for pair in pairs
        ],
        models=[
            PublicAnalysisModel(
                model=row.model,
                harness=row.harness,
                reasoning=row.reasoning,
                unfinished=row.unfinished,
            )
            for row in rows
        ],
    )


def _figure(value: float) -> float:
    """A figure to four decimals so float noise moves no digest, or to `_DIGITS`
    significant digits when nonzero and under `_FINE`; a zero never carries a sign."""
    # Review finding (#2007 follow-up, ints become floats, a figure under 5e-13 is 0)
    # does not hold: every figure field is `float`, which pydantic already serializes
    # as `5.0`, and no real figure is that small (one token costs over $1e-8).
    value = round(value, _NOISE) + 0.0
    return float(f"{value:.{_DIGITS}g}") if 0 < abs(value) < _FINE else round(value, 4)


def _rounded(value: float | None) -> float | None:
    """`_figure`, keeping a missing figure null."""
    # Review finding (#2007 follow-up, two entry points) does not hold: the rule lives
    # once in `_figure`; mypy refuses a nullable figure passed to it.
    return None if value is None else _figure(value)


def _measures(
    configs: Sequence[Mapping[str, Any]],
    rounds: Sequence[Mapping[str, Any]],
    keys: Sequence[str | None],
    published: Sequence[str],
    items: Sequence[BenchmarkLeaderboardRow],
) -> PublicMeasures:
    """The part built from `configs` rows and usage `rounds`; *keys* name the rows of
    *items* in order, and *published* the key each row is shown under."""
    found = {(c["config"], c["key"]): c for c in configs}

    def measure(key: str, config: str | None) -> PublicMeasure:
        """Measure *key* of *config*, null on no task when none recorded it, never 0."""
        c = None if config is None else found.get((config, key))
        if c is None:
            return PublicMeasure(key=key, value=None, tasks=0, median=None)
        return PublicMeasure(
            key=key,
            value=_rounded(c["value"]),
            tasks=c["n"],
            median=_rounded(c["median"]),
        )

    rows = []
    for key, shown, item in zip(keys, published, items, strict=True):
        row = _public_row(item)
        rows.append(
            PublicMeasureRow(
                model=row.model,
                harness=row.harness,
                reasoning=row.reasoning,
                unfinished=row.unfinished,
                group=shown,
                scored=item.covered_tasks,
                measures=[measure(name, key) for name in MEASURED],
                rounds=[
                    PublicRound(
                        key=r["key"], total=_figure(r["total"]), tasks=r["tasks"]
                    )
                    for r in rounds
                    if key is not None and r["config"] == key
                ],
            )
        )
    return PublicMeasures(rows=rows)


def _by_task(
    cells: Sequence[Mapping[str, Any]],
    keys: Sequence[str | None],
    published: Sequence[str],
    members: Sequence[MemberRow],
) -> dict[str, PublicByTask]:
    """Each `MEASURED` key's chunks of task means, sorted by org and name and with
    groups in the `measures` rows' order; even an empty measure has a chunk."""
    found = {(c["key"], c["task"], c["config"]): c for c in cells}
    tasks = sorted({(member.task.org, member.task.name) for member in members})
    parts = {}
    for key in MEASURED:
        rows = []
        for org, name in tasks:
            got = [
                None if config is None else found.get((key, f"{org}/{name}", config))
                for config in keys
            ]
            if not any(got):
                continue
            rows.append(
                PublicTaskMeans(
                    org=org,
                    name=name,
                    means=[None if c is None else _rounded(c["mean"]) for c in got],
                    n=[0 if c is None else c["n"] for c in got],
                )
            )
        name = _part(BYTASK, key)
        if not rows:
            parts[_part(name, 0)] = PublicByTask(groups=list(published), tasks=[])
        # The existing CHUNK size partitions rows; none are dropped, and the reader
        # requests every chunk, so this adds no limit on the data returned.
        for number, chunk in enumerate(batched(rows, CHUNK)):
            parts[_part(name, number)] = PublicByTask(
                groups=list(published), tasks=list(chunk)
            )
    return parts


def _analysis_source(leaderboard: str, labels: Sequence[_Label]) -> str:
    """Digest of the part's inputs: the leaderboard's source, the members' labels and
    the registry's wording of its terms."""
    # The registry is code, so its wording moves only with a deploy; each listing's next
    # pass after one rebuilds this part once, and the content check then writes nothing.
    return _digest(
        [
            leaderboard,
            [list(label) for label in labels],
            TAXONOMY_REGISTRY.version,
            [
                [term.axis.value, term.key, term.label, term.definition]
                for term in TAXONOMY_REGISTRY.terms
            ],
        ]
    )


def _remembered(sources: Mapping[str, str], parts: Container[str]) -> dict[str, str]:
    """Source digests to keep: a stored part's, and one that marks an absent part."""
    return {
        part: source
        for part, source in sources.items()
        if part in parts or source.startswith(_ABSENT)
    }


async def _store(
    session: AsyncSession,
    listing_id: UUID,
    documents: Sequence[_Document],
    gone: set[str],
    stored: Mapping[str, str],
) -> int:
    """Write each document whose content moved, since Zero re-sends a row on any write,
    and delete the parts no longer named; returns how many documents it wrote."""
    if gone:
        await session.execute(
            sa.delete(PublicBenchmarkPart).where(
                PublicBenchmarkPart.listing_id == listing_id,
                PublicBenchmarkPart.part.in_(sorted(gone)),
            )
        )
    changed = [
        document
        for document in documents
        if stored.get(document.part) != document.digest
    ]
    for document in changed:
        statement = insert(_PARTS).values(
            listing_id=listing_id,
            part=document.part,
            digest=document.digest,
            value=document.content,
        )
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["listing_id", "part"],
                set_={
                    "digest": statement.excluded.digest,
                    "value": statement.excluded.value,
                },
            )
        )
    return len(changed)


async def _store_status(session: AsyncSession, listing: PublicBenchmark) -> None:
    """Create the status part from the flags once; the stats trigger writes it after
    that, so a pass's older read never lands over a flip committed while it ran."""

    def flag(column: InstrumentedAttribute[bool]) -> sa.ColumnElement[bool]:
        """The setup's stored page flag, false while it has no page row."""
        return sa.func.coalesce(
            sa.select(column)
            .where(AnalyzeModelStats.settings_id == listing.settings_id)
            .scalar_subquery(),
            False,
        )

    value = sa.func.jsonb_build_object(
        "updating",
        flag(AnalyzeModelStats.scores_updating),
        "stale",
        flag(AnalyzeModelStats.scores_stale),
    )
    statement = insert(_PARTS).values(
        listing_id=listing.listing_id, part=STATUS, digest=_STATUS_DIGEST, value=value
    )
    await session.execute(
        statement.on_conflict_do_nothing(index_elements=["listing_id", "part"])
    )


async def refresh_listing(session: AsyncSession, listing: PublicBenchmark) -> int:
    """Bring a listing's stored documents up to date; returns how many it wrote. A
    benchmark the stranger can no longer read raises, and leaves every part in place."""
    stored = await _stored(session, listing.listing_id)
    sources = _remembered(listing.source_digests, stored)
    prefix = f"{BYTASK}:"
    expected = {part for part in listing.source_digests if part.startswith(prefix)}
    found = {part for part in stored if part.startswith(prefix)}
    # Each chunk's digest in sources names the complete set, including the last chunk;
    # any missing or extra part rebuilds measures immediately, even during a run.
    if MEASURES in stored and (
        expected != found
        or not {_part(_part(BYTASK, key), 0) for key in MEASURED} <= found
    ):
        sources.pop(MEASURES, None)
    members = await _members(session, listing.benchmark_id)
    chunks = _chunks(members)
    documents, reads = await _task_documents(session, chunks)
    fingerprints = await _fingerprints(session, chunks)
    for number, chunk in chunks.items():
        part, fingerprint = _part(RUNS, number), fingerprints[number]
        if sources.get(part) != fingerprint:
            content = (await _run_chunk(session, chunk)).model_dump(mode="json")
            documents.append(_Document(part, content))
            sources[part] = fingerprint
    benchmark = await session.get(CustomBenchmark, listing.benchmark_id)
    assert benchmark is not None
    owner = await session.scalar(
        sa.select(User.display_name).where(User.user_id == benchmark.owner_id)
    )
    card = PublicCard(name=benchmark.name, owner=owner, task_count=len(members))
    documents.append(_Document(CARD, card.model_dump(mode="json")))
    page = (
        await session.execute(
            sa.select(
                AnalyzeModelStats.page,
                AnalyzeModelStats.page_orders,
                AnalyzeModelStats.computed_at,
                AnalyzeModelStats.board_id,
            ).where(AnalyzeModelStats.settings_id == listing.settings_id)
        )
    ).one_or_none()
    # Review (PR 1529, a version going public reaches strangers) does not hold: a run in
    # the published benchmark's groups reads for any account whatever its version's
    # visibility, and an owner's run outside them made no round once accepted.
    source = _digest(
        [benchmark.name, len(members)]
        + ([page.page, page.page_orders] if page is not None else [])
    )
    labels = _member_labels(reads)
    evidence = (
        [
            (part, digest)
            for part, digest in (
                await session.execute(
                    sa.select(AnalyzeBoardPart.part, AnalyzeBoardPart.digest)
                    .where(
                        AnalyzeBoardPart.board_id == page.board_id,
                        AnalyzeBoardPart.part.startswith(EVIDENCE, autoescape=True),
                    )
                    .order_by(AnalyzeBoardPart.part)
                )
            ).tuples()
        ]
        if page is not None and page.board_id is not None
        else []
    )
    wanted = _analysis_source(
        _digest([source, evidence]) if evidence else source, labels
    )
    absent = _ABSENT + wanted
    families = {(member.task.org, member.task.name) for member in members}
    # A built part waits for a run's end, which marks the board for a pass that builds
    # it once; a listing with no part yet builds from the scores so far, then holds.
    # A held part keeps its own `models`, which can differ from the live leaderboard's
    # rows; `means` index those `models`, never leaderboard rows.

    # A part stored under an older shape lacks the new fields, so it is rebuilt at once
    # from the scores so far, as a part with no copy is, then holds for the run's end.
    moved = listing.source_digests.get(SHAPE) != _SHAPE_DIGEST
    # The board's rebuild moves `computed_at`, so a correction the page never shows
    # (a backfilled usage value) still rebuilds the measures part.
    built = page.computed_at.isoformat() if page is not None else None
    measured = _digest([source, built])
    wants = {ANALYSIS: wanted, MEASURES: measured}
    # Review (a mid-run rebuild may read old board rows) does not hold: a marked board
    # is read from the trials, and an unmarked one as a pass with no run reads it.
    waits = {
        part: sources.get(part) not in (None, _ABSENT + want)
        and not moved
        and sources.get(part) != want
        for part, want in wants.items()
    }
    going = any(waits.values()) and await run_going_on(
        session, families, counted_trials(STRANGER)
    )
    held = {part: wait and going for part, wait in waits.items()}
    pass_count("listing_hold_analysis", int(held[ANALYSIS]))
    pass_count("listing_hold_measures", int(held[MEASURES]))
    stale = {LEADERBOARD: moved or sources.get(LEADERBOARD) != source} | {
        part: (moved or sources.get(part) not in (want, _ABSENT + want))
        and not held[part]
        for part, want in wants.items()
    }
    items = await _stranger_items(session, listing) if any(stale.values()) else []
    # Both sections read the same stranger selection, so it is taken once per pass.
    chosen = (
        await page_selection(session, benchmark, listing.settings_id, STRANGER, items)
        if items and (stale[ANALYSIS] or stale[MEASURES])
        else None
    )
    if stale[LEADERBOARD]:
        board = _leaderboard(items, benchmark.name, len(members))
        documents.append(_Document(LEADERBOARD, board.model_dump(mode="json")))
        sources[LEADERBOARD] = source
    # The landing's Analysis section draws this part and stays hidden while it is
    # absent, so the part can be stored before that page reads it.
    if stale[ANALYSIS]:
        analysis = None
        if items:
            sectors, keys = await public_sectors(
                session, benchmark, listing.settings_id, STRANGER, items, labels, chosen
            )
            analysis = _analysis(sectors, keys, items)
        if analysis is None:
            sources[ANALYSIS] = absent
        else:
            documents.append(_Document(ANALYSIS, analysis.model_dump(mode="json")))
            sources[ANALYSIS] = wanted
    if stale[MEASURES]:
        for name in tuple(sources):
            if name.startswith(prefix):
                del sources[name]
        if items:
            configs, rounds, keys, published, cells = await public_measures(
                session,
                benchmark,
                listing.settings_id,
                STRANGER,
                items,
                MEASURED,
                chosen,
            )
            measures = _measures(configs, rounds, keys, published, items)
            documents.append(_Document(MEASURES, measures.model_dump(mode="json")))
            for name, task_part in _by_task(cells, keys, published, members).items():
                document = _Document(name, task_part.model_dump(mode="json"))
                documents.append(document)
                sources[name] = document.digest
            sources[MEASURES] = measured
        else:
            sources[MEASURES] = _ABSENT + measured
    await _store_status(session, listing)
    named = {CARD, LEADERBOARD, STATUS} | {
        _part(kind, number) for kind in (TASKS, RUNS) for number in chunks
    }
    for part, want in wants.items():
        if sources.get(part) == want or (held[part] and part in stored):
            named.add(part)
    # The per-task parts are built, held and dropped with `measures`.
    if MEASURES in named:
        named |= {part for part in sources if part.startswith(prefix)}
    written = await _store(
        session, listing.listing_id, documents, set(stored) - named, stored
    )
    digests = _remembered(sources, named)
    # `_remembered` keeps source digests only, so the shape is set here. Review (a kept
    # part under it) does not hold: a moved listing holds none, so every part rebuilds.
    digests[SHAPE] = _SHAPE_DIGEST
    listing.source_digests = digests
    # `now()` is the transaction's start, which comes before every read this refresh
    # made, so a setup stamped after it is newer than what it read (`behind_listings`).
    listing.refreshed_at = await session.scalar(sa.select(sa.func.now()))
    await session.flush()
    return written


async def refresh_listed(
    sessions: async_sessionmaker[AsyncSession], benchmark_id: UUID
) -> None:
    """Refresh a benchmark's listing, if it has one, in its own transaction; a failure
    raises for the pass's retry and leaves `refreshed_at` stale for the admin to see."""
    async with sessions() as session, session.begin():
        # Locked before any read, so two passes of one listing run in turn; NO KEY keeps
        # the key check free for the status trigger's insert of the first status part.
        listing = await session.scalar(
            sa.select(PublicBenchmark)
            .where(PublicBenchmark.benchmark_id == benchmark_id)
            .with_for_update(key_share=True)
        )
        if listing is not None:
            await refresh_listing(session, listing)


async def ask_unsourced_listings(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Ask the refresh of each listing missing a `SOURCED` digest or on an older
    `SHAPE`, so a deployment adding a part or field reaches it; a count."""
    # A pass that raises keeps no digest, so its listing is asked again each deployment,
    # as a board whose build fails is; a pass that commits keeps them all (`SOURCED`).
    async with sessions() as session, session.begin():
        listed = list(
            await session.scalars(
                sa.select(PublicBenchmark.benchmark_id).where(
                    ~PublicBenchmark.source_digests.has_all(array(SOURCED))
                    | PublicBenchmark.source_digests[SHAPE].astext.is_distinct_from(
                        _SHAPE_DIGEST
                    )
                )
            )
        )
        request_rebuilds(
            session,
            [(LISTING, listed_id) for listed_id in listed],
            cause="listing_recovery",
        )
    return len(listed)


async def behind_listings(session: AsyncSession) -> set[tuple[str, UUID]]:
    """Each listing never refreshed, or whose setup was stamped built after its last
    refresh began, as the start pass's owners, so a lost or failed start recovers."""
    # Review (PR 07, move the listing asks out of this oversized module) does not
    # hold: main kept the listing's asks (`ask_unsourced_listings`) and refresh here,
    # beside its builder, and no repo rule sets a module's size; these follow them.
    # The stamp, not the board's own time: a build's time is its transaction's start,
    # so a refresh that read the old board during the build can be later than it.
    behind = await session.scalars(
        sa.select(PublicBenchmark.benchmark_id)
        .outerjoin(
            LeaderboardModelSettings,
            LeaderboardModelSettings.id == PublicBenchmark.settings_id,
        )
        .where(
            PublicBenchmark.refreshed_at.is_(None)
            | (LeaderboardModelSettings.computed_at > PublicBenchmark.refreshed_at)
        )
    )
    return {(LISTING, benchmark_id) for benchmark_id in behind}


async def ask_pass_listing(
    sessions: async_sessionmaker[AsyncSession], benchmark_id: UUID
) -> None:
    """Ask the refresh of a benchmark's listing, if it has one, as any pass of the
    benchmark starts; the listing's own workflow runs it, so the pass never holds it."""
    async with sessions() as session, session.begin():
        listed = await session.scalar(
            sa.select(PublicBenchmark.benchmark_id).where(
                PublicBenchmark.benchmark_id == benchmark_id
            )
        )
        if listed is not None:
            request_rebuilds(session, [(LISTING, benchmark_id)], cause="listing_pass")


async def ask_setup_listing(
    session: AsyncSession, settings_id: UUID, *, final: bool
) -> None:
    """Ask the refresh of the listing that reads this setup's board, once this session's
    commit lands; a setup no listing reads asks nothing."""
    listed = await session.scalars(
        sa.select(PublicBenchmark.benchmark_id).where(
            PublicBenchmark.settings_id == settings_id
        )
    )
    # A *final* board, which leaves no mark, is the event the listing waits for, so it
    # skips the gap as a run's last job does; a mark left means another build follows.
    owners = [(LISTING, benchmark_id) for benchmark_id in listed]
    request_rebuilds(session, owners, run_finished=final, cause="listing_setup")


def ask_listings_on_commit(sync_session: Session) -> None:
    """`before_commit` listener: ask the refresh of each listed benchmark this commit
    asks a pass for, beside that pass; a savepoint release fires it and is skipped."""
    session = async_session(sync_session)
    if session is None or sync_session.in_nested_transaction():
        return
    # Review (PR 07, an extra read on every asking commit) does not hold: measured at
    # 1.121x (+0.18 ms) on a mark-and-ask commit, approved at the lane's review.
    frame = root_rebuild_frame(sync_session)
    asked = {owner for kind, owner in frame.owners if kind == "benchmark"}
    if not asked:
        return
    listed = set(
        await_only(
            session.scalars(
                sa.select(PublicBenchmark.benchmark_id).where(
                    PublicBenchmark.benchmark_id.in_(asked)
                )
            )
        )
    )
    # A run's last job skips its listing's gap too, as it skips the benchmark's.
    # Review (PR 07, a run's end refreshes twice, first from the old board) does not
    # hold as a defect: that refresh shows the board as stored, and the final stamp's
    # refresh, past the gap, follows as soon as the pass stores the new one.
    ended = {
        owner
        for kind, owner in frame.run_finished
        if kind == "benchmark" and owner in listed
    }
    request_rebuilds(
        session,
        [(LISTING, owner) for owner in ended],
        run_finished=True,
        cause="listing_commit",
    )
    request_rebuilds(
        session, [(LISTING, owner) for owner in listed - ended], cause="listing_commit"
    )
