"""The per-trial inputs the Analyze board reads that no registry metric carries: a
failed trial's agent failure, and a run's earlier attempts' spend, each a pure
function of rows the projector already holds, so a backfill and the projector
cannot disagree."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from itertools import batched
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONPATH, Insert, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import in_arrays, text_array
from ge_api.db.tables import (
    JobSubmission,
    Trial,
    TrialMetricProjection,
    TrialMetricValue,
    TrialOutcome,
)
from ge_api.services.agent_receipts import AGENT_STARTED, split_receipts
from ge_api.services.lock_order import lock_families
from ge_api.services.metric_registry import (
    AGENT_FAILURE,
    RETRIED_ATTEMPTS,
    RETRIED_PREFIX,
    USAGE_KEYS,
    TrialMetricInput,
    extract_metrics,
)
from ge_api.services.trace_tool_metrics import CODE_MODE_MCP
from ge_core.harbor.attempt_outcome import (
    AGENT_ENVIRONMENT_ERROR,
    ATTEMPT_FAILURE_KEY,
    ENVIRONMENT_IMAGE_UNAVAILABLE,
    PROVIDER_UNAVAILABLE,
    TASK_IMAGE_BUILD_FAILED,
    TASK_IMAGE_BUILD_SETUP_FAILED,
    recorded_exception,
)
from ge_core.harbor.error_policy import platform_ended
from ge_core.metering.payer import failure_class

logger = logging.getLogger(__name__)

#: Rows one backfill commit writes; the stored inputs are small, so a few hundred.
OUTCOMES_PER_COMMIT = 200
ROOTS_PER_COMMIT = 20
#: Families, not rows: about ten counts each on production (2026-12-22).
FAMILIES_PER_COMMIT = 50


#: Agent-phase failure codes that say the task's image never came up, so no agent ran.
IMAGE_FAILURES = frozenset(
    {
        TASK_IMAGE_BUILD_FAILED,
        TASK_IMAGE_BUILD_SETUP_FAILED,
        ENVIRONMENT_IMAGE_UNAVAILABLE,
    }
)

#: Agent-phase failure codes whose message starts with the exception's kind; any other
#: code's message can be the agent's own text.
EXCEPTION_FAILURES = frozenset({AGENT_ENVIRONMENT_ERROR, PROVIDER_UNAVAILABLE})
#: The exit code a shell gives a command it cannot find.
COMMAND_NOT_FOUND = 127


def agent_wrote_nothing(payload: Any, n_output_tokens: int | None) -> bool:
    """Whether the agent never started or its recorded output is exactly 0 tokens; an
    unrecorded count after a start, or a payload with no agent window, is unknown."""
    if n_output_tokens is not None:
        return n_output_tokens == 0
    # Review finding (a multi-step payload can name its agent windows only in its steps)
    # does not hold: Harbor's `TrialResult` always dumps a root `agent_execution`, null
    # when nothing ran; 0 of 2,139 stored multi-step attempts lack it (2026-12-22).
    if not isinstance(payload, Mapping) or "agent_execution" not in payload:
        return False
    return not any(
        isinstance(run, Mapping)
        and (run.get("agent_execution") or {}).get("started_at")
        for run in (payload, *(payload.get("step_results") or ()))
    )


def class_of_failure(
    outcome_class: str,
    failure_reason: str | None,
    payload: Any,
    n_output_tokens: int | None,
    *,
    regrade: bool = False,
) -> str | None:
    """A failed trial's class, None for any other outcome: from its job's reason, its
    Harbor *payload*, its output and whether it is a *regrade*, which runs no agent."""
    if outcome_class != "failed":
        return None
    failure = payload.get(ATTEMPT_FAILURE_KEY) if isinstance(payload, Mapping) else None
    recorded = failure if isinstance(failure, Mapping) else {}
    # The payer rule calls whatever is not the platform's `agent`; statistics split it.
    if failure_class(failure_reason) == "system":
        return "system"
    # Review finding (class a job naming only `source_agent_job_id` as a regrade) does
    # not hold: none of the 7 such live jobs has a source with a stored trial
    # (2026-12-22), so its trial is the run's one record and counts once.
    if regrade or recorded.get("phase") == "verifier":
        return "grader"
    if recorded.get("code") in IMAGE_FAILURES:
        return "system"
    if recorded.get("code") in EXCEPTION_FAILURES:
        # The kind decides even after output began (STA-1512); one that tells no cause
        # stays the agent's.
        kind, exit_code = recorded_exception(recorded.get("message"))
        if platform_ended(kind) or exit_code == COMMAND_NOT_FOUND:
            return "system"
    # A stop before the first token is not the agent's (STA-1222); a harness that
    # crashes that early is indistinguishable and joins it.
    return "system" if agent_wrote_nothing(payload, n_output_tokens) else "agent"


def agent_failure_value(outcome_class: str, failure_class_: str | None) -> float | None:
    """The agent-failure measure of one trial: 1 when the agent failed, 0 when scored,
    none for void, unscored, grading and platform failures (counted nowhere)."""
    if outcome_class == "scored":
        return 0.0
    if outcome_class == "failed" and failure_class_ == "agent":
        return 1.0
    return None


def retry_spend(
    receipts: Iterable[Mapping[str, Any]],
    root_trial_id: str,
    measured: Mapping[tuple[str, str], float],
) -> dict[str, float]:
    """What a run's earlier attempts spent: `retried:<usage key>` summed over each
    earlier receipt's trial once, and `retried_attempts` counting every earlier
    receipt, those that recorded no usage too, so their task still counts as retried.
    *measured* holds complete `(trial id, key)` values."""
    _, earlier = split_receipts(receipts, root_trial_id)
    if not earlier:
        return {}
    spend: dict[str, float] = {RETRIED_ATTEMPTS: float(len(earlier))}
    for key in USAGE_KEYS:
        values = [measured[(t, key)] for t in sorted(earlier) if (t, key) in measured]
        if values:
            spend[RETRIED_PREFIX + key] = sum(values)
    return spend


def input_rows(
    outcomes: Mapping[UUID, Mapping[str, Any]],
    measured: Mapping[tuple[UUID, str], Mapping[str, Any]],
) -> dict[tuple[UUID, str], dict[str, Any]]:
    """The `trial_metric_values` rows these outcomes add: each counted trial's
    `agent_failure`, and each root's retried spend."""
    complete = {
        (str(trial), key): row["value"]
        for (trial, key), row in measured.items()
        if row["complete"] and key in USAGE_KEYS
    }
    rows: dict[tuple[UUID, str], dict[str, Any]] = {}

    def add(trial: UUID, key: str, value: float) -> None:
        """Record one stored value."""
        rows[(trial, key)] = {
            "trial_id": trial,
            "metric_key": key,
            "value": value,
            "complete": True,
        }

    for trial, outcome in outcomes.items():
        value = agent_failure_value(outcome["outcome_class"], outcome["failure_class"])
        if value is not None:
            add(trial, AGENT_FAILURE, value)
        receipts = (outcome.get("usage") or {}).get("usage_receipts") or ()
        if outcome["root_trial_id"] == trial and receipts:
            for key, spent in retry_spend(receipts, str(trial), complete).items():
                add(trial, key, spent)
    return rows


def _selected_evidence(row: Any) -> dict[str, Any]:
    """The payload `class_of_failure` reads, holding only *row*'s selected facts."""
    evidence: dict[str, Any] = {
        ATTEMPT_FAILURE_KEY: {
            "phase": row.phase,
            "code": row.code,
            "message": row.message,
        }
    }
    if row.windowed:
        evidence["agent_execution"] = {"started_at": row.started}
    return evidence


async def misclassed_families(session: AsyncSession) -> list[tuple[str, str]]:
    """The (org, name) families holding a failed outcome stored under another class than
    `class_of_failure` gives its evidence, as projected before the rule last changed."""
    # Only the facts the rule reads: on production (read-only, 2026-12-22) the 1,996
    # whole payloads came to 22 MB, loaded at every worker start.
    failure = Trial.harbor_payload[ATTEMPT_FAILURE_KEY]
    started = sa.cast(f"$ ? ({AGENT_STARTED})", JSONPATH)
    rows = await session.execute(
        sa.select(
            TrialOutcome.task_org,
            TrialOutcome.task_name,
            TrialOutcome.failure_class,
            JobSubmission.failure_reason,
            JobSubmission.retry_of_trial_id,
            failure["phase"].astext.label("phase"),
            failure["code"].astext.label("code"),
            failure["message"].astext.label("message"),
            Trial.harbor_payload.has_key("agent_execution").label("windowed"),
            sa.func.jsonb_path_exists(Trial.harbor_payload, started).label("started"),
            Trial.n_output_tokens,
        )
        .join(Trial, Trial.trial_id == TrialOutcome.trial_id)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .where(TrialOutcome.outcome_class == "failed")
    )
    return sorted(
        {
            (row.task_org, row.task_name)
            for row in rows
            if row.failure_class
            != class_of_failure(
                "failed",
                row.failure_reason,
                _selected_evidence(row),
                row.n_output_tokens,
                regrade=row.retry_of_trial_id is not None,
            )
        }
    )


async def backfill_stored_inputs(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Store the agent-failure rows, retried spend and call counts older outcomes lack,
    from stored rows alone and queueing nothing; returns the rows written."""
    written = await _backfill_failure_rows(sessions)
    written += await _backfill_retried(sessions)
    written += await _backfill_call_counts(sessions)
    logger.info("backfilled stored board inputs rows=%d", written)
    return written


def _missing() -> Insert:
    """An insert of stored-input rows that keeps a row another writer stored after this
    pass read it missing (a second start-up pass, or the live drain)."""
    return insert(TrialMetricValue).on_conflict_do_nothing(
        index_elements=[TrialMetricValue.trial_id, TrialMetricValue.metric_key]
    )


async def _backfill_failure_rows(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Insert the `agent_failure` row of each counted outcome lacking it."""
    written = 0
    while True:
        # Commits only what it wrote: a pass with nothing to store commits nothing.
        async with sessions() as session:
            has = sa.exists().where(
                TrialMetricValue.trial_id == TrialOutcome.trial_id,
                TrialMetricValue.metric_key == AGENT_FAILURE,
            )
            rows = (
                await session.execute(
                    sa.select(
                        TrialOutcome.trial_id,
                        TrialOutcome.outcome_class,
                        TrialOutcome.failure_class,
                    )
                    .where(
                        TrialOutcome.outcome_class.in_(("scored", "failed")),
                        ~has,
                        sa.or_(
                            TrialOutcome.outcome_class == "scored",
                            TrialOutcome.failure_class == "agent",
                        ),
                    )
                    .order_by(TrialOutcome.trial_id)
                    .limit(OUTCOMES_PER_COMMIT)
                )
            ).all()
            if not rows:
                return written
            await session.execute(
                _missing(),
                [
                    {
                        "trial_id": trial,
                        "metric_key": AGENT_FAILURE,
                        "value": agent_failure_value(outcome, klass),
                        "complete": True,
                    }
                    for trial, outcome, klass in rows
                ],
            )
            await session.commit()
            written += len(rows)


async def _backfill_retried(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Insert the retried-spend rows of each root with earlier receipts lacking them."""
    written = 0
    done: set[UUID] = set()
    while True:
        async with sessions() as session:
            has = sa.exists().where(
                TrialMetricValue.trial_id == TrialOutcome.trial_id,
                TrialMetricValue.metric_key == RETRIED_ATTEMPTS,
            )
            roots = (
                await session.execute(
                    sa.select(TrialOutcome.trial_id, TrialOutcome.usage)
                    .where(
                        TrialOutcome.trial_id == TrialOutcome.root_trial_id,
                        sa.text(
                            "EXISTS (SELECT 1 FROM jsonb_array_elements("
                            "COALESCE(trial_outcomes.usage->'usage_receipts', '[]')) e"
                            " WHERE e->>'receipt_trial_id' IS NOT NULL"
                            " AND e->>'receipt_trial_id'"
                            " <> trial_outcomes.trial_id::text)"
                        ),
                        ~has,
                        TrialOutcome.trial_id.not_in(done) if done else sa.true(),
                    )
                    .order_by(TrialOutcome.trial_id)
                    .limit(ROOTS_PER_COMMIT)
                )
            ).all()
            if not roots:
                return written
            receipts = {trial: usage["usage_receipts"] for trial, usage in roots}
            earlier = {
                UUID(t)
                for trial, listed in receipts.items()
                for t in split_receipts(listed, str(trial))[1]
            }
            measured = {
                (str(t), key): value
                for t, key, value in await session.execute(
                    sa.select(
                        TrialMetricValue.trial_id,
                        TrialMetricValue.metric_key,
                        TrialMetricValue.value,
                    ).where(
                        TrialMetricValue.trial_id.in_(earlier),
                        TrialMetricValue.metric_key.in_(USAGE_KEYS),
                        TrialMetricValue.complete,
                    )
                )
            }
            inserts = [
                {"trial_id": trial, "metric_key": key, "value": value, "complete": True}
                for trial, listed in receipts.items()
                for key, value in retry_spend(listed, str(trial), measured).items()
            ]
            done |= {trial for trial, _ in roots}
            if inserts:
                await session.execute(_missing(), inserts)
                await session.commit()
                written += len(inserts)


async def _backfill_call_counts(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Count again the calls of each read code-mode trace stored without MCP calls, as
    all were before 2026-12-22, and mark the boards averaging one."""
    # Deferred: both modules import this one as they load.
    from ge_api.services.analyze_stats import mark_family_boards
    from ge_api.services.score_projection import _write_projection

    tools, calls = (sa.orm.aliased(TrialMetricValue) for _ in range(2))
    # Review findings (misses trials, trusts an outdated trace, never empties) do not
    # hold: every read trace stores its tool calls, 0 included, which the projector
    # drops with an outdated trace. A trace whose MCP calls stay unknown is found at
    # each start and written at none (none on production, read-only, 2026-12-22).
    uncounted = sa.and_(
        Trial.agent_name.in_(CODE_MODE_MCP),
        tools.metric_key == "tool_calls",
        ~sa.exists().where(
            calls.trial_id == tools.trial_id, calls.metric_key == "mcp_calls"
        ),
    )
    # Boards average scored attempts alone, and a regrade's calls are its run's.
    scored = sa.orm.aliased(TrialOutcome)
    averaged = sa.exists().where(
        scored.root_trial_id == TrialOutcome.root_trial_id,
        scored.outcome_class == "scored",
        scored.eligible,
    )
    async with sessions() as session:
        found = await session.execute(
            sa.select(TrialOutcome.task_org, TrialOutcome.task_name)
            .distinct()
            .join(Trial, Trial.trial_id == TrialOutcome.trial_id)
            .join(tools, tools.trial_id == TrialOutcome.trial_id)
            .where(uncounted)
        )
        families = [(org, name) for org, name in found]
    written = 0
    for batch in batched(families, FAMILIES_PER_COMMIT):
        async with sessions() as session, session.begin():
            # A projection writes under this lock, so neither overwrites a newer count.
            await lock_families(session, batch)
            # Review finding (skip ineligible trials) does not hold: a projection stores
            # these for every trial, and `projection_differences` compares every one.
            traces = await session.stream(
                sa.select(
                    Trial.trial_id,
                    Trial.agent_name,
                    TrialMetricProjection.document,
                    TrialOutcome.job_id,
                    averaged,
                )
                .join(TrialOutcome, TrialOutcome.trial_id == Trial.trial_id)
                .join(tools, tools.trial_id == Trial.trial_id)
                .join(
                    TrialMetricProjection,
                    TrialMetricProjection.trial_id == Trial.trial_id,
                )
                .where(
                    uncounted,
                    in_arrays(
                        (TrialOutcome.task_org, TrialOutcome.task_name),
                        text_array(org for org, _ in batch),
                        text_array(name for _, name in batch),
                    ),
                )
                .execution_options(yield_per=100)
            )
            rows: dict[tuple[UUID, str], dict[str, Any]] = {}
            jobs: set[UUID] = set()
            async for trial_id, harness, document, job_id, is_averaged in traces:
                counted = extract_metrics(
                    TrialMetricInput(agent_name=harness, trace=document)
                )
                if "mcp_calls" not in counted:
                    continue
                if is_averaged:
                    jobs.add(job_id)
                for key in ("tool_calls", "mcp_calls", "mcp_servers_used"):
                    rows[(trial_id, key)] = {
                        "trial_id": trial_id,
                        "metric_key": key,
                        "value": counted[key].value,
                        "complete": counted[key].complete,
                    }
            if rows:
                await _write_projection(session, TrialMetricValue, rows)
                written += len(rows)
            if jobs:
                # The start pass asks for every marked board's rebuild when it ends.
                await mark_family_boards(session, batch, jobs=jobs)
    return written
