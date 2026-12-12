"""Keep what an analyst concluded as rows: once a report is filed, its attempts, misses,
suggestions and verdicts are projected from the files its plugin's manifest declares."""

from __future__ import annotations

import asyncio
import csv
import io
import itertools
import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.analysis_targets import AnalysisStatus, IssueState
from ge_api.db.tables import (
    Analysis,
    AnalysisAttempt,
    AnalysisFile,
    AnalysisJob,
    AnalysisMiss,
    ImprovementIssue,
    IssueVerdict,
    Trial,
)
from ge_api.services.analyses import index_analysis_files, without_measured
from ge_api.services.improvement_issues import (
    ISSUE_PREFIX,
    JUDGING_TARGETS,
    IssueScope,
    scope_of,
)
from ge_api.services.live_changes import notify_benchmark_analyses
from ge_core.ports.storage import ObjectStorage
from ge_core.run_plugins import (
    FindingsSpec,
    PluginManifestError,
    plugin,
    plugins_root,
)

logger = logging.getLogger(__name__)

#: Attempts a transaction writes, so a large report holds no transaction across reads.
_BATCH = 500
#: A verdict saying the problem is still there; `cant_tell` moves nothing.
_STILL_THERE = {"no_change", "worse"}
#: The text an issue shows; `ra_check` holds a run's to this, and so must the rows.
_ISSUE_TEXT = ("where", "change", "expect", "configuration")
#: Filed reports not kept yet. An upload has no execution and stays a report: anyone who
#: reads a target may post one, so it raises no issue and moves no verdict.
_UNKEPT = sa.and_(
    Analysis.status == AnalysisStatus.READY,
    Analysis.findings_at.is_(None),
    Analysis.target_kind.in_(JUDGING_TARGETS),
    Analysis.execution.is_not(None),
)


class FindingsUnreadable(ValueError):
    """A declared findings file does not hold what its manifest promises."""


@dataclass(frozen=True)
class _Report:
    """What a projection keeps of its analysis across its short transactions."""

    analysis_id: UUID
    previous_analysis_id: UUID | None
    seen: datetime


def _declared(producer: str) -> FindingsSpec | None:
    """The findings the plugin behind *producer* (`name@version`) declares, if any."""
    # Review note (Codex, PR 1360): this reads the installed manifest, not the report's
    # version, because the backfill reads reports from versions that declared nothing.
    # Only renaming a declared file while a run is queued would miss, and none has.
    root = plugins_root()
    try:
        found = plugin(producer.partition("@")[0], root) if root else None
    except PluginManifestError:
        return None
    return found.manifest.findings if found else None


def _uuid(value: str | None) -> UUID | None:
    """*value* as an id; a blank or malformed cell is unknown."""
    try:
        return UUID(value) if value else None
    except ValueError:
        return None


def _number(value: str | None) -> float | None:
    """*value* as a finite number; anything else is unknown."""
    try:
        number = float(value) if value else None
    except ValueError:
        return None
    return number if number is not None and math.isfinite(number) else None


#: How run-analysis writes an assessment cell; an empty or other cell supplies none.
_ASSESSMENTS = {"True": True, "False": False}
_INVENTED_CLAIM_COLUMNS = (
    "invented_claim",
    "invented_claim_schema",
    "invented_claim_evidence",
)
#: The schema versions `invented_claim_schema`, a SMALLINT, can hold.
_STORABLE_SCHEMAS = range(1, 2**15)


def _evidence(detail: str | None) -> list[dict[str, str]] | None:
    """A positive finding's `{path, locator}` pairs from its detail cell, if any."""
    try:
        found = json.loads(detail) if detail else None
    except (ValueError, RecursionError):
        return None
    refs = found.get("evidence") if isinstance(found, dict) else None
    kept = [
        {"path": ref["path"], "locator": ref["locator"]}
        for ref in (refs if isinstance(refs, list) else ())
        if isinstance(ref, dict)
        and _text(ref.get("path"))
        and _text(ref.get("locator"))
    ]
    return kept or None


def _schema(cell: str | None) -> int | None:
    """The cell's schema version when the column can store it, else none."""
    if not cell or not cell.isdecimal():
        return None
    try:
        schema = int(cell)
    except ValueError:  # past int()'s digit limit
        return None
    return schema if schema in _STORABLE_SCHEMAS else None


def _invented_claim(line: dict[str, str]) -> dict[str, Any]:
    """The line's invented-claim columns: none unless it names a schema, so an older
    report's attempt stays unknown rather than a negative label."""
    schema = _schema(line.get("invented_claim_schema"))
    # Review finding (writer emits no invented_claim columns) shown invalid: the
    # columns come from run-analysis 0.24.0's ra_report.py (PR 3894), which ships
    # after this reader, so until then each attempt stays unknown, as designed.
    if schema is None:
        return dict.fromkeys(_INVENTED_CLAIM_COLUMNS)
    assessment = _ASSESSMENTS.get(line.get("invented_claim") or "")
    return {
        "invented_claim": assessment,
        "invented_claim_schema": schema,
        "invented_claim_evidence": _evidence(line.get("invented_claim_detail"))
        if assessment
        else None,
    }


def _attempt(
    analysis_id: UUID, position: int, line: dict[str, str], trials: set[UUID]
) -> dict[str, Any]:
    """One results line as a row; a column an older report lacks stays unknown."""
    trial_id = _uuid(line.get("trial_id"))
    return {
        "analysis_id": analysis_id,
        "position": position,
        "trial_id": trial_id if trial_id in trials else None,
        "job_id": _uuid(line.get("job_id")),
        "group_id": _uuid(line.get("run_group_id")),
        "task_id": _uuid(line.get("task_id")),
        "task_name": _text(line.get("task_name")),
        "capability_key": _text(line.get("capability_key")),
        "harness": _text(line.get("harness")),
        "model": _text(line.get("model")),
        "outcome": _text(line.get("outcome")),
        "reward": _number(line.get("reward")),
        "error_type": _text(line.get("error_type")),
        **_invented_claim(line),
    }


async def _project_attempts(
    sessions: async_sessionmaker[AsyncSession],
    storage: ObjectStorage,
    analysis_id: UUID,
    file: AnalysisFile,
) -> None:
    """Stream the results file into rows by the batch; a retry skips those written."""
    raw = await asyncio.to_thread(
        storage.open_reader, file.digest, expected_size=file.size_bytes
    )
    with io.TextIOWrapper(raw, encoding="utf-8", newline="") as text:
        lines = csv.DictReader(text)
        for start in itertools.count(step=_BATCH):
            try:
                batch = await asyncio.to_thread(
                    lambda: list(itertools.islice(lines, _BATCH))
                )
            except (csv.Error, UnicodeDecodeError) as exc:
                raise FindingsUnreadable(f"{file.path}: {exc}") from exc
            if not batch:
                return
            ids = {_uuid(line.get("trial_id")) for line in batch} - {None}
            async with sessions() as session, session.begin():
                trials = set(
                    await session.scalars(
                        sa.select(Trial.trial_id).where(Trial.trial_id.in_(ids))
                    )
                )
                await session.execute(
                    insert(AnalysisAttempt)
                    .values(
                        [
                            _attempt(analysis_id, start + offset, line, trials)
                            for offset, line in enumerate(batch)
                        ]
                    )
                    .on_conflict_do_nothing()
                )


def _read_json(storage: ObjectStorage, file: AnalysisFile) -> dict[str, Any]:
    """A declared json file, whole: its lists are what the rows are built from."""
    try:
        with storage.open_reader(file.digest, expected_size=file.size_bytes) as raw:
            found = json.load(raw)
    except (ValueError, RecursionError) as exc:
        raise FindingsUnreadable(f"{file.path}: {exc}") from exc
    if not isinstance(found, dict):
        raise FindingsUnreadable(f"{file.path}: not an object")
    return found


def _objects(document: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """The objects in one of a document's lists that Postgres can store whole."""
    found = document.get(key)
    return (
        [item for item in found if isinstance(item, dict) and _storable(item)]
        if isinstance(found, list)
        else []
    )


def _storable(value: object) -> bool:
    """Whether every string in decoded JSON *value*, keys included, passes `_text` and
    every float is finite; walked without recursion, so no depth json accepted fails."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if item and _text(item) is None:
                return False
        elif isinstance(item, float):
            if not math.isfinite(item):
                return False
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return True


def _text(value: object) -> str | None:
    """*value* when it is a non-empty string Postgres can store: no NUL, and UTF-8
    encodable, which a report's JSON escapes or CSV cells need not be."""
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    try:
        value.encode()
    except UnicodeEncodeError:  # a lone surrogate
        return None
    return value


async def _insert_misses(
    session: AsyncSession, analysis_id: UUID, misses: list[dict[str, Any]]
) -> None:
    """The report's misses as rows."""
    rows = [
        {
            "analysis_id": analysis_id,
            "position": position,
            "task_id": _uuid(_text(item.get("task_id"))),
            "task_name": _text(item.get("task")),
            "configuration": _text(item.get("configuration")),
            "cause": cause,
            "habit": _text(item.get("habit")),
        }
        for position, item in enumerate(misses)
        if (cause := _text(item.get("cause")))
    ]
    if rows:
        await session.execute(
            insert(AnalysisMiss).values(rows).on_conflict_do_nothing()
        )


def _tasks(suggestion: dict[str, Any]) -> list[str]:
    """The task names a suggestion applies to; a run suggestion lists its own, and an
    empty list is the whole run."""
    named = suggestion.get("tasks")
    if not isinstance(named, list):
        named = suggestion.get("page_tasks") or [suggestion.get("task")]
    return [name for name in named if isinstance(name, str)]


async def _raise_issues(
    session: AsyncSession,
    report: _Report,
    scope: IssueScope,
    suggestions: list[dict[str, Any]],
) -> None:
    """Each suggestion becomes an open issue, seen when its analysis ended."""
    shown = (
        item
        for item in suggestions
        if all(isinstance(item.get(name), str | None) for name in _ISSUE_TEXT)
    )
    rows = [
        {
            "issue_id": uuid4(),
            "custom_benchmark_id": scope.custom_benchmark_id,
            "dataset_id": scope.dataset_id,
            "origin_analysis_id": report.analysis_id,
            "suggestion_id": suggestion_id,
            "suggestion": without_measured(item),
            "tasks": _tasks(item),
            "state": IssueState.OPEN,
            "first_seen_at": report.seen,
            "last_seen_at": report.seen,
        }
        for item in shown
        if (suggestion_id := _text(item.get("id")))
    ]
    if rows:
        await session.execute(
            insert(ImprovementIssue).values(rows).on_conflict_do_nothing()
        )


async def _judged_issues(
    session: AsyncSession,
    report: _Report,
    scope: IssueScope,
    verdicts: list[dict[str, Any]],
) -> dict[str, ImprovementIssue]:
    """The issues the verdicts name, by the id each verdict used: a staged issue's own,
    or an earlier report's suggestion id when this analysis followed that report."""
    # Review note (Claude, PR 2): a follow-up projected before the report it followed
    # finds no issue here and loses that verdict. That takes a failed projection first,
    # and the open issue stays known to the next analysis, so nothing orders them.
    ids = {str(item.get("id")) for item in verdicts}
    own = {
        parsed
        for name in ids
        if name.startswith(ISSUE_PREFIX)
        and (parsed := _uuid(name.removeprefix(ISSUE_PREFIX)))
    }
    rows = await session.scalars(
        sa.select(ImprovementIssue)
        .where(
            scope.holds(),
            sa.or_(
                ImprovementIssue.issue_id.in_(own),
                sa.and_(
                    ImprovementIssue.origin_analysis_id == report.previous_analysis_id,
                    ImprovementIssue.suggestion_id.in_(ids),
                ),
            ),
        )
        .with_for_update()
    )
    found: dict[str, ImprovementIssue] = {}
    for row in rows:
        found[f"{ISSUE_PREFIX}{row.issue_id}"] = row
        if row.origin_analysis_id == report.previous_analysis_id:
            found[row.suggestion_id] = row
    return found


async def _record_verdicts(
    session: AsyncSession,
    report: _Report,
    scope: IssueScope,
    verdicts: list[dict[str, Any]],
) -> None:
    """Keep each verdict and move its issue: still there opens it, improved resolves
    it, and still there outweighs an improved verdict in the same report."""
    issues = await _judged_issues(session, report, scope, verdicts)
    heard: dict[UUID, set[str]] = {}
    rows = []
    for position, item in enumerate(verdicts):
        issue = issues.get(str(item.get("id")))
        verdict = _text(item.get("verdict"))
        if issue is None or verdict is None:
            continue
        heard.setdefault(issue.issue_id, set()).add(verdict)
        rows.append(
            {
                "issue_id": issue.issue_id,
                "analysis_id": report.analysis_id,
                "position": position,
                "verdict": verdict,
                "evidence": _text(item.get("evidence")) or "",
                "configuration": _text(item.get("configuration")),
            }
        )
    if rows:
        await session.execute(
            insert(IssueVerdict).values(rows).on_conflict_do_nothing()
        )
    for issue in {row.issue_id: row for row in issues.values()}.values():
        said = heard.get(issue.issue_id, set())
        if said & _STILL_THERE:
            issue.last_seen_at = max(issue.last_seen_at, report.seen)
        if issue.state == IssueState.DISMISSED:
            continue
        # Review note (Codex, PR 1360): the state is one value for everyone who reads
        # this benchmark's reports, shares and forks included. `owner_only` marks
        # private skill overlay work, not a private benchmark: an overlay's analysis is
        # handed no issue, and no filed private report holds a suggestion or a verdict.
        if said & _STILL_THERE:
            issue.state = IssueState.OPEN
        elif "improved" in said:
            issue.state = IssueState.RESOLVED


async def project_findings(
    sessions: async_sessionmaker[AsyncSession],
    storage: ObjectStorage,
    analysis_id: UUID,
) -> None:
    """Make rows of one filed report, once. A retry changes nothing; a report whose
    declared files cannot be read raises `FindingsUnreadable` and stays unprojected."""
    async with sessions() as session, session.begin():
        analysis = await session.scalar(
            sa.select(Analysis).where(Analysis.analysis_id == analysis_id, _UNKEPT)
        )
        if analysis is None:
            return
        spec = _declared(analysis.producer)
        if spec is None:
            return
        await index_analysis_files(session, storage, analysis)
        files = {
            row.path: row
            for row in await session.scalars(
                sa.select(AnalysisFile).where(
                    AnalysisFile.analysis_id == analysis_id,
                    AnalysisFile.path.in_(
                        [spec.attempts, spec.misses, spec.suggestions]
                    ),
                )
            )
        }
        job_ids = list(
            await session.scalars(
                sa.select(AnalysisJob.job_id).where(
                    AnalysisJob.analysis_id == analysis_id
                )
            )
        )
        scope = await scope_of(
            session,
            round_id=analysis.round_id,
            group_id=analysis.group_id,
            job_ids=job_ids,
        )
        report = _Report(
            analysis_id,
            analysis.previous_analysis_id,
            analysis.ended_at or analysis.created_at,
        )
    attempts, misses, suggestions = (
        files.get(name or "") for name in (spec.attempts, spec.misses, spec.suggestions)
    )
    if attempts is not None:
        await _project_attempts(sessions, storage, analysis_id, attempts)
    missed = await asyncio.to_thread(_read_json, storage, misses) if misses else {}
    concluded = (
        await asyncio.to_thread(_read_json, storage, suggestions) if suggestions else {}
    )
    async with sessions() as session, session.begin():
        # The mark and the rows land together, so whoever sets it writes them once.
        claimed = await session.scalar(
            sa.update(Analysis)
            .where(Analysis.analysis_id == analysis_id, Analysis.findings_at.is_(None))
            .values(findings_at=sa.func.now())
            .returning(Analysis.analysis_id)
        )
        if claimed is None:
            return
        await _insert_misses(session, analysis_id, _objects(missed, "misses"))
        if scope is not None:
            await _raise_issues(
                session, report, scope, _objects(concluded, "suggestions")
            )
            await _record_verdicts(
                session, report, scope, _objects(concluded, "verdicts")
            )
        # A verdict can leave every watched issue column as it was, and a board's
        # invented-claim rate reads the attempts of reports spanning benchmarks too.
        await notify_benchmark_analyses(session, analysis_ids=[analysis_id])


async def keep_findings(
    sessions: async_sessionmaker[AsyncSession],
    storage: ObjectStorage,
    analysis_id: UUID,
) -> None:
    """Project a report just filed; whatever goes wrong, it stays filed and unprojected
    for `analysis-findings-backfill` to read again."""
    try:
        await project_findings(sessions, storage, analysis_id)
    except Exception:  # noqa: BLE001 -- filing has committed, so this must not fail it
        logger.exception("analysis %s: findings not kept", analysis_id)


async def backfill_findings(
    sessions: async_sessionmaker[AsyncSession], storage: ObjectStorage
) -> tuple[int, list[str]]:
    """Project every report filed before findings were kept, oldest first so a verdict
    finds the issue it names; how many were read, and why any could not be."""
    async with sessions() as session:
        ids = list(
            await session.scalars(
                sa.select(Analysis.analysis_id)
                .where(_UNKEPT)
                .order_by(sa.func.coalesce(Analysis.ended_at, Analysis.created_at))
            )
        )
    failures = []
    for analysis_id in ids:
        try:
            await project_findings(sessions, storage, analysis_id)
        except Exception as exc:  # noqa: BLE001 -- one report never stops the rest
            failures.append(f"{analysis_id}: {exc}")
    return len(ids), failures
