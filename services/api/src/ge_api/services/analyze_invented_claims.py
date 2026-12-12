"""A board's model-judged invented-claim rate as one viewer reads it (ADR-0034 H1):
each scored run's newest explicit assessment from an SE Analyze report they read."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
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


@dataclass(frozen=True)
class Assessment:
    """One projected attempt's assessment of a run, and the report that made it."""

    run: UUID
    analysis_id: UUID
    published: datetime
    position: int
    schema: int
    invented: bool | None


def newest(
    assessments: Iterable[Assessment], eligible: Collection[UUID]
) -> dict[UUID, bool | None]:
    """Each run's newest explicit assessment from an eligible report, the higher id
    winning a tie; a null one stays the run's, so it supplies no label."""
    picked: dict[UUID, Assessment] = {}
    for found in assessments:
        if found.analysis_id not in eligible or found.schema not in SCHEMAS:
            continue
        held = picked.get(found.run)
        if held is None or _order(found) > _order(held):
            picked[found.run] = found
    return {run: found.invented for run, found in picked.items()}


def _order(found: Assessment) -> tuple[datetime, UUID, int]:
    """Newer report first, then the higher report id, then its earlier results line."""
    return (found.published, found.analysis_id, -found.position)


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
    )
    if not configs:
        return summarize({}, configs)
    # A regrade grades the same agent output, so its root is the attempt's identity.
    attempt_run = aliased(TrialOutcome)
    rows = (
        await session.execute(
            sa.select(
                attempt_run.root_trial_id,
                AnalysisAttempt.analysis_id,
                sa.func.coalesce(Analysis.ended_at, Analysis.created_at),
                AnalysisAttempt.position,
                AnalysisAttempt.invented_claim_schema,
                AnalysisAttempt.invented_claim,
            )
            .join(attempt_run, attempt_run.trial_id == AnalysisAttempt.trial_id)
            .join(Analysis, Analysis.analysis_id == AnalysisAttempt.analysis_id)
            .join(Trial, Trial.trial_id == AnalysisAttempt.trial_id)
            .where(
                attempt_run.root_trial_id == sa.any_(uuid_array(list(configs))),
                # Review finding (a newer null masks an older label) shown invalid: ADR-0034
                # H1 takes the newest explicit assessment and a null supplies no label, ruled
                # at Stop 1 (Q1); a null row is kept so it stays the newest, and
                # `test_analyze_invented_claims` pins that no older label is read instead.
                AnalysisAttempt.invented_claim_schema.is_not(None),
                Analysis.status == AnalysisStatus.READY,
                trial_visible_to(principal),
            )
        )
    ).all()
    found = [Assessment(*row) for row in rows]
    if not found:
        return summarize({}, configs)
    reports = list(
        await session.scalars(
            sa.select(Analysis).where(
                Analysis.analysis_id.in_(list({row.analysis_id for row in found}))
            )
        )
    )
    readable = (await analysis_facts(session, reports, principal)).readable
    eligible = {
        report.analysis_id
        for report in reports
        if report.analysis_id in readable
        and may_read_analysis_metrics(report, principal)
    }
    return summarize(newest(found, eligible), configs)
