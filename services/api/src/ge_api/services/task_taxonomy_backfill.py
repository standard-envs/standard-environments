"""Audit and backfill benchmark taxonomy from the local catalog tree."""

from __future__ import annotations

import re
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Task,
    TaskTaxonomySuggestion,
    TaskTaxonomyTerm,
)
from ge_api.services.dataset_catalog import load_catalog_snapshot, maintenance_blockers
from ge_api.services.task_taxonomy import (
    ExtractedTaxonomy,
    TaxonomyKind,
    extract_taxonomy,
    normalize_taxonomy_key,
    resolve_taxonomy,
)
from ge_core.models.task import TaskProvenance

_KINDS: tuple[TaxonomyKind, ...] = ("domain", "category")


@dataclass(frozen=True, slots=True)
class TaxonomyDatasetAudit:
    catalog_dataset_id: str
    task_count: int


@dataclass(frozen=True, slots=True)
class TaxonomyBackfillDecision:
    catalog_dataset_id: str
    source_task_id: str
    task_id: str
    kind: TaxonomyKind
    previous_value: str | None
    proposed_value: str
    source: str


@dataclass(frozen=True, slots=True)
class TaxonomyMissingEvidence:
    catalog_dataset_id: str
    source_task_id: str
    task_id: str
    kind: TaxonomyKind
    checked_paths: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TaxonomyBackfillSuggestion:
    catalog_dataset_id: str
    source_task_id: str
    kind: TaxonomyKind
    raw_value: str
    normalized_value: str
    proposed_key: str
    proposed_label: str
    reason: str
    source: str


@dataclass(frozen=True, slots=True)
class TaxonomyBackfillError:
    catalog_dataset_id: str
    source_task_id: str | None
    code: str
    detail: str


@dataclass(frozen=True, slots=True)
class TaxonomyBackfillReport:
    """One backfill's outcome: `changed` and `unchanged` count label values (a domain
    or a category), and `skipped` counts memberships left for the next run."""

    apply: bool
    datasets: tuple[TaxonomyDatasetAudit, ...]
    decisions: tuple[TaxonomyBackfillDecision, ...]
    missing: tuple[TaxonomyMissingEvidence, ...]
    suggestions: tuple[TaxonomyBackfillSuggestion, ...]
    changed: int
    unchanged: int
    errors: tuple[TaxonomyBackfillError, ...]
    skipped: int = 0

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


async def backfill_task_taxonomy(
    session: AsyncSession,
    *,
    catalog_root: Path,
    apply: bool,
) -> TaxonomyBackfillReport:
    """Map finished canonical memberships back to explicit local evidence."""
    if apply:
        return await _backfill_task_taxonomy(
            session,
            catalog_root=catalog_root,
            apply=True,
        )

    preview = await session.begin_nested()
    try:
        return await _backfill_task_taxonomy(
            session,
            catalog_root=catalog_root,
            apply=False,
        )
    finally:
        if preview.is_active:
            await preview.rollback()


type _EvidenceKey = tuple[str, UUID, str, UUID, str]


@dataclass(frozen=True, slots=True)
class _PreparedEvidence:
    """Local evidence read before taking writer locks."""

    extracted: ExtractedTaxonomy
    task_document: dict[str, object]
    dataset_document: dict[str, object]
    readmes: dict[str, str]
    checked_paths: tuple[str, ...]


def _evidence_key(
    name: str, membership: CanonicalDatasetTask, task: Task
) -> _EvidenceKey:
    """Pin evidence to the exact catalog membership and task version."""
    return (
        name,
        membership.dataset_id,
        membership.source_task_id,
        task.task_id,
        membership.task_digest,
    )


async def _catalog_rows(
    session: AsyncSession, name: str, *, locked: set[UUID] | None = None
) -> list[tuple[CanonicalDatasetTask, Task]]:
    """Read eligible members in source order, refreshing ORM rows after locking."""
    statement = (
        sa.select(CanonicalDatasetTask, Task)
        .join(
            CanonicalDatasetPublication,
            CanonicalDatasetPublication.dataset_id == CanonicalDatasetTask.dataset_id,
        )
        .join(Task, Task.task_id == CanonicalDatasetTask.task_id)
        .where(
            CanonicalDatasetPublication.name == name,
            Task.provenance == TaskProvenance.BENCHMARK_REFERENCE,
        )
        .order_by(CanonicalDatasetTask.source_task_id, CanonicalDatasetTask.dataset_id)
    )
    if locked is not None:
        statement = statement.where(
            sa.or_(
                Task.domain.is_(None),
                Task.category.is_(None),
                Task.task_id == sa.any_(uuid_array(sorted(locked))),
            )
        ).execution_options(populate_existing=True)
    rows = await session.execute(statement)
    return [(membership, task) for membership, task in rows.all()]


async def _backfill_task_taxonomy(
    session: AsyncSession,
    *,
    catalog_root: Path,
    apply: bool,
) -> TaxonomyBackfillReport:
    """Run one deterministic pass, with preview writes isolated by the caller."""
    snapshot = load_catalog_snapshot(catalog_root)
    datasets: list[TaxonomyDatasetAudit] = []
    decisions: list[TaxonomyBackfillDecision] = []
    missing: list[TaxonomyMissingEvidence] = []
    suggestions: list[TaxonomyBackfillSuggestion] = []
    errors: list[TaxonomyBackfillError] = []
    changed = 0
    unchanged = 0
    skipped = 0
    changed_rows = 0

    prepared: dict[_EvidenceKey, _PreparedEvidence | None] = {}
    dataset_errors: dict[str, TaxonomyBackfillError] = {}
    member_errors: dict[_EvidenceKey, TaxonomyBackfillError] = {}
    rows_by_dataset: dict[str, list[tuple[CanonicalDatasetTask, Task]]] = {}
    for entry in sorted(
        snapshot.entries, key=lambda item: item.definition.catalog_dataset_id
    ):
        definition = entry.definition
        if maintenance_blockers(entry):
            continue
        name = definition.catalog_dataset_id
        rows = await _catalog_rows(session, name)
        # Review (2026-12-07, #3682): audits describe the first read; late blanks count
        # as skipped. A full post-lock read would extend writer lock time (STA-514).
        if rows:
            datasets.append(TaxonomyDatasetAudit(name, len(rows)))
        pending_rows = [
            (membership, task)
            for membership, task in rows
            if task.domain is None or task.category is None
        ]
        unchanged += (len(rows) - len(pending_rows)) * len(_KINDS)
        rows_by_dataset[name] = pending_rows
        if not pending_rows:
            continue
        for membership, task in pending_rows:
            prepared[_evidence_key(name, membership, task)] = None

        checked_dataset_paths = (
            definition.manifest_path.as_posix(),
            (definition.dataset_root / "README.md").as_posix(),
            (definition.tasks_path / "README.md").as_posix(),
        )
        try:
            dataset_document = _read_toml(
                _catalog_path(catalog_root, definition.manifest_path)
            )
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            dataset_errors[name] = TaxonomyBackfillError(
                name, None, "dataset_descriptor_unreadable", str(exc)
            )
            continue
        dataset_readmes = _read_texts(
            catalog_root,
            (
                definition.dataset_root / "README.md",
                definition.tasks_path / "README.md",
            ),
        )

        for membership, task in pending_rows:
            key = _evidence_key(name, membership, task)
            try:
                source_path = _safe_relative(membership.source_task_id)
            except ValueError as exc:
                member_errors[key] = TaxonomyBackfillError(
                    name,
                    membership.source_task_id,
                    "catalog_member_unreadable",
                    str(exc),
                )
                continue
            task_root_relative = definition.tasks_path / source_path
            task_toml_relative = task_root_relative / "task.toml"
            try:
                task_document = _read_toml(
                    _catalog_path(catalog_root, task_toml_relative)
                )
            except FileNotFoundError as exc:
                member_errors[key] = TaxonomyBackfillError(
                    name,
                    membership.source_task_id,
                    "catalog_member_unreadable",
                    str(exc),
                )
                task_document = {}
            except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
                member_errors[key] = TaxonomyBackfillError(
                    name,
                    membership.source_task_id,
                    "catalog_member_unreadable",
                    str(exc),
                )
                continue

            task_readme_relative = task_root_relative / "README.md"
            readmes = {
                **dataset_readmes,
                **_read_texts(catalog_root, (task_readme_relative,)),
            }
            checked_paths = tuple(
                dict.fromkeys(
                    (
                        task_toml_relative.as_posix(),
                        *checked_dataset_paths,
                        task_readme_relative.as_posix(),
                    )
                )
            )
            extracted = extract_taxonomy(
                task_document,
                dataset_document,
                readmes,
                definition.catalog_dataset_id,
            )
            prepared[key] = _PreparedEvidence(
                extracted, task_document, dataset_document, readmes, checked_paths
            )

    if apply:
        from ge_api.services.canonical_task_counts import lock_task_writes

        locked = {key[3] for key in prepared}
        await lock_task_writes(session, tasks=locked)
        # Refresh all candidates before writes, including tasks shared across datasets.
        rows_by_dataset = {
            name: await _catalog_rows(session, name, locked=locked)
            for name in rows_by_dataset
        }

    for name, rows in rows_by_dataset.items():
        for membership, task in rows:
            key = _evidence_key(name, membership, task)
            if task.domain is not None and task.category is not None:
                if key in prepared:
                    unchanged += len(_KINDS)
                continue
            if key not in prepared:
                skipped += 1
                continue
            if name in dataset_errors:
                errors.append(dataset_errors.pop(name))
            if key in member_errors:
                errors.append(member_errors[key])
            evidence = prepared[key]
            if evidence is None:
                continue
            extracted = evidence.extracted
            unresolved = ExtractedTaxonomy(
                domain=extracted.domain if task.domain is None else None,
                category=extracted.category if task.category is None else None,
            )
            resolved = await resolve_taxonomy(
                session,
                unresolved,
                catalog_dataset_id=name,
                source_task_id=membership.source_task_id,
                persist=True,
            )
            row_changed = False
            for kind in _KINDS:
                previous = getattr(task, kind)
                proposed = getattr(resolved, kind)
                candidate = getattr(unresolved, kind)
                if previous is not None:
                    unchanged += 1
                    continue
                if proposed is None or candidate is None:
                    missing.append(
                        TaxonomyMissingEvidence(
                            name,
                            membership.source_task_id,
                            str(task.task_id),
                            kind,
                            evidence.checked_paths,
                        )
                    )
                    suggestions.extend(
                        await _prose_suggestions(
                            session,
                            kind=kind,
                            catalog_dataset_id=name,
                            source_task_id=membership.source_task_id,
                            task_document=evidence.task_document,
                            dataset_document=evidence.dataset_document,
                            readmes=evidence.readmes,
                            apply=apply,
                        )
                    )
                    continue
                decisions.append(
                    TaxonomyBackfillDecision(
                        name,
                        membership.source_task_id,
                        str(task.task_id),
                        kind,
                        previous,
                        proposed,
                        candidate.source,
                    )
                )
                changed += 1
                row_changed = True
                if apply:
                    setattr(task, kind, proposed)

            suggestions.extend(
                TaxonomyBackfillSuggestion(
                    name,
                    membership.source_task_id,
                    item.kind,
                    item.raw_value,
                    item.normalized_value,
                    item.proposed_key,
                    item.proposed_label,
                    item.reason,
                    item.source,
                )
                for item in resolved.suggestions
            )
            if apply and row_changed:
                changed_rows += 1
                if changed_rows % 250 == 0:
                    await session.flush()

    if apply:
        await session.flush()
    return TaxonomyBackfillReport(
        apply=apply,
        datasets=tuple(sorted(datasets, key=lambda item: item.catalog_dataset_id)),
        decisions=tuple(
            sorted(
                decisions,
                key=lambda item: (
                    item.catalog_dataset_id,
                    item.source_task_id,
                    item.kind,
                ),
            )
        ),
        missing=tuple(
            sorted(
                missing,
                key=lambda item: (
                    item.catalog_dataset_id,
                    item.source_task_id,
                    item.kind,
                ),
            )
        ),
        suggestions=tuple(
            sorted(
                suggestions,
                key=lambda item: (
                    item.kind,
                    item.normalized_value,
                    item.catalog_dataset_id,
                    item.source_task_id,
                ),
            )
        ),
        changed=changed,
        unchanged=unchanged,
        errors=tuple(
            sorted(
                errors,
                key=lambda item: (
                    item.catalog_dataset_id,
                    item.source_task_id or "",
                    item.code,
                ),
            )
        ),
        skipped=skipped,
    )


async def _prose_suggestions(
    session: AsyncSession,
    *,
    kind: TaxonomyKind,
    catalog_dataset_id: str,
    source_task_id: str,
    task_document: dict[str, object],
    dataset_document: dict[str, object],
    readmes: dict[str, str],
    apply: bool,
) -> list[TaxonomyBackfillSuggestion]:
    terms = list(
        await session.scalars(
            sa.select(TaskTaxonomyTerm).where(TaskTaxonomyTerm.kind == kind)
        )
    )
    prose = dict(readmes)
    task_table = task_document.get("task")
    if isinstance(task_table, dict) and isinstance(task_table.get("description"), str):
        prose["task.toml"] = task_table["description"]
    dataset_table = dataset_document.get("dataset")
    if isinstance(dataset_table, dict) and isinstance(
        dataset_table.get("description"), str
    ):
        prose["dataset.toml"] = dataset_table["description"]

    output: list[TaxonomyBackfillSuggestion] = []
    for path, text in sorted(prose.items()):
        normalized_prose = normalize_taxonomy_key(text)
        for term in terms:
            if (
                re.search(
                    rf"(?:^| ){re.escape(term.normalized_key)}(?: |$)", normalized_prose
                )
                is None
            ):
                continue
            reason = f"readme_phrase_match:{path}"
            output.append(
                TaxonomyBackfillSuggestion(
                    catalog_dataset_id,
                    source_task_id,
                    kind,
                    term.canonical_label,
                    term.normalized_key,
                    term.normalized_key,
                    term.canonical_label,
                    reason,
                    path,
                )
            )
            if apply:
                exists = await session.scalar(
                    sa.select(TaskTaxonomySuggestion.suggestion_id).where(
                        TaskTaxonomySuggestion.kind == kind,
                        TaskTaxonomySuggestion.catalog_dataset_id == catalog_dataset_id,
                        TaskTaxonomySuggestion.source_task_id == source_task_id,
                        TaskTaxonomySuggestion.normalized_value == term.normalized_key,
                        TaskTaxonomySuggestion.proposed_key == term.normalized_key,
                    )
                )
                if exists is None:
                    session.add(
                        TaskTaxonomySuggestion(
                            kind=kind,
                            catalog_dataset_id=catalog_dataset_id,
                            source_task_id=source_task_id,
                            raw_value=term.canonical_label,
                            normalized_value=term.normalized_key,
                            proposed_key=term.normalized_key,
                            reason=reason,
                        )
                    )
    return output


def _safe_relative(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError(f"unsafe catalog path: {value}")
    return path


def _catalog_path(root: Path, relative: PurePosixPath) -> Path:
    safe = _safe_relative(relative.as_posix())
    return root.joinpath(*safe.parts)


def _read_toml(path: Path) -> dict[str, object]:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _read_texts(root: Path, paths: tuple[PurePosixPath, ...]) -> dict[str, str]:
    output: dict[str, str] = {}
    for relative in paths:
        try:
            output[relative.as_posix()] = _catalog_path(root, relative).read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            continue
    return output


__all__ = [
    "TaxonomyBackfillDecision",
    "TaxonomyBackfillError",
    "TaxonomyBackfillReport",
    "TaxonomyBackfillSuggestion",
    "TaxonomyDatasetAudit",
    "TaxonomyMissingEvidence",
    "backfill_task_taxonomy",
]
