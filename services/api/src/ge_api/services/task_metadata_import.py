"""Import generated task metadata documents from JSONL, matched to task versions."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    DatasetPipelineDefinition,
    Task,
    TaskMetadataDocument,
)
from ge_api.services.dataset_filters import current_publication_ids
from ge_api.services.task_search_mcps import write_task_search_mcps
from ge_cli_core.harbor.task_instruction import resolve_instruction_path
from ge_core.bundle import bundle_view
from ge_core.ports.storage import ObjectStorage

#: The files that name a task's first instruction and hold its text.
INSTRUCTION_FILES = ("task.toml", "instruction.md", "steps/*/instruction.md")
#: Records resolved per batch, bounding memory and the size of each query.
CHUNK_RECORDS = 500
#: Failure lines kept per category in the report.
SAMPLE_CAP = 10
#: Outcomes that are not failures; `shared` is a version another folder's record wrote.
SETTLED = ("written", "replaced", "unchanged", "shared")
#: Every outcome a record can have, settled ones first.
OUTCOMES = (
    *SETTLED,
    "unknown_dataset",
    "unknown_task",
    "stale_instruction",
    "unreadable",
    "invalid",
)
_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(slots=True)
class MetadataImportReport:
    """Counts per outcome, with a capped sample of each failure."""

    counts: Counter[str] = field(default_factory=Counter)
    samples: dict[str, list[str]] = field(default_factory=dict)

    def add(self, outcome: str, detail: str | None = None) -> None:
        """Count one record, keeping *detail* while the category's sample has room."""
        self.counts[outcome] += 1
        if (
            detail is not None
            and len(self.samples.setdefault(outcome, [])) < SAMPLE_CAP
        ):
            self.samples[outcome].append(detail)

    @property
    def failed(self) -> bool:
        """Whether any record was refused, which makes the command exit 1."""
        return any(self.counts[name] for name in OUTCOMES if name not in SETTLED)

    def as_json(self) -> dict[str, Any]:
        """The report as printed and written by the command."""
        return {
            **{name: self.counts[name] for name in OUTCOMES},
            "samples": self.samples,
        }


@dataclass(frozen=True, slots=True)
class _Record:
    """One valid input line: where it points and what would be stored."""

    line: int
    dataset: str
    task: str
    instruction_sha256: str
    document: dict[str, Any]
    generator: dict[str, Any]

    @property
    def label(self) -> str:
        """The record as a failure line names it."""
        return f"line {self.line} {self.dataset}/{self.task}"


@dataclass(frozen=True, slots=True)
class _Target:
    """The task version a record resolves to, and where its bundle is stored."""

    task_id: UUID
    digest: str
    archive_digest: str | None


def _refuse_constant(name: str) -> Any:
    """Refuse NaN and Infinity, which Python's JSON accepts and JSONB does not."""
    raise ValueError(f"{name} is not a JSON number")


def _holds_nul(value: Any) -> bool:
    """Whether any decoded string or key holds a NUL, which JSONB text cannot store."""
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        return any(_holds_nul(k) or _holds_nul(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_holds_nul(v) for v in value)
    return False


def parse_record(
    line_no: int, raw: str, default_generator: dict[str, Any] | None
) -> _Record | str:
    """A record, or the reason the line cannot be imported."""
    try:
        data = json.loads(raw, parse_constant=_refuse_constant)
    except ValueError as exc:
        return f"line {line_no}: not JSON JSONB can store ({str(exc)[:120]})"
    if not isinstance(data, dict):
        return f"line {line_no}: not a JSON object"
    if _holds_nul(data):
        return f"line {line_no}: holds a NUL character, which JSONB cannot store"
    dataset, task, sha = (
        data.get(key) for key in ("dataset", "task", "instruction_sha256")
    )
    if not (isinstance(dataset, str) and dataset and isinstance(task, str) and task):
        return f"line {line_no}: dataset and task must be non-empty strings"
    if not (isinstance(sha, str) and _SHA256.fullmatch(sha)):
        return f"line {line_no}: instruction_sha256 is not 64 lowercase hex"
    generator = data.get("generator", default_generator)
    if not isinstance(generator, dict) or not generator:
        return f"line {line_no}: no generator on the record and none given"
    document = {key: value for key, value in data.items() if key != "generator"}
    return _Record(line_no, dataset, task, sha, document, generator)


def read_chunks(
    path: Path, default_generator: dict[str, Any] | None
) -> Iterator[tuple[list[_Record], list[str]]]:
    """The file in batches of valid records and invalid-line reasons."""
    records: list[_Record] = []
    invalid: list[str] = []
    with path.open(encoding="utf-8") as handle:
        for line_no, raw in enumerate(handle, start=1):
            if not raw.strip():
                continue
            parsed = parse_record(line_no, raw, default_generator)
            if isinstance(parsed, str):
                invalid.append(parsed)
            else:
                records.append(parsed)
            if len(records) + len(invalid) >= CHUNK_RECORDS:
                yield records, invalid
                records, invalid = [], []
    if records or invalid:
        yield records, invalid


async def _resolve(
    session: AsyncSession, records: list[_Record]
) -> tuple[set[str], dict[tuple[str, str], list[_Target]]]:
    """The dataset folders that reach a current publication, and every task version a
    folder task backs (one folder can feed several catalog datasets)."""
    roots = text_array({record.dataset for record in records})
    current = sa.and_(
        DatasetPipelineDefinition.active.is_(True),  # a retired root is no alias
        CanonicalDatasetPublication.name
        == DatasetPipelineDefinition.catalog_dataset_id,
        CanonicalDatasetPublication.dataset_id.in_(current_publication_ids()),
    )
    known = set(
        await session.scalars(
            sa.select(DatasetPipelineDefinition.dataset_root)
            .join(CanonicalDatasetPublication, current)
            .where(DatasetPipelineDefinition.dataset_root == sa.any_(roots))
        )
    )
    rows = await session.execute(
        sa.select(
            DatasetPipelineDefinition.dataset_root,
            CanonicalDatasetTask.bundle_path,
            CanonicalDatasetTask.task_id,
            CanonicalDatasetTask.task_digest,
            Task.archive_digest,
        )
        .join(CanonicalDatasetPublication, current)
        .join(
            CanonicalDatasetTask,
            CanonicalDatasetTask.dataset_id == CanonicalDatasetPublication.dataset_id,
        )
        .join(Task, Task.task_id == CanonicalDatasetTask.task_id)
        .where(
            in_arrays(
                (
                    DatasetPipelineDefinition.dataset_root,
                    CanonicalDatasetTask.bundle_path,
                ),
                # One position per record: `in_arrays` pairs the arrays by index.
                text_array(record.dataset for record in records),
                text_array(f"tasks/{record.task}" for record in records),
            )
        )
    )
    targets: dict[tuple[str, str], list[_Target]] = {}
    for root, path, task_id, digest, archive in rows:
        found = targets.setdefault((root, path.removeprefix("tasks/")), [])
        if all(target.task_id != task_id for target in found):  # one version, two pubs
            found.append(_Target(task_id, digest, archive))
    return known, targets


async def _instruction_sha256(storage: ObjectStorage, archive_digest: str) -> str:
    """The hash of the bundle's first instruction, as the plugin hashed its text."""
    async with bundle_view(storage, archive_digest, INSTRUCTION_FILES) as root:
        found = resolve_instruction_path(root)
        if found is None:
            raise FileNotFoundError("no regular instruction.md")
        raw = found.read_bytes()
    # Raw bytes, no newline translation: the plugin hashes task-index text, which keeps
    # CRLF as written, so normalizing here would mismatch every CRLF instruction.
    return hashlib.sha256(raw.decode("utf-8").encode("utf-8")).hexdigest()


async def import_task_metadata(
    session: AsyncSession,
    storage: ObjectStorage,
    path: Path,
    *,
    apply: bool,
    concurrency: int = 8,
    default_generator: dict[str, Any] | None = None,
) -> MetadataImportReport:
    """Resolve, check and (with *apply*) store every record in the JSONL at *path*."""
    report = MetadataImportReport()
    semaphore = asyncio.Semaphore(concurrency)
    # One row per version per run, so an upsert never repeats a key.
    seen: set[UUID] = set()
    seen_records: set[tuple[str, str]] = set()

    async def current_sha(target: _Target) -> tuple[str | None, str]:
        """The stored instruction's hash, or None and why the bundle cannot be read."""
        if target.archive_digest is None:
            return None, "no stored bundle"
        try:
            async with semaphore:
                return await _instruction_sha256(storage, target.archive_digest), ""
        except Exception as exc:  # noqa: BLE001 -- one unreadable bundle must not stop the import
            return None, f"{type(exc).__name__}: {exc}"[:200]

    for records, invalid in read_chunks(path, default_generator):
        for reason in invalid:
            report.add("invalid", reason)
        known, targets = await _resolve(session, records) if records else (set(), {})
        # End the read transaction: the bundle reads below can take minutes.
        await session.rollback()
        matched: list[tuple[_Record, _Target]] = []
        for record in records:
            key = (record.dataset, record.task)
            if key in seen_records:
                report.add(
                    "invalid", f"{record.label}: task appears twice in the input"
                )
                continue
            seen_records.add(key)
            found = targets.get(key, [])
            if record.dataset not in known:
                report.add("unknown_dataset", record.label)
            elif not found:
                report.add("unknown_task", record.label)
            matched.extend(
                (record, target)
                for target in (found if record.dataset in known else [])
            )
        shas = await asyncio.gather(*(current_sha(target) for _, target in matched))
        fresh = []
        for (record, target), (sha, why) in zip(matched, shas, strict=True):
            if sha is None:
                report.add("unreadable", f"{record.label}: {why}")
            elif sha != record.instruction_sha256:
                report.add("stale_instruction", record.label)
            elif target.task_id in seen:
                # Identical tasks in two benchmarks share a row; first good record wins.
                report.add("shared")
            else:
                seen.add(target.task_id)
                fresh.append((record, target))
        existing = {
            row.task_id: row
            for row in await session.scalars(
                sa.select(TaskMetadataDocument).where(
                    TaskMetadataDocument.task_id
                    == sa.any_(uuid_array(target.task_id for _, target in fresh))
                )
            )
        }
        rows = []
        projections = []
        # Lock the source rows in the same order as the backfill.
        for record, target in sorted(fresh, key=lambda pair: pair[1].task_id):
            values = {
                "task_id": target.task_id,
                "digest": target.digest,
                "instruction_sha256": record.instruction_sha256,
                "document": record.document,
                "generator": record.generator,
            }
            row = existing.get(target.task_id)
            if row is None:
                report.add("written")
            elif all(getattr(row, key) == value for key, value in values.items()):
                report.add("unchanged")
                continue
            else:
                report.add("replaced")
            rows.append(values)
            projections.append((target.task_id, target.digest, record.document))
        if apply and rows:
            statement = insert(TaskMetadataDocument).values(rows)
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=["task_id"],
                    set_={
                        **{
                            key: statement.excluded[key]
                            for key in rows[0]
                            if key != "task_id"
                        },
                        "updated_at": sa.func.now(),
                    },
                )
            )
            await write_task_search_mcps(session, projections)
            await session.commit()
        else:
            await session.rollback()  # a dry or empty chunk holds nothing open
    return report
