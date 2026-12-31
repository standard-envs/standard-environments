"""Normalize local public leaderboard files into per-task score snapshots."""

from __future__ import annotations

import csv
import json
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from math import isfinite
from pathlib import Path, PurePosixPath
from statistics import mean
from types import MappingProxyType
from urllib.parse import urlsplit

from harbor.models.trial.result import ExceptionInfo


class ScoreUnit(StrEnum):
    """Describe the meaning of a score after normalization."""

    PASS_RATE = "pass_rate"
    BINARY_PASS = "binary_pass"
    NORMALIZED_0_1 = "normalized_0_1"
    RAW_BOUNDED = "raw_bounded"


class RuntimeUnit(StrEnum):
    """Identify the unit in which the source measures runtime."""

    NANOSECONDS = "nanoseconds"
    MILLISECONDS = "milliseconds"
    SECONDS = "seconds"
    MINUTES = "minutes"
    HOURS = "hours"


_SECONDS_PER_UNIT = {
    RuntimeUnit.NANOSECONDS: 1e-9,
    RuntimeUnit.MILLISECONDS: 0.001,
    RuntimeUnit.SECONDS: 1.0,
    RuntimeUnit.MINUTES: 60.0,
    RuntimeUnit.HOURS: 3600.0,
}
_NON_ALNUM_RE = re.compile(r"[^A-Za-z0-9]+")


def _label(value: object, field_name: str) -> str:
    """Require a nonempty identifier and preserve its published spelling."""
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(f"{field_name} must be a nonempty string")
    return value


def _number(value: object, field_name: str) -> float:
    """Parse numeric cells and reject NaN and infinity as malformed input."""
    if not isinstance(value, (int, float, Decimal, str)) or isinstance(value, bool):
        raise ValueError(f"{field_name} must be numeric")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{field_name} must be numeric") from exc
    if not isfinite(number):
        raise ValueError(f"{field_name} must be finite")
    return number


def _missing(value: object) -> bool:
    """Recognize missing values from structured and delimited files."""
    return value is None or isinstance(value, str) and not value.strip()


def _median(values: Iterable[float]) -> float:
    """Reduce a nonempty sample without overflowing two large central values."""
    ordered = sorted(values)
    middle = len(ordered) // 2
    return mean(ordered[(len(ordered) - 1) // 2 : middle + 1])


@dataclass(frozen=True)
class ScoreScale:
    """State the inclusive score bounds supplied by the source."""

    minimum: float = 0.0
    maximum: float = 1.0

    def __post_init__(self) -> None:
        """Check that the bounds form a finite positive span."""
        minimum = _number(self.minimum, "score minimum")
        maximum = _number(self.maximum, "score maximum")
        if not isfinite(maximum - minimum) or maximum <= minimum:
            raise ValueError("score bounds must form a finite positive span")
        object.__setattr__(self, "minimum", minimum)
        object.__setattr__(self, "maximum", maximum)

    def normalize(self, value: object, unit: ScoreUnit) -> float:
        """Scale one observation and enforce binary outcomes when requested."""
        if unit in (ScoreUnit.BINARY_PASS, ScoreUnit.PASS_RATE) and (
            self.minimum,
            self.maximum,
        ) == (0.0, 1.0):
            if isinstance(value, str):
                value = {"true": True, "false": False}.get(value.strip().lower(), value)
            if isinstance(value, bool):
                return float(value)
        number = _number(value, "score")
        if not self.minimum <= number <= self.maximum:
            raise ValueError(
                f"score {number} is outside [{self.minimum}, {self.maximum}]"
            )
        normalized = (number - self.minimum) / (self.maximum - self.minimum)
        return _validate_score(normalized, unit)


def _validate_score(value: float, unit: ScoreUnit) -> float:
    """Enforce the bounds and meaning of a normalized score."""
    score = _number(value, "normalized score")
    if not 0.0 <= score <= 1.0:
        raise ValueError("normalized score must be between 0 and 1")
    if unit == ScoreUnit.BINARY_PASS and score not in (0.0, 1.0):
        raise ValueError("binary_pass requires a score of 0 or 1")
    return score


@dataclass(frozen=True)
class PublicScoreSource:
    """Identify the exact upstream artifact and score semantics."""

    benchmark: str
    source_url: str
    source_revision: str
    score_unit: ScoreUnit

    def __post_init__(self) -> None:
        """Require an HTTP(S) source URL without credentials and a revision."""
        _label(self.benchmark, "benchmark")
        _label(self.source_revision, "source_revision")
        _label(self.source_url, "source_url")
        url = urlsplit(self.source_url)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username is not None
            or any(character.isspace() for character in self.source_url)
        ):
            raise ValueError(
                "source_url must be an absolute HTTP(S) URL without credentials"
            )
        object.__setattr__(self, "score_unit", ScoreUnit(self.score_unit))


@dataclass(frozen=True)
class TaskPublicScoreSnapshotRecord:
    """Hold normalized model scores and measured duration for one published task."""

    benchmark: str
    task_name: str
    source_adapter: str
    source_url: str
    source_revision: str
    score_unit: ScoreUnit
    per_model_scores: Mapping[str, float] = field(hash=False)
    typical_runtime_sec: float | None = None
    runtime_field_name: str | None = None
    runtime_unit: RuntimeUnit | None = None
    model_count: int = field(init=False)
    strongest_model: str = field(init=False)
    strongest_score: float = field(init=False)
    weakest_model: str = field(init=False)
    weakest_score: float = field(init=False)
    mean_score: float = field(init=False)
    median_score: float = field(init=False)

    def __post_init__(self) -> None:
        """Validate provenance and compute ordered statistics from model scores."""
        source = PublicScoreSource(
            self.benchmark, self.source_url, self.source_revision, self.score_unit
        )
        _label(self.task_name, "task_name")
        _label(self.source_adapter, "source_adapter")
        object.__setattr__(self, "score_unit", source.score_unit)
        scores = {
            _label(model, "model"): _validate_score(value, source.score_unit)
            for model, value in self.per_model_scores.items()
        }
        if not scores:
            raise ValueError("per_model_scores must contain at least one model")
        scores = dict(sorted(scores.items()))
        strongest = max(scores, key=scores.__getitem__)
        weakest = min(scores, key=scores.__getitem__)
        object.__setattr__(self, "per_model_scores", MappingProxyType(scores))
        object.__setattr__(self, "model_count", len(scores))
        object.__setattr__(self, "strongest_model", strongest)
        object.__setattr__(self, "strongest_score", scores[strongest])
        object.__setattr__(self, "weakest_model", weakest)
        object.__setattr__(self, "weakest_score", scores[weakest])
        object.__setattr__(self, "mean_score", mean(scores.values()))
        object.__setattr__(self, "median_score", _median(scores.values()))
        if self.typical_runtime_sec is None:
            if self.runtime_field_name is not None or self.runtime_unit is not None:
                raise ValueError("runtime provenance requires a measured runtime")
        else:
            runtime = _number(self.typical_runtime_sec, "typical_runtime_sec")
            if runtime <= 0 or self.runtime_unit is None:
                raise ValueError(
                    "measured runtime requires positive seconds and a source unit"
                )
            _label(self.runtime_field_name, "runtime_field_name")
            object.__setattr__(self, "typical_runtime_sec", runtime)
            object.__setattr__(self, "runtime_unit", RuntimeUnit(self.runtime_unit))


@dataclass(frozen=True)
class BenchmarkPublicScoreSummary:
    """Count task and model coverage, measured runtimes, and skipped inputs."""

    task_count: int
    model_count: int
    single_model_task_count: int
    multi_model_task_count: int
    runtime_task_count: int
    excluded_rows: int
    unscored_rows: int


@dataclass(frozen=True)
class PublicScoreResult:
    """Return the sorted snapshots and coverage for one benchmark artifact."""

    records: tuple[TaskPublicScoreSnapshotRecord, ...]
    summary: BenchmarkPublicScoreSummary


@dataclass(frozen=True)
class PublicScoreFieldMap:
    """Map one upstream row schema to task, model, score and optional timing.

    A string task id takes a prefix, then `task_id_slug` or else the map and
    slugify, then lowercase. `skip_missing_task_id` drops a blank id first.
    """

    task_id_col: str
    model_col: str
    score_col: str
    score_scale: ScoreScale = ScoreScale()
    runtime_col: str | None = None
    runtime_unit: RuntimeUnit | None = None
    records_key: str | None = None
    eligibility_col: str | None = None
    eligible_values: frozenset[str] = frozenset()
    extra_eligibility: tuple[tuple[str, frozenset[str | bool]], ...] = ()
    task_id_prefix: str | None = None
    task_id_map: Mapping[str, str] | None = None
    task_id_from_col: str | None = None
    task_id_from_sep: str | None = None
    task_id_slugify: bool = False
    task_id_slug: Callable[[str], str | None] | None = None
    task_id_lowercase: bool = False
    skip_missing_task_id: bool = False
    file_glob: str | tuple[str, ...] | None = None

    @property
    def file_globs(self) -> tuple[str, ...]:
        """Return directory patterns in a common form for validation and matching."""
        if self.file_glob is None:
            return ()
        return (
            self.file_glob if isinstance(self.file_glob, tuple) else (self.file_glob,)
        )

    def __post_init__(self) -> None:
        """Pair the optional runtime and eligibility settings."""
        if (self.runtime_col is None) != (self.runtime_unit is None):
            raise ValueError("runtime_col and runtime_unit must be set together")
        if (self.eligibility_col is None) != (not self.eligible_values):
            raise ValueError("eligibility_col and eligible_values must be set together")
        for col, allowed in self.extra_eligibility:
            _label(col, "extra_eligibility column")
            if not allowed or any(type(v) not in (str, bool) for v in allowed):
                raise ValueError(
                    "extra_eligibility values must be non-empty strings or booleans"
                )
        for value in (self.task_id_col, self.model_col, self.score_col):
            _label(value, "required column")
        for optional_col in (self.runtime_col, self.records_key, self.eligibility_col):
            if optional_col is not None:
                _label(optional_col, "optional column")
        if self.task_id_prefix is not None:
            _label(self.task_id_prefix, "task_id_prefix")
        self._validate_task_id_map()
        if self.file_glob == ():
            raise ValueError("file_glob requires at least one pattern")
        for pattern in self.file_globs:
            _label(pattern, "file_glob")
            posix = PurePosixPath(pattern)
            if (
                posix.is_absolute()
                or Path(pattern).is_absolute()
                or bool(Path(pattern).anchor)
                or ".." in posix.parts
                or "\\" in pattern
            ):
                raise ValueError(
                    "file_glob must be a relative POSIX pattern without '..'"
                )
        if self.runtime_unit is not None:
            object.__setattr__(self, "runtime_unit", RuntimeUnit(self.runtime_unit))

    def _validate_task_id_map(self) -> None:
        """Require unambiguous task id keys and a paired source column."""
        if (self.task_id_from_col is None) != (self.task_id_from_sep is None):
            raise ValueError(
                "task_id_from_col and task_id_from_sep must be set together"
            )
        if self.task_id_slug is not None and (
            self.task_id_map is not None or self.task_id_slugify
        ):
            raise ValueError("task_id_slug replaces task_id_map and task_id_slugify")
        if self.task_id_from_col is not None:
            _label(self.task_id_from_col, "task_id_from_col")
            _label(self.task_id_from_sep, "task_id_from_sep")
            if not self.task_id_map and self.task_id_slug is None:
                raise ValueError(
                    "task_id_from_col requires task_id_map or task_id_slug"
                )
        if self.task_id_map is None:
            return
        seen: dict[str, str] = {}
        for key, value in self.task_id_map.items():
            label = _label(key, "task_id_map key")
            mapped = _label(value, "task_id_map value")
            if mapped in seen.values():
                raise ValueError(f"task_id_map values must be unique: {mapped}")
            seen[label] = mapped
        object.__setattr__(self, "task_id_map", dict(seen))


@dataclass(frozen=True)
class HarborScoreOptions:
    """Select a verifier reward and identify rows of a summary-only Harbor job."""

    reward_name: str = "reward"
    model_by_evaluation: Mapping[str, str] = field(default_factory=dict)
    task_by_trial: Mapping[str, str] = field(default_factory=dict)
    nested_jobs: bool = False


type _Row = Mapping[str, object]


@dataclass(frozen=True)
class _ScoreRow:
    """Carry raw cells from either adapter into the shared normalizer."""

    task: object
    model: object
    score: object
    runtime: object = None


def _value(row: _Row, column: str) -> object:
    """Read a literal column or a dotted JSON field path."""
    if column in row:
        return row[column]
    value: object = row
    for key in column.split("."):
        if not isinstance(value, Mapping):
            return None
        value = value.get(key)
    return value


def _object(value: object, name: str) -> _Row:
    """Require a structured row or object."""
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} must be an object")
    return value


def _array(value: object, name: str) -> list[object]:
    """Require an array at the selected field."""
    if not isinstance(value, list):
        raise ValueError(f"{name} must be an array")
    return value


def _parquet_rows(path: Path) -> Iterator[_Row]:
    """Read Parquet by descriptor so input paths cannot expand as globs."""
    import duckdb

    with path.open("rb") as file, duckdb.connect(":memory:") as connection:
        relation = connection.read_parquet(f"/dev/fd/{file.fileno()}")
        while (values := relation.fetchone()) is not None:
            yield dict(zip(relation.columns, values, strict=True))


def _structured_rows(path: Path, records_key: str | None) -> Iterator[_Row]:
    """Read records from a JSON row, array, keyed array, or JSONL file."""
    with path.open(encoding="utf-8-sig") as file:
        if path.suffix.lower() == ".jsonl":
            for line in file:
                if line.strip():
                    yield _object(json.loads(line), "JSONL row")
            return
        payload = json.load(file)
    if records_key is not None:
        payload = _array(
            _value(_object(payload, "JSON document"), records_key), records_key
        )
    if isinstance(payload, list):
        for row in payload:
            yield _object(row, "JSON row")
    else:
        yield _object(payload, "JSON row")


def _file_rows(path: Path, records_key: str | None) -> Iterator[_Row]:
    """Select the local file decoder by extension."""
    suffix = path.suffix.lower()
    if records_key is not None and suffix != ".json":
        raise ValueError("records_key requires a JSON file")
    if suffix in (".json", ".jsonl"):
        yield from _structured_rows(path, records_key)
    elif suffix in (".csv", ".tsv"):
        with path.open(encoding="utf-8-sig", newline="") as file:
            try:
                yield from csv.DictReader(
                    file, delimiter="\t" if suffix == ".tsv" else ","
                )
            except csv.Error as exc:
                raise ValueError(f"invalid delimited leaderboard file: {exc}") from exc
    elif suffix == ".parquet":
        yield from _parquet_rows(path)
    else:
        raise ValueError(f"unsupported leaderboard input format: {suffix!r}")


def _resolve_mapped_paths(path: Path, mapping: PublicScoreFieldMap) -> list[Path]:
    """Resolve a local file or matching regular files inside a directory."""
    if not path.is_dir():
        return [path]
    if mapping.file_glob is None:
        raise ValueError("directory input requires file_glob")
    root = path.resolve()
    files: list[Path] = []
    for candidate in sorted(
        {item for pattern in mapping.file_globs for item in path.glob(pattern)},
        key=lambda item: item.relative_to(path).as_posix(),
    ):
        if not candidate.resolve().is_relative_to(root):
            raise ValueError(f"input file escapes directory: {candidate.name}")
        if candidate.is_file():
            files.append(candidate)
    if not files:
        raise ValueError(f"no input files match {mapping.file_glob!r}")
    return files


def _transform_task_id(row: _Row, mapping: PublicScoreFieldMap) -> object:
    """Apply prefix, the slug or map, slugify and case to one string task id."""
    task_id = _value(row, mapping.task_id_col)
    if not (isinstance(task_id, str) and task_id.strip() and "\0" not in task_id):
        return task_id
    if mapping.task_id_prefix is not None:
        task_id = f"{mapping.task_id_prefix}{task_id}"
    key = task_id
    if mapping.task_id_from_col is not None:
        extra = _value(row, mapping.task_id_from_col)
        if type(extra) is int or (
            isinstance(extra, str) and extra.strip() and "\0" not in extra
        ):
            key = f"{task_id}{mapping.task_id_from_sep}{extra}"
    if mapping.task_id_slug is not None:
        slugged = mapping.task_id_slug(key)
        if slugged is None:
            return _UNMAPPED
        task_id = slugged
    else:
        if mapping.task_id_map is not None and key in mapping.task_id_map:
            task_id = mapping.task_id_map[key]
        if mapping.task_id_slugify:
            task_id = _NON_ALNUM_RE.sub("-", task_id).strip("-")
    if mapping.task_id_lowercase:
        task_id = task_id.lower()
    return task_id


def _matches_eligibility(value: object, allowed: frozenset[str | bool]) -> bool:
    """Match a string or boolean cell without treating ints as booleans."""
    return any(type(item) is type(value) and item == value for item in allowed)


def _mapped_runtime(row: _Row, column: str) -> object:
    """Read a duration or sum the selected field of each array element."""
    parent, marker, field_name = column.partition("[].")
    if not marker or column in row:
        return _value(row, column)
    items = _value(row, parent)
    if _missing(items):
        return None
    total = 0.0
    for item in _array(items, parent):
        duration = _number(_value(_object(item, parent), field_name), "runtime")
        if duration < 0:
            raise ValueError("runtime must be nonnegative")
        total += duration
    return total


def _mapped_rows(
    path: Path, mapping: PublicScoreFieldMap
) -> Iterator[_ScoreRow | None]:
    """Extract fields from a mapped source and mark ineligible observations."""
    for file_path in _resolve_mapped_paths(path, mapping):
        for row in _file_rows(file_path, mapping.records_key):
            if mapping.skip_missing_task_id and _missing(
                _value(row, mapping.task_id_col)
            ):
                yield None
                continue
            if mapping.eligibility_col is not None:
                eligibility = _value(row, mapping.eligibility_col)
                if (
                    not isinstance(eligibility, str)
                    or eligibility not in mapping.eligible_values
                ):
                    yield None
                    continue
            if any(
                not _matches_eligibility(_value(row, col), allowed)
                for col, allowed in mapping.extra_eligibility
            ):
                yield None
                continue
            task_id = _transform_task_id(row, mapping)
            if task_id is _UNMAPPED:
                yield None
                continue
            score = _value(row, mapping.score_col)
            yield _ScoreRow(
                task_id,
                _value(row, mapping.model_col),
                score,
                _mapped_runtime(row, mapping.runtime_col)
                if mapping.runtime_col is not None and not _missing(score)
                else None,
            )


_HARBOR_TIMING_FIELD = "agent_execution"
_UNMAPPED = object()


def _harbor_runtime(row: _Row) -> float | None:
    """Compute elapsed agent time from a pair of recorded timestamps."""
    started = _value(row, f"{_HARBOR_TIMING_FIELD}.started_at")
    finished = _value(row, f"{_HARBOR_TIMING_FIELD}.finished_at")
    if _missing(started) or _missing(finished):
        return None
    try:
        return (
            datetime.fromisoformat(_label(finished, "finished_at"))
            - datetime.fromisoformat(_label(started, "started_at"))
        ).total_seconds()
    except (TypeError, ValueError) as exc:
        raise ValueError("agent_execution requires compatible ISO timestamps") from exc


def _harbor_trial(
    row: _Row, reward_name: str, options: HarborScoreOptions
) -> _ScoreRow | None:
    """Extract the recorded model, verifier reward and measured agent duration."""
    if row.get("reward_valid") is False:
        return None
    raw_verifier = row.get("verifier_result")
    score = None
    if raw_verifier is not None:
        verifier = _object(raw_verifier, "verifier_result")
        if verifier.get("reward_valid") is False:
            return None
        values = verifier.get("rewards")
        if values is not None:
            score = _object(values, "verifier_result.rewards").get(reward_name)
    if not _missing(score) and "reward_valid" not in row:
        steps = row.get("step_results") or []
        exceptions = [row.get("exception_info")]
        exceptions.extend(
            _object(step, "step result").get("exception_info")
            for step in _array(steps, "step_results")
        )
        if any(
            not ExceptionInfo.model_validate(error).policy.has_valid_reward
            for error in exceptions
            if error is not None
        ):
            return None
    model = _value(row, "config.agent.model_name")
    if _missing(model):
        model = _value(row, "agent_info.model_info.name")
        provider = _value(row, "agent_info.model_info.provider")
        if isinstance(model, str) and isinstance(provider, str) and provider:
            model = f"{provider}/{model}"
    task = row.get("task_name")
    if isinstance(task, str):
        task = options.task_by_trial.get(task, task)
    return _ScoreRow(
        task,
        model,
        score,
        _harbor_runtime(row) if not _missing(score) else None,
    )


def _harbor_summary(summary: _Row, options: HarborScoreOptions) -> Iterator[_ScoreRow]:
    """Resolve legacy reward buckets using exact evaluation and trial mappings."""
    for evaluation, raw_stats in _object(
        _value(summary, "stats.evals"), "stats.evals"
    ).items():
        stats = _object(raw_stats, "evaluation statistics")
        reward_stats = _object(stats.get("reward_stats", {}), "reward_stats")
        if options.reward_name not in reward_stats:
            continue
        model = _label(
            options.model_by_evaluation.get(evaluation), f"model for {evaluation}"
        )
        seen: set[str] = set()
        for score, aliases in _object(
            reward_stats[options.reward_name], "reward buckets"
        ).items():
            for raw_alias in _array(aliases, "trial aliases"):
                alias = _label(raw_alias, "trial alias")
                if alias in seen:
                    raise ValueError(f"duplicate trial alias in {evaluation}: {alias}")
                seen.add(alias)
                task = _label(
                    options.task_by_trial.get(alias), f"task for trial {alias}"
                )
                yield _ScoreRow(task, model, score)


def _harbor_rows(
    path: Path, harbor: HarborScoreOptions | None
) -> Iterator[_ScoreRow | None]:
    """Read native Harbor trials and jobs."""
    options = harbor or HarborScoreOptions()
    reward_name = _label(options.reward_name, "reward_name")
    if path.is_dir():
        pattern = "*/*/result.json" if options.nested_jobs else "*/result.json"
        trials = sorted(path.glob(pattern))
        for file in trials or [path / "result.json"]:
            yield from _harbor_rows(file, options)
        return
    for row in _file_rows(path, None):
        trials_data = row.get("trial_results")
        if trials_data is not None and trials_data != []:
            for trial in _array(trials_data, "trial_results"):
                yield _harbor_trial(
                    _object(trial, "trial result"), reward_name, options
                )
        elif "stats" in row:
            yield from _harbor_summary(row, options)
        elif "task_name" in row:
            yield _harbor_trial(row, reward_name, options)
        else:
            raise ValueError("expected a structured Harbor job or trial result")


@dataclass
class _TaskObservations:
    """Accumulate scored observations for one task."""

    scores: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    runtimes: list[float] = field(default_factory=list)


def runtime_seconds(value: object, unit: RuntimeUnit) -> float | None:
    """Convert a measured duration and treat a source zero as unmeasured."""
    if _missing(value):
        return None
    raw = _number(value, "runtime")
    # Zero is an unmeasured sentinel. Negative observations indicate malformed timing.
    if raw == 0.0:
        return None
    seconds = raw * _SECONDS_PER_UNIT[unit]
    if not isfinite(seconds) or seconds <= 0:
        raise ValueError("runtime must convert to positive, finite seconds")
    return seconds


def _aggregate(
    rows: Iterable[_ScoreRow | None],
    source: PublicScoreSource,
    adapter_name: str,
    score_scale: ScoreScale,
    runtime_field_name: str | None,
    runtime_unit: RuntimeUnit | None,
) -> PublicScoreResult:
    """Group comparable scores by task and model and measure observed coverage."""
    tasks: defaultdict[str, _TaskObservations] = defaultdict(_TaskObservations)
    models: set[str] = set()
    excluded = unscored = 0
    for row in rows:
        if row is None:
            excluded += 1
            continue
        if _missing(row.score):
            unscored += 1
            continue
        task_name = _label(row.task, "task_name")
        model = _label(row.model, "model")
        task = tasks[task_name]
        task.scores[model].append(score_scale.normalize(row.score, source.score_unit))
        models.add(model)
        if (
            runtime_unit is not None
            and (runtime := runtime_seconds(row.runtime, runtime_unit)) is not None
        ):
            task.runtimes.append(runtime)
    records = tuple(
        TaskPublicScoreSnapshotRecord(
            benchmark=source.benchmark,
            task_name=task_name,
            source_adapter=adapter_name,
            source_url=source.source_url,
            source_revision=source.source_revision,
            score_unit=source.score_unit,
            per_model_scores={
                model: mean(scores) for model, scores in task.scores.items()
            },
            typical_runtime_sec=_median(task.runtimes) if task.runtimes else None,
            runtime_field_name=runtime_field_name if task.runtimes else None,
            runtime_unit=runtime_unit if task.runtimes else None,
        )
        for task_name, task in sorted(tasks.items())
    )
    singles = sum(record.model_count == 1 for record in records)
    return PublicScoreResult(
        records,
        BenchmarkPublicScoreSummary(
            task_count=len(records),
            model_count=len(models),
            single_model_task_count=singles,
            multi_model_task_count=len(records) - singles,
            runtime_task_count=sum(
                record.typical_runtime_sec is not None for record in records
            ),
            excluded_rows=excluded,
            unscored_rows=unscored,
        ),
    )


@dataclass(frozen=True)
class PublicScoreAdapter:
    """Pair an upstream structural decoder with its native timing fields."""

    name: str
    _read_native: (
        Callable[[Path, HarborScoreOptions | None], Iterator[_ScoreRow | None]] | None
    ) = None
    _runtime_field_name: str | None = None
    _runtime_unit: RuntimeUnit | None = None

    def validate_options(
        self, mapping: PublicScoreFieldMap | None, harbor: HarborScoreOptions | None
    ) -> None:
        """Check that the source supplies options accepted by this decoder."""
        if self._read_native is None and mapping is None:
            raise ValueError("a field mapping is required for tabular scores")
        if harbor is not None and (self._read_native is None or mapping is not None):
            raise ValueError("Harbor options require structured Harbor results")

    def __call__(
        self,
        path: Path,
        source: PublicScoreSource,
        *,
        mapping: PublicScoreFieldMap | None = None,
        harbor: HarborScoreOptions | None = None,
    ) -> PublicScoreResult:
        """Read a local artifact and return a deterministic normalized snapshot."""
        self.validate_options(mapping, harbor)
        if mapping is not None:
            rows = _mapped_rows(path, mapping)
        else:
            assert self._read_native is not None
            rows = self._read_native(path, harbor)
        return _aggregate(
            rows,
            source,
            self.name,
            mapping.score_scale if mapping is not None else ScoreScale(),
            mapping.runtime_col if mapping is not None else self._runtime_field_name,
            mapping.runtime_unit if mapping is not None else self._runtime_unit,
        )


PUBLIC_SCORE_ADAPTERS: Mapping[str, PublicScoreAdapter] = MappingProxyType(
    {
        adapter.name: adapter
        for adapter in (
            PublicScoreAdapter(
                "harbor_parity", _harbor_rows, _HARBOR_TIMING_FIELD, RuntimeUnit.SECONDS
            ),
            PublicScoreAdapter("hf_github_per_task"),
        )
    }
)


def resolve_public_score_adapter(name: str) -> PublicScoreAdapter:
    """Resolve a registered adapter ID or fail with the supplied ID."""
    try:
        return PUBLIC_SCORE_ADAPTERS[name]
    except KeyError as exc:
        raise ValueError(f"unknown public score adapter: {name!r}") from exc
