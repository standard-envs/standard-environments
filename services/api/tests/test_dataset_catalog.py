from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

import ge_api.services.dataset_catalog as dataset_catalog_module
from ge_api.services.dataset_admission import build_admission_report
from ge_api.services.dataset_catalog import (
    CatalogCheckoutRefused,
    load_catalog_snapshot,
    maintenance_blockers,
    parse_catalog_snapshot,
)
from ge_api.services.harbor_dataset_import import ImportLimits
from ge_api.settings import ApiSettings


def _catalog_bytes(*datasets: dict[str, object], schema_version: str = "1.0") -> bytes:
    return (
        json.dumps(
            {"schema_version": schema_version, "datasets": list(datasets)},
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


def _receipt_bytes(entry: dict[str, object]) -> bytes:
    source = entry["source"]
    assert isinstance(source, dict)
    return (
        json.dumps(
            {
                "version": "1.0",
                "identity": {
                    "catalog_dataset_id": entry["id"],
                    "source_id": source["id"],
                    "source_revision": source["revision"],
                    "family": entry["family"],
                    "manifest_path": entry["manifest_path"],
                    "task_index_path": entry["task_index"],
                    "expected_task_count": entry["task_count"],
                },
                "source_inventory": {"artifacts": []},
                "conversion_contract": {
                    "generator_id": "fixture@1",
                    "generator_digest": "sha256:" + "1" * 64,
                    "fields": [],
                },
                "conversion_index": {
                    "path": f"{entry['path']}/conversion-index.jsonl",
                    "digest": "sha256:" + "2" * 64,
                    "source_identity_count": 0,
                    "task_identity_count": 0,
                },
                "output_inventory": {
                    "manifest_digest": "sha256:" + "3" * 64,
                    "task_index_digest": "sha256:" + "4" * 64,
                    "task_count": entry["task_count"],
                    "task_identity_digest": "sha256:" + "5" * 64,
                    "required_task_files": [],
                    "environment_subtypes": [],
                    "verifier_modes": [],
                },
                "product_metadata": {
                    "title": "Fixture",
                    "summary": "Catalog loader fixture.",
                    "source_publication_date": {
                        "kind": "waiver",
                        "reason": "Not supplied by the fixture.",
                    },
                    "domain": {
                        "kind": "waiver",
                        "reason": "Not supplied by the fixture.",
                    },
                    "category": {
                        "kind": "waiver",
                        "reason": "Not supplied by the fixture.",
                    },
                },
                "execution_evidence": {
                    "nop": {
                        "path": f"{entry['path']}/nop.json",
                        "digest": "sha256:" + "6" * 64,
                    },
                    "oracle": {
                        "path": f"{entry['path']}/oracle.json",
                        "digest": "sha256:" + "7" * 64,
                    },
                    "real_agents": [],
                },
                "decision": {"status": "pass", "blockers": []},
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        + b"\n"
    )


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


def test_schema_1_1_preserves_closed_admission_reference_without_fs_claims() -> None:
    entry = _entry(
        dataset_id="example/ready",
        manifest_path="example/tasks/dataset.toml",
        tasks_path="example/tasks",
    )
    entry["admission"] = {
        "path": "example/admission.json",
        "digest": "sha256:" + "b" * 64,
    }

    snapshot = parse_catalog_snapshot(_catalog_bytes(entry, schema_version="1.1"))

    definition = snapshot.entries[0].definition
    assert definition.admission_path == PurePosixPath("example/admission.json")
    assert definition.admission_digest == "sha256:" + "b" * 64
    assert definition.admission_decision is None
    assert snapshot.entries[0].catalog_schema_version == "1.1"
    assert snapshot.entries[0].blockers == ("admission_receipt:unchecked",)


def test_schema_1_1_missing_reference_blocks_only_its_publishable_row() -> None:
    missing = _entry(
        dataset_id="example/missing",
        manifest_path="missing/tasks/dataset.toml",
        tasks_path="missing/tasks",
    )
    referenced = _entry(
        dataset_id="example/referenced",
        manifest_path="referenced/tasks/dataset.toml",
        tasks_path="referenced/tasks",
    )
    referenced["admission"] = {
        "path": "referenced/admission.json",
        "digest": "sha256:" + "b" * 64,
    }

    snapshot = parse_catalog_snapshot(
        _catalog_bytes(missing, referenced, schema_version="1.1")
    )

    assert [entry.blockers for entry in snapshot.entries] == [
        ("admission_receipt:missing",),
        ("admission_receipt:unchecked",),
    ]


def test_mapping_digest_covers_admission_and_exact_task_index_identity() -> None:
    entry = _entry(
        dataset_id="example/ready",
        manifest_path="example/tasks/dataset.toml",
        tasks_path="example/tasks",
    )
    entry["admission"] = {
        "path": "example/admission.json",
        "digest": "sha256:" + "b" * 64,
    }
    baseline = parse_catalog_snapshot(_catalog_bytes(entry, schema_version="1.1"))
    changed_receipt = dict(
        entry,
        admission={
            "path": "example/admission.json",
            "digest": "sha256:" + "c" * 64,
        },
    )
    changed_index = dict(entry, task_index="example/indexes/tasks.json")

    assert (
        baseline.entries[0].definition.mapping_digest
        != parse_catalog_snapshot(_catalog_bytes(changed_receipt, schema_version="1.1"))
        .entries[0]
        .definition.mapping_digest
    )
    assert (
        baseline.entries[0].definition.mapping_digest
        != parse_catalog_snapshot(_catalog_bytes(changed_index, schema_version="1.1"))
        .entries[0]
        .definition.mapping_digest
    )


def test_schema_1_0_remains_visible_with_missing_receipt_blocker() -> None:
    snapshot = parse_catalog_snapshot(
        _catalog_bytes(
            _entry(
                dataset_id="example/legacy",
                manifest_path="example/tasks/dataset.toml",
                tasks_path="example/tasks",
            )
        )
    )

    assert snapshot.entries[0].definition.admission_path is None
    assert snapshot.entries[0].definition.admission_digest is None
    assert snapshot.entries[0].definition.admission_decision is None
    assert snapshot.entries[0].catalog_schema_version == "1.0"
    assert snapshot.entries[0].blockers == ("admission_receipt:missing",)


def test_schema_1_0_rejects_schema_1_1_admission_reference() -> None:
    entry = _entry(
        dataset_id="example/legacy",
        manifest_path="example/tasks/dataset.toml",
        tasks_path="example/tasks",
    )
    entry["admission"] = {
        "path": "example/admission.json",
        "digest": "sha256:" + "b" * 64,
    }

    with pytest.raises(CatalogCheckoutRefused, match="catalog_invalid"):
        parse_catalog_snapshot(_catalog_bytes(entry, schema_version="1.0"))


def test_catalog_snapshot_does_not_impose_a_task_count_ceiling() -> None:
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
    assert snapshot.entries[0].blockers == ("admission_receipt:missing",)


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


def test_catalog_load_admits_under_the_configured_task_byte_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catalog admission reads the settings' limit, and an explicit one wins."""
    root = tmp_path / "catalog"
    root.mkdir()
    (root / "catalog.json").write_bytes(
        _catalog_bytes(
            _entry(
                dataset_id="example/data",
                manifest_path="example/tasks/dataset.toml",
                tasks_path="example/tasks",
            )
        )
    )
    seen: list[int] = []
    real = dataset_catalog_module.validate_dataset_admission

    def record(*args: Any, **kwargs: Any) -> Any:
        """Note the limit admission was asked to enforce, then validate for real."""
        seen.append(kwargs["limits"].max_task_bytes)
        return real(*args, **kwargs)

    monkeypatch.setattr(dataset_catalog_module, "validate_dataset_admission", record)
    monkeypatch.setattr(
        dataset_catalog_module,
        "get_api_settings",
        lambda: ApiSettings(dataset_max_task_bytes=16 * 1024**3),
    )

    load_catalog_snapshot(root)
    load_catalog_snapshot(root, ImportLimits(max_task_bytes=7))

    assert seen == [16 * 1024**3, 7]


def test_catalog_load_validates_each_receipt_without_erasing_other_rows(
    tmp_path: Path,
) -> None:
    root = tmp_path / "catalog"
    valid = _entry(
        dataset_id="example/valid",
        manifest_path="valid/tasks/dataset.toml",
        tasks_path="valid/tasks",
    )
    valid_receipt = _receipt_bytes(valid)
    valid["admission"] = {
        "path": "valid/admission.json",
        "digest": _digest(valid_receipt),
    }
    missing = _entry(
        dataset_id="example/missing",
        manifest_path="missing/tasks/dataset.toml",
        tasks_path="missing/tasks",
    )
    missing["admission"] = {
        "path": "missing/admission.json",
        "digest": "sha256:" + "b" * 64,
    }
    generated = _entry(
        dataset_id="example/generated",
        manifest_path="generated/tasks/dataset.toml",
        tasks_path="generated/tasks",
        readiness="generated",
    )
    generated_receipt = _receipt_bytes(generated)
    generated["admission"] = {
        "path": "generated/admission.json",
        "digest": _digest(generated_receipt),
    }
    (root / "valid").mkdir(parents=True)
    (root / "valid" / "admission.json").write_bytes(valid_receipt)
    (root / "generated").mkdir()
    (root / "generated" / "admission.json").write_bytes(generated_receipt)
    (root / "catalog.json").write_bytes(
        _catalog_bytes(valid, missing, generated, schema_version="1.1")
    )

    snapshot = load_catalog_snapshot(root)

    assert [entry.definition.catalog_dataset_id for entry in snapshot.entries] == [
        "example/valid",
        "example/missing",
        "example/generated",
    ]
    assert [entry.blockers for entry in snapshot.entries] == [
        (),
        ("admission_receipt:missing",),
        ("catalog_readiness:generated",),
    ]
    assert all(
        "admission_receipt:unchecked" not in entry.blockers
        for entry in snapshot.entries
    )
    assert [entry.definition.admission_decision for entry in snapshot.entries] == [
        "pass",
        "blocked",
        "pass",
    ]


def test_catalog_load_accepts_a_pass_receipt_with_a_scoped_nop_exception_policy(
    tmp_path: Path,
) -> None:
    root = tmp_path / "catalog"
    entry = _entry(
        dataset_id="example/fortress",
        manifest_path="fortress/tasks/dataset.toml",
        tasks_path="fortress/tasks",
    )
    receipt = json.loads(_receipt_bytes(entry))
    receipt["execution_evidence"]["nop"]["allowed_exception"] = {
        "exception_type": "RewardFileNotFoundError",
        "scope": "listed_tasks",
        "task_ids": ["example/task-1"],
    }
    receipt_bytes = (
        json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    )
    entry["admission"] = {
        "path": "fortress/admission.json",
        "digest": _digest(receipt_bytes),
    }
    (root / "fortress").mkdir(parents=True)
    (root / "fortress/admission.json").write_bytes(receipt_bytes)
    (root / "catalog.json").write_bytes(_catalog_bytes(entry, schema_version="1.1"))

    snapshot = load_catalog_snapshot(root)

    assert snapshot.entries[0].blockers == ()
    assert snapshot.entries[0].definition.admission_decision == "pass"
    assert maintenance_blockers(snapshot.entries[0]) == ()


@pytest.mark.parametrize("approved_calibration", [False, True])
def test_generated_catalog_readiness_requires_an_approved_full_calibration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    approved_calibration: bool,
) -> None:
    root = tmp_path / "catalog"
    entry = _entry(
        dataset_id="example/generated",
        manifest_path="generated/tasks/dataset.toml",
        tasks_path="generated/tasks",
        readiness="generated",
    )
    receipt_bytes = _receipt_bytes(entry)
    entry["admission"] = {
        "path": "generated/admission.json",
        "digest": _digest(receipt_bytes),
    }
    (root / "generated").mkdir(parents=True)
    (root / "generated/admission.json").write_bytes(receipt_bytes)
    (root / "generated/verification.json").write_text(
        '{"oracle":"calibrated"}\n', encoding="utf-8"
    )
    (root / "catalog.json").write_bytes(_catalog_bytes(entry, schema_version="1.1"))

    def validate(catalog_root, definition, *, mode, limits):
        del catalog_root, definition
        assert mode == "calibration"
        return build_admission_report(
            decision="pass",
            receipt_path=PurePosixPath("generated/admission.json"),
            receipt_digest=_digest(receipt_bytes),
            findings=(),
            approved_oracle_calibration=approved_calibration,
        )

    monkeypatch.setattr(dataset_catalog_module, "validate_dataset_admission", validate)

    loaded = load_catalog_snapshot(root).entries[0]

    assert loaded.definition.readiness == (
        "runnable" if approved_calibration else "generated"
    )
    assert loaded.blockers == (
        () if approved_calibration else ("catalog_readiness:generated",)
    )


def test_bare_calibrated_verification_never_triggers_full_catalog_admission(
    tmp_path: Path,
) -> None:
    root = tmp_path / "catalog"
    entry = _entry(
        dataset_id="example/generated",
        manifest_path="generated/tasks/dataset.toml",
        tasks_path="generated/tasks",
        readiness="generated",
    )
    receipt_bytes = _receipt_bytes(entry)
    entry["admission"] = {
        "path": "generated/admission.json",
        "digest": _digest(receipt_bytes),
    }
    (root / "generated").mkdir(parents=True)
    (root / "generated/admission.json").write_bytes(receipt_bytes)
    (root / "generated/verification.json").write_text(
        '{"oracle":"calibrated"}\n', encoding="utf-8"
    )
    (root / "catalog.json").write_bytes(_catalog_bytes(entry, schema_version="1.1"))

    loaded = load_catalog_snapshot(root).entries[0]

    assert loaded.definition.readiness == "generated"
    assert loaded.blockers == ("catalog_readiness:generated",)
