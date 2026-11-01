"""A conversation's start from one issue: the reports that judged it and its trials."""

from __future__ import annotations

from collections import defaultdict
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import Analysis, AnalysisAttempt
from ge_api.services.analyses import analysis_facts
from ge_api.services.improvement_issues import IssueMissing, readable_issue
from ge_api.services.run_group_membership import group_job_membership
from ge_api.task_qa_schemas import QA_TITLE_CHARS, QaContext
from ge_core.ports.identity import Principal


async def _jobs_of_job_targets(
    db: AsyncSession, principal: Principal, analyses: list[Analysis]
) -> list[tuple[UUID, UUID]]:
    """Each (group, job) a jobs-target report read: it has no run group, so Task QA
    reads it only with every one of its jobs selected."""
    targets = [row for row in analyses if row.group_id is None]
    if not targets:
        return []
    facts = await analysis_facts(db, targets, principal)
    jobs = [job for row in targets for job in facts.job_ids.get(row.analysis_id, [])]
    membership = group_job_membership(job_ids=jobs)
    found = await db.execute(sa.select(membership.c.group_id, membership.c.job_id))
    return [(group_id, job_id) for group_id, job_id in found]


async def issue_start(
    db: AsyncSession, principal: Principal, benchmark_id: UUID, issue_id: UUID
) -> dict[str, Any]:
    """What Refine starts from: the ready reports on the issue that read its tasks, the
    jobs they need and those tasks' trials; a whole-run issue names no task, so all."""
    try:
        view = await readable_issue(db, principal, issue_id)
    except IssueMissing as exc:
        raise HTTPException(404, "Issue not found") from exc
    issue = view.issue
    if issue.custom_benchmark_id != benchmark_id:
        raise HTTPException(404, "Issue not found")
    named = dict.fromkeys(
        [issue.origin_analysis_id, *(found.analysis_id for found in view.verdicts)]
    )
    ready = {
        row.analysis_id: row
        for row in await db.scalars(
            sa.select(Analysis).where(
                Analysis.analysis_id.in_(named),
                Analysis.status == AnalysisStatus.READY,
            )
        )
    }
    rows = (
        await db.execute(
            sa.select(
                AnalysisAttempt.analysis_id,
                AnalysisAttempt.group_id,
                AnalysisAttempt.job_id,
                AnalysisAttempt.task_id,
                AnalysisAttempt.trial_id,
                AnalysisAttempt.task_name,
            ).where(
                AnalysisAttempt.analysis_id.in_(ready),
                AnalysisAttempt.job_id.is_not(None),
            )
        )
    ).all()
    # Review note (Codex, PR 1368): names no attempt carries fall back to every attempt,
    # on purpose. None of production's 305 refinable issues does this (2026-11-01), and
    # the start is an admin's own read of the same reports, so a wider start exposes
    # nothing and an empty one would leave the panel with no evidence.
    wanted = [row for row in rows if row.task_name in issue.tasks] or rows
    jobs: dict[UUID, set[UUID]] = defaultdict(set)
    for row in wanted:
        if row.group_id:
            jobs[row.group_id].add(row.job_id)
    kept = {row.analysis_id for row in wanted}
    for group_id, job_id in await _jobs_of_job_targets(
        db, principal, [ready[found] for found in kept]
    ):
        jobs[group_id].add(job_id)
    # A jobs report's attempts name no group, so its jobs find theirs above; Task QA
    # selects by run group, so a job none holds cannot be opened and stays out.
    selectable: set[UUID] = set().union(*jobs.values())
    wanted = [row for row in wanted if row.job_id in selectable]
    suggestion = issue.suggestion
    change = suggestion.get("change") or ""
    expect = suggestion.get("expect")
    return {
        "context": {
            **QaContext().model_dump(mode="json"),
            "task_ids": sorted({str(r.task_id) for r in wanted if r.task_id}),
            "group_ids": sorted(map(str, jobs)),
            "selected_jobs": {
                str(group): sorted(map(str, found)) for group, found in jobs.items()
            },
            "trial_ids": sorted({str(r.trial_id) for r in wanted if r.trial_id}),
            "analysis_ids": [str(found) for found in named if found in kept],
            "issue_id": str(issue_id),
        },
        "title": f"Refine: {change}"[:QA_TITLE_CHARS],
        "objective": f"{change} Expected: {expect}" if expect else change,
    }
