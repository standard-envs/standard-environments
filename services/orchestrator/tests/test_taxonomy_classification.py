from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ge_core.task_taxonomy import (
    AxisDecision,
    ClassificationError,
    ClassifierResponse,
    PrimaryChoice,
    SecondaryScore,
    TaxonomyAxis,
)
from ge_orchestrator.dataset_activities import DatasetActivities
from ge_orchestrator.dataset_workflow import DatasetWorkflowInput
from ge_orchestrator.taxonomy_classification import (
    FALLBACK_MODEL,
    JEV_MODEL,
    TaxonomyClassificationRefused,
    build_report,
    read_report,
    require_report_matches_manifest,
    write_report,
)


class FakeClassifier:
    def __init__(self, response: ClassifierResponse) -> None:
        self.response = response
        self.calls = 0

    async def classify(self, request):
        self.calls += 1
        return self.response


def _accepted_response() -> ClassifierResponse:
    return ClassifierResponse(
        decisions=(
            AxisDecision(
                TaxonomyAxis.DOMAIN,
                primary=PrimaryChoice("business_operations", 0.98),
                secondary=(SecondaryScore("software_computing", 0.10),),
            ),
            AxisDecision(
                TaxonomyAxis.CAPABILITY,
                primary=PrimaryChoice("workflow_execution", 0.97),
                secondary=(SecondaryScore("tool_api_use", 0.93),),
            ),
            AxisDecision(
                TaxonomyAxis.ENVIRONMENT,
                secondary=(SecondaryScore("web_browser", 0.96),),
            ),
        )
    )


def _manifest() -> dict[str, object]:
    task = {
        "source_task_id": "incident-1",
        "harbor_name": "enterpriseops/incident-1",
        "bundle_path": "tasks/incident-1",
        "app_identities": ["servicenow"],
        "topology": {
            "environment_type": "non_docker",
            "verifier_environment_mode": "separate",
            "step_count": 3,
            "dimensions": ["resolution"],
        },
    }
    duplicate = dict(task)
    duplicate.update(
        source_task_id="incident-2",
        harbor_name="enterpriseops/incident-2",
        bundle_path="tasks/incident-2",
    )
    return {
        "dataset": {
            "name": "enterpriseops/enterpriseops",
            "version": "1.0.0",
            "description": "Operational browser workflows.",
        },
        "tasks": [task, duplicate],
    }


def _write_bundles(root: Path) -> None:
    for task_id in ("incident-1", "incident-2"):
        bundle = root / "tasks" / task_id
        bundle.mkdir(parents=True)
        (bundle / "instruction.md").write_text("Resolve the assigned incident.")
        (bundle / "README.md").write_text("Use the service management browser.")
        (bundle / "task.toml").write_text(
            '[environment]\nsubtype = "browser"\ninteractive = true\n'
        )


@pytest.mark.asyncio
async def test_report_deduplicates_identical_evidence_and_round_trips(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    primary = FakeClassifier(_accepted_response())
    fallback = FakeClassifier(ClassifierResponse(error=ClassificationError.SCHEMA))

    report = await build_report(tmp_path, _manifest(), primary, fallback)

    assert primary.calls == 1
    assert fallback.calls == 0
    assert len(report.tasks) == 2
    assert report.tasks[0].evidence_digest == report.tasks[1].evidence_digest
    assert report.tasks[0].resolved_model == JEV_MODEL
    path = tmp_path / "taxonomy-classification.v1.json"
    write_report(path, report)
    loaded = read_report(path)
    require_report_matches_manifest(loaded, _manifest())
    assert loaded == report
    assert path.read_bytes() == report.report_bytes


@pytest.mark.asyncio
async def test_report_uses_structured_fallback_for_transport_failure(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    primary = FakeClassifier(ClassifierResponse(error=ClassificationError.TRANSPORT))
    fallback = FakeClassifier(_accepted_response())

    report = await build_report(tmp_path, _manifest(), primary, fallback)

    assert primary.calls == 1
    assert fallback.calls == 1
    assert report.tasks[0].fallback_reason == "transport_error"
    assert report.tasks[0].resolved_model == FALLBACK_MODEL


@pytest.mark.asyncio
async def test_report_refuses_when_both_classifiers_are_unresolved(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    failed = ClassifierResponse(error=ClassificationError.SCHEMA)

    with pytest.raises(TaxonomyClassificationRefused) as caught:
        await build_report(
            tmp_path,
            _manifest(),
            FakeClassifier(failed),
            FakeClassifier(failed),
        )

    assert caught.value.code == "taxonomy_classification_unresolved"


def test_report_reader_rejects_noncanonical_or_open_vocabulary_data(
    tmp_path: Path,
) -> None:
    path = tmp_path / "taxonomy-classification.v1.json"
    path.write_text(json.dumps({"format_version": "invented"}))

    with pytest.raises(TaxonomyClassificationRefused) as caught:
        read_report(path)

    assert caught.value.code == "taxonomy_report_invalid"


@pytest.mark.asyncio
async def test_activity_persists_and_reuses_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_bundles(tmp_path)
    manifest = _manifest()
    (tmp_path / "harbor-dataset-manifest.v1.json").write_text(json.dumps(manifest))
    primary = FakeClassifier(_accepted_response())
    fallback = FakeClassifier(ClassifierResponse(error=ClassificationError.SCHEMA))
    activities = DatasetActivities(
        SimpleNamespace(taxonomy_openrouter_api_key=None),
        taxonomy_primary=primary,
        taxonomy_fallback=fallback,
    )
    updates: list[dict[str, object]] = []

    async def context(request):
        return SimpleNamespace(envelope_root=tmp_path)

    async def update(run_id, **values):
        updates.append(values)

    monkeypatch.setattr(activities, "_context", context)
    monkeypatch.setattr(activities, "_update", update)
    request = DatasetWorkflowInput(
        run_id=str(uuid4()),
        definition_id=str(uuid4()),
    )

    first = await activities.classify(request)
    second = await activities.classify(request)

    assert first == second
    assert first.task_total == 2
    assert primary.calls == 1
    assert updates[-1] == {
        "stage": "classify",
        "taxonomy_report_digest": first.report_digest,
        "classification_total": 2,
        "classification_unresolved_total": 0,
    }
