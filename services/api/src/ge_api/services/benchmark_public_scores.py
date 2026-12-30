"""Extract and register benchmark-level public leaderboard snapshots."""

from __future__ import annotations

import csv
import json
import re
from collections import defaultdict
from collections.abc import Hashable, Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass, field, fields
from decimal import Decimal
from math import isfinite
from pathlib import Path, PurePosixPath
from statistics import mean
from types import MappingProxyType
from urllib.parse import urlsplit

import yaml

from ge_api.services.public_score_adapters import (
    PublicScoreSource,
    RuntimeUnit,
    ScoreScale,
    ScoreUnit,
    runtime_seconds,
)

BENCHMARK_PUBLIC_SCORE_ADAPTER_ID = "hf_github_benchmark"
_SCHEMA_VERSION = 1
_INVALID_TEXT_RE = re.compile(r"[\x00\ud800-\udfff]")

type _Row = Mapping[str, object]


def _label(value: object, field_name: str) -> str:
    """Require a nonempty JSONB-safe string without NUL or surrogate chars."""
    if (
        not isinstance(value, str)
        or not value.strip()
        or _INVALID_TEXT_RE.search(value) is not None
    ):
        raise ValueError(f"{field_name} must be a nonempty string")
    return value


def _model_label(value: object) -> str:
    """Require a nonempty model string and trim surrounding whitespace."""
    return _label(value, "model").strip()


def _split_label(value: object) -> str:
    """Allow an empty total split or a nonempty JSONB-safe split name."""
    if (
        not isinstance(value, str)
        or _INVALID_TEXT_RE.search(value) is not None
        or (value != "" and not value.strip())
    ):
        raise ValueError("split_name must be empty or a nonempty string")
    return value


def _number(value: object, field_name: str) -> float:
    """Parse a finite numeric cell and reject booleans, NaN, and infinity."""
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
    """Recognize missing cells across structured and delimited formats."""
    return value is None or (isinstance(value, str) and not value.strip())


def _median(values: Iterable[float]) -> float:
    """Compute the exact median of a nonempty finite float sample."""
    ordered = sorted(values)
    middle = len(ordered) // 2
    return mean(ordered[(len(ordered) - 1) // 2 : middle + 1])


def _validate_score(value: float, unit: ScoreUnit) -> float:
    """Enforce normalized [0, 1] bounds and binary_pass semantics."""
    score = _number(value, "normalized score")
    if not 0.0 <= score <= 1.0:
        raise ValueError("normalized score must be between 0 and 1")
    if unit == ScoreUnit.BINARY_PASS and score not in (0.0, 1.0):
        raise ValueError("binary_pass requires a score of 0 or 1")
    return score


def _value(row: _Row, column: str) -> object:
    """Prefer literal columns, then follow dotted mapping keys and list indices."""
    if column in row:
        return row[column]
    current: object = row
    for key in column.split("."):
        if isinstance(current, Mapping):
            current = current.get(key)
        elif isinstance(current, list) and re.fullmatch(r"[0-9]+", key):
            try:
                current = current[int(key)]
            except (IndexError, ValueError):
                return None
        else:
            return None
    return current


def _object(value: object, name: str) -> _Row:
    """Require a mapping row or document object."""
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} must be an object")
    return value


def _array(value: object, name: str) -> list[object]:
    """Require a list at the selected field."""
    if not isinstance(value, list):
        raise ValueError(f"{name} must be an array")
    return value


@dataclass(frozen=True)
class BenchmarkPublicScoreFieldMap:
    """Map one benchmark leaderboard file schema to model, scores, and runtime."""

    model_col: str
    score_col: str
    split_score_cols: Mapping[str, str] = field(default_factory=dict)
    score_scale: ScoreScale = ScoreScale()
    runtime_col: str | None = None
    runtime_unit: RuntimeUnit | None = None
    records_key: str | None = None
    eligibility_col: str | None = None
    eligible_values: frozenset[str] = frozenset()
    skip_blank_models: bool = False
    model_key_is_row_key: bool = False
    file_glob: str = "*.yaml"

    def __post_init__(self) -> None:
        """Validate paired options, split columns, and directory file glob."""
        if (self.runtime_col is None) != (self.runtime_unit is None):
            raise ValueError("runtime_col and runtime_unit must be set together")
        if (self.eligibility_col is None) != (not self.eligible_values):
            raise ValueError("eligibility_col and eligible_values must be set together")
        if self.model_key_is_row_key and self.records_key is not None:
            raise ValueError("model_key_is_row_key reads the whole document")
        if self.model_key_is_row_key and self.model_col != "model":
            raise ValueError("model_key_is_row_key injects the key as model_col")
        _label(self.model_col, "model_col")
        _label(self.score_col, "score_col")
        for optional_col in (self.runtime_col, self.records_key, self.eligibility_col):
            if optional_col is not None:
                _label(optional_col, "optional column")
        if self.runtime_unit is not None:
            object.__setattr__(self, "runtime_unit", RuntimeUnit(self.runtime_unit))
        splits: dict[str, str] = {}
        for split_name, column in self.split_score_cols.items():
            clean_split = _label(split_name, "split_name").strip()
            if clean_split in splits:
                raise ValueError(f"duplicate split_name: {clean_split!r}")
            splits[clean_split] = _label(column, f"split column for {clean_split}")
        object.__setattr__(
            self, "split_score_cols", MappingProxyType(dict(sorted(splits.items())))
        )
        glob = _label(self.file_glob, "file_glob")
        posix = PurePosixPath(glob)
        if (
            not posix.parts
            or posix.is_absolute()
            or Path(glob).anchor
            or ".." in posix.parts
            or "\\" in glob
        ):
            raise ValueError("file_glob must be a relative POSIX pattern without '..'")


@dataclass(frozen=True)
class BenchmarkPublicScoreSourceSpec:
    """Declare one reviewed benchmark-level leaderboard artifact and its schema."""

    benchmark: str
    adapter_id: str
    source_url: str
    source_revision: str
    score_unit: ScoreUnit
    artifact_path_hint: str
    notes: str
    field_map: BenchmarkPublicScoreFieldMap

    def __post_init__(self) -> None:
        """Validate source provenance, adapter ID, and relative artifact hint."""
        source = self.source()
        object.__setattr__(self, "score_unit", source.score_unit)
        if self.adapter_id != BENCHMARK_PUBLIC_SCORE_ADAPTER_ID:
            raise ValueError(
                f"unknown benchmark public score adapter: {self.adapter_id!r}"
            )
        hint = PurePosixPath(self.artifact_path_hint)
        if not hint.parts or hint.is_absolute() or ".." in hint.parts:
            raise ValueError("artifact_path_hint must be a relative artifact path")

    def source(self) -> PublicScoreSource:
        """Build the provenance object shared with the JSONL importer."""
        return PublicScoreSource(
            benchmark=self.benchmark,
            source_url=self.source_url,
            source_revision=self.source_revision,
            score_unit=self.score_unit,
        )


@dataclass(frozen=True)
class BenchmarkPublicScoreSnapshotRecord:
    """Hold normalized model scores and optional runtime for a benchmark split."""

    benchmark: str
    split_name: str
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
        """Validate provenance and compute ordered summary statistics."""
        source = PublicScoreSource(
            self.benchmark, self.source_url, self.source_revision, self.score_unit
        )
        _split_label(self.split_name)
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
        strongest_score = scores[strongest]
        weakest_score = scores[weakest]
        mean_score = min(strongest_score, max(weakest_score, mean(scores.values())))
        median_score = min(
            strongest_score, max(weakest_score, _median(scores.values()))
        )
        object.__setattr__(self, "per_model_scores", MappingProxyType(scores))
        object.__setattr__(self, "model_count", len(scores))
        object.__setattr__(self, "strongest_model", strongest)
        object.__setattr__(self, "strongest_score", strongest_score)
        object.__setattr__(self, "weakest_model", weakest)
        object.__setattr__(self, "weakest_score", weakest_score)
        object.__setattr__(self, "mean_score", mean_score)
        object.__setattr__(self, "median_score", median_score)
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
class BenchmarkExtractionSummary:
    """Count emitted splits, models, runtimes, and skipped input rows."""

    split_count: int
    model_count: int
    total_model_count: int
    runtime_split_count: int
    excluded_rows: int
    unscored_rows: int


@dataclass(frozen=True)
class BenchmarkPublicScoreExport:
    """Hold versioned JSONL snapshots and coverage JSON for one benchmark."""

    jsonl: str
    report_json: str


def build_benchmark_public_score_registry(
    specs: Iterable[BenchmarkPublicScoreSourceSpec],
) -> Mapping[str, BenchmarkPublicScoreSourceSpec]:
    """Index reviewed benchmark sources by ID and enforce HTTPS commit pins."""
    entries: dict[str, BenchmarkPublicScoreSourceSpec] = {}
    for spec in specs:
        if spec.benchmark in entries:
            raise ValueError(
                f"duplicate benchmark public score source for {spec.benchmark}"
            )
        url = urlsplit(spec.source_url)
        if (
            url.scheme != "https"
            or re.fullmatch(r"[0-9a-f]{40}", spec.source_revision) is None
            or spec.source_revision not in url.path.split("/")
        ):
            raise ValueError(
                "registered benchmark public score URLs must contain their "
                "HTTPS commit pin"
            )
        entries[spec.benchmark] = spec
    return MappingProxyType(dict(sorted(entries.items())))


def _parquet_rows(path: Path) -> Iterator[_Row]:
    """Read Parquet via file descriptor so paths cannot expand as globs."""
    import duckdb

    with path.open("rb") as file, duckdb.connect(":memory:") as connection:
        relation = connection.read_parquet(f"/dev/fd/{file.fileno()}")
        columns = relation.columns
        if len(set(columns)) != len(columns):
            raise ValueError("duplicate column in Parquet leaderboard file")
        while (values := relation.fetchone()) is not None:
            yield dict(zip(columns, values, strict=True))


def _unique_object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject duplicate keys while decoding JSON objects."""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key in leaderboard object: {key!r}")
        result[key] = value
    return result


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects duplicate mapping keys."""


def _construct_unique_mapping(
    loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[object, object]:
    """Build a YAML mapping while rejecting repeated or unhashable keys."""
    loader.flatten_mapping(node)
    mapping: dict[object, object] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, Hashable):
            raise ValueError(f"unhashable key in YAML leaderboard file: {key!r}")
        if key in mapping:
            raise ValueError(f"duplicate key in YAML leaderboard file: {key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)


def _unpack_document(
    payload: object, records_key: str | None, label: str, model_key_is_row_key: bool
) -> Iterator[_Row]:
    """Yield row mappings, one per object key when model_key_is_row_key is set."""
    if records_key is not None:
        payload = _array(_value(_object(payload, label), records_key), records_key)
    if model_key_is_row_key:
        for model, row in _object(payload, label).items():
            entry = _object(row, f"{label} entry")
            # Review 2026-12-30: overwriting an entry's own "model" is intended.
            # The object key is the model identity and no registered source
            # stores a different name inside the entry.
            yield {**entry, "model": _model_label(model)}
        return
    if isinstance(payload, list):
        for row in payload:
            yield _object(row, f"{label} row")
    else:
        yield _object(payload, f"{label} row")


def _single_file_rows(
    path: Path, records_key: str | None, model_key_is_row_key: bool
) -> Iterator[_Row]:
    """Decode one local file, reading model-keyed objects when the flag is set."""
    suffix = path.suffix.lower()
    if model_key_is_row_key and suffix not in (".json", ".yaml", ".yml"):
        raise ValueError("model_key_is_row_key requires a JSON or YAML file")
    if records_key is not None and suffix not in (".json", ".yaml", ".yml"):
        raise ValueError("records_key requires a JSON or YAML file")
    if suffix == ".parquet":
        yield from _parquet_rows(path)
        return
    if suffix in (".csv", ".tsv"):
        with path.open(encoding="utf-8-sig", newline="") as file:
            try:
                reader = csv.DictReader(
                    file, delimiter="\t" if suffix == ".tsv" else ","
                )
                seen_headers: set[str] = set()
                for header in reader.fieldnames or ():
                    if header in seen_headers:
                        raise ValueError(
                            "duplicate header in delimited leaderboard file: "
                            f"{header!r}"
                        )
                    seen_headers.add(header)
                yield from reader
            except csv.Error as exc:
                raise ValueError(f"invalid delimited leaderboard file: {exc}") from exc
        return
    if suffix == ".jsonl":
        with path.open(encoding="utf-8-sig") as file:
            for line in file:
                if line.strip():
                    try:
                        parsed = json.loads(
                            line, object_pairs_hook=_unique_object_pairs
                        )
                    except json.JSONDecodeError as exc:
                        raise ValueError(
                            f"invalid JSONL leaderboard file: {exc}"
                        ) from exc
                    yield _object(parsed, "JSONL row")
        return
    if suffix == ".json":
        with path.open(encoding="utf-8-sig") as file:
            try:
                payload = json.load(file, object_pairs_hook=_unique_object_pairs)
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid JSON leaderboard file: {exc}") from exc
        yield from _unpack_document(
            payload, records_key, "JSON document", model_key_is_row_key
        )
        return
    if suffix in (".yaml", ".yml"):
        with path.open(encoding="utf-8-sig") as file:
            try:
                payload = yaml.load(file, Loader=_UniqueKeySafeLoader)
            except yaml.YAMLError as exc:
                raise ValueError(f"invalid YAML leaderboard file: {exc}") from exc
        yield from _unpack_document(
            payload, records_key, "YAML document", model_key_is_row_key
        )
        return
    raise ValueError(f"unsupported benchmark leaderboard input format: {suffix!r}")


def _input_rows(path: Path, mapping: BenchmarkPublicScoreFieldMap) -> Iterator[_Row]:
    """Read rows deterministically from one file or matching files in a directory."""
    if path.is_dir():
        root = path.resolve()
        files: list[Path] = []
        for candidate in sorted(
            path.glob(mapping.file_glob),
            key=lambda item: item.relative_to(path).as_posix(),
        ):
            if candidate.is_symlink() and not candidate.exists():
                raise ValueError(f"broken symlink in directory: {candidate.name}")
            if not candidate.resolve().is_relative_to(root):
                raise ValueError(f"input file escapes directory: {candidate.name}")
            if candidate.is_file():
                files.append(candidate)
        if not files:
            raise ValueError(f"no matching files in directory: {path}")
        for file_path in files:
            yield from _single_file_rows(
                file_path, mapping.records_key, mapping.model_key_is_row_key
            )
        return
    yield from _single_file_rows(
        path, mapping.records_key, mapping.model_key_is_row_key
    )


def _json_line(payload: object) -> str:
    """Render a canonical UTF-8 JSON line rejecting NaN and Infinity."""
    return (
        json.dumps(
            payload,
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        + "\n"
    )


def _snapshot_json(record: BenchmarkPublicScoreSnapshotRecord) -> str:
    """Encode one benchmark snapshot in `public_score_import` schema_version 1."""
    payload = {item.name: getattr(record, item.name) for item in fields(record)}
    payload["schema_version"] = _SCHEMA_VERSION
    payload["per_model_scores"] = dict(record.per_model_scores)
    return _json_line(payload)


def extract_benchmark_public_scores(
    spec: BenchmarkPublicScoreSourceSpec, artifact: Path
) -> BenchmarkPublicScoreExport:
    """Extract normalized benchmark-level JSONL snapshots and coverage report."""
    source = spec.source()
    mapping = spec.field_map
    split_scores: dict[str, dict[str, list[float]]] = defaultdict(
        lambda: defaultdict(list)
    )
    total_runtimes: list[float] = []
    all_models: set[str] = set()
    excluded = unscored = 0

    for row in _input_rows(artifact, mapping):
        if mapping.eligibility_col is not None:
            eligibility = _value(row, mapping.eligibility_col)
            if (
                not isinstance(eligibility, str)
                or eligibility not in mapping.eligible_values
            ):
                excluded += 1
                continue
        raw_model = _value(row, mapping.model_col)
        if mapping.skip_blank_models and _missing(raw_model):
            excluded += 1
            continue
        raw_score = _value(row, mapping.score_col)
        split_values = [
            (split_name, raw_split_score)
            for split_name, column in mapping.split_score_cols.items()
            if not _missing(raw_split_score := _value(row, column))
        ]
        if _missing(raw_score):
            unscored += 1
            if not split_values:
                continue
        model = _model_label(raw_model)
        all_models.add(model)
        if not _missing(raw_score):
            total_score = mapping.score_scale.normalize(raw_score, source.score_unit)
            split_scores[""][model].append(total_score)
            if mapping.runtime_col is not None and mapping.runtime_unit is not None:
                runtime = runtime_seconds(
                    _value(row, mapping.runtime_col), mapping.runtime_unit
                )
                if runtime is not None:
                    total_runtimes.append(runtime)
        for split_name, raw_split_score in split_values:
            split_scores[split_name][model].append(
                mapping.score_scale.normalize(raw_split_score, source.score_unit)
            )

    records = tuple(
        BenchmarkPublicScoreSnapshotRecord(
            benchmark=source.benchmark,
            split_name=split_name,
            source_adapter=spec.adapter_id,
            source_url=source.source_url,
            source_revision=source.source_revision,
            score_unit=source.score_unit,
            per_model_scores={
                model: mean(values) for model, values in sorted(models_map.items())
            },
            typical_runtime_sec=(
                _median(total_runtimes) if split_name == "" and total_runtimes else None
            ),
            runtime_field_name=(
                mapping.runtime_col if split_name == "" and total_runtimes else None
            ),
            runtime_unit=(
                mapping.runtime_unit if split_name == "" and total_runtimes else None
            ),
        )
        for split_name, models_map in sorted(split_scores.items())
    )
    total_record = next((r for r in records if r.split_name == ""), None)
    summary = BenchmarkExtractionSummary(
        split_count=len(records),
        model_count=len(all_models),
        total_model_count=total_record.model_count if total_record is not None else 0,
        runtime_split_count=sum(
            record.typical_runtime_sec is not None for record in records
        ),
        excluded_rows=excluded,
        unscored_rows=unscored,
    )
    snapshots = "".join(_snapshot_json(record) for record in records)
    report = _json_line(
        {
            "schema_version": _SCHEMA_VERSION,
            "source_adapter": spec.adapter_id,
            **asdict(source),
            **asdict(summary),
        }
    )
    return BenchmarkPublicScoreExport(jsonl=snapshots, report_json=report)


_GAIA_REVISION = "b8292cc23aefaee94c94fc8ebff85ed51468c459"
_GAIA_RESULTS = "2023/validation-00000-of-00001.parquet"
_ENTERPRISE_BENCH_REVISION = "caaa5e633c8c2d9dfd346a339fe7f62a949754b8"
_ENTERPRISE_BENCH_ENTRIES = "leaderboard/entries"
_AGENTVQA_REVISION = "f3f353d887b1b2c5e683dd983ff2da379e3b82a7"
_AGENTVQA_RESULTS = "docs/assets/results.csv"
_AIDER_POLYGLOT_REVISION = "5dc9490bb35f9729ef2c95d00a19ccd30c26339c"
_AIDER_POLYGLOT_RESULTS = "aider/website/_data/polyglot_leaderboard.yml"
_BIGOBENCH_REVISION = "bf7fc2c1e03bd1bb25cc85d15efc734f09e474b9"
_BIGOBENCH_RESULTS = "docs/data/model_results_for_leaderboard.json"
_MULTIVERSE_REVISION = "979f2b1f1404648eabd50f2f5b92f8a3011acf7c"
_MULTIVERSE_RESULTS = "submissions/v1.1.0"
_SCREENSPOT_PRO_REVISION = "6b9262b785f66f5ba12ad4627dc36bbdfe874374"
_SCREENSPOT_PRO_RESULTS = "results/screenspot_pro.json"
_SIMPLEQA_VERIFIED_REVISION = "bf710e1aa06910e92810b341a12552c6deb11eae"
_SIMPLEQA_VERIFIED_RESULTS = "result"
_SWEBENCH_MULTILINGUAL_REVISION = "b60530cbb6114d521646180f8365d265d0bef942"
_SWEBENCH_MULTILINGUAL_RESULTS = "data/leaderboards.json"
_SWTBENCH_REVISION = "be12d4c8e7a5315a6bd60b0cad72736e96a4af3e"
_SWTBENCH_RESULTS = "docs/runs.csv"

BENCHMARK_PUBLIC_SCORE_SOURCES = build_benchmark_public_score_registry(
    (
        BenchmarkPublicScoreSourceSpec(
            benchmark="agentvqa",
            adapter_id=BENCHMARK_PUBLIC_SCORE_ADAPTER_ID,
            source_url=(
                "https://raw.githubusercontent.com/zlab-princeton/AgentVQA/"
                f"{_AGENTVQA_REVISION}/{_AGENTVQA_RESULTS}"
            ),
            source_revision=_AGENTVQA_REVISION,
            score_unit=ScoreUnit.NORMALIZED_0_1,
            artifact_path_hint=_AGENTVQA_RESULTS,
            notes=(
                "22 models on [0, 100] Overall plus five category splits; "
                "scaled /100, no runtime column."
            ),
            field_map=BenchmarkPublicScoreFieldMap(
                model_col="Model",
                score_col="Overall",
                split_score_cols={
                    "egocentric_videos": "Egocentric Videos",
                    "games": "Games",
                    "robotics": "Robotics",
                    "spatial_planning": "Spatial Planning",
                    "web_agents": "Web Agents",
                },
                score_scale=ScoreScale(0.0, 100.0),
            ),
        ),
        BenchmarkPublicScoreSourceSpec(
            benchmark="aider-polyglot",
            adapter_id=BENCHMARK_PUBLIC_SCORE_ADAPTER_ID,
            source_url=(
                "https://raw.githubusercontent.com/Aider-AI/aider/"
                f"{_AIDER_POLYGLOT_REVISION}/{_AIDER_POLYGLOT_RESULTS}"
            ),
            source_revision=_AIDER_POLYGLOT_REVISION,
            score_unit=ScoreUnit.PASS_RATE,
            artifact_path_hint=_AIDER_POLYGLOT_RESULTS,
            notes=(
                "69 YAML rows (68 unique models; Qwen2.5-Coder-32B-Instruct averaged "
                "across diff/whole); pass_rate_2 scaled /100 with seconds_per_case."
            ),
            field_map=BenchmarkPublicScoreFieldMap(
                model_col="model",
                score_col="pass_rate_2",
                score_scale=ScoreScale(0.0, 100.0),
                runtime_col="seconds_per_case",
                runtime_unit=RuntimeUnit.SECONDS,
            ),
        ),
        BenchmarkPublicScoreSourceSpec(
            benchmark="enterprise-bench-l1-l2-v2",
            adapter_id=BENCHMARK_PUBLIC_SCORE_ADAPTER_ID,
            source_url=(
                "https://github.com/devrev/enterprise-bench/tree/"
                f"{_ENTERPRISE_BENCH_REVISION}/{_ENTERPRISE_BENCH_ENTRIES}"
            ),
            source_revision=_ENTERPRISE_BENCH_REVISION,
            score_unit=ScoreUnit.NORMALIZED_0_1,
            artifact_path_hint=_ENTERPRISE_BENCH_ENTRIES,
            notes=(
                "Multi-file YAML display entries; accuracy scaled /100 by "
                "model_display_name with median avg_trial_duration_sec."
            ),
            field_map=BenchmarkPublicScoreFieldMap(
                model_col="metadata.model_display_name",
                score_col="metrics.accuracy",
                score_scale=ScoreScale(0.0, 100.0),
                runtime_col="metrics.avg_trial_duration_sec",
                runtime_unit=RuntimeUnit.SECONDS,
                records_key="rows",
                eligibility_col="status",
                eligible_values=frozenset({"display"}),
                file_glob="*.yaml",
            ),
        ),
        BenchmarkPublicScoreSourceSpec(
            benchmark="facebook/BigOBench",
            adapter_id=BENCHMARK_PUBLIC_SCORE_ADAPTER_ID,
            source_url=(
                "https://raw.githubusercontent.com/facebookresearch/BigOBench/"
                f"{_BIGOBENCH_REVISION}/{_BIGOBENCH_RESULTS}"
            ),
            source_revision=_BIGOBENCH_REVISION,
            score_unit=ScoreUnit.NORMALIZED_0_1,
            artifact_path_hint=_BIGOBENCH_RESULTS,
            notes=(
                "20 models keyed by name; time.generation.pass@1 on [0, 100] "
                "scaled /100, other score groups unread, no runtime column."
            ),
            field_map=BenchmarkPublicScoreFieldMap(
                model_col="model",
                score_col="time.generation.pass@1",
                score_scale=ScoreScale(0.0, 100.0),
                model_key_is_row_key=True,
            ),
        ),
        BenchmarkPublicScoreSourceSpec(
            benchmark="gaia",
            adapter_id=BENCHMARK_PUBLIC_SCORE_ADAPTER_ID,
            source_url=(
                "https://huggingface.co/datasets/gaia-benchmark/results_public/"
                f"resolve/{_GAIA_REVISION}/{_GAIA_RESULTS}"
            ),
            source_revision=_GAIA_REVISION,
            score_unit=ScoreUnit.NORMALIZED_0_1,
            artifact_path_hint=_GAIA_RESULTS,
            notes=(
                "GAIA 2023 validation split (165 tasks matching GE gaia/gaia); "
                "skips blank models, averages repeat submissions, emits level1..3."
            ),
            field_map=BenchmarkPublicScoreFieldMap(
                model_col="model",
                score_col="score",
                split_score_cols={
                    "level1": "score_level1",
                    "level2": "score_level2",
                    "level3": "score_level3",
                },
                score_scale=ScoreScale(0.0, 1.0),
                skip_blank_models=True,
            ),
        ),
        BenchmarkPublicScoreSourceSpec(
            benchmark="google/simpleqa-verified",
            adapter_id=BENCHMARK_PUBLIC_SCORE_ADAPTER_ID,
            source_url=(
                "https://github.com/runshengdu/simpleqa_verified/tree/"
                f"{_SIMPLEQA_VERIFIED_REVISION}/{_SIMPLEQA_VERIFIED_RESULTS}"
            ),
            source_revision=_SIMPLEQA_VERIFIED_REVISION,
            score_unit=ScoreUnit.PASS_RATE,
            artifact_path_hint=_SIMPLEQA_VERIFIED_RESULTS,
            notes="Pass the result directory containing */simpleqa_verified/*.json.",
            field_map=BenchmarkPublicScoreFieldMap(
                model_col="model_config.name",
                score_col="summary.mean_correct",
                file_glob="*/simpleqa_verified/*.json",
            ),
        ),
        BenchmarkPublicScoreSourceSpec(
            benchmark="multiverse",
            adapter_id=BENCHMARK_PUBLIC_SCORE_ADAPTER_ID,
            source_url=(
                "https://github.com/multiverse-benchmark/multiverse-benchmark.github.io/"
                f"tree/{_MULTIVERSE_REVISION}/{_MULTIVERSE_RESULTS}"
            ),
            source_revision=_MULTIVERSE_REVISION,
            score_unit=ScoreUnit.PASS_RATE,
            artifact_path_hint=_MULTIVERSE_RESULTS,
            notes="Bare harness results on 400 MultiVerse v1.1.0 validation tasks.",
            field_map=BenchmarkPublicScoreFieldMap(
                model_col="entry.model.name",
                score_col="summary.Average.passed",
                score_scale=ScoreScale(0.0, 400.0),
                file_glob="*-bare.json",
            ),
        ),
        BenchmarkPublicScoreSourceSpec(
            benchmark="screenspot-pro",
            adapter_id=BENCHMARK_PUBLIC_SCORE_ADAPTER_ID,
            source_url=(
                "https://raw.githubusercontent.com/gui-agent/grounding-leaderboard/"
                f"{_SCREENSPOT_PRO_REVISION}/{_SCREENSPOT_PRO_RESULTS}"
            ),
            source_revision=_SCREENSPOT_PRO_REVISION,
            score_unit=ScoreUnit.NORMALIZED_0_1,
            artifact_path_hint=_SCREENSPOT_PRO_RESULTS,
            notes="Overall ScreenSpot-Pro accuracy by leaderboard entry.",
            field_map=BenchmarkPublicScoreFieldMap(
                model_col="model",
                score_col="results.overall.avg",
                model_key_is_row_key=True,
            ),
        ),
        BenchmarkPublicScoreSourceSpec(
            benchmark="swebench-multilingual/swebench-multilingual",
            adapter_id=BENCHMARK_PUBLIC_SCORE_ADAPTER_ID,
            source_url=(
                "https://raw.githubusercontent.com/SWE-bench/SWE-bench.github.io/"
                f"{_SWEBENCH_MULTILINGUAL_REVISION}/{_SWEBENCH_MULTILINGUAL_RESULTS}"
            ),
            source_revision=_SWEBENCH_MULTILINGUAL_REVISION,
            score_unit=ScoreUnit.PASS_RATE,
            artifact_path_hint=_SWEBENCH_MULTILINGUAL_RESULTS,
            notes="Multilingual is the first leaderboard at this revision.",
            field_map=BenchmarkPublicScoreFieldMap(
                records_key="leaderboards.0.results",
                model_col="model_display",
                score_col="resolved",
                score_scale=ScoreScale(0.0, 100.0),
            ),
        ),
        BenchmarkPublicScoreSourceSpec(
            benchmark="swtbench",
            adapter_id=BENCHMARK_PUBLIC_SCORE_ADAPTER_ID,
            source_url=(
                "https://raw.githubusercontent.com/logic-star-ai/swt-bench/"
                f"{_SWTBENCH_REVISION}/{_SWTBENCH_RESULTS}"
            ),
            source_revision=_SWTBENCH_REVISION,
            score_unit=ScoreUnit.PASS_RATE,
            artifact_path_hint=_SWTBENCH_RESULTS,
            notes="Verified success percentages averaged by model_details.",
            field_map=BenchmarkPublicScoreFieldMap(
                model_col="model_details",
                score_col="success_rate",
                score_scale=ScoreScale(0.0, 100.0),
                eligibility_col="table_type",
                eligible_values=frozenset({"verified"}),
            ),
        ),
    )
)


def get_benchmark_public_score_source(benchmark: str) -> BenchmarkPublicScoreSourceSpec:
    """Return one registered benchmark-level source by canonical benchmark ID."""
    try:
        return BENCHMARK_PUBLIC_SCORE_SOURCES[benchmark]
    except KeyError as exc:
        raise ValueError(
            "benchmark has no registered benchmark public score source"
        ) from exc


def list_benchmark_public_score_sources() -> tuple[BenchmarkPublicScoreSourceSpec, ...]:
    """Return registered benchmark-level sources in canonical name order."""
    return tuple(BENCHMARK_PUBLIC_SCORE_SOURCES.values())
