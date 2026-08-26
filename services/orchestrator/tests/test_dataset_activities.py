from __future__ import annotations

import hashlib
import json
from pathlib import PurePosixPath
from types import SimpleNamespace

import pytest
from temporalio.exceptions import ApplicationError

from ge_orchestrator.dataset_activities import (
    DatasetActivities,
    _contained,
    _task_total,
)
from ge_orchestrator.dataset_workflow import DatasetWorkflowInput


def test_worker_path_is_derived_below_configured_root(tmp_path) -> None:
    root = tmp_path / "catalog"
    root.mkdir()

    assert _contained(root, PurePosixPath("portfolio/tasks")) == (
        root / "portfolio/tasks"
    )


def test_worker_path_refuses_parent_escape(tmp_path) -> None:
    with pytest.raises(ApplicationError) as caught:
        _contained(tmp_path, PurePosixPath("../credential-store"))

    assert caught.value.type == "catalog_path_forbidden"


def test_task_inventory_reads_harbor_descriptor(tmp_path) -> None:
    manifest = tmp_path / "dataset.toml"
    manifest.write_text(
        """
[dataset]
name = "example/data"
version = "1.0.0"

[[tasks]]
name = "example/one"

[[tasks]]
name = "example/two"
""".lstrip()
    )

    assert _task_total(manifest) == 2


async def test_curate_rechecks_checkout_before_reusing_a_complete_envelope(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    envelope = tmp_path / "envelope"
    envelope.mkdir()
    (envelope / "harbor-dataset-manifest.v1.json").write_text(
        json.dumps({"tasks": [], "conversion_failures": []})
    )
    context = SimpleNamespace(envelope_root=envelope)
    activities = DatasetActivities()

    async def load_context(request: DatasetWorkflowInput):
        return context

    def refuse_drift(value: object) -> None:
        raise ApplicationError(
            "checkout_revision_drift",
            type="checkout_revision_drift",
            non_retryable=True,
        )

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_assert_revisions", refuse_drift)

    with pytest.raises(ApplicationError) as caught:
        await activities.curate(
            DatasetWorkflowInput(run_id="run", definition_id="definition")
        )

    assert caught.value.type == "checkout_revision_drift"


async def test_curate_reconciles_manifest_identity_when_resuming_an_envelope(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    envelope = tmp_path / "envelope"
    envelope.mkdir()
    raw = json.dumps(
        {"tasks": [{"source_task_id": "one"}], "conversion_failures": []},
        separators=(",", ":"),
    ).encode()
    (envelope / "harbor-dataset-manifest.v1.json").write_bytes(raw)
    context = SimpleNamespace(envelope_root=envelope)
    activities = DatasetActivities()
    updates: list[dict[str, object]] = []

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(run_id: str, **values: object) -> None:
        updates.append(values)

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_assert_revisions", lambda value: None)
    monkeypatch.setattr(activities, "_update", record_update)

    result = await activities.curate(
        DatasetWorkflowInput(run_id="run", definition_id="definition")
    )

    digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    assert result.manifest_digest == digest
    assert updates == [
        {
            "stage": "curate",
            "manifest_digest": digest,
            "task_total": 1,
            "failure_total": 0,
        }
    ]


async def test_publish_refuses_a_run_without_a_curated_manifest() -> None:
    activities = DatasetActivities()
    context = SimpleNamespace(run=SimpleNamespace(manifest_digest=None))

    with pytest.raises(ApplicationError) as caught:
        await activities._publish_once(context)  # type: ignore[arg-type]

    assert caught.value.type == "pipeline_manifest_missing"
