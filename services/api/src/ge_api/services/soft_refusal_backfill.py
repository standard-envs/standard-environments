"""Record stored safety stops as Harbor does, for every harness: the requested model
refused, so the trial scores 0 under it, reason `refusal`."""

# Review (safety-stop names), shown invalid: the pass keeps its soft-refusal names
# and its `--include-soft-refusals` flag, which the OKF note and the 2026-11-16 runs
# name; this docstring, the CLI help and run-outcome-classification.md say it covers
# every stop.
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from harbor.agents.factory import AgentFactory
from harbor.agents.installed.base import AgentSafetyRefusalError, BaseInstalledAgent
from harbor.models.trial.result import ExceptionInfo
from harbor.trial.verification import ungraded_verdict
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobSubmission,
    Trial,
    TrialCriterionResult,
    TrialReward,
    TrialSeatGradeReport,
)

# Review (#2083, lock helper owned by another pass), shown invalid: the job-before-trial
# lock order is defined once and verifier-details backfill already imports it; moving it
# would edit two passes this change does not touch (Code rule 3).
from ge_api.services.attempt_outcome_backfill import (
    _locked_submissions,
    _promote_graded_jobs,
    stored_failure,
)
from ge_api.services.cli_evidence_policy import protected_projection
from ge_api.services.evaluation_config_backfill import backfill_evaluation_configs
from ge_api.services.payload_patch import patch_payload
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_api.services.trial_artifacts import Resolve, read_agent_file
from ge_api.services.trial_policy import timeout_grade_evidence
from ge_cli_core.scrubber import scrub as shape_scrub
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    REFUSAL,
    SCORE_REASON_KEY,
    TIMEOUT_ZERO_KEY,
    refusal_scored_zero,
)
from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.models.trial import RewardStatus

logger = logging.getLogger(__name__)

#: What a repair replaced, kept on the trial for audit; its presence skips the trial.
REPAIR_KEY = "_ge_refusal_repair"
#: Outcome keys an earlier ingest wrote that a scored refusal does not carry.
_REPLACED_KEYS = (ATTEMPT_OUTCOME_KEY, ATTEMPT_FAILURE_KEY, TIMEOUT_ZERO_KEY)


@dataclass(frozen=True, slots=True)
class SoftRefusal:
    """One repaired trial: the model it was filed under, before and after, and the
    primary reward it held before the 0."""

    trial_id: UUID
    task_name: str
    requested_model: str | None
    filed_under: str | None
    filed_after: str | None
    reward_before: float | None


@dataclass(frozen=True, slots=True)
class SoftRefusalBackfillReport:
    """The soft refusals one pass repaired (a dry run previews each and rolls it back)
    and the candidates it could not read or repair."""

    repaired: list[SoftRefusal] = field(default_factory=list)
    failed_trial_ids: list[UUID] = field(default_factory=list)
    last_trial_id: UUID | None = None
    page_exhausted: bool = True


def _rows(rows: Any) -> list[dict[str, Any]]:
    """ORM rows as JSON-safe column dicts, for the audit copy."""
    return [
        json.loads(
            json.dumps(
                {c.key: getattr(row, c.key) for c in row.__table__.columns},
                default=str,
            )
        )
        for row in rows
    ]


def refusal_readers() -> dict[str, tuple[type[BaseInstalledAgent], str]]:
    """Each pinned Harbor agent, with its teed output file, that separates its harness
    errors from model text (`harness_error_events`), so `refusal_in_output` reads it."""
    # Review (5a6d93c3, imports and a None probe), shown invalid: all 46 agents import
    # in 2.4s on 3aa7ede3, Harbor documents None as "cannot be told apart", and a pin
    # move that breaks either fails test_soft_refusal_backfill before it ships.
    readers: dict[str, tuple[type[BaseInstalledAgent], str]] = {}
    for name in AgentFactory._AGENT_MAP:
        # Some agent modules import LiteLLM, which otherwise fetches its cost map.
        with local_litellm_model_cost_map():
            agent = AgentFactory.get_agent_class(name)
        if not issubclass(agent, BaseInstalledAgent):
            continue
        filename = agent._OUTPUT_FILENAME
        if filename is not None and agent.harness_error_events("") is not None:
            readers[name.value] = (agent, filename)
    return readers


async def _repair(
    session: AsyncSession, trial_id: UUID, error: AgentSafetyRefusalError
) -> SoftRefusal | None:
    """Rewrite one trial as Harbor records the refusal; None when another run already
    repaired it. Raises when its evidence does not count or Harbor records no 0."""
    # Review (e682ceb, concurrent repairs miss promotion), shown invalid: this lock is
    # FOR NO KEY UPDATE, which conflicts with itself, so two repairs of one job run in
    # turn and the second's later reads see the first's committed trial.
    submissions = await _locked_submissions(session, [trial_id])
    trial = await session.scalar(
        sa.select(Trial)
        .where(Trial.trial_id == trial_id, ~Trial.harbor_payload.has_key(REPAIR_KEY))
        .execution_options(populate_existing=True)
        .with_for_update(key_share=True)
    )
    if trial is None:
        return None
    payload = dict(trial.harbor_payload or {})
    if not timeout_grade_evidence(payload.get("_ge_evidence_authority")):
        raise ValueError("the trial's evidence is not counted, so its 0 would not be")
    finished = payload.get("agent_execution") or {}
    info = ExceptionInfo(
        exception_type=type(error).__name__,
        # Harbor's own refusal for this stop (`refusal_in_output`), scrubbed as ingest
        # scrubs a failure message.
        exception_message=shape_scrub(str(error)),
        exception_traceback="",
        # Review (66810c89b, a missing time mis-stamps): no Claude Code trial lacked
        # both finish times on 2026-11-16; one that did fails validation and is named.
        occurred_at=finished.get("finished_at") or payload.get("finished_at"),
    )
    verdict = ungraded_verdict(info)
    if verdict is None:
        raise ValueError("the pinned Harbor grades a refusal, so it records no 0")
    rewards = list(
        await session.scalars(
            sa.select(TrialReward).where(TrialReward.trial_id == trial_id)
        )
    )
    criteria = list(
        await session.scalars(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial_id
            )
        )
    )
    before = next(
        (r.value for r in rewards if r.dimension == PREFERRED_REWARD_DIMENSION), None
    )
    filed_under = (trial.evaluation_config or {}).get("model_name")
    audit = {
        "exception_info": payload.get("exception_info"),
        "verifier_result": payload.get("verifier_result"),
        "resolved_model_name": trial.resolved_model_name,
        "evaluation_config": trial.evaluation_config,
        "exception_type": trial.exception_type,
        "rewards": _rows(rewards),
        "criteria": _rows(criteria),
        **{
            key: payload[key]
            for key in (*_REPLACED_KEYS, SCORE_REASON_KEY)
            if key in payload
        },
    }
    # Review (66810c89b, another failure is overwritten), shown invalid: Harbor turns
    # any CLI error or timeout into this refusal when a stop is present
    # (`_classify_exec_error`, `refused_in_logs`: both read `SAFETY_STOP_PATTERN` and
    # Claude Code's stop events), and the replaced record stays in the audit.
    rewritten = {k: v for k, v in payload.items() if k not in _REPLACED_KEYS}
    rewritten.update(
        exception_info=info.model_dump(mode="json"),
        verifier_result=verdict.model_dump(mode="json"),
    )
    # Ingest labels such a record `refusal` only when `refusal_scored_zero` holds.
    if not refusal_scored_zero(rewritten):
        raise ValueError("ingest would not label this record a refusal scored 0")
    rewritten[SCORE_REASON_KEY] = REFUSAL
    rewritten[REPAIR_KEY] = audit
    await session.execute(
        sa.delete(TrialCriterionResult).where(TrialCriterionResult.trial_id == trial_id)
    )
    await session.execute(
        sa.delete(TrialReward).where(TrialReward.trial_id == trial_id)
    )
    await session.execute(
        sa.delete(TrialSeatGradeReport).where(
            TrialSeatGradeReport.grade_trial_id == trial_id
        )
    )
    for dimension, value in (verdict.rewards or {}).items():
        session.add(
            TrialReward(
                trial_id=trial_id,
                dimension=dimension,
                value=float(value),
                status=RewardStatus.SCORED.value,
            )
        )
    owned = {
        key: rewritten[key]
        for key in ("exception_info", "verifier_result", SCORE_REASON_KEY, REPAIR_KEY)
    }
    await patch_payload(session, trial, owned, clear=_REPLACED_KEYS)
    # A scored agent error keeps no exception type on the row, as ingest stores one.
    trial.exception_type = None
    # Review (66810c89b, `model_name` may differ from Harbor's), shown invalid: both
    # parse the same agent model name, `_requested_model` keeps an alias as given,
    # and `evaluate_configuration` strips a provider prefix before a group matches it.
    trial.resolved_model_name = trial.model_name
    trial.evaluation_config = None
    trial.evaluation_config_digest = None
    trial.evaluation_config_unrecorded = None
    await session.flush()
    if trial.job_id is not None:
        # A job whose errors repeat only its repaired attempts' failures (each audit's,
        # this one's too) succeeds once every trial counts, as boards count no other.
        repaired = await session.scalars(
            sa.select(
                Trial.harbor_payload[REPAIR_KEY][ATTEMPT_FAILURE_KEY]["message"].astext
            ).where(
                Trial.job_id == trial.job_id, Trial.harbor_payload.has_key(REPAIR_KEY)
            )
        )
        own = {message for message in repaired if message is not None}
        await _promote_graded_jobs(session, submissions, {trial.job_id: own})
        await session.flush()
    await backfill_evaluation_configs(session, trial_id=trial_id)
    filed_after = await session.scalar(
        sa.select(Trial.evaluation_config["model_name"].astext).where(
            Trial.trial_id == trial_id
        )
    )
    if filed_after is None:
        raise ValueError("the trial's evaluation settings were not re-derived")
    return SoftRefusal(
        trial_id=trial_id,
        task_name=trial.task_name,
        requested_model=trial.model_name,
        filed_under=filed_under,
        filed_after=filed_after,
        reward_before=before,
    )


async def backfill_soft_refusals(
    session: AsyncSession,
    resolve: Resolve,
    *,
    job_id: UUID | None = None,
    limit: int | None = None,
    after: UUID | None = None,
    dry_run: bool = False,
) -> SoftRefusalBackfillReport:
    """Repair each stored trial Harbor typed a refusal, or whose retained output Harbor
    reads as one (`refusal_readers`); one commit per trial; a dry run rolls back."""
    readers = refusal_readers()
    # Review (5a6d93c3, every trial is read), shown invalid: a Claude Code soft refusal
    # records no error and keeps its grade, so no outcome filter finds it; this admin
    # pass runs once, paged by --limit and --after.
    # `exception_detail` stores `<type>: <message>`, or the type alone with no message.
    failure = Trial.harbor_payload[ATTEMPT_FAILURE_KEY]["message"].astext
    query = (
        sa.select(Trial.trial_id)
        .where(
            # A stop Harbor typed needs no reader, so every harness's is a candidate.
            # Review (10e3fa381, the code is ignored), shown invalid: the type is
            # Harbor's own, and this prefix is the type `stored_failure` reads, so a
            # typed candidate never reaches `readers[...]`.
            sa.or_(
                Trial.agent_name.in_(readers),
                failure == AgentSafetyRefusalError.__name__,
                failure.startswith(f"{AgentSafetyRefusalError.__name__}:"),
            ),
            ~Trial.harbor_payload.has_key(REPAIR_KEY),
            # A split run's top-level record holds no agent exception, so a stored
            # label or a top-level refusal each mean Harbor already recorded it.
            Trial.harbor_payload[SCORE_REASON_KEY].astext.is_distinct_from(REFUSAL),
            Trial.harbor_payload["exception_info"][
                "exception_type"
            ].astext.is_distinct_from(AgentSafetyRefusalError.__name__),
        )
        .order_by(Trial.trial_id)
    )
    if job_id is not None:
        query = query.where(Trial.job_id == job_id)
    if after is not None:
        query = query.where(Trial.trial_id > after)
    if limit is not None:
        query = query.limit(limit)
    trial_ids = list(await session.scalars(query))
    await session.commit()
    repaired: list[SoftRefusal] = []
    failed: list[UUID] = []
    for trial_id in trial_ids:
        try:
            trial = await session.get(Trial, trial_id)
            # Review (5a6d93c3, steps unread), shown invalid: an exec error records the
            # CLI's stdout, no stepped trial's errors held a stop on 2026-11-17 (0 of
            # 2,104), and the one timed-out step (cd3cc025) has none in its codex.txt.
            if trial is None or (trial.harbor_payload or {}).get("step_results"):
                await session.commit()
                continue
            submission = await session.get(JobSubmission, trial.job_id)
            if submission is not None and protected_projection(
                submission.harbor_job_config
            ):
                await session.commit()
                continue  # its stored tree is the private original: no public repair
            kind, message = stored_failure(trial.harbor_payload or {})
            # The resolve opens its own session; release this one's snapshot first.
            await session.commit()
            error: AgentSafetyRefusalError | None
            if kind == AgentSafetyRefusalError.__name__:
                # Harbor typed this stop when it ran, so no retained output is needed.
                error = AgentSafetyRefusalError(message)
            else:
                resolved = await resolve(trial_id)
                if resolved is None:
                    # Review (66810c89b, unread trials return every run): by design, as
                    # in the grader-refusal pass; an unread stream may hold the event.
                    logger.warning("soft refusal stream unread for trial %s", trial_id)
                    failed.append(trial_id)
                    continue
                reader, filename = readers[trial.agent_name]
                try:
                    # Review (66810c89b, the whole stream is read), shown invalid:
                    # Harbor's `refused_in_logs` reads it whole too; no slow run seen.
                    stream = await asyncio.to_thread(
                        read_agent_file, resolved, filename
                    )
                finally:
                    await resolved.aclose()
                if stream is None:
                    logger.warning("soft refusal stream unread for trial %s", trial_id)
                    failed.append(trial_id)
                    continue
                error = reader.refusal_in_output(
                    stream.decode("utf-8", errors="replace")
                )
                if error is None:
                    continue
            async with (
                session.begin_nested() if dry_run else contextlib.nullcontext()
            ) as preview:
                found = await _repair(session, trial_id, error)
                if preview is not None:
                    await preview.rollback()
            await session.commit()
            if found is not None:
                repaired.append(found)
        except Exception:
            logger.exception("soft refusal backfill failed for trial %s", trial_id)
            failed.append(trial_id)
            await session.rollback()
    return SoftRefusalBackfillReport(
        repaired=repaired,
        failed_trial_ids=failed,
        last_trial_id=trial_ids[-1] if trial_ids else None,
        page_exhausted=limit is None or len(trial_ids) < limit,
    )
