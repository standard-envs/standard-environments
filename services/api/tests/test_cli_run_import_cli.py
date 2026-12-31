"""The historical CLI-run command is dry-run by default and reports atomically."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import sqlalchemy as sa

from ge_api import cli
from ge_api.services.cli_run_artifacts import (
    CliRunInventory,
    DatasetPublicationTarget,
    DatasetRunInventory,
)
from ge_api.services.cli_run_import import (
    CliRunArtifactError,
    CliRunImportIssue,
    CliRunImportReport,
)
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


@pytest.mark.parametrize("twin", [None, "twin-jobs"])
async def test_jobs_twin_root_reaches_the_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, twin: str | None
) -> None:
    """The option is passed through as a path, and is absent by default."""
    reached: dict[str, Any] = {}

    def inventory(*args: object, **kwargs: object) -> CliRunInventory:
        """Record what the command asked for and find nothing."""
        reached.update(kwargs)
        return CliRunInventory((), ())

    monkeypatch.setattr(cli, "inventory_cli_runs", inventory)
    monkeypatch.setattr(cli, "_cli_run_principal", lambda user_id: _admin())
    expected = None if twin is None else tmp_path / twin
    args = cli.build_parser().parse_args(
        [
            "cli-runs",
            str(tmp_path / "catalog"),
            "--jobs-root",
            str(tmp_path / "jobs"),
            *([] if expected is None else ["--jobs-twin-root", str(expected)]),
            "--report",
            str(tmp_path / "report.json"),
        ]
    )

    await cli._run_cli_runs(args)

    assert reached["jobs_twin_root"] == expected


async def test_explicit_publication_selection_pins_manual_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publication_id = UUID("11111111-1111-4111-8111-111111111111")
    reached: dict[str, Any] = {}

    def inventory(*args: object, **kwargs: object) -> CliRunInventory:
        reached.update(kwargs)
        return CliRunInventory((_dataset(),), ())

    @asynccontextmanager
    async def scope():
        yield object()

    async def plan(session, dataset, principal):
        return _report(dataset.catalog_dataset_id, dry_run=True)

    monkeypatch.setattr(cli, "inventory_cli_runs", inventory)
    monkeypatch.setattr(cli, "_cli_run_principal", lambda user_id: _admin())
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "plan_cli_run_import", plan)
    args = cli.build_parser().parse_args(
        [
            "cli-runs",
            str(tmp_path / "catalog"),
            "--jobs-root",
            str(tmp_path / "jobs"),
            "--publication-id",
            f"example/benchmark={publication_id}",
            "--run-id",
            "example/benchmark=accepted-run",
            "--report",
            str(tmp_path / "report.json"),
        ]
    )

    assert await cli._run_cli_runs(args) == 0
    assert reached["dataset_ids"] == ()
    assert reached["run_ids"] == {"example/benchmark": "accepted-run"}
    assert reached["publication_targets"] == (
        DatasetPublicationTarget("example/benchmark", publication_id),
    )
    document = json.loads((tmp_path / "report.json").read_text())
    assert document["publication_targets"] == [
        {
            "catalog_dataset_id": "example/benchmark",
            "publication_dataset_id": str(publication_id),
        }
    ]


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
    """Follow up applies candidate datasets concurrently."""
    datasets = (_dataset("example/a"), _dataset("example/b"))
    both_started = __import__("asyncio").Event()
    started: list[str] = []

    @asynccontextmanager
    async def scope():
        yield object()

    targets = (
        DatasetPublicationTarget(
            "example/a", UUID("11111111-1111-4111-8111-111111111111")
        ),
        DatasetPublicationTarget(
            "example/b", UUID("22222222-2222-4222-8222-222222222222")
        ),
    )

    async def candidates(session) -> tuple[DatasetPublicationTarget, ...]:
        return targets

    def inventory(*args: object, **kwargs: object) -> CliRunInventory:
        assert kwargs["dataset_ids"] == ()
        assert kwargs["publication_targets"] == targets
        return CliRunInventory(datasets, ())

    async def apply(
        session,
        selected,
        actor,
        *,
        storage,
        snapshot_root: Path,
        **limits: int,
    ):
        """Record the call and report one import."""
        assert limits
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
    document = json.loads((tmp_path / "report.json").read_text())
    assert document["follow_up_candidates"] == [
        {
            "catalog_dataset_id": target.catalog_dataset_id,
            "publication_dataset_id": str(target.publication_dataset_id),
        }
        for target in targets
    ]


async def test_concurrent_projection_race_is_reported_as_an_idempotent_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _dataset("example/a")
    target = DatasetPublicationTarget(
        "example/a", UUID("11111111-1111-4111-8111-111111111111")
    )

    @asynccontextmanager
    async def scope():
        yield object()

    async def candidates(session) -> tuple[DatasetPublicationTarget, ...]:
        return (target,)

    def inventory(*args: object, **kwargs: object) -> CliRunInventory:
        return CliRunInventory((dataset,), ())

    async def apply(*args: object, **kwargs: object):
        raise sa.exc.IntegrityError("INSERT", {}, RuntimeError("concurrent insert"))

    async def plan(session, selected, actor):
        assert selected is dataset
        return replace(
            _report(selected.catalog_dataset_id, dry_run=True),
            would_create_runs=0,
            would_create_analyses=0,
            already_present=6,
            observed_task_run_count=3,
        )

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "list_cli_run_followup_candidates", candidates)
    monkeypatch.setattr(cli, "inventory_cli_runs", inventory)
    monkeypatch.setattr(cli, "_cli_run_principal", lambda user_id: _admin())
    monkeypatch.setattr(cli, "_ensure_user", lambda session, user_id: _admin())
    monkeypatch.setattr(cli, "apply_cli_run_import", apply)
    monkeypatch.setattr(cli, "plan_cli_run_import", plan)
    args = cli.build_parser().parse_args(
        [
            "cli-runs",
            str(tmp_path / "catalog"),
            "--jobs-root",
            str(tmp_path / "jobs"),
            "--follow-up",
            "--apply",
            "--concurrency",
            "4",
            "--report",
            str(tmp_path / "report.json"),
        ]
    )

    assert await cli._run_cli_runs(args) == 0
    document = json.loads((tmp_path / "report.json").read_text())
    [report] = document["datasets"]
    assert report["dry_run"] is False
    assert report["created_runs"] == 0
    assert report["created_analyses"] == 0
    assert report["already_present"] == 6
    assert report["conflicts"] == 0
    assert report["quarantined"] == []


async def _race_with_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    skipped: int,
    code: str = "task_not_published",
    codes: tuple[str, ...] = (),
) -> int:
    """Run the apply race for a three-trial dataset whose plan skips `skipped`."""
    dataset = _dataset("example/a")
    target = DatasetPublicationTarget(
        "example/a", UUID("11111111-1111-4111-8111-111111111111")
    )
    issues = tuple(
        CliRunImportIssue(
            codes[n % len(codes)] if codes else code, f"task {n} is not published"
        )
        for n in range(skipped)
    )
    kept = 3 - skipped

    @asynccontextmanager
    async def scope():
        """One shared fake session scope."""
        yield object()

    async def candidates(session) -> tuple[DatasetPublicationTarget, ...]:
        """Select the one pinned publication."""
        return (target,)

    def inventory(*args: object, **kwargs: object) -> CliRunInventory:
        """Return the single sentinel dataset."""
        return CliRunInventory((dataset,), ())

    async def apply(*args: object, **kwargs: object):
        """Lose the insert race."""
        raise sa.exc.IntegrityError("INSERT", {}, RuntimeError("concurrent insert"))

    async def plan(session, selected, actor):
        """Report the replay plan with its skipped runs."""
        return replace(
            _report(selected.catalog_dataset_id, dry_run=True),
            candidate_runs=kept,
            candidate_analyses=kept,
            would_create_runs=0,
            would_create_analyses=0,
            already_present=kept * 2,
            observed_task_run_count=kept,
            skipped=issues,
        )

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "list_cli_run_followup_candidates", candidates)
    monkeypatch.setattr(cli, "inventory_cli_runs", inventory)
    monkeypatch.setattr(cli, "_cli_run_principal", lambda user_id: _admin())
    monkeypatch.setattr(cli, "_ensure_user", lambda session, user_id: _admin())
    monkeypatch.setattr(cli, "apply_cli_run_import", apply)
    monkeypatch.setattr(cli, "plan_cli_run_import", plan)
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
    return await cli._run_cli_runs(args)


async def test_race_recovery_counts_only_the_trials_the_plan_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A skipped task is not expected in the replay, so the race still converges."""
    assert await _race_with_skipped(tmp_path, monkeypatch, skipped=1) == 0
    document = json.loads((tmp_path / "report.json").read_text())
    [report] = document["datasets"]
    assert report["already_present"] == 4
    assert len(report["skipped"]) == 1


async def test_race_recovery_converges_when_every_run_sits_in_another_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent importer that won every run leaves the safe end state."""
    assert (
        await _race_with_skipped(
            tmp_path, monkeypatch, skipped=3, code="attached_to_other_publication"
        )
        == 0
    )


async def test_race_recovery_converges_on_a_mix_of_elsewhere_and_unpublished_skips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs a rival import won plus unpublished tasks still end in a report."""
    exit_code = await _race_with_skipped(
        tmp_path,
        monkeypatch,
        skipped=3,
        codes=("attached_to_other_publication", "task_not_published"),
    )

    # The unpublished tasks keep the exit code non-zero; the report is still written.
    assert exit_code == 1
    assert (tmp_path / "report.json").exists()


async def test_dataset_whose_every_task_is_unpublished_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing imported because no task name is published is not a success."""
    monkeypatch.setattr(cli, "_cli_run_principal", lambda user_id: _admin())

    @asynccontextmanager
    async def scope():
        """One shared fake session scope."""
        yield object()

    async def plan(session, selected, actor):
        """Report the replay plan with its skipped runs."""
        return replace(
            _report(selected.catalog_dataset_id, dry_run=True),
            candidate_runs=0,
            candidate_analyses=0,
            would_create_runs=0,
            would_create_analyses=0,
            skipped=(CliRunImportIssue("task_not_published", "task a"),),
        )

    def inventory(*args: object, **kwargs: object) -> CliRunInventory:
        """Return the single sentinel dataset."""
        return CliRunInventory((_dataset("example/a"),), ())

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "inventory_cli_runs", inventory)
    monkeypatch.setattr(cli, "plan_cli_run_import", plan)
    args = cli.build_parser().parse_args(
        [
            "cli-runs",
            str(tmp_path / "catalog"),
            "--jobs-root",
            str(tmp_path / "jobs"),
            "--report",
            str(tmp_path / "report.json"),
        ]
    )

    assert await cli._run_cli_runs(args) == 1


async def test_race_recovery_does_not_converge_when_every_task_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With nothing to import, an integrity error is real: reported, not converged."""
    assert await _race_with_skipped(tmp_path, monkeypatch, skipped=3) == 1
    [report] = json.loads((tmp_path / "report.json").read_text())["datasets"]
    assert [issue["code"] for issue in report["quarantined"]] == ["import_error"]


async def test_unrelated_integrity_error_is_reported_not_raised_by_race_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _dataset("example/a")
    target = DatasetPublicationTarget(
        "example/a", UUID("11111111-1111-4111-8111-111111111111")
    )

    @asynccontextmanager
    async def scope():
        yield object()

    async def candidates(session) -> tuple[DatasetPublicationTarget, ...]:
        return (target,)

    def inventory(*args: object, **kwargs: object) -> CliRunInventory:
        return CliRunInventory((dataset,), ())

    async def apply(*args: object, **kwargs: object):
        raise sa.exc.IntegrityError("INSERT", {}, RuntimeError("schema defect"))

    async def plan(session, selected, actor):
        return _report(selected.catalog_dataset_id, dry_run=True)

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "list_cli_run_followup_candidates", candidates)
    monkeypatch.setattr(cli, "inventory_cli_runs", inventory)
    monkeypatch.setattr(cli, "_cli_run_principal", lambda user_id: _admin())
    monkeypatch.setattr(cli, "_ensure_user", lambda session, user_id: _admin())
    monkeypatch.setattr(cli, "apply_cli_run_import", apply)
    monkeypatch.setattr(cli, "plan_cli_run_import", plan)
    report_path = tmp_path / "report.json"
    args = cli.build_parser().parse_args(
        [
            "cli-runs",
            str(tmp_path / "catalog"),
            "--jobs-root",
            str(tmp_path / "jobs"),
            "--follow-up",
            "--apply",
            "--concurrency",
            "4",
            "--report",
            str(report_path),
        ]
    )

    assert await cli._run_cli_runs(args) == 1
    [report] = json.loads(report_path.read_text())["datasets"]
    [issue] = report["quarantined"]
    assert issue["code"] == "import_error"
    assert "IntegrityError" in issue["detail"]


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
    """Apply uses one transaction per dataset."""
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

    async def apply(
        session,
        selected,
        actor,
        *,
        storage,
        snapshot_root: Path,
        **limits: int,
    ):
        """Record the call and report one import."""
        assert limits
        assert storage is not None
        assert snapshot_root.name == "trial-artifacts"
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


async def test_apply_reports_one_artifact_failure_without_aborting_other_datasets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apply reports one artifact failure without aborting other datasets."""
    datasets = (_dataset("example/broken"), _dataset("example/complete"))

    monkeypatch.setattr(
        cli,
        "inventory_cli_runs",
        lambda *args, **kwargs: CliRunInventory(datasets, ()),
    )
    monkeypatch.setattr(cli, "_cli_run_principal", lambda user_id: _admin())

    @asynccontextmanager
    async def scope():
        yield object()

    async def apply(
        session,
        selected,
        actor,
        *,
        storage,
        snapshot_root: Path,
        **limits: int,
    ):
        """Record the call and report one import."""
        assert limits
        if selected.catalog_dataset_id == "example/broken":
            raise CliRunArtifactError("artifact copy refused a symlink")
        return _report(selected.catalog_dataset_id, dry_run=False)

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_ensure_user", lambda session, user_id: _admin())
    monkeypatch.setattr(cli, "apply_cli_run_import", apply)
    monkeypatch.setattr(cli, "build_object_storage", lambda settings: object())
    args = cli.build_parser().parse_args(
        [
            "cli-runs",
            str(tmp_path / "catalog"),
            "--jobs-root",
            str(tmp_path / "jobs"),
            "--report",
            str(tmp_path / "report.json"),
            "--apply",
            "--concurrency",
            "2",
        ]
    )

    assert await cli._run_cli_runs(args) == 1
    document = json.loads((tmp_path / "report.json").read_text())
    assert [item["catalog_dataset_id"] for item in document["datasets"]] == [
        "example/broken",
        "example/complete",
    ]
    assert document["datasets"][0]["quarantined"] == [
        {
            "artifact_ref": None,
            "code": "artifact_error",
            "detail": "artifact copy refused a symlink",
        }
    ]
    assert document["datasets"][1]["created_runs"] == 3


async def test_apply_preserves_asyncio_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cli,
        "inventory_cli_runs",
        lambda *args, **kwargs: CliRunInventory((_dataset(),), ()),
    )
    monkeypatch.setattr(cli, "_cli_run_principal", lambda user_id: _admin())

    @asynccontextmanager
    async def scope():
        yield object()

    async def apply(*args: object, **kwargs: object) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_ensure_user", lambda session, user_id: _admin())
    monkeypatch.setattr(cli, "apply_cli_run_import", apply)
    monkeypatch.setattr(cli, "build_object_storage", lambda settings: object())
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

    with pytest.raises(asyncio.CancelledError):
        await cli._run_cli_runs(args)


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


async def test_dataset_and_publication_selection_are_mutually_exclusive(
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
            "--dataset",
            "example/benchmark",
            "--publication-id",
            "example/benchmark=11111111-1111-4111-8111-111111111111",
            "--report",
            str(tmp_path / "report.json"),
        ]
    )

    assert await cli._run_cli_runs(args) == 2


@pytest.mark.parametrize(
    "policy,expected",
    [
        (None, "full"),
        ("full", "full"),
        ("numeric-grading-v1", "numeric-grading-v1"),
    ],
)
async def test_existing_publication_evidence_option_is_explicit_and_reported(
    tmp_path, monkeypatch, policy, expected
):
    reached = {}

    def inventory(*args, **kwargs):
        reached.update(kwargs)
        return CliRunInventory((_dataset(),), ())

    async def plan(session, dataset, principal, **kwargs):
        reached["policy_kwargs"] = kwargs
        return _report(dataset.catalog_dataset_id, dry_run=True)

    monkeypatch.setattr(cli, "plan_cli_run_import", plan)

    @asynccontextmanager
    async def scope():
        yield object()

    monkeypatch.setattr(cli, "inventory_cli_runs", inventory)
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_cli_run_principal", lambda user_id: _admin())
    report = tmp_path / "report.json"
    args = cli.build_parser().parse_args(
        [
            "cli-runs",
            str(tmp_path),
            "--jobs-root",
            str(tmp_path),
            "--publication-id",
            "example/benchmark=11111111-1111-4111-8111-111111111111",
            "--run-id",
            "example/benchmark=accepted-run",
            "--existing-publication-evidence",
            "--report",
            str(report),
        ]
    )
    if policy is not None:
        args.evidence_policy = policy
    assert await cli._run_cli_runs(args) == 0
    assert reached["existing_publication_evidence"] is True
    assert reached["run_ids"] == {"example/benchmark": "accepted-run"}
    assert json.loads(report.read_text())["existing_publication_evidence"] is True
    assert json.loads(report.read_text())["evidence_policy"] == expected

    assert reached["policy_kwargs"] == (
        {} if policy is None else {"evidence_policy": expected}
    )


async def test_existing_publication_evidence_without_target_stops_before_inventory(
    tmp_path, monkeypatch
):
    def refuse(*args, **kwargs):
        raise AssertionError("must reject before inventory")

    monkeypatch.setattr(cli, "inventory_cli_runs", refuse)
    args = cli.build_parser().parse_args(
        [
            "cli-runs",
            str(tmp_path),
            "--jobs-root",
            str(tmp_path),
            "--existing-publication-evidence",
            "--report",
            str(tmp_path / "report.json"),
        ]
    )
    assert await cli._run_cli_runs(args) == 2


async def test_one_dataset_failing_mid_batch_does_not_stop_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A storage error in one dataset is a coded issue; the rest import and report."""

    @asynccontextmanager
    async def scope():
        """One shared fake session scope."""
        yield object()

    def inventory(*args: object, **kwargs: object) -> CliRunInventory:
        """Two datasets, the first of which will fail."""
        return CliRunInventory((_dataset("example/a"), _dataset("example/b")), ())

    async def apply(session, dataset, actor, **kwargs: object):
        """Fail the first dataset the way a missing storage object does."""
        if dataset.catalog_dataset_id == "example/a":
            raise FileNotFoundError("no object for sha256:" + "e" * 64)
        return _report(dataset.catalog_dataset_id, dry_run=False)

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "inventory_cli_runs", inventory)
    monkeypatch.setattr(cli, "_cli_run_principal", lambda user_id: _admin())
    monkeypatch.setattr(cli, "_ensure_user", lambda session, user_id: _admin())
    monkeypatch.setattr(cli, "apply_cli_run_import", apply)
    report_path = tmp_path / "report.json"
    args = cli.build_parser().parse_args(
        [
            "cli-runs",
            str(tmp_path / "catalog"),
            "--jobs-root",
            str(tmp_path / "jobs"),
            "--apply",
            "--report",
            str(report_path),
        ]
    )

    assert await cli._run_cli_runs(args) == 1
    by_id = {
        report["catalog_dataset_id"]: report
        for report in json.loads(report_path.read_text())["datasets"]
    }
    [issue] = by_id["example/a"]["quarantined"]
    assert issue["code"] == "import_error"
    assert issue["detail"].startswith("FileNotFoundError: no object for sha256:")
    assert by_id["example/b"]["created_runs"] == 3
    assert by_id["example/b"]["quarantined"] == []


async def test_dry_run_failure_in_one_dataset_still_plans_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A planning error is a coded issue for that dataset and the report is written."""

    @asynccontextmanager
    async def scope():
        """One shared fake session scope."""
        yield object()

    def inventory(*args: object, **kwargs: object) -> CliRunInventory:
        """Two datasets, the first of which fails to plan."""
        return CliRunInventory((_dataset("example/a"), _dataset("example/b")), ())

    async def plan(session, selected, actor, **kwargs: object):
        """Fail the first dataset like a database error would."""
        if selected.catalog_dataset_id == "example/a":
            raise RuntimeError("database went away")
        return _report(selected.catalog_dataset_id, dry_run=True)

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "inventory_cli_runs", inventory)
    monkeypatch.setattr(cli, "_cli_run_principal", lambda user_id: _admin())
    monkeypatch.setattr(cli, "plan_cli_run_import", plan)
    report_path = tmp_path / "report.json"
    args = cli.build_parser().parse_args(
        [
            "cli-runs",
            str(tmp_path / "catalog"),
            "--jobs-root",
            str(tmp_path / "jobs"),
            "--report",
            str(report_path),
        ]
    )

    assert await cli._run_cli_runs(args) == 1
    by_id = {
        report["catalog_dataset_id"]: report
        for report in json.loads(report_path.read_text())["datasets"]
    }
    [issue] = by_id["example/a"]["quarantined"]
    assert issue["code"] == "import_error"
    assert issue["detail"] == "RuntimeError: database went away"
    assert by_id["example/b"]["would_create_runs"] == 3


async def test_dry_run_session_close_failure_leaves_one_failed_report_and_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A database error on closing the session never leaves a planned report too."""

    @asynccontextmanager
    async def scope():
        """A session whose close fails."""
        yield object()
        raise RuntimeError("close failed")

    def inventory(*args: object, **kwargs: object) -> CliRunInventory:
        """One dataset."""
        return CliRunInventory((_dataset("example/a"),), ())

    async def plan(session, selected, actor, **kwargs: object):
        """Plan successfully."""
        return _report(selected.catalog_dataset_id, dry_run=True)

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "inventory_cli_runs", inventory)
    monkeypatch.setattr(cli, "_cli_run_principal", lambda user_id: _admin())
    monkeypatch.setattr(cli, "plan_cli_run_import", plan)
    report_path = tmp_path / "report.json"
    args = cli.build_parser().parse_args(
        [
            "cli-runs",
            str(tmp_path / "catalog"),
            "--jobs-root",
            str(tmp_path / "jobs"),
            "--report",
            str(report_path),
        ]
    )

    with caplog.at_level("ERROR"):
        assert await cli._run_cli_runs(args) == 1

    [report] = json.loads(report_path.read_text())["datasets"]
    assert [issue["code"] for issue in report["quarantined"]] == ["import_error"]
    assert "close failed" in caplog.text and "Traceback" in caplog.text
