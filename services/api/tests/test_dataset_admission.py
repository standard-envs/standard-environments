from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path, PurePosixPath

import pytest
from pydantic import ValidationError

from ge_api.services.dataset_admission import (
    AdmissionFinding,
    AdmissionReceipt,
    build_admission_report,
    validate_dataset_admission,
)
from ge_api.services.harbor_dataset_import import ImportLimits
from ge_core.dataset_pipeline import DatasetPipelineDefinition


def _canonical_bytes(value: object) -> bytes:
    return (
        json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        + b"\n"
    )


def _digest(value: bytes) -> str:
    return f"sha256:{hashlib.sha256(value).hexdigest()}"


def _source_jsonl_row() -> dict[str, object]:
    return {
        "category": "service-management",
        "prompt": "Resolve the assigned incident.",
        "task_id": "incident-1",
    }


def _harbor_task() -> dict[str, object]:
    return {
        "environment_subtype": "browser",
        "instruction": "Resolve the assigned incident.",
        "name": "incident-1",
        "source_task_id": "incident-1",
    }


def _conversion_index_row() -> dict[str, object]:
    task = _harbor_task()
    instruction = str(task["instruction"]).encode("utf-8")
    return {
        "grader_only": [],
        "harbor_name": task["name"],
        "instruction_digest": _digest(instruction),
        "source_identity": "incident-1",
        "source_task_id": task["source_task_id"],
        "source_values_digest": _digest(_canonical_bytes(_source_jsonl_row())),
        "task_files": [],
    }


def _nop_summary() -> dict[str, object]:
    return {"kind": "nop", "status": "passed", "task_ids": ["incident-1"]}


def _oracle_summary() -> dict[str, object]:
    return {"kind": "oracle", "status": "passed", "task_ids": ["incident-1"]}


def _real_agent_summaries() -> list[dict[str, object]]:
    return [
        {
            "agent": agent,
            "environment_subtype": "browser",
            "kind": "real_agent",
            "task_id": "incident-1",
        }
        for agent in ("agent-a", "agent-b", "agent-c")
    ]


def _receipt() -> dict[str, object]:
    source_bytes = _canonical_bytes(_source_jsonl_row())
    index_bytes = _canonical_bytes(_conversion_index_row())
    nop_bytes = _canonical_bytes(_nop_summary())
    oracle_bytes = _canonical_bytes(_oracle_summary())
    agents = _real_agent_summaries()
    return {
        "version": "1.0",
        "identity": {
            "catalog_dataset_id": "enterpriseops/enterpriseops",
            "expected_task_count": 1,
            "family": "compose-gym",
            "manifest_path": "enterpriseops/tasks/dataset.toml",
            "source_id": "ServiceNow/BrowserGym",
            "source_revision": "a" * 40,
            "task_index_path": "enterpriseops/task-index.json",
        },
        "source_inventory": {
            "artifacts": [
                {
                    "digest": _digest(source_bytes),
                    "media_type": "application/x-ndjson",
                    "path": "enterpriseops/source/tasks.jsonl",
                    "size_bytes": len(source_bytes),
                    "tabular": {
                        "columns": ["category", "prompt", "task_id"],
                        "row_count": 1,
                    },
                }
            ]
        },
        "conversion_contract": {
            "fields": [
                {"disposition": "metadata", "source": "category"},
                {"disposition": "instruction", "source": "prompt"},
                {"disposition": "metadata", "source": "task_id"},
            ],
            "generator_digest": "sha256:" + "b" * 64,
            "generator_id": "browsergym-to-harbor@1",
        },
        "conversion_index": {
            "digest": _digest(index_bytes),
            "path": "enterpriseops/conversion-index.jsonl",
            "source_identity_count": 1,
            "task_identity_count": 1,
        },
        "output_inventory": {
            "environment_subtypes": ["browser"],
            "manifest_digest": "sha256:" + "c" * 64,
            "required_task_files": ["task.toml"],
            "task_count": 1,
            "task_identity_digest": "sha256:" + "d" * 64,
            "task_index_digest": "sha256:" + "e" * 64,
            "verifier_modes": ["separate"],
        },
        "product_metadata": {
            "category": {
                "evidence_path": "enterpriseops/source/tasks.jsonl",
                "kind": "value",
                "value": "service-management",
            },
            "domain": {
                "kind": "waiver",
                "reason": "The upstream benchmark does not define a domain.",
            },
            "source_publication_date": {
                "evidence_path": "enterpriseops/README.md",
                "kind": "value",
                "value": "2025-04-01",
            },
            "summary": "Browser-based service-management tasks.",
            "title": "EnterpriseOps",
        },
        "execution_evidence": {
            "nop": {
                "digest": _digest(nop_bytes),
                "path": "enterpriseops/evidence/nop.json",
            },
            "oracle": {
                "digest": _digest(oracle_bytes),
                "path": "enterpriseops/evidence/oracle.json",
            },
            "real_agents": [
                {
                    "digest": _digest(_canonical_bytes(summary)),
                    "environment_subtype": summary["environment_subtype"],
                    "path": f"enterpriseops/evidence/{summary['agent']}.json",
                }
                for summary in agents
            ],
        },
        "decision": {"blockers": [], "status": "pass"},
    }


def _validate(receipt: dict[str, object]) -> AdmissionReceipt:
    return AdmissionReceipt.model_validate_json(_canonical_bytes(receipt))


def _manifest_bytes(*task_names: str) -> bytes:
    lines = [
        "[dataset]",
        'name = "enterpriseops/enterpriseops"',
        'version = "1.0.0"',
        'description = "Admission fixture."',
        "",
    ]
    for task_name in task_names:
        lines.extend(
            [
                "[[tasks]]",
                f'name = "enterpriseops/{task_name}"',
                'digest = "sha256:' + "f" * 64 + '"',
                "",
            ]
        )
    return "\n".join(lines).encode("utf-8")


def _task_identity_digest(*task_names: str) -> str:
    return _digest(_canonical_bytes(sorted(task_names)))


def _write_valid_catalog(
    catalog_root: Path,
) -> tuple[DatasetPipelineDefinition, dict[str, object]]:
    receipt = _receipt()
    dataset_root = catalog_root / "enterpriseops"
    task_root = dataset_root / "tasks" / "incident-1"
    (task_root / "tests").mkdir(parents=True)
    (dataset_root / "source").mkdir()
    (dataset_root / "evidence").mkdir()
    (task_root / "instruction.md").write_text(
        str(_harbor_task()["instruction"]), encoding="utf-8"
    )
    (task_root / "task.toml").write_text('name = "incident-1"\n', encoding="utf-8")
    (task_root / "tests" / "test.sh").write_text(
        "#!/bin/sh\nexit 0\n", encoding="utf-8"
    )
    source_bytes = _canonical_bytes(_source_jsonl_row())
    manifest_bytes = _manifest_bytes("incident-1")
    task_index_bytes = _canonical_bytes([_harbor_task()])
    index_bytes = _canonical_bytes(_conversion_index_row())
    (dataset_root / "source" / "tasks.jsonl").write_bytes(source_bytes)
    (dataset_root / "tasks" / "dataset.toml").write_bytes(manifest_bytes)
    (dataset_root / "task-index.json").write_bytes(task_index_bytes)
    (dataset_root / "conversion-index.jsonl").write_bytes(index_bytes)
    (dataset_root / "README.md").write_text(
        "Source publication date: 2025-04-01\n", encoding="utf-8"
    )
    nop_bytes = _canonical_bytes(_nop_summary())
    oracle_bytes = _canonical_bytes(_oracle_summary())
    (dataset_root / "evidence" / "nop.json").write_bytes(nop_bytes)
    (dataset_root / "evidence" / "oracle.json").write_bytes(oracle_bytes)
    for summary in _real_agent_summaries():
        (dataset_root / "evidence" / f"{summary['agent']}.json").write_bytes(
            _canonical_bytes(summary)
        )
    source_inventory = receipt["source_inventory"]
    assert isinstance(source_inventory, dict)
    artifacts = source_inventory["artifacts"]
    assert isinstance(artifacts, list)
    artifact = artifacts[0]
    assert isinstance(artifact, dict)
    artifact["digest"] = _digest(source_bytes)
    artifact["size_bytes"] = len(source_bytes)
    conversion_index = receipt["conversion_index"]
    assert isinstance(conversion_index, dict)
    conversion_index["digest"] = _digest(index_bytes)
    output = receipt["output_inventory"]
    assert isinstance(output, dict)
    output["manifest_digest"] = _digest(manifest_bytes)
    output["task_index_digest"] = _digest(task_index_bytes)
    output["task_identity_digest"] = _task_identity_digest("incident-1")
    receipt_bytes = _canonical_bytes(receipt)
    (dataset_root / "admission.json").write_bytes(receipt_bytes)
    definition = DatasetPipelineDefinition(
        catalog_dataset_id="enterpriseops/enterpriseops",
        dataset_root=PurePosixPath("enterpriseops"),
        tasks_path=PurePosixPath("enterpriseops/tasks"),
        manifest_path=PurePosixPath("enterpriseops/tasks/dataset.toml"),
        task_index_path=PurePosixPath("enterpriseops/task-index.json"),
        source_id="ServiceNow/BrowserGym",
        source_revision="a" * 40,
        family="compose-gym",
        readiness="runnable",
        task_count=1,
        adapter_name="catalog-adoption",
        adapter_version="1",
        mapping_digest="sha256:" + "9" * 64,
        admission_path=PurePosixPath("enterpriseops/admission.json"),
        admission_digest=_digest(receipt_bytes),
        admission_decision="pass",
    )
    return definition, receipt


def _rewrite_receipt(
    catalog_root: Path,
    definition: DatasetPipelineDefinition,
    receipt: dict[str, object],
) -> DatasetPipelineDefinition:
    receipt_bytes = _canonical_bytes(receipt)
    (catalog_root / "enterpriseops" / "admission.json").write_bytes(receipt_bytes)
    return definition.model_copy(update={"admission_digest": _digest(receipt_bytes)})


def _rewrite_conversion_index(
    catalog_root: Path,
    definition: DatasetPipelineDefinition,
    receipt: dict[str, object],
    rows: list[dict[str, object]],
) -> DatasetPipelineDefinition:
    index_bytes = b"".join(_canonical_bytes(row) for row in rows)
    (catalog_root / "enterpriseops" / "conversion-index.jsonl").write_bytes(index_bytes)
    conversion_index = receipt["conversion_index"]
    assert isinstance(conversion_index, dict)
    conversion_index["digest"] = _digest(index_bytes)
    return _rewrite_receipt(catalog_root, definition, receipt)


def _codes(report) -> list[str]:
    return [finding.code for finding in report.findings]


def _details(report, code: str) -> list[str]:
    return [finding.detail for finding in report.findings if finding.code == code]


def test_receipt_accepts_every_approved_section_and_is_closed() -> None:
    receipt = _validate(_receipt())
    extra = _receipt()
    identity = extra["identity"]
    assert isinstance(identity, dict)
    identity["host_path"] = "/mnt/private/dataset"

    assert receipt.version == "1.0"
    assert receipt.identity.expected_task_count == 1
    assert receipt.source_inventory.artifacts[0].tabular is not None
    with pytest.raises(ValidationError, match="extra_forbidden"):
        _validate(extra)


@pytest.mark.parametrize(
    "section,field,value",
    [
        ("identity", "manifest_path", "/mnt/dataset/tasks/dataset.toml"),
        ("identity", "manifest_path", "C:/Users/dave/dataset.toml"),
        ("identity", "manifest_path", r"C:\Users\dave\dataset.toml"),
        ("identity", "manifest_path", r"enterpriseops\dataset.toml"),
        ("identity", "task_index_path", "enterpriseops/../task-index.json"),
        ("conversion_index", "path", ""),
        ("conversion_index", "digest", "sha256:" + "A" * 64),
        ("output_inventory", "manifest_digest", "c" * 64),
    ],
)
def test_receipt_rejects_invalid_relative_paths_and_digests(
    section: str, field: str, value: str
) -> None:
    receipt = _receipt()
    record = receipt[section]
    assert isinstance(record, dict)
    record[field] = value

    with pytest.raises(ValidationError):
        _validate(receipt)


@pytest.mark.parametrize("field", ["title", "summary"])
def test_receipt_requires_nonempty_product_title_and_summary(field: str) -> None:
    receipt = _receipt()
    metadata = receipt["product_metadata"]
    assert isinstance(metadata, dict)
    metadata[field] = ""

    with pytest.raises(ValidationError):
        _validate(receipt)


@pytest.mark.parametrize("field", ["domain", "category", "source_publication_date"])
def test_metadata_requires_a_value_with_evidence_or_a_reasoned_waiver(
    field: str,
) -> None:
    missing_evidence = _receipt()
    metadata = missing_evidence["product_metadata"]
    assert isinstance(metadata, dict)
    metadata[field] = {"kind": "value", "value": "known"}
    empty_waiver = copy.deepcopy(missing_evidence)
    empty_metadata = empty_waiver["product_metadata"]
    assert isinstance(empty_metadata, dict)
    empty_metadata[field] = {"kind": "waiver", "reason": ""}

    with pytest.raises(ValidationError):
        _validate(missing_evidence)
    with pytest.raises(ValidationError):
        _validate(empty_waiver)


def test_receipt_represents_a_blocked_decision_with_stable_codes() -> None:
    receipt = _receipt()
    receipt["decision"] = {
        "blockers": ["product_metadata:domain_missing"],
        "status": "blocked",
    }

    parsed = _validate(receipt)

    assert parsed.decision.status == "blocked"
    assert parsed.decision.blockers == ("product_metadata:domain_missing",)


@pytest.mark.parametrize(
    "decision",
    [
        {"blockers": ["product_metadata:domain_missing"], "status": "pass"},
        {"blockers": [], "status": "blocked"},
    ],
)
def test_receipt_decision_and_blockers_must_agree(decision: dict[str, object]) -> None:
    receipt = _receipt()
    receipt["decision"] = decision

    with pytest.raises(ValidationError):
        _validate(receipt)


def test_admission_report_bytes_are_sorted_compact_utf8_and_newline_terminated() -> (
    None
):
    report = build_admission_report(
        decision="blocked",
        receipt_path=PurePosixPath("enterpriseops/admission.json"),
        receipt_digest="sha256:" + "f" * 64,
        findings=(
            AdmissionFinding(
                code="source_inventory:missing",
                detail="Résumé source absent",
                evidence_path="enterpriseops/source.jsonl",
            ),
        ),
    )

    assert report.report_bytes == (
        b'{"decision":"blocked","findings":[{"code":"source_inventory:missing",'
        b'"detail":"R\xc3\xa9sum\xc3\xa9 source absent","evidence_path":'
        b'"enterpriseops/source.jsonl"}],"receipt_digest":"sha256:'
        + b"f" * 64
        + b'","receipt_path":"enterpriseops/admission.json"}\n'
    )


def test_admission_report_sorts_findings_for_a_stable_result() -> None:
    findings = (
        AdmissionFinding(code="z", detail="last"),
        AdmissionFinding(code="a", detail="second", evidence_path="b.json"),
        AdmissionFinding(code="a", detail="first", evidence_path="a.json"),
    )

    report = build_admission_report(
        decision="blocked",
        receipt_path=None,
        receipt_digest=None,
        findings=findings,
    )

    assert report.findings == (findings[2], findings[1], findings[0])


def test_admission_report_rejects_host_evidence_paths() -> None:
    with pytest.raises(ValueError):
        build_admission_report(
            decision="blocked",
            receipt_path=None,
            receipt_digest=None,
            findings=(
                AdmissionFinding(
                    code="source_inventory:missing",
                    detail="source missing",
                    evidence_path="/mnt/private/source.jsonl",
                ),
            ),
        )


@pytest.mark.parametrize(
    "detail",
    [
        "source missing at /home/dave/datasets/source.jsonl",
        r"source missing at C:\Users\dave\datasets\source.jsonl",
        "source missing at C:/Users/dave/datasets/source.jsonl",
        r"source missing at \\server\share\source.jsonl",
        r"source missing at \Users\dave\datasets\source.jsonl",
        "validated at 2026-08-29T15:04:05-04:00",
        "validated at 2026-08-29T19:04:05.123Z",
    ],
)
def test_admission_report_rejects_host_or_time_varying_detail(detail: str) -> None:
    with pytest.raises(ValueError, match="stable detail"):
        build_admission_report(
            decision="blocked",
            receipt_path=None,
            receipt_digest=None,
            findings=(AdmissionFinding(code="source:missing", detail=detail),),
        )


def test_admission_report_keeps_stable_human_readable_detail() -> None:
    report = build_admission_report(
        decision="blocked",
        receipt_path=None,
        receipt_digest=None,
        findings=(
            AdmissionFinding(
                code="conversion_index:count_mismatch",
                detail="expected 3 task identities; found 2",
                evidence_path="enterpriseops/conversion-index.jsonl",
            ),
        ),
    )

    assert b"expected 3 task identities; found 2" in report.report_bytes


def test_admission_report_rejects_double_slash_absolute_detail() -> None:
    with pytest.raises(ValueError, match="stable detail"):
        build_admission_report(
            decision="blocked",
            receipt_path=None,
            receipt_digest=None,
            findings=(
                AdmissionFinding(
                    code="source:missing",
                    detail="source missing at //server/share/source.jsonl",
                ),
            ),
        )


def test_sync_validation_accepts_exact_passing_receipt(tmp_path: Path) -> None:
    definition, _ = _write_valid_catalog(tmp_path)

    report = validate_dataset_admission(tmp_path, definition, mode="sync")

    assert report.decision == "pass"
    assert report.findings == ()
    assert report.receipt_digest == definition.admission_digest


@pytest.mark.parametrize("failure", ["missing", "symlink", "directory"])
def test_sync_validation_rejects_unavailable_receipts(
    tmp_path: Path, failure: str
) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    receipt_path = tmp_path / "enterpriseops" / "admission.json"
    if failure == "missing":
        receipt_path.unlink()
    elif failure == "symlink":
        target = tmp_path / "outside-receipt.json"
        receipt_path.rename(target)
        receipt_path.symlink_to(target)
    else:
        receipt_path.unlink()
        receipt_path.mkdir()

    report = validate_dataset_admission(tmp_path, definition, mode="sync")

    assert _codes(report) == ["admission_receipt:missing"]


def test_sync_validation_rejects_symlinked_receipt_parent(tmp_path: Path) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    dataset_root = tmp_path / "enterpriseops"
    real_root = tmp_path / "real-enterpriseops"
    dataset_root.rename(real_root)
    dataset_root.symlink_to(real_root, target_is_directory=True)

    report = validate_dataset_admission(tmp_path, definition, mode="sync")

    assert _codes(report) == ["admission_receipt:missing"]


def test_sync_validation_rejects_receipt_outside_dataset_root(tmp_path: Path) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    source = tmp_path / "enterpriseops" / "admission.json"
    target = other / "admission.json"
    source.rename(target)
    definition = definition.model_copy(
        update={"admission_path": PurePosixPath("other/admission.json")}
    )

    report = validate_dataset_admission(tmp_path, definition, mode="sync")

    assert _codes(report) == ["admission_receipt:missing"]


def test_sync_validation_rejects_malformed_receipt(tmp_path: Path) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    malformed = b'{"version":"1.0"'
    (tmp_path / "enterpriseops" / "admission.json").write_bytes(malformed)
    definition = definition.model_copy(update={"admission_digest": _digest(malformed)})

    report = validate_dataset_admission(tmp_path, definition, mode="sync")

    assert _codes(report) == ["admission_receipt:identity_mismatch"]


def test_sync_validation_hashes_exact_receipt_bytes(tmp_path: Path) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    receipt_path = tmp_path / "enterpriseops" / "admission.json"
    receipt_path.write_bytes(receipt_path.read_bytes() + b" ")

    report = validate_dataset_admission(tmp_path, definition, mode="sync")

    assert _codes(report) == ["admission_receipt:digest_mismatch"]
    assert report.receipt_digest == _digest(receipt_path.read_bytes())


@pytest.mark.parametrize(
    "field,value",
    [
        ("catalog_dataset_id", "other/dataset"),
        ("source_id", "other/source"),
        ("source_revision", "b" * 40),
        ("family", "other-family"),
        ("manifest_path", "enterpriseops/other/dataset.toml"),
        ("task_index_path", "enterpriseops/other-index.json"),
        ("expected_task_count", 2),
    ],
)
def test_sync_validation_compares_every_receipt_identity_field(
    tmp_path: Path, field: str, value: object
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    identity = receipt["identity"]
    assert isinstance(identity, dict)
    identity[field] = value
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="sync")

    assert _codes(report) == ["admission_receipt:identity_mismatch"]


def test_sync_validation_surfaces_receipt_decision_blockers(tmp_path: Path) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    receipt["decision"] = {
        "blockers": ["metadata:domain_missing"],
        "status": "blocked",
    }
    definition = _rewrite_receipt(tmp_path, definition, receipt).model_copy(
        update={"admission_decision": "blocked"}
    )

    report = validate_dataset_admission(tmp_path, definition, mode="sync")

    assert report.decision == "blocked"
    assert _codes(report) == ["metadata:domain_missing"]


def test_sync_validation_rejects_unapproved_receipt_blocker_codes(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    receipt["decision"] = {
        "blockers": ["custom:unchecked"],
        "status": "blocked",
    }
    definition = _rewrite_receipt(tmp_path, definition, receipt).model_copy(
        update={"admission_decision": "blocked"}
    )

    report = validate_dataset_admission(tmp_path, definition, mode="sync")

    assert _codes(report) == ["admission_receipt:identity_mismatch"]


@pytest.mark.parametrize(
    "source_bytes",
    [
        b'{"category":"service-management","prompt":"Altered prompt",'
        b'"task_id":"incident-1"}\n',
        _canonical_bytes(_source_jsonl_row()) + b"\n",
    ],
)
def test_full_validation_rejects_source_digest_or_size_drift(
    tmp_path: Path, source_bytes: bytes
) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    (tmp_path / "enterpriseops" / "source" / "tasks.jsonl").write_bytes(source_bytes)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "source_inventory:digest_mismatch" in _codes(report)


@pytest.mark.parametrize(
    "tabular",
    [
        {"columns": ["category", "prompt", "task_id"], "row_count": 2},
        {"columns": ["prompt", "task_id"], "row_count": 1},
    ],
)
def test_full_validation_rejects_jsonl_row_or_column_shape_drift(
    tmp_path: Path, tabular: dict[str, object]
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    source_inventory = receipt["source_inventory"]
    assert isinstance(source_inventory, dict)
    artifacts = source_inventory["artifacts"]
    assert isinstance(artifacts, list)
    artifact = artifacts[0]
    assert isinstance(artifact, dict)
    artifact["tabular"] = tabular
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "source_inventory:shape_mismatch" in _codes(report)


def test_full_validation_inspects_referenced_parquet_shape(tmp_path: Path) -> None:
    import duckdb

    definition, receipt = _write_valid_catalog(tmp_path)
    source_path = tmp_path / "enterpriseops" / "source" / "tasks.parquet"
    connection = duckdb.connect(":memory:")
    try:
        connection.execute(
            """
            COPY (
                SELECT
                    'service-management' AS category,
                    'Resolve the assigned incident.' AS prompt,
                    'incident-1' AS task_id
            ) TO ? (FORMAT PARQUET)
            """,
            [str(source_path)],
        )
    finally:
        connection.close()
    source_bytes = source_path.read_bytes()
    source_inventory = receipt["source_inventory"]
    assert isinstance(source_inventory, dict)
    artifacts = source_inventory["artifacts"]
    assert isinstance(artifacts, list)
    artifact = artifacts[0]
    assert isinstance(artifact, dict)
    artifact.update(
        {
            "digest": _digest(source_bytes),
            "media_type": "application/vnd.apache.parquet",
            "path": "enterpriseops/source/tasks.parquet",
            "size_bytes": len(source_bytes),
            "tabular": {
                "columns": ["category", "prompt", "task_id"],
                "row_count": 2,
            },
        }
    )
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "source_inventory:shape_mismatch" in _codes(report)


def test_full_validation_rejects_unaccounted_source_fields(tmp_path: Path) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    source_row = {**_source_jsonl_row(), "private_note": "must be dispositioned"}
    source_bytes = _canonical_bytes(source_row)
    source_path = tmp_path / "enterpriseops" / "source" / "tasks.jsonl"
    source_path.write_bytes(source_bytes)
    source_inventory = receipt["source_inventory"]
    assert isinstance(source_inventory, dict)
    artifacts = source_inventory["artifacts"]
    assert isinstance(artifacts, list)
    artifact = artifacts[0]
    assert isinstance(artifact, dict)
    artifact.update(
        {
            "digest": _digest(source_bytes),
            "size_bytes": len(source_bytes),
            "tabular": {
                "columns": ["category", "private_note", "prompt", "task_id"],
                "row_count": 1,
            },
        }
    )
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "conversion_contract:unaccounted_field" in _codes(report)


def test_full_validation_keeps_untrusted_source_fields_out_of_detail(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    source_row = {**_source_jsonl_row(), "/private/source": "value"}
    source_bytes = _canonical_bytes(source_row)
    source_path = tmp_path / "enterpriseops" / "source" / "tasks.jsonl"
    source_path.write_bytes(source_bytes)
    source_inventory = receipt["source_inventory"]
    assert isinstance(source_inventory, dict)
    artifacts = source_inventory["artifacts"]
    assert isinstance(artifacts, list)
    artifact = artifacts[0]
    assert isinstance(artifact, dict)
    artifact.update(
        {
            "digest": _digest(source_bytes),
            "size_bytes": len(source_bytes),
            "tabular": {
                "columns": ["/private/source", "category", "prompt", "task_id"],
                "row_count": 1,
            },
        }
    )
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "conversion_contract:unaccounted_field" in _codes(report)
    assert all("/private/source" not in finding.detail for finding in report.findings)


def test_full_validation_rejects_malformed_conversion_index_jsonl(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    index_bytes = b'{"source_identity":\n'
    (tmp_path / "enterpriseops" / "conversion-index.jsonl").write_bytes(index_bytes)
    conversion_index = receipt["conversion_index"]
    assert isinstance(conversion_index, dict)
    conversion_index["digest"] = _digest(index_bytes)
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "malformed" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_rejects_unsorted_conversion_index_rows(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    later = {**_conversion_index_row(), "source_identity": "incident-2"}
    earlier = _conversion_index_row()
    conversion_index = receipt["conversion_index"]
    assert isinstance(conversion_index, dict)
    conversion_index.update({"source_identity_count": 2, "task_identity_count": 2})
    definition = _rewrite_conversion_index(
        tmp_path, definition, receipt, [later, earlier]
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "sorted" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_rejects_duplicate_conversion_identity_mapping(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    row = _conversion_index_row()
    definition = _rewrite_conversion_index(
        tmp_path, definition, receipt, [row, copy.deepcopy(row)]
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "duplicate" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


@pytest.mark.parametrize(
    "field,detail",
    [
        ("source_identity_count", "source identity count"),
        ("task_identity_count", "task identity count"),
    ],
)
def test_full_validation_rejects_conversion_index_count_drift(
    tmp_path: Path, field: str, detail: str
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    conversion_index = receipt["conversion_index"]
    assert isinstance(conversion_index, dict)
    conversion_index[field] = 2
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        detail in finding_detail
        for finding_detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_rejects_instruction_digest_mismatch(tmp_path: Path) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    (tmp_path / "enterpriseops" / "tasks" / "incident-1" / "instruction.md").write_text(
        "Different instruction", encoding="utf-8"
    )

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "instruction digest" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


@pytest.mark.parametrize("reference_field", ["task_files", "grader_only"])
def test_full_validation_rejects_conversion_file_digest_mismatch(
    tmp_path: Path, reference_field: str
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    logical_path = f"enterpriseops/tasks/incident-1/{reference_field}.txt"
    (tmp_path / logical_path).write_text("reviewed bytes", encoding="utf-8")
    row = _conversion_index_row()
    row[reference_field] = [{"digest": "sha256:" + "0" * 64, "path": logical_path}]
    definition = _rewrite_conversion_index(tmp_path, definition, receipt, [row])

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        reference_field in detail and "digest" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_rejects_source_values_digest_mismatch(tmp_path: Path) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    row = _conversion_index_row()
    row["source_values_digest"] = "sha256:" + "0" * 64
    definition = _rewrite_conversion_index(tmp_path, definition, receipt, [row])

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "source values digest" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


def test_full_validation_requires_conversion_files_for_declared_dispositions(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    contract = receipt["conversion_contract"]
    assert isinstance(contract, dict)
    fields = contract["fields"]
    assert isinstance(fields, list)
    field = fields[0]
    assert isinstance(field, dict)
    field["disposition"] = "task_file"
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "task_file disposition" in detail
        for detail in _details(report, "conversion_index:coverage_mismatch")
    )


@pytest.mark.parametrize("inventory_file", ["manifest", "task_index"])
def test_full_validation_rejects_output_inventory_digest_drift(
    tmp_path: Path, inventory_file: str
) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    path = (
        tmp_path / "enterpriseops" / "tasks" / "dataset.toml"
        if inventory_file == "manifest"
        else tmp_path / "enterpriseops" / "task-index.json"
    )
    path.write_bytes(path.read_bytes() + b"\n")

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        inventory_file in detail and "digest" in detail
        for detail in _details(report, "output_inventory:task_count_mismatch")
    )


def test_full_validation_rejects_missing_task_directories(tmp_path: Path) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    task_root = tmp_path / "enterpriseops" / "tasks" / "incident-1"
    task_root.rename(task_root.with_name("orphaned-task"))

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "task directory" in detail
        for detail in _details(report, "output_inventory:task_count_mismatch")
    )


def test_full_validation_rejects_task_identity_set_mismatch(tmp_path: Path) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    task = {**_harbor_task(), "name": "other-task", "source_task_id": "other-task"}
    task_index_bytes = _canonical_bytes([task])
    (tmp_path / "enterpriseops" / "task-index.json").write_bytes(task_index_bytes)
    output = receipt["output_inventory"]
    assert isinstance(output, dict)
    output["task_index_digest"] = _digest(task_index_bytes)
    output["task_identity_digest"] = _task_identity_digest("other-task")
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "identity set" in detail
        for detail in _details(report, "output_inventory:task_count_mismatch")
    )


def test_full_validation_rejects_uninventoried_task_directories(
    tmp_path: Path,
) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    extra = tmp_path / "enterpriseops" / "tasks" / "extra-task"
    extra.mkdir()
    (extra / "task.toml").write_text('name = "extra-task"\n', encoding="utf-8")

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert any(
        "directory identity set" in detail
        for detail in _details(report, "output_inventory:task_count_mismatch")
    )


def test_full_validation_rejects_missing_required_task_files(tmp_path: Path) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    required = tmp_path / "enterpriseops" / "tasks" / "incident-1" / "task.toml"
    required.rename(required.with_name("task.toml.absent"))

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert _codes(report).count("output_inventory:required_file_missing") == 1


@pytest.mark.parametrize(
    "limits,detail",
    [
        (ImportLimits(max_tasks=0), "max_tasks"),
        (ImportLimits(max_file_bytes=4), "max_file_bytes"),
        (
            ImportLimits(max_file_bytes=1024, max_task_bytes=8),
            "max_task_bytes",
        ),
        (
            ImportLimits(
                max_file_bytes=1024,
                max_task_bytes=1024,
                max_job_bytes=8,
            ),
            "max_job_bytes",
        ),
    ],
)
def test_full_validation_enforces_harbor_import_limits(
    tmp_path: Path, limits: ImportLimits, detail: str
) -> None:
    definition, _ = _write_valid_catalog(tmp_path)

    report = validate_dataset_admission(
        tmp_path, definition, mode="full", limits=limits
    )

    assert any(
        detail in finding_detail
        for finding_detail in _details(report, "output_inventory:task_count_mismatch")
    )


@pytest.mark.parametrize(
    "field,code",
    [
        ("category", "metadata:category_missing"),
        ("source_publication_date", "metadata:source_date_missing"),
    ],
)
def test_full_validation_requires_declared_metadata_evidence_files(
    tmp_path: Path, field: str, code: str
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    metadata = receipt["product_metadata"]
    assert isinstance(metadata, dict)
    disposition = metadata[field]
    assert isinstance(disposition, dict)
    disposition["evidence_path"] = "enterpriseops/source/missing-metadata.txt"
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert code in _codes(report)


@pytest.mark.parametrize("kind", ["nop", "oracle"])
def test_full_validation_requires_full_corpus_execution_coverage(
    tmp_path: Path, kind: str
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    summary = {"kind": kind, "status": "passed", "task_ids": []}
    evidence_bytes = _canonical_bytes(summary)
    path = tmp_path / "enterpriseops" / "evidence" / f"{kind}.json"
    path.write_bytes(evidence_bytes)
    evidence = receipt["execution_evidence"]
    assert isinstance(evidence, dict)
    reference = evidence[kind]
    assert isinstance(reference, dict)
    reference["digest"] = _digest(evidence_bytes)
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert f"execution_evidence:{kind}_incomplete" in _codes(report)


@pytest.mark.parametrize("count", [2, 11])
def test_full_validation_requires_three_to_ten_real_agent_diagnostics(
    tmp_path: Path, count: int
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    references: list[dict[str, object]] = []
    for index in range(count):
        summary = {
            "agent": f"agent-{index}",
            "environment_subtype": "browser",
            "kind": "real_agent",
            "task_id": "incident-1",
        }
        summary_bytes = _canonical_bytes(summary)
        relative = f"enterpriseops/evidence/diagnostic-{index}.json"
        (tmp_path / relative).write_bytes(summary_bytes)
        references.append(
            {
                "digest": _digest(summary_bytes),
                "environment_subtype": "browser",
                "path": relative,
            }
        )
    evidence = receipt["execution_evidence"]
    assert isinstance(evidence, dict)
    evidence["real_agents"] = references
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "execution_evidence:real_agent_incomplete" in _codes(report)


def test_full_validation_requires_distinct_real_agent_diagnostics(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    duplicate = {
        "agent": "agent-a",
        "environment_subtype": "browser",
        "kind": "real_agent",
        "task_id": "incident-1",
    }
    duplicate_bytes = _canonical_bytes(duplicate)
    path = tmp_path / "enterpriseops" / "evidence" / "agent-b.json"
    path.write_bytes(duplicate_bytes)
    evidence = receipt["execution_evidence"]
    assert isinstance(evidence, dict)
    references = evidence["real_agents"]
    assert isinstance(references, list)
    reference = references[1]
    assert isinstance(reference, dict)
    reference["digest"] = _digest(duplicate_bytes)
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "execution_evidence:real_agent_incomplete" in _codes(report)


def test_full_validation_requires_all_declared_environment_subtypes(
    tmp_path: Path,
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    output = receipt["output_inventory"]
    assert isinstance(output, dict)
    output["environment_subtypes"] = ["browser", "terminal"]
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert "execution_evidence:real_agent_incomplete" in _codes(report)


@pytest.mark.parametrize(
    "kind,code,path",
    [
        ("nop", "execution_evidence:nop_incomplete", "nop.json"),
        ("oracle", "execution_evidence:oracle_incomplete", "oracle.json"),
        (
            "real_agent",
            "execution_evidence:real_agent_incomplete",
            "agent-a.json",
        ),
    ],
)
def test_full_validation_rejects_execution_evidence_digest_drift(
    tmp_path: Path, kind: str, code: str, path: str
) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    evidence_path = tmp_path / "enterpriseops" / "evidence" / path
    evidence_path.write_bytes(evidence_path.read_bytes() + b" ")

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert code in _codes(report)


@pytest.mark.parametrize(
    "kind,code,path",
    [
        ("nop", "execution_evidence:nop_incomplete", "nop.json"),
        ("oracle", "execution_evidence:oracle_incomplete", "oracle.json"),
        (
            "real_agent",
            "execution_evidence:real_agent_incomplete",
            "agent-a.json",
        ),
    ],
)
def test_full_validation_rejects_evidence_tasks_outside_inventory(
    tmp_path: Path, kind: str, code: str, path: str
) -> None:
    definition, receipt = _write_valid_catalog(tmp_path)
    if kind == "real_agent":
        summary: dict[str, object] = {
            "agent": "agent-a",
            "environment_subtype": "browser",
            "kind": "real_agent",
            "task_id": "outside-task",
        }
    else:
        summary = {"kind": kind, "status": "passed", "task_ids": ["outside-task"]}
    summary_bytes = _canonical_bytes(summary)
    (tmp_path / "enterpriseops" / "evidence" / path).write_bytes(summary_bytes)
    execution_evidence = receipt["execution_evidence"]
    assert isinstance(execution_evidence, dict)
    if kind == "real_agent":
        references = execution_evidence["real_agents"]
        assert isinstance(references, list)
        reference = references[0]
    else:
        reference = execution_evidence[kind]
    assert isinstance(reference, dict)
    reference["digest"] = _digest(summary_bytes)
    definition = _rewrite_receipt(tmp_path, definition, receipt)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert code in _codes(report)


def test_full_validation_collects_independent_stage_findings(tmp_path: Path) -> None:
    definition, _ = _write_valid_catalog(tmp_path)
    source = tmp_path / "enterpriseops" / "source" / "tasks.jsonl"
    source.write_bytes(source.read_bytes() + b"\n")
    manifest = tmp_path / "enterpriseops" / "tasks" / "dataset.toml"
    manifest.write_bytes(manifest.read_bytes() + b"\n")
    nop = tmp_path / "enterpriseops" / "evidence" / "nop.json"
    nop.write_bytes(nop.read_bytes() + b" ")

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert {
        "execution_evidence:nop_incomplete",
        "output_inventory:task_count_mismatch",
        "source_inventory:digest_mismatch",
    }.issubset(_codes(report))


def test_full_validation_accepts_complete_digest_pinned_inventory(
    tmp_path: Path,
) -> None:
    definition, _ = _write_valid_catalog(tmp_path)

    report = validate_dataset_admission(tmp_path, definition, mode="full")

    assert report.decision == "pass"
    assert report.findings == ()
