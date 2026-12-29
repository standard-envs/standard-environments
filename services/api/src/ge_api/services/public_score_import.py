"""Validate and idempotently import public score JSONL snapshots into PostgreSQL."""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import Insert, insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    BenchmarkPublicScoreSnapshot,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Task,
    TaskPublicScoreSnapshot,
)
from ge_api.services.public_score_adapters import (
    PublicScoreSource,
    RuntimeUnit,
    ScoreUnit,
    TaskPublicScoreSnapshotRecord,
)

# Review (local): asyncpg limits each query to 32767 binds (db/base.py:72); batching
# 500 rows (19 cols = 9500 binds) keeps total input size unbounded without crashing.
CHUNK_RECORDS = 500
_SCHEMA_VERSION = 1
_INVALID_JSONB_TEXT = re.compile(r"[\x00\ud800-\udfff]")

_TASK_PK = (
    "task_id",
    "benchmark",
    "source_adapter",
    "source_url",
    "source_revision",
)
_TASK_UPDATE_COLS = (
    "digest",
    "task_name",
    "score_unit",
    "model_count",
    "strongest_model",
    "strongest_score",
    "weakest_model",
    "weakest_score",
    "mean_score",
    "median_score",
    "per_model_scores",
    "typical_runtime_sec",
    "runtime_field_name",
    "runtime_unit",
)
_BENCHMARK_PK = (
    "dataset_id",
    "split_name",
    "source_adapter",
    "source_url",
    "source_revision",
)
_BENCHMARK_UPDATE_COLS = (
    "score_unit",
    "model_count",
    "strongest_model",
    "strongest_score",
    "weakest_model",
    "weakest_score",
    "mean_score",
    "median_score",
    "per_model_scores",
    "typical_runtime_sec",
    "runtime_field_name",
    "runtime_unit",
)
_UNMATCHED_STATUSES = (
    "unknown_benchmark",
    "ambiguous_benchmark",
    "unknown_task",
    "ambiguous_task",
)


@dataclass(frozen=True, slots=True)
class PublicScoreImportDiagnostic:
    """Structured per-line outcome for a skipped or invalid input record."""

    line: int
    status: str
    reason: str
    benchmark: str | None = None
    task_name: str | None = None
    split_name: str | None = None

    def as_json(self) -> dict[str, Any]:
        """Render this diagnostic as a JSON-serializable object."""
        return {
            "line": self.line,
            "status": self.status,
            "benchmark": self.benchmark,
            "task_name": self.task_name,
            "split_name": self.split_name,
            "reason": self.reason,
        }


@dataclass(slots=True)
class PublicScoreImportReport:
    """Aggregate counts and per-line diagnostics from one import run."""

    mode: Literal["dry_run", "apply"]
    counts: Counter[str] = field(default_factory=Counter)
    diagnostics: list[PublicScoreImportDiagnostic] = field(default_factory=list)

    @property
    def matched(self) -> int:
        """Total valid records that resolved to a canonical target."""
        return self.counts["upserted"] + self.counts["unchanged"]

    @property
    def upserted(self) -> int:
        """New or modified snapshot rows written (or planned on dry-run)."""
        return self.counts["upserted"]

    @property
    def unchanged(self) -> int:
        """Matched snapshot rows identical to what is already stored."""
        return self.counts["unchanged"]

    @property
    def unknown_benchmark(self) -> int:
        """Records whose benchmark matched no current canonical publication."""
        return self.counts["unknown_benchmark"]

    @property
    def ambiguous_benchmark(self) -> int:
        """Records whose short benchmark slug matched multiple publications."""
        return self.counts["ambiguous_benchmark"]

    @property
    def unknown_task(self) -> int:
        """Task records matching no task in the resolved publication."""
        return self.counts["unknown_task"]

    @property
    def ambiguous_task(self) -> int:
        """Task records matching multiple distinct task versions."""
        return self.counts["ambiguous_task"]

    @property
    def unmatched(self) -> int:
        """Total records that failed canonical resolution."""
        return sum(self.counts[name] for name in _UNMATCHED_STATUSES)

    @property
    def invalid(self) -> int:
        """Total malformed, inconsistent, or duplicate input lines."""
        return self.counts["invalid"]

    @property
    def total_records(self) -> int:
        """Total non-blank JSONL lines inspected."""
        return self.matched + self.unmatched + self.invalid

    @property
    def task_records(self) -> int:
        """Number of valid parsed task-level records."""
        return self.counts["task_records"]

    @property
    def benchmark_records(self) -> int:
        """Number of valid parsed benchmark-level records."""
        return self.counts["benchmark_records"]

    @property
    def failed(self) -> bool:
        """Whether any line was invalid or failed canonical resolution."""
        return bool(self.invalid or self.unmatched)

    def add_diagnostic(
        self,
        line: int,
        status: str,
        reason: str,
        *,
        benchmark: str | None = None,
        task_name: str | None = None,
        split_name: str | None = None,
    ) -> None:
        """Increment a failure status counter and record its line diagnostic."""
        self.counts[status] += 1
        self.diagnostics.append(
            PublicScoreImportDiagnostic(
                line=line,
                status=status,
                reason=reason,
                benchmark=benchmark,
                task_name=task_name,
                split_name=split_name,
            )
        )

    def as_json(self) -> dict[str, Any]:
        """Render the complete JSON report printed and saved by the CLI."""
        return {
            "mode": self.mode,
            "total_records": self.total_records,
            "matched": self.matched,
            "upserted": self.upserted,
            "unchanged": self.unchanged,
            "unmatched": self.unmatched,
            "unknown_benchmark": self.unknown_benchmark,
            "ambiguous_benchmark": self.ambiguous_benchmark,
            "unknown_task": self.unknown_task,
            "ambiguous_task": self.ambiguous_task,
            "invalid": self.invalid,
            "task_records": self.task_records,
            "benchmark_records": self.benchmark_records,
            "diagnostics": [item.as_json() for item in self.diagnostics],
        }


@dataclass(frozen=True, slots=True)
class ParsedPublicScoreRecord:
    """One validated task- or benchmark-level snapshot ready for resolution."""

    line: int
    kind: Literal["task", "benchmark"]
    benchmark: str
    task_name: str | None
    split_name: str | None
    source_adapter: str
    source_url: str
    source_revision: str
    score_unit: str
    model_count: int
    strongest_model: str
    strongest_score: float
    weakest_model: str
    weakest_score: float
    mean_score: float
    median_score: float
    per_model_scores: dict[str, float]
    typical_runtime_sec: float | None
    runtime_field_name: str | None
    runtime_unit: str | None

    @property
    def input_key(self) -> tuple[str, ...]:
        """Deduplication key before canonical resolution."""
        subject = self.task_name if self.kind == "task" else self.split_name
        assert subject is not None
        return (
            self.kind,
            self.benchmark,
            subject,
            self.source_adapter,
            self.source_url,
            self.source_revision,
        )

    def snapshot_values(self) -> dict[str, Any]:
        """Common non-identity columns copied cleanly for JSONB persistence."""
        return {
            "score_unit": self.score_unit,
            "model_count": self.model_count,
            "strongest_model": self.strongest_model,
            "strongest_score": self.strongest_score,
            "weakest_model": self.weakest_model,
            "weakest_score": self.weakest_score,
            "mean_score": self.mean_score,
            "median_score": self.median_score,
            "per_model_scores": dict(self.per_model_scores),
            "typical_runtime_sec": self.typical_runtime_sec,
            "runtime_field_name": self.runtime_field_name,
            "runtime_unit": self.runtime_unit,
        }


def _refuse_constant(name: str) -> Any:
    """Reject NaN and Infinity, which Python accepts and JSONB does not."""
    raise ValueError(f"{name} is not a JSON number")


def _holds_invalid_text(value: Any) -> bool:
    """Report whether any key or string holds a NUL or unpaired surrogate."""
    if isinstance(value, str):
        return _INVALID_JSONB_TEXT.search(value) is not None
    if isinstance(value, dict):
        return any(
            _holds_invalid_text(k) or _holds_invalid_text(v) for k, v in value.items()
        )
    if isinstance(value, list):
        return any(_holds_invalid_text(v) for v in value)
    return False


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject repeated keys before a JSON object becomes a dictionary."""
    data: dict[str, Any] = {}
    for key, value in pairs:
        if key in data:
            raise ValueError(f"duplicate key {key!r}")
        data[key] = value
    return data


def _decode_strict_json_object(raw: str) -> dict[str, Any]:
    """Decode one JSON object and reject text PostgreSQL JSONB cannot store."""
    try:
        data = json.loads(
            raw, parse_constant=_refuse_constant, object_pairs_hook=_unique_json_object
        )
    except ValueError as exc:
        raise ValueError(f"not JSON JSONB can store ({str(exc)[:120]})") from exc
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    if _holds_invalid_text(data):
        raise ValueError(
            "holds a NUL or unpaired surrogate character, which JSONB cannot store"
        )
    return data


def _json_number(value: Any, field_name: str) -> float:
    """Require a finite JSON number and reject booleans and numeric strings."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError(f"{field_name} must be numeric")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{field_name} must be finite") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field_name} must be finite")
    return number


def _check_nonblank_str(value: Any, field_name: str) -> str:
    """Require a string containing at least one non-whitespace character."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


def _check_summary_fields(
    data: dict[str, Any], computed: TaskPublicScoreSnapshotRecord
) -> None:
    """Verify any embedded summary statistics match the recomputed model scores."""
    if "model_count" in data:
        count = data["model_count"]
        if type(count) is not int or count != computed.model_count:
            raise ValueError(
                f"model_count {count!r} does not match {computed.model_count}"
            )
    for key in ("strongest_model", "weakest_model"):
        if key in data:
            expected = getattr(computed, key)
            if not isinstance(data[key], str) or data[key] != expected:
                raise ValueError(f"{key} {data[key]!r} does not match {expected!r}")
    for key in ("strongest_score", "weakest_score"):
        if key in data:
            actual = _json_number(data[key], key)
            expected = getattr(computed, key)
            if actual != expected:
                raise ValueError(f"{key} {actual!r} does not match {expected!r}")
    for key in ("mean_score", "median_score"):
        if key in data:
            actual = _json_number(data[key], key)
            expected = getattr(computed, key)
            if not math.isclose(actual, expected, rel_tol=0.0, abs_tol=1e-12):
                raise ValueError(f"{key} {actual!r} does not match {expected!r}")


def parse_public_score_line(line_no: int, raw: str) -> ParsedPublicScoreRecord | str:
    """Parse and strictly validate one JSONL record, or return its error."""
    try:
        data = _decode_strict_json_object(raw)
        version = data.get("schema_version")
        if type(version) is not int or version != _SCHEMA_VERSION:
            raise ValueError(f"schema_version must be {_SCHEMA_VERSION}")
        has_task = "task_name" in data
        has_split = "split_name" in data
        if has_task and has_split:
            raise ValueError("record cannot include both task_name and split_name")
        if not has_task and not has_split:
            raise ValueError("record must include either task_name or split_name")
        if has_task:
            kind: Literal["task", "benchmark"] = "task"
            task_name: str | None = _check_nonblank_str(data["task_name"], "task_name")
            split_name: str | None = None
        else:
            kind = "benchmark"
            raw_split = data["split_name"]
            if not isinstance(raw_split, str) or (
                raw_split != "" and not raw_split.strip()
            ):
                raise ValueError("split_name must be empty or non-blank string")
            task_name = None
            split_name = raw_split

        benchmark = _check_nonblank_str(data.get("benchmark"), "benchmark")
        source_adapter = _check_nonblank_str(
            data.get("source_adapter"), "source_adapter"
        )
        source_url = _check_nonblank_str(data.get("source_url"), "source_url")
        source_revision = _check_nonblank_str(
            data.get("source_revision"), "source_revision"
        )
        raw_unit = _check_nonblank_str(data.get("score_unit"), "score_unit")
        score_unit = ScoreUnit(raw_unit)
        PublicScoreSource(benchmark, source_url, source_revision, score_unit)

        raw_scores = data.get("per_model_scores")
        if not isinstance(raw_scores, dict) or not raw_scores:
            raise ValueError("per_model_scores must be a non-empty object")
        scores = {
            _check_nonblank_str(model, "model"): _json_number(
                score, f"per_model_scores[{model!r}]"
            )
            for model, score in raw_scores.items()
        }

        raw_runtime = data.get("typical_runtime_sec")
        runtime_sec = (
            None
            if raw_runtime is None
            else _json_number(raw_runtime, "typical_runtime_sec")
        )
        raw_field = data.get("runtime_field_name")
        if raw_field is not None and not isinstance(raw_field, str):
            raise ValueError("runtime_field_name must be a string or null")
        raw_runtime_unit = data.get("runtime_unit")
        runtime_unit = (
            None
            if raw_runtime_unit is None
            else RuntimeUnit(_check_nonblank_str(raw_runtime_unit, "runtime_unit"))
        )
        # Validate scores, URL, runtime pairing and stats via the adapter record.
        computed = TaskPublicScoreSnapshotRecord(
            benchmark=benchmark,
            task_name=task_name if task_name is not None else "__benchmark__",
            source_adapter=source_adapter,
            source_url=source_url,
            source_revision=source_revision,
            score_unit=score_unit,
            per_model_scores=scores,
            typical_runtime_sec=runtime_sec,
            runtime_field_name=raw_field,
            runtime_unit=runtime_unit,
        )
        _check_summary_fields(data, computed)
    except ValueError as exc:
        return f"line {line_no}: {exc}"
    return ParsedPublicScoreRecord(
        line=line_no,
        kind=kind,
        benchmark=computed.benchmark,
        task_name=task_name,
        split_name=split_name,
        source_adapter=computed.source_adapter,
        source_url=computed.source_url,
        source_revision=computed.source_revision,
        score_unit=computed.score_unit.value,
        model_count=computed.model_count,
        strongest_model=computed.strongest_model,
        strongest_score=computed.strongest_score,
        weakest_model=computed.weakest_model,
        weakest_score=computed.weakest_score,
        mean_score=computed.mean_score,
        median_score=computed.median_score,
        per_model_scores=dict(computed.per_model_scores),
        typical_runtime_sec=computed.typical_runtime_sec,
        runtime_field_name=computed.runtime_field_name,
        runtime_unit=(
            None if computed.runtime_unit is None else computed.runtime_unit.value
        ),
    )


def _read_chunks(
    path: Path,
) -> Iterator[tuple[list[ParsedPublicScoreRecord], list[tuple[int, str]]]]:
    """Yield input lines in bounded batches of parsed records and invalid errors."""
    records: list[ParsedPublicScoreRecord] = []
    invalid: list[tuple[int, str]] = []
    with path.open(encoding="utf-8") as handle:
        for line_no, raw in enumerate(handle, start=1):
            if not raw.strip():
                continue
            parsed = parse_public_score_line(line_no, raw)
            if isinstance(parsed, str):
                invalid.append((line_no, parsed))
            else:
                records.append(parsed)
            if len(records) + len(invalid) >= CHUNK_RECORDS:
                yield records, invalid
                records, invalid = [], []
    if records or invalid:
        yield records, invalid


def _build_snapshot_upsert(
    model: type[TaskPublicScoreSnapshot] | type[BenchmarkPublicScoreSnapshot],
    rows: Sequence[dict[str, Any]],
    pk_cols: tuple[str, ...],
    update_cols: tuple[str, ...],
) -> Insert:
    """Build an idempotent PostgreSQL upsert skipping unchanged rows."""
    stmt = insert(model).values(list(rows))
    changed = sa.or_(
        *(
            getattr(model, col).is_distinct_from(stmt.excluded[col])
            for col in update_cols
        )
    )
    return stmt.on_conflict_do_update(
        index_elements=list(pk_cols),
        set_={
            **{col: stmt.excluded[col] for col in update_cols},
            "imported_at": sa.func.now(),
        },
        where=changed,
    )


def build_task_snapshot_upsert(rows: Sequence[dict[str, Any]]) -> Insert:
    """Build the PostgreSQL upsert statement for task public score snapshots."""
    return _build_snapshot_upsert(
        TaskPublicScoreSnapshot, rows, _TASK_PK, _TASK_UPDATE_COLS
    )


def build_benchmark_snapshot_upsert(rows: Sequence[dict[str, Any]]) -> Insert:
    """Build the PostgreSQL upsert statement for benchmark public score snapshots."""
    return _build_snapshot_upsert(
        BenchmarkPublicScoreSnapshot,
        rows,
        _BENCHMARK_PK,
        _BENCHMARK_UPDATE_COLS,
    )


async def _resolve_publications(
    session: AsyncSession, benchmarks: set[str]
) -> dict[str, tuple[UUID | None, str | None]]:
    """Map each benchmark name to its unique current dataset_id or error status."""
    if not benchmarks:
        return {}
    names = sorted(benchmarks)
    name_arr = text_array(names)
    basename = sa.func.regexp_replace(CanonicalDatasetPublication.name, "^.*/", "")
    rows = (
        await session.execute(
            sa.select(
                CanonicalDatasetPublication.dataset_id,
                CanonicalDatasetPublication.name,
            ).where(
                CanonicalDatasetPublication.is_current.is_(True),
                sa.or_(
                    CanonicalDatasetPublication.name == sa.any_(name_arr),
                    basename == sa.any_(name_arr),
                ),
            )
        )
    ).all()
    exact: dict[str, UUID] = {}
    by_base: defaultdict[str, list[UUID]] = defaultdict(list)
    for dataset_id, name in rows:
        exact[name] = dataset_id
        by_base[name.rsplit("/", 1)[-1]].append(dataset_id)
    resolved: dict[str, tuple[UUID | None, str | None]] = {}
    for bench in benchmarks:
        if bench in exact:
            resolved[bench] = (exact[bench], None)
        else:
            candidates = by_base.get(bench, [])
            if len(candidates) == 1:
                resolved[bench] = (candidates[0], None)
            elif len(candidates) > 1:
                resolved[bench] = (None, "ambiguous_benchmark")
            else:
                resolved[bench] = (None, "unknown_benchmark")
    return resolved


async def _resolve_tasks(
    session: AsyncSession, pairs: list[tuple[UUID, str]]
) -> dict[tuple[UUID, str], list[tuple[UUID, str]]]:
    """Resolve (dataset_id, task_name) pairs against canonical task membership."""
    if not pairs:
        return {}
    dataset_arr = uuid_array(ds_id for ds_id, _ in pairs)
    task_arr = text_array(name for _, name in pairs)
    rows = (
        await session.execute(
            sa.select(
                CanonicalDatasetTask.dataset_id,
                CanonicalDatasetTask.source_task_id,
                CanonicalDatasetTask.harbor_name,
                CanonicalDatasetTask.task_id,
                CanonicalDatasetTask.task_digest,
            )
            .join(
                Task,
                sa.and_(
                    Task.task_id == CanonicalDatasetTask.task_id,
                    Task.digest == CanonicalDatasetTask.task_digest,
                ),
            )
            .where(
                sa.or_(
                    in_arrays(
                        (
                            CanonicalDatasetTask.dataset_id,
                            CanonicalDatasetTask.source_task_id,
                        ),
                        dataset_arr,
                        task_arr,
                    ),
                    in_arrays(
                        (
                            CanonicalDatasetTask.dataset_id,
                            CanonicalDatasetTask.harbor_name,
                        ),
                        dataset_arr,
                        task_arr,
                    ),
                )
            )
        )
    ).all()
    matches: defaultdict[tuple[UUID, str], list[tuple[UUID, str]]] = defaultdict(list)
    for dataset_id, source_task_id, harbor_name, task_id, task_digest in rows:
        identity = (task_id, task_digest)
        for label in (source_task_id, harbor_name):
            bucket = matches[(dataset_id, label)]
            if identity not in bucket:
                bucket.append(identity)
    return dict(matches)


def _row_matches(existing: Any, values: dict[str, Any], cols: tuple[str, ...]) -> bool:
    """Compare stored snapshot columns against incoming upsert values."""
    return all(getattr(existing, col) == values[col] for col in cols)


async def import_public_scores(
    session: AsyncSession, path: Path, *, apply: bool = False
) -> PublicScoreImportReport:
    """Validate, resolve canonically, and idempotently upsert public score JSONL."""
    report = PublicScoreImportReport(mode="apply" if apply else "dry_run")
    seen_input_keys: set[tuple[str, ...]] = set()
    seen_task_pks: set[tuple[Any, ...]] = set()
    seen_bench_pks: set[tuple[Any, ...]] = set()

    wrote_any = False
    try:
        for records, invalid in _read_chunks(path):
            for line_no, reason in invalid:
                report.add_diagnostic(line_no, "invalid", reason)

            deduped: list[ParsedPublicScoreRecord] = []
            for record in records:
                report.counts[f"{record.kind}_records"] += 1
                if record.input_key in seen_input_keys:
                    report.add_diagnostic(
                        record.line,
                        "invalid",
                        f"duplicate {record.kind} score record in input",
                        benchmark=record.benchmark,
                        task_name=record.task_name,
                        split_name=record.split_name,
                    )
                    continue
                seen_input_keys.add(record.input_key)
                deduped.append(record)

            pub_map = await _resolve_publications(
                session, {record.benchmark for record in deduped}
            )
            task_pairs: list[tuple[UUID, str]] = []
            for record in deduped:
                dataset_id, err = pub_map.get(
                    record.benchmark, (None, "unknown_benchmark")
                )
                if err is None and dataset_id is not None and record.kind == "task":
                    assert record.task_name is not None
                    task_pairs.append((dataset_id, record.task_name))
            task_map = await _resolve_tasks(session, task_pairs)

            task_rows: list[dict[str, Any]] = []
            bench_rows: list[dict[str, Any]] = []
            for record in deduped:
                dataset_id, err = pub_map.get(
                    record.benchmark, (None, "unknown_benchmark")
                )
                if err is not None or dataset_id is None:
                    status = err or "unknown_benchmark"
                    report.add_diagnostic(
                        record.line,
                        status,
                        f"benchmark {record.benchmark!r} ({status})",
                        benchmark=record.benchmark,
                        task_name=record.task_name,
                        split_name=record.split_name,
                    )
                    continue
                if record.kind == "task":
                    assert record.task_name is not None
                    candidates = task_map.get((dataset_id, record.task_name), [])
                    if not candidates:
                        report.add_diagnostic(
                            record.line,
                            "unknown_task",
                            f"task {record.task_name!r} not in {record.benchmark!r}",
                            benchmark=record.benchmark,
                            task_name=record.task_name,
                        )
                        continue
                    if len(candidates) > 1:
                        report.add_diagnostic(
                            record.line,
                            "ambiguous_task",
                            f"task {record.task_name!r} matches "
                            f"{len(candidates)} versions",
                            benchmark=record.benchmark,
                            task_name=record.task_name,
                        )
                        continue
                    task_id, digest = candidates[0]
                    pk = (
                        task_id,
                        record.benchmark,
                        record.source_adapter,
                        record.source_url,
                        record.source_revision,
                    )
                    if pk in seen_task_pks:
                        report.add_diagnostic(
                            record.line,
                            "invalid",
                            "duplicate resolved task score key in input",
                            benchmark=record.benchmark,
                            task_name=record.task_name,
                        )
                        continue
                    seen_task_pks.add(pk)
                    task_rows.append(
                        {
                            "task_id": task_id,
                            "digest": digest,
                            "benchmark": record.benchmark,
                            "task_name": record.task_name,
                            "source_adapter": record.source_adapter,
                            "source_url": record.source_url,
                            "source_revision": record.source_revision,
                            **record.snapshot_values(),
                        }
                    )
                else:
                    assert record.split_name is not None
                    pk = (
                        dataset_id,
                        record.split_name,
                        record.source_adapter,
                        record.source_url,
                        record.source_revision,
                    )
                    if pk in seen_bench_pks:
                        report.add_diagnostic(
                            record.line,
                            "invalid",
                            "duplicate resolved benchmark score key in input",
                            benchmark=record.benchmark,
                            split_name=record.split_name,
                        )
                        continue
                    seen_bench_pks.add(pk)
                    bench_rows.append(
                        {
                            "dataset_id": dataset_id,
                            "split_name": record.split_name,
                            "source_adapter": record.source_adapter,
                            "source_url": record.source_url,
                            "source_revision": record.source_revision,
                            **record.snapshot_values(),
                        }
                    )

            task_to_write = await _filter_changed_rows(
                session, TaskPublicScoreSnapshot, task_rows, _TASK_PK, _TASK_UPDATE_COLS
            )
            bench_to_write = await _filter_changed_rows(
                session,
                BenchmarkPublicScoreSnapshot,
                bench_rows,
                _BENCHMARK_PK,
                _BENCHMARK_UPDATE_COLS,
            )
            total_chunk_matched = len(task_rows) + len(bench_rows)
            changed_count = len(task_to_write) + len(bench_to_write)
            report.counts["upserted"] += changed_count
            report.counts["unchanged"] += total_chunk_matched - changed_count

            if apply and changed_count:
                if task_to_write:
                    await session.execute(build_task_snapshot_upsert(task_to_write))
                if bench_to_write:
                    await session.execute(
                        build_benchmark_snapshot_upsert(bench_to_write)
                    )
                wrote_any = True
    except BaseException:
        await session.rollback()
        raise
    if apply and wrote_any:
        await session.commit()
    else:
        await session.rollback()

    report.diagnostics.sort(key=lambda item: item.line)
    return report


async def _filter_changed_rows(
    session: AsyncSession,
    model: type[TaskPublicScoreSnapshot] | type[BenchmarkPublicScoreSnapshot],
    rows: list[dict[str, Any]],
    pk_cols: tuple[str, ...],
    update_cols: tuple[str, ...],
) -> list[dict[str, Any]]:
    """Return only rows absent from the table or differing on a data column."""
    if not rows:
        return []
    pk_columns = tuple(getattr(model, col) for col in pk_cols)
    id_col = pk_cols[0]
    arrays: list[sa.BindParameter[Any]] = [uuid_array(row[id_col] for row in rows)]
    arrays.extend(text_array(row[col] for row in rows) for col in pk_cols[1:])
    existing = {
        tuple(getattr(row, col) for col in pk_cols): row
        for row in await session.scalars(
            sa.select(model).where(in_arrays(pk_columns, *arrays))
        )
    }
    changed: list[dict[str, Any]] = []
    for row in rows:
        key = tuple(row[col] for col in pk_cols)
        current = existing.get(key)
        if current is None or not _row_matches(current, row, update_cols):
            changed.append(row)
    return changed
