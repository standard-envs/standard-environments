"""Read-only inventory of accepted historical CLI run evidence."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from ge_api.services.cli_run_artifacts import (
    DatasetPublicationTarget,
    inventory_cli_runs,
)


def _catalog(root: Path, *, readiness: str = "runnable") -> Path:
    catalog_root = root / "catalog"
    dataset_root = catalog_root / "example"
    dataset_root.mkdir(parents=True)
    (catalog_root / "catalog.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "datasets": [
                    {
                        "apps": [],
                        "family": "example",
                        "id": "example/benchmark",
                        "images": [],
                        "manifest_path": "example/tasks/dataset.toml",
                        "path": "example",
                        "readiness": readiness,
                        "source": {"id": "example/source", "revision": "v1"},
                        "task_count": 3,
                        "task_index": "example/task-index.json",
                        "tasks_path": "example/tasks",
                    }
                ],
            }
        )
    )
    return catalog_root


def _lock(task_name: str, marker: str) -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "task": {
            "name": task_name,
            "type": "local",
            "digest": f"sha256:{marker * 64}",
        },
    }


def _job_result(job_id: UUID, count: int) -> dict[str, object]:
    return {
        "id": str(job_id),
        "n_total_trials": count,
        "stats": {
            "n_completed_trials": count,
            "n_errored_trials": 0,
            "n_running_trials": 0,
            "n_pending_trials": 0,
            "n_cancelled_trials": 0,
            "n_retries": 0,
        },
    }


def _write_trial(
    job_dir: Path,
    *,
    trial_id: UUID,
    trial_name: str,
    task_name: str,
    marker: str,
) -> None:
    trial_dir = job_dir / trial_name
    trial_dir.mkdir(parents=True)
    (trial_dir / "result.json").write_text(
        json.dumps(
            {
                "id": str(trial_id),
                "task_name": task_name,
                "trial_name": trial_name,
                "agent_info": {
                    "name": "codex",
                    "model_info": {"name": "gpt-5.5", "provider": "openai"},
                },
                "verifier_result": {"rewards": {"reward": 1.0}},
                "exception_info": None,
            }
        )
    )
    (trial_dir / "lock.json").write_text(json.dumps(_lock(task_name, marker)))


def _accepted_evidence(root: Path) -> tuple[Path, Path, list[UUID], str]:
    catalog_root = _catalog(root)
    jobs_root = root / "jobs"
    source_ref = "jobs/example/source/run-1"
    analysis_ref = "jobs/example/analyze/run-1"
    source_dir = jobs_root / "example/source/run-1"
    analysis_dir = jobs_root / "example/analyze/run-1"
    source_dir.mkdir(parents=True)
    analysis_dir.mkdir(parents=True)

    source_job_id = uuid4()
    analysis_job_id = uuid4()
    source_trials: list[UUID] = []
    analysis_results: list[dict[str, object]] = []
    for ordinal, marker in enumerate(("a", "b", "c")):
        source_trial_id = uuid4()
        source_trials.append(source_trial_id)
        source_trial_name = f"task-{marker}__trial"
        task_name = f"example/task-{marker}"
        _write_trial(
            source_dir,
            trial_id=source_trial_id,
            trial_name=source_trial_name,
            task_name=task_name,
            marker=marker,
        )
        report = {
            "trial_name": source_trial_name,
            "summary": f"analysis {marker}",
            "checks": {
                "reward_hacking": {
                    "outcome": "pass",
                    "explanation": "legitimate work",
                }
            },
        }
        (source_dir / source_trial_name / "analysis.json").write_text(
            json.dumps(report)
        )
        analysis_results.append(report)

        analysis_trial_name = f"analysis-{ordinal}"
        _write_trial(
            analysis_dir,
            trial_id=uuid4(),
            trial_name=analysis_trial_name,
            task_name=f"analyze-{source_trial_name}",
            marker=str(ordinal + 1),
        )
        artifact = analysis_dir / analysis_trial_name / "artifacts/analysis.json"
        artifact.parent.mkdir(parents=True)
        artifact.write_text(
            json.dumps(
                {key: value for key, value in report.items() if key != "trial_name"}
            )
        )

    (source_dir / "result.json").write_text(json.dumps(_job_result(source_job_id, 3)))
    (analysis_dir / "result.json").write_text(
        json.dumps(_job_result(analysis_job_id, 3))
    )
    (analysis_dir / "analysis.json").write_text(
        json.dumps({"results": analysis_results})
    )
    verification = {
        "schema_version": 2,
        "runs": [
            {
                "run_id": "accepted-run",
                "kind": "real_agent",
                "job": source_ref,
                "analyze_job": analysis_ref,
                "trials": [
                    {"trial_name": f"task-{marker}__trial", "task_id": f"task-{marker}"}
                    for marker in ("a", "b", "c")
                ],
            }
        ],
    }
    (catalog_root / "example/verification.json").write_text(json.dumps(verification))
    return catalog_root, jobs_root, source_trials, source_ref


def test_inventory_pairs_three_exact_source_and_analysis_trials(tmp_path: Path) -> None:
    catalog_root, jobs_root, source_trial_ids, _ = _accepted_evidence(tmp_path)

    inventory = inventory_cli_runs(
        catalog_root,
        jobs_root,
        dataset_ids=("example/benchmark",),
        run_ids={},
    )

    assert len(inventory.datasets) == 1
    dataset = inventory.datasets[0]
    assert dataset.catalog_dataset_id == "example/benchmark"
    assert dataset.verification_run_id == "accepted-run"
    assert [trial.source_trial_id for trial in dataset.trials] == source_trial_ids
    assert [trial.task_name for trial in dataset.trials] == [
        "example/task-a",
        "example/task-b",
        "example/task-c",
    ]
    assert [trial.source_task_id_hint for trial in dataset.trials] == [
        "task-a",
        "task-b",
        "task-c",
    ]
    assert [trial.analysis.target_trial_name for trial in dataset.trials] == [
        trial.trial_name for trial in dataset.trials
    ]
    assert all(trial.job_digest.startswith("sha256:") for trial in dataset.trials)
    assert all(trial.source_job_dir.is_dir() for trial in dataset.trials)
    assert all(trial.source_trial_dir.is_dir() for trial in dataset.trials)
    assert all(trial.analysis.source_job_dir.is_dir() for trial in dataset.trials)
    assert all(trial.analysis.source_trial_dir.is_dir() for trial in dataset.trials)
    assert all(
        trial.analysis.report_digest.startswith("sha256:") for trial in dataset.trials
    )
    assert inventory.issues == ()


def test_dataset_root_slug_can_select_catalog_dataset(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)

    inventory = inventory_cli_runs(catalog_root, jobs_root, dataset_ids=("example",))

    assert [dataset.catalog_dataset_id for dataset in inventory.datasets] == [
        "example/benchmark"
    ]
    assert inventory.issues == ()


def test_inventory_preserves_each_exact_publication_target(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    first = uuid4()
    second = uuid4()

    inventory = inventory_cli_runs(
        catalog_root,
        jobs_root,
        publication_targets=(
            DatasetPublicationTarget("example/benchmark", first),
            DatasetPublicationTarget("example/benchmark", second),
        ),
    )

    assert [dataset.publication_dataset_id for dataset in inventory.datasets] == [
        first,
        second,
    ]
    assert inventory.issues == ()


def test_two_exact_runs_require_explicit_run_selection(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, source_ref = _accepted_evidence(tmp_path)
    path = catalog_root / "example/verification.json"
    verification = json.loads(path.read_text())
    duplicate = dict(verification["runs"][0], run_id="another-run", job=source_ref)
    verification["runs"].append(duplicate)
    path.write_text(json.dumps(verification))

    ambiguous = inventory_cli_runs(catalog_root, jobs_root)
    selected = inventory_cli_runs(
        catalog_root,
        jobs_root,
        run_ids={"example/benchmark": "accepted-run"},
    )

    assert ambiguous.datasets == ()
    assert [issue.code for issue in ambiguous.issues] == ["run_selection_ambiguous"]
    assert len(selected.datasets) == 1


def test_explicit_analyze_jobs_list_is_accepted(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    path = catalog_root / "example/verification.json"
    verification = json.loads(path.read_text())
    run = verification["runs"][0]
    run["analyze_jobs"] = [run.pop("analyze_job")]
    path.write_text(json.dumps(verification))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert len(dataset.trials) == 3
    assert inventory.issues == ()


@pytest.mark.parametrize(
    "job_ref",
    ["newest under jobs/example/source", "../outside", "/tmp/outside"],
)
def test_non_exact_or_escaping_job_references_are_refused(
    tmp_path: Path, job_ref: str
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    path = catalog_root / "example/verification.json"
    verification = json.loads(path.read_text())
    verification["runs"][0]["job"] = job_ref
    path.write_text(json.dumps(verification))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    assert [issue.code for issue in inventory.issues] == ["run_evidence_invalid"]


def test_analysis_naming_another_source_trial_is_quarantined(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    sidecar = jobs_root / "example/source/run-1/task-a__trial/analysis.json"
    report = json.loads(sidecar.read_text())
    report["trial_name"] = "task-b__trial"
    sidecar.write_text(json.dumps(report))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert len(dataset.trials) == 2
    assert {trial.trial_name for trial in dataset.trials} == {
        "task-b__trial",
        "task-c__trial",
    }
    assert [issue.code for issue in inventory.issues] == ["analysis_target_mismatch"]


def test_blocked_catalog_entry_is_not_eligible(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    catalog = json.loads((catalog_root / "catalog.json").read_text())
    catalog["datasets"][0]["readiness"] = "blocked"
    (catalog_root / "catalog.json").write_text(json.dumps(catalog))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    assert [issue.code for issue in inventory.issues] == ["dataset_blocked"]


def test_unreadable_source_trial_never_becomes_a_candidate(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    bad = jobs_root / "example/source/run-1/task-b__trial/result.json"
    bad.write_text("{not json")

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert [trial.trial_name for trial in dataset.trials] == [
        "task-a__trial",
        "task-c__trial",
    ]
    assert [issue.code for issue in inventory.issues] == ["source_trial_unreadable"]


def test_inventory_executes_no_subprocesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError((args, kwargs))

    monkeypatch.setattr(subprocess, "run", forbidden)

    assert len(inventory_cli_runs(catalog_root, jobs_root).datasets) == 1
