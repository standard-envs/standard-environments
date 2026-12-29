"""Offline unit tests for public score JSONL validation, resolution, and upsert."""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from stat import S_IMODE
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api import cli
from ge_api.db.tables import BenchmarkPublicScoreSnapshot, TaskPublicScoreSnapshot
from ge_api.services.public_score_import import (
    build_benchmark_snapshot_upsert,
    build_task_snapshot_upsert,
    import_public_scores,
    parse_public_score_line,
)

_REV = "a" * 40
_URL = f"https://example.org/org/repo/resolve/{_REV}/scores.csv"


def _task_payload(**overrides: Any) -> dict[str, Any]:
    """Build a valid schema-version-1 task snapshot matching extract output."""
    payload: dict[str, Any] = {
        "schema_version": 1,
        "benchmark": "synthetic-bench",
        "task_name": "task-alpha",
        "source_adapter": "hf_github_per_task",
        "source_url": _URL,
        "source_revision": _REV,
        "score_unit": "pass_rate",
        "per_model_scores": {"alpha": 0.25, "beta": 0.75},
        "model_count": 2,
        "strongest_model": "beta",
        "strongest_score": 0.75,
        "weakest_model": "alpha",
        "weakest_score": 0.25,
        "mean_score": 0.5,
        "median_score": 0.5,
        "typical_runtime_sec": 12.5,
        "runtime_field_name": "trial_seconds",
        "runtime_unit": "seconds",
    }
    payload.update(overrides)
    return payload


def _benchmark_payload(**overrides: Any) -> dict[str, Any]:
    """Build a valid schema-version-1 benchmark snapshot with split_name."""
    payload: dict[str, Any] = {
        "schema_version": 1,
        "benchmark": "synthetic-bench",
        "split_name": "",
        "source_adapter": "hf_github_per_task",
        "source_url": _URL,
        "source_revision": _REV,
        "score_unit": "normalized_0_1",
        "per_model_scores": {"alpha": 0.25, "beta": 0.75},
        "model_count": 2,
        "strongest_model": "beta",
        "strongest_score": 0.75,
        "weakest_model": "alpha",
        "weakest_score": 0.25,
        "mean_score": 0.5,
        "median_score": 0.5,
        "typical_runtime_sec": None,
        "runtime_field_name": None,
        "runtime_unit": None,
    }
    payload.update(overrides)
    return payload


class _ScalarResult:
    """Minimal AsyncSession.scalars() result stub."""

    def __init__(self, rows: Iterable[Any]) -> None:
        self._rows = list(rows)

    def all(self) -> list[Any]:
        return list(self._rows)

    def __iter__(self) -> Any:
        return iter(self._rows)


class _ExecuteResult:
    """Minimal AsyncSession.execute() result stub."""

    def __init__(self, rows: Iterable[Any] = ()) -> None:
        self._rows = list(rows)

    def all(self) -> list[Any]:
        return list(self._rows)

    def __iter__(self) -> Any:
        return iter(self._rows)


def _mock_session(
    *,
    publications: Iterable[tuple[UUID, str]] = (),
    tasks: Iterable[tuple[UUID, str, str, UUID, str]] = (),
    existing_task_rows: Iterable[Any] = (),
    existing_benchmark_rows: Iterable[Any] = (),
) -> AsyncMock:
    """Build a scripted AsyncSession mock without touching a database."""
    session = AsyncMock()
    execute_calls: list[Any] = []
    session.execute_calls = execute_calls

    async def _execute(stmt: Any) -> _ExecuteResult:
        execute_calls.append(stmt)
        sql = str(stmt)
        if (
            "FROM canonical_dataset_publications" in sql
            and "JOIN canonical_dataset_tasks" not in sql
        ):
            if "canonical_dataset_tasks" in sql:
                return _ExecuteResult(tasks)
            return _ExecuteResult(publications)
        if "canonical_dataset_tasks" in sql:
            return _ExecuteResult(tasks)
        return _ExecuteResult(())

    async def _scalars(stmt: Any) -> _ScalarResult:
        sql = str(stmt)
        if "FROM task_public_score_snapshots" in sql:
            return _ScalarResult(existing_task_rows)
        if "FROM benchmark_public_score_snapshots" in sql:
            return _ScalarResult(existing_benchmark_rows)
        return _ScalarResult(())

    session.execute.side_effect = _execute
    session.scalars.side_effect = _scalars
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    return session


def _write_jsonl(path: Path, lines: Iterable[dict[str, Any] | str]) -> Path:
    """Write JSON objects or raw strings as UTF-8 JSONL."""
    text = "".join(
        (line if isinstance(line, str) else json.dumps(line)) + "\n" for line in lines
    )
    path.write_text(text, encoding="utf-8")
    return path


def test_parse_valid_task_and_benchmark_records_copy_plain_dict() -> None:
    """Valid task and benchmark JSONL records yield plain dicts and exact stats."""
    task_rec = parse_public_score_line(1, json.dumps(_task_payload()))
    assert not isinstance(task_rec, str)
    assert task_rec.kind == "task"
    assert task_rec.task_name == "task-alpha"
    assert type(task_rec.per_model_scores) is dict
    assert task_rec.per_model_scores == {"alpha": 0.25, "beta": 0.75}
    assert task_rec.model_count == 2

    bench_rec = parse_public_score_line(
        2, json.dumps(_benchmark_payload(split_name="dev"))
    )
    assert not isinstance(bench_rec, str)
    assert bench_rec.kind == "benchmark"
    assert bench_rec.split_name == "dev"
    assert type(bench_rec.per_model_scores) is dict
    assert bench_rec.typical_runtime_sec is None

    rounded_rec = parse_public_score_line(
        3,
        json.dumps(
            _benchmark_payload(
                per_model_scores={"alpha": 0.4, "beta": 0.8},
                strongest_score=0.8,
                weakest_score=0.4,
                mean_score=0.6,
                median_score=0.6,
            )
        ),
    )
    assert not isinstance(rounded_rec, str)
    assert rounded_rec.mean_score == (0.4 + 0.8) / 2

    emoji_rec = parse_public_score_line(
        4,
        json.dumps(_task_payload(task_name="task-ok")).replace(
            '"task-ok"', r'"task-\ud83d\ude00"'
        ),
    )
    assert not isinstance(emoji_rec, str)
    assert emoji_rec.task_name == "task-😀"


@pytest.mark.parametrize(
    ("raw", "match"),
    [
        ("{bad json", "not JSON"),
        ("[]", "JSON object"),
        (json.dumps(_task_payload(task_name="a\x00b")), "NUL"),
        (
            '{"schema_version":1,"benchmark":"b","task_name":"t","source_adapter":"a",'
            '"source_url":"https://example.org/x","source_revision":"r",'
            r'"score_unit":"pass_rate","per_model_scores":{"m\ud800":1.0}}',
            "surrogate",
        ),
        (
            '{"schema_version":1,"benchmark":"b",'
            r'"task_name":"t\udfff","source_adapter":"a",'
            '"source_url":"https://example.org/x","source_revision":"r",'
            '"score_unit":"pass_rate","per_model_scores":{"m":1.0}}',
            "surrogate",
        ),
        (
            '{"schema_version":1,"benchmark":"b","task_name":"t","source_adapter":"a",'
            '"source_url":"https://example.org/x","source_revision":"r",'
            '"score_unit":"pass_rate","per_model_scores":{"m":' + "9" * 400 + "}}",
            "finite",
        ),
        (
            '{"schema_version":1,"benchmark":"b","task_name":"t","source_adapter":"a",'
            '"source_url":"https://example.org/x","source_revision":"r",'
            '"score_unit":"pass_rate","per_model_scores":{"m":NaN}}',
            "not a JSON number",
        ),
        (json.dumps(_task_payload(schema_version=2)), "schema_version"),
        (json.dumps(_task_payload(schema_version=True)), "schema_version"),
        (json.dumps(_task_payload(split_name="dev")), "both task_name and split_name"),
        (
            json.dumps({k: v for k, v in _task_payload().items() if k != "task_name"}),
            "task_name or split_name",
        ),
        (json.dumps(_task_payload(per_model_scores={"alpha": 1.5})), "between 0 and 1"),
        (json.dumps(_task_payload(per_model_scores={"alpha": "0.5"})), "numeric"),
        (json.dumps(_task_payload(per_model_scores={"alpha": True})), "numeric"),
        (
            json.dumps(
                _task_payload(
                    score_unit="binary_pass",
                    per_model_scores={"alpha": 0.5},
                    model_count=1,
                    strongest_model="alpha",
                    strongest_score=0.5,
                    weakest_model="alpha",
                    weakest_score=0.5,
                    mean_score=0.5,
                    median_score=0.5,
                )
            ),
            "binary_pass",
        ),
        (json.dumps(_task_payload(runtime_unit=None)), "runtime"),
        (json.dumps(_task_payload(typical_runtime_sec=0.0)), "positive"),
        (json.dumps(_task_payload(source_url="ftp://example.org/x")), "HTTP"),
        (json.dumps(_task_payload(model_count=3)), "model_count"),
        (json.dumps(_task_payload(strongest_model="alpha")), "strongest_model"),
        (json.dumps(_task_payload(mean_score=0.9)), "mean_score"),
        (json.dumps(_task_payload(mean_score=0.500001)), "mean_score"),
        (
            json.dumps(
                _task_payload(
                    strongest_score=0.7500000000001,
                )
            ),
            "strongest_score",
        ),
        (json.dumps(_benchmark_payload(split_name="   ")), "split_name"),
    ],
)
def test_parse_rejects_malformed_and_inconsistent_records(raw: str, match: str) -> None:
    """Every malformed or inconsistent JSONL line produces a clear error message."""
    result = parse_public_score_line(7, raw)
    assert isinstance(result, str)
    assert match in result


@pytest.mark.parametrize(
    ("raw", "key"),
    [
        ('{"benchmark": "other", ' + json.dumps(_task_payload())[1:], "benchmark"),
        (
            '{"source_revision": "'
            + "b" * 40
            + '", '
            + json.dumps(_benchmark_payload())[1:],
            "source_revision",
        ),
        (
            json.dumps(_task_payload()).replace(
                '"alpha": 0.25', r'"\u0061lpha": 0.5, "alpha": 0.25'
            ),
            "alpha",
        ),
    ],
    ids=["task-benchmark", "benchmark-source-revision", "escaped-model-name"],
)
def test_parse_rejects_duplicate_json_keys(raw: str, key: str) -> None:
    """Repeated identity and score keys produce a line-level diagnostic."""
    result = parse_public_score_line(7, raw)
    assert result == f"line 7: not JSON JSONB can store (duplicate key {key!r})"


def test_upsert_statements_pin_pks_and_guard_noops() -> None:
    """PostgreSQL upserts use P2 primary keys and IS DISTINCT FROM guards."""
    task_id = uuid4()
    dataset_id = uuid4()
    task_sql = str(
        build_task_snapshot_upsert(
            [
                {
                    "task_id": task_id,
                    "digest": "sha256:" + "0" * 64,
                    "benchmark": "synthetic-bench",
                    "task_name": "task-alpha",
                    "source_adapter": "hf_github_per_task",
                    "source_url": _URL,
                    "source_revision": _REV,
                    "score_unit": "pass_rate",
                    "model_count": 2,
                    "strongest_model": "beta",
                    "strongest_score": 0.75,
                    "weakest_model": "alpha",
                    "weakest_score": 0.25,
                    "mean_score": 0.5,
                    "median_score": 0.5,
                    "per_model_scores": {"alpha": 0.25, "beta": 0.75},
                    "typical_runtime_sec": 12.5,
                    "runtime_field_name": "trial_seconds",
                    "runtime_unit": "seconds",
                }
            ]
        ).compile(dialect=postgresql.dialect())
    )
    assert (
        "ON CONFLICT (task_id, benchmark, source_adapter, source_url, source_revision) "
        "DO UPDATE SET"
    ) in task_sql
    assert "IS DISTINCT FROM" in task_sql
    assert "task_public_score_snapshots.imported_at IS DISTINCT FROM" not in task_sql
    assert "imported_at = now()" in task_sql

    bench_sql = str(
        build_benchmark_snapshot_upsert(
            [
                {
                    "dataset_id": dataset_id,
                    "split_name": "",
                    "source_adapter": "hf_github_per_task",
                    "source_url": _URL,
                    "source_revision": _REV,
                    "score_unit": "normalized_0_1",
                    "model_count": 2,
                    "strongest_model": "beta",
                    "strongest_score": 0.8,
                    "weakest_model": "alpha",
                    "weakest_score": 0.4,
                    "mean_score": 0.6,
                    "median_score": 0.6,
                    "per_model_scores": {"alpha": 0.4, "beta": 0.8},
                    "typical_runtime_sec": None,
                    "runtime_field_name": None,
                    "runtime_unit": None,
                }
            ]
        ).compile(dialect=postgresql.dialect())
    )
    assert (
        "ON CONFLICT (dataset_id, split_name, source_adapter, source_url, "
        "source_revision) DO UPDATE SET"
    ) in bench_sql
    assert "IS DISTINCT FROM" in bench_sql
    assert (
        "benchmark_public_score_snapshots.imported_at IS DISTINCT FROM" not in bench_sql
    )
    assert "imported_at = now()" in bench_sql


@pytest.mark.asyncio
async def test_import_resolves_benchmarks_and_tasks_with_exact_and_basename_matching(
    tmp_path: Path,
) -> None:
    """Resolve exact name before unique basename and classify ambiguous/missing rows."""
    ds_exact = uuid4()
    ds_base = uuid4()
    ds_dup_a = uuid4()
    ds_dup_b = uuid4()
    task_one = uuid4()
    task_two = uuid4()
    task_amb_a = uuid4()
    task_amb_b = uuid4()
    digest = "sha256:" + "1" * 64

    jsonl = _write_jsonl(
        tmp_path / "scores.jsonl",
        [
            _task_payload(benchmark="org/exact-bench", task_name="t1"),
            _task_payload(benchmark="unique-slug", task_name="h2"),
            _task_payload(benchmark="unique-slug", task_name="missing-task"),
            _task_payload(benchmark="unique-slug", task_name="shared-name"),
            _task_payload(benchmark="dup-slug", task_name="t1"),
            _task_payload(benchmark="no-such-bench", task_name="t1"),
            _benchmark_payload(benchmark="unique-slug", split_name=""),
            _task_payload(benchmark="org/exact-bench", task_name="t1"),  # duplicate
            "{not json",
        ],
    )
    session = _mock_session(
        publications=[
            (ds_exact, "org/exact-bench"),
            (ds_base, "owner/unique-slug"),
            (ds_dup_a, "org-a/dup-slug"),
            (ds_dup_b, "org-b/dup-slug"),
        ],
        tasks=[
            (ds_exact, "t1", "harbor-t1", task_one, digest),
            (ds_base, "src-2", "h2", task_two, digest),
            (ds_base, "shared-name", "other-a", task_amb_a, digest),
            (ds_base, "other-b", "shared-name", task_amb_b, digest),
        ],
    )

    report = await import_public_scores(session, jsonl, apply=False)
    assert report.mode == "dry_run"
    assert report.total_records == 9
    assert report.matched == 3
    assert report.upserted == 3
    assert report.unchanged == 0
    assert report.unknown_benchmark == 1
    assert report.ambiguous_benchmark == 1
    assert report.unknown_task == 1
    assert report.ambiguous_task == 1
    assert report.unmatched == 4
    assert report.invalid == 2
    assert report.task_records == 7
    assert report.benchmark_records == 1
    assert report.failed is True
    assert session.commit.await_count == 0
    assert session.rollback.await_count >= 1
    statuses = [d.status for d in report.diagnostics]
    assert statuses == [
        "unknown_task",
        "ambiguous_task",
        "ambiguous_benchmark",
        "unknown_benchmark",
        "invalid",
        "invalid",
    ]


@pytest.mark.asyncio
async def test_import_marks_identical_existing_rows_unchanged_and_applies_only_diffs(
    tmp_path: Path,
) -> None:
    """Identical existing task and benchmark rows are unchanged and skip writes."""
    ds_id = uuid4()
    task_id = uuid4()
    digest = "sha256:" + "2" * 64
    existing_task = TaskPublicScoreSnapshot(
        task_id=task_id,
        digest=digest,
        benchmark="synthetic-bench",
        task_name="task-alpha",
        source_adapter="hf_github_per_task",
        source_url=_URL,
        source_revision=_REV,
        score_unit="pass_rate",
        model_count=2,
        strongest_model="beta",
        strongest_score=0.75,
        weakest_model="alpha",
        weakest_score=0.25,
        mean_score=0.5,
        median_score=0.5,
        per_model_scores={"alpha": 0.25, "beta": 0.75},
        typical_runtime_sec=12.5,
        runtime_field_name="trial_seconds",
        runtime_unit="seconds",
    )
    existing_bench = BenchmarkPublicScoreSnapshot(
        dataset_id=ds_id,
        split_name="",
        source_adapter="hf_github_per_task",
        source_url=_URL,
        source_revision=_REV,
        score_unit="normalized_0_1",
        model_count=2,
        strongest_model="beta",
        strongest_score=0.75,
        weakest_model="alpha",
        weakest_score=0.25,
        mean_score=0.5,
        median_score=0.5,
        per_model_scores={"alpha": 0.25, "beta": 0.75},
        typical_runtime_sec=None,
        runtime_field_name=None,
        runtime_unit=None,
    )
    jsonl = _write_jsonl(
        tmp_path / "same.jsonl",
        [_task_payload(), _benchmark_payload()],
    )
    session = _mock_session(
        publications=[(ds_id, "owner/synthetic-bench")],
        tasks=[(ds_id, "task-alpha", "task-alpha", task_id, digest)],
        existing_task_rows=[existing_task],
        existing_benchmark_rows=[existing_bench],
    )
    report = await import_public_scores(session, jsonl, apply=True)
    assert report.matched == 2
    assert report.unchanged == 2
    assert report.upserted == 0
    assert report.failed is False
    assert session.commit.await_count == 0
    assert all(
        not str(call).startswith("INSERT INTO") for call in session.execute_calls
    )


@pytest.mark.asyncio
async def test_import_applies_plain_dict_per_model_scores_and_commits(
    tmp_path: Path,
) -> None:
    """Execute INSERT ON CONFLICT with plain dict per_model_scores and commit."""
    ds_id = uuid4()
    task_id = uuid4()
    digest = "sha256:" + "3" * 64
    jsonl = _write_jsonl(
        tmp_path / "apply.jsonl", [_task_payload(), _benchmark_payload()]
    )
    session = _mock_session(
        publications=[(ds_id, "owner/synthetic-bench")],
        tasks=[(ds_id, "task-alpha", "task-alpha", task_id, digest)],
    )
    report = await import_public_scores(session, jsonl, apply=True)
    assert report.mode == "apply"
    assert report.matched == 2
    assert report.upserted == 2
    assert report.unchanged == 0
    assert report.failed is False
    assert session.commit.await_count == 1
    inserts = [
        call for call in session.execute_calls if str(call).startswith("INSERT INTO")
    ]
    assert len(inserts) == 2
    for stmt in inserts:
        params = stmt.compile().params
        for key, value in params.items():
            if "per_model_scores" in key:
                assert type(value) is dict


@pytest.mark.asyncio
async def test_cli_import_command_dry_run_report_and_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI defaults to dry-run, stages --report preserving modes, and guards paths."""
    ds_id = uuid4()
    task_id = uuid4()
    digest = "sha256:" + "4" * 64
    jsonl = _write_jsonl(tmp_path / "in.jsonl", [_task_payload()])
    report_path = tmp_path / "report.json"
    report_path.write_text("old report\n", encoding="utf-8")
    report_path.chmod(0o640)

    session = _mock_session(
        publications=[(ds_id, "owner/synthetic-bench")],
        tasks=[(ds_id, "task-alpha", "task-alpha", task_id, digest)],
    )

    class _FakeScope:
        async def __aenter__(self) -> AsyncMock:
            return session

        async def __aexit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr(cli, "session_scope", lambda: _FakeScope())
    monkeypatch.setattr(cli, "dispose_engine", AsyncMock())

    rc = await cli._main(
        ["public-scores", "import", str(jsonl), "--report", str(report_path)]
    )
    assert rc == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["mode"] == "dry_run"
    assert data["matched"] == 1
    assert data["upserted"] == 1
    assert report_path.read_text(encoding="utf-8") == out
    assert S_IMODE(report_path.stat().st_mode) == 0o640

    rc_same = await cli._main(
        ["public-scores", "import", str(jsonl), "--report", str(jsonl)]
    )
    assert rc_same == 2
    assert "distinct" in capsys.readouterr().err

    bad_dir = tmp_path / "dir-report"
    bad_dir.mkdir()
    rc_dir = await cli._main(
        ["public-scores", "import", str(jsonl), "--report", str(bad_dir)]
    )
    assert rc_dir == 2
    assert "directory" in capsys.readouterr().err

    def _fail_stage(path: Path, text: str, cleanup: Any) -> Path:
        raise PermissionError("read-only report directory")

    monkeypatch.setattr(cli, "_stage_public_score_output", _fail_stage)
    rc_post_commit = await cli._main(
        [
            "public-scores",
            "import",
            str(jsonl),
            "--apply",
            "--report",
            str(tmp_path / "unwritable.json"),
        ]
    )
    captured = capsys.readouterr()
    assert rc_post_commit == 2
    assert json.loads(captured.out)["upserted"] == 1
    assert "failed to write report" in captured.err


@pytest.mark.asyncio
async def test_import_rolls_back_earlier_chunks_on_later_decode_error(
    tmp_path: Path,
) -> None:
    """A UTF-8 decode error in a later chunk must roll back without committing."""
    ds_id = uuid4()
    digest = "sha256:" + "5" * 64
    tasks = [(ds_id, f"task-{i}", f"task-{i}", uuid4(), digest) for i in range(550)]
    lines = [
        json.dumps(_task_payload(task_name=f"task-{i}")).encode("utf-8")
        for i in range(550)
    ]
    lines.append(b'{"schema_version":1,"bad":"\xff\xfe"}')
    jsonl = tmp_path / "bad_utf8.jsonl"
    jsonl.write_bytes(b"\n".join(lines) + b"\n")
    session = _mock_session(
        publications=[(ds_id, "owner/synthetic-bench")],
        tasks=tasks,
    )

    with pytest.raises(UnicodeDecodeError):
        await import_public_scores(session, jsonl, apply=True)

    inserts = [
        call for call in session.execute_calls if str(call).startswith("INSERT INTO")
    ]
    assert len(inserts) == 1
    assert session.commit.await_count == 0
    assert session.rollback.await_count >= 1
