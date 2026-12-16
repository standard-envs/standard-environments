"""Delete a finished analysis and every comparison built on it, files included."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections import deque
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import (
    Analysis,
    AnalysisSource,
    DeletedAnalysisRun,
)
from ge_api.plugin_result_files import read_plugin_result
from ge_api.services.analyses import (
    may_cancel,
    may_delete,
    retained_refinement_analysis_ids,
)
from ge_api.services.analysis_usage import retain_final_usage
from ge_api.services.deleted_analysis_trees import remember_deleted_analysis_trees
from ge_api.services.live_changes import (
    benchmark_analysis_owners,
    notify_benchmark_analyses,
    notify_leaderboard_pages,
)
from ge_api.services.plugin_runs import PluginRunRefused
from ge_core.plugin_exec import PluginResult, run_files
from ge_core.ports.identity import Principal

if TYPE_CHECKING:
    from ge_api.plugin_result_files import ResultFiles, RunFiles


_MAX_PLAN_ITEMS = 1_000
_PLAN_LIMIT_MESSAGE = "this analysis cannot be deleted; contact an administrator"
_STALE_MESSAGE = "what this delete removes has changed; preview it again"
#: Deferred predecessor FK checked during deletion before removing stored files.
PREDECESSOR_CONSTRAINT = "fk_analyses_previous_analysis_id"
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class AnalysisDeletionPreview:
    """What one confirmation removes; the token names that exact set."""

    preview_token: str
    analysis_ids: list[UUID]
    comparisons: int
    cleared_followups: int


@dataclass(frozen=True)
class _Plan:
    """The analyses that go, dependents first, and follow-ups that only lose a link."""

    ordered: list[Analysis]
    followups: list[UUID]

    @property
    def token(self) -> str:
        """A digest of the set, so a confirm refuses once that set has changed."""
        parts = sorted(str(row.analysis_id) for row in self.ordered)
        parts += ["followups"] + sorted(str(i) for i in self.followups)
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()


async def _plan(session: AsyncSession, root: Analysis, principal: Principal) -> _Plan:
    """*root* and every comparison that names it, directly or through another
    comparison, as a source or baseline; refused when one may not go yet."""
    # Task QA rejects a turn with 409 "Analysis evidence changed" when its attached
    # report changes or is deleted (`task_qa_tools`).
    found: dict[UUID, Analysis] = {root.analysis_id: root}
    parents: dict[UUID, set[UUID]] = {}
    frontier = [root.analysis_id]
    edge_count = 0
    while frontier:
        links = await session.execute(
            sa.select(AnalysisSource.analysis_id, AnalysisSource.source_analysis_id)
            .where(AnalysisSource.source_analysis_id.in_(frontier))
            .union(
                sa.select(Analysis.analysis_id, Analysis.baseline_analysis_id).where(
                    Analysis.baseline_analysis_id.in_(frontier)
                )
            )
            .limit(_MAX_PLAN_ITEMS - edge_count + 1)
        )
        fresh: set[UUID] = set()
        for child, parent in links:
            edge_count += 1
            if edge_count > _MAX_PLAN_ITEMS:
                raise PluginRunRefused(_PLAN_LIMIT_MESSAGE, code="too_large")
            parents.setdefault(child, set()).add(parent)
            if child not in found:
                fresh.add(child)
        if len(found) + len(fresh) > _MAX_PLAN_ITEMS:
            raise PluginRunRefused(_PLAN_LIMIT_MESSAGE, code="too_large")
        if fresh:
            rows = await session.scalars(
                sa.select(Analysis).where(Analysis.analysis_id.in_(fresh))
            )
            found.update({row.analysis_id: row for row in rows})
        frontier = list(fresh & found.keys())
    parents = {child: named for child, named in parents.items() if child in found}
    for row in found.values():
        if may_delete(row, principal):
            continue
        if not may_cancel(row, principal):
            raise PluginRunRefused(
                "only its launcher or an admin may delete this analysis"
                if row is root
                else "this analysis cannot be deleted",
                code="forbidden",
            )
        raise PluginRunRefused(
            "cancel this analysis before deleting it"
            if row is root
            else "a comparison built on this analysis is still running",
            code="running",
        )
    if await retained_refinement_analysis_ids(session, list(found)):
        raise PluginRunRefused(
            "This analysis is retained by a Task QA refinement; "
            "keep its execution history until the source conversation is removed",
            code="refinement_retained",
        )
    followups = (
        await session.execute(
            sa.select(Analysis.analysis_id, Analysis.status)
            .where(
                Analysis.previous_analysis_id.in_(list(found)),
                Analysis.analysis_id.notin_(list(found)),
            )
            .limit(_MAX_PLAN_ITEMS - len(found) + 1)
        )
    ).all()
    if len(found) + len(followups) > _MAX_PLAN_ITEMS:
        raise PluginRunRefused(_PLAN_LIMIT_MESSAGE, code="too_large")
    # A queued follow-up stages its predecessor's recommendations when it starts
    # (`plugin_inputs`), so clearing its link now would run it without them.
    if any(status == AnalysisStatus.QUEUED for _, status in followups):
        raise PluginRunRefused(
            "a follow-up of this analysis is still running", code="running"
        )
    return _Plan(_dependents_first(found, parents), sorted(i for i, _ in followups))


def _dependents_first(
    found: dict[UUID, Analysis], parents: dict[UUID, set[UUID]]
) -> list[Analysis]:
    """Each analysis after every comparison naming it, so no `RESTRICT` key fires."""
    depth = dict.fromkeys(found, 0)
    remaining = dict.fromkeys(found, 0)
    children: dict[UUID, list[UUID]] = {key: [] for key in found}
    for child, named in parents.items():
        for parent in named & found.keys():
            remaining[child] += 1
            children[parent].append(child)
    ready = deque(key for key, count in remaining.items() if not count)
    visited = 0
    while ready:
        parent = ready.popleft()
        visited += 1
        for child in children[parent]:
            depth[child] = max(depth[child], depth[parent] + 1)
            remaining[child] -= 1
            if not remaining[child]:
                ready.append(child)
    if visited != len(found):
        raise PluginRunRefused("this analysis cannot be deleted", code="cycle")
    return sorted(
        found.values(), key=lambda row: (-depth[row.analysis_id], str(row.analysis_id))
    )


async def preview_analysis_deletion(
    session: AsyncSession, root: Analysis, principal: Principal
) -> AnalysisDeletionPreview:
    """What deleting *root* removes; nothing changes until confirmed."""
    plan = await _plan(session, root, principal)
    return AnalysisDeletionPreview(
        preview_token=plan.token,
        analysis_ids=[row.analysis_id for row in plan.ordered],
        comparisons=len(plan.ordered) - 1,
        cleared_followups=len(plan.followups),
    )


async def _observed_results(
    store: ResultFiles, analysis_ids: list[UUID]
) -> dict[UUID, PluginResult]:
    """Collect final result documents before any destructive file cleanup."""
    observed: dict[UUID, PluginResult] = {}
    for batch in batched(analysis_ids, 8):
        tasks = [asyncio.create_task(read_plugin_result(store, key)) for key in batch]
        try:
            results = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        observed.update(
            (key, result) for key, result in zip(batch, results, strict=True) if result
        )
    return observed


async def delete_analysis(
    session: AsyncSession,
    root: Analysis,
    principal: Principal,
    preview_token: str,
    run_files_store: RunFiles | None,
) -> list[UUID]:
    """Delete the previewed set: commit rows and known CAS roots first, then remove each
    run's named files; report trees wait for the content-store sweep."""
    root_id = root.analysis_id
    plan = await _plan(session, root, principal)
    if plan.token != preview_token:
        raise PluginRunRefused(_STALE_MESSAGE, code="stale")
    if run_files_store is not None:
        observed = await _observed_results(
            run_files_store, [row.analysis_id for row in plan.ordered]
        )
        if observed:
            # Commit known roots before locks/files, releasing the one checkout.
            await remember_deleted_analysis_trees(
                session,
                {result.report for result in observed.values() if result.report},
            )
            for key, result in observed.items():
                await retain_final_usage(session, key, result.usage)
            await session.commit()
            refreshed = await session.get(Analysis, root_id, populate_existing=True)
            if refreshed is None:
                raise PluginRunRefused(
                    _STALE_MESSAGE,
                    code="stale",
                )
            root = refreshed
            plan = await _plan(session, root, principal)
    # Locked rows make a new comparison or follow-up naming one wait for this delete.
    locked = (
        await session.scalars(
            sa.select(Analysis)
            .where(Analysis.analysis_id.in_([row.analysis_id for row in plan.ordered]))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    if {row.analysis_id for row in locked} != {row.analysis_id for row in plan.ordered}:
        raise PluginRunRefused(_STALE_MESSAGE, code="stale")
    plan = await _plan(session, root, principal)
    if plan.token != preview_token:
        raise PluginRunRefused(_STALE_MESSAGE, code="stale")
    deleted = [row.analysis_id for row in plan.ordered]
    trees = {row.manifest_digest for row in plan.ordered if row.manifest_digest}
    rounds = {
        row.round_id
        for row in plan.ordered
        if row.round_id is not None and row.status == AnalysisStatus.READY
    }
    benchmark_owners = await benchmark_analysis_owners(session, deleted)
    try:
        # Check only the deferred predecessor key through deletion so a violation fails
        # before any file goes without firing unrelated commit-time settlement triggers.
        await session.execute(
            sa.text(f"SET CONSTRAINTS {PREDECESSOR_CONSTRAINT} IMMEDIATE")
        )
        # Predecessor deletion clears links across authors, as confirmation discloses;
        # finished follow-ups retain their owner and report.
        await session.execute(
            sa.update(Analysis)
            .where(Analysis.previous_analysis_id.in_(deleted))
            .values(previous_analysis_id=None)
        )
        for row in plan.ordered:
            session.add(
                DeletedAnalysisRun(
                    analysis_id=row.analysis_id,
                    deleted_by=principal.user_id,
                    submitted_by=row.submitted_by,
                    credential_id=row.credential_id,
                    status=row.status,
                    agent=row.agent,
                    input_tokens=row.input_tokens,
                    cached_input_tokens=row.cached_input_tokens,
                    output_tokens=row.output_tokens,
                    deployment=row.deployment,
                    execution=row.execution,
                )
            )
            await session.execute(
                sa.delete(Analysis).where(Analysis.analysis_id == row.analysis_id)
            )
        await remember_deleted_analysis_trees(session, trees)
        await session.flush()
        await notify_leaderboard_pages(session, rounds=rounds)
        await notify_benchmark_analyses(session, owner_ids=benchmark_owners)
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise PluginRunRefused(_STALE_MESSAGE, code="stale") from exc
    # Commit before removing named run files so commit failures never drop live files;
    # log per-prefix errors so remaining prefixes and workflow wakes still run.
    if run_files_store is not None:
        for analysis_id in deleted:
            prefix = run_files(analysis_id)
            try:
                await run_files_store.delete_prefix(prefix)
            except Exception:
                _LOG.warning(
                    "Post-commit run-file cleanup failed for deleted analysis %s (%s)",
                    analysis_id,
                    prefix,
                    exc_info=True,
                )
    return deleted
