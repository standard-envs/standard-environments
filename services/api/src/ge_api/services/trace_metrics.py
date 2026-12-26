"""Cached numeric trajectory projections without message bodies."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from ge_api.db.tables import (
    JobSubmission,
    Trial,
    TrialMetricProjection,
)
from ge_api.schemas import TraceProjectionRead
from ge_api.services.gateway_ttft import TTFT_METRIC_KEYS
from ge_api.services.run_outputs import LaneOutputStorage
from ge_api.services.score_drain import leave_to_drain
from ge_api.services.session_ttft import session_ttft
from ge_api.services.trace_metrics_missing_output import (
    # Review note: private, as only this module uses them (see owned_run_deletion.py)
    _empty_trace_marker,
    _local_output_absent,
    _mark_missing_local_output,
    _marker_still_current,
    _stale_projection,
)
from ge_api.services.trace_outline import (
    mapping,
    objects,
    step_results,
    trajectory_harness,
)
from ge_api.services.trace_outline import (
    outline_row as outline_row,
)
from ge_api.services.trace_outline import (
    step_outline as step_outline,
)
from ge_api.services.trace_tool_metrics import (
    MAX_TOOL_MAP_ENTRIES,
    RESULT_ERROR_FIELDS,
    TraceProjectionLimitExceeded,
    bounded_key,
    count_key,
    invocations,
    label_key,
    shell_classes,
    tool_errors,
    tool_usage,
)
from ge_api.services.transcript_projection import run_in_projection_slot
from ge_api.services.trial_artifacts import (
    AGENT_PHASE,
    ResolvedTrialArtifacts,
    _listed_entries,
    locate_trial_artifacts,
    project_single_step_transcript,
    projection_eligible,
    read_trajectory_metrics_source,
    resolve_trial_artifacts,
    trial_traces_visible_to,
    with_agent_tree,
)
from ge_cli_core.scrubber import scrub
from ge_core.harbor.step_agents import steps_with_agent
from ge_core.harbor.trajectory_metrics import (
    WRITE_TOTAL_KEYS,
    metric_number,
    metric_sum,
)
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import TooLarge

logger = logging.getLogger(__name__)

# One version covers every harness, so raising it marks every stored projection stale
# and the start pass re-extracts each one once, even where the extraction is unchanged.
EXTRACTOR_VERSION = 11
#: Version 11 added session times to version 10's measures. Raise this floor when
#: a change invalidates earlier figures or makes their format incompatible.
OLDEST_COMPATIBLE_EXTRACTOR = 10
#: Incident 2026-11-22 (#2155): 300 KB of x/n/n grew to 100,000 steps and 22.4 MB heap.
MAX_METRIC_FOLD_BYTES = 64 * 1024 * 1024
#: Token counts a harness records only in a step's `metrics.extra`, by each harness's
#: path (Claude Code, mini-swe-agent, Codex, OpenCode); the first path present wins.
STEP_TOKEN_EXTRAS: dict[str, tuple[tuple[str, ...], ...]] = {
    "reasoning_tokens": (
        ("output_tokens_details", "thinking_tokens"),
        ("completion_tokens_details", "reasoning_tokens"),
        ("reasoning_output_tokens",),
        ("reasoning_tokens",),
        ("thoughts_tokens",),
    ),
    "cache_write_tokens": (
        ("cache_creation_input_tokens",),
        ("cache_write_input_tokens",),
        ("cache_write_tokens",),
        ("prompt_tokens_details", "cache_write_tokens"),
    ),
}
#: The same counts sealed as trajectory totals in `final_metrics.extra` (Codex,
#: Grok Build, mini-swe-agent); a sealed total wins over the sum of turns.
FINAL_TOKEN_EXTRAS: dict[str, tuple[str, ...]] = {
    "reasoning_tokens": ("total_reasoning_tokens", "reasoning_output_tokens"),
    "cache_write_tokens": WRITE_TOTAL_KEYS,
}
#: Trials re-read at once by the worker's start-up refresh: the backfill CLI's default,
#: which took the full 3,280-trial backlog in one pass on 2026-10-17.
REFRESH_CONCURRENCY = 8
#: What a refresh runs per trial: `save_trial_metrics`, `save_trial_records`.
TrialSaver = Callable[..., Awaitable[dict[str, Any] | None]]
#: Told the run and the tree (`stored`, `local`, `none`) of a read that stored nothing.
Unsaved = Callable[[UUID, str], None]
_TRACE_READ_LOCKS = tuple(asyncio.Lock() for _ in range(64))
MAX_TRACE_PROJECTION_BYTES = 1_048_576
_PROJECTION_LIMIT_REFUSAL = {"state": "unavailable", "reason": "projection_limit"}
_COUNT_MAPS = (
    "tools",
    "inner_tools",
    "commands",
    "shell_classes",
    "skills",
    "mcp_servers",
    "stop_reasons",
    "models",
)


def check_projection_limits(document: dict[str, Any]) -> None:
    """Reject oversized maps and projections without returning partial totals."""
    if not isinstance(document, dict):
        raise TraceProjectionLimitExceeded("projection_limit")
    for field in (*_COUNT_MAPS, "step_metrics", "metrics"):
        values = document.get(field)
        if isinstance(values, dict):
            if len(values) > MAX_TOOL_MAP_ENTRIES:
                raise TraceProjectionLimitExceeded("projection_limit")
            for key in values:
                bounded_key(str(key))
    try:
        # In one step: the piece-by-piece encoder held the event loop (2026-12-24).
        # Review finding (an oversized document is encoded whole) costs little: a saved
        # row is at most 1 MiB, and only the read that extracts a trace can meet a
        # larger one, in the extraction's thread (20 MiB: 117 ms instead of 23).
        size = len(json.dumps(document, ensure_ascii=False).encode())
    except UnicodeEncodeError as error:
        raise TraceProjectionLimitExceeded("projection_limit") from error
    if size > MAX_TRACE_PROJECTION_BYTES:
        raise TraceProjectionLimitExceeded("projection_limit")


def source_revision(trial: Trial, job: JobSubmission) -> str:
    """Bind a cache entry to retained evidence and its recorded completion state."""
    return revision_of(
        trial.artifacts_digest, job.output_dir, trial.finished_at, trial.harbor_payload
    )


def revision_of(
    artifacts_digest: str | None,
    output_dir: str | None,
    finished_at: datetime | None,
    harbor_payload: Any,
) -> str:
    """Hash the source fields a saved projection is bound to."""
    values = [artifacts_digest, output_dir, str(finished_at), harbor_payload]
    return hashlib.sha256(
        json.dumps(values, sort_keys=True, default=str).encode()
    ).hexdigest()


def _complete_trace(trace: TraceProjectionRead) -> bool:
    """Require counts and turns so absent maps cannot read as zeros."""
    required = {*_COUNT_MAPS, "trace_steps", "step_metrics"}
    if trace.trace_status != "available" or not required <= trace.model_fields_set:
        return False
    for key in ("steps", "tool_calls"):
        count = trace.metrics.get(key)
        if count is None or count.value is None or count.covered != count.eligible:
            return False
    return True


def current_projection(
    cached: TrialMetricProjection | None, revision: str, *, allow_prior: bool = False
) -> dict[str, Any] | None:
    """Read the same evidence. Scores and viewers may use a complete older projection
    while the saver still requires the current extractor."""
    if cached is None or cached.source_revision != revision:
        return None
    prior = cached.extractor_version != EXTRACTOR_VERSION
    if prior and not (
        allow_prior
        and OLDEST_COMPATIBLE_EXTRACTOR <= cached.extractor_version < EXTRACTOR_VERSION
    ):
        return None
    try:
        check_projection_limits(cached.document)
        trace = TraceProjectionRead.model_validate(
            cached.document, strict=True if prior else None
        )
        if prior and not _complete_trace(trace):
            return None
        document = trace.model_dump(exclude_unset=True)
        check_projection_limits(document)
        return document
    except (ValidationError, TraceProjectionLimitExceeded):
        return None


def measurement(
    value: Any, source: str = "primary ATIF trace", covered: int = 1, eligible: int = 1
) -> dict[str, Any]:
    """Keep missing measurements separate from measured zero."""
    return {"value": value, "source": source, "covered": covered, "eligible": eligible}


def step_token_extra(step: dict[str, Any], key: str) -> int | float | None:
    """One `STEP_TOKEN_EXTRAS` count of an agent step, from the first path present."""
    for path in STEP_TOKEN_EXTRAS[key]:
        value: Any = mapping(mapping(step.get("metrics")).get("extra"))
        for part in path:
            value = mapping(value).get(part) if isinstance(value, dict) else None
        if (number := metric_number(value, count=True)) is not None:
            return number
    return None


def sealed_total(extras: list[Any], names: tuple[str, ...]) -> int | float | None:
    """One sealed count summed over every source's `final_metrics.extra`; None
    unless each source sealed it."""
    totals = []
    for extra in extras:
        found = next(
            (
                n
                for name in names
                if (n := metric_number(mapping(extra).get(name), count=True))
                is not None
            ),
            None,
        )
        if found is None:
            return None
        totals.append(found)
    return metric_sum(totals, count=True)


def label_counts(values: list[Any]) -> dict[str, int]:
    """Count recorded string labels, such as each turn's model or stop reason."""
    counts: Counter[str] = Counter()
    for value in values:
        if isinstance(value, str) and value:
            count_key(counts, label_key(value))
    return dict(counts)


def compact_trajectory(
    document: dict[str, Any],
    *,
    source_finals: list[Any] | None = None,
    readable_source_names: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Extract ordered agent-turn metrics and counts without transcript text."""
    steps = [
        s
        for s in objects(document.get("steps"))
        if isinstance(s, dict) and not s.get("is_copied_context")
    ]
    agents = [s for s in steps if s.get("source") == "agent"]
    calls = [c for s in steps for c in objects(s.get("tool_calls"))]
    tools: Counter[str] = Counter()
    for call in calls:
        count_key(tools, str(call.get("function_name", "unknown")))
    llm = [
        n
        for s in agents
        if (n := metric_number(s.get("llm_call_count"), count=True)) is not None
    ]
    agent = mapping(document.get("agent"))
    coverage = mapping(mapping(document.get("extra")).get("_ge_retained_metrics"))
    total = metric_number(coverage.get("total_trajectories"), count=True)
    observed = metric_number(coverage.get("observed_trajectories"), count=True)
    eligible = int(total) if total is not None else 1
    covered = min(int(observed) if observed is not None else 1, eligible)
    harness = trajectory_harness(document)
    inner, commands = tool_usage(calls, harness)
    # A turn naming no model ran the trajectory's own, when it names one. A combined
    # multi-step document keeps only the first source's agent, which is right: a trial
    # row carries one agent_name and model_name (ix_trials_agent_model), so every
    # source of one trial ran the same model.
    trajectory_model = agent.get("model_name")
    turn_models = [
        s["model_name"]
        if isinstance(s.get("model_name"), str) and s["model_name"]
        else trajectory_model
        for s in agents
    ]
    # Read results only where a harness records failures; nothing else uses them.
    results = step_results(steps) if (harness or "") in RESULT_ERROR_FIELDS else []
    errors = tool_errors(results, harness)
    # Only the reader supplies per-source finals; a combined document seals none.
    finals = source_finals or [document.get("final_metrics")]
    costs = [mapping(final).get("total_cost_usd") for final in finals]
    final_costs = [n for value in costs if (n := metric_number(value)) is not None]
    final_cost = metric_sum(final_costs)
    llm_total = metric_sum(llm, count=True) if covered == eligible else None
    result: dict[str, Any] = {
        "trace_status": "available" if covered == eligible else "unavailable",
        "metrics": {
            "tool_calls": measurement(
                len(calls) if covered == eligible else None,
                covered=covered,
                eligible=eligible,
            ),
            "steps": measurement(
                len(steps) if covered == eligible else None,
                covered=covered,
                eligible=eligible,
            ),
            "llm_calls": measurement(
                llm_total,
                "ATIF steps",
                len(llm) if llm_total is not None else 0,
                len(agents),
            ),
            "trace_cost_usd": measurement(
                final_cost,
                "primary ATIF final_metrics.total_cost_usd",
                len(final_costs) if final_cost is not None else 0,
                eligible,
            ),
        },
        "tools": dict(tools),
        "inner_tools": inner,
        "commands": commands,
        "shell_classes": shell_classes(calls, harness),
        **invocations(calls, harness),
        "skill_reads": True,
        "stop_reasons": label_counts(
            [mapping(s.get("extra")).get("stop_reason") for s in agents]
        ),
        "models": label_counts(turn_models),
        "trace_metadata": {
            "schema_version": str(document.get("schema_version", "unknown")),
            "agent": str(agent.get("name", "unknown")),
            "version": str(agent["version"])
            if agent.get("version") is not None
            else None,
            "model": str(agent["model_name"])
            if agent.get("model_name") is not None
            else None,
        },
    }
    if errors is not None:
        result["metrics"]["tool_errors"] = measurement(
            errors[0],
            "ATIF observation result extra",
            errors[1],
            max(len(results), len(calls)),  # a call whose result never arrived counts
        )
    extras = [mapping(final).get("extra") for final in finals]
    for key in STEP_TOKEN_EXTRAS:
        total = sealed_total(extras, FINAL_TOKEN_EXTRAS[key])
        if total is not None:
            result["metrics"][key] = measurement(
                total, "ATIF final_metrics.extra", eligible, eligible
            )
            continue
        counts = [n for s in agents if (n := step_token_extra(s, key)) is not None]
        if counts:
            result["metrics"][key] = measurement(
                metric_sum(counts, count=True),
                "ATIF step metrics extra",
                len(counts),
                len(agents),
            )
    groups: dict[str, list[dict[str, Any]]] = {
        name: [] for name in readable_source_names
    }
    for step in steps:
        raw_name = mapping(step.get("extra")).get("trajectory_name")
        name = raw_name.removeprefix("steps/") if isinstance(raw_name, str) else "root"
        groups.setdefault(name, []).append(step)
    result["step_metrics"] = {
        name: {
            "turns": sum(s.get("source") == "agent" for s in rows),
            "tool_calls": sum(len(objects(s.get("tool_calls"))) for s in rows),
        }
        for name, rows in groups.items()
    }
    if covered != eligible:
        for field in _COUNT_MAPS:
            result[field] = {}
        result["metrics"] = {
            key: value
            for key, value in result["metrics"].items()
            if key in {"tool_calls", "steps"}
        }
    if covered == eligible:
        result["trace_steps"] = [
            {
                "turn": i + 1,
                **{
                    target: metric_number(mapping(s.get("metrics")).get(field))
                    for target, field in (
                        ("input_tokens", "prompt_tokens"),
                        ("output_tokens", "completion_tokens"),
                        ("cached_tokens", "cached_tokens"),
                        ("cost_usd", "cost_usd"),
                    )
                },
                **{key: step_token_extra(s, key) for key in STEP_TOKEN_EXTRAS},
                "model": label_key(model) if isinstance(model, str) else None,
                "at": label_key(s["timestamp"])
                if isinstance(s.get("timestamp"), str)
                else None,
            }
            for i, (s, model) in enumerate(zip(agents, turn_models, strict=True))
        ]
    check_projection_limits(result)
    return result


@dataclass(frozen=True)
class MetricsExtraction:
    """Numeric projection and evidence of a terminal refusal or empty result."""

    document: dict[str, Any] | None
    terminal_refusal: bool = False
    terminal_empty: bool = False


def extract_metrics(
    resolved: ResolvedTrialArtifacts, step_names: list[str] | None = None
) -> dict[str, Any] | None:
    """Expose extracted measurements without internal cache-admission metadata."""
    return extract_metrics_result(resolved, step_names).document


def extract_metrics_result(
    resolved: ResolvedTrialArtifacts, step_names: list[str] | None = None
) -> MetricsExtraction:
    """Use the same sealed and native transcript sources as the trajectory viewer."""
    source = read_trajectory_metrics_source(
        resolved, step_names=step_names, report_empty=True
    )
    document = source.document if source is not None else None
    terminal_refusal = source.terminal_refusal if source is not None else False
    readable_source_names = source.readable_source_names if source is not None else ()
    source_finals = list(source.source_final_metrics) if source is not None else []
    terminal_empty = source is not None and not document and resolved.tree is not None
    if (
        not step_names
        and projection_eligible(resolved.agent_name)
        and (
            document is None
            or (isinstance(document.get("steps"), list) and len(document["steps"]) == 1)
        )
    ):
        try:
            projected = project_single_step_transcript(
                resolved.trial_dir,
                resolved.agent_name,
                resolved.tree,
                max_bytes=MAX_METRIC_FOLD_BYTES,
                raise_on_limit=True,
            )
        except TooLarge:
            document = None
            projected = None
            terminal_refusal = True
        if projected is not None:
            document = {**(document or {}), **projected.model_dump(mode="json")}
            source_finals.clear()
            readable_source_names = ("root",)
            terminal_refusal = False
        elif resolved.tree is not None:
            # A root alongside steps may allow a failed native fold to recover.
            root = resolved.trial_dir / "agent/trajectory.json"
            terminal_empty = (
                terminal_empty and root.as_posix() not in resolved.tree.entries
            )
    projection = (
        json.loads(
            scrub(
                json.dumps(
                    compact_trajectory(
                        document,
                        source_finals=source_finals or None,
                        readable_source_names=readable_source_names,
                    )
                )
            )
        )
        if document
        else None
    )
    if document and projection is not None:
        model = mapping(document.get("agent")).get("model_name")
        # Review finding (skip this when the gateway timed the trial) does not hold:
        # gateway calls are deleted 30 days after they are stored or on request, and the
        # trial then falls back to this value, which no later pass would add (ADR-0035).
        first = session_ttft(resolved, step_names, model, MAX_METRIC_FOLD_BYTES)
        if first is not None:
            values, timed, calls = first
            for key, value in zip(TTFT_METRIC_KEYS, values, strict=True):
                projection["metrics"][key] = measurement(
                    value, "the CLI's saved session", timed, calls
                )
    return MetricsExtraction(
        projection,
        terminal_refusal,
        terminal_empty=terminal_empty and projection is None and not terminal_refusal,
    )


async def extract_async(
    resolved: ResolvedTrialArtifacts, step_names: list[str]
) -> MetricsExtraction:
    """Finish blocking reads before releasing their storage client and slot; the
    read can re-fold a transcript, so it holds a shared projection slot too."""
    return await run_in_projection_slot(
        lambda: extract_metrics_result(resolved, step_names)
    )


async def authorized_trial(
    session: AsyncSession,
    principal: Principal,
    trial_id: UUID,
    *,
    lock: bool = False,
    shared: bool = False,
) -> tuple[Trial, JobSubmission] | None:
    """Authorize cache reads; `lock` holds the job against a purge and other writers
    before a write, and `shared` against a purge only; an FK check passes either."""
    query = (
        sa.select(Trial, JobSubmission)
        .join(JobSubmission, Trial.job_id == JobSubmission.job_id)
        .where(
            Trial.trial_id == trial_id,
            trial_traces_visible_to(principal),
            JobSubmission.purged_at.is_(None),
        )
        .execution_options(populate_existing=True)
    )
    if lock:
        query = (
            query.with_for_update(read=True, of=JobSubmission)
            if shared
            else query.with_for_update(key_share=True, of=JobSubmission)
        )
    row = (await session.execute(query)).first()
    return (row[0], row[1]) if row else None


async def store_metrics(
    session: AsyncSession,
    trial_id: UUID,
    revision: str,
    document: dict[str, Any],
    *,
    replace_if: sa.ColumnElement[bool] | None = None,
) -> bool:
    """Report whether the upsert wrote a projection under its optional guard."""
    check_projection_limits(document)
    statement = insert(TrialMetricProjection).values(
        trial_id=trial_id,
        source_revision=revision,
        extractor_version=EXTRACTOR_VERSION,
        document=document,
    )
    result = await session.execute(
        statement.on_conflict_do_update(
            index_elements=["trial_id"],
            where=replace_if,
            set_={
                "source_revision": statement.excluded.source_revision,
                "extractor_version": statement.excluded.extractor_version,
                "document": statement.excluded.document,
            },
        )
    )
    return bool(cast(sa.CursorResult[Any], result).rowcount)


async def read_metrics(
    session: AsyncSession,
    principal: Principal,
    trial_id: UUID,
    artifact_storage: ObjectStorage,
    original_artifact_storage: ObjectStorage,
    lane_outputs: LaneOutputStorage,
) -> dict[str, Any] | None:
    """Serialize each trial's cache fill with a fixed-size pool of lock stripes; the
    drain projects what it saves, so no reader waits for that."""
    leave_to_drain(session)
    async with _TRACE_READ_LOCKS[trial_id.int % len(_TRACE_READ_LOCKS)]:
        return await _read_metrics_locked(
            session,
            principal,
            trial_id,
            artifact_storage,
            original_artifact_storage,
            lane_outputs,
        )


async def _read_metrics_locked(
    session: AsyncSession,
    principal: Principal,
    trial_id: UUID,
    artifact_storage: ObjectStorage,
    original_artifact_storage: ObjectStorage,
    lane_outputs: LaneOutputStorage,
) -> dict[str, Any] | None:
    """Authorize the viewer for the cache read and for the trace tree alike."""
    return await _project_metrics(
        session,
        trial_id,
        lambda lock: authorized_trial(
            session, principal, trial_id, lock=lock, shared=True
        ),
        lambda: resolve_trial_artifacts(
            session,
            principal,
            trial_id,
            storage=artifact_storage,
            original_storage=original_artifact_storage,
            lane_output_storage=lane_outputs,
            # These labels (model and tool names, stop reasons) are pattern-masked only:
            # exact masking needs the secret store in every builder of the saved copy.
            secrets=None,
        ),
        partial(
            _locate_agent_tree,
            session,
            storage=artifact_storage,
            lane_output_storage=lane_outputs,
        ),
    )


async def _locate_agent_tree(
    session: AsyncSession,
    trial: Trial,
    *,
    storage: ObjectStorage | None,
    lane_output_storage: LaneOutputStorage | None,
) -> ResolvedTrialArtifacts | None:
    """The agent-phase tree of an already authorized *trial*, or None (STA-170)."""
    return await locate_trial_artifacts(
        session,
        trial,
        storage=storage,
        lane_output_storage=lane_output_storage,
        phase=AGENT_PHASE,
    )


async def finished_trial(
    session: AsyncSession, trial_id: UUID, *, lock: bool = False
) -> tuple[Trial, JobSubmission] | None:
    """A trial and its unpurged job with no viewer, for saving metrics at finish."""
    query = (
        sa.select(Trial, JobSubmission)
        .join(JobSubmission, Trial.job_id == JobSubmission.job_id)
        .where(Trial.trial_id == trial_id, JobSubmission.purged_at.is_(None))
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update(read=True, of=JobSubmission)
    row = (await session.execute(query)).first()
    return (row[0], row[1]) if row else None


async def save_trial_metrics(
    session: AsyncSession,
    trial_id: UUID,
    *,
    storage: ObjectStorage | None = None,
    original_storage: ObjectStorage | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
    unsaved: Unsaved | None = None,
) -> dict[str, Any] | None:
    """Extract and save a finished trial's metrics so no viewer waits for them;
    *unsaved* is told of a read that stored nothing."""

    async def locate() -> ResolvedTrialArtifacts | None:
        """Locate the trace tree of the trial loaded without a viewer."""
        loaded = await finished_trial(session, trial_id)
        if loaded is None:
            return None
        resolved = await locate_trial_artifacts(
            session,
            loaded[0],
            storage=storage,
            original_storage=original_storage,
            lane_output_storage=lane_output_storage,
        )
        return resolved

    async with _TRACE_READ_LOCKS[trial_id.int % len(_TRACE_READ_LOCKS)]:
        return await _project_metrics(
            session,
            trial_id,
            lambda lock: finished_trial(session, trial_id, lock=lock),
            locate,
            partial(
                _locate_agent_tree,
                session,
                storage=storage,
                lane_output_storage=lane_output_storage,
            ),
            unsaved,
            saving=True,
        )


async def refresh_trials(
    scope: Callable[[], AbstractAsyncContextManager[AsyncSession]],
    trial_ids: Sequence[UUID],
    *,
    saver: TrialSaver,
    storage: ObjectStorage | None,
    lane_output_storage: LaneOutputStorage | None,
    original_storage: ObjectStorage | None = None,
    concurrency: int,
    report: Callable[[UUID, Exception], None],
) -> Counter[str]:
    """Save each trial with *saver* in its own session, `concurrency` at a time; a
    failure is rolled back, reported and counted, and the rest still save."""
    pending = iter(trial_ids)
    outcomes: Counter[str] = Counter()

    async def save(trial_id: UUID) -> None:
        """Save one trial; a failure anywhere in its scope, commit included, is
        rolled back where a session exists, reported and counted."""
        try:
            async with scope() as session:
                try:
                    result = await saver(
                        session,
                        trial_id,
                        storage=storage,
                        original_storage=original_storage,
                        lane_output_storage=lane_output_storage,
                    )
                except Exception:
                    await session.rollback()
                    raise
            outcomes[result["state"] if result else "gone"] += 1
        except Exception as exc:  # noqa: BLE001 -- report and continue the refresh
            report(trial_id, exc)
            outcomes["failed"] += 1

    async def worker() -> None:
        """Take the next trial until none remain; the workers share one iterator."""
        for trial_id in pending:
            await save(trial_id)

    await asyncio.gather(*(worker() for _ in range(concurrency)))
    return outcomes


def trial_scope(
    sessions: async_sessionmaker[AsyncSession],
) -> Callable[[], AbstractAsyncContextManager[AsyncSession]]:
    """One session per trial that commits on success, as `session_scope` does; the
    saver closes and commits it itself, so no `begin()` block wraps it."""

    @asynccontextmanager
    async def scope() -> AsyncIterator[AsyncSession]:
        """Open the trial's session and commit what the saver left."""
        async with sessions() as session:
            yield session
            await session.commit()

    return scope


async def refresh_stale(
    sessions: async_sessionmaker[AsyncSession],
    *,
    label: str,
    find: Callable[[AsyncSession], Awaitable[list[UUID]]],
    saver: TrialSaver,
    storage: ObjectStorage | None,
    lane_output_storage: LaneOutputStorage | None,
    original_storage: ObjectStorage | None = None,
    concurrency: int = REFRESH_CONCURRENCY,
) -> Counter[str]:
    """One start-up pass of the worker over the trials *find* lists, each saved by
    *saver*; *label* names the pass in its log lines."""
    try:
        async with sessions() as session:
            trial_ids = await find(session)
    except Exception as exc:  # noqa: BLE001 -- the next worker start retries it
        logger.warning("%s refresh unavailable type=%s", label, type(exc).__name__)
        return Counter()
    outcomes = await refresh_trials(
        trial_scope(sessions),
        trial_ids,
        saver=saver,
        storage=storage,
        lane_output_storage=lane_output_storage,
        original_storage=original_storage,
        concurrency=concurrency,
        report=lambda trial_id, exc: logger.warning(
            "%s refresh failed trial=%s type=%s",
            label,
            trial_id,
            type(exc).__name__,
        ),
    )
    logger.info("%s refresh %s", label, dict(outcomes))
    return outcomes


async def stale_trial_ids(
    session: AsyncSession,
    stored: Any,
    versions: Mapping[str, int],
    *,
    current: sa.ColumnExpressionArgument[bool] | None = None,
    task_ids: Sequence[UUID] | None = None,
    limit: int | None = None,
    stored_only: bool = False,
) -> list[UUID]:
    """Finished harbor-run trials, newest first, none of whose *stored* rows (narrowed
    by *current*) is on *versions* and on the revision the trial has now."""
    from ge_api.services.run_visibility import HARBOR_RUN_KIND

    joined = stored.trial_id == Trial.trial_id
    any_row = aliased(stored)
    query = (
        sa.select(
            Trial.trial_id,
            Trial.artifacts_digest,
            JobSubmission.output_dir,
            Trial.finished_at,
            Trial.harbor_payload,
            stored.source_revision,
            *(getattr(stored, name) for name in versions),
        )
        .join(JobSubmission, Trial.job_id == JobSubmission.job_id)
        .outerjoin(stored, joined if current is None else sa.and_(joined, current))
        .where(
            JobSubmission.kind == HARBOR_RUN_KIND,
            JobSubmission.purged_at.is_(None),
            Trial.finished_at.is_not(None),
            *([Trial.task_id.in_(task_ids)] if task_ids is not None else []),
            *(
                [sa.exists().where(any_row.trial_id == Trial.trial_id)]
                if stored_only
                else []
            ),
        )
        .order_by(Trial.finished_at.desc(), Trial.trial_id)
        .execution_options(yield_per=500)
    )
    missing: list[UUID] = []
    reading: UUID | None = None
    # The trial being read while none of its rows is current; its rows arrive together.
    stale: UUID | None = None
    async for row in await session.stream(query):
        if row.trial_id != reading:
            if stale is not None:
                missing.append(stale)
            if limit is not None and len(missing) >= limit:
                return missing
            reading = stale = row.trial_id
        if (
            stale is not None
            and all(getattr(row, name) == version for name, version in versions.items())
            and row.source_revision
            == revision_of(
                row.artifacts_digest,
                row.output_dir,
                row.finished_at,
                row.harbor_payload,
            )
        ):
            stale = None
    if stale is not None:
        missing.append(stale)
    return missing


def _skill_files_checked() -> sa.ColumnElement[bool]:
    """A stored trace has `skill_reads`, False when its files were gone; a marker or a
    refusal holds no trace."""
    document = TrialMetricProjection.document
    return sa.or_(
        document.has_key("skill_reads"), sa.not_(document.has_key("trace_status"))
    )


async def trials_missing_metrics(
    session: AsyncSession, *, limit: int | None = None, stored_only: bool = False
) -> list[UUID]:
    """Finished harbor-run trials with absent, stale or older-extractor metrics, or not
    checked for skill files; with `stored_only`, only those with a saved projection."""
    return await stale_trial_ids(
        session,
        TrialMetricProjection,
        {"extractor_version": EXTRACTOR_VERSION},
        current=sa.and_(_marker_still_current(), _skill_files_checked()),
        limit=limit,
        stored_only=stored_only,
    )


def _has_stored_trajectory(resolved: ResolvedTrialArtifacts) -> bool:
    """Check the manifest even for trajectories the fallback catalog cannot serve."""
    tree = resolved.tree
    return tree is not None and any(
        entry.kind == "agent-trajectory" and entry.stored_path in tree.entries
        for entry in _listed_entries(resolved)
    )


async def _project_metrics(
    session: AsyncSession,
    trial_id: UUID,
    load: Callable[[bool], Awaitable[tuple[Trial, JobSubmission] | None]],
    resolve: Callable[[], Awaitable[ResolvedTrialArtifacts | None]],
    locate_agent: Callable[[Trial], Awaitable[ResolvedTrialArtifacts | None]],
    unsaved: Unsaved | None = None,
    saving: bool = False,
) -> dict[str, Any] | None:
    """Cache extraction outcomes while source and access agree; *unsaved* is told of a
    read that stored nothing, and *saving* re-reads a trace not checked for skills."""
    authorized = await load(False)
    if authorized is None:
        return None
    trial, job = authorized

    def stored_nothing(read: ResolvedTrialArtifacts | None) -> None:
        """Tell *unsaved* the run and the tree read: `local` is this host's tree."""
        if unsaved is not None:
            tree = (
                "none" if read is None else "local" if read.tree is None else "stored"
            )
            unsaved(job.job_id, tree)

    revision = source_revision(trial, job)
    step_names = [
        s["step_name"]
        for s in steps_with_agent(
            objects((trial.harbor_payload or {}).get("step_results"))
        )
        if isinstance(s.get("step_name"), str)
    ]
    fits = (
        sa.func.octet_length(sa.cast(TrialMetricProjection.document, sa.Text))
        <= MAX_TRACE_PROJECTION_BYTES
    )
    cached = await session.scalar(
        sa.select(TrialMetricProjection).where(
            TrialMetricProjection.trial_id == trial_id, fits
        )
    )
    if (
        cached
        and cached.source_revision == revision
        and cached.extractor_version == EXTRACTOR_VERSION
        and trial.finished_at is not None
    ):
        if cached.document == _PROJECTION_LIMIT_REFUSAL:
            return {**_PROJECTION_LIMIT_REFUSAL, "revision": revision}
        if (
            isinstance(cached.document, dict)
            and "reason" in cached.document
            and cached.document == _empty_trace_marker(trial, job)
        ):
            return {"state": "unavailable", "revision": revision}
    projection = current_projection(cached, revision, allow_prior=not saving)
    if projection is not None and ("skill_reads" in projection or not saving):
        return {"state": "available", "revision": revision, "projection": projection}
    # Release DB connections during artifact I/O; reauthorize after extraction.
    await session.close()
    resolved = await resolve()
    if resolved is None:
        stored_nothing(None)
        return {"state": "unavailable", "revision": revision}
    primary = resolved.reference
    fallback: ResolvedTrialArtifacts | None = None
    checked_agent = False

    async def agent_tree() -> ResolvedTrialArtifacts | None:
        """Remember which agent tree was checked even when it had no trajectories."""
        nonlocal fallback, checked_agent
        agent = await locate_agent(trial)
        checked_agent = True
        if agent is not None and agent.tree is not None:
            fallback = agent
        return agent

    limit_refused = terminal_empty = False
    try:
        await session.close()
        # A refused regrade's tree holds no transcript; read the agent phase's.
        resolved, _paths = await with_agent_tree(resolved, agent_tree)
        # The agent lookup reopened the connection; release it before extraction.
        await session.close()
        extracted = await extract_async(resolved, step_names)
        document = extracted.document
        limit_refused = extracted.terminal_refusal
        terminal_empty = extracted.terminal_empty
        if terminal_empty and fallback is not None and resolved is not fallback:
            terminal_empty = not await run_in_projection_slot(
                partial(_has_stored_trajectory, fallback)
            )
        if document is not None:
            check_projection_limits(document)
    except TraceProjectionLimitExceeded:
        document = None
        limit_refused = True
    finally:
        await resolved.aclose()
    output_gone = (
        (
            projection is not None
            or _stale_projection(cached, revision, EXTRACTOR_VERSION)
        )
        and document is None
        and not limit_refused
        and resolved.tree is None
        and await _local_output_absent(trial, job)
    )
    missing_local_output = output_gone and projection is None
    # The absence update checks its source in the statement, without the job lock.
    current = await load(not missing_local_output)
    if current is None:
        return None
    if revision != source_revision(*current):
        stored_nothing(resolved)
        return {"state": "pending", "revision": source_revision(*current)}
    if document is None:
        if output_gone and projection is not None:
            # Its figures stay; no later start looks for files that are gone.
            unchecked = {**projection, "skill_reads": False}
            await store_metrics(session, trial_id, revision, unchecked)
            await session.commit()
        elif limit_refused and current[0].finished_at is not None:
            await store_metrics(session, trial_id, revision, _PROJECTION_LIMIT_REFUSAL)
            await session.commit()
        elif (
            terminal_empty
            and primary is not None
            and (marker := _empty_trace_marker(*current)) is not None
            and marker["tree"] == primary.digest
            and (
                not checked_agent
                or marker["agent_tree"]
                == (
                    fallback.reference.digest
                    if fallback and fallback.reference
                    else None
                )
            )
            and current_projection(cached, revision, allow_prior=True) is None
            and (cached is None or cached.extractor_version <= EXTRACTOR_VERSION)
        ):
            # A concurrent writer may have filled the row while we read the manifest.
            replace_if = (
                sa.and_(
                    ~fits,
                    TrialMetricProjection.source_revision != revision,
                    TrialMetricProjection.extractor_version <= EXTRACTOR_VERSION,
                )
                if cached is None
                else sa.and_(
                    TrialMetricProjection.source_revision == cached.source_revision,
                    TrialMetricProjection.extractor_version == cached.extractor_version,
                    TrialMetricProjection.document == cached.document,
                )
            )
            saved = await store_metrics(
                session, trial_id, revision, marker, replace_if=replace_if
            )
            await session.commit()
            if not saved:
                stored_nothing(resolved)
        elif not (
            missing_local_output
            and cached is not None
            and await _mark_missing_local_output(
                session, *current, cached, revision, EXTRACTOR_VERSION
            )
        ):
            stored_nothing(resolved)
        return {
            "state": "unavailable",
            "revision": revision,
            **({"reason": "projection_limit"} if limit_refused else {}),
        }
    if current[0].finished_at is not None and (
        document["trace_status"] == "available" or limit_refused
    ):
        await store_metrics(session, trial_id, revision, document)
        # Publish the cache before releasing the stripe so waiting requests see it.
        await session.commit()
    else:
        stored_nothing(resolved)
    return {"state": "available", "revision": revision, "projection": document}
