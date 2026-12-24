from __future__ import annotations

import asyncio
import gc
import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from temporalio.exceptions import ApplicationError

import ge_orchestrator.dataset_activities as activities_module
import ge_orchestrator.taxonomy_classification as taxonomy_module
from ge_api.services.harbor_dataset_import import (
    ConversionRecord,
    DatasetRecord,
    SourceRevision,
    TaskRecord,
    TaskResources,
    TopologyRecord,
    ValidationRecord,
    taxonomy_evidence_expectation,
)
from ge_api.settings import ApiSettings
from ge_core.adapters.openrouter_taxonomy import (
    TAXONOMY_REQUEST_ATTEMPTS,
    InFlightLimiter,
)
from ge_core.adapters.subscription_taxonomy import SubscriptionTaxonomyClassifier
from ge_core.task_taxonomy import (
    TAXONOMY_CONFIDENCE_BAR,
    TAXONOMY_REGISTRY,
    AxisDecision,
    ClassificationError,
    ClassifierResponse,
    ClassifierUsage,
    PrimaryChoice,
    SecondaryScore,
    TaxonomyAxis,
)
from ge_core.taxonomy_report import TaxonomyReportInvalid, taxonomy_report_from_document
from ge_orchestrator.dataset_activities import DatasetActivities
from ge_orchestrator.dataset_workflow import DatasetWorkflowInput
from ge_orchestrator.taxonomy_classification import (
    FALLBACK_MODEL,
    JEV_MODEL,
    PROGRESS_NAME,
    REPORT_NAME,
    ClassificationTally,
    TaxonomyClassificationRefused,
    TaxonomyClassificationRetryable,
    TaxonomyReport,
    build_report,
    cache_path,
    evidence_digest,
    evidence_from_task,
    read_progress,
    read_progress_results,
    read_report,
    require_report_matches_manifest,
    write_progress,
    write_progress_results,
    write_report,
)


def _settings(bar: float = TAXONOMY_CONFIDENCE_BAR) -> SimpleNamespace:
    return SimpleNamespace(
        taxonomy_openrouter_api_key=None,
        taxonomy_gateway_url=None,
        taxonomy_gateway_key=None,
        taxonomy_primary_confidence_bar=bar,
        taxonomy_fallback_transport="openrouter",
    )


class FakeClassifier:
    def __init__(self, response: ClassifierResponse) -> None:
        self.response = response
        self.calls = 0

    async def classify(self, request):
        self.calls += 1
        return self.response


class RoutingClassifier:
    def __init__(self, responses: dict[str, ClassifierResponse]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    async def classify(self, request):
        self.calls.append(request.task_id)
        return self.responses[request.task_id]


def _retrying_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[DatasetActivities, RoutingClassifier, DatasetWorkflowInput]:
    _write_bundles(tmp_path)
    (tmp_path / "harbor-dataset-manifest.v1.json").write_text(json.dumps(_manifest()))
    monkeypatch.setattr(taxonomy_module, "_CLASSIFICATION_CONCURRENCY", 1)
    primary = RoutingClassifier(
        {
            "incident-1": _accepted_response(),
            "incident-2": ClassifierResponse(error=ClassificationError.RATE_LIMIT),
        }
    )
    activities = DatasetActivities(
        _settings(),
        taxonomy_primary=primary,
        taxonomy_fallback=FakeClassifier(_accepted_response()),
    )

    async def context(request):
        return SimpleNamespace(
            envelope_root=tmp_path, taxonomy_cache_root=tmp_path / "taxonomy-cache"
        )

    async def update(run_id, **values):
        return None

    monkeypatch.setattr(activities, "_context", context)
    monkeypatch.setattr(activities, "_update", update)
    request = DatasetWorkflowInput(
        run_id=str(uuid4()), definition_id=str(uuid4()), taxonomy_task_budget=2
    )
    return activities, primary, request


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
async def test_report_keeps_model_visible_titles_distinct_and_round_trips(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    primary = FakeClassifier(_accepted_response())
    fallback = FakeClassifier(ClassifierResponse(error=ClassificationError.SCHEMA))

    report = await build_report(tmp_path, _manifest(), primary, fallback)

    assert primary.calls == 2
    assert fallback.calls == 0
    assert len(report.tasks) == 2
    assert report.tasks[0].evidence_digest != report.tasks[1].evidence_digest
    assert report.tasks[0].resolved_model == JEV_MODEL
    path = tmp_path / "taxonomy-classification.v1.json"
    write_report(path, report)
    loaded = read_report(path)
    require_report_matches_manifest(loaded, _manifest())
    assert loaded == report
    assert path.read_bytes() == report.report_bytes


@pytest.mark.asyncio
async def test_report_refuses_a_task_without_instructions(tmp_path: Path) -> None:
    _write_bundles(tmp_path)
    (tmp_path / "tasks" / "incident-1" / "instruction.md").unlink()

    with pytest.raises(TaxonomyClassificationRefused) as caught:
        await build_report(
            tmp_path,
            _manifest(),
            FakeClassifier(_accepted_response()),
            FakeClassifier(ClassifierResponse(error=ClassificationError.SCHEMA)),
        )

    assert caught.value.code == "taxonomy_evidence_missing"


@pytest.mark.asyncio
async def test_report_classifies_oversized_instructions_from_a_bounded_prefix(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    for task_id in ("incident-1", "incident-2"):
        (tmp_path / "tasks" / task_id / "instruction.md").write_text("x" * 40_000)
    primary = FakeClassifier(_accepted_response())

    report = await build_report(
        tmp_path,
        _manifest(),
        primary,
        FakeClassifier(ClassifierResponse(error=ClassificationError.SCHEMA)),
    )

    assert len(report.tasks) == 2
    assert primary.calls == 2


@pytest.mark.asyncio
async def test_report_uses_structured_fallback_for_transport_failure(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    primary = FakeClassifier(ClassifierResponse(error=ClassificationError.TRANSPORT))
    fallback = FakeClassifier(_accepted_response())

    report = await build_report(tmp_path, _manifest(), primary, fallback)

    assert primary.calls == 2
    assert fallback.calls == 2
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
    assert caught.value.task_id in {"incident-1", "incident-2"}
    assert f"task {caught.value.task_id}" in str(caught.value)


@pytest.mark.asyncio
async def test_report_retries_when_both_classifiers_have_transport_failures(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    failed = ClassifierResponse(error=ClassificationError.TRANSPORT)

    with pytest.raises(TaxonomyClassificationRetryable):
        await build_report(
            tmp_path,
            _manifest(),
            FakeClassifier(failed),
            FakeClassifier(failed),
        )


@pytest.mark.asyncio
async def test_report_rate_limit_does_not_call_fallback(tmp_path: Path) -> None:
    _write_bundles(tmp_path)
    primary = FakeClassifier(
        ClassifierResponse(
            error=ClassificationError.RATE_LIMIT,
            retry_after_seconds=37,
        )
    )
    fallback = FakeClassifier(_accepted_response())

    with pytest.raises(TaxonomyClassificationRetryable) as caught:
        await build_report(tmp_path, _manifest(), primary, fallback)

    assert caught.value.code == "taxonomy_provider_rate_limited"
    assert caught.value.retry_after_seconds == 37
    assert fallback.calls == 0


@pytest.mark.asyncio
async def test_report_refuses_permanent_provider_error_without_fallback(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    primary = FakeClassifier(ClassifierResponse(error=ClassificationError.PERMANENT))
    fallback = FakeClassifier(_accepted_response())

    with pytest.raises(TaxonomyClassificationRefused) as caught:
        await build_report(tmp_path, _manifest(), primary, fallback)

    assert caught.value.code == "taxonomy_provider_rejected"
    assert fallback.calls == 0


@pytest.mark.asyncio
async def test_report_retries_when_fallback_transport_fails_after_schema_failure(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)

    with pytest.raises(TaxonomyClassificationRetryable):
        await build_report(
            tmp_path,
            _manifest(),
            FakeClassifier(ClassifierResponse(error=ClassificationError.SCHEMA)),
            FakeClassifier(ClassifierResponse(error=ClassificationError.TRANSPORT)),
        )


@pytest.mark.asyncio
async def test_report_prioritizes_retryable_error_from_a_mixed_batch(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    (tmp_path / "tasks" / "incident-2" / "README.md").write_text(
        "A distinct task so both outcomes share one batch."
    )
    primary = FakeClassifier(ClassifierResponse(error=ClassificationError.SCHEMA))
    fallback = RoutingClassifier(
        {
            "incident-1": ClassifierResponse(error=ClassificationError.SCHEMA),
            "incident-2": ClassifierResponse(error=ClassificationError.TRANSPORT),
        }
    )

    with pytest.raises(TaxonomyClassificationRetryable):
        await build_report(tmp_path, _manifest(), primary, fallback)


@pytest.mark.asyncio
async def test_report_prioritizes_permanent_error_from_a_mixed_batch(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    (tmp_path / "tasks" / "incident-2" / "README.md").write_text(
        "A distinct task so both outcomes share one batch."
    )
    primary = RoutingClassifier(
        {
            "incident-1": ClassifierResponse(error=ClassificationError.PERMANENT),
            "incident-2": ClassifierResponse(error=ClassificationError.RATE_LIMIT),
        }
    )

    with pytest.raises(TaxonomyClassificationRefused) as caught:
        await build_report(
            tmp_path,
            _manifest(),
            primary,
            FakeClassifier(_accepted_response()),
        )

    assert caught.value.code == "taxonomy_provider_rejected"


@pytest.mark.asyncio
async def test_report_accepts_non_utf8_readme_bytes(tmp_path: Path) -> None:
    _write_bundles(tmp_path)
    for task_id in ("incident-1", "incident-2"):
        (tmp_path / "tasks" / task_id / "README.md").write_bytes(b"guide:\xff\n")

    report = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_accepted_response()),
        FakeClassifier(ClassifierResponse(error=ClassificationError.SCHEMA)),
    )

    assert len(report.tasks) == 2


@pytest.mark.asyncio
async def test_report_releases_each_evidence_batch_before_extracting_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counters = {"alive": 0, "maximum": 0}

    class TrackedEvidence:
        def __init__(self, task_id: str) -> None:
            self.task_id = task_id
            self.title = f"example/{task_id}"
            counters["alive"] += 1
            counters["maximum"] = max(counters["maximum"], counters["alive"])

        def __del__(self) -> None:
            counters["alive"] -= 1

    def extract(root, dataset, task):
        del root, dataset
        return TrackedEvidence(task["source_task_id"])

    def digest(evidence):
        return f"sha256:{evidence.task_id:0>64}"

    async def run_inline(function, /, *args, **kwargs):
        """Run the extraction inline, with no worker thread."""
        return function(*args, **kwargs)

    # A worker thread keeps its result alive until its call returns, so the live count
    # would follow the scheduler; running it inline makes the count exact.
    monkeypatch.setattr(taxonomy_module, "evidence_from_task", extract)
    monkeypatch.setattr(taxonomy_module, "evidence_digest", digest)
    monkeypatch.setattr(taxonomy_module.asyncio, "to_thread", run_inline)
    manifest = {
        "dataset": {"name": "example/many"},
        "tasks": [
            {
                "source_task_id": str(index),
                "harbor_name": f"example/{index}",
                "bundle_path": f"tasks/{index}",
            }
            for index in range(24)
        ],
    }

    report = await build_report(
        tmp_path,
        manifest,
        FakeClassifier(_accepted_response()),
        FakeClassifier(ClassifierResponse(error=ClassificationError.SCHEMA)),
    )
    gc.collect()

    assert len(report.tasks) == 24
    assert counters["maximum"] <= taxonomy_module._CLASSIFICATION_CONCURRENCY


def test_report_reader_rejects_noncanonical_or_open_vocabulary_data(
    tmp_path: Path,
) -> None:
    path = tmp_path / "taxonomy-classification.v1.json"
    path.write_text(json.dumps({"format_version": "invented"}))

    with pytest.raises(TaxonomyClassificationRefused) as caught:
        read_report(path)

    assert caught.value.code == "taxonomy_report_invalid"


@pytest.mark.asyncio
async def test_report_reader_rejects_assignment_capacity_violation(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    report = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_accepted_response()),
        FakeClassifier(ClassifierResponse(error=ClassificationError.SCHEMA)),
    )
    document = report.document
    first = document["tasks"][0]
    first["assignments"].extend(
        [
            {
                "axis": "domain",
                "key": "engineering",
                "confidence": 0.99,
                "primary": False,
            },
            {
                "axis": "domain",
                "key": "mathematics",
                "confidence": 0.98,
                "primary": False,
            },
            {
                "axis": "domain",
                "key": "health_medicine",
                "confidence": 0.97,
                "primary": False,
            },
        ]
    )
    path = tmp_path / "taxonomy-classification.v1.json"
    path.write_bytes(
        json.dumps(document, separators=(",", ":"), sort_keys=True).encode() + b"\n"
    )

    with pytest.raises(TaxonomyClassificationRefused):
        read_report(path)


@pytest.mark.asyncio
async def test_failed_report_write_leaves_no_authoritative_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_bundles(tmp_path)
    report = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_accepted_response()),
        FakeClassifier(ClassifierResponse(error=ClassificationError.SCHEMA)),
    )
    path = tmp_path / "taxonomy-classification.v1.json"

    def fail_write(descriptor: int, data: object) -> int:
        raise OSError("injected write failure")

    monkeypatch.setattr(os, "write", fail_write)
    with pytest.raises(OSError, match="injected"):
        write_report(path, report)

    assert not path.exists()
    assert list(tmp_path.glob(".taxonomy-classification.v1.json.*.tmp")) == []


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
        _settings(),
        taxonomy_primary=primary,
        taxonomy_fallback=fallback,
    )
    updates: list[dict[str, object]] = []

    async def context(request):
        return SimpleNamespace(
            envelope_root=tmp_path, taxonomy_cache_root=tmp_path / "taxonomy-cache"
        )

    async def update(run_id, **values):
        updates.append(values)

    monkeypatch.setattr(activities, "_context", context)
    monkeypatch.setattr(activities, "_update", update)
    request = DatasetWorkflowInput(
        run_id=str(uuid4()),
        definition_id=str(uuid4()),
        taxonomy_task_budget=2,
    )

    first = await activities.classify(request)
    second = await activities.classify(request)

    assert first == second
    assert first.task_total == 2
    assert primary.calls == 2
    assert updates[-1] == {
        "stage": "classify",
        "taxonomy_report_digest": first.report_digest,
        "classification_total": 2,
        "classification_unresolved_total": 0,
    }


@pytest.mark.asyncio
async def test_activity_honors_provider_retry_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_bundles(tmp_path)
    (tmp_path / "harbor-dataset-manifest.v1.json").write_text(json.dumps(_manifest()))
    activities = DatasetActivities(
        _settings(),
        taxonomy_primary=FakeClassifier(
            ClassifierResponse(
                error=ClassificationError.RATE_LIMIT,
                retry_after_seconds=37,
            )
        ),
        taxonomy_fallback=FakeClassifier(_accepted_response()),
    )

    async def context(request):
        return SimpleNamespace(
            envelope_root=tmp_path, taxonomy_cache_root=tmp_path / "taxonomy-cache"
        )

    monkeypatch.setattr(activities, "_context", context)
    request = DatasetWorkflowInput(
        run_id=str(uuid4()),
        definition_id=str(uuid4()),
        taxonomy_task_budget=2,
    )

    with pytest.raises(ApplicationError) as caught:
        await activities.classify(request)

    assert caught.value.type == "taxonomy_provider_rate_limited"
    assert caught.value.next_retry_delay is not None
    assert caught.value.next_retry_delay.total_seconds() == 37


@pytest.mark.asyncio
async def test_activity_refuses_manifest_over_reserved_task_budget_before_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_bundles(tmp_path)
    (tmp_path / "harbor-dataset-manifest.v1.json").write_text(json.dumps(_manifest()))
    primary = FakeClassifier(_accepted_response())
    activities = DatasetActivities(
        _settings(),
        taxonomy_primary=primary,
        taxonomy_fallback=FakeClassifier(_accepted_response()),
    )

    async def context(request):
        return SimpleNamespace(
            envelope_root=tmp_path, taxonomy_cache_root=tmp_path / "taxonomy-cache"
        )

    monkeypatch.setattr(activities, "_context", context)
    request = DatasetWorkflowInput(
        run_id=str(uuid4()),
        definition_id=str(uuid4()),
        taxonomy_task_budget=1,
    )

    with pytest.raises(ApplicationError) as caught:
        await activities.classify(request)

    assert caught.value.type == "taxonomy_task_budget_exceeded"
    assert primary.calls == 0


@pytest.mark.asyncio
async def test_activity_classifies_under_a_budget_of_any_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    activities, primary, _ = _retrying_activity(tmp_path, monkeypatch)
    primary.responses["incident-2"] = _accepted_response()
    request = DatasetWorkflowInput(
        run_id=str(uuid4()),
        definition_id=str(uuid4()),
        taxonomy_task_budget=35_855,
    )

    result = await activities.classify(request)

    assert result.task_total == 2


@pytest.mark.asyncio
async def test_activity_reads_a_report_larger_than_the_fixed_bound_for_its_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_bundles(tmp_path)
    manifest = _manifest()
    (tmp_path / "harbor-dataset-manifest.v1.json").write_text(json.dumps(manifest))
    report = await build_report(
        tmp_path,
        manifest,
        FakeClassifier(_accepted_response()),
        FakeClassifier(_accepted_response()),
    )
    write_report(tmp_path / REPORT_NAME, report)
    # Stand-in for a >100k-task report against the fixed 128 MiB bound.
    monkeypatch.setattr(
        taxonomy_module, "_MAX_REPORT_BYTES", len(report.report_bytes) - 1
    )
    primary = FakeClassifier(_accepted_response())
    activities = DatasetActivities(
        _settings(),
        taxonomy_primary=primary,
        taxonomy_fallback=FakeClassifier(_accepted_response()),
    )

    async def context(request):
        return SimpleNamespace(
            envelope_root=tmp_path, taxonomy_cache_root=tmp_path / "taxonomy-cache"
        )

    async def update(run_id, **values):
        return None

    monkeypatch.setattr(activities, "_context", context)
    monkeypatch.setattr(activities, "_update", update)
    request = DatasetWorkflowInput(
        run_id=str(uuid4()), definition_id=str(uuid4()), taxonomy_task_budget=2
    )

    result = await activities.classify(request)

    assert result.report_digest == report.digest
    assert primary.calls == 0


@pytest.mark.asyncio
async def test_task_checkpoint_replaces_an_entry_from_an_older_classifier(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    report = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_accepted_response()),
        FakeClassifier(_accepted_response()),
    )
    progress = tmp_path / PROGRESS_NAME
    result = report.tasks[0]
    write_progress_results(progress, [result])
    (entry,) = progress.glob(".cache-*.json")
    older = json.loads(entry.read_bytes())
    older["classifier_version"] = "openrouter-jev-1.12"
    entry.write_text(json.dumps(older))
    assert read_progress_results(progress) == ()

    write_progress_results(progress, [result])

    assert read_progress_results(progress) == (result,)


@pytest.mark.asyncio
async def test_activity_applies_a_raised_bar_on_the_openrouter_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_bundles(tmp_path)
    (tmp_path / "harbor-dataset-manifest.v1.json").write_text(json.dumps(_manifest()))
    fallback = FakeClassifier(_accepted_response())
    monkeypatch.setattr(
        activities_module,
        "OpenRouterJevTaxonomyClassifier",
        lambda client, **kwargs: FakeClassifier(_weak_response(0.80)),
    )
    monkeypatch.setattr(
        activities_module,
        "OpenRouterStructuredTaxonomyClassifier",
        lambda client, **kwargs: fallback,
    )
    activities = DatasetActivities(
        SimpleNamespace(
            taxonomy_openrouter_api_key=SecretStr("taxonomy-key"),
            taxonomy_gateway_url=None,
            taxonomy_gateway_key=None,
            taxonomy_openrouter_max_in_flight=4,
            taxonomy_fallback_transport="openrouter",
            taxonomy_primary_confidence_bar=0.85,
        )
    )

    async def context(request):
        return SimpleNamespace(
            envelope_root=tmp_path, taxonomy_cache_root=tmp_path / "taxonomy-cache"
        )

    async def update(run_id, **values):
        return None

    monkeypatch.setattr(activities, "_context", context)
    monkeypatch.setattr(activities, "_update", update)
    request = DatasetWorkflowInput(
        run_id=str(uuid4()), definition_id=str(uuid4()), taxonomy_task_budget=2
    )

    await activities.classify(request)

    assert fallback.calls == 2


@pytest.mark.asyncio
async def test_activity_opts_its_openrouter_routes_into_request_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_bundles(tmp_path)
    (tmp_path / "harbor-dataset-manifest.v1.json").write_text(json.dumps(_manifest()))
    built: list[dict[str, object]] = []

    def route(client, **kwargs):
        built.append(kwargs)
        return FakeClassifier(_accepted_response())

    monkeypatch.setattr(activities_module, "OpenRouterJevTaxonomyClassifier", route)
    monkeypatch.setattr(
        activities_module, "OpenRouterStructuredTaxonomyClassifier", route
    )
    activities = DatasetActivities(
        SimpleNamespace(
            taxonomy_openrouter_api_key=SecretStr("taxonomy-key"),
            taxonomy_gateway_url=None,
            taxonomy_gateway_key=None,
            taxonomy_openrouter_max_in_flight=4,
            taxonomy_fallback_transport="openrouter",
            taxonomy_primary_confidence_bar=TAXONOMY_CONFIDENCE_BAR,
        )
    )

    async def context(request):
        return SimpleNamespace(
            envelope_root=tmp_path, taxonomy_cache_root=tmp_path / "taxonomy-cache"
        )

    async def update(run_id, **values):
        return None

    monkeypatch.setattr(activities, "_context", context)
    monkeypatch.setattr(activities, "_update", update)
    request = DatasetWorkflowInput(
        run_id=str(uuid4()), definition_id=str(uuid4()), taxonomy_task_budget=2
    )

    await activities.classify(request)

    assert [kwargs["max_attempts"] for kwargs in built] == [
        TAXONOMY_REQUEST_ATTEMPTS
    ] * 2


GATEWAY_URL = "https://gateway.example/k/main_open_router"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "key", "sent_key"),
    [
        (None, None, "taxonomy-key"),
        (GATEWAY_URL, SecretStr("ge-sk-id.secret"), "ge-sk-id.secret"),
    ],
)
async def test_activity_sends_both_paid_routes_where_its_settings_say(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    url: str | None,
    key: SecretStr | None,
    sent_key: str,
) -> None:
    """The gateway pair moves Jev and the chat fallback together, SE key and all."""
    _write_bundles(tmp_path)
    (tmp_path / "harbor-dataset-manifest.v1.json").write_text(json.dumps(_manifest()))
    built: list[dict[str, object]] = []

    def route(client, **kwargs):
        """Keep how each classifier was built."""
        built.append(kwargs)
        return FakeClassifier(_accepted_response())

    monkeypatch.setattr(activities_module, "OpenRouterJevTaxonomyClassifier", route)
    monkeypatch.setattr(
        activities_module, "OpenRouterStructuredTaxonomyClassifier", route
    )
    activities = DatasetActivities(
        SimpleNamespace(
            taxonomy_openrouter_api_key=SecretStr("taxonomy-key"),
            taxonomy_gateway_url=url,
            taxonomy_gateway_key=key,
            taxonomy_openrouter_max_in_flight=4,
            taxonomy_fallback_transport="openrouter",
            taxonomy_primary_confidence_bar=TAXONOMY_CONFIDENCE_BAR,
        )
    )

    async def context(request):
        """Point the stage at the test's envelope."""
        return SimpleNamespace(
            envelope_root=tmp_path, taxonomy_cache_root=tmp_path / "taxonomy-cache"
        )

    async def update(run_id, **values):
        """Leave the run row alone."""

    monkeypatch.setattr(activities, "_context", context)
    monkeypatch.setattr(activities, "_update", update)

    await activities.classify(
        DatasetWorkflowInput(
            run_id=str(uuid4()), definition_id=str(uuid4()), taxonomy_task_budget=2
        )
    )

    assert [(kwargs["api_key"], kwargs["gateway_url"]) for kwargs in built] == [
        (sent_key, url)
    ] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "key", "missing"),
    [
        (GATEWAY_URL, None, "GE_API_TAXONOMY_GATEWAY_KEY"),
        (GATEWAY_URL, SecretStr(""), "GE_API_TAXONOMY_GATEWAY_KEY"),
        (None, SecretStr("ge-sk-id.secret"), "GE_API_TAXONOMY_GATEWAY_URL"),
    ],
)
async def test_activity_names_the_missing_half_of_the_gateway_pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    url: str | None,
    key: SecretStr | None,
    missing: str,
) -> None:
    """Half a pair never falls back to the raw key: it calls nobody and says why."""
    _write_bundles(tmp_path)
    (tmp_path / "harbor-dataset-manifest.v1.json").write_text(json.dumps(_manifest()))
    settings = _settings()
    settings.taxonomy_openrouter_api_key = SecretStr("taxonomy-key")
    settings.taxonomy_gateway_url = url
    settings.taxonomy_gateway_key = key
    activities = DatasetActivities(settings)

    async def context(request):
        """Point the stage at the test's envelope."""
        return SimpleNamespace(
            envelope_root=tmp_path, taxonomy_cache_root=tmp_path / "taxonomy-cache"
        )

    def forbidden(*args: object, **kwargs: object) -> object:
        """No client may open on a half-set pair."""
        pytest.fail("a half-set gateway pair opened a client")

    monkeypatch.setattr(activities, "_context", context)
    monkeypatch.setattr(activities_module.httpx, "AsyncClient", forbidden)

    with pytest.raises(ApplicationError) as caught:
        await activities.classify(
            DatasetWorkflowInput(
                run_id=str(uuid4()), definition_id=str(uuid4()), taxonomy_task_budget=2
            )
        )

    assert caught.value.type == "taxonomy_classifier_not_configured"
    assert caught.value.non_retryable
    assert missing in caught.value.message
    assert "ge-sk-id.secret" not in caught.value.message
    assert not (tmp_path / REPORT_NAME).exists()


@pytest.mark.asyncio
async def test_activity_names_the_missing_key_when_no_classifier_is_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_bundles(tmp_path)
    (tmp_path / "harbor-dataset-manifest.v1.json").write_text(json.dumps(_manifest()))
    activities = DatasetActivities(_settings())

    async def context(request):
        return SimpleNamespace(
            envelope_root=tmp_path, taxonomy_cache_root=tmp_path / "taxonomy-cache"
        )

    monkeypatch.setattr(activities, "_context", context)
    request = DatasetWorkflowInput(
        run_id=str(uuid4()),
        definition_id=str(uuid4()),
        taxonomy_task_budget=2,
    )

    with pytest.raises(ApplicationError) as caught:
        await activities.classify(request)

    assert caught.value.type == "taxonomy_classifier_not_configured"
    assert caught.value.non_retryable
    assert "GE_API_TAXONOMY_OPENROUTER_API_KEY" in caught.value.message
    assert not (tmp_path / REPORT_NAME).exists()


@pytest.mark.asyncio
async def test_activity_resumes_completed_batches_after_rate_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    activities, primary, request = _retrying_activity(tmp_path, monkeypatch)
    primary.responses["incident-2"] = ClassifierResponse(
        error=ClassificationError.RATE_LIMIT,
        retry_after_seconds=1,
    )

    with pytest.raises(ApplicationError):
        await activities.classify(request)

    progress_path = tmp_path / PROGRESS_NAME
    assert read_progress(progress_path).tasks[0].source_task_id == "incident-1"
    assert len(read_report(next(progress_path.iterdir())).tasks) == 1
    primary.responses["incident-2"] = _accepted_response()

    result = await activities.classify(request)

    assert result.task_total == 2
    assert primary.calls == ["incident-1", "incident-2", "incident-2"]
    assert not progress_path.exists()


@pytest.mark.asyncio
async def test_activity_discards_progress_after_evidence_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    activities, primary, request = _retrying_activity(tmp_path, monkeypatch)

    with pytest.raises(ApplicationError):
        await activities.classify(request)

    (tmp_path / "tasks" / "incident-1" / "README.md").write_text(
        "The retained evidence changed between retry attempts."
    )
    primary.responses["incident-2"] = _accepted_response()

    result = await activities.classify(request)

    assert result.task_total == 2
    assert primary.calls == [
        "incident-1",
        "incident-2",
        "incident-1",
        "incident-2",
    ]
    assert not (tmp_path / PROGRESS_NAME).exists()


@pytest.mark.asyncio
async def test_progress_batches_are_append_only_and_assemble_in_order(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    report = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_accepted_response()),
        FakeClassifier(ClassifierResponse(error=ClassificationError.SCHEMA)),
    )
    progress_path = tmp_path / PROGRESS_NAME
    second = TaxonomyReport(
        taxonomy_version=report.taxonomy_version,
        classifier_version=report.classifier_version,
        tasks=report.tasks[1:],
    )
    first = TaxonomyReport(
        taxonomy_version=report.taxonomy_version,
        classifier_version=report.classifier_version,
        tasks=report.tasks[:1],
    )

    write_progress(progress_path, 1, second)
    write_progress(progress_path, 0, first)
    write_progress(progress_path, 0, first)

    resumed = read_progress(progress_path)
    assert resumed.tasks == report.tasks
    assert len(list(progress_path.glob("*.json"))) == 2


@pytest.mark.asyncio
async def test_activity_discards_progress_from_an_older_classifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    activities, primary, request = _retrying_activity(tmp_path, monkeypatch)

    with pytest.raises(ApplicationError):
        await activities.classify(request)

    for stored in (
        *(tmp_path / PROGRESS_NAME).glob("*.json"),
        *(tmp_path / "taxonomy-cache").rglob(".cache-*.json"),
    ):
        document = json.loads(stored.read_bytes())
        document["classifier_version"] = "older-classifier"
        stored.write_bytes(
            json.dumps(document, separators=(",", ":"), sort_keys=True).encode() + b"\n"
        )
    primary.responses["incident-2"] = _accepted_response()

    result = await activities.classify(request)

    assert result.task_total == 2
    assert primary.calls == [
        "incident-1",
        "incident-2",
        "incident-1",
        "incident-2",
    ]
    assert not (tmp_path / PROGRESS_NAME).exists()


@pytest.mark.asyncio
async def test_activity_adopts_report_installed_by_a_concurrent_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_bundles(tmp_path)
    manifest = _manifest()
    (tmp_path / "harbor-dataset-manifest.v1.json").write_text(json.dumps(manifest))
    primary = FakeClassifier(_accepted_response())
    fallback = FakeClassifier(ClassifierResponse(error=ClassificationError.SCHEMA))
    activities = DatasetActivities(
        _settings(),
        taxonomy_primary=primary,
        taxonomy_fallback=fallback,
    )
    original_write = write_report

    async def context(request):
        return SimpleNamespace(
            envelope_root=tmp_path, taxonomy_cache_root=tmp_path / "taxonomy-cache"
        )

    async def update(run_id, **values):
        return None

    def concurrent_write(path, report):
        original_write(path, report)
        raise FileExistsError(path)

    monkeypatch.setattr(activities, "_context", context)
    monkeypatch.setattr(activities, "_update", update)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.write_report", concurrent_write
    )

    result = await activities.classify(
        DatasetWorkflowInput(
            run_id=str(uuid4()),
            definition_id=str(uuid4()),
            taxonomy_task_budget=2,
        )
    )

    assert result.task_total == 2
    assert primary.calls == 2
    assert read_report(tmp_path / "taxonomy-classification.v1.json").digest == (
        result.report_digest
    )


def _many_tasks(root: Path, total: int) -> dict[str, object]:
    tasks = []
    for index in range(total):
        task_id = f"incident-{index}"
        bundle = root / "tasks" / task_id
        bundle.mkdir(parents=True)
        (bundle / "instruction.md").write_text(f"Resolve distinct incident {index}.")
        (bundle / "README.md").write_text("Use the service management browser.")
        (bundle / "task.toml").write_text('[environment]\nsubtype = "browser"\n')
        tasks.append(
            {
                "source_task_id": task_id,
                "harbor_name": f"enterpriseops/{task_id}",
                "bundle_path": f"tasks/{task_id}",
            }
        )
    manifest = {"dataset": {"name": "enterpriseops/many"}, "tasks": tasks}
    (root / "harbor-dataset-manifest.v1.json").write_text(json.dumps(manifest))
    return manifest


@pytest.mark.asyncio
async def test_report_names_credit_exhaustion_as_a_permanent_refusal(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    primary = FakeClassifier(
        ClassifierResponse(error=ClassificationError.PERMANENT, credits_exhausted=True)
    )
    fallback = FakeClassifier(_accepted_response())

    with pytest.raises(TaxonomyClassificationRefused) as caught:
        await build_report(tmp_path, _manifest(), primary, fallback)

    assert caught.value.code == "taxonomy_provider_credits_exhausted"
    assert fallback.calls == 0


@pytest.mark.asyncio
async def test_activity_keeps_successes_of_a_batch_with_one_retryable_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _many_tasks(tmp_path, 8)
    primary = RoutingClassifier(
        {f"incident-{i}": _accepted_response() for i in range(7)}
        | {"incident-7": ClassifierResponse(error=ClassificationError.RATE_LIMIT)}
    )
    activities = DatasetActivities(
        _settings(),
        taxonomy_primary=primary,
        taxonomy_fallback=FakeClassifier(_accepted_response()),
    )

    async def context(request):
        return SimpleNamespace(
            envelope_root=tmp_path, taxonomy_cache_root=tmp_path / "taxonomy-cache"
        )

    async def update(run_id, **values):
        return None

    monkeypatch.setattr(activities, "_context", context)
    monkeypatch.setattr(activities, "_update", update)
    request = DatasetWorkflowInput(
        run_id=str(uuid4()), definition_id=str(uuid4()), taxonomy_task_budget=8
    )

    with pytest.raises(ApplicationError):
        await activities.classify(request)
    assert sorted(primary.calls) == sorted(f"incident-{i}" for i in range(8))
    primary.calls.clear()
    primary.responses["incident-7"] = _accepted_response()

    result = await activities.classify(request)

    assert result.task_total == len(manifest["tasks"]) == 8  # type: ignore[arg-type]
    assert primary.calls == ["incident-7"]
    assert not (tmp_path / PROGRESS_NAME).exists()


def _weak_response(domain: float, capability: float = 0.97) -> ClassifierResponse:
    return ClassifierResponse(
        decisions=(
            AxisDecision(
                TaxonomyAxis.DOMAIN,
                primary=PrimaryChoice("general_cross_domain", domain),
                secondary=(SecondaryScore("software_computing", 0.10),),
            ),
            AxisDecision(
                TaxonomyAxis.CAPABILITY,
                primary=PrimaryChoice("workflow_execution", capability),
                secondary=(SecondaryScore("tool_api_use", 0.93),),
            ),
            AxisDecision(
                TaxonomyAxis.ENVIRONMENT,
                secondary=(SecondaryScore("web_browser", 0.96),),
            ),
        )
    )


def _domain(report: TaxonomyReport, index: int = 0):
    return next(
        item
        for item in report.tasks[index].assignments
        if item.axis is TaxonomyAxis.DOMAIN and item.primary
    )


@pytest.mark.asyncio
async def test_report_keeps_the_strongest_guess_when_both_routes_are_low_confidence(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)

    report = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_weak_response(0.51)),
        FakeClassifier(_weak_response(0.62)),
    )

    assert [task.fallback_reason for task in report.tasks] == [
        "low_confidence_best_guess"
    ] * 2
    assert report.tasks[0].resolved_model == FALLBACK_MODEL
    assert _domain(report).confidence == 0.62
    assert report.low_confidence_total == 2
    path = tmp_path / "taxonomy-classification.v1.json"
    write_report(path, report)
    assert read_report(path) == report
    assert taxonomy_report_from_document(report.document) == report


@pytest.mark.asyncio
async def test_best_guess_can_come_from_the_primary_route(tmp_path: Path) -> None:
    _write_bundles(tmp_path)

    report = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_weak_response(0.72)),
        FakeClassifier(_weak_response(0.55)),
    )

    assert report.tasks[0].resolved_model == JEV_MODEL
    assert report.tasks[0].fallback_reason == "low_confidence_best_guess"
    assert _domain(report).confidence == 0.72
    assert taxonomy_report_from_document(report.document) == report


@pytest.mark.asyncio
async def test_low_primary_then_valid_fallback_takes_the_normal_path(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)

    report = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_weak_response(0.51)),
        FakeClassifier(_accepted_response()),
    )

    assert report.tasks[0].fallback_reason == "low_primary_confidence"
    assert report.tasks[0].resolved_model == FALLBACK_MODEL
    assert report.low_confidence_total == 0


@pytest.mark.asyncio
async def test_best_guess_without_a_usable_response_names_the_task(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    schema_failure = ClassifierResponse(error=ClassificationError.SCHEMA)

    with pytest.raises(TaxonomyClassificationRefused) as caught:
        await build_report(
            tmp_path,
            _manifest(),
            FakeClassifier(schema_failure),
            FakeClassifier(schema_failure),
        )

    assert caught.value.code == "taxonomy_classification_unresolved"
    assert "incident-" in str(caught.value)


@pytest.mark.asyncio
async def test_report_validator_rejects_a_low_primary_without_the_marker(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    report = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_weak_response(0.72)),
        FakeClassifier(_weak_response(0.55)),
    )
    document = report.document
    document["tasks"][0]["fallback_reason"] = None

    with pytest.raises(TaxonomyReportInvalid):
        taxonomy_report_from_document(document)


@pytest.mark.asyncio
async def test_activity_counts_best_guesses_on_the_run_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_bundles(tmp_path)
    (tmp_path / "harbor-dataset-manifest.v1.json").write_text(json.dumps(_manifest()))
    activities = DatasetActivities(
        _settings(),
        taxonomy_primary=FakeClassifier(_weak_response(0.51)),
        taxonomy_fallback=FakeClassifier(_weak_response(0.62)),
    )
    updates: list[dict[str, object]] = []

    async def context(request):
        return SimpleNamespace(
            envelope_root=tmp_path, taxonomy_cache_root=tmp_path / "taxonomy-cache"
        )

    async def update(run_id, **values):
        updates.append(values)

    monkeypatch.setattr(activities, "_context", context)
    monkeypatch.setattr(activities, "_update", update)

    result = await activities.classify(
        DatasetWorkflowInput(
            run_id=str(uuid4()), definition_id=str(uuid4()), taxonomy_task_budget=2
        )
    )

    assert result.task_total == 2
    assert result.unresolved_total == 2
    assert updates[-1]["classification_unresolved_total"] == 2


@pytest.mark.asyncio
async def test_primary_at_point_eight_resolves_on_jev_without_a_fallback_call(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    fallback = FakeClassifier(_accepted_response())

    report = await build_report(
        tmp_path, _manifest(), FakeClassifier(_weak_response(0.80)), fallback
    )

    assert fallback.calls == 0
    assert [task.fallback_reason for task in report.tasks] == [None, None]
    assert {task.resolved_model for task in report.tasks} == {JEV_MODEL}
    assert report.low_confidence_total == 0
    assert taxonomy_report_from_document(report.document) == report


@pytest.mark.asyncio
async def test_primary_at_point_seven_falls_back(tmp_path: Path) -> None:
    _write_bundles(tmp_path)
    fallback = FakeClassifier(_accepted_response())

    report = await build_report(
        tmp_path, _manifest(), FakeClassifier(_weak_response(0.70)), fallback
    )

    assert fallback.calls > 0
    assert report.tasks[0].fallback_reason == "low_primary_confidence"
    assert report.tasks[0].resolved_model == FALLBACK_MODEL


@pytest.mark.asyncio
async def test_a_raised_bar_sends_a_point_eight_primary_to_the_fallback(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    fallback = FakeClassifier(_accepted_response())

    report = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_weak_response(0.80)),
        fallback,
        confidence_bar=0.85,
    )

    assert fallback.calls > 0
    assert report.tasks[0].fallback_reason == "low_primary_confidence"


@pytest.mark.asyncio
async def test_activity_applies_the_configured_bar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_bundles(tmp_path)
    (tmp_path / "harbor-dataset-manifest.v1.json").write_text(json.dumps(_manifest()))
    fallback = FakeClassifier(_accepted_response())
    activities = DatasetActivities(
        _settings(0.85),
        taxonomy_primary=FakeClassifier(_weak_response(0.80)),
        taxonomy_fallback=fallback,
    )

    async def context(request):
        return SimpleNamespace(
            envelope_root=tmp_path,
            taxonomy_cache_root=tmp_path / "taxonomy-cache",
            run=SimpleNamespace(taxonomy_report_digest=None),
        )

    async def update(*args, **kwargs):
        return None

    monkeypatch.setattr(activities, "_context", context)
    monkeypatch.setattr(activities, "_update", update)
    request = DatasetWorkflowInput(
        run_id=str(uuid4()), definition_id=str(uuid4()), taxonomy_task_budget=2
    )

    await activities.classify(request)

    assert fallback.calls > 0


def test_settings_default_and_floor_the_primary_bar() -> None:
    from pydantic import ValidationError

    from ge_api.settings import ApiSettings

    assert ApiSettings().taxonomy_primary_confidence_bar == 0.75
    assert (
        ApiSettings(taxonomy_primary_confidence_bar=0.9).taxonomy_primary_confidence_bar
        == 0.9
    )
    with pytest.raises(ValidationError):
        ApiSettings(taxonomy_primary_confidence_bar=0.6)


@pytest.mark.asyncio
async def test_validator_accepts_point_eight_and_marks_only_below_the_bar(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    accepted = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_weak_response(0.80)),
        FakeClassifier(_accepted_response()),
    )
    assert taxonomy_report_from_document(accepted.document) == accepted
    assert accepted.tasks[0].fallback_reason is None
    assert accepted.tasks[0].resolved_model == JEV_MODEL
    assert _domain(accepted).confidence == 0.80

    guess = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_weak_response(0.72)),
        FakeClassifier(_weak_response(0.55)),
    )
    document = guess.document
    document["tasks"][0]["fallback_reason"] = None
    with pytest.raises(TaxonomyReportInvalid):
        taxonomy_report_from_document(document)


def _activity_with_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, primary: object, bar: float = 0.75
) -> tuple[DatasetActivities, DatasetWorkflowInput]:
    if not (tmp_path / "tasks").exists():
        _write_bundles(tmp_path)
    activities = DatasetActivities(
        _settings(bar),
        taxonomy_primary=primary,  # type: ignore[arg-type]
        taxonomy_fallback=FakeClassifier(_accepted_response()),
    )

    async def context(request):
        return SimpleNamespace(
            envelope_root=tmp_path / request.run_id,
            taxonomy_cache_root=tmp_path / "taxonomy-cache",
        )

    async def update(run_id, **values):
        return None

    monkeypatch.setattr(activities, "_context", context)
    monkeypatch.setattr(activities, "_update", update)
    monkeypatch.setattr(taxonomy_module, "_CLASSIFICATION_CONCURRENCY", 1)
    return activities, DatasetWorkflowInput(
        run_id=str(uuid4()), definition_id=str(uuid4()), taxonomy_task_budget=2
    )


def _envelope_for(tmp_path: Path, run_id: str, only_first: bool = False) -> None:
    envelope = tmp_path / run_id
    envelope.mkdir()
    (envelope / "tasks").symlink_to(tmp_path / "tasks")
    manifest = _manifest()
    if only_first:
        manifest["tasks"] = manifest["tasks"][:1]  # type: ignore[index]
    (envelope / "harbor-dataset-manifest.v1.json").write_text(json.dumps(manifest))


@pytest.mark.asyncio
async def test_a_new_run_reuses_the_classifications_a_failed_run_paid_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary = RoutingClassifier(
        {
            "incident-1": _accepted_response(),
            "incident-2": ClassifierResponse(error=ClassificationError.RATE_LIMIT),
        }
    )
    activities, first = _activity_with_cache(tmp_path, monkeypatch, primary)
    _envelope_for(tmp_path, first.run_id)
    with pytest.raises(ApplicationError):
        await activities.classify(first)
    second = DatasetWorkflowInput(
        run_id=str(uuid4()), definition_id=str(uuid4()), taxonomy_task_budget=2
    )
    _envelope_for(tmp_path, second.run_id)
    primary.calls.clear()
    primary.responses["incident-2"] = _accepted_response()

    result = await activities.classify(second)

    assert result.task_total == 2
    assert primary.calls == ["incident-2"]


@pytest.mark.asyncio
async def test_a_third_run_of_the_same_dataset_makes_no_provider_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary = FakeClassifier(_accepted_response())
    activities, first = _activity_with_cache(tmp_path, monkeypatch, primary)
    _envelope_for(tmp_path, first.run_id)
    await activities.classify(first)
    assert primary.calls == 2
    second = DatasetWorkflowInput(
        run_id=str(uuid4()), definition_id=str(uuid4()), taxonomy_task_budget=2
    )
    _envelope_for(tmp_path, second.run_id)

    result = await activities.classify(second)

    assert result.task_total == 2
    assert primary.calls == 2


@pytest.mark.asyncio
async def test_cached_rows_are_keyed_by_the_confidence_bar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary = FakeClassifier(_weak_response(0.80))
    activities, first = _activity_with_cache(tmp_path, monkeypatch, primary)
    _envelope_for(tmp_path, first.run_id)
    await activities.classify(first)
    assert primary.calls == 2
    raised, second = _activity_with_cache(tmp_path, monkeypatch, primary, bar=0.85)
    _envelope_for(tmp_path, second.run_id)

    await raised.classify(second)

    assert primary.calls == 4
    assert cache_path(tmp_path, "x", 0.75) != cache_path(tmp_path, "x", 0.85)


@pytest.mark.asyncio
async def test_a_cached_row_under_the_bar_is_not_reused(tmp_path: Path) -> None:
    _write_bundles(tmp_path)
    weak = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_weak_response(0.80)),
        FakeClassifier(_accepted_response()),
    )
    primary = FakeClassifier(_accepted_response())
    tally = ClassificationTally()

    await build_report(
        tmp_path,
        _manifest(),
        primary,
        FakeClassifier(_accepted_response()),
        resume_results=weak.tasks,
        confidence_bar=0.85,
        tally=tally,
    )

    assert primary.calls == 2
    assert (tally.fresh, tally.reused) == (2, 0)


@pytest.mark.asyncio
async def test_reuse_counts_cover_the_tasks_a_prior_run_classified(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    done = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_accepted_response()),
        FakeClassifier(_accepted_response()),
    )
    tally = ClassificationTally()

    await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_accepted_response()),
        FakeClassifier(_accepted_response()),
        resume_results=done.tasks[:1],
        tally=tally,
    )

    assert (tally.fresh, tally.reused) == (1, 1)


def test_a_task_keeps_its_evidence_digest_across_dataset_versions(
    tmp_path: Path,
) -> None:
    """An unchanged task hashes to the same digest in a republished dataset."""
    _write_bundles(tmp_path)
    manifest = _manifest()
    first = manifest["dataset"]
    republished = {**first, "version": "1.0.1"}
    task = manifest["tasks"][0]

    assert evidence_digest(
        evidence_from_task(tmp_path, republished, task)
    ) == evidence_digest(evidence_from_task(tmp_path, first, task))


@pytest.mark.asyncio
async def test_a_republish_reuses_the_rows_the_previous_version_stored(
    tmp_path: Path,
) -> None:
    """A new version of a dataset calls the classifier only for tasks that changed."""
    _write_bundles(tmp_path)
    paid = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_accepted_response()),
        FakeClassifier(_accepted_response()),
    )
    cache = tmp_path / "taxonomy-cache"
    write_progress_results(cache, paid.tasks)
    republished = _manifest()
    republished["dataset"] = {**republished["dataset"], "version": "1.0.1"}
    primary = FakeClassifier(_accepted_response())
    tally = ClassificationTally()

    async def load_results(digests):
        """Read the durable rows the way the classify activity does."""
        return read_progress_results(cache, digests)

    report = await build_report(
        tmp_path,
        republished,
        primary,
        FakeClassifier(_accepted_response()),
        load_results=load_results,
        tally=tally,
    )

    assert primary.calls == 0
    assert (tally.fresh, tally.reused) == (0, 2)
    assert report.tasks == paid.tasks


def test_publication_expects_the_evidence_digest_classification_stored(
    tmp_path: Path,
) -> None:
    """The publish check and the classifier derive one digest from the manifest."""
    _write_bundles(tmp_path)
    task = TaskRecord(
        ordinal=0,
        source_task_id="incident-1",
        harbor_name="enterpriseops/incident-1",
        bundle_path="tasks/incident-1",
        bundle_digest=f"sha256:{'5' * 64}",
        bundle_manifest_digest=f"sha256:{'6' * 64}",
        resources=TaskResources(file_count=3, logical_bytes=1, max_file_bytes=1),
        conversion=ConversionRecord(status="converted", source_record_digest=None),
        validation=ValidationRecord(
            status="passed",
            validator="fixture-validator",
            validator_version="1.0.0",
            evidence_digest=f"sha256:{'7' * 64}",
        ),
        topology=TopologyRecord(
            step_count=3,
            verifier_environment_mode="separate",
            environment_type="non_docker",
            criterion_count=1,
            dimensions=["resolution"],
        ),
        app_identities=["servicenow"],
    )
    dataset = DatasetRecord(
        name="enterpriseops/enterpriseops",
        version="1.0.1",
        description="Operational browser workflows.",
        source_revision=SourceRevision(kind="release", value="v1.0.1"),
    )

    stored = evidence_digest(
        evidence_from_task(
            tmp_path, dataset.model_dump(mode="json"), task.model_dump(mode="json")
        )
    )

    assert stored == taxonomy_evidence_expectation(
        task, tmp_path / task.bundle_path, dataset
    )


@pytest.mark.asyncio
async def test_each_classification_is_persisted_as_it_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_bundles(tmp_path)
    monkeypatch.setattr(taxonomy_module, "_CLASSIFICATION_CONCURRENCY", 2)
    stuck = asyncio.Event()

    class HangingSecond:
        async def classify(self, request):
            if request.task_id == "incident-2":
                await stuck.wait()
            return _accepted_response()

    saved: list[str] = []

    async def checkpoint_results(done) -> None:
        saved.extend(row.source_task_id for row in done)

    build = asyncio.create_task(
        build_report(
            tmp_path,
            _manifest(),
            HangingSecond(),
            FakeClassifier(_accepted_response()),
            checkpoint_results=checkpoint_results,
        )
    )
    for _ in range(200):
        if saved:
            break
        await asyncio.sleep(0.01)
    build.cancel()
    with pytest.raises(asyncio.CancelledError):
        await build

    assert saved == ["incident-1"]


@pytest.mark.asyncio
async def test_exhausted_credit_stops_the_activity_with_an_operator_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary = FakeClassifier(
        ClassifierResponse(error=ClassificationError.PERMANENT, credits_exhausted=True)
    )
    activities, request = _activity_with_cache(tmp_path, monkeypatch, primary)
    _envelope_for(tmp_path, request.run_id)

    with pytest.raises(ApplicationError) as caught:
        await activities.classify(request)

    assert caught.value.type == "taxonomy_provider_credits_exhausted"
    assert caught.value.non_retryable
    assert "add credit" in caught.value.message


@pytest.mark.asyncio
async def test_a_run_over_fewer_tasks_keeps_the_rows_another_run_paid_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary = FakeClassifier(_accepted_response())
    activities, first = _activity_with_cache(tmp_path, monkeypatch, primary)
    _envelope_for(tmp_path, first.run_id)
    await activities.classify(first)
    second = DatasetWorkflowInput(
        run_id=str(uuid4()), definition_id=str(uuid4()), taxonomy_task_budget=2
    )
    _envelope_for(tmp_path, second.run_id, only_first=True)
    await activities.classify(second)

    assert len(list((tmp_path / "taxonomy-cache").rglob(".cache-*.json"))) == 2


class InFlightWaveClassifier:
    """Rate-limits any call that overlaps another, and reports spent credit alone."""

    def __init__(self) -> None:
        self.active = 0

    async def classify(self, request):
        others = self.active
        self.active += 1
        await asyncio.sleep(0.01)
        others += self.active - 1
        self.active -= 1
        if others:
            return ClassifierResponse(
                error=ClassificationError.RATE_LIMIT, in_flight_budget=True
            )
        return ClassifierResponse(
            error=ClassificationError.PERMANENT, credits_exhausted=True
        )


@pytest.mark.asyncio
async def test_a_wave_of_in_flight_refusals_is_probed_alone_for_exhausted_credit(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)

    with pytest.raises(TaxonomyClassificationRefused) as caught:
        await build_report(
            tmp_path,
            _manifest(),
            InFlightWaveClassifier(),
            FakeClassifier(_accepted_response()),
        )

    assert caught.value.code == "taxonomy_provider_credits_exhausted"


@pytest.mark.asyncio
async def test_concurrent_activities_share_one_in_flight_limiter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limiters: list[object] = []

    def route(client, **kwargs):
        limiters.append(kwargs["limiter"])
        return FakeClassifier(_accepted_response())

    monkeypatch.setattr(activities_module, "OpenRouterJevTaxonomyClassifier", route)
    monkeypatch.setattr(
        activities_module, "OpenRouterStructuredTaxonomyClassifier", route
    )
    activities = DatasetActivities(
        SimpleNamespace(
            taxonomy_openrouter_api_key=SecretStr("taxonomy-key"),
            taxonomy_gateway_url=None,
            taxonomy_gateway_key=None,
            taxonomy_openrouter_max_in_flight=4,
            taxonomy_fallback_transport="openrouter",
            taxonomy_primary_confidence_bar=TAXONOMY_CONFIDENCE_BAR,
        )
    )
    _write_bundles(tmp_path)
    for _ in range(2):
        run = uuid4()
        _envelope_for(tmp_path, str(run))

    runs = sorted(p.name for p in tmp_path.iterdir() if p.name.count("-") == 4)

    async def context(request):
        return SimpleNamespace(
            envelope_root=tmp_path / request.run_id,
            taxonomy_cache_root=tmp_path / "taxonomy-cache",
        )

    async def update(run_id, **values):
        return None

    monkeypatch.setattr(activities, "_context", context)
    monkeypatch.setattr(activities, "_update", update)
    for run_id in runs:
        await activities.classify(
            DatasetWorkflowInput(
                run_id=run_id, definition_id=str(uuid4()), taxonomy_task_budget=2
            )
        )

    assert len(limiters) == 4
    assert len({id(limiter) for limiter in limiters}) == 1
    assert isinstance(limiters[0], InFlightLimiter)


@pytest.mark.asyncio
async def test_a_wave_of_plain_429s_is_not_probed(tmp_path: Path) -> None:
    _write_bundles(tmp_path)
    primary = FakeClassifier(ClassifierResponse(error=ClassificationError.RATE_LIMIT))

    with pytest.raises(TaxonomyClassificationRetryable):
        await build_report(
            tmp_path, _manifest(), primary, FakeClassifier(_accepted_response())
        )

    assert primary.calls == 2


@pytest.mark.asyncio
async def test_a_fresh_result_replaces_a_cached_row_that_failed_the_bar(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    weak = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_weak_response(0.80)),
        FakeClassifier(_accepted_response()),
    )
    strong = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_accepted_response()),
        FakeClassifier(_accepted_response()),
    )
    cache = tmp_path / "cache"
    write_progress_results(cache, weak.tasks[:1])

    write_progress_results(cache, strong.tasks[:1], 0.85)

    assert read_progress_results(cache) == strong.tasks[:1]


@pytest.mark.asyncio
async def test_a_readable_row_that_clears_the_bar_survives_a_later_writer(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    first = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_weak_response(0.80)),
        FakeClassifier(_accepted_response()),
    )
    later = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_accepted_response()),
        FakeClassifier(_accepted_response()),
    )
    cache = tmp_path / "cache"
    write_progress_results(cache, first.tasks[:1])

    write_progress_results(cache, later.tasks[:1])

    assert read_progress_results(cache) == first.tasks[:1]


@pytest.mark.asyncio
async def test_cache_rows_are_loaded_for_the_current_batch_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_bundles(tmp_path)
    monkeypatch.setattr(taxonomy_module, "_CLASSIFICATION_CONCURRENCY", 1)
    asked: list[int] = []

    async def load_results(digests):
        asked.append(len(digests))
        return ()

    await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_accepted_response()),
        FakeClassifier(_accepted_response()),
        load_results=load_results,
    )

    assert asked == [1, 1]


@pytest.mark.asyncio
async def test_classify_rebuilds_a_report_whose_evidence_digests_are_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A report from before an evidence change is classified again, not refused."""
    primary = FakeClassifier(_accepted_response())
    activities, request = _activity_with_cache(tmp_path, monkeypatch, primary)
    _envelope_for(tmp_path, request.run_id)
    envelope = tmp_path / request.run_id
    stale = await build_report(
        envelope,
        _manifest(),
        FakeClassifier(_accepted_response()),
        FakeClassifier(_accepted_response()),
    )
    write_report(envelope / REPORT_NAME, stale)
    (tmp_path / "tasks" / "incident-1" / "README.md").write_text("Use the CLI.")

    await activities.classify(request)

    rebuilt = read_report(envelope / REPORT_NAME, task_total=2)
    manifest = _manifest()
    assert primary.calls == 2
    assert [row.evidence_digest for row in rebuilt.tasks] == [
        evidence_digest(evidence_from_task(envelope, manifest["dataset"], task))
        for task in manifest["tasks"]
    ]
    assert rebuilt.tasks[0].evidence_digest != stale.tasks[0].evidence_digest


@pytest.mark.asyncio
async def test_classify_retries_when_a_stale_report_lands_before_its_own_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale report another attempt wrote first is never passed on to publication."""
    primary = FakeClassifier(_accepted_response())
    activities, request = _activity_with_cache(tmp_path, monkeypatch, primary)
    _envelope_for(tmp_path, request.run_id)
    envelope = tmp_path / request.run_id
    readme = tmp_path / "tasks" / "incident-1" / "README.md"
    readme.write_text("Use the API.")
    stale = await build_report(
        envelope,
        _manifest(),
        FakeClassifier(_accepted_response()),
        FakeClassifier(_accepted_response()),
    )
    readme.write_text("Use the CLI.")

    def write_after_stale(path: Path, report: TaxonomyReport) -> None:
        """Land the stale report first, as an overlapping attempt would."""
        if path.name == REPORT_NAME:
            write_report(path, stale)
        write_report(path, report)

    monkeypatch.setattr(activities_module, "write_report", write_after_stale)

    with pytest.raises(ApplicationError) as raised:
        await activities.classify(request)

    assert raised.value.type == "taxonomy_report_stale"
    assert not raised.value.non_retryable


@pytest.mark.asyncio
async def test_a_retry_reuses_rows_a_run_stored_before_the_durable_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary = FakeClassifier(_accepted_response())
    activities, request = _activity_with_cache(tmp_path, monkeypatch, primary)
    _envelope_for(tmp_path, request.run_id)
    paid = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_accepted_response()),
        FakeClassifier(_accepted_response()),
    )
    write_progress_results(tmp_path / request.run_id / PROGRESS_NAME, paid.tasks)

    result = await activities.classify(request)

    assert result.task_total == 2
    assert primary.calls == 0


def _subscription_response(model: str, domain: float = 0.97) -> ClassifierResponse:
    weak = _weak_response(domain)
    return ClassifierResponse(decisions=weak.decisions, resolved_model=model)


@pytest.mark.asyncio
async def test_the_row_records_the_subscription_route_that_answered(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    codex = "codex/gpt-6-sol:low"

    report = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_weak_response(0.60)),
        FakeClassifier(_subscription_response(codex)),
    )

    assert {task.resolved_model for task in report.tasks} == {codex}
    assert {task.fallback_reason for task in report.tasks} == {"low_primary_confidence"}
    assert taxonomy_report_from_document(report.document) == report


@pytest.mark.asyncio
async def test_a_low_confidence_best_guess_records_the_subscription_route(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    agy = "agy/gemini-3.8-flash:low"

    report = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_weak_response(0.51)),
        FakeClassifier(_subscription_response(agy, domain=0.62)),
    )

    assert {task.resolved_model for task in report.tasks} == {agy}
    assert {task.fallback_reason for task in report.tasks} == {
        "low_confidence_best_guess"
    }


@pytest.mark.asyncio
async def test_an_off_schema_subscription_answer_takes_the_best_guess(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    failed = ClassifierResponse(error=ClassificationError.SCHEMA)

    report = await build_report(
        tmp_path,
        _manifest(),
        FakeClassifier(_weak_response(0.60)),
        FakeClassifier(failed),
    )

    assert {task.fallback_reason for task in report.tasks} == {
        "low_confidence_best_guess"
    }
    assert {task.resolved_model for task in report.tasks} == {JEV_MODEL}
    assert taxonomy_report_from_document(report.document) == report


@pytest.mark.asyncio
async def test_a_subscription_run_reuses_rows_the_openrouter_route_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary = FakeClassifier(_weak_response(0.60))
    activities, first = _activity_with_cache(tmp_path, monkeypatch, primary)
    _envelope_for(tmp_path, first.run_id)
    await activities.classify(first)
    subscription, second = _activity_with_cache(tmp_path, monkeypatch, primary)
    subscription._settings.taxonomy_fallback_transport = "subscription"
    fallback = FakeClassifier(_accepted_response())
    subscription._taxonomy_fallback = fallback
    _envelope_for(tmp_path, second.run_id)

    await subscription.classify(second)

    assert (primary.calls, fallback.calls) == (2, 0)
    report = read_report(tmp_path / second.run_id / REPORT_NAME)
    assert {task.resolved_model for task in report.tasks} == {FALLBACK_MODEL}


def _jev_only_transport(seen: list[httpx.Request]) -> httpx.MockTransport:
    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(400, json={"error": "jev cannot answer"})

    return httpx.MockTransport(respond)


@pytest.mark.asyncio
async def test_subscription_transport_makes_no_paid_fallback_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_bundles(tmp_path)
    (tmp_path / "harbor-dataset-manifest.v1.json").write_text(json.dumps(_manifest()))
    seen: list[httpx.Request] = []
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        activities_module.httpx,
        "AsyncClient",
        lambda: real_client(transport=_jev_only_transport(seen)),
    )
    ran: list[str] = []

    async def clis(
        argv: list[str], cwd: Path, timeout: float, stdin: bytes | None
    ) -> tuple[int, bytes]:
        ran.append(argv[0])
        output = {
            axis.value: {
                "scores": {
                    term.key: 0.05 for term in TAXONOMY_REGISTRY.terms_for(axis)
                },
                **(
                    {
                        "primary_key": TAXONOMY_REGISTRY.terms_for(axis)[0].key,
                        "primary_confidence": 0.95,
                    }
                    if TAXONOMY_REGISTRY.policy_for(axis).requires_primary
                    else {}
                ),
            }
            for axis in TaxonomyAxis
        }
        return 0, json.dumps(
            {"status": "SUCCESS", "structured_output": output}
        ).encode()

    monkeypatch.setattr(
        activities_module,
        "SubscriptionTaxonomyClassifier",
        lambda **kwargs: SubscriptionTaxonomyClassifier(runner=clis, **kwargs),
    )
    activities = DatasetActivities(
        SimpleNamespace(
            taxonomy_openrouter_api_key=SecretStr("taxonomy-key"),
            taxonomy_gateway_url=None,
            taxonomy_gateway_key=None,
            taxonomy_openrouter_max_in_flight=4,
            taxonomy_primary_confidence_bar=TAXONOMY_CONFIDENCE_BAR,
            taxonomy_fallback_transport="subscription",
            taxonomy_subscription_fallback_routes="agy/gemini-3.8-flash:low,codex/gpt-6-sol:low",
            taxonomy_subscription_max_concurrency=2,
            taxonomy_subscription_timeout_seconds=30.0,
        )
    )

    async def context(request):
        return SimpleNamespace(
            envelope_root=tmp_path, taxonomy_cache_root=tmp_path / "taxonomy-cache"
        )

    async def update(run_id, **values):
        return None

    monkeypatch.setattr(activities, "_context", context)
    monkeypatch.setattr(activities, "_update", update)
    request = DatasetWorkflowInput(
        run_id=str(uuid4()), definition_id=str(uuid4()), taxonomy_task_budget=2
    )

    await activities.classify(request)

    report = read_report(tmp_path / REPORT_NAME)
    assert len(seen) == 2
    assert {r.url.path for r in seen} == {"/api/alpha/decisions"}
    assert ran == ["agy", "agy"]
    assert {task.resolved_model for task in report.tasks} == {
        "agy/gemini-3.8-flash:low"
    }


@pytest.mark.asyncio
async def test_without_a_fallback_jev_commits_its_own_best_guess(
    tmp_path: Path,
) -> None:
    """With no fallback, the report keeps Jev's low-confidence answer as Jev's."""
    _write_bundles(tmp_path)

    report = await build_report(
        tmp_path, _manifest(), FakeClassifier(_weak_response(0.60)), None
    )

    assert {task.fallback_reason for task in report.tasks} == {
        "low_confidence_best_guess"
    }
    assert {task.resolved_model for task in report.tasks} == {JEV_MODEL}
    assert taxonomy_report_from_document(report.document) == report


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ClassificationError.TRANSPORT, "taxonomy_provider_unavailable"),
        (ClassificationError.SCHEMA, "taxonomy_primary_unusable"),
    ],
)
async def test_without_a_fallback_an_outright_jev_failure_is_retried(
    tmp_path: Path, error: ClassificationError, code: str
) -> None:
    """With no fallback, an outright Jev failure is retryable, never a guess."""
    _write_bundles(tmp_path)

    with pytest.raises(TaxonomyClassificationRetryable) as caught:
        await build_report(
            tmp_path, _manifest(), FakeClassifier(ClassifierResponse(error=error)), None
        )

    assert caught.value.code == code


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", [0.98, 0.60])
async def test_a_jev_answer_keeps_the_revision_that_served_it(
    tmp_path: Path, domain: float
) -> None:
    """A confident answer and a best guess both name the served Jev revision."""
    _write_bundles(tmp_path)
    served = f"{JEV_MODEL}-20260917"
    response = replace(_weak_response(domain), usage=ClassifierUsage(model=served))

    report = await build_report(tmp_path, _manifest(), FakeClassifier(response), None)

    assert {task.resolved_model for task in report.tasks} == {served}
    assert taxonomy_report_from_document(report.document) == report


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", [0.98, 0.60])
@pytest.mark.parametrize("with_fallback", [False, True])
async def test_an_answer_another_model_served_is_never_attributed_to_jev(
    tmp_path: Path, domain: float, with_fallback: bool
) -> None:
    """A substituted model's answer is asked again, whatever its confidence."""
    _write_bundles(tmp_path)
    response = replace(
        _weak_response(domain), usage=ClassifierUsage(model="openai/gpt-5.4-mini")
    )
    fallback = FakeClassifier(_accepted_response()) if with_fallback else None

    with pytest.raises(TaxonomyClassificationRetryable) as caught:
        await build_report(tmp_path, _manifest(), FakeClassifier(response), fallback)

    assert caught.value.code == "taxonomy_primary_model_mismatch"
    assert fallback is None or fallback.calls == 0


def test_the_none_transport_builds_no_fallback_route() -> None:
    """The none transport builds no fallback classifier."""
    activities = DatasetActivities(SimpleNamespace(taxonomy_fallback_transport="none"))

    assert activities._taxonomy_fallback_route(None, "key", None) is None  # type: ignore[arg-type]


def test_jev_decides_is_the_default_taxonomy_transport() -> None:
    """An unset transport means Jev decides."""
    assert ApiSettings.model_fields["taxonomy_fallback_transport"].default == "none"


@pytest.mark.asyncio
async def test_a_subscription_outage_is_retried_and_never_becomes_a_best_guess(
    tmp_path: Path,
) -> None:
    _write_bundles(tmp_path)
    outage = ClassifierResponse(error=ClassificationError.TRANSPORT)

    with pytest.raises(TaxonomyClassificationRetryable) as caught:
        await build_report(
            tmp_path,
            _manifest(),
            FakeClassifier(_weak_response(0.60)),
            FakeClassifier(outage),
        )

    assert caught.value.code == "taxonomy_provider_unavailable"
