from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
from temporalio.exceptions import ApplicationError

from ge_orchestrator.dataset_activities import (
    DatasetActivities,
    _contained,
    _task_total,
)
from ge_orchestrator.dataset_workflow import (
    DatasetCancellationInput,
    DatasetWorkflowInput,
)


@pytest.fixture(autouse=True)
def forbid_git_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    real_run = subprocess.run

    def guarded_run(command: object, *args: object, **kwargs: object):
        if isinstance(command, (list, tuple)) and command and command[0] == "git":
            raise AssertionError(f"dataset activity invoked Git: {command}")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", guarded_run)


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


async def test_mark_cancelled_completes_projection_without_deleting_evidence(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = tmp_path / "run-envelope"
    evidence.mkdir()
    (evidence / "harbor-dataset-manifest.v1.json").write_text("{}")
    activities = DatasetActivities()
    updates: list[tuple[str, dict[str, object]]] = []

    async def record_update(run_id: str, **values: object) -> None:
        updates.append((run_id, values))

    monkeypatch.setattr(activities, "_update", record_update)
    await activities.mark_cancelled(DatasetCancellationInput(run_id="run-1"))

    assert evidence.is_dir()
    assert updates[0][0] == "run-1"
    assert updates[0][1]["status"] == "cancelled"
    assert updates[0][1]["stage"] == "complete"
    assert isinstance(updates[0][1]["finished_at"], datetime)


async def test_prepare_preserves_a_persisted_cancel_intent(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "dataset.toml").write_text(
        "tasks = []\n[dataset]\nname = 'example'\nversion = '1'\n"
    )
    context = SimpleNamespace(
        source_root=tmp_path,
        source_tasks_path=PurePosixPath("."),
        definition=SimpleNamespace(
            task_count=0,
            source_id="ArtificialAnalysis/AA-Briefcase-Lite",
            source_revision="a" * 40,
        ),
    )
    activities = DatasetActivities()
    updates: list[tuple[bool, dict[str, object]]] = []

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(
        run_id: str,
        *,
        preserve_cancel_requested: bool = False,
        **values: object,
    ) -> None:
        updates.append((preserve_cancel_requested, values))

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)

    published_at = datetime(2026, 6, 18, 21, 9, 53, tzinfo=UTC)

    async def resolve_metadata(source_id: str, revision: str):
        assert source_id == "ArtificialAnalysis/AA-Briefcase-Lite"
        assert revision == "a" * 40
        return SimpleNamespace(published_at=published_at)

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.resolve_source_metadata",
        resolve_metadata,
    )

    assert (
        await activities.prepare(
            DatasetWorkflowInput(run_id="run", definition_id="definition")
        )
        == 0
    )
    assert updates[0][0] is True
    assert updates[0][1]["status"] == "running"
    assert updates[0][1]["source_published_at"] == published_at


async def test_curate_reuses_a_complete_envelope_without_reading_source(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    envelope = tmp_path / "envelope"
    envelope.mkdir()
    raw = json.dumps({"tasks": [], "conversion_failures": []}).encode()
    (envelope / "harbor-dataset-manifest.v1.json").write_bytes(raw)
    unavailable_source = tmp_path / "source"
    context = SimpleNamespace(
        envelope_root=envelope,
        source_root=unavailable_source,
    )
    activities = DatasetActivities()
    updates: list[dict[str, object]] = []

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(run_id: str, **values: object) -> None:
        updates.append(values)

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)

    result = await activities.curate(
        DatasetWorkflowInput(run_id="run", definition_id="definition")
    )

    assert not unavailable_source.exists()
    assert result.manifest_digest == f"sha256:{hashlib.sha256(raw).hexdigest()}"
    assert updates[-1]["stage"] == "curate"


async def test_convert_uses_the_validated_definition_inventory(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = SimpleNamespace(
        definition=SimpleNamespace(task_count=14),
        source_root=tmp_path / "missing-source",
        source_tasks_path=PurePosixPath("tasks"),
    )
    activities = DatasetActivities()
    updates: list[dict[str, object]] = []

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(run_id: str, **values: object) -> None:
        updates.append(values)

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)

    total = await activities.convert(
        DatasetWorkflowInput(run_id="run", definition_id="definition")
    )

    assert total == 14
    assert updates == [{"stage": "convert"}]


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


async def test_curate_retries_after_a_transient_partial_attempt(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    final_root = tmp_path / "envelopes" / "run-id"
    context = SimpleNamespace(
        source_root=tmp_path / "catalog",
        source_tasks_path=PurePosixPath("tasks"),
        envelope_root=final_root,
        definition=SimpleNamespace(source_id="example/dataset"),
        run=SimpleNamespace(source_published_at=None),
    )
    activities = DatasetActivities()
    output_roots: list[Path] = []
    updates: list[dict[str, object]] = []

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(run_id: str, **values: object) -> None:
        updates.append(values)

    def fail_then_succeed(
        source_root,
        out_root,
        *,
        source_tasks_path,
        source_upstream,
        source_published_at,
    ):
        del source_root, source_tasks_path, source_published_at
        assert source_upstream == "https://huggingface.co/datasets/example/dataset"
        output = Path(out_root)
        output_roots.append(output)
        output.mkdir(parents=True)
        if len(output_roots) == 1:
            (output / "partial-object").write_bytes(b"partial")
            raise OSError("transient storage interruption")
        (output / "harbor-dataset-manifest.v1.json").write_text("{}")
        return SimpleNamespace(
            manifest_digest="sha256:" + "a" * 64,
            manifest=SimpleNamespace(tasks=[], conversion_failures=[]),
            entries={},
            metrics=SimpleNamespace(
                logical_bytes=0,
                unique_bytes=0,
                dedup_ratio=1.0,
                walk_seconds=0.0,
            ),
        )

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.curate_dataset", fail_then_succeed
    )
    request = DatasetWorkflowInput(run_id="run-id", definition_id="definition-id")

    with pytest.raises(OSError, match="transient storage interruption"):
        await activities.curate(request)

    assert not final_root.exists()

    result = await activities.curate(request)

    assert result.task_total == 0
    assert final_root.joinpath("harbor-dataset-manifest.v1.json").is_file()
    assert len(set(output_roots)) == 1
    assert output_roots[0] != final_root
    assert updates[-1]["stage"] == "curate"


async def test_publish_refuses_a_run_without_a_curated_manifest() -> None:
    activities = DatasetActivities()
    context = SimpleNamespace(run=SimpleNamespace(manifest_digest=None))

    with pytest.raises(ApplicationError) as caught:
        await activities._publish_once(context)  # type: ignore[arg-type]

    assert caught.value.type == "pipeline_manifest_missing"
