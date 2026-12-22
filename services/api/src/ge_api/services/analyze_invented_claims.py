"""A board's model-judged invented-claim rate as one viewer reads it (ADR-0034 H1):
each scored run's newest explicit assessment from an SE Analyze report they read."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    Analysis,
    AnalysisAttempt,
    AnalyzeBoardTrial,
    Trial,
    TrialOutcome,
)
from ge_api.services.analyses import analysis_facts, may_read_analysis_metrics
from ge_api.services.analyze_judging import run_configs
from ge_api.services.visibility import trial_visible_to
from ge_core.ports.identity import Principal

#: The `invented_claim_schema` versions this read understands; another stays unknown.
SCHEMAS = frozenset({1})


def _counts(
    runs: Collection[UUID], labels: Mapping[UUID, bool | None]
) -> dict[str, Any]:
    """Invented over assessed runs, unavailable when none was assessed."""
    invented = sum(labels.get(run) is True for run in runs)
    assessed = invented + sum(labels.get(run) is False for run in runs)
    return {
        "invented": invented,
        "assessed": assessed,
        "unknown": len(runs) - assessed,
        "rate": invented / assessed if assessed else None,
    }


def summarize(
    labels: Mapping[UUID, bool | None], configs: Mapping[UUID, Collection[str]]
) -> dict[str, Any]:
    """Each run group's rate over its scored runs and the board's over all of them; a
    run two model groups hold counts in each and once in the total."""
    held: dict[str, set[UUID]] = defaultdict(set)
    for run, groups in configs.items():
        for config in groups:
            held[config].add(run)
    return {
        "configs": [
            {"config": config, **_counts(runs, labels)}
            for config, runs in sorted(held.items())
        ],
        "total": _counts(configs.keys(), labels),
    }


async def board_invented_claims(
    session: AsyncSession,
    principal: Principal,
    board_id: UUID,
    trial_ids: Sequence[UUID],
) -> dict[str, Any]:
    """The invented-claim rate over a board's scored runs, from the reports *principal*
    may read under the analysis readers' rule, round metrics included."""
    configs = await run_configs(
        session,
        board_id,
        AnalyzeBoardTrial.trial_id == sa.any_(uuid_array(list(trial_ids))),
        TrialOutcome.outcome_class == "scored",
        TrialOutcome.eligible.is_(True),
    )
    if not configs:
        return summarize({}, configs)
    # A regrade grades the same agent output, so its root is the attempt's identity.
    attempt_run = aliased(TrialOutcome)
    assessed = (
        sa.select(AnalysisAttempt.analysis_id)
        .join(attempt_run, attempt_run.trial_id == AnalysisAttempt.trial_id)
        .join(Trial, Trial.trial_id == AnalysisAttempt.trial_id)
        .where(
            attempt_run.root_trial_id == sa.any_(uuid_array(list(configs))),
            # Review finding (newer null masks older label) shown invalid:
            # ADR-0034 H1 takes the newest explicit assessment and a null
            # supplies no label (Stop 1, Q1), so a null row stays the newest;
            # test_each_run_s_newest_assessment_is_picked_in_sql pins it.
            AnalysisAttempt.invented_claim_schema.in_(sorted(SCHEMAS)),
            trial_visible_to(principal),
        )
    )
    # The metrics rule goes first, so a report whose metrics this viewer may not use
    # costs the readers' rule nothing, however many there are.
    reports = [
        report
        for report in await session.scalars(
            sa.select(Analysis).where(
                Analysis.status == AnalysisStatus.READY,
                Analysis.analysis_id.in_(assessed),
            )
        )
        if may_read_analysis_metrics(report, principal)
    ]
    if not reports:
        return summarize({}, configs)
    readable = (await analysis_facts(session, reports, principal)).readable
    eligible = [
        report.analysis_id for report in reports if report.analysis_id in readable
    ]
    if not eligible:
        return summarize({}, configs)
    # One row per run: its newest report's assessment, then the higher report id's,
    # then that report's earlier results line's.
    newest = (
        assessed.with_only_columns(
            attempt_run.root_trial_id, AnalysisAttempt.invented_claim
        )
        .join(Analysis, Analysis.analysis_id == AnalysisAttempt.analysis_id)
        .where(AnalysisAttempt.analysis_id == sa.any_(uuid_array(eligible)))
        .distinct(attempt_run.root_trial_id)
        .order_by(
            attempt_run.root_trial_id,
            sa.func.coalesce(Analysis.ended_at, Analysis.created_at).desc(),
            Analysis.analysis_id.desc(),
            AnalysisAttempt.position,
        )
    )
    labels = {run: invented for run, invented in (await session.execute(newest)).all()}
    return summarize(labels, configs)
