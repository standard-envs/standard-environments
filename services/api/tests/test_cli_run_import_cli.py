"""The historical CLI-run command is dry-run by default and reports atomically."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from ge_api import cli
from ge_api.services.cli_run_artifacts import CliRunInventory, DatasetRunInventory
from ge_api.services.cli_run_import import CliRunImportReport
from ge_core.ports.identity import Principal, Role

ADMIN = Principal(user_id="dev-admin", role=Role.ADMIN)


def _dataset(dataset_id: str = "example/benchmark") -> DatasetRunInventory:
    # The command treats inventory records opaquely and delegates their content
    # to the service. Three sentinels make the report cardinality realistic.
    return DatasetRunInventory(dataset_id, "accepted-run", (object(),) * 3)  # type: ignore[arg-type]


def _report(dataset_id: str, *, dry_run: bool) -> CliRunImportReport:
    return CliRunImportReport(
        catalog_dataset_id=dataset_id,
        verification_run_id="accepted-run",
        dry_run=dry_run,
        candidate_runs=3,
        candidate_analyses=3,
        would_create_runs=3,
        would_create_analyses=3,
        created_runs=0 if dry_run else 3,
        created_analyses=0 if dry_run else 3,
        already_present=0,
        artifact_snapshots_attached=0 if dry_run else 6,
        conflicts=0,
        quarantined=(),
        observed_task_run_count=0 if dry_run else 3,
    )


def test_cli_runs_parser_is_dry_run_by_default(tmp_path: Path) -> None:
    args = cli.build_parser().parse_args(
        [
            "cli-runs",
            str(tmp_path / "catalog"),
            "--jobs-root",
            str(tmp_path / "jobs"),
            "--dataset",
            "example",
            "--run-id",
            "example=accepted-run",
            "--report",
            str(tmp_path / "report.json"),
        ]
    )

    assert args.apply is False
    assert args.follow_up is False
    assert args.concurrency == 1
    assert args.dataset == ["example"]
    assert args.run_id == ["example=accepted-run"]


async def test_follow_up_with_no_candidates_does_not_scan_the_whole_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def scope():
        yield object()

    async def candidates(session) -> tuple[str, ...]:
        return ()

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(
        cli, "list_cli_run_followup_candidates", candidates, raising=False
    )
    monkeypatch.setattr(
        cli,
        "inventory_cli_runs",
        lambda *args, **kwargs: pytest.fail("empty follow-up scanned every dataset"),
    )
    args = cli.build_parser().parse_args(
        [
            "cli-runs",
            str(tmp_path / "catalog"),
            "--jobs-root",
            str(tmp_path / "jobs"),
            "--follow-up",
            "--apply",
            "--report",
            str(tmp_path / "report.json"),
        ]
    )

    assert await cli._run_cli_runs(args) == 0
    document = json.loads((tmp_path / "report.json").read_text())
    assert document["follow_up"] is True
    assert document["follow_up_candidates"] == []
    assert document["datasets"] == []


async def test_follow_up_applies_candidate_datasets_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    datasets = (_dataset("example/a"), _dataset("example/b"))
    both_started = __import__("asyncio").Event()
    started: list[str] = []

    @asynccontextmanager
    async def scope():
        yield object()

    async def candidates(session) -> tuple[str, ...]:
        return ("example/a", "example/b")

    def inventory(*args: object, **kwargs: object) -> CliRunInventory:
        assert kwargs["dataset_ids"] == ("example/a", "example/b")
        return CliRunInventory(datasets, ())

    async def apply(session, selected, actor, *, storage, artifact_cache_root: Path):
        started.append(selected.catalog_dataset_id)
        if len(started) == 2:
            both_started.set()
        await __import__("asyncio").wait_for(both_started.wait(), timeout=0.2)
        return _report(selected.catalog_dataset_id, dry_run=False)

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(
        cli, "list_cli_run_followup_candidates", candidates, raising=False
    )
    monkeypatch.setattr(cli, "inventory_cli_runs", inventory)
    monkeypatch.setattr(cli, "_cli_run_principal", lambda user_id: _admin())
    monkeypatch.setattr(cli, "_ensure_user", lambda session, user_id: _admin())
    monkeypatch.setattr(cli, "apply_cli_run_import", apply)
    args = cli.build_parser().parse_args(
        [
            "cli-runs",
            str(tmp_path / "catalog"),
            "--jobs-root",
            str(tmp_path / "jobs"),
            "--follow-up",
            "--apply",
            "--concurrency",
            "2",
            "--report",
            str(tmp_path / "report.json"),
        ]
    )

    assert await cli._run_cli_runs(args) == 0
    assert sorted(started) == ["example/a", "example/b"]


async def test_default_command_only_plans_and_atomically_replaces_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report_path = tmp_path / "report.json"
    report_path.write_text("stale")
    dataset = _dataset()
    reached: dict[str, Any] = {}

    def inventory(*args: object, **kwargs: object) -> CliRunInventory:
        reached["inventory_args"] = args
        reached["inventory_kwargs"] = kwargs
        return CliRunInventory((dataset,), ())

    async def principal(user_id: str) -> Principal:
        assert user_id == "dev-admin"
        return ADMIN

    @asynccontextmanager
    async def scope():
        yield object()

    async def plan(session, selected, actor):
        assert selected is dataset
        assert actor == ADMIN
        reached["planned"] = True
        return _report(selected.catalog_dataset_id, dry_run=True)

    async def apply(*args: object, **kwargs: object) -> None:
        raise AssertionError("dry-run invoked the write service")

    monkeypatch.setattr(cli, "inventory_cli_runs", inventory)
    monkeypatch.setattr(cli, "_cli_run_principal", principal)
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "plan_cli_run_import", plan)
    monkeypatch.setattr(cli, "apply_cli_run_import", apply)
    args = cli.build_parser().parse_args(
        [
            "cli-runs",
            str(tmp_path / "catalog"),
            "--jobs-root",
            str(tmp_path / "jobs"),
            "--dataset",
            "example",
            "--report",
            str(report_path),
        ]
    )

    exit_code = await cli._run_cli_runs(args)

    assert exit_code == 0
    assert reached["planned"] is True
    document = json.loads(report_path.read_text())
    assert document["schema_version"] == "ge.cli-run-import-report/v1"
    assert document["dry_run"] is True
    assert document["datasets"][0]["would_create_runs"] == 3
    assert document["datasets"][0]["created_runs"] == 0
    assert not list(tmp_path.glob(".report.json.*.tmp"))


async def test_apply_uses_one_transaction_per_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    datasets = (_dataset("example/a"), _dataset("example/b"))
    scope_entries = 0

    monkeypatch.setattr(
        cli,
        "inventory_cli_runs",
        lambda *args, **kwargs: CliRunInventory(datasets, ()),
    )
    monkeypatch.setattr(cli, "_cli_run_principal", lambda user_id: _admin())

    @asynccontextmanager
    async def scope():
        nonlocal scope_entries
        scope_entries += 1
        yield object()

    async def ensure_user(session, user_id: str) -> Principal:
        return ADMIN

    async def apply(session, selected, actor, *, storage, artifact_cache_root: Path):
        assert storage is not None
        assert artifact_cache_root.name == "trial-artifacts"
        return _report(selected.catalog_dataset_id, dry_run=False)

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_ensure_user", ensure_user)
    monkeypatch.setattr(cli, "apply_cli_run_import", apply)
    args = cli.build_parser().parse_args(
        [
            "cli-runs",
            str(tmp_path / "catalog"),
            "--jobs-root",
            str(tmp_path / "jobs"),
            "--report",
            str(tmp_path / "report.json"),
            "--apply",
        ]
    )

    exit_code = await cli._run_cli_runs(args)

    assert exit_code == 0
    assert scope_entries == 2


async def _admin() -> Principal:
    return ADMIN


async def test_malformed_run_selection_is_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cli,
        "inventory_cli_runs",
        lambda *args, **kwargs: pytest.fail("invalid arguments reached inventory"),
    )
    args = cli.build_parser().parse_args(
        [
            "cli-runs",
            str(tmp_path / "catalog"),
            "--jobs-root",
            str(tmp_path / "jobs"),
            "--run-id",
            "missing-separator",
            "--report",
            str(tmp_path / "report.json"),
        ]
    )

    assert await cli._run_cli_runs(args) == 2
