from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path, PurePosixPath

import pytest

from ge_api.services.dataset_catalog import (
    CatalogCheckoutRefused,
    load_catalog_snapshot,
    parse_catalog_snapshot,
)


def _catalog_bytes(*datasets: dict[str, object]) -> bytes:
    return (
        json.dumps(
            {"schema_version": "1.0", "datasets": list(datasets)},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        + b"\n"
    )


def _digest(raw: bytes) -> str:
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def _entry(
    *,
    dataset_id: str,
    manifest_path: str,
    tasks_path: str,
    task_count: int = 4,
    readiness: str = "runnable",
) -> dict[str, object]:
    dataset_root = tasks_path.split("/", 1)[0]
    return {
        "apps": [],
        "family": "compose-gym",
        "id": dataset_id,
        "images": [],
        "manifest_path": manifest_path,
        "path": dataset_root,
        "readiness": readiness,
        "source": {"id": "ServiceNow/BrowserGym", "revision": "a" * 40},
        "task_count": task_count,
        "task_index": f"{dataset_root}/task-index.json",
        "tasks_path": tasks_path,
    }


def test_catalog_snapshot_preserves_logical_entries_sharing_a_root() -> None:
    raw = _catalog_bytes(
        _entry(
            dataset_id="enterpriseops/enterpriseops",
            manifest_path="enterpriseops/tasks/dataset.toml",
            tasks_path="enterpriseops/tasks",
        ),
        _entry(
            dataset_id="enterpriseops/enterpriseops-plus_5",
            manifest_path="enterpriseops/tasks-plus_5_tools/dataset.toml",
            tasks_path="enterpriseops/tasks-plus_5_tools",
        ),
    )

    snapshot = parse_catalog_snapshot(raw)

    assert len(snapshot.entries) == 2
    assert {entry.definition.logical_key for entry in snapshot.entries} == {
        (
            "enterpriseops/enterpriseops",
            "enterpriseops/tasks/dataset.toml",
        ),
        (
            "enterpriseops/enterpriseops-plus_5",
            "enterpriseops/tasks-plus_5_tools/dataset.toml",
        ),
    }
    assert snapshot.catalog_digest.startswith("sha256:")
    assert snapshot.entries[0].definition.task_index_path == PurePosixPath(
        "enterpriseops/task-index.json"
    )
    assert {entry.definition.adapter_name for entry in snapshot.entries} == {
        "catalog-adoption"
    }
    assert {entry.definition.adapter_version for entry in snapshot.entries} == {"1"}


def test_mapping_digest_covers_the_complete_row_without_cross_row_churn() -> None:
    stable = _entry(
        dataset_id="example/stable",
        manifest_path="example/tasks/dataset.toml",
        tasks_path="example/tasks",
    )
    unrelated = _entry(
        dataset_id="example/unrelated",
        manifest_path="unrelated/tasks/dataset.toml",
        tasks_path="unrelated/tasks",
    )
    first = parse_catalog_snapshot(_catalog_bytes(stable, unrelated))

    changed_unrelated = dict(unrelated, images=["example/image:latest"])
    second = parse_catalog_snapshot(_catalog_bytes(stable, changed_unrelated))
    changed_stable = dict(stable, images=["example/image:latest"])
    third = parse_catalog_snapshot(_catalog_bytes(changed_stable, unrelated))

    assert (
        first.entries[0].definition.mapping_digest
        == second.entries[0].definition.mapping_digest
    )
    assert (
        first.entries[1].definition.mapping_digest
        != second.entries[1].definition.mapping_digest
    )
    assert (
        first.entries[0].definition.mapping_digest
        != third.entries[0].definition.mapping_digest
    )


def test_catalog_snapshot_keeps_over_limit_dataset_with_typed_blocker() -> None:
    raw = _catalog_bytes(
        _entry(
            dataset_id="abstentionbench/abstentionbench",
            manifest_path="abstentionbench/tasks/dataset.toml",
            tasks_path="abstentionbench/tasks",
            task_count=35_855,
        )
    )

    snapshot = parse_catalog_snapshot(raw)

    assert len(snapshot.entries) == 1
    assert snapshot.entries[0].blockers == (
        "admission_receipt:missing",
        "resource_limit:max_tasks:25000",
    )


def test_catalog_readiness_blocked_is_an_actionable_pipeline_blocker() -> None:
    snapshot = parse_catalog_snapshot(
        _catalog_bytes(
            _entry(
                dataset_id="example/blocked",
                manifest_path="example/tasks/dataset.toml",
                tasks_path="example/tasks",
                readiness="blocked",
            )
        )
    )

    assert snapshot.entries[0].blockers == ("catalog_readiness:blocked",)


def test_catalog_readiness_generated_is_an_actionable_pipeline_blocker() -> None:
    snapshot = parse_catalog_snapshot(
        _catalog_bytes(
            _entry(
                dataset_id="example/generated",
                manifest_path="example/tasks/dataset.toml",
                tasks_path="example/tasks",
                readiness="generated",
            )
        )
    )

    assert snapshot.entries[0].blockers == ("catalog_readiness:generated",)


@pytest.mark.parametrize("readiness", ["runnable", "benchmark-faithful"])
def test_catalog_snapshot_keeps_publishable_rows_visible_pending_receipts(
    readiness: str,
) -> None:
    snapshot = parse_catalog_snapshot(
        _catalog_bytes(
            _entry(
                dataset_id=f"example/{readiness}",
                manifest_path=f"example/{readiness}/dataset.toml",
                tasks_path=f"example/{readiness}",
                readiness=readiness,
            )
        )
    )

    assert snapshot.entries[0].definition.readiness == readiness
    assert snapshot.entries[0].blockers == ("admission_receipt:missing",)


def test_catalog_snapshot_reports_incoherent_paths_as_catalog_invalid() -> None:
    entry = _entry(
        dataset_id="example/invalid",
        manifest_path="example/tasks/dataset.toml",
        tasks_path="example/tasks",
    )
    entry["path"] = "another-root"

    with pytest.raises(CatalogCheckoutRefused, match="catalog_invalid"):
        parse_catalog_snapshot(_catalog_bytes(entry))


def test_catalog_load_reads_one_file_without_running_a_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "catalog"
    root.mkdir()
    raw = _catalog_bytes(
        _entry(
            dataset_id="example/data",
            manifest_path="example/tasks/dataset.toml",
            tasks_path="example/tasks",
        )
    )
    (root / "catalog.json").write_bytes(raw)

    def subprocess_forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError((args, kwargs))

    monkeypatch.setattr(subprocess, "run", subprocess_forbidden)

    snapshot = load_catalog_snapshot(root)

    assert snapshot.catalog_digest == _digest(raw)
    assert snapshot.entries[0].definition.adapter_name == "catalog-adoption"
    assert snapshot.entries[0].definition.adapter_version == "1"
